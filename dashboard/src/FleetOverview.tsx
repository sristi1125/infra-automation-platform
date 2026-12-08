import { useState } from "react";
import { useNavigate } from "react-router-dom";
import { api } from "./api";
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

interface DeviceSummaryEntry {
  device: Device;
  latest_job: Job | null;
  circuit: "closed" | "open" | "half_open";
}

const CIRCUIT_LABELS: Record<DeviceSummaryEntry["circuit"], string> = {
  closed: "ok",
  open: "paused",
  half_open: "testing",
};

const UPGRADING = ["updating", "verifying"];

function FleetOverview() {
  const [devices, setDevices] = useState<DeviceSummaryEntry[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  const navigate = useNavigate();

  usePolling(async () => {
    try {
      setDevices(await api<DeviceSummaryEntry[]>("/devices/summary"));
      setError(null);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    }
  }, 2000);

  if (!devices) {
    return (
      <div className="app">
        <p className={`status-text ${error ? "error-text" : ""}`}>{error ?? "Loading devices..."}</p>
      </div>
    );
  }

  const upgrading = devices.filter((e) => UPGRADING.includes(e.device.firmware_status)).length;
  const activeJobs = devices.filter((e) => e.latest_job && ["pending", "running"].includes(e.latest_job.status)).length;
  const paused = devices.filter((e) => e.circuit !== "closed").length;

  return (
    <div className="app">
      <AccountBar />
      <header className="page-header">
        <div className="header-top">
          <h1>Fleet Overview</h1>
          <button className="link-button" onClick={() => navigate("/audit-log")}>
            View Audit Log →
          </button>
        </div>
        <p className="subtitle">
          {devices.length} devices · {activeJobs} active {activeJobs === 1 ? "job" : "jobs"} · {upgrading} upgrading
          {paused > 0 && <span className="subtitle-alert"> · {paused} paused</span>}
          <span className="live-dot" title="Refreshes every 2 seconds" />
        </p>
        {error && <p className="inline-error">Lost connection to the API ({error}); retrying…</p>}
      </header>

      <div className="device-grid">
        {devices.map((entry) => (
          <div
            key={entry.device.id}
            className={`device-card ${entry.circuit === "open" ? "device-card-paused" : ""}`}
            onClick={() => navigate(`/devices/${entry.device.id}`)}
            style={{ cursor: "pointer" }}
          >
            <div className="card-top">
              <h2>{entry.device.name}</h2>
              <StatusBadge
                label={entry.device.health}
                tone={entry.device.health === "healthy" ? "good" : "bad"}
              />
            </div>

            <p className="card-type">{entry.device.type.toUpperCase()}</p>

            <div className="card-details">
              <div className="detail-row">
                <span className="detail-label">Power</span>
                <StatusBadge
                  label={entry.device.power}
                  tone={entry.device.power === "on" ? "good" : "neutral"}
                />
              </div>
              <div className="detail-row">
                <span className="detail-label">Firmware</span>
                {UPGRADING.includes(entry.device.firmware_status) ? (
                  <StatusBadge label={`${entry.device.firmware_status}…`} tone="busy" />
                ) : (
                  <span className="detail-value">{entry.device.firmware_version}</span>
                )}
              </div>
              {entry.circuit !== "closed" && (
                <div
                  className="detail-row"
                  title="Too many recent failures: the system is pausing requests to this device and will retry automatically."
                >
                  <span className="detail-label">Commands</span>
                  <StatusBadge
                    label={CIRCUIT_LABELS[entry.circuit]}
                    tone={entry.circuit === "open" ? "bad" : "neutral"}
                  />
                </div>
              )}
              {entry.latest_job && (
                <div className="detail-row" title={entry.latest_job.error ?? undefined}>
                  <span className="detail-label">Last job</span>
                  <StatusBadge label={jobLabel(entry.latest_job)} tone={jobTone(entry.latest_job.status)} />
                </div>
              )}
            </div>
          </div>
        ))}
      </div>
    </div>
  );
}

export default FleetOverview;
