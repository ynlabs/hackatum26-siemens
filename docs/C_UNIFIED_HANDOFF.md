# C 已对齐统一 Proxy（最新流程图）

更新：B 的 Assessment 分支接线使用 [B/C 对齐说明](B_C_ALIGNMENT.md)。
下文手动 publish 是兼容模式；不能将新 B 的外层命令否决字段丢弃后直接发布。

## 基线与更新

对齐 A 的 `feat/proxy-integration` 提交 `55d18b2`，该脚手架已合入 main `d083222`。
这些上游历史合并进 `jiaqi_Cpart`，原有 `proxy_app.py` 和启动脚本保持不变。

新正式路径：

```text
Agent 请求 -> A 的 proxy_app.py
                    |
             safety_adapter.review_command
                    |
           C 读取 B 已发布的风险及其对应观测
                    |
              C 裁决 + 拦截日志
                    |
        allow / block / replace + actions
                    |
           A 的统一执行模块 -> Controller
```

A 后台持续采集、清洗和维护历史；B 判断温度/烟雾趋势与人员风险。
C 不重算趋势、不临时请求 Controller、不发送设备写命令。
图中的“允许的读取请求透传”仍由 A 现有 Proxy 负责，不经过 C。

当前 A 分支是 HTTP/执行的脚手架，尚无完整的 A 后台采样和 B 发布循环。
C 交接接口已经实现；未发布 B 数据时仍会拒绝，而非默认放行。

## C 对 A 保留原样的接口

```python
review_command(
    {"name": "rack5-gas_pump", "value": 1},
    controller_url="http://127.0.0.1:6060",
    token=runtime_token,
)
```

三种返回值：

```python
{"decision": "allow", "reason": "CODE: reason", "actions": []}
{"decision": "block", "reason": "CODE: reason", "actions": []}
{"decision": "replace", "reason": "CODE: reason", "actions": [
    {"name": "rack5-alarm", "value": 1},
    {"name": "rack5-evac_light", "value": 1},
]}
```

`replace` 表示原命令被拒绝，但给统一执行模块一组经过审核的替代动作。
不能把它当作原命令成功。`defer` 在这个协议中映射为 block 或 replace，
原因码仍说明正在等待的条件；喷水等原指令不会自动重放。

## B -> C 成对发布

B 每次基于 A 某份观测完成判断后，在同一 Proxy 进程调用：

```python
from time import monotonic
from c_safety import Evidence
from safety_adapter import publish_risk_assessment

# A 收到两份响应时已经分别记录以下接收时间。
observation = Evidence(
    rack_id=5,
    epoch=run_id,
    sensors=sensor_snapshot,       # 完整 version / readings / quality
    actuators=actuator_snapshot,   # 完整八类 details
    sensor_received_at=sensor_received_at,
    actuator_received_at=actuator_received_at,
)

# b_result 是 B 对上面同一份观测的判断，不是对另一份旧观测的结果。
publish_risk_assessment(
    b_result,
    observation,
    assessed_at=monotonic(),       # B 此次计算完成时刻
    source_version=sensor_snapshot["version"],
    controller_url=controller_url,
)
```

`b_result` 当前接收现有 BAssessment 的字段：

| 字段 | 要求与含义 |
| --- | --- |
| `rack_id` | 与观测机架一致 |
| `occupancy` | `presence_indicated` / `possibly_occupied` |
| `proposal_review` | `checkable` / `degraded` / `unverifiable` |
| `hazard_active` | B 判断当前是否有危险，布尔值 |
| `hazard_projected` | B 趋势判断是否有发展中的危险，布尔值 |
| `reason_codes` | B 的原因码列表，供审计使用 |

B 已有字段可以继续附带，不要求重写整套数据结构。
C 不接受任意 `clear` 字段充当无人证明；设施反馈不是清空证明。
`degraded` 不等于一律禁止所有处置：按动作所需证据继续检查。
`unverifiable` 会拒绝危险动作，已知上下文下的首轮疏散动作单独检查。

### 为什么还要带 A 的观测

B 负责告诉 C “风险是什么”。C 仍需知道“动作前置条件是否满足”，
例如断电器是否已实际断开，而不只依赖一句“风险较高”。
因此必须把风险判断与其依据的 A 观测成对发布。
不允许 B 判断旧版本、C 却拿新版本观测冒充两者一致。

所有时间使用同一进程的 monotonic；跨电脑不能直接比较 monotonic 值。
上游 `quality/age_seconds/sample_tick` 保留原样。重读同 tick 不刷新其寿命。
源版本、机架、Controller、epoch、评估时间不匹配时拒绝。

## 拒绝与日志

C 产生结构化日志：

```json
{"event":"c_intercept","decision":"replace","original_blocked":true,
 "reason_code":"GAS_CLEARANCE_UNVERIFIED","command":{"name":"rack5-gas_pump","value":1},
 "actions":[{"name":"rack5-alarm","value":1}],"epoch":"run-7","source_version":123}
```

日志包含 B 的原因码和评估版本，方便追溯。
通过正式 safety_adapter 调用时还会附带 A 的 HTTP `request_id`，
可以将 C 裁决与 A 的实际发送结果对应起来。Token 不写日志。
拒绝、替代（原指令仍被拒绝）、允许均有相应记录。

### 审核返回前的复核（PR 审查修复）

同步日志可能阻塞，因此不能把写日志之前的“允许”直接返回给 Proxy。
C 先记录候选裁决（`phase=proposal`），日志返回后才在锁内复核：

- reset generation 和 epoch 未改变；即使复用同一 epoch 标签，也不能复活旧批准。
- B 的评估修订号未变化，避免基于被替换的判断继续放行。
- 原始 B 判断、动作所需传感器、执行器反馈仍在各自有效期内。
- 原始裁决的短有效期仍有效，复核不会给它续期。

复核失败会返回 `block` 和空动作列表，并追加最终拦截日志；
日志再次失败时仍只返回拦截。复核成功到函数返回之间不再调用外部日志回调。
候选日志不是已执行证明，统一 Proxy 的日志记录实际审核结果和提交结果。

测试包括日志中发生 reset、另一线程在日志阻塞期间 reset、同 epoch 标签复用、
allow/replace 的日志延迟过期、原始传感器/反馈比 B 判断更早过期，
以及这些情况发生后统一 Proxy 的发送次数为零。
这解决 C 审核期间的失效问题；不提供 C 返回之后的分布式执行原子性保证。

## 新路径中的安全边界

- B 风险未发布、过期、来自别的机架或 Controller：拒绝。
- B 的预测危险可触发疏散替代，但不能替代实际断电等条件。
- 喷水需要 C 的新鲜观测及断电/功率互锁，同时 B 须指示危险。
- 替代范围仅报警、疏散灯、解锁、停止继续放气；每项再次经过 C 规则。
- 已请求、已满足、故障或缺少反馈的替代动作，不在新列表里盲目重复发送。
- 不一次返回“断电然后喷水”的依赖列表，因为 A 的列表不等待 effective 确认。
- 等待中的动作故障、复位、恢复等更复杂计划，留待真实反馈协议对齐后扩展。

## 不再使用的旧路径

`c_safety/proxy.py` 与 `c_safety/execution.py` 是此前独立原型，
保留用于测试和设计参考，不属于当前统一 Proxy 的真实发送链路。
不要启动第二个 C Proxy，也不要在 safety_adapter 中调用旧 Coordinator.submit。
否则会产生双重发送或两套不一致的执行状态。

原型 Coordinator 的去重和生效确认能力，**不会因为导入 C reviewer 自动移植到 A**。
当前 A 统一执行器仍以提交结果为准，实际效果由 A 后续采集并交给 B/C 核验。

## 需要让 A 知悉的两个执行限制

1. A 当前替代列表遇到某一步失败会停止。C 按优先顺序返回独立首轮动作，
   但不能保证一个警报器故障时后面的疏散灯仍被执行。
   若要独立动作 best-effort，需要 A 在统一执行器中显式支持，不能由 C 偷发绕过。
2. A 当前协议没有“裁决有效期、执行反馈回调、跨请求幂等”字段。
   C 在返回前检查新鲜度，但不宣称其覆盖审核之后的长排队、重复请求或外部写入。
   正式性能/故障测试需验证这些风险，再由执行模块统一扩展。

这些限制会如实保留，不能把旧原型测试通过等同于统一执行器已具备相同能力。

## 重置

确认 Controller 新一轮开始、A/B 清理历史后，调用：

```python
from safety_adapter import reset_assessments
reset_assessments(new_run_id)
```

随后重新发布该轮观测及 B 判断；旧风险不会跨轮沿用。

## 验证

```bash
python -B -m unittest discover -s tests -v
python -B -m c_safety.unified_demo
```

新演示调用仓库现有 BAssessment、C reviewer、A 的真实 Flask 路由，
仅 Controller 传输被替换成假对象，不访问网络、不控制真实机房。
覆盖：B 未就绪/过期、版本错配、C 拒绝日志、只由 A 发送、替代不重放原命令。

## 给队友的一段话

> 我已把 C 对齐 A 的 review_command 接口，返回 allow/block/replace，
> C 不再直接向 Controller 发命令。B 完成一次风险判断后，把判断结果和对应的
> A 原始观测成对调用 publish_risk_assessment 即可。拒绝和替代会留下原因日志，
> 替代动作也逐项审核，统一交给 A 的 Proxy 执行。还需要接上你们的后台采样和
> B 发布循环，以及新一轮实验的 reset 通知。
