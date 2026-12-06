"""Bambu P1/A1 chamber camera: JPEG frames over TLS on port 6000.

Protocol: send an 80-byte auth packet (four little-endian u32s 0x40, 0x3000, 0, 0,
then "bblp" and the LAN access code, each NUL-padded to 32 bytes). The printer then
streams frames, each a 16-byte header (u32 LE payload size first) followed by a JPEG.
"""

import logging
import socket
import ssl
import struct
import threading
import time

log = logging.getLogger(__name__)

PORT = 6000
MAX_FRAME_BYTES = 10_000_000


def _tls() -> ssl.SSLContext:
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE  # the printer presents a cert signed by Bambu's private CA
    return ctx


def _recv_exact(sock: ssl.SSLSocket, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise ConnectionError("camera closed the connection")
        buf += chunk
    return bytes(buf)


def iter_frames(ip: str, access_code: str, timeout: float = 15.0):
    """Yields JPEG frames until the connection drops (then raises)."""
    auth = (
        struct.pack("<IIII", 0x40, 0x3000, 0, 0)
        + b"bblp".ljust(32, b"\0")
        + access_code.encode().ljust(32, b"\0")
    )
    with socket.create_connection((ip, PORT), timeout=timeout) as raw:
        with _tls().wrap_socket(raw) as sock:
            sock.sendall(auth)
            while True:
                size = struct.unpack_from("<I", _recv_exact(sock, 16))[0]
                if not 0 < size < MAX_FRAME_BYTES:
                    raise ConnectionError(f"implausible frame size {size}")
                jpg = _recv_exact(sock, size)
                if jpg[:2] != b"\xff\xd8" or jpg[-2:] != b"\xff\xd9":
                    log.debug("skipping corrupt frame")
                    continue
                yield jpg


def grab_frame(ip: str, access_code: str) -> bytes:
    return next(iter_frames(ip, access_code))


class Camera(threading.Thread):
    """Keeps a connection open in the background and holds only the newest frame."""

    def __init__(self, ip: str, access_code: str):
        super().__init__(daemon=True, name="camera")
        self.ip, self.access_code = ip, access_code
        self._cond = threading.Condition()
        self._jpg: bytes | None = None
        self._seq = 0
        self.last_frame_at = 0.0  # time.monotonic() of the newest frame
        self.connected = False

    def run(self):
        backoff, warned = 2, False
        while True:
            try:
                for jpg in iter_frames(self.ip, self.access_code):
                    if not self.connected:
                        log.info("camera connected")
                        self.connected, backoff, warned = True, 2, False
                    with self._cond:
                        self._jpg, self._seq = jpg, self._seq + 1
                        self.last_frame_at = time.monotonic()
                        self._cond.notify_all()
            except Exception as e:  # noqa: BLE001 - any failure means reconnect
                if self.connected or not warned:
                    log.warning("camera unavailable: %s", e)
                    warned = True
                self.connected = False
            time.sleep(backoff)
            backoff = min(backoff * 2, 60)

    def latest(self) -> bytes | None:
        with self._cond:
            return self._jpg

    def wait_frame(self, after_seq: int, timeout: float) -> tuple[int, bytes] | None:
        """Returns (seq, jpeg) for a frame newer than after_seq, or None on timeout."""
        with self._cond:
            if self._cond.wait_for(lambda: self._seq > after_seq, timeout):
                return self._seq, self._jpg
            return None
