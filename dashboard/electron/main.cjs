/*
 * ELECTRON SHELL
 *
 * Runs the dashboard as a desktop app. The UI is the same React app the
 * browser gets; Electron just hosts it in its own window.
 *
 *   npm run app        build the dashboard, then open it in Electron
 *   npm run app:dev    open Electron on the Vite dev server (hot reload);
 *                      run `npm run dev` in another terminal first
 *
 * Built files are served from a private app:// scheme rather than file://.
 * file:// pages have a "null" origin, which the API's CORS policy can't
 * safely allow, and client-side routes like /devices/pdu-1 don't exist as
 * files. app://dashboard is a proper origin the API allows explicitly, and
 * unknown paths fall back to index.html so the router handles them.
 *
 * The window runs with Node disabled and context isolation and the
 * sandbox enabled: the dashboard is a plain web page and needs no access
 * to the user's machine.
 */

const { app, BrowserWindow, protocol, net, shell } = require("electron");
const path = require("node:path");
const { pathToFileURL } = require("node:url");
const fs = require("node:fs");

const DIST_DIR = path.join(__dirname, "..", "dist");
const APP_ORIGIN = "app://dashboard";
const DEV_URL = process.env.DASHBOARD_DEV_URL || "http://localhost:5173";
const isDev = process.argv.includes("--dev");

protocol.registerSchemesAsPrivileged([
  { scheme: "app", privileges: { standard: true, secure: true, supportFetchAPI: true, corsEnabled: true } },
]);

function serveBuiltDashboard() {
  protocol.handle("app", (request) => {
    const { pathname } = new URL(request.url);
    const requested = path.normalize(path.join(DIST_DIR, decodeURIComponent(pathname)));
    // Never serve anything outside the build output.
    const inside = requested === DIST_DIR || requested.startsWith(DIST_DIR + path.sep);
    const isFile = inside && fs.existsSync(requested) && fs.statSync(requested).isFile();
    const file = isFile ? requested : path.join(DIST_DIR, "index.html");
    return net.fetch(pathToFileURL(file).toString());
  });
}

function createWindow() {
  const win = new BrowserWindow({
    width: 1280,
    height: 860,
    minWidth: 800,
    minHeight: 600,
    title: "Infrastructure Automation",
    backgroundColor: "#f4f4f6",
    webPreferences: {
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: true,
    },
  });

  const startUrl = isDev ? DEV_URL : `${APP_ORIGIN}/`;
  const allowedOrigin = new URL(startUrl).origin;

  // Keep the window on the dashboard; send any other link to the browser.
  win.webContents.on("will-navigate", (event, url) => {
    if (new URL(url).origin !== allowedOrigin) {
      event.preventDefault();
      shell.openExternal(url);
    }
  });
  win.webContents.setWindowOpenHandler(({ url }) => {
    shell.openExternal(url);
    return { action: "deny" };
  });

  win.loadURL(startUrl);
}

app.whenReady().then(() => {
  if (!isDev) {
    if (!fs.existsSync(path.join(DIST_DIR, "index.html"))) {
      console.error("No dashboard build found. Run `npm run app` (builds first) or `npm run build`.");
      app.exit(1);
      return;
    }
    serveBuiltDashboard();
  }
  createWindow();

  app.on("activate", () => {
    if (BrowserWindow.getAllWindows().length === 0) createWindow();
  });
});

app.on("window-all-closed", () => {
  if (process.platform !== "darwin") app.quit();
});
