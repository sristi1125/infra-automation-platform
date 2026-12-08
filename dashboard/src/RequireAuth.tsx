import { Navigate } from "react-router-dom";
import type { ReactNode } from "react";
import { getSession } from "./api";

// Pages behind this need a signed-in session; otherwise, go sign in.
function RequireAuth({ children }: { children: ReactNode }) {
  return getSession() ? <>{children}</> : <Navigate to="/login" replace />;
}

export default RequireAuth;
