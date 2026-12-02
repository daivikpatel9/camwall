"""In-memory ring buffer of the last log lines (redacted), for the admin
UI's Diagnostics log viewer (GET /logs on the internal API)."""

from __future__ import annotations

import logging
import re
import threading
from collections import deque

from diag import redact_text

CAM_RE = re.compile(r"\[cam:([A-Za-z0-9_-]{1,64})\]")


class LogBuffer(logging.Handler):
    def __init__(self, size: int = 400, src: str = "streamer"):
        super().__init__(level=logging.DEBUG)
        self.lines: deque = deque(maxlen=size)
        self.src = src
        self._lk = threading.Lock()

    def emit(self, record):
        try:
            msg = redact_text(record.getMessage())
            if record.exc_info and record.exc_info[1] is not None:
                msg += f" ({type(record.exc_info[1]).__name__}: {redact_text(record.exc_info[1])})"
            with self._lk:
                self.lines.append({"t": round(record.created, 3), "src": self.src, "level": record.levelname,
                                   "msg": msg[:2000]})
        except Exception:      # never break logging
            pass

    def get(self, camera: str | None = None, n: int = 400) -> list[dict]:
        with self._lk:
            lines = list(self.lines)
        if camera:
            tag = f"[cam:{camera}]"
            lines = [x for x in lines if tag in x["msg"] or camera in x["msg"]]
        return lines[-max(1, min(int(n), 2000)):]


BUFFER = LogBuffer()


def install(logger: logging.Logger, level=logging.INFO) -> LogBuffer:
    """Attach the shared buffer once (INFO and above by default)."""
    if BUFFER not in logger.handlers:
        BUFFER.setLevel(level)
        logger.addHandler(BUFFER)
    return BUFFER
