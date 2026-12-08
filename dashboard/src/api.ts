// Every API call goes through here, authenticated with the session token
// from /login. The dashboard never holds an API key: what you can do is
// decided by the role of the account you signed in with.

// Where the API lives. Override at build time, e.g. when the API is
// deployed: VITE_API_URL=https://api.example.com npm run build
export const API_URL: string = import.meta.env.VITE_API_URL ?? "http://localhost:5000";

export interface Session {
  token: string;
  username: string;
  role: "operator" | "viewer";
}

export function getSession(): Session | null {
  const token = sessionStorage.getItem("sessionToken");
  const username = sessionStorage.getItem("username");
  const role = sessionStorage.getItem("role");
  if (!token || !username || (role !== "operator" && role !== "viewer")) return null;
  return { token, username, role };
}

export function saveSession(session: Session) {
  sessionStorage.setItem("sessionToken", session.token);
  sessionStorage.setItem("username", session.username);
  sessionStorage.setItem("role", session.role);
}

export function clearSession() {
  sessionStorage.removeItem("sessionToken");
  sessionStorage.removeItem("username");
  sessionStorage.removeItem("role");
}

export class ApiError extends Error {
  status: number;
  constructor(message: string, status: number) {
    super(message);
    this.status = status;
  }
}

// Called when the API says the session is no longer valid (expired or
// logged out elsewhere). App.tsx points this at a redirect to /login.
let onSessionExpired: () => void = () => {};
export function setSessionExpiredHandler(handler: () => void) {
  onSessionExpired = handler;
}

export async function api<T>(path: string, init: { method?: string; body?: unknown } = {}): Promise<T> {
  const headers: Record<string, string> = {};
  const token = getSession()?.token;
  if (token) headers["X-Session-Token"] = token;
  if (init.body !== undefined) headers["Content-Type"] = "application/json";

  const res = await fetch(`${API_URL}${path}`, {
    method: init.method ?? "GET",
    headers,
    body: init.body !== undefined ? JSON.stringify(init.body) : undefined,
  });

  if (res.status === 401 && path !== "/login") {
    clearSession();
    onSessionExpired();
  }
  const data = await res.json().catch(() => ({}));
  if (!res.ok) {
    throw new ApiError(data.error ?? `Request failed (${res.status})`, res.status);
  }
  return data as T;
}
