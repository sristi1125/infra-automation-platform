import { useState } from "react";
import { useNavigate, useParams } from "react-router-dom";
import { api, getSession } from "./api";
import { usePolling } from "./usePolling";
import { AccountBar, StatusBadge } from "./ui";
import { jobLabel, jobTone, type Job } from "./jobs";

interface Device {
  id: string;
  name: string;
  type: string;
  power: string;
  health: string;
  firmware_version: string;
  firmware_status: string;
}

const UPGRADING = ["updating", "verifying"];

function DeviceDetail() {
  const { id } = useParams();
  const navigate = useNavigate();
  const canAct = getSession()?.role === "operator";

  const [device, setDevice] = useState<Device | null>(null);
  const [jobs, setJobs] = useState<Job[]>([]);
  const [error, setError] = useState<string | null>(null);
  const [message, setMessage] = useState<{ text: string; tone: "info" | "error" } | null>(null);
  const [busy, setBusy] = useState(false);
  const [targetVersion, setTargetVersion] = useState("");

  const load = async () => {
    try {
      const [status, history] = await Promise.all([
        api<Device>(`/devices/${id}/status`),
        api<Job[]>(`/devices/${id}/jobs?limit=8`),
      ]);
      setDevice(status);
      setJobs(history);
      setError(null);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    }
  };
  usePolling(load, 2000, [id]);

  // Run an action, show what happened, and refresh right away.
  const act = async (pending: string, run: () => Promise<string>) => {
    setBusy(true);
    setMessage({ text: pending, tone: "info" });
    try {
      setMessage({ text: await run(), tone: "info" });
    } catch (err) {
      setMessage({ text: err instanceof Error ? err.message : String(err), tone: "error" });
    } finally {
      setBusy(false);
      load();
    }
  };

  const togglePower = () => {
    if (!device) return;
    const power = device.power === "on" ? "off" : "on";
    act("Working…", async () => {
      const updated = await api<Device>(`/devices/${id}/power`, { method: "POST", body: { power } });
      return `Power turned ${updated.power}`;
    });
  };

  const reset = () =>
    act("Resetting…", async () => {
      await api(`/devices/${id}/reset`, { method: "POST" });
      return "Reset complete";
    });

  const upgrade = (e: React.FormEvent) => {
    e.preventDefault();
    const version = targetVersion.trim();
    if (!version) return;
    act(`Starting upgrade to ${version}…`, async () => {
      await api<Job>(`/devices/${id}/firmware`, { method: "POST", body: { target_version: version } });
      setTargetVersion("");
      return `Upgrade to ${version} queued. A worker will pick it up.`;
    });
  };

  if (!device) {
    return (
      <div className="app">
        <p className={`status-text ${error ? "error-text" : ""}`}>{error ?? "Loading…"}</p>
      </div>
    );
  }

  const activeJob = jobs.find((j) => j.status === "pending" || j.status === "running");
  const upgrading = UPGRADING.includes(device.firmware_status);

  return (
    <div className="app">
      <AccountBar />
      <button className="back-link" onClick={() => navigate("/")}>
        ← Back to Fleet
      </button>

      <header className="page-header">
        <h1>{device.name}</h1>
        <p className="subtitle">
          {device.id} · {device.type.toUpperCase()}
          <span className="live-dot" title="Refreshes every 2 seconds" />
        </p>
        {error && <p className="inline-error">Lost connection to the device ({error}); retrying…</p>}
      </header>

      <div className="detail-panel">
        <div className="detail-row">
          <span className="detail-label">Health</span>
          <StatusBadge label={device.health} tone={device.health === "healthy" ? "good" : "bad"} />
        </div>
        <div className="detail-row">
          <span className="detail-label">Power</span>
          <StatusBadge label={device.power} tone={device.power === "on" ? "good" : "neutral"} />
        </div>
        <div className="detail-row">
          <span className="detail-label">Firmware</span>
          <span className="detail-value">{device.firmware_version}</span>
        </div>
        <div className="detail-row">
          <span className="detail-label">Firmware status</span>
          {upgrading ? (
            <StatusBadge label={`${device.firmware_status}…`} tone="busy" />
          ) : (
            <span className="detail-value">{device.firmware_status}</span>
          )}
        </div>
      </div>

      {canAct ? (
        <>
          <div className="action-buttons">
            <button className="btn btn-primary" onClick={togglePower} disabled={busy}>
              Turn {device.power === "on" ? "Off" : "On"}
            </button>
            <button className="btn btn-secondary" onClick={reset} disabled={busy}>
              Reset
            </button>
          </div>

          <form className="upgrade-form" onSubmit={upgrade}>
            <input
              className="text-input"
              placeholder="Target firmware version, e.g. 16.11.0001"
              value={targetVersion}
              onChange={(e) => setTargetVersion(e.target.value)}
              disabled={busy || !!activeJob}
            />
            <button className="btn btn-primary" type="submit" disabled={busy || !!activeJob || !targetVersion.trim()}>
              Upgrade firmware
            </button>
          </form>
          {activeJob && <p className="hint">An upgrade is in progress; one job per device at a time.</p>}
        </>
      ) : (
        <p className="hint">You're signed in as a viewer, which is read-only. Sign in as an operator to make changes.</p>
      )}

      {message && <p className={`action-message ${message.tone === "error" ? "error-text" : ""}`}>{message.text}</p>}

      <h3 className="section-title">Job history</h3>
      {jobs.length === 0 ? (
        <p className="hint">No jobs yet for this device.</p>
      ) : (
        <div className="audit-table">
          <div className="audit-row jobs-row audit-header-row">
            <span>Started</span>
            <span>Target</span>
            <span>Attempts</span>
            <span>Status</span>
          </div>
          {jobs.map((job) => (
            <div key={job.id} className="audit-row jobs-row" title={job.error ?? undefined}>
              <span className="audit-time">{new Date(job.created_at).toLocaleTimeString()}</span>
              <span>{job.params.target_version ?? "—"}</span>
              <span>{job.attempts} / {job.max_attempts}</span>
              <StatusBadge label={jobLabel(job)} tone={jobTone(job.status)} />
            </div>
          ))}
        </div>
      )}
    </div>
  );
}

export default DeviceDetail;
