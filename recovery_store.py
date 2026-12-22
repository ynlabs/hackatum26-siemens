"""One local checkpoint per simulated Controller. Never stores authorization or commands to replay."""

import fcntl
import json
import os
from pathlib import Path
import sqlite3
from time import time

from c_safety_decision.kernel import Command, number
from delivery_watch import Delivery


class RecoveryStore:
    """Hold the local writer lease for the process lifetime, including startup.

    Only ProxyRuntime serializes checkpoints. SQLite commits the entire small
    state (at most one outstanding target per device) in one transaction.
    """

    def __init__(self, path, controller):
        self.path = Path(path).resolve()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.controller = controller.rstrip("/")
        # 独立锁文件不随 SQLite 的事务切换。进程退出后操作系统释放锁。
        self._lease = self.path.with_name(self.path.name + ".lock").open("a+b")
        self._db = None
        try:
            try:
                fcntl.flock(self._lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise RuntimeError("Another proxy owns this recovery store.") from None
            new = not self.path.exists()
            initialized = os.fstat(self._lease.fileno()).st_size > 0
            if new and initialized:
                raise ValueError("Recovery database disappeared. Restore the checkpoint before restarting.")
            self._db = sqlite3.connect(self.path, timeout=1, check_same_thread=False)
            self._identity = self.path.stat()
            self._db.execute("PRAGMA synchronous=FULL")
            if new:
                self._db.execute("CREATE TABLE checkpoint "
                                 "(id INTEGER PRIMARY KEY CHECK(id=1), body TEXT NOT NULL)")
                self.save(None, {}, {}, 0.)
            elif self._db.execute("SELECT COUNT(*) FROM checkpoint").fetchone()[0] != 1:
                raise ValueError("Missing recovery checkpoint. Check the existing database.")
            # 同一路径只剩锁文件时，不能把数据库丢失误认为首次启动。
            if not initialized:
                self._lease.write(b"initialized\n")
                self._lease.flush()
                os.fsync(self._lease.fileno())
        except BaseException:
            self.close()
            raise

    def close(self):
        try:
            if self._db is not None:
                self._db.close()
        finally:
            self._lease.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def save(self, episode, entries, cooldowns, now):
        # 只持久化目标和请求标识。禁止复用旧观测、审批或“设备已生效”的结论。
        if (not os.path.samestat(self._identity, self.path.stat()) or
                not os.path.samestat(os.fstat(self._lease.fileno()), os.stat(self._lease.name))):
            raise OSError("Recovery database or lock was replaced.")
        pending = {
            name: dict(target=item.target, source=item.source, request_id=item.request_id,
                       age=max(0., now - item.started),
                       outcome="applied" if item.outcome == "applied" else "delivery_unknown")
            for name, item in entries.items()
        }
        remaining = {name: end - now for name, end in cooldowns.items() if end > now}
        data = dict(version=1, controller=self.controller, episode=episode, saved_at=time(),
                    pending=pending, cooldowns=remaining)
        body = json.dumps(data, allow_nan=False, separators=(",", ":"))
        with self._db:
            self._db.execute("INSERT OR REPLACE INTO checkpoint(id, body) VALUES(1, ?)", (body,))

    def load(self, now):
        # 重启后 monotonic 的起点可能不同。墙钟只用于还原提醒和限流时间。
        body, = self._db.execute("SELECT body FROM checkpoint WHERE id=1").fetchone()
        data = json.loads(body)
        if (not isinstance(data, dict) or type(data.get("version")) is not int or data["version"] != 1
                or data.get("controller") != self.controller or not number(data.get("saved_at"))
                or not isinstance(data.get("pending"), dict) or not isinstance(data.get("cooldowns"), dict)):
            raise ValueError("Invalid checkpoint or different Controller. Check recovery configuration.")
        episode = data["episode"]
        if (episode is not None and (not isinstance(episode, str) or not episode)
                or data["pending"] and episode in (None, "idle")):
            raise ValueError("Missing recovery episode.")
        elapsed = max(0., time() - data["saved_at"])
        entries = {}
        for name, row in data["pending"].items():
            cmd = Command.parse(name, row["target"])
            if (not number(row["age"]) or row["source"] not in ("agent", "automatic")
                    or not isinstance(row["request_id"], str) or not row["request_id"]
                    or row["outcome"] not in ("applied", "delivery_unknown")):
                raise ValueError("Invalid delivery checkpoint.")
            entries[name] = Delivery(cmd.value, cmd.rack, row["request_id"], row["source"],
                                     now - row["age"] - elapsed, outcome=row["outcome"], recovered=True)
        cooldowns = {}
        for name, delay in data["cooldowns"].items():
            Command.parse(name, 0)
            if not number(delay, 0, 60):
                raise ValueError("Invalid Controller cooldown.")
            if delay > elapsed:
                cooldowns[name] = now + delay - elapsed
        return episode, entries, cooldowns
