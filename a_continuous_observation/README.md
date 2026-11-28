# A · 持续观测和清洗

A 默认每 0.5 秒批量 GET 一次全场传感器和执行器，各自记录本地单调接收时间。
每柜交付上下层共 20 路传感器，以及全部 8 类执行器反馈：门锁、警报、疏散灯、
灭火泵、电源断路器、喷水设备、空调、排风设备。全场正常时共 80 个设备反馈。
保留原始质量状态、采样 tick 和年龄。去重后的有效历史最多每通道 30 条。

## 团队统一入口

在仓库根目录运行 `python proxy_app.py`。Proxy 是唯一采样调度者，通过
`collector.collect(..., fetch=...)` 使用统一配置的超时、Token 和禁止跳转的 HTTP 连接，
再调用 `ObservationService.ingest()` 和 `latest_frame()` 获取清洗帧。
此模式下 **不调用 A 的 `start()`，不用另外启动 A 服务**。

Proxy 检查 Controller episode 和时钟频率，在确认换轮时调用 `reset(run_id)`，
同时清理 A/B/C 的历史。A 的 `max_age_seconds` 使用 Proxy 的有效期设置。
接收时间仍来自原始 HTTP 响应；`quality.age_seconds` 保留模拟 tick 年龄，
由 B 内部换算、Proxy 为 C 的独立副本换算，避免重复除以 tick 频率。

执行器请求失败时 A 交付空反馈和 `None` 接收时间，Proxy 会标记不可执行，
不能继续用之前的完整观测冒充这一轮结果。未知的 tick 回退仍需检查运行边界。

## 独立使用 A 接入 B

下面是独立使用 A 后台服务的示例，不要在已运行的团队 Proxy 中重复启动。
在持有 B 实例的进程启动服务，使用 Controller 的实际仿真频率配置 B。
采集频率和仿真 tick 频率分别配置。

```python
from a_continuous_observation.observation_service import ObservationService
from b_risk import BAssessment

assessment = BAssessment(simulation_tick_hz=controller_tick_hz)

def publish(run_id, **frame):
    assessment.begin_run(run_id)
    assessment.observe_many(**frame)

service = ObservationService(controller_url, controller_token, publish_frame=publish)
service.start()
# 进程关闭时调用 service.stop()
```

整轮回调为 B 提供同一轮的 10 柜快照。执行器读取失败时，传递空反馈和
`None` 接收时间。Controller 版本回退时 A 会切换运行标识。如果测试流程主动
重置 Controller 且版本继续递增，应停止并重启 A 来隔离两轮历史。

从仓库根目录运行：

```sh
python3 -B -m a_continuous_observation.observation_service --preview-rack 5
python3 -B -m a_continuous_observation.record_observations for_b.jsonl
python3 -B -m unittest discover -s tests -v
```

实时采集和录制默认连接 `127.0.0.1:6060`。可设置 `CONTROLLER_URL`，
并在提示时输入 Controller token，或使用脚本支持的 `AGENT_TOKEN` 环境变量。
