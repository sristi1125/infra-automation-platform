import { useNavigate } from "react-router-dom";
import { api, clearSession, getSession } from "./api";
import type { Tone } from "./jobs";

export function StatusBadge({ label, tone }: { label: string; tone: Tone }) {
  return <span className={`badge badge-${tone}`}>{label}</span>;
}

// Who's signed in, with a way out. Shown at the top of every page.
export function AccountBar() {
  const navigate = useNavigate();
  const session = getSession();
  if (!session) return null;

  const signOut = async () => {
    try {
      await api("/logout", { method: "POST" });
    } finally {
      clearSession();
      navigate("/login");
    }
  };

  return (
    <div className="account-bar">
      <span>
        Signed in as <strong>{session.username}</strong>
        <span className={`role-chip role-${session.role}`}>{session.role}</span>
      </span>
      <button className="link-button" onClick={signOut}>Sign out</button>
    </div>
  );
}
