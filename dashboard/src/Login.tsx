import { useState } from "react";
import { Navigate, useNavigate } from "react-router-dom";
import { api, getSession, saveSession, type Session } from "./api";

function Login() {
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);
  const navigate = useNavigate();

  if (getSession()) {
    return <Navigate to="/" replace />;
  }

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    setError(null);
    setLoading(true);
    try {
      const session = await api<Session>("/login", { method: "POST", body: { username, password } });
      saveSession(session);
      navigate("/");
    } catch (err) {
      setError(err instanceof Error && "status" in err && err.status === 401
        ? "Incorrect username or password"
        : "Can't reach the orchestrator API. Is it running?");
      setLoading(false);
    }
  };

  return (
    <div className="login-page">
      <div className="login-card">
        <div className="login-icon">
          <svg width="28" height="28" viewBox="0 0 24 24" fill="none">
            <rect x="3" y="4" width="18" height="12" rx="2" stroke="white" strokeWidth="1.8" />
            <path d="M8 20h8M12 16v4" stroke="white" strokeWidth="1.8" strokeLinecap="round" />
          </svg>
        </div>

        <h1>Infra Automation</h1>
        <p className="subtitle">Sign in to manage your fleet</p>

        <form onSubmit={handleSubmit}>
          <input
            className="login-input"
            placeholder="Username"
            value={username}
            onChange={(e) => setUsername(e.target.value)}
            autoFocus
          />

          <input
            className="login-input"
            type="password"
            placeholder="Password"
            value={password}
            onChange={(e) => setPassword(e.target.value)}
          />

          {error && <p className="login-error">{error}</p>}

          <button className="login-button" type="submit" disabled={loading}>
            {loading ? "Signing in..." : "Sign In"}
          </button>
        </form>

        <p className="login-hint">operator / operator123 · viewer / viewer123</p>
      </div>
    </div>
  );
}

export default Login;