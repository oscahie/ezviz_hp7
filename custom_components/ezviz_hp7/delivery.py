"""Diagnostic-only delivery timeline. Never store payloads, serials or raw IDs."""
from __future__ import annotations

from collections import deque
from contextvars import ContextVar
from datetime import datetime, timezone
from hashlib import sha256
import json
import logging
import os
from pathlib import Path
import re
from threading import Lock
from time import monotonic
from uuid import uuid4

_LOGGER = logging.getLogger(__name__)
_MAX_BYTES = 8 * 1024 * 1024
_FILE_LOCK = Lock()
# Scoped to the refresh task, including its synchronous HA entity callbacks.
CYCLE = ContextVar("hp7_cycle", default=None)
CAUSE = ContextVar("hp7_cause", default=None)


def stamp():
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def fingerprint(value):
    if not isinstance(value, (str, int)) or not value:
        return None
    return sha256(str(value).encode("utf-8", "replace")).hexdigest()[:16]


def local_time(value):
    if isinstance(value, str) and re.fullmatch(r"\d{4}-\d\d-\d\d[ T+]\d\d:\d\d:\d\d", value):
        return value.replace("+", " ")
    return None


def code(value):
    if isinstance(value, (str, int)) and re.fullmatch(r"[0-9]{1,9}", str(value)):
        return int(value)
    return None


def mark(**fields):
    cycle = CYCLE.get()
    if cycle is not None:
        cycle.update(fields)


def published(entity, record=None):
    cycle = CYCLE.get()
    if cycle is not None:
        row = {"entity": entity, "at": stamp()}
        if isinstance(record, dict):
            row.update(alarm_id=fingerprint(record.get("alarmId")),
                       alarm_local=local_time(record.get("alarmStartTimeStr")))
        cycle.setdefault("published", []).append(row)


def _append(path, rows):
    """Off-loop, serialized across reloads. Maximum four files of ~8 MiB."""
    with _FILE_LOCK:
        for row in rows:
            if path.exists() and path.stat().st_size >= _MAX_BYTES:
                for n in (3, 2, 1):
                    old = Path(f"{path}.{n-1}") if n > 1 else path
                    if old.exists():
                        old.replace(f"{path}.{n}")
            fd = os.open(path, os.O_APPEND | os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, "a", encoding="utf-8") as file:
                file.write(json.dumps(row, separators=(",", ":")) + "\n")


class Timeline:
    """One bounded queue per entry. Diagnostic errors never stop delivery."""

    def __init__(self, hass, serial):
        self.hass = hass
        self.path = Path(hass.config.path(f".ezviz_hp7_delivery_{fingerprint(serial)}.jsonl"))
        self.run = uuid4().hex[:12]
        self.pending = deque(maxlen=256)
        self.recent = deque(maxlen=100)
        self.events = deque(maxlen=50)
        self.writing = False
        self.dropped = 0
        self.write_error = None
        self.last_received = self.last_accepted = None
        self.status = lambda: {"mode": "starting"}

    def health(self):
        try:
            return {**self.status(), "last_received": self.last_received,
                    "last_accepted": self.last_accepted}
        except Exception:
            return {"mode": "unknown"}

    def emit(self, kind, **fields):
        """May be called from MQTT or HA. Preserve the producer's timestamp."""
        row = {"at": stamp(), "run": self.run, "kind": kind, **fields}
        try:
            self.hass.loop.call_soon_threadsafe(self._enqueue, row)
        except RuntimeError:
            pass  # Loop already closed at shutdown.

    def _enqueue(self, row):
        if row["kind"] == "push":
            self.last_received = row["at"]
            if row["accepted"]:
                self.last_accepted = row["at"]
        self.recent.append(row)
        if row["kind"] not in ("refresh", "health") or row.get("published"):
            self.events.append(row)
        if len(self.pending) == self.pending.maxlen:
            self.dropped += 1
        self.pending.append(row)
        if not self.writing:
            self.writing = True
            self.hass.async_create_task(self._flush())

    async def _flush(self):
        try:
            while self.pending:
                rows = list(self.pending)
                self.pending.clear()
                try:
                    await self.hass.async_add_executor_job(_append, self.path, rows)
                    self.write_error = None
                except Exception as exc:
                    self.dropped += len(rows)
                    if not self.write_error:
                        _LOGGER.warning("HP7 delivery log unavailable (%s)", type(exc).__name__)
                    self.write_error = type(exc).__name__
        finally:
            self.writing = False

    def snapshot(self):
        return {"run": self.run, "health": self.health(), "write_error": self.write_error,
                "dropped": self.dropped, "pending": len(self.pending),
                "events": list(self.events), "recent": list(self.recent)}


def push_info(message, transport, accepted):
    ext = message.get("ext")
    ext = ext if isinstance(ext, dict) else {}
    return dict(push_ref=uuid4().hex[:12], transport=transport, accepted=accepted,
                message_id=fingerprint(ext.get("msgId") or message.get("msgId")),
                call_id=fingerprint(ext.get("calling_id")), event_local=local_time(ext.get("time")),
                alert=code(ext.get("alert_type_code")), sound=code(message.get("soundType")),
                push_type=code(message.get("pushType")))


def elapsed(start):
    return round((monotonic() - start) * 1000, 3)
