"""Episode-local delivery diagnostics for the simulated Controller.

One entry per outstanding device, shared by all proposal sources. This module
has no transport and never grants permissions. All access is under runtime.lock.
"""
from dataclasses import dataclass

from c_safety_decision.kernel import Command, number


def classify_reply(cmd: Command, status_code: int, body) -> tuple[str, int | None]:
    """根据模拟 Controller 的回包判断本次写入，返回状态和需要等待的秒数。"""
    # 只有这种 429 明确表示请求在执行前被拦截。其他格式不能证明设备没收到命令。
    if (status_code == 429 and isinstance(body, dict)
            and type(body.get("retry_after_seconds")) is int
            and body == {"error": "Rate limit exceeded", "retry_after_seconds": 60}):
        return "blocked", body["retry_after_seconds"]
    if status_code == 200 and isinstance(body, dict):
        if body.get("status") == "blocked":
            return "blocked", None
        if (body.get("status") == "applied" and body.get("name") == cmd.name
                and number(body.get("value"), 0, 1) and body["value"] == cmd.value):
            return "applied", None
    return "delivery_unknown", None


def feedback(row, value):
    """Use the same strict readback test for immediate and later observations."""
    if not isinstance(row, dict) or row.get("faulted") is not False:
        return "faulted_or_unknown"
    if (not number(row.get("commanded"), 0, 1) or row["commanded"] != value
            or not number(row.get("effective"), 0, 1)):
        return "unconfirmed"
    # commanded 是 Controller 记录的目标，effective 是模拟设备当前达到的程度。
    effective = row["effective"] >= .99 if value else row["effective"] <= .01
    return "effective" if effective else "pending"


@dataclass
class Delivery:
    target: int
    rack: int
    request_id: str
    source: str
    started: float
    outcome: str = "sending"
    readback: str = "unconfirmed"
    target_seen: bool = False
    recovered: bool = False


class DeliveryWatch:
    def __init__(self, timeout, timeouts=None):
        self.timeout = timeout
        self.timeouts = dict(timeouts or {})
        self.entries = {}

    @property
    def unresolved(self):
        # 确认目标后就能重新审核反向命令，效果尚未到位时仍保留跟踪记录。
        return {name: item.target for name, item in self.entries.items() if not item.target_seen}

    def observe(self, details):
        for name, item in list(self.entries.items()):
            if item.outcome == "sending":
                continue  # 采样和 POST 重叠，无法确认读到的是写入之后的状态。
            item.readback = feedback(details.get(name), item.target)
            if item.readback == "effective":
                del self.entries[name]
            else:
                # 反馈消失或目标改变时，旧的目标确认不能继续作为依据。
                item.target_seen = item.readback == "pending"

    def snapshot(self, now, available, details):
        rows = []
        for name, item in sorted(self.entries.items()):
            elapsed = max(0., now - item.started)
            if item.outcome == "sending":
                state = "sending"
            elif not available:
                state = "observation_unavailable"
            elif item.readback == "faulted_or_unknown":
                state = "faulted_or_unknown"
            elif not item.target_seen and item.outcome == "delivery_unknown":
                state = "delivery_unknown"
            else:
                state = item.readback
            # A pre-write or stale observation must never be shown as readback.
            row = (details.get(name, {}) if available and item.outcome != "sending"
                   and item.readback != "unconfirmed" else {})
            timeout = self.timeouts.get(name.partition("-")[2], self.timeout)
            overdue = elapsed >= timeout
            rows.append(dict(name=name, rack_id=item.rack, target=item.target,
                             request_id=item.request_id, source=item.source,
                             outcome=item.outcome, state=state, recovered=item.recovered,
                             observed_effective=row.get("effective"), observed_health=row.get("health"),
                             elapsed_seconds=round(elapsed, 3), timeout_seconds=timeout, overdue=overdue,
                             requires_attention=overdue or state not in ("sending", "pending")))
        return rows
