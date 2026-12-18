"""Finds Bambu printers on the LAN: they broadcast SSDP NOTIFY packets to UDP port 2021.

Each packet carries the IP (Location), serial (USN), model code and the printer's name.
"""

import logging
import socket
import threading
import time

log = logging.getLogger(__name__)

PORT = 2021
MODELS = {  # DevModel code -> name, and whether its camera uses the port-6000 JPEG stream we read
    "C11": ("P1P", True), "C12": ("P1S", True),
    "N1": ("A1 mini", True), "N2S": ("A1", True),
    "BL-P001": ("X1 Carbon", False), "BL-P002": ("X1", False), "C13": ("X1E", False),
}


class Discovery(threading.Thread):
    def __init__(self):
        super().__init__(daemon=True, name="discovery")
        self._found: dict[str, dict] = {}
        self._lock = threading.Lock()
        self.error = ""

    def run(self):
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            if hasattr(socket, "SO_REUSEPORT"):
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
            sock.bind(("", PORT))
        except OSError as e:
            self.error = f"can't listen on UDP {PORT}: {e}"
            log.warning("printer discovery off: %s", self.error)
            return
        while True:
            data, (src, _) = sock.recvfrom(4096)
            h = {}
            for line in data.decode(errors="replace").splitlines():
                k, sep, v = line.partition(":")
                if sep:
                    h[k.strip().lower()] = v.strip()
            if "bambulab" not in h.get("nt", ""):
                continue
            code = h.get("devmodel.bambu.com", "")
            model, supported = MODELS.get(code, (code or "unknown", False))
            with self._lock:
                self._found[h.get("usn") or src] = {
                    "ip": h.get("location") or src,
                    "serial": h.get("usn", ""),
                    "name": h.get("devname.bambu.com", ""),
                    "model": model,
                    "supported": supported,
                    "seen": time.time(),
                }

    def printers(self) -> list[dict]:
        cutoff = time.time() - 600
        with self._lock:
            return sorted((p for p in self._found.values() if p["seen"] > cutoff), key=lambda p: p["ip"])

    def find(self, serial: str, max_age: float = 120) -> str | None:
        """Current IP of the printer with this serial, if it announced itself recently."""
        cutoff = time.time() - max_age
        with self._lock:
            p = self._found.get(serial)
            return p["ip"] if p and p["seen"] > cutoff else None
