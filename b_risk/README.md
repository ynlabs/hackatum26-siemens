# B 风险判断模块

来源：[Assessment 分支提交 0c9ce02](https://github.com/ynlabs/hackatum26-siemens/commit/0c9ce0295500fe0ba2e688ced6f64f267eec49e3)。
在原 `f3c2468` 导入基础上更新 `b_assessment.py`、`interlock.py`、`occupancy_risk.py`
与 `safety_policy.py`（本项目名为 `proposal_policy.py`），调整为包内导入。
集成时补齐 `agent_trust.py` 对解锁与停气策略的调用，上游审查器原先未委派这两类命令；
传感器证据、时效与反复切换检查仍然保留。
另有一项集成修正：反复切换历史及 `ACTUATOR_OSCILLATION` 标签继续保留，
但仅在本地策略已允许 `sprinkler=0` 或 `gas_pump=0` 时，反复切换本身不否决停止释放。
重新开启仍受反复切换否决；策略不允许、证据盲区/过期、提案过期或时序矛盾仍然拦截。
审查记录中的 `oscillation_veto` 标明本次反复切换是否实际构成否决。
主动火灾响应由统一 `proxy_app.py` 调度，经 B、C 审查后进入同一执行与审计链路；
不启用队友分支的独立 `run_b_proxy.py`、旧 Proxy 或 C 副本。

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
  新版已覆盖解锁和停止放气，并支持满足证据条件的断电、喷淋与停水；
  C 仍独立复核原始观测，B 的许可不等于已执行。

## 本次火灾策略更新

- 新鲜温度达到 45°C 且烟雾达到 2 时标记 `early_fire_evidence`。
- 火灾疏散窗口要求门锁请求及回读已解锁，警报和疏散灯的请求值均为 1、
  有效值均至少 0.7，缺测或再次有人会中断窗口。
- 喷淋启动需本柜新鲜温烟、断电器请求为 1 且无故障有效值至少 0.95、
  上下两路新鲜负载均不超过 0.25 kW。停水用 0.45 kW 保持带，避免启动延迟期间反复取消。
- 放气后必须确认泵关闭、两路灭火剂为零、两路氧气均至少 19.5%，
  才重新累计人员风险衰减窗口。即使 `p_occ=0`，仍没有独立清场证明，启动放气继续拦截。

这些是比赛模拟器参数。队友进程内评分结果不能直接当作统一 HTTP Proxy 的测试成绩。

统一入口已接入队友 A 的采集/清洗帧及执行流程；真实环境动态联调仍待完成，参见根目录 README。

B 独立启动器的自动救援线程不属于团队 Proxy，不在本包启动。主动响应已由
`ProxyRuntime.respond_once()` 经标准审核/统一执行路径实现，不能另起旁路写设备。
与 `jiaqi_Cpart@3937493` 合并时保留以上停水/停气振荡修复；C 的独立规则见
[C/B 对齐说明](../docs/C_B_PROXY_ALIGNMENT.md)。
