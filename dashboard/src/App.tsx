import { useEffect } from "react";
import { Navigate, Route, Routes, useNavigate } from "react-router-dom";
import FleetOverview from "./FleetOverview";
import DeviceDetail from "./DeviceDetail";
import AuditLog from "./AuditLog";
import Login from "./Login";
import RequireAuth from "./RequireAuth";
import { setSessionExpiredHandler } from "./api";
import "./App.css";

function App() {
  const navigate = useNavigate();

  useEffect(() => {
    setSessionExpiredHandler(() => navigate("/login", { replace: true }));
  }, [navigate]);

  return (
    <Routes>
      <Route path="/login" element={<Login />} />
      <Route path="/" element={<RequireAuth><FleetOverview /></RequireAuth>} />
      <Route path="/devices/:id" element={<RequireAuth><DeviceDetail /></RequireAuth>} />
      <Route path="/audit-log" element={<RequireAuth><AuditLog /></RequireAuth>} />
      <Route path="*" element={<Navigate to="/" replace />} />
    </Routes>
  );
}

export default App;
