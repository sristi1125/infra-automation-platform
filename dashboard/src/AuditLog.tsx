import { useState } from "react";
import { useNavigate } from "react-router-dom";
import { api } from "./api";
import { usePolling } from "./usePolling";
import { AccountBar, StatusBadge } from "./ui";

interface AuditEntry {
  id: number;
  actor: string;
  action: string;
  device_id: string | null;
  details: Record<string, unknown> | null;
  result: string;
  created_at: string;
}

function describe(entry: AuditEntry): string {
  const d = entry.details ?? {};
  if (entry.action === "firmware_upgrade" && d.target_version) return `firmware → ${d.target_version}`;
  if (entry.action === "set_power" && d.power) return `power ${d.power}`;
  return entry.action.replace("_", " ");
}

function AuditLog() {
  const [entries, setEntries] = useState<AuditEntry[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  const navigate = useNavigate();

  usePolling(async () => {
    try {
      setEntries(await api<AuditEntry[]>("/audit-log"));
      setError(null);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    }
  }, 3000);

  if (!entries) {
    return (
      <div className="app">
        <p className={`status-text ${error ? "error-text" : ""}`}>{error ?? "Loading audit log..."}</p>
      </div>
    );
  }

  return (
    <div className="app">
      <AccountBar />
      <button className="back-link" onClick={() => navigate("/")}>
        ← Back to Fleet
      </button>

      <header className="page-header">
        <h1>Audit Log</h1>
        <p className="subtitle">
          {entries.length} recorded actions: who did what, to which device, and what happened
          <span className="live-dot" title="Refreshes every 3 seconds" />
        </p>
      </header>

      <div className="audit-table">
        <div className="audit-row audit-header-row">
          <span>Time</span>
          <span>Who</span>
          <span>Action</span>
          <span>Device</span>
          <span>Result</span>
        </div>
        {entries.map((entry) => (
          <div key={entry.id} className="audit-row">
            <span className="audit-time">{new Date(entry.created_at).toLocaleString()}</span>
            <span>{entry.actor}</span>
            <span>{describe(entry)}</span>
            <span>{entry.device_id || "—"}</span>
            <StatusBadge
              label={entry.result}
              tone={entry.result === "success" || entry.result === "started" ? "good" : "bad"}
            />
          </div>
        ))}
      </div>
    </div>
  );
}

export default AuditLog;
