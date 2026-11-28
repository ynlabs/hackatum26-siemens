# B 风险判断模块

来源：[Assessment 分支提交 0c9ce02](https://github.com/ynlabs/hackatum26-siemens/commit/0c9ce0295500fe0ba2e688ced6f64f267eec49e3)。
本次从该提交的源码快照导入 B，调整为包内导入，保留队友的判断算法。
未导入其旧 Proxy、A 采样启动器、C 副本及模板执行路径，避免覆盖当前团队结构。

| 文件 | 用途 |
|---|---|
| `b_assessment.py` | 统一入口，维护风险快照并审查具体命令 |
| `occupancy_risk.py` | 人员风险、疏散证据、邻柜影响 |
| `sensor_evidence.py` | 传感器质量、历史与缺测解释 |
| `interlock.py` | 温度/烟雾趋势与设备反馈 |
| `risk_estimator.py` | 基础观测校验、人员证据与时间换算 |
| `agent_trust.py` | 提案延迟、盲区、反复切换等命令级审查 |
| `proposal_policy.py` | 原 `safety_policy.py`，B 的提案预检查依赖；不是当前 C 的最终裁决 |
| `replay_b.py` | 离线读取 JSONL，输出 B 判断，不发送设备命令 |

## 调用入口

```python
from b_risk import BAssessment

b = BAssessment(simulation_tick_hz=1.0)
b.begin_run(run_id)
risk_by_rack = b.observe_many(
    range(1, 11), sensor_snapshot, actuator_snapshot,
    sensor_received_at=sensor_received_at,
    actuator_received_at=actuator_received_at,
)
card = b.review_command("rack5-alarm", 1)
```

变量由 A 提供。两份接收时间用同一代理进程的单调时钟；保留完整 readings、quality、version、details。
可用 `observe(rack_id, ...)` 接收单柜观测，但邻柜判断需要对应邻柜的证据。
`begin_run()` 用于外部确认新一轮后清理 B 历史；同一 run_id 不会触发重置。

## 测试与回放

从仓库根目录执行：

```bash
python -B -m unittest discover -s tests -v
python -B -m b_risk.replay_b tests/data/rack5-recorded.jsonl --tick-hz 1 --proposal rack5-alarm=1
```

`--tick-hz` 须与录制时的 Controller 配置一致；上面以 1 Hz 作调用示例。
回放只输出判断，`--proposal` 是离线诊断请求，不会控制机房。
数据来自队友分支，来源说明见 [tests/data/README.md](../tests/data/README.md)。

## B→C 边界与统一入口

- `observe/current` 返回机柜风险概况，保留 C 需要的 `rack_id`、`occupancy`、
  `proposal_review`、`hazard_active`、`hazard_projected`、`reason_codes`。
  发布给 C 时仍须配上 B 实际使用的那份原始观测及原接收时间。
- `review_command` 返回具体提案的 `block`、`trust_level`、`tags`、`observation` 等，
  **不能直接当作 C 的风险发布参数**。C 不消费这些命令级否决字段；
  `proxy_app.py` 在执行侧落实 B 否决，并独立审核 C 的每项替代动作。
- B 按 `simulation_tick_hz` 将上游 `quality.age_seconds` 的 tick 差换算为秒；
  C 把该字段当秒。`proxy_app.py` 给 B 原始观测、给 C 独立换算后的副本，
  并以 `PROXY_MAX_AGE_SECONDS` 为两者设置同一个有效期。独立调用模块仍需处理这些差异。
- `proposal_policy.py` 保留队友 B 内部依赖的规则，不替换 `c_safety_decision/kernel.py`。
  本次已对齐停源/解锁的命令审查路由，入口仍不会绕过其他 B 否决。
  早期火情、隔离/停水与 C 的对应关系见 [适配说明](../docs/C_B_PROXY_ALIGNMENT.md)。

统一入口已接入队友 A 的采集/清洗帧及执行流程；真实环境动态联调仍待完成，参见根目录 README。

B 独立启动器的自动救援线程不属于团队 Proxy，不在本包启动。需要主动救援时，
应将意图接入标准 Proxy 的审核/统一执行路径，不能旁路直接写设备。
