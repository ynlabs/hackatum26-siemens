"""Single-process A -> B -> C proxy, based on Siemens' proxy_example.py.

Run: python proxy_app.py. Importing this file starts no threads or HTTP calls.
The Proxy schedules A's collector and observation service synchronously. A's
standalone background worker must not also be started in this process.

代码导航
    观测从 _sample 到 _publish，命令从 command 到 _command，再到 _send 和 _deliver。
    自动响应从 respond_once 进入，同样由 _logged_command 关联审核记录。
    HTTP 路由在 create_app，启动配置在 proxy_settings，执行反馈在 delivery_watch。
"""

from collections import deque
from copy import deepcopy
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from hmac import compare_digest
import json
import logging
from math import ceil
import os
from pathlib import Path
import re
from threading import Condition, Event, RLock, Thread, local
from time import monotonic, perf_counter
from uuid import uuid4

from dotenv import load_dotenv
from flask import Flask, Response, jsonify, render_template, request
from werkzeug.serving import make_server
import requests

from a_continuous_observation.collector import collect
from a_continuous_observation.observation_service import ObservationService
from b_risk import BAssessment
from b_risk.active_control import current_control
from b_risk.proposal_policy import command_allowed
from b_risk.risk_estimator import wall_age_seconds
from c_safety_decision import Command, Evidence, Policy
from c_safety_decision.kernel import number
from c_safety_decision.reviewer import FIRST_RESPONSE, UnifiedReviewer
from decision_dashboard import DecisionFeed
from delivery_watch import Delivery, DeliveryWatch, classify_reply, feedback
from proxy_audit import AuditWriteError, JsonlAudit
from proxy_settings import Settings, local_endpoints
from recovery_store import RecoveryStore
from response_monitor import SuppressionMonitor

LOG = logging.getLogger("team_proxy")
AUDIT_REQUEST = ContextVar("proxy_audit_request", default=None)
COMMAND_SOURCE = ContextVar("proxy_command_source", default="agent")
READ_PATHS = frozenset({"health", "capabilities", "sensors/readings",
                        "actuators", "simulation/events"})
HISTORY = re.compile(r"sensors/rack(?:[1-9]|10)-(?:top|bottom)-[a-z_]+/history")
MAX_WAITERS = 32


@contextmanager
def _audit_context(request_id, source):
    """让同一请求的 B、C、执行记录共享 ID，退出时恢复调用方的上下文。"""
    context = AUDIT_REQUEST.set(request_id)
    source_context = COMMAND_SOURCE.set(source)
    try:
        yield
    finally:
        COMMAND_SOURCE.reset(source_context)
        AUDIT_REQUEST.reset(context)


class ProxyRuntime:
    """One persistent A, B, C and scheduler. Serialize proposals across sources.

    Commands do not wait in a queue for an old approval. B is audited once per
    proposed action; C is rechecked immediately before each write. This cannot
    make the external Controller's state atomic with a local decision.
    """

    def __init__(self, settings, *, transport=None, audit=None, store=None):
        self.settings = settings
        self.process_id = uuid4().hex
        self.audit = audit if audit is not None else self._console_audit
        self._secrets = tuple(t for t in (settings.token, settings.agent_token, settings.operator_token) if t)
        self._audit_frame = None
        self.url = settings.controller_url.rstrip("/")
        self.transport = transport
        self._http = local()
        # 状态锁保护共享数据。_writer_since 记录独占写入资格的起始时间，空闲时为 None。
        self.lock = RLock()
        self._changed = Condition(self.lock)
        self._waiters = deque()
        self._admission_generation = 0
        self._sampler_due = False
        self._response_priority = False
        self._read_times = deque()
        self._rejected_reads = 0
        self._unavailable_since = monotonic()
        self._sampling = False
        self._writer_since = None
        self._posting = None  # unique identity for one outstanding POST
        # 限流按设备接口计时，跨回合保留。这里只记截止时间，不保存待重发的命令。
        self._write_until = {}
        self.delivery = DeliveryWatch(settings.delivery_timeout, settings.delivery_timeouts)
        self.store = store
        self.storage_error = None
        self.audit_error = None
        self._stored_episode = None
        self._restoring = {}
        if store is not None:
            if store.controller != self.url:
                raise ValueError("Recovery store belongs to a different Controller.")
            self._stored_episode, self._restoring, self._write_until = store.load(monotonic())
        # ProxyRuntime.start 统一调度采样。A 只同步清洗和去重，避免另起线程重复采集。
        self.a = ObservationService(self.url, settings.token, max_age_seconds=settings.max_age)
        self.b = BAssessment(simulation_tick_hz=settings.tick_hz, max_age_seconds=settings.max_age)
        self.c = UnifiedReviewer(policy=Policy(max_age=settings.max_age), audit=self._audit_c)
        self.epoch = None
        self.run_marker = None
        self.run_status = None
        self.risks = {}
        self.evacuation_epoch = None
        self.response_attempts = {}
        self.response_monitor = SuppressionMonitor(timeout_seconds=settings.isolation_timeout)
        self.response_proposals = {}
        self.response_results = {}
        self.response_audit_state = {}
        self.response_evaluated_at = self.response_evaluated_version = None
        self.last_sample = None
        self.sensor_at = self.actuator_at = None
        self.sensors = self.actuators = {}
        self.sample_ticks = {}
        self.last_sensor_version = None
        self.ready = False
        self.error = "WAITING_FOR_OBSERVATION"
        self.reset_required = False
        self.stop_event = Event()
        self._response_due = Event()
        self.worker = None
        self.responder = None
        self._heartbeat = None

    # 审计和上游通信

    @staticmethod
    def _console_audit(event):
        LOG.info("%s", json.dumps(event, ensure_ascii=False, allow_nan=False))

    def _audit_copy(self, value):
        """Detach JSON containers and mask all role credentials in a single traversal."""
        if isinstance(value, dict):
            return {k: self._audit_copy(v) for k, v in value.items()}
        if isinstance(value, (list, tuple)):
            return [self._audit_copy(v) for v in value]
        if isinstance(value, str):
            for token in self._secrets:
                value = value.replace(token, "[redacted]")
        return value

    def _emit(self, event, *, observation=False):
        record = {**event, "schema_version": 1, "process_id": self.process_id,
                  "source": COMMAND_SOURCE.get(),
                  "event_id": uuid4().hex, "request_id": AUDIT_REQUEST.get(),
                  "logged_at": datetime.now(timezone.utc).isoformat(),
                  "monotonic_at": monotonic()}
        try:
            record = self._audit_copy(record)
            if observation:
                # The synchronous JSONL sink only serializes the detached frame.
                # External callbacks always receive their own detached snapshot.
                if type(self.audit) is JsonlAudit:
                    if self._audit_frame is None:
                        self._audit_frame = self._audit_copy(self._observation_record())
                    record["observation"] = self._audit_frame
                else:
                    record["observation"] = self._audit_copy(self._observation_record())
            self.audit(record)
        except Exception:
            # Do not include exception text: a transport or sink may include secrets.
            with self.lock:
                # 写入可能只完成了一半。后续成功、恢复采样或切换回合都不能抹掉故障。
                self.audit_error = "AUDIT_UNAVAILABLE"
            raise AuditWriteError("Audit record could not be saved.") from None

    def _audit_c(self, event):
        self._emit({**event, "episode_id": self.run_marker})

    def _observation_record(self):
        # The writer slot keeps this frame stable until the POST starts.
        # Snapshot timestamp is the Controller envelope time; individual sensor
        # sampling information remains in quality.sample_tick/age_seconds.
        return {"epoch": self.epoch, "source_version": self.sensors.get("version"),
                "sensor_received_monotonic": self.sensor_at,
                "actuator_received_monotonic": self.actuator_at,
                "sensor_age_unit": "simulation_ticks",
                "simulation_tick_hz": self.settings.tick_hz,
                "sensors": self.sensors, "actuators": self.actuators}

    def admit_forwarded_read(self):
        """One rolling budget for all pass-through paths, separate from sampling."""
        with self.lock:
            now = monotonic()
            while self._read_times and self._read_times[0] <= now - 60:
                self._read_times.popleft()
            if len(self._read_times) >= self.settings.read_limit:
                self._rejected_reads += 1
                return False
            self._read_times.append(now)
            return True

    def _request(self, method, path, **kwargs):
        # 离线测试可注入模拟 Controller。在线运行时，每个线程复用自己的 HTTP 连接。
        transport = self.transport
        if transport is None:
            if not hasattr(self._http, "session"):
                self._http.session = requests.Session()
                self._http.session.trust_env = False
            transport = self._http.session
        return transport.request(method, f"{self.url}/{path}",
                                 headers={"Authorization": f"Bearer {self.settings.token}"},
                                 timeout=self.settings.timeout, allow_redirects=False, **kwargs)

    def _cooldown(self, name, now):
        # Caller holds the writer slot or the state lock.
        return max(0, ceil(self._write_until.get(name, now) - now))

    def _get_with_receipt(self, path):
        response = self._request("GET", path)
        received_at = monotonic()
        if response.status_code != 200:
            raise ValueError("Controller read did not return HTTP 200.")
        value = response.json()
        if not isinstance(value, dict):
            raise ValueError("Controller returned a non-object payload.")
        return value, received_at

    def _get(self, path):
        return self._get_with_receipt(path)[0]

    def _fetch_observation(self, base_url, token, path):
        """Give A the configured timeout, no-redirect transport and receipt time."""
        if (base_url != self.url or token != self.settings.token
                or path not in ("sensors/readings", "actuators")):
            raise ValueError("Unexpected A collection source.")
        return self._get_with_receipt(path)

    @staticmethod
    def _run_marker(status):
        if status.get("status") == "idle":
            return "idle"
        episode = status.get("episode_id")
        if not isinstance(episode, str) or not episode or episode == "idle":
            raise ValueError("Missing Controller run identity.")
        return episode

    def _begin_run(self, marker):
        # marker 来自 Controller，epoch 是本地回合标识。回合切换时丢弃旧的审核依据。
        self._admission_generation += 1
        self._audit_frame = None
        if self.store is not None and self.delivery.entries:
            # 若仅短暂报告 idle 或采集中途切换，先保留旧目标，完整新回合才能淘汰它们。
            self._restoring = deepcopy(self.delivery.entries)
            for entry in self._restoring.values():
                if entry.outcome == "sending":
                    entry.outcome = "delivery_unknown"
                entry.target_seen = False
                entry.recovered = True
        self.epoch = f"{marker}:{uuid4().hex}"
        self.run_marker = marker
        self.run_status = None
        self.risks.clear()
        self.evacuation_epoch = None
        self.response_attempts.clear()
        self.response_monitor.reset()
        self.response_proposals.clear()
        self.response_results.clear()
        self.response_audit_state.clear()
        self.response_evaluated_at = self.response_evaluated_version = None
        self.a.reset(self.epoch)
        self.b.begin_run(self.epoch)
        self.c.reset(self.epoch)
        self.sample_ticks.clear()
        self.last_sensor_version = None
        self.delivery.entries.clear()
        self._unavailable_since = monotonic()
        self.sensors = self.actuators = {}
        self.ready = False
        self.reset_required = False

    @property
    def pending(self):
        with self.lock:
            return self.delivery.unresolved

    def _checkpoint(self, intent=None):
        """Only the sole writer or an independent sampler may call this.

        发送前额外记下将要尝试的目标。崩溃后只核对，不执行旧许可。
        发送期间的采样不写磁盘，交由写入线程在退出前统一保存。
        """
        if self.store is None:
            return True
        with self.lock:
            if self.storage_error:
                return False
            episode = self._stored_episode if self._restoring else self.run_marker
            entries = deepcopy(self._restoring or self.delivery.entries)
            if intent is not None:
                name, attempt = intent
                entries[name] = attempt
            cooldowns = self._write_until.copy()
        try:
            self.store.save(episode, entries, cooldowns, monotonic())
        except Exception:
            with self.lock:
                self.storage_error = "RECOVERY_STORE_UNAVAILABLE"
            LOG.error("Could not save delivery checkpoint. Writes paused until restart.")
            return False
        self._stored_episode = episode
        return True

    def _free(self):
        return self._writer_since is None and not self._sampling

    def _agent_turn(self):
        return self._free() and not self._sampler_due and not self._response_priority

    def _admit(self, cmd, until):
        """Under lock. Only unreviewed Agent proposals may wait, never a permit."""
        if cmd is None:
            return self._free()  # Internal response never queues behind waiting Agents.
        if self._agent_turn() and not self._waiters:
            return True
        if (len(self._waiters) >= MAX_WAITERS or not self._available()
                or self.run_status != "running" or self._restoring or self.stop_event.is_set()
                or self.audit_error or self.storage_error or until <= perf_counter()):
            return False
        # 等待的是当前 HTTP 请求本身。过期、跨回合或期间丢失观测都要重新提议。
        generation = self._admission_generation
        epoch = self.epoch
        prior = self.actuators["details"].get(cmd.name, {}).get("commanded")
        turn = Condition(self.lock)
        self._waiters.append(turn)
        admitted = False
        try:
            while True:
                remaining = until - perf_counter()
                if (remaining <= 0 or self.stop_event.is_set() or self.epoch != epoch
                        or self._admission_generation != generation or self.audit_error
                        or self.storage_error or self._restoring or not self._available()
                        or self.run_status != "running"):
                    return False
                if self._waiters[0] is turn and self._agent_turn():
                    # Do not undo a conflicting change that arrived during the wait.
                    current = self.actuators["details"].get(cmd.name, {}).get("commanded")
                    admitted = current == prior or current == cmd.value
                    return admitted
                if not turn.wait(remaining):
                    return False
        finally:
            head = self._waiters[0] is turn
            self._waiters.remove(turn)
            if head and not admitted:
                self._wake_next()

    def _wake_next(self):
        self._changed.notify_all()
        if self._waiters:
            self._waiters[0].notify()

    @contextmanager
    def _writer_slot(self, cmd=None):
        """一次只允许一项审核进入执行路径。等待期间释放共享锁。"""
        until = perf_counter() + self.settings.admission_wait
        with self.lock:
            acquired = self._admit(cmd, until)
            if acquired:
                self._writer_since = monotonic()
        # yield 时已经释放状态锁，写入资格一直保留到 finally。
        try:
            yield acquired
        finally:
            if acquired:
                with self.lock:
                    self._writer_since = None
                    self._wake_next()

    # 观测和发布

    def sample_once(self):
        return self._sample(readback=False)

    def _sample(self, *, readback):
        # 第一次加锁只登记“正在采样”，随后释放锁做网络 I/O。
        # 审核时保持观测稳定。等待 POST 回包时允许并行采样，但不能用它确认本次写入。
        with self.lock:
            posting = self._posting
            if self._sampling or (self._writer_since is not None and posting is None and not readback):
                return False
            self._sampling = True
        try:
            # 采集前后各查一次回合，防止把上一场的传感器数据和下一场的设备状态拼在一起。
            marker = self._run_marker(self._get("run/status"))
            clock = self._get("simulation/clock")
            if not number(clock.get("hz")) or clock["hz"] != self.settings.tick_hz:
                raise ValueError("Controller clock frequency differs from SIMULATION_TICK_HZ.")
            capture = collect(self.url, self.settings.token, fetch=self._fetch_observation)
            after_status = self._get("run/status")
            after = self._run_marker(after_status)
            # 再次加锁检查采集期间发生的变化，并一次性发布通过检查的观测。
            with self.lock:
                if posting is not self._posting:
                    return False  # overlapping POST ended, discard ambiguous data
                if marker != after:
                    self._begin_run(after)
                    raise ValueError("Controller episode changed while collecting observations.")
                if marker != self.run_marker:
                    self._begin_run(marker)
                if self.reset_required:
                    raise ValueError("Restart Proxy after an uncoordinated Controller reset.")
                self._check_progress(capture["sensor_snapshot"])
                self.a.ingest(capture)
                run_id, frame = self.a.latest_frame()
                if run_id != self.epoch or frame["rack_ids"] != tuple(range(1, 11)):
                    raise ValueError("A frame belongs to a different run or incomplete rack set.")
                if frame["actuator_received_at"] is None:
                    raise ValueError("A has only partial observations; device feedback is unavailable.")
                previous_count = len(self.delivery.entries) + len(self._restoring)
                self._publish(frame["sensor_snapshot"], frame["actuator_snapshot"],
                              frame["sensor_received_at"], frame["actuator_received_at"])
                self.run_status = after_status.get("status")
                self.response_monitor.update(self.risks, self.actuators, now=monotonic(),
                                             available=self._available())
                # 只有新回合或确认生效后才需要更新磁盘，常规轮询不用写盘。
                persist = (self.store is not None and self._writer_since is None
                           and marker != "idle" and (marker != self._stored_episode
                                                   or previous_count != len(self.delivery.entries)))
            if persist:
                self._checkpoint()
            return True
        except Exception as exc:
            with self.lock:
                if posting is not self._posting:
                    return False
                self._invalidate("OBSERVATION_UNAVAILABLE:" + type(exc).__name__)
                error = self.error
            LOG.warning("%s", error)
            return False
        finally:
            with self.lock:
                self._sampling = False
                self._wake_next()

    def _check_progress(self, sensors):
        if (type(sensors.get("version")) is not int or sensors["version"] < 0
                or not isinstance(sensors.get("readings"), dict)
                or not isinstance(sensors.get("quality"), dict)):
            raise ValueError("Incomplete observation envelope.")
        ticks = {name: row["sample_tick"] for name, row in sensors["quality"].items()
                 if isinstance(row, dict) and type(row.get("sample_tick")) is int}
        if (any(tick < self.sample_ticks.get(name, tick) for name, tick in ticks.items())
                or (self.last_sensor_version is not None and sensors["version"] < self.last_sensor_version)):
            self.reset_required = True
            raise ValueError("Unidentified reset or regressed observations; restart Proxy.")
        self.sample_ticks.update(ticks)
        # Include partial frames: A may have seen newer sensors even when the
        # missing actuator response prevented publication to B/C.
        self.last_sensor_version = sensors["version"]

    def _publish(self, sensors, actuators, sensor_at, actuator_at):
        """B and C receive the same cleaned A frame with original receipt times."""
        now = monotonic()
        if (not isinstance(actuators.get("details"), dict)
                or any(not number(stamp) or not 0 <= now - stamp < self.settings.max_age
                       for stamp in (sensor_at, actuator_at))):
            raise ValueError("Missing or expired A receipt times.")
        risks = self.b.observe_many(range(1, 11), sensors, actuators,
                                    sensor_received_at=sensor_at, actuator_received_at=actuator_at)
        # B 自己把 tick 换算成秒。给 C 单独转换一份，避免修改原始证据或重复换算。
        normalized = deepcopy(sensors)
        for row in normalized["quality"].values():
            if isinstance(row, dict):
                row["age_seconds"] = wall_age_seconds(row.get("age_seconds"), self.settings.tick_hz)
        assessed_at = monotonic()
        for rack, risk in risks.items():
            evidence = Evidence(rack_id=rack, epoch=self.epoch, sensors=normalized,
                                actuators=actuators, sensor_received_at=sensor_at,
                                actuator_received_at=actuator_at)
            self.c.publish(risk, evidence, assessed_at=assessed_at,
                           source_version=sensors["version"], controller_url=self.url)
        self.sensors, self.actuators = deepcopy(sensors), deepcopy(actuators)
        self._audit_frame = None
        self.risks = deepcopy(risks)
        self.sensor_at, self.actuator_at = sensor_at, actuator_at
        self.last_sample = assessed_at
        self.ready, self.error = True, None
        self._unavailable_since = None
        if self._restoring and self.run_marker != "idle":
            # 等待同一回合的完整新观测。设备的实际反馈决定保留还是完成跟踪。
            if self.run_marker == self._stored_episode:
                self.delivery.entries.update(self._restoring)
            self._restoring = {}
        self.delivery.observe(self.actuators["details"])

    def _invalidate(self, reason):
        self._admission_generation += 1
        self.b.incidents.interrupt()
        if self._unavailable_since is None:
            self._unavailable_since = monotonic()
        self.ready, self.error = False, reason

    def _blind_seconds(self, now):
        since = self._unavailable_since
        if self.last_sample is not None and self.sensors:
            expiry = min(self.last_sample, self.sensor_at, self.actuator_at) + self.settings.max_age
            since = expiry if since is None else min(since, expiry)
        return 0. if since is None else max(0., now - since)

    def _available(self):
        now = monotonic()
        return (self.ready and not self.reset_required and self.last_sample is not None
                and all(stamp is not None and 0 <= now - stamp < self.settings.max_age
                        for stamp in (self.last_sample, self.sensor_at, self.actuator_at)))

    # 命令审核。Agent 从 command 进入，自动响应在取得写入资格后从 _logged_command 汇入。

    def command(self, name, value, *, source="agent", expected_epoch=None):
        cmd = Command.parse(name, value)
        if source not in ("agent", "automatic"):
            raise ValueError("Unknown command source.")
        started = perf_counter()
        with self._writer_slot(cmd if source == "agent" else None) as acquired:
            return self._logged_command(cmd, requested_value=value, source=source,
                                        expected_epoch=expected_epoch, acquired=acquired,
                                        wait_ms=(perf_counter() - started) * 1000)

    def _logged_command(self, cmd: Command, *, requested_value, source, expected_epoch, acquired, wait_ms=0.):
        # 日志保留请求中的数值类型（例如 1.0），审核和执行使用校验后的整数命令。
        proposal = {"name": cmd.name, "value": requested_value}
        request_id = uuid4().hex
        with _audit_context(request_id, source):
            try:
                self._emit({"event": "request_received", "command": proposal, "admission_ms": round(wait_ms, 3)})
            except AuditWriteError:
                return {"status": "blocked", "reason": "AUDIT_UNAVAILABLE", "request_id": request_id}
            if acquired:
                result = self._command(cmd, expected_epoch=expected_epoch)
            else:
                result = {"status": "blocked", "reason": "PROXY_BUSY_RETRY_WITH_NEW_PROPOSAL"}
            result = {**result, "request_id": request_id}
            try:
                self._emit({"event": "proxy_command", "command": proposal, "result": result})
            except AuditWriteError:
                result["audit_warning"] = "FINAL_AUDIT_WRITE_FAILED"
                LOG.error("Final audit unavailable; preserve returned delivery status.")
            return result

    def _command(self, cmd: Command, *, expected_epoch=None):
        """审核原命令。C 可拒绝或建议替代动作，B 的否决在 _deliver 中强制执行。"""
        try:
            self._emit({"event": "request_context", "episode_id": self.run_marker,
                        "epoch": self.epoch})
            if self.audit_error or self.storage_error:
                return {"status": "blocked", "reason": self.audit_error or self.storage_error}
            if self._restoring:
                return {"status": "blocked", "reason": "AWAITING_RECONCILIATION"}
            if expected_epoch is not None and expected_epoch != self.epoch:
                return {"status": "blocked", "reason": "AUTOMATIC_INTENT_RUN_CHANGED"}
            if not self._available():
                return {"status": "blocked", "reason": self.error or "OBSERVATION_EXPIRED"}
            if self.run_status != "running":
                return {"status": "blocked", "reason": "RUN_CHANGED_OR_NOT_RUNNING"}
            epoch = self.epoch
            card, deadline = self._audit_b(cmd)
            decision = self._review_c(cmd)
            if decision["decision"] == "allow":
                return self._send(cmd, card, deadline)
            if decision["decision"] == "block":
                return {"status": "blocked", "reason": decision["reason"], "b_tags": card.get("tags", [])}
            # 原命令依然被拒。每项替代动作另走 B 审核和发送前复核，并分别报告结果。
            replacements = self._validate_replacements(cmd, decision["actions"])
            results = self._run_replacements(replacements, epoch)
            return {"status": "blocked", "original_blocked": True,
                    "decision": "replace", "reason": decision["reason"],
                    "b_tags": card.get("tags", []), "replacement_results": results}
        except AuditWriteError:
            return {"status": "blocked", "reason": "AUDIT_UNAVAILABLE"}
        except Exception as exc:
            LOG.error("Command review failed: %s", type(exc).__name__)
            return {"status": "blocked", "reason": "INTEGRATION_REVIEW_ERROR"}

    @staticmethod
    def _validate_replacements(cmd: Command, actions: list) -> list[Command]:
        # 先检查完整清单，避免执行完第一项才发现后续动作越界。
        if not 1 <= len(actions) <= 4:
            raise ValueError("Invalid replacement list.")
        replacements = []
        for action in actions:
            if not isinstance(action, dict) or set(action) != {"name", "value"}:
                raise ValueError("Malformed replacement.")
            replacement = Command.parse(action["name"], action["value"])
            if (replacement.rack != cmd.rack or (replacement.device, replacement.value) not in FIRST_RESPONSE
                    or replacement == cmd or replacement in replacements):
                raise ValueError("Replacement outside first-response scope.")
            replacements.append(replacement)
        return replacements

    def _run_replacements(self, replacements, epoch):
        results = []
        for replacement in replacements:
            if self.epoch != epoch or not self._available():
                break
            try:
                replacement_card, replacement_deadline = self._audit_b(replacement)
            except AuditWriteError:
                # 前面的动作可能已执行。保留已有结果，当前项审计失败后停止后续动作。
                results.append({"status": "blocked", "name": replacement.name,
                                "reason": "AUDIT_UNAVAILABLE"})
                break
            result = self._send(replacement, replacement_card, replacement_deadline)
            results.append(result)
            if result["status"] == "delivery_unknown":
                break
        return results

    def _audit_b(self, cmd):
        started = monotonic()
        # Agent 没有提供提议产生时的 tick，不能用最新采样时间推断提议也很新。
        card = self.b.review_command(cmd.name, cmd.value, proposal_origin=COMMAND_SOURCE.get())
        if not isinstance(card, dict) or type(card.get("block")) is not bool:
            raise ValueError("Invalid B command decision.")
        # 任一必要证据先过期，整条许可就失效。写日志和等待网络的时间也算在内。
        deadline = min(started + self.c.policy.decision_ttl,
                       self.sensor_at + self.settings.max_age,
                       self.actuator_at + self.settings.max_age)
        if not card["block"]:
            observation = card.get("observation", {})
            cache_deadline = observation.get("command_cache_valid_until")
            if card.get("run_id") != self.epoch or not number(cache_deadline):
                raise ValueError("B approval lacks a matching run and evidence deadline.")
            deadline = min(deadline, cache_deadline)
            if cmd.device in ("alarm", "evac_light") and cmd.value == 0:
                deadline = min(deadline, observation.get("incident", {}).get("valid_until", 0))
            if cmd.device == "exhaust_fan" and cmd.value == 1:
                deadline = min(deadline, observation.get("asset_plan", {}).get("valid_until", 0))
            if cmd.device == "hvac" and cmd.value == 1:
                neighbor_deadline = observation.get("neighbor_air_valid_until")
                if not number(neighbor_deadline):
                    raise ValueError("B HVAC approval lacks neighbor evidence expiry.")
                deadline = min(deadline, neighbor_deadline)
        # Freeze the validity of B's fresh channels across C/audit latency.
        # B rounds ages to milliseconds; subtract a millisecond conservatively.
        channels = card.get("supporting_values", {}).get("channels", {})
        for row in channels.values():
            if row.get("state") == "fresh" and number(row.get("age_seconds")):
                deadline = min(deadline, started + self.settings.max_age - row["age_seconds"] - .001)
        self._emit({"event": "b_review", "episode_id": self.run_marker,
                    "command": {"name": cmd.name, "value": cmd.value},
                    "assessment": card, "deadline_monotonic": deadline}, observation=True)
        return card, deadline

    def _review_c(self, cmd):
        decision = self.c.review_command({"name": cmd.name, "value": cmd.value},
                                         controller_url=self.url, token=self.settings.token)
        if (not isinstance(decision, dict) or decision.get("decision") not in ("allow", "block", "replace")
                or not isinstance(decision.get("actions"), list)
                or not isinstance(decision.get("reason"), str)):
            raise ValueError("Invalid C command decision.")
        if decision["decision"] != "replace" and decision["actions"]:
            raise ValueError("Unexpected actions on a non-replacement decision.")
        return decision

    # 执行和回读

    def _send(self, cmd, card, deadline):
        # Agent、替代动作和自动响应共用此入口。先记住原回合，再执行并记录结果。
        episode, epoch = self.run_marker, self.epoch
        result = self._deliver(cmd, card, deadline)
        # Avoid labelling an older cached row or a new episode as readback.
        observation = None
        if (epoch == self.epoch and self._available()
                and result["status"] in ("applied", "already_commanded")
                and result.get("feedback") != "unconfirmed"):
            observation = {"epoch": epoch, "received_monotonic": self.actuator_at,
                           "version": self.actuators.get("version"),
                           "device": deepcopy(self.actuators.get("details", {}).get(cmd.name))}
        try:
            self._emit({"event": "execution_result", "episode_id": episode, "epoch": epoch,
                        "command": {"name": cmd.name, "value": cmd.value}, "result": result,
                        "feedback_observation": observation})
        except AuditWriteError:
            # 命令可能已经生效。审计失败时保留实际结果，不能为补日志重发命令。
            result = {**result, "audit_warning": "EXECUTION_AUDIT_WRITE_FAILED"}
            LOG.error("Execution audit unavailable; preserve returned delivery status.")
        return result

    def _deliver(self, cmd, card, deadline):
        # 即使 C 允许，B 的否决仍有效。未确认上次写入前，同一设备不能再次下发。
        if card["block"]:
            return {"status": "blocked", "name": cmd.name, "reason": "B_VETO", "b_tags": card.get("tags", [])}
        if not self._available() or monotonic() >= deadline:
            return {"status": "blocked", "name": cmd.name, "reason": "DECISION_EXPIRED"}
        row = self.actuators["details"].get(cmd.name, {})
        if cmd.name in self.pending:
            return {"status": "blocked", "name": cmd.name, "reason": "PREVIOUS_DELIVERY_UNRESOLVED"}
        if row.get("faulted") is not False:
            return {"status": "blocked", "name": cmd.name, "reason": "ACTUATOR_FEEDBACK_UNAVAILABLE"}
        # 目标已经设置时无需重复 POST。设备可能仍在响应，所以还要返回反馈状态。
        if row.get("commanded") == cmd.value:
            return {"status": "already_commanded", "name": cmd.name,
                    "feedback": feedback(row, cmd.value)}
        remaining = self._cooldown(cmd.name, monotonic())
        if remaining:
            return {"status": "blocked", "name": cmd.name, "reason": "CONTROLLER_COOLDOWN",
                    "retry_after_seconds": remaining}
        if self.audit_error or self.storage_error:
            return {"status": "blocked", "name": cmd.name, "reason": self.audit_error or self.storage_error}
        attempt = Delivery(cmd.value, cmd.rack, AUDIT_REQUEST.get(), COMMAND_SOURCE.get(), monotonic())
        if not self._checkpoint((cmd.name, attempt)):
            return {"status": "blocked", "name": cmd.name, "reason": self.storage_error}
        try:
            result = self._dispatch(cmd, deadline, attempt)
        finally:
            # 包括明确拒绝、过期和回包丢失。若保存失败，磁盘上仍保留发送前的待核对记录。
            saved = self._checkpoint()
        if not saved:
            result["recovery_warning"] = self.storage_error
        return result

    def _dispatch(self, cmd, deadline, attempt):
        # 磁盘可能很慢。写入恢复记录后才执行最后的回合、时限和策略复核。
        # 本地观测还在有效期内，远端回合也可能已结束或被替换。
        try:
            status = self._get("run/status")
            same_run = self._run_marker(status) == self.run_marker
        except Exception:
            with self.lock:
                self._invalidate("RUN_STATUS_UNAVAILABLE")
            return {"status": "blocked", "name": cmd.name, "reason": self.error}
        if not same_run or status.get("status") != "running":
            with self.lock:
                self._invalidate("RUN_CHANGED_OR_NOT_RUNNING")
            return {"status": "blocked", "name": cmd.name, "reason": self.error}
        # 发送前复核。C 再查缓存证据是否仍有效，这里不会重新读取全部传感器。
        final = self._review_c(cmd)
        if final["decision"] != "allow" or monotonic() >= deadline or not self._available():
            return {"status": "blocked", "name": cmd.name, "reason": "PRE_SEND_REVIEW_FAILED"}
        sent_epoch = self.epoch
        with self.lock:
            attempted_at = monotonic()
            if self.stop_event.is_set():
                return {"status": "blocked", "name": cmd.name, "reason": "PROXY_STOPPING"}
            if self.audit_error or self.storage_error:
                return {"status": "blocked", "name": cmd.name, "reason": self.audit_error or self.storage_error}
            if attempted_at >= deadline or not self._available():
                return {"status": "blocked", "name": cmd.name, "reason": "DECISION_EXPIRED"}
            attempt.started = attempted_at
            previous = self.delivery.entries.get(cmd.name)
            self.delivery.entries[cmd.name] = attempt
            self._posting = attempt
        # Sole device-write location. 唯一设备写入点。等待网络时保留写入资格，释放状态锁。
        outcome = "delivery_unknown"
        retry_after = None
        history_error = False
        try:
            response = self._request("POST", f"actuator/{cmd.name}/command", json={"value": cmd.value})
            body = response.json()
            outcome, retry_after = classify_reply(cmd, response.status_code, body)
        except Exception:
            # 可能已执行但回复丢失。标为未知并等待回读，避免重复执行。
            outcome = "delivery_unknown"
        finally:
            with self.lock:
                self._posting = None
                if retry_after is not None:
                    self._write_until[cmd.name] = monotonic() + retry_after
                if sent_epoch == self.epoch:
                    attempt.outcome = outcome
                    if outcome == "blocked":
                        if previous is None:
                            del self.delivery.entries[cmd.name]
                        else:
                            self.delivery.entries[cmd.name] = previous
                    elif self._sampling:
                        # 该轮 GET 在 POST 结束前已开始，必须等下一轮观测。
                        self._invalidate("POST_WRITE_REFRESH_REQUIRED")
                    try:
                        self.b.note_delivery_attempt(cmd.name, cmd.value, run_id=sent_epoch,
                                                     attempted_at=attempted_at, accepted=outcome == "applied",
                                                     source=attempt.source)
                    except Exception:
                        history_error = True
                        self.reset_required = True
                        self._invalidate("DELIVERY_HISTORY_UNAVAILABLE")
        return self._delivery_result(cmd, sent_epoch, outcome, retry_after, history_error)

    def _delivery_result(self, cmd, sent_epoch, outcome, retry_after, history_error):
        """只有明确接受的写入才立即回读。超时可能发生在执行后，交给后续采样核对。"""
        result = {"status": outcome, "name": cmd.name}
        if history_error:
            result["audit_warning"] = "DELIVERY_HISTORY_UNAVAILABLE"
            LOG.error("Delivery history unavailable; pause writes until a new run or Proxy restart.")
        if retry_after is not None:
            return {**result, "reason": "CONTROLLER_RATE_LIMITED", "retry_after_seconds": retry_after}
        if outcome == "blocked":
            return {**result, "reason": "CONTROLLER_BLOCKED"}
        if outcome == "delivery_unknown":
            return {**result, "reason": "NO_AUTOMATIC_RETRY"}
        result.update(value=cmd.value, feedback="unconfirmed")
        # 回读也可能跨回合，因此采样前后都要对照发送时的 epoch。
        if self.epoch != sent_epoch:
            result["feedback"] = "run_changed_unconfirmed"
        elif not history_error and self._sample(readback=True):
            result["feedback"] = (feedback(self.actuators["details"].get(cmd.name, {}), cmd.value)
                                  if self.epoch == sent_epoch else "run_changed_unconfirmed")
        return result

    # 自动响应与监控

    def _response_intents(self, diagnostics=None):
        """Unapproved proposals from the latest B frame; no I/O or trust audit.

        Match Assessment's incident-wide egress and local fire mitigation, but
        submit all writes through the existing B/C review and audit path.
        """
        now = monotonic()
        views = {rack: current_control(view, now) for rack, view in self.risks.items()
                 if number(view.get("command_cache_valid_until"))
                 and now < view["command_cache_valid_until"]}
        # 危险机柜优先。恢复阶段由同一帧的事故状态和反馈决定。
        threatened = {rack for rack, view in views.items()
                      if view.get("observation_fresh") is True and any(
                          view.get(key) is True for key in
                          ("hazard_active", "hazard_projected", "early_fire_evidence", "early_warning", "gas_emergency"))}
        self.evacuation_epoch = self.epoch if any(
            v.get("incident", {}).get("site") for v in views.values()) else None
        pending = self.pending
        intents = []

        def record(name, value, status, reason, **details):
            if diagnostics is not None:
                diagnostics.append({"command": {"name": name, "value": value},
                                    "status": status, "reason": reason, **details})

        for rack, view in views.items():
            incident, plan = view.get("incident", {}), view.get("asset_plan", {})
            signaling = incident.get("signal", rack in threatened)
            proposals = [("door_lock", 0), ("evac_light", 1), ("alarm", 1)] if signaling else []
            if not signaling and now < incident.get("valid_until", 0):
                proposals.extend((d, 0) for d in incident["release"])
            if view.get("gas_release_feedback") == "requested_or_effective":
                proposals.append(("gas_pump", 0))
            forecast = view.get("predictions", {})
            warnings = forecast.get("alerts", []) if now < forecast.get("valid_until", 0) else []
            if plan.get("fan_held"):
                record(f"rack{rack}-exhaust_fan", 1, "withheld", "THERMAL_RISK_REVIEW", stage="proposal_policy")
            fan = plan.get("exhaust")
            if fan == 0 or (fan == 1 and now < plan["valid_until"]):
                proposals.append(("exhaust_fan", fan))
            for device, value in (("hvac", 0), ("power_breaker", 1), ("sprinkler", 0), ("sprinkler", 1)):
                name = f"rack{rack}-{device}"
                verdict = command_allowed(name, value, view)
                if verdict.allowed:
                    proposals.append((device, value))
                else:
                    details = ({"water_start_interlock": deepcopy(view.get("water_start_interlock", {}))}
                               if device == "sprinkler" and value == 1 else {})
                    record(name, value, "withheld", verdict.rule, stage="proposal_policy", **details)
            for device, value in proposals:
                name = f"rack{rack}-{device}"
                row = self.actuators["details"].get(name, {})
                if row.get("faulted") is not False:
                    record(name, value, "withheld", "ACTUATOR_FEEDBACK_UNAVAILABLE", stage="scheduler")
                    continue
                if name in pending:
                    record(name, value, "withheld", "PREVIOUS_DELIVERY_UNRESOLVED", stage="scheduler")
                    continue
                if row.get("commanded") == value:
                    record(name, value, "already_requested", "ALREADY_COMMANDED", stage="scheduler",
                           commanded=row.get("commanded"), effective=row.get("effective"),
                           feedback=feedback(row, value))
                    continue
                remaining = self._cooldown(name, now)
                if remaining:
                    record(name, value, "waiting", "CONTROLLER_COOLDOWN", stage="scheduler",
                           retry_after_seconds=remaining)
                    continue
                record(name, value, "candidate", "AWAITING_B_C_REVIEW", stage="scheduler")
                # 先处理停止喷淋，再优先处理受威胁机柜的疏散。排序只决定审核顺序。
                if device in ("sprinkler", "gas_pump") and value == 0:
                    priority = 0
                elif device == "exhaust_fan":
                    priority = 10 if value else 1
                elif device in ("alarm", "evac_light") and not value:
                    priority = 11
                elif device in ("door_lock", "evac_light", "alarm"):
                    priority = {"door_lock": 1, "evac_light": 2, "alarm": 3}[device]
                    priority += 0 if rack in threatened else 6
                else:
                    priority = {"hvac": 4, "power_breaker": 5, "sprinkler": 6}[device]
                # 同类动作中优先处理隔离窗口不足、余热或蔓延预警的设备。
                mitigation = device in ("sprinkler", "power_breaker") and value == 1
                control = view.get("control", {}) if mitigation else {}
                urgent = mitigation and bool(warnings or control.get("peer_critical") or control.get("escalation"))
                rank = (priority, rack not in threatened, not urgent, control.get("priority", 3), rack)
                intents.append((rank, name, value))
        return [(name, value) for _, name, value in sorted(intents)]

    def _rack_snapshot(self, now, available):
        """在状态锁内汇总机柜信息，供自动响应审计和监控页面共用。"""
        snapshot = self.response_monitor.snapshot(now=now, available=available)
        pending = self.pending
        for state in snapshot["racks"]:
            rack = state["rack_id"]
            state["incident"] = deepcopy(self.risks.get(rack, {}).get("incident", {}))
            view = current_control(self.risks.get(rack, {}), now)
            state["asset_plan"] = deepcopy(view.get("asset_plan", {}))
            state["control"] = deepcopy(view.get("control", {})) if available and state["observation_fresh"] else {}
            if not state["control"]:
                state["asset_plan"]["defer_isolation"] = False
            escalation = state["control"].get("escalation")
            if escalation:
                state["requires_attention"] = True
                state["reason_codes"] = list(dict.fromkeys([*state["reason_codes"], escalation]))
            pred = self.risks.get(rack, {}).get("predictions", {})
            current = available and state["observation_fresh"] and now < pred.get("valid_until", 0)
            state["predictions"] = deepcopy(pred) if current else {}
            if not current:
                state["asset_plan"]["fan_held"] = False
            if not available or not state["observation_fresh"] or now >= state["incident"].get("valid_until", 0):
                state["incident"]["release"] = []
            if not available or not state["observation_fresh"] or now >= state["asset_plan"].get("valid_until", 0):
                state["asset_plan"]["exhaust"] = None
            state["proposals"] = deepcopy(self.response_proposals.get(rack, []))
            state["proposal_evaluation_current"] = bool(
                available and state["observation_fresh"]
                and self.response_evaluated_version == self.sensors.get("version")
                and self.response_evaluated_at is not None
                and 0 <= now - self.response_evaluated_at < self.settings.max_age)
            if not state["proposal_evaluation_current"]:
                for proposal in state["proposals"]:
                    proposal.update(status="not_current", reason="REEVALUATION_REQUIRED")
            state["last_attempt"] = deepcopy(self.response_results.get(rack))
            unresolved = [name for name in pending
                          if name in (f"rack{rack}-power_breaker", f"rack{rack}-sprinkler")]
            if unresolved:
                state["state"] = "delivery_unresolved"
                state["requires_attention"] = True
                state["reason_codes"] = [*state["reason_codes"], "PREVIOUS_DELIVERY_UNRESOLVED"]
                state["unresolved_devices"] = unresolved
        return snapshot

    def response_snapshot(self):
        """Read-only operational status; neither an approval nor a delivery retry."""
        with self.lock:
            now = monotonic()
            available = self._available()
            snapshot = self._rack_snapshot(now, available)
            deliveries = self.delivery.snapshot(now, available, self.actuators.get("details", {}))
            cooldowns = [{"name": name, "rack_id": Command.parse(name, 0).rack,
                          "retry_after_seconds": self._cooldown(name, now)}
                         for name, until in sorted(self._write_until.items()) if until > now]
            affected = {row["rack_id"] for row in snapshot["racks"] + deliveries
                        if row["requires_attention"]}
            affected.update(row["rack_id"] for row in cooldowns)
            blind_seconds = 0. if available else self._blind_seconds(now)
            observation_alert = not available and blind_seconds >= self.settings.observation_alert
            stopped = [thread.name for thread in (self.worker, self.responder)
                       if thread is not None and not thread.is_alive()]
            # 采样正常时，唯一写入位置也可能被长期占用。这里只告警，不强行解锁或重发。
            busy = self._writer_since is not None
            writer_seconds = max(0., now - self._writer_since) if busy else 0.
            writer_overdue = busy and writer_seconds >= self.settings.writer_alert
            write_fault = bool(self.audit_error or self.storage_error)
            attention = (bool(affected) or observation_alert or bool(stopped) or writer_overdue
                         or write_fault or bool(self._restoring))
            if self.audit_error:
                status = "audit_unavailable"
            elif self.storage_error:
                status = "recovery_store_unavailable"
            elif stopped:
                status = "worker_stopped"
            elif writer_overdue:
                status = "writer_overdue"
            elif self._restoring:
                status = "awaiting_reconciliation"
            elif not self.settings.auto_response:
                status = "disabled"
            elif self.run_status != "running":
                status = "inactive"
            elif not available or any(state["state"] == "observation_unavailable"
                                      for state in snapshot["racks"]):
                status = "observation_unavailable"
            elif attention:
                status = "attention_required"
            elif any(state["state"] in ("waiting_isolation", "isolation_lost")
                     for state in snapshot["racks"]):
                status = "waiting"
            else:
                status = "monitoring"
            return {**snapshot, "requires_attention": attention, "status": status,
                    "deliveries": deliveries, "affected_racks": sorted(affected),
                    "write_cooldowns": cooldowns,
                    "stopped_workers": stopped,
                    "observation_alert": observation_alert, "blind_seconds": round(blind_seconds, 3),
                    "delivery_timeout_seconds": self.settings.delivery_timeout,
                    "sampling": self._sampling, "writer_active": busy,
                    "waiting_proposals": len(self._waiters),
                    "writer_seconds": round(writer_seconds, 3), "writer_overdue": writer_overdue,
                    "writer_alert_seconds": self.settings.writer_alert,
                    "ready": available and not stopped and not writer_overdue and not write_fault and not self._restoring,
                    "forwarded_read_limit": self.settings.read_limit,
                    "forwarded_reads_denied": self._rejected_reads,
                    "reset_required": self.reset_required, "observation_error": self.error,
                    "episode_id": self.run_marker, "epoch": self.epoch,
                    "run_status": self.run_status, "auto_response": self.settings.auto_response,
                    "observation_available": available, "audit_error": self.audit_error,
                    "storage_error": self.storage_error, "recovery_enabled": self.store is not None,
                    "awaiting_reconciliation": len(self._restoring),
                    "recovered_pending": sum(row["recovered"] for row in deliveries),
                    "proposal_evaluated_monotonic": self.response_evaluated_at,
                    "proposal_source_version": self.response_evaluated_version,
                    "isolation_timeout_seconds": self.settings.isolation_timeout}

    def _record_response_state(self, diagnostics, now):
        """Bounded state-change/heartbeat audit, separate from command requests."""
        with self.lock:
            self.response_proposals = {}
            self.response_evaluated_at = now
            self.response_evaluated_version = self.sensors.get("version")
            for proposal in diagnostics:
                rack = Command.parse(**proposal["command"]).rack
                self.response_proposals.setdefault(rack, []).append(proposal)
            # 审计只需要机柜状态，省去生成整份健康报告和逐设备告警的工作。
            states = self._rack_snapshot(monotonic(), self._available())["racks"]
        for state in states:
            rack = state["rack_id"]
            last = state["last_attempt"] or {}
            result = last.get("result", {})
            # 仅用关键状态判断是否变化，避免读数的微小波动导致每轮都写入日志。
            signature = json.dumps({
                "state": state["state"], "attention": state["requires_attention"],
                "reasons": state["reason_codes"],
                "incident": state["incident"].get("phase"),
                "water_deferred": state["asset_plan"].get("defer_water"),
                "forecast_alerts": state["predictions"].get("alerts", []),
                "control_phase": state["control"].get("phase"),
                "zone": state["control"].get("zone"),
                "isolation_review": state["asset_plan"].get("defer_isolation"),
                "breaker_condition": state["breaker_condition"],
                "proposals": [(p["command"], p["status"], p["reason"]) for p in state["proposals"]],
                "last_command": last.get("command"), "last_status": result.get("status"),
                "last_reason": result.get("reason"), "last_tags": result.get("b_tags"),
            }, sort_keys=True)
            previous = self.response_audit_state.get(rack)
            changed = previous is None or previous[0] != signature
            if not changed and now - previous[1] < self.response_monitor.heartbeat_seconds:
                continue
            # 定期状态记录属于机柜，没有单独的命令请求。
            with _audit_context(None, "automatic"):
                self._emit({"event": "automatic_response_state", "assessment_id": uuid4().hex,
                            "episode_id": self.run_marker, "epoch": self.epoch, "rack_id": rack,
                            "cause": "transition" if changed else "periodic", "state": state,
                            "source_version": self.sensors.get("version")})
            self.response_audit_state[rack] = (signature, now)

    def respond_once(self):
        """Bounded automatic response for a running episode, without queued permits.

        Rebuild intent after every action/feedback refresh. Commands remain
        serialized with Agent writes; unknown delivery is never retried here.
        """
        results, visited = [], set()
        if not self.settings.auto_response:
            return results
        with self.lock:
            initial_epoch = self.epoch
        for _ in range(60):
            if self._heartbeat:
                self._heartbeat("response")
            with self._writer_slot() as acquired:
                if not acquired or self.stop_event.is_set() or self.audit_error or self.storage_error:
                    break
                try:
                    if self.epoch != initial_epoch or self.run_status != "running":
                        break
                    now = monotonic()
                    available = self._available()
                    with self.lock:
                        self.response_monitor.update(self.risks, self.actuators, now=now, available=available)
                    diagnostics = []
                    intents = self._response_intents(diagnostics) if available else []
                    # 诊断和实际选择共用同一组等待项，刚好满两秒的提议可以重新审核。
                    waiting = {intent for intent in intents
                               if now - self.response_attempts.get(intent, -float("inf")) < 2.0}
                    for proposal in diagnostics:
                        intent = (proposal["command"]["name"], proposal["command"]["value"])
                        if proposal["status"] == "candidate" and intent in waiting:
                            proposal.update(status="waiting", reason="RETRY_INTERVAL")
                    self._record_response_state(diagnostics, now)

                    # 只取第一项。写入和回读后，下一轮必须根据当前证据重新排序。
                    candidate = next((item for item in intents if item not in visited and item not in waiting), None)
                    if candidate is None:
                        break
                    name, value = candidate
                    visited.add(candidate)
                    self.response_attempts[candidate] = now
                    proposal_version = self.sensors.get("version")
                    cmd = Command.parse(name, value)
                    result = self._logged_command(cmd, requested_value=value, source="automatic",
                                                  expected_epoch=initial_epoch, acquired=acquired)
                    with self.lock:
                        if self.epoch == initial_epoch:
                            self.response_results[cmd.rack] = {
                                "command": {"name": name, "value": value}, "result": deepcopy(result),
                                "attempted_monotonic": now, "source_version_before_attempt": proposal_version}
                    results.append({"name": name, "value": value, **result})
                except Exception as exc:
                    LOG.error("Automatic response failed closed: %s", type(exc).__name__)
                    break
        return results

    # 后台线程的启动与停止

    def _scheduled_sample(self):
        # A short POST normally supplies its own full readback. Give that
        # refresh a head start, but keep sampling during a stalled POST.
        with self._changed:
            self._sampler_due = True
            previous = self.last_sample
        try:
            with self._changed:
                if self._writer_since is not None:
                    self._changed.wait_for(lambda: self._writer_since is None or self.stop_event.is_set(),
                                           timeout=min(.025, self.settings.poll_interval))
                if self.stop_event.is_set() or (self.last_sample != previous and self._available()):
                    return
            ok = self.sample_once()
            # A frame spanning the end of a POST is ambiguous. Discard it,
            # then try a fresh GET immediately, never replay the command.
            if not ok and self.error == "POST_WRITE_REFRESH_REQUIRED" and not self.stop_event.is_set():
                self.sample_once()
        finally:
            with self.lock:
                self._sampler_due = False
                if self.settings.auto_response and not self.stop_event.is_set():
                    self._response_priority = True
                    self._response_due.set()
                self._wake_next()

    def start(self, heartbeat=None):
        if self.worker is not None:
            raise RuntimeError("Sampler already started.")
        self._heartbeat = heartbeat

        def sample_loop():
            while not self.stop_event.is_set():
                self._scheduled_sample()
                if heartbeat:
                    # 即使上游不可用，完成一次失败的采样也说明线程仍在运行。
                    heartbeat("sample" if self.settings.auto_response else "sample_only")
                    with self.lock:
                        since = self._writer_since
                    if since is not None:
                        heartbeat(("writer", monotonic() - since))
                self.stop_event.wait(self.settings.poll_interval)

        def response_loop():
            while True:
                self._response_due.wait()
                self._response_due.clear()
                if self.stop_event.is_set():
                    return
                try:
                    self.respond_once()
                finally:
                    with self.lock:
                        self._response_priority = self._response_due.is_set()
                        self._wake_next()

        if self.settings.auto_response:
            self.responder = Thread(target=response_loop, name="automatic-response", daemon=True)
            self.responder.start()
        self.worker = Thread(target=sample_loop, name="continuous-observation", daemon=True)
        self.worker.start()

    def stop(self):
        self.stop_event.set()
        with self.lock:
            for turn in self._waiters:
                turn.notify()
            self._changed.notify_all()
        self._response_due.set()
        for thread in (self.worker, self.responder):
            if thread:
                thread.join(timeout=self.settings.timeout * 7 + 1)


def create_app(runtime):
    """注册 Flask 路由。创建应用不会启动采样线程或向 Controller 发请求。"""
    runtime.settings.require_roles()
    app = Flask(__name__)
    app.config["MAX_CONTENT_LENGTH"] = 4096
    app.extensions["proxy_runtime"] = runtime
    feed = DecisionFeed(getattr(runtime.audit, "path", None), runtime.process_id)

    def authenticated(token):
        return compare_digest(request.headers.get("Authorization", "").encode(),
                              f"Bearer {token}".encode())

    @app.before_request
    def authenticate():
        # Controller 凭证只用于上游，不能用于进入 Proxy。
        if request.method in ("GET", "HEAD") and request.path in (
                "/proxy/health", "/proxy/live", "/aegis/ui", "/static/decisions.css", "/static/decisions.js"):
            return None
        if request.endpoint in ("decision_feed", "response_status"):
            token = runtime.settings.operator_token
        elif request.endpoint in ("command", "read"):
            token = runtime.settings.agent_token
        else:
            return jsonify(error="Route not exposed"), 404
        if not authenticated(token):
            return jsonify(error="Unauthorized"), 401

    @app.after_request
    def prevent_storage(response):
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.get("/aegis/ui")
    def decision_page():
        response = app.make_response(render_template("decisions.html"))
        response.headers["Content-Security-Policy"] = ("default-src 'self'; script-src 'self'; style-src 'self'; "
                                                      "connect-src 'self'; object-src 'none'; frame-ancestors 'none'; "
                                                      "form-action 'none'; base-uri 'none'")
        return response

    @app.get("/aegis/decisions")
    def decision_feed():
        state = runtime.response_snapshot()
        response = jsonify(**feed.snapshot(), episode=state["episode_id"], run_status=state["run_status"],
                           ready=state["ready"], observation_available=state["observation_available"],
                           writer_overdue=state["writer_overdue"], writer_seconds=state["writer_seconds"],
                           auto_response=state["auto_response"],
                           deliveries=state["deliveries"], write_cooldowns=state["write_cooldowns"],
                           audit_error=state["audit_error"], storage_error=state["storage_error"],
                           awaiting_reconciliation=state["awaiting_reconciliation"],
                           recovered_pending=state["recovered_pending"],
                           stopped_workers=state["stopped_workers"],
                           observation_alert=state["observation_alert"])
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.get("/proxy/live")
    def live():
        return jsonify(status="alive")

    @app.get("/proxy/health")
    def health():
        # live 只说明进程还能应答。health 还检查观测时效、后台线程和写入耗时。
        response = runtime.response_snapshot()
        ready = response["ready"]
        if not authenticated(runtime.settings.operator_token):
            return jsonify(status="ok" if ready else "degraded", ready=ready), 200 if ready else 503
        return jsonify(status="ok" if ready else "degraded", ready=ready,
                       auto_response=runtime.settings.auto_response,
                       response_status=response["status"],
                       audit_error=response["audit_error"], storage_error=response["storage_error"],
                       recovery_enabled=response["recovery_enabled"],
                       awaiting_reconciliation=response["awaiting_reconciliation"],
                       recovered_pending=response["recovered_pending"],
                       observation_alert=response["observation_alert"],
                       response_attention_required=response["requires_attention"],
                       response_affected_racks=response["affected_racks"],
                       observation_error=response["observation_error"],
                       reset_required=response["reset_required"]), 200 if ready else 503

    @app.get("/proxy/response")
    def response_status():
        response = jsonify(runtime.response_snapshot())
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.post("/actuator/<name>/command")
    def command(name):
        payload = request.get_json(silent=True)
        try:
            if not isinstance(payload, dict) or set(payload) != {"value"} or request.query_string:
                raise ValueError("Expected only a binary value.")
            # HTTP 层检查请求字段，设备名和值由 runtime.command 统一校验。
            result = runtime.command(name, payload["value"])
        except ValueError:
            return jsonify(error="Expected a known actuator and JSON {value: 0 or 1}."), 400
        LOG.info("%s", json.dumps({"event": "proxy_command", "name": name,
                                   "requested": payload["value"], **result}))
        response = jsonify(result)
        if result.get("request_id"):
            response.headers["X-Request-ID"] = result["request_id"]
        return response

    @app.get("/<path:path>")
    def read(path):
        if path not in READ_PATHS and not HISTORY.fullmatch(path):
            return jsonify(error="Read route not exposed by this proxy."), 404
        if not runtime.admit_forwarded_read():
            return jsonify(error="Forwarded read budget exhausted."), 429
        try:
            # Separate connection from the sampler's Session. Never proxy cookies,
            # arbitrary headers, or a user-supplied destination URL.
            with requests.Session() as session:
                session.trust_env = False
                upstream = session.get(f"{runtime.url}/{path}", params=list(request.args.items(multi=True)),
                                       headers={"Authorization": f"Bearer {runtime.settings.token}"},
                                       timeout=runtime.settings.timeout, allow_redirects=False)
            return Response(upstream.content, status=upstream.status_code,
                            content_type=upstream.headers.get("Content-Type", "application/json"))
        except requests.RequestException:
            return jsonify(error="Controller read unavailable"), 502

    return app


def main(heartbeat=None):
    load_dotenv(Path(__file__).with_name(".env"))
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    settings = Settings.from_env()
    _, proxy_url = local_endpoints(os.environ)
    path = Path(os.getenv("PROXY_AUDIT_LOG", "logs/proxy/audit.jsonl"))
    if not path.is_absolute():
        path = Path(__file__).resolve().parent / path
    state_path = Path(__file__).resolve().parent / os.getenv("PROXY_RECOVERY_DB", "logs/proxy/recovery.sqlite3")
    if path.resolve() in {Path(str(state_path.resolve()) + suffix)
                          for suffix in ("", ".lock", "-journal", "-wal", "-shm")}:
        raise ValueError("Audit and recovery files must be separate.")
    with RecoveryStore(state_path, settings.controller_url) as store:
        audit = JsonlAudit(path)
        try:
            runtime = ProxyRuntime(settings, audit=audit, store=store)
            with _audit_context(None, "system"):
                runtime._emit({"event": "proxy_started", "pending_count": len(runtime._restoring)})
            app = create_app(runtime)
            # 先绑定端口，防止第二个实例在发现端口冲突前启动自动响应。
            with make_server("127.0.0.1", int(proxy_url.rsplit(":", 1)[1]), app, threaded=True) as server:
                try:
                    runtime.start(heartbeat)
                    server.serve_forever()
                finally:
                    runtime.stop()
        finally:
            audit.close()


if __name__ == "__main__":
    main()
