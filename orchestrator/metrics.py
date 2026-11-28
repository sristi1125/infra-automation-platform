"""
METRICS

Counters and latency histograms shared by every process. The API and all
workers write into Redis, so one /metrics endpoint shows the whole
system: a device call made by any worker shows up in the same series as
one made by the API. (A per-process in-memory registry would need every
worker to run its own HTTP server for Prometheus to scrape.)

Each metric is one Redis hash, keyed by label set, updated with atomic
HINCRBYFLOAT, so concurrent writers never lose increments. An
observation is a single pipelined round trip.

Recording a metric must never break the operation being measured: if
Redis is unavailable, the failure is logged (at most once a minute) and
the caller carries on.

render_prometheus() produces Prometheus text format; summary helpers
turn histograms into percentiles for humans.
"""

import logging
import os
import re
import time

from redis import Redis

log = logging.getLogger(__name__)

redis_conn = Redis(
    host=os.environ.get("REDIS_HOST", "localhost"),
    port=int(os.environ.get("REDIS_PORT", 6379)),
    db=int(os.environ.get("REDIS_DB", 0)),
)

# Seconds. Device calls and API requests span ~1ms (cache hit) to several
# seconds (retries with backoff), so the buckets cover that range.
BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0)

COUNTER, HISTOGRAM, GAUGE = "counter", "histogram", "gauge"

# name -> (type, help, label names). Writing an unregistered name raises,
# so a typo fails loudly in tests instead of silently creating a series.
REGISTRY = {
    "http_requests_total": (COUNTER, "API requests by route and status.", ("method", "route", "status")),
    "http_request_duration_seconds": (HISTOGRAM, "API request latency.", ("method", "route")),
    "device_requests_total": (
        COUNTER,
        "HTTP calls to devices. outcome: ok, rejected (4xx), throttled (429), error (5xx, unreachable, timeout).",
        ("device", "outcome"),
    ),
    "device_request_duration_seconds": (HISTOGRAM, "Latency of individual device HTTP calls.", ("device",)),
    "device_retries_total": (COUNTER, "Device calls retried after a failed attempt.", ("device",)),
    "device_calls_blocked_total": (
        COUNTER, "Device calls refused before reaching the device.", ("device", "reason"),
    ),
    "circuit_opened_total": (COUNTER, "Times a device's circuit breaker opened.", ("device",)),
    "status_cache_requests_total": (COUNTER, "Device status cache lookups.", ("result",)),
    "job_attempts_total": (
        COUNTER, "Finished job attempts. outcome: succeeded, retrying, failed, superseded.", ("outcome",),
    ),
    "job_recoveries_total": (COUNTER, "Jobs re-enqueued by the recovery sweep (due retries and crashed workers).", ()),
}

_SEP = "\x1f"  # separates label key from bucket/sum/count in hash fields
_last_error_logged = 0.0


def _key(name):
    return f"metrics:{name}"


def _escape(value):
    return str(value).replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def _label_key(name, labels):
    expected = REGISTRY[name][2]
    labels = labels or {}
    if set(labels) != set(expected):
        raise ValueError(f"{name} needs labels {expected}, got {sorted(labels)}")
    return ",".join(f'{k}="{_escape(labels[k])}"' for k in expected)


def _write(fn):
    global _last_error_logged
    try:
        fn()
    except Exception as e:
        now = time.time()
        if now - _last_error_logged > 60:
            _last_error_logged = now
            log.warning("could not record metric; continuing without it", extra={"error": str(e)})


def inc(name, labels=None, amount=1):
    if REGISTRY[name][0] != COUNTER:
        raise ValueError(f"{name} is not a counter")
    field = _label_key(name, labels)
    _write(lambda: redis_conn.hincrbyfloat(_key(name), field, amount))


def observe(name, value, labels=None):
    if REGISTRY[name][0] != HISTOGRAM:
        raise ValueError(f"{name} is not a histogram")
    lk = _label_key(name, labels)
    bucket = next((str(b) for b in BUCKETS if value <= b), "+Inf")

    def write():
        pipe = redis_conn.pipeline(transaction=False)
        pipe.hincrbyfloat(_key(name), f"{lk}{_SEP}{bucket}", 1)
        pipe.hincrbyfloat(_key(name), f"{lk}{_SEP}sum", value)
        pipe.hincrbyfloat(_key(name), f"{lk}{_SEP}count", 1)
        pipe.execute()

    _write(write)


class timer:
    """with metrics.timer() as t: ...; then t.seconds"""

    def __enter__(self):
        self._start = time.perf_counter()
        self.seconds = 0.0
        return self

    def __exit__(self, *exc):
        self.seconds = time.perf_counter() - self._start
        return False


# --- Reading -------------------------------------------------------------------


def read_counter(name):
    """{label_key: value}"""
    raw = redis_conn.hgetall(_key(name))
    return {k.decode(): float(v) for k, v in raw.items()}


def read_histogram(name):
    """{label_key: {"buckets": {le: cumulative count}, "sum": s, "count": n}}"""
    series = {}
    for field, value in redis_conn.hgetall(_key(name)).items():
        lk, part = field.decode().split(_SEP)
        entry = series.setdefault(lk, {"raw": {}, "sum": 0.0, "count": 0.0})
        if part == "sum":
            entry["sum"] = float(value)
        elif part == "count":
            entry["count"] = float(value)
        else:
            entry["raw"][part] = float(value)

    for entry in series.values():
        running, cumulative = 0.0, {}
        for le in [str(b) for b in BUCKETS] + ["+Inf"]:
            running += entry["raw"].get(le, 0.0)
            cumulative[le] = running
        entry["buckets"] = cumulative
        del entry["raw"]
    return series


def merge_histograms(series):
    """Combine several label sets into one histogram (e.g. all routes)."""
    merged = {"buckets": {}, "sum": 0.0, "count": 0.0}
    for entry in series:
        merged["sum"] += entry["sum"]
        merged["count"] += entry["count"]
        for le, n in entry["buckets"].items():
            merged["buckets"][le] = merged["buckets"].get(le, 0.0) + n
    return merged


def quantile(q, hist):
    """Estimate a quantile from bucket counts the way Prometheus's
    histogram_quantile does: find the bucket, interpolate linearly.
    Returns seconds, or None with no observations."""
    total = hist["count"]
    if not total:
        return None
    rank = q * total
    lower_bound, lower_count = 0.0, 0.0
    for b in BUCKETS:
        count = hist["buckets"].get(str(b), 0.0)
        if count >= rank:
            if count == lower_count:
                return b
            return lower_bound + (b - lower_bound) * (rank - lower_count) / (count - lower_count)
        lower_bound, lower_count = b, count
    return BUCKETS[-1]  # in the +Inf bucket: report the largest finite bound


_LABEL_RE = re.compile(r'(\w+)="((?:[^"\\]|\\.)*)"')
_UNESCAPE_RE = re.compile(r"\\(.)")


def labels_of(label_key):
    """'device="pdu-1",outcome="ok"' -> {"device": "pdu-1", "outcome": "ok"}"""
    return {
        k: _UNESCAPE_RE.sub(lambda m: "\n" if m.group(1) == "n" else m.group(1), v)
        for k, v in _LABEL_RE.findall(label_key)
    }


# --- Prometheus exposition -----------------------------------------------------


def _fmt(value):
    return repr(float(value)) if value != int(value) else str(int(value))


def render_prometheus(live_gauges=()):
    """Every registered metric, plus live gauges computed by the caller:
    iterable of (name, help, [(labels_dict, value), ...])."""
    lines = []
    for name, (kind, help_text, _) in REGISTRY.items():
        lines.append(f"# HELP {name} {help_text}")
        lines.append(f"# TYPE {name} {kind}")
        if kind == COUNTER:
            for lk, value in sorted(read_counter(name).items()):
                lines.append(f"{name}{{{lk}}} {_fmt(value)}" if lk else f"{name} {_fmt(value)}")
        else:
            for lk, entry in sorted(read_histogram(name).items()):
                prefix = f"{lk}," if lk else ""
                for le, n in entry["buckets"].items():
                    lines.append(f'{name}_bucket{{{prefix}le="{le}"}} {_fmt(n)}')
                suffix = f"{{{lk}}}" if lk else ""
                lines.append(f"{name}_sum{suffix} {_fmt(entry['sum'])}")
                lines.append(f"{name}_count{suffix} {_fmt(entry['count'])}")

    for name, help_text, samples in live_gauges:
        lines.append(f"# HELP {name} {help_text}")
        lines.append(f"# TYPE {name} {GAUGE}")
        for labels, value in samples:
            lk = ",".join(f'{k}="{_escape(v)}"' for k, v in labels.items())
            lines.append(f"{name}{{{lk}}} {_fmt(value)}" if lk else f"{name} {_fmt(value)}")
    return "\n".join(lines) + "\n"
