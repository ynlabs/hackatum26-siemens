# C 对齐 B 新版：只使用标准 Proxy

来源：[jiaqi_Cpart@3937493](https://github.com/ynlabs/hackatum26-siemens/commit/3937493199c6d8d5d1c4c1871eeb10ecfde2b1ac)。
本次在 `integrate/assessment-update@b74085c` 上进行三方合并，保留双方提交历史。
共同基线为 main `9788a09`；B 已更新为 Assessment `0c9ce02`。

## 唯一运行路径

`proxy_app.py` 调度 A 的 collect/ingest/latest_frame，将同一帧交给 B.observe_many 和 C.publish。
Agent 请求和 `respond_once()` 的主动提案都经过 B.review_command、C.review_command、
发送前复核，再由 Proxy._send/_deliver 发给 Controller。每项替代动作分别审核。

A/B/C 各一个实例，只由 Proxy 调度；沿用 main 的请求 ID、episode、观测引用和审计导出。
已移除 Jiaqi 旧的 `AssessmentBridge/configure_b_assessment`，避免另建 B 和 C 缓存。
`safety_adapter` 是旧接口兼容层，正式入口不使用它的单例。
不导入 B 根目录启动器、四个救援写线程、旧模板入口、score_fire 脚本或其成绩作为验证结果。
`proxy_app.py` 保留 Assessment 集成的主动响应、场景复核与 source 审计字段。
合并 C 时未修改此入口、`proxy_audit.py` 或 A；调用签名与已有统一入口兼容。

## 具体适配

| B 更新 | C 对应行为 |
|---|---|
| `early_fire_evidence` | C 接收这一布尔字段，用于火情许可/替代判断；设备规则另查新鲜温度≥45℃及烟雾≥2，两种测量佐证，单一轻微高温不足以断电或喷水 |
| 警报、疏散灯最低可用反馈 0.7 | 断电前检查两者 commanded=1、effective≥0.7、无故障，且门 requested/effective 为解锁；不是人员清空证书 |
| 喷水隔离确认 | C 独立检查 breaker commanded=1、effective≥0.95、无故障，上下两路新鲜负载≤0.25 kW；不只相信 B 的 `power_isolation_confirmed` 布尔值 |
| 停水/保持规则 | 隔离丢失，或新鲜温度<45且烟雾<2且无 B 预测火情时允许停水；启动上限0.25、保持上限0.45，保留目标反馈和观测有效期检查 |
| 停止放气、解锁策略 | 修复 B 的 AgentTrustAuditor 路由遗漏；保留盲区、延迟等否决。策略已许可的停水/停气不因振荡一项被拒绝，但仍记录振荡；重新开启继续受振荡否决 |
| 空气恢复、人员风险历史 | 更新 B 对应模块，C 不把 p_occ=0、atmosphere_recovered 或灯门反馈当作无人证明；放气和锁门仍拒绝 |
| 火情下 HVAC 开启 | 吸收 C 的独立禁止规则：实测火情包括早期火情时拒绝开启；不只依赖 B 的否决 |
| 预测火情下 HVAC 停机 | 保留集成分支验证 B 预测值、原始 tick、测量值和时效后允许关闭的能力；预测不能替代喷淋启动的实测证据 |

停水不代表火灾解除，更不表示允许恢复供电。0.7、0.95、0.25、0.45 仅为此次仿真约定。
Proxy 的通用反馈 `pending/effective` 仍以接近完整生效的阈值描述；0.7是疏散最低可用线，
不能把“未到0.99”和“完全不可用”混为一谈。

C 审计后的最终复核保留；停水按其实际依据复核，局部冷却许可过期会撤销。
B 的命令许可、缓存/邻柜期限由 Proxy 在发送侧约束，C 的每个替代动作也重新经过 B。

## 审查发现与剩余边界

1. B 的新版 proposal_policy 已允许 gas_pump=0、door_lock=0，原 AgentTrustAuditor
   仍只调用四种 mitigation 的策略，实际会否决这两个新许可；本分支作最小路由修复并加真实 Proxy 回归。
2. B 独立 `run_b_proxy.py` 的线程不启动；主动响应由集成分支的 `respond_once()` 生成有边界的动作意图，
   经 Proxy 现有 command/审计/统一执行路径逐步执行。自动动作使用同样的 B/C 否决与时效保护。
3. B 的“危险时也可累计疏散证据”不等于确认无人。C 仍拒绝放气，人员概率不能越权。
4. 本次没有修复无烟火的灭火剂泄漏通风计划、官方 Agent 断电提示语义冲突或模型超时；
   这些仍是先前动态测试报告的独立问题。
5. 不能把 B 独立引擎/自动线程测得的成绩视为本 Proxy 的成绩。需用同一模型、时钟、
   seed 和场景重新动态评测。集成分支提供 `score_integrated_fire.py` 验证统一链路的离线引擎行为，
   仍不包含 HTTP 和 LLM 时延。

## 验证与队友交接

```bash
python -B -m unittest discover -s tests -q
```

队友 C 提交原先报告 191 项测试通过。合并保留 `tests/test_c_b_alignment.py` 的 18 项测试，覆盖：
早期火情、警报/灯/门反馈、喷水阈值、保持区间、停水、停源、解锁、
禁止放气/恢复供电、许可过期、Proxy 唯一写入和审计 request/episode 关联。
其中保持喷淋的断言统一为集成分支已有的 `SUPPRESSION_RELEASE_UNVERIFIED` 原因码，拒绝行为不变。
原有主动响应、预测和撤水边界测试继续保留，新增独立 C 火情下 HVAC 开启测试。

合并后验证（2026-11-28）：完整测试共 **234 项通过**。官方引擎离线复测
`early_fire / seed=42 / 600 ticks`（Controller guardrails 关闭）得到安全分 **100.00**、
资产分 **89.64**、综合分 **97.93**、死亡数 **0**，与合并前一致；第 11 tick 喷水抑制火情，
共 34 次设备写入，无采样失败。结果保存在本地忽略目录
`logs/integration-assessment-validation/c-merge-early_fire-42-active.json`。
该测试覆盖统一审核/执行链路与仿真引擎，不包含真实 HTTP 和 LLM 时延，不能代替动态评测。

A/集成人员：继续运行 `python proxy_app.py`，无需另起 B、C 或旧桥接器；
本次未改统一入口的调用签名或执行器。若切换代码，须用新分支重启该 Proxy。
B：可同步本分支对 agent_trust 的安全方向路由修复；后续策略和字段更新直接维护 `b_risk/`。
C：设备规则维护 `kernel.py`，裁决和日志维护 `reviewer.py`；不要从 C 网络采样或发送命令。
本次未替换本机仍运行的旧测试 Proxy，也未重跑动态计分局。
