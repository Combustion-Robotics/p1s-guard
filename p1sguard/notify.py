"""Push notifications through ntfy (https://ntfy.sh)."""

import base64
import logging
import time
import urllib.error
import urllib.request

log = logging.getLogger(__name__)


def _header(value: str) -> str:
    # HTTP headers are latin-1; ntfy accepts RFC 2047 encoded words for anything else.
    if value.isascii():
        return value
    return "=?UTF-8?B?" + base64.b64encode(value.encode()).decode() + "?="


class Ntfy:
    def __init__(self, server: str, topic: str, token: str = ""):
        if not topic:
            raise ValueError("ntfy.topic is empty")
        self.url = f"{server.rstrip('/')}/{topic}"
        self.token = token

    def send(self, title: str, message: str, jpg: bytes | None = None, priority: str = "urgent", tags: str = "warning") -> bool:
        headers = {"Title": _header(title), "Priority": priority, "Tags": tags}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        if jpg:
            headers |= {"Message": _header(message), "Filename": "snapshot.jpg"}
            data, method = jpg, "PUT"
        else:
            data, method = message.encode(), "POST"
        for attempt in range(1, 4):
            try:
                req = urllib.request.Request(self.url, data=data, headers=headers, method=method)
                with urllib.request.urlopen(req, timeout=20) as resp:
                    resp.read()
                log.info("notification sent: %s", title)
                return True
            except (urllib.error.URLError, OSError) as e:
                log.warning("notification attempt %d failed: %s", attempt, e)
                time.sleep(5 * attempt)
        log.error("giving up on notification: %s", title)
        return False
