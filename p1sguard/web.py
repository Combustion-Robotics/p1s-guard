"""Tiny web UI (stdlib only): live camera, status, score history, alerts, saved frames, logs, settings.

No authentication and no HTTPS: it is meant for your LAN (or a VPN such as WireGuard) only.
It never sends the printer access code or ntfy token back out, but anyone who can reach it
can change them.
"""

import json
import logging
import re
import socket
import threading
import time
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from . import config as C
from .discovery import Discovery

log = logging.getLogger(__name__)

INDEX = (Path(__file__).parent / "index.html").read_bytes()
FRAME_NAME = re.compile(r"^[\w.\-]+\.jpg$")
FRAME_SCORES = re.compile(r"_pg(?P<pg>[\d.]+)(?:_ob(?P<ob>[\d.]+))?\.jpg$")


class LogBuffer(logging.Handler):
    """Keeps the last N formatted log lines in memory for the UI."""

    def __init__(self, size: int = 500):
        super().__init__()
        self.lines: deque[str] = deque(maxlen=size)
        self.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s", "%m-%d %H:%M:%S"))

    def emit(self, record):
        try:
            self.lines.append(self.format(record))
        except Exception:  # noqa: BLE001
            self.handleError(record)


class Shared:
    """State the detector loop publishes and the web UI reads."""

    def __init__(self):
        self._lock = threading.Lock()
        self._data: dict = {"started": time.time()}
        self._history: deque = deque(maxlen=900)
        self._alerts: deque = deque(maxlen=20)

    def update(self, **values):
        with self._lock:
            self._data.update(values)

    def add_score(self, pg: float, ob_smoothed: float | None):
        with self._lock:
            self._history.append([round(time.time(), 1), round(pg, 4), None if ob_smoothed is None else round(ob_smoothed, 4)])

    def add_alert(self, title: str, message: str, sent: bool):
        with self._lock:
            self._alerts.appendleft({"time": time.time(), "title": title, "message": message, "sent": sent})

    def dump(self) -> dict:
        with self._lock:
            return dict(self._data, now=time.time(), history=list(self._history), alerts=list(self._alerts))


def list_frames(frames_dir: Path, limit: int = 60) -> list[dict]:
    if not frames_dir.is_dir():
        return []
    out = []
    for f in sorted(frames_dir.glob("*.jpg"), reverse=True)[:limit]:
        m = FRAME_SCORES.search(f.name)
        out.append({
            "name": f.name,
            "time": f.stat().st_mtime,
            "pg": float(m["pg"]) if m else None,
            "ob": float(m["ob"]) if m and m["ob"] else None,
        })
    return out


def start(bind: str, port: int, shared: Shared, camera, logbuf: LogBuffer, frames_dir: Path, send_test, rearm,
          config_path: Path, restart, discovery: Discovery | None = None):
    """camera may be None (setup mode). restart() is called after settings are saved."""
    if discovery is None:
        discovery = Discovery()
        discovery.start()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):  # keep the journal clean
            pass

        def _send(self, body: bytes, ctype: str, cache: bool = False):
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "max-age=86400" if cache else "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, obj):
            self._send(json.dumps(obj).encode(), "application/json")

        def do_GET(self):
            path = self.path.split("?", 1)[0]
            if path == "/":
                return self._send(INDEX, "text/html; charset=utf-8")
            if path == "/api/status":
                return self._json(shared.dump())
            if path == "/api/logs":
                return self._json(list(logbuf.lines))
            if path == "/api/frames":
                return self._json(list_frames(frames_dir))
            if path == "/api/config":
                return self._json(C.redacted(C.load(config_path)))
            if path == "/api/discover":
                return self._json({"printers": discovery.printers(), "error": discovery.error})
            if path == "/snapshot.jpg":
                jpg = camera.latest() if camera else None
                return self._send(jpg, "image/jpeg") if jpg else self.send_error(503, "no camera frame yet")
            if path == "/stream.mjpg":
                return self._stream() if camera else self.send_error(503, "camera not configured")
            if path.startswith("/frames/"):
                name = path[len("/frames/"):]
                if FRAME_NAME.match(name) and (frames_dir / name).is_file():
                    return self._send((frames_dir / name).read_bytes(), "image/jpeg", cache=True)
            self.send_error(404)

        def do_POST(self):
            if self.path == "/api/test-notify":
                threading.Thread(target=send_test, daemon=True, name="test-notify").start()
                return self._json({"ok": True})
            if self.path == "/api/rearm":
                rearm()
                return self._json({"ok": True})
            if self.path == "/api/config":
                return self._save_config()
            self.send_error(404)

        def _save_config(self):
            # A JSON content type makes browsers send a CORS preflight first, which we never
            # answer, so another website open in your browser can't change settings.
            if self.headers.get("Content-Type", "").split(";")[0].strip() != "application/json":
                return self.send_error(415, "expected application/json")
            try:
                update = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)))
                C.apply_update(config_path, update)
            except (ValueError, TypeError, AttributeError) as e:
                self.send_response(400)
                body = json.dumps({"ok": False, "error": str(e)}).encode()
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                return self.wfile.write(body)
            log.info("settings saved from the web UI; restarting")
            self._json({"ok": True})
            threading.Timer(1.0, restart).start()

        def _stream(self):
            self.connection.settimeout(30)
            self.send_response(200)
            self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            seq = 0
            try:
                while True:
                    got = camera.wait_frame(seq, 30)
                    if got is None:
                        continue
                    seq, jpg = got
                    self.wfile.write(b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: %d\r\n\r\n" % len(jpg) + jpg + b"\r\n")
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, socket.timeout, OSError):
                pass

    class Server(ThreadingHTTPServer):
        daemon_threads = True

        def handle_error(self, request, client_address):
            # Browsers drop connections (tab closed, image cancelled); not worth a traceback.
            import sys
            if not isinstance(sys.exc_info()[1], (BrokenPipeError, ConnectionResetError, socket.timeout)):
                super().handle_error(request, client_address)

    server = Server((bind, port), Handler)
    threading.Thread(target=server.serve_forever, daemon=True, name="web").start()
    log.info("web UI listening on http://%s:%d/", socket.gethostname() if bind in ("", "0.0.0.0") else bind, port)
    return server
