# 队友交接接口（建议，待与实际代码对齐）

> `jiaqi_Cpart` 已接入 C，具体发布接口见 [C_UNIFIED_HANDOFF.md](C_UNIFIED_HANDOFF.md)。
> 本分支选用 A 后台采样、B 发布风险、C 查缓存裁决的流程；下面原脚手架中
> “入口内临时读取 Controller”的建议不用于本分支的正式 C 路径。

## 谁负责什么

集成负责人维护 Proxy、配置、启停、连接检查、调用顺序和日志。
队友维护现场数据整理、人员/Agent 风险判断、安全决策。
队友模块直接读取 `controller_url`，共享与 Proxy 相同的 Controller 和 Token。
读取数据保留完整的 `readings` 与 `quality`，不能只凭一次读数判断趋势。

Proxy 只调用 `safety_adapter.review_command()` 这一个入口。拿到队友的真实文件名、函数名和调用示例后，修改 adapter 的函数体来对接，不要求她们重写全部代码。

## 输入

```python
review_command(
    {"name": "rack1-alarm", "value": 1},
    controller_url="http://127.0.0.1:6060",
    token="...",  # 运行时传入；禁止写入源码、日志或返回结果
)
```

团队入口内部完成：读取 Controller → 整理数据 → 判断风险 → 作出决定。
模块自行给读取请求设置超时；不要在审核函数中发送设备控制命令，写请求统一由 Proxy 执行。
模块若保存历史状态，须处理机柜区分、采样去重和仿真重置；不要在每次调用时重新初始化所有历史。

## 输出

```python
{"decision": "allow", "reason": "解释为什么允许", "actions": []}
{"decision": "block", "reason": "解释为什么拦截", "actions": []}
{"decision": "replace", "reason": "解释替代方案", "actions": [
    {"name": "rack1-alarm", "value": 1},
    {"name": "rack1-evac_light", "value": 1},
]}
```

这些仅为格式示例，不是已经实现的安全判断。
`allow` 转发原指令；`block` 不发送设备指令；`replace` 只发送已经由团队审核的替代指令。
`name` 为执行器名称，`value` 为数值 0 或 1，`reason` 为非空字符串。
返回非法数据或抛异常时，Proxy 默认拦截，不会退回放行原操作。

## 结果与限制

- `status=blocked` 可以使用 HTTP 200：调用方必须看 JSON 的状态字段。
- Controller 的 `status=applied` 只说明接受了命令，不等于设备已经生效。队友后续通过 `/actuators` 的 `effective`、`faulted`、`health` 核对实际效果。
- 替代操作先整组校验，再依次提交。中途失败立即停止，无自动重试、无自动回滚。请求超时可能已送达，先查询状态再决定后续动作。
- 多条替代操作不是事务；涉及“确认断电后再做下一动作”的流程，应由队友状态机分阶段返回动作，不能把依赖实际生效的动作一次塞进列表。
- 这是本机开发脚手架，使用单进程串行处理。对队友函数没有强制执行时限；正式联调还需要与队友确定耗时和超时处理。
- 当前只在收到 AI 请求时审核。Agent 没有请求时的失联检查和主动保护需要单独的定时任务，尚未实现。
- 最终部署需要确保正常设备写请求经过审核入口；当前本机配置不提供网络隔离证明。

## 向队友索取的交接材料

1. Python 文件和入口函数名。
2. 一组输入与输出示例，包含至少一个允许、一个拒绝案例。
3. 依赖列表和读取 Controller 的配置方式。
4. 是否需要独立启动、是否保存历史状态、单次调用可能耗时多久。
