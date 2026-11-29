"""Read-only projection of the proxy's existing JSONL decision audit."""

from collections import OrderedDict
import json
from pathlib import Path
from threading import Lock


class DecisionFeed:
    """Poll independently of the control lock; retain bounded summaries per source."""

    batch = 2 * 1024 * 1024
    backlog = 8 * batch
    limit = 60

    def __init__(self, path, process_id):
        self.path = Path(path) if path is not None else None
        self.process_id = process_id
        self.lock = Lock()
        self.rows = {"agent": OrderedDict(), "automatic": OrderedDict()}
        self.offset = 0
        self.partial = b""
        self.skip_line = False
        self.incomplete = False

    def _clear(self):
        for items in self.rows.values():
            items.clear()
        self.partial = b""
        self.skip_line = False

    def snapshot(self):
        with self.lock:
            state = "unavailable"
            if self.path:
                try:
                    with self.path.open("rb") as stream:
                        end = stream.seek(0, 2)
                        if end < self.offset or end - self.offset > self.backlog:
                            self._clear()
                            self.offset = max(0, end - self.backlog)
                            self.skip_line = self.offset > 0
                            self.incomplete = True
                        stream.seek(self.offset)
                        chunk = stream.read(min(end - self.offset, self.batch))
                    self.offset += len(chunk)
                    self._consume(chunk)
                    state = "catching_up" if self.offset < end else "live"
                except OSError:
                    pass
            # Row updates replace dictionaries. Serialization happens outside the reader lock.
            return {"feed_status": state, "incomplete": self.incomplete,
                    "rows": sorted((row for items in self.rows.values() for row in items.values()),
                                   key=lambda row: row["at"], reverse=True)}

    def _consume(self, chunk):
        if not chunk:
            return
        lines = (self.partial + chunk).split(b"\n")
        self.partial = lines.pop()
        for line in lines:
            if self.skip_line:
                self.skip_line = False
                continue
            try:
                event = json.loads(line)
                if isinstance(event, dict) and event.get("process_id") == self.process_id:
                    self._record(event)
            except (ValueError, TypeError, AttributeError, KeyError):
                self.incomplete = True
        if len(self.partial) > self.batch * 2:
            self.partial = b""
            self.skip_line = self.incomplete = True

    def _record(self, event):
        kind, rid, source = event.get("event"), event.get("request_id"), event.get("source")
        if not isinstance(rid, str) or source not in self.rows:
            return
        items = self.rows[source]
        cmd = event.get("command") or {}
        row = items.get(rid)
        if row is None:
            if kind not in ("request_received", "proxy_command"):
                return
            row = {"id": rid, "source": source, "at": event["logged_at"], "name": cmd["name"],
                   "value": cmd["value"], "episode": None, "b": None, "c": None, "result": None}
            if len(items) >= self.limit:
                items.popitem(last=False)
        if kind == "request_context":
            row = {**row, "episode": event.get("episode_id")}
        elif kind == "b_review" and cmd.get("name") == row["name"] and cmd.get("value") == row["value"]:
            card = event["assessment"]
            row = {**row, "b": {k: card.get(k) for k in ("block", "trust_level", "tags", "p_occ")},
                   "episode": event.get("episode_id")}
        elif kind in ("c_allow", "c_intercept") and cmd.get("name") == row["name"] and cmd.get("value") == row["value"]:
            row = {**row, "c": {k: event.get(k) for k in ("decision", "reason_code", "reason", "actions")}}
        elif kind == "proxy_command":
            result = event["result"]
            brief = {k: result.get(k) for k in ("status", "decision", "reason", "feedback", "audit_warning")}
            brief["replacements"] = [{k: action.get(k) for k in ("name", "value", "status", "reason", "feedback")}
                                     for action in result.get("replacement_results", [])]
            row = {**row, "result": brief}
        items[rid] = row
