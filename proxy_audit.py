"""Append-only JSONL audit sink. Errors reach the caller instead of being swallowed.

Each write is flushed to the OS; this is not a power-loss durability guarantee.
One Proxy process owns the file. No device operations or HTTP calls live here.
"""
import json
from pathlib import Path
from threading import RLock


class AuditWriteError(RuntimeError):
    pass


class JsonlAudit:
    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = RLock()
        self._file = self.path.open("a", encoding="utf-8")
        self._failed = False

    def __call__(self, event):
        line = json.dumps(event, ensure_ascii=False, allow_nan=False) + "\n"
        with self._lock:
            if self._failed:
                raise AuditWriteError("Audit sink is unavailable until restart.")
            try:
                self._file.write(line)
                self._file.flush()
            except Exception:
                # A partial write may have damaged the current line. Never
                # approve later actions by appending into that incomplete row.
                self._failed = True
                raise AuditWriteError("Audit write failed; restart with a writable log.") from None

    def close(self):
        with self._lock:
            self._file.close()
