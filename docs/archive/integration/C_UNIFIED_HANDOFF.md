# C 接口约定

C 代码位于 `c_safety_decision/`。A 已接入 `proxy_app.py`，B 位于 `b_risk/`；本文是 C 的对接协议。
C 只读取已发布的风险及观测并返回决定，设备命令由 `proxy_app.py` 的 `_send()` 统一发送。

B 的命令级 `block/trust_level/tags` 由入口单独处理；入口也完成 C 证据年龄换算。
当前入口直接持有一个 `UnifiedReviewer`，不要向 `safety_adapter.py` 的另一份单例缓存发布数据。
下文模块函数示例适用于选择模块级单例的集成方；方法一一对应 `publish/reset/review_command`。
新版 B 的早期火情、喷水/停水阈值及本次标准框架适配见
[C/B 对齐说明](C_B_PROXY_ALIGNMENT.md)。具体边界见 [B 交接说明](../../../b_risk/README.md)及根目录 README。

## 1. 发布 B 风险及对应观测

发布与审核须在同一进程中使用下面的模块接口，共享 C 的缓存。
先由 A 获取 Controller 的观测并分别记录响应接收时间，清洗无效数值，再由 B 基于这份帧计算风险。
统一入口将同一份 A 清洗帧配给 B/C，不把 B 的清洗结果和另一份未经清洗或更新后的原始响应混用。

```python
from time import monotonic
from c_safety_decision import Evidence
from c_safety_decision.safety_adapter import publish_risk_assessment

observation = Evidence(
    rack_id=5,
    epoch=run_id,
    sensors=sensor_snapshot,
    actuators=actuator_snapshot,
    sensor_received_at=sensor_received_at,
    actuator_received_at=actuator_received_at,
)

publish_risk_assessment(
    b_result,
    observation,
    assessed_at=monotonic(),
    source_version=sensor_snapshot["version"],
    controller_url=controller_url,
)
```

以上变量由 A/B 提供，不能把 B 对旧观测的判断配到新观测上。

| 输入 | 要求 |
|---|---|
| `rack_id` | 整数 1–10，与 B 结果一致 |
| `epoch` | 非空的本轮运行标识 |
| `sensors` | 保留 `version`、`readings`、`quality`；传感器名称按 Controller 原样保留 |
| `quality` | 每个传感器保留 `status`、`sample_tick`、`age_seconds` |
| `actuators` | 保留 `details`；设备项含 `commanded`、`effective`、`faulted`，按动作需要提供反馈 |
| 两份 `received_at` | 分别记录接收传感器、执行器响应时的 `monotonic()` |
| `assessed_at` | B 对本份观测完成判断的单调时间，不早于已有接收时间，不在未来 |
| `source_version` | 与 `sensors["version"]` 一致的非负整数 |
| `controller_url` | 观测来自哪个 Controller，审核时必须一致 |

`b_result` 为字典：

| 字段 | 要求 |
|---|---|
| `rack_id` | 与观测机柜一致 |
| `occupancy` | `presence_indicated` 或 `possibly_occupied` |
| `proposal_review` | `checkable`、`degraded` 或 `unverifiable` |
| `hazard_active` | 是否已存在危险，布尔值 |
| `hazard_projected` | 是否预测到危险，布尔值 |
| `reason_codes` | 可选原因码列表，默认空列表；最多 32 个，每项匹配 `[A-Z][A-Z0-9_]{0,79}` |

所有时间使用同一进程的单调时钟，不能直接比较不同电脑的 `monotonic()`。
重复读取同一采样 tick 不能延长旧数据寿命；保留原接收时间及上游质量信息。
默认证据最大年龄为 2 秒，动作所需的传感器和执行器反馈分别检查。
发布不合法数据会抛 `ValueError`；调用方须处理失败，不能视作成功发布。

## 2. 审核设备命令

```python
from c_safety_decision.safety_adapter import review_command

result = review_command(
    {"name": "rack5-gas_pump", "value": 1},
    controller_url=controller_url,
    token=runtime_token,
)
```

`name` 为 `rack1`–`rack10` 加设备名：`alarm`、`evac_light`、`door_lock`、
`gas_pump`、`sprinkler`、`hvac`、`exhaust_fan`、`power_breaker`。
`value` 接受数值 0 或 1，不接受字符串或布尔值。

返回字典包含 `decision`、`reason`、`actions`：

| `decision` | 执行侧含义 |
|---|---|
| `allow` | 可以提交原命令；`actions` 为空 |
| `block` | 不发送原命令；`actions` 为空 |
| `replace` | 拒绝原命令，只提交 `actions` 中经过审核的替代动作 |

`actions` 的每项格式是 `{"name": "rack5-alarm", "value": 1}`。
没有 B 风险、证据过期或不匹配时拒绝。`possibly_occupied` 和设备反馈不能当作无人证明。
替代动作仅涉及报警、疏散灯、解锁、停止继续放气；等待条件满足的原命令不会自动重放。
执行侧收到非法返回或异常时应拦截；Controller 接受命令不等于设备已实际生效。

C 在返回前复核重置、B 版本及证据有效性。该检查不覆盖返回后的长排队或外部状态变化，
`proxy_app.py` 在执行侧接入了发送前复核、pending 去重和反馈查询；它无法保证 HTTP 传输期间
外部状态不变，也不能把一次查询到的 pending 当成设备已生效。

## 3. 新一轮重置

确认 Controller 已进入新一轮，并清理 A/B 历史后调用：

```python
from c_safety_decision.safety_adapter import reset_assessments

reset_assessments(new_run_id)
```

`new_run_id` 为非空字符串。随后重新发布这一轮的观测及风险，旧判断不能跨轮沿用。

## 验证

```bash
python -B -m unittest discover -s tests -v
```

测试覆盖 B/C 独立逻辑及统一入口的离线集成行为；真实 Controller + Agent 的现场联调仍待完成。
