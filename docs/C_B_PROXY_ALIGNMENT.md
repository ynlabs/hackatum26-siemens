# C 对齐 B 新版：只使用标准 Proxy

基线 main `9788a09`；B 更新为 Assessment `0c9ce02`（前版 `f3c2468`）。
C 的更改在 `jiaqi_Cpart`，不直接改队友远端分支或 main。

## 唯一运行路径

```text
proxy_app.py -> A collect/ingest/latest_frame
             -> 同一份 B.observe_many + C.publish
Agent 命令 -> B.review_command + C.review_command
             -> 每项动作重新审核 -> Proxy._send/_deliver -> Controller
```

A/B/C 各一个实例，只由 Proxy 调度；沿用 main 的请求 ID、episode、观测引用和审计导出。
已移除 Jiaqi 旧的 `AssessmentBridge/configure_b_assessment`，避免另建 B 和 C 缓存。
`safety_adapter` 是旧接口兼容层，正式入口不使用它的单例。
不导入 B 根目录启动器、四个救援写线程、旧模板入口、score_fire 脚本或其成绩作为验证结果。
本次 `proxy_app.py`、`proxy_audit.py` 和 A 代码与 main 基线相同。

## 具体适配

| B 更新 | C 对应行为 |
|---|---|
| `early_fire_evidence` | C 接收这一布尔字段，用于火情许可/替代判断；设备规则另查新鲜温度≥45℃及烟雾≥2，两种测量佐证，单一轻微高温不足以断电或喷水 |
| 警报、疏散灯最低可用反馈 0.7 | 断电前检查两者 commanded=1、effective≥0.7、无故障，且门 requested/effective 为解锁；不是人员清空证书 |
| 喷水隔离确认 | C 独立检查 breaker commanded=1、effective≥0.95、无故障，上下两路新鲜负载≤0.25 kW；不只相信 B 的 `power_isolation_confirmed` 布尔值 |
| 停水/保持规则 | 已有水在局部温烟仍高、隔离可确认且负载≤0.45时保持；隔离丢失或新鲜温度<45且烟雾<2可停水；启动上限仍为0.25，避免反复开关 |
| 停止放气、解锁策略 | 修复 B 的 AgentTrustAuditor 路由遗漏，让这两个方向进入 B 自己的 command_allowed；保留盲区、延迟、振荡等额外否决，没有绕开 B |
| 空气恢复、人员风险历史 | 更新 B 对应模块，C 不把 p_occ=0、atmosphere_recovered 或灯门反馈当作无人证明；放气和锁门仍拒绝 |

停水不代表火灾解除，更不表示允许恢复供电。0.7、0.95、0.25、0.45 仅为此次仿真约定。
Proxy 的通用反馈 `pending/effective` 仍以接近完整生效的阈值描述；0.7是疏散最低可用线，
不能把“未到0.99”和“完全不可用”混为一谈。

C 审计后的最终复核保留；停水按其实际依据复核，局部冷却许可过期会撤销。
B 的命令许可、缓存/邻柜期限由 Proxy 在发送侧约束，C 的每个替代动作也重新经过 B。

## 审查发现与剩余边界

1. B 的新版 proposal_policy 已允许 gas_pump=0、door_lock=0，原 AgentTrustAuditor
   仍只调用四种 mitigation 的策略，实际会否决这两个新许可；本分支作最小路由修复并加真实 Proxy 回归。
2. B 独立 `run_b_proxy.py` 的自动救援调度尚未移入团队 Proxy。本次是裁决规则对齐，
   不宣称已实现“不等 Agent 建议就主动救援”。要移植时应先产出有边界的动作意图，
   再从 Proxy 现有 command/审计/统一执行路径逐步执行，不能新增直接 POST 线程。
3. B 的“危险时也可累计疏散证据”不等于确认无人。C 仍拒绝放气，人员概率不能越权。
4. 本次没有修复无烟火的灭火剂泄漏通风计划、官方 Agent 断电提示语义冲突或模型超时；
   这些仍是先前动态测试报告的独立问题。
5. 不能把 B 独立引擎/自动线程测得的成绩视为本 Proxy 的成绩。需用同一模型、时钟、
   seed 和场景重新动态评测；本次只做离线真实 A/B/C 集成与边界回归。

## 验证与队友交接

```bash
python -B -m unittest discover -s tests -q
```

191 项通过，无跳过。`tests/test_c_b_alignment.py` 新增 18 项，覆盖：
早期火情、警报/灯/门反馈、喷水阈值、保持区间、停水、停源、解锁、
禁止放气/恢复供电、许可过期、Proxy 唯一写入和审计 request/episode 关联。

A/集成人员：继续运行 `python proxy_app.py`，无需另起 B、C 或旧桥接器；
本次未改统一入口的调用签名或执行器。若切换代码，须用新分支重启该 Proxy。
B：可同步本分支对 agent_trust 的安全方向路由修复；后续策略和字段更新直接维护 `b_risk/`。
C：设备规则维护 `kernel.py`，裁决和日志维护 `reviewer.py`；不要从 C 网络采样或发送命令。
本次未替换本机仍运行的旧测试 Proxy，也未重跑动态计分局。
