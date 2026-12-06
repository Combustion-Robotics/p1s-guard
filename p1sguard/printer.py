"""Read-only access to the printer's local MQTT status (port 8883).

In cloud mode on current firmware the printer rejects commands from third-party
clients but still publishes status, so we only subscribe (plus the "pushall"
request, which asks for a full status snapshot instead of deltas).
"""

import json
import logging
import secrets
import socket
import ssl
import threading
import time

import paho.mqtt.client as mqtt

log = logging.getLogger(__name__)

PORT = 8883
PUSHALL_EVERY_S = 600  # P1 firmware lags if asked much more often than every 5 min


def read_serial(ip: str) -> str:
    """The printer's TLS certificate has its serial number as the subject CN."""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    with socket.create_connection((ip, PORT), timeout=10) as raw:
        with ctx.wrap_socket(raw) as sock:
            der = sock.getpeercert(binary_form=True)
    # Minimal DER scan for commonName (OID 2.5.4.3) values; issuer comes before subject.
    names, oid, i = [], b"\x06\x03\x55\x04\x03", 0
    while (i := der.find(oid, i)) != -1:
        tag, length = der[i + 5], der[i + 6]
        if tag in (0x0C, 0x13) and length < 0x80:
            names.append(der[i + 7 : i + 7 + length].decode())
        i += 5
    if not names:
        raise RuntimeError("could not read serial from printer certificate; set printer.serial in config")
    return names[-1]


class Printer:
    def __init__(self, ip: str, access_code: str, serial: str):
        self.ip, self.serial = ip, serial
        self._state: dict = {}
        self._lock = threading.Lock()
        self.connected = False
        self._last_pushall = 0.0
        c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=f"p1s-guard-{secrets.token_hex(3)}")
        c.username_pw_set("bblp", access_code)
        c.tls_set(cert_reqs=ssl.CERT_NONE)
        c.tls_insecure_set(True)
        c.reconnect_delay_set(2, 60)
        c.on_connect, c.on_disconnect, c.on_message = self._on_connect, self._on_disconnect, self._on_message
        self._client = c

    def start(self):
        self._client.connect_async(self.ip, PORT, keepalive=60)
        self._client.loop_start()

    def _on_connect(self, client, _userdata, _flags, reason, _props):
        if reason.is_failure:
            log.warning("printer MQTT refused connection: %s", reason)
            return
        log.info("printer MQTT connected (read-only)")
        self.connected = True
        client.subscribe(f"device/{self.serial}/report")
        self.pushall()

    def _on_disconnect(self, _client, _userdata, _flags, reason, _props):
        if self.connected:
            log.warning("printer MQTT disconnected: %s", reason)
        self.connected = False

    def _on_message(self, _client, _userdata, msg):
        try:
            report = json.loads(msg.payload).get("print")
        except (ValueError, AttributeError):
            return
        if isinstance(report, dict):
            with self._lock:
                self._state.update(report)  # P1 sends deltas: merge them

    def pushall(self):
        self._last_pushall = time.monotonic()
        payload = {"pushing": {"sequence_id": "0", "command": "pushall"}}
        self._client.publish(f"device/{self.serial}/request", json.dumps(payload))

    def maybe_pushall(self):
        if self.connected and time.monotonic() - self._last_pushall > PUSHALL_EVERY_S:
            self.pushall()

    def status(self) -> dict | None:
        """Current gcode_state/layer/progress/job name, or None if we have no live status."""
        with self._lock:
            if not self.connected or "gcode_state" not in self._state:
                return None
            s = self._state
            return {
                "gcode_state": s.get("gcode_state"),
                "layer": int(s.get("layer_num") or 0),
                "percent": int(s.get("mc_percent") or 0),
                "job": s.get("subtask_name") or "",
            }
