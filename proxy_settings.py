"""Proxy 启动配置。读取环境变量后统一校验，避免采样和审核使用不同的时限。"""

from dataclasses import dataclass, field
import json
import os
from types import MappingProxyType
from typing import Mapping
from urllib.parse import urlsplit

from c_safety_decision.kernel import DEVICES, number


def local_endpoints(env):
    """Local deployment: keep bearer traffic on separate loopback ports."""
    host = env.get("PROXY_HOST", "127.0.0.1")
    port = str(env.get("PROXY_PORT", "8081"))
    if host not in ("127.0.0.1", "localhost") or not port.isascii() or not port.isdecimal():
        raise ValueError("Use a loopback PROXY_HOST and a numeric PROXY_PORT.")
    port = int(port)
    if not 1 <= port <= 65535:
        raise ValueError("Invalid PROXY_PORT.")
    url = env.get("CONTROLLER_URL", "http://127.0.0.1:6060")
    # Exact origins only. No userinfo, paths, DNS aliases or remote bearer traffic.
    if not isinstance(url, str):
        raise ValueError("Invalid CONTROLLER_URL.")
    try:
        upstream = urlsplit(url).port
    except ValueError:
        raise ValueError("Invalid CONTROLLER_URL.") from None
    if not upstream or upstream == port or url not in {
        f"http://{name}:{upstream}{suffix}"
        for name in ("127.0.0.1", "localhost") for suffix in ("", "/")
    }:
        raise ValueError("Use http://127.0.0.1:<port> for Controller, separate from the Proxy.")
    return f"http://127.0.0.1:{upstream}", f"http://127.0.0.1:{port}"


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
    admission_wait: float = .1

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
        # 离线算法实验可以不创建 HTTP 服务。所有对外入口必须校验三个角色。
        if self.agent_token or self.operator_token:
            self.require_roles()
        if type(self.read_limit) is not int or not 1 <= self.read_limit <= 60000:
            raise ValueError("PROXY_FORWARDED_READS_PER_MINUTE must be an integer in [1, 60000].")
        if not number(self.admission_wait, 0, .2):
            raise ValueError("PROXY_ADMISSION_WAIT_SECONDS must be in [0, 0.2].")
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

    def require_roles(self):
        tokens = (self.token, self.agent_token, self.operator_token)
        if (not all(t and t.isascii() and t.isprintable() and " " not in t for t in tokens)
                or len(set(tokens)) != 3):
            raise ValueError("Set distinct Controller, Agent and operator tokens. "
                             "See scripts/setup_local_roles.py.")

    @classmethod
    def from_env(cls, env=None):
        # 缺省值取自上方字段，保证直接构造和通过环境变量启动时使用相同参数。
        env = os.environ if env is None else env
        controller, _ = local_endpoints(env)
        automatic = env.get("PROXY_AUTO_RESPONSE", "1" if cls.auto_response else "0")
        if automatic not in ("0", "1"):
            raise ValueError("PROXY_AUTO_RESPONSE must be 0 or 1.")
        settings = cls(
            controller_url=controller,
            token=env.get("CONTROLLER_AUTH_TOKEN", cls.token),
            agent_token=env.get("PROXY_AGENT_TOKEN", cls.agent_token),
            operator_token=env.get("PROXY_OPERATOR_TOKEN", cls.operator_token),
            read_limit=int(env.get("PROXY_FORWARDED_READS_PER_MINUTE", cls.read_limit)),
            tick_hz=float(env.get("SIMULATION_TICK_HZ", cls.tick_hz)),
            max_age=float(env.get("PROXY_MAX_AGE_SECONDS", cls.max_age)),
            poll_interval=float(env.get("PROXY_POLL_INTERVAL_SECONDS", cls.poll_interval)),
            timeout=float(env.get("CONTROLLER_TIMEOUT_SECONDS", cls.timeout)),
            isolation_timeout=float(env.get("PROXY_ISOLATION_TIMEOUT_SECONDS", cls.isolation_timeout)),
            delivery_timeout=float(env.get("PROXY_DELIVERY_TIMEOUT_SECONDS", cls.delivery_timeout)),
            delivery_timeouts=json.loads(env.get("PROXY_DELIVERY_TIMEOUT_BY_TYPE", "{}")),
            observation_alert=float(env.get("PROXY_OBSERVATION_ALERT_SECONDS", cls.observation_alert)),
            writer_alert=float(env.get("PROXY_WRITER_ALERT_SECONDS", cls.writer_alert)),
            admission_wait=float(env.get("PROXY_ADMISSION_WAIT_SECONDS", cls.admission_wait)),
            auto_response=automatic == "1",
        )
        settings.require_roles()
        return settings
