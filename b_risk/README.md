# B 风险判断模块

来源：[Assessment 分支提交 f3c2468](https://github.com/ynlabs/hackatum26-siemens/commit/f3c2468b3529e714244c1977ea2b6336aa4f4ed7)。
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

## B→C 当前接法

`c_safety_decision/b_bridge.py` 已适配本包：A 发布同一进程的原始完整帧，
桥接器调用 B 的命令级审查，再交给 C。外层 block/trust_level 不会被丢弃。
B 读取原始 tick 年龄，C 读取桥接器转换后的秒值，两者都不替换原接收时间。
具体调用见 [B/C 对齐说明](../docs/B_C_ALIGNMENT.md)。

`proposal_policy.py` 仍是 B 内部提案预检查；最终许可还须通过 C 的设备规则。
B 对原命令的否决不能被 C 放行；C 可在火情及反馈有效时审核独立的警报/疏散灯替代。
A 的采样与统一执行入口尚未实现，当前测试不代表完整运行链路。
