# Jiaqi C 对齐 B Assessment

上游：`Assessment` 分支，提交 `f3c2468b3529e714244c1977ea2b6336aa4f4ed7`。
该分支是独立根提交的代码快照，与 main 无共同祖先。本次选择导入 B 改动及原测试，
不合并快照的历史，不覆盖 A 的 `proxy_app.py` 或 C 已修复的重置/过期检查。
上游 README 完整保留为 `B_ASSESSMENT_UPSTREAM.md`。

## 审查结论

B 可用作风险输入，但不能把整套启动器原样接到团队代理。

- 优点：区分实测与估计、按命令审查、保留人员不确定性、检查采样年龄与反馈，
  有重复帧、故障恢复、临界值和随机场景回归测试。邻居风险也纳入观测。
- `review_command()` 外层 `block/trust_level` 是命令判断；只取 `observation`
  会丢掉其否决结果。新桥接器检查设备、数值、rack、run，再交给 C。
- B 的 AgentTrustAuditor 实际还调用 root `safety_policy.command_allowed`。
  因此它包含部分动作策略，并非纯风险分类。现在采用 B 与 C 双重约束：
  B 不允许的原命令绝不放行，B 允许仍须通过 C。保守性可能降低得分，不能声称策略最优。
- `p_occ == 0`、`occupancy_latched == False` 是启发式结果，B 明确仍返回
  `clearance_verified=False`。C 不将其转换为无人证明，继续禁止放气与锁门。
- B 有独立 `run_b_proxy.py`，其中自动警报线程会直接写 Controller。
  **团队统一路径不能同时运行它**；本次只调用其无网络的 BAssessment 类。
- B 的旧 tuple 模板路径有耗时检查，但不能替代 C 在日志完成后的最终证据复核。
  当前整条链路尚未证明满足 2ms 或任何硬实时约束。
- B 的 clock 参数没有贯穿所有子估计器；生产接入必须在同一进程使用 monotonic。
  回归测试显式统一了子模块时钟，不支持跨电脑直接传 monotonic 时间戳。

## 新正式接法

```python
from safety_adapter import configure_b_assessment
from proxy_app import create_app

# 启动时配置一次。频率来自实际 Controller 配置，不能凭空猜。
bridge = configure_b_assessment(
    epoch=confirmed_episode_id,
    controller_url=controller_url,
    simulation_tick_hz=actual_tick_hz,
)
app = create_app(controller_url=controller_url, token=runtime_token,
                 reviewer=bridge.review_command)

# A 后台取得完整原始帧，并在收到响应时分别记录 monotonic 接收时间：
bridge.publish_frame(raw_sensors, raw_actuators,
                     sensor_received_at=sensor_received_at,
                     actuator_received_at=actuator_received_at)

# 确认 Controller 重置后、下一帧前：
bridge.reset(confirmed_new_episode_id)
```

流程：A 收帧 -> B observe_many -> 共享缓存 -> 请求到来 -> B 针对这条命令审查
-> C 裁决及日志 -> A 唯一执行模块发送。
C 不自行联网采样，不重算 B 的温度/烟雾趋势，也不发送设备命令。
此路径与旧 `publish_risk_assessment` 手动发布模式二选一，不混用。
默认启动脚本不会自动添加 A 后台采样；没有接入帧时仍然拒绝。

输入必须是官方原始质量数据。官方 `SimulationEngine.measurement_quality` 中
`age_seconds = model.tick - model.last_good_tick`，实际是 tick 差。
桥接器给 B 原始帧，只给 C 转换后的秒值；不修改原数据，不重复转换。
C 自身仍有 2 秒保守上限，B 的 `2 / tick_hz` 窗口不是放宽 C 的许可。
没有独立的 proposal source_tick/world_tick 就保留 None，绝不拿 version 冒充。

## C 的动作逻辑

1. 校验命令、B 命令绑定、来源、run、证据期限；失败关闭并记录。
2. B 否决时，原命令一定被拦截。若当前温度/烟雾完整新鲜、B 指示火情，
   可以替换为尚未请求的警报/疏散灯。不会重新发送被 B 否决的同一条命令。
3. B 允许时仍执行 C 的设备约束；喷水需实际断电与上下层低功率反馈，
   放气与锁门仍拒绝。C 原有经过检查的第一响应替代动作仍保留。
4. 每个替代动作独立检查；命令回执不是有效反馈，不把“断电+喷水”一次打包。
5. 审计完成后再次检查 reset generation、快照修订、B 缓存截止时间、
   传感器和执行器期限。HVAC 许可还受邻居空气证据期限约束。
6. 返回 allow/block/replace 给 A；最终执行后到下一条命令之间的跨组件原子性，
   仍须统一执行器联调确认，当前代码没有声称解决网络发送瞬间的重置竞态。

## 需要团队接线的部分

A：把真实后台完整帧、分别记录的接收时间、确认的 episode 与 tick 频率接入桥接器；
保持只从统一执行器写设备。不要把已换算过的年龄再次输入。
B：风险/趋势计算实现保持本次上游版本；后续调整 trust 策略应连同回归测试同步。
source_tick/world_tick 没有可靠来源时不补造。
共同：实际 Agent -> Proxy -> Controller 联调，确认发送前 reset/期限复核与设备 effective 反馈。
本次测试使用假 HTTP，没有操作运行中的机房，不等同于真实比赛成绩评估。

## 验证

新增 `tests/test_b_c_bridge.py` 覆盖真实 B -> C -> A 唯一写入、B 否决与振荡、
重复帧、版本回退、同名 reset、错误命令绑定、概率零不放气、年龄转换、
日志期间 reset/B 截止时间过期，以及安全替代。

```bash
python -B -m unittest discover -s tests -q
python -B -m c_safety.unified_demo
```

官方模板路径检查需设置 `SIEMENS_PROXY_TEMPLATE`，否则该项会显式跳过。

本机验证结果：配置官方模板路径后，199 项测试全部通过、无跳过；统一离线演示也通过。
其中新增 13 项 B/C 对接回归测试。没有进行真实机房全场景评分或硬实时性能认证。
