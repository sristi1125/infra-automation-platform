"""
Tests for metrics and structured logging (orchestrator/metrics.py,
orchestrator/logging_setup.py). Metrics live in the test Redis (DB 15),
wiped before each test.
"""

import json
import logging
import os
import sys
import threading

import pytest
from redis import Redis

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "orchestrator"))

import metrics  # noqa: E402
from logging_setup import JsonFormatter, TextFormatter  # noqa: E402


@pytest.fixture(autouse=True)
def _clean(clean_state):
    yield


# --- Recording ------------------------------------------------------------------


def test_counter_increments_are_not_lost_under_concurrency():
    """API and workers increment the same counters at once."""
    barrier = threading.Barrier(20)

    def bump():
        barrier.wait()
        for _ in range(10):
            metrics.inc("job_recoveries_total")

    threads = [threading.Thread(target=bump) for _ in range(20)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert metrics.read_counter("job_recoveries_total") == {"": 200.0}


def test_histogram_buckets_sum_and_count():
    for seconds in (0.003, 0.02, 0.02, 0.7, 30):
        metrics.observe("device_request_duration_seconds", seconds, {"device": "pdu-1"})

    [(key, hist)] = metrics.read_histogram("device_request_duration_seconds").items()
    assert metrics.labels_of(key) == {"device": "pdu-1"}
    assert hist["count"] == 5
    assert hist["sum"] == pytest.approx(30.743)
    assert hist["buckets"]["0.005"] == 1           # cumulative, like Prometheus
    assert hist["buckets"]["0.025"] == 3
    assert hist["buckets"]["1.0"] == 4
    assert hist["buckets"]["10.0"] == 4
    assert hist["buckets"]["+Inf"] == 5


def test_quantile_interpolates_within_bucket():
    for _ in range(100):
        metrics.observe("device_request_duration_seconds", 0.03, {"device": "pdu-1"})
    hist = metrics.merge_histograms(metrics.read_histogram("device_request_duration_seconds").values())
    # All 100 fall in (0.025, 0.05]: the median interpolates to the middle.
    assert metrics.quantile(0.5, hist) == pytest.approx(0.0375)
    assert metrics.quantile(0.5, {"count": 0, "buckets": {}}) is None


def test_merge_histograms_combines_label_sets():
    metrics.observe("http_request_duration_seconds", 0.01, {"method": "GET", "route": "/a"})
    metrics.observe("http_request_duration_seconds", 0.2, {"method": "POST", "route": "/b"})
    merged = metrics.merge_histograms(metrics.read_histogram("http_request_duration_seconds").values())
    assert merged["count"] == 2
    assert merged["buckets"]["+Inf"] == 2


def test_unknown_metric_or_wrong_labels_fail_loudly():
    with pytest.raises(KeyError):
        metrics.inc("job_recoverys_total")
    with pytest.raises(ValueError):
        metrics.inc("device_retries_total", {"devcie": "pdu-1"})
    with pytest.raises(ValueError):
        metrics.observe("job_recoveries_total", 1.0)


def test_metrics_failure_never_breaks_the_caller(monkeypatch, caplog):
    """If Redis is down, the operation being measured must still work."""
    monkeypatch.setattr(metrics, "redis_conn", Redis(port=1, socket_connect_timeout=0.1))
    monkeypatch.setattr(metrics, "_last_error_logged", 0.0)
    with caplog.at_level(logging.WARNING, logger="metrics"):
        metrics.inc("job_recoveries_total")
        metrics.observe("device_request_duration_seconds", 0.1, {"device": "pdu-1"})
    assert len([r for r in caplog.records if r.name == "metrics"]) == 1   # logged once, not per call


def test_label_values_are_escaped_and_round_trip():
    tricky = 'we"ird\\ ",x\nnewline'
    metrics.inc("device_retries_total", {"device": tricky})
    [key] = metrics.read_counter("device_retries_total")
    assert metrics.labels_of(key) == {"device": tricky}
    assert "\n" not in key    # one sample per line in the exposition format


# --- Prometheus exposition --------------------------------------------------------


def test_prometheus_text_format():
    metrics.inc("device_requests_total", {"device": "pdu-1", "outcome": "ok"}, 3)
    metrics.observe("device_request_duration_seconds", 0.02, {"device": "pdu-1"})
    text = metrics.render_prometheus([("job_queue_depth", "Queue depth.", [({}, 4)])])
    lines = text.splitlines()

    assert "# TYPE device_requests_total counter" in lines
    assert 'device_requests_total{device="pdu-1",outcome="ok"} 3' in lines
    assert "# TYPE device_request_duration_seconds histogram" in lines
    assert 'device_request_duration_seconds_bucket{device="pdu-1",le="0.01"} 0' in lines
    assert 'device_request_duration_seconds_bucket{device="pdu-1",le="0.025"} 1' in lines
    assert 'device_request_duration_seconds_bucket{device="pdu-1",le="+Inf"} 1' in lines
    assert 'device_request_duration_seconds_count{device="pdu-1"} 1' in lines
    assert "# TYPE job_queue_depth gauge" in lines
    assert "job_queue_depth 4" in lines
    # Every registered metric is described, even before it has data.
    for name in metrics.REGISTRY:
        assert f"# HELP {name} " in text


# --- Structured logging ------------------------------------------------------------


def _record(msg="job attempt started", **extra):
    record = logging.LogRecord("tasks", logging.INFO, __file__, 1, msg, None, None)
    for k, v in extra.items():
        setattr(record, k, v)
    return record


def test_json_log_lines_carry_extra_fields():
    line = JsonFormatter("worker").format(_record(job_id="j1", attempt=2))
    entry = json.loads(line)
    assert entry["service"] == "worker"
    assert entry["level"] == "INFO"
    assert entry["logger"] == "tasks"
    assert entry["msg"] == "job attempt started"
    assert (entry["job_id"], entry["attempt"]) == ("j1", 2)
    assert "ts" in entry and "\n" not in line


def test_json_log_includes_exception():
    try:
        raise RuntimeError("boom")
    except RuntimeError:
        record = _record()
        record.exc_info = sys.exc_info()
    entry = json.loads(JsonFormatter("api").format(record))
    assert "RuntimeError: boom" in entry["exc"]


def test_json_log_includes_request_id_inside_a_request():
    from flask import Flask, g
    app = Flask("t")
    with app.test_request_context("/"):
        g.request_id = "abc123"
        entry = json.loads(JsonFormatter("api").format(_record()))
    assert entry["request_id"] == "abc123"


def test_text_log_format_is_readable():
    line = TextFormatter("worker").format(_record(job_id="j1"))
    assert "[worker] job attempt started" in line and "job_id=j1" in line
