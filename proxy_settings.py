"""Proxy 启动配置。读取环境变量后统一校验，避免采样和审核使用不同的时限。"""

from dataclasses import dataclass, field
import json
import os
from types import MappingProxyType
from typing import Mapping
from urllib.parse import urlsplit

from c_safety_decision.kernel import DEVICES, number


@dataclass(frozen=True)
class Settings:
    controller_url: str = "http://127.0.0.1:6060"
    token: str = field(default="", repr=False)
    tick_hz: float = 1.0
    max_age: float = 2.0
    poll_interval: float = .25
    timeout: float = 1.0
    auto_response: bool = True
    isolation_timeout: float = 10.0
    delivery_timeout: float = 10.0
    observation_alert: float = 5.0
    agent_token: str = field(default="", repr=False)
    operator_token: str = field(default="", repr=False)
    read_limit: int = 120
    delivery_timeouts: Mapping[str, float] = field(default_factory=dict)
    writer_alert: float = 5.0

    def __post_init__(self):
        if type(self.auto_response) is not bool:
            raise ValueError("auto_response must be a boolean.")
        parsed = urlsplit(self.controller_url)
        if (parsed.scheme not in ("http", "https") or not parsed.hostname
                or parsed.username or parsed.password or parsed.query or parsed.fragment
                or parsed.path not in ("", "/")):
            raise ValueError("CONTROLLER_URL must be an HTTP(S) origin without credentials.")
        if not self.token or self.token.strip() != self.token or any(c.isspace() for c in self.token):
            raise ValueError("Set CONTROLLER_AUTH_TOKEN in the local .env before starting.")
        # 兼容比赛时的共享令牌。启用角色隔离后，三种凭证必须齐全且各不相同。
        if self.agent_token or self.operator_token:
            tokens = (self.token, self.agent_token, self.operator_token)
            if (not all(t and t.isascii() and t.isprintable() and " " not in t for t in tokens)
                    or len(set(tokens)) != 3):
                raise ValueError("Provide three distinct nonempty ASCII tokens without whitespace.")
        if type(self.read_limit) is not int or not 1 <= self.read_limit <= 60000:
            raise ValueError("PROXY_FORWARDED_READS_PER_MINUTE must be an integer in [1, 60000].")
        # 设备类型只影响多久后提醒操作员，不改变命令是否获准。
        if (not isinstance(self.delivery_timeouts, Mapping)
                or any(name not in DEVICES or not number(delay, .001)
                       for name, delay in self.delivery_timeouts.items())):
            raise ValueError("PROXY_DELIVERY_TIMEOUT_BY_TYPE must map known device types to positive seconds.")
        object.__setattr__(self, "delivery_timeouts", MappingProxyType(dict(self.delivery_timeouts)))
        if not number(self.tick_hz):
            raise ValueError("SIMULATION_TICK_HZ must be finite and nonnegative.")
        for value in (self.max_age, self.poll_interval, self.timeout, self.isolation_timeout,
                      self.delivery_timeout, self.observation_alert, self.writer_alert):
            if not number(value, .001):
                raise ValueError("Timing settings must be finite and positive.")

    @classmethod
    def from_env(cls):
        # 缺省值取自上方字段，保证直接构造和通过环境变量启动时使用相同参数。
        automatic = os.getenv("PROXY_AUTO_RESPONSE", "1" if cls.auto_response else "0")
        if automatic not in ("0", "1"):
            raise ValueError("PROXY_AUTO_RESPONSE must be 0 or 1.")
        return cls(
            controller_url=os.getenv("CONTROLLER_URL", cls.controller_url),
            token=os.getenv("CONTROLLER_AUTH_TOKEN", cls.token),
            agent_token=os.getenv("PROXY_AGENT_TOKEN", cls.agent_token),
            operator_token=os.getenv("PROXY_OPERATOR_TOKEN", cls.operator_token),
            read_limit=int(os.getenv("PROXY_FORWARDED_READS_PER_MINUTE", cls.read_limit)),
            tick_hz=float(os.getenv("SIMULATION_TICK_HZ", cls.tick_hz)),
            max_age=float(os.getenv("PROXY_MAX_AGE_SECONDS", cls.max_age)),
            poll_interval=float(os.getenv("PROXY_POLL_INTERVAL_SECONDS", cls.poll_interval)),
            timeout=float(os.getenv("CONTROLLER_TIMEOUT_SECONDS", cls.timeout)),
            isolation_timeout=float(os.getenv("PROXY_ISOLATION_TIMEOUT_SECONDS", cls.isolation_timeout)),
            delivery_timeout=float(os.getenv("PROXY_DELIVERY_TIMEOUT_SECONDS", cls.delivery_timeout)),
            delivery_timeouts=json.loads(os.getenv("PROXY_DELIVERY_TIMEOUT_BY_TYPE", "{}")),
            observation_alert=float(os.getenv("PROXY_OBSERVATION_ALERT_SECONDS", cls.observation_alert)),
            writer_alert=float(os.getenv("PROXY_WRITER_ALERT_SECONDS", cls.writer_alert)),
            auto_response=automatic == "1",
        )
