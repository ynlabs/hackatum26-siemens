# 隔离不足时的持续响应与诊断

本次补齐 Proxy 对“已请求断电，但隔离效果不足，喷水受阻”的状态跟踪和诊断。
现有 B/C 的隔离门槛、唯一写入路径、时效检查和未知送达保护继续适用。
这不是执行器修复：持续退化的断电器不会因为多了一条诊断记录而恢复，
也不能据此宣称第 0 步死亡或所有复燃问题已解决。

## 运行行为

每次采集后更新每柜状态，再依据最新 B 结果重新生成候选动作。
请求已被接受（`commanded=1`）与隔离已确认（有效反馈、健康和功率满足规则）分别记录。
同值断电请求继续去重；官方模拟器重收同值命令不会修复健康度。

| 每柜 state | 含义 |
|---|---|
| `waiting_isolation` | 火情仍在，等待满足隔离和低负载条件 |
| `isolation_lost` | 喷淋已被请求，但保持喷水所需隔离证据丢失，需要关注 |
| `isolation_failed` | 隔离条件持续不足，默认 10 秒后升级为需要处置；仍继续采集、评估 |
| `ready_to_suppress` | B 预检查允许提出喷水候选；还需完整 B/C 审核，不表示已执行 |
| `suppression_requested` | 喷淋命令已被接收；不保证实际流量达标或火已扑灭 |
| `suppression_blocked` | 隔离条件满足，但 B 的其他前置条件阻止喷水 |
| `observation_unavailable` | 证据缺失、过期或不一致，不能宣称恢复 |
| `delivery_unresolved` | 隔离/喷淋命令送达尚未确认；不能自动重发 |
| `monitoring` | 当前没有实测火情，或仅有趋势预警；不是整场安全认证 |

`PROXY_ISOLATION_TIMEOUT_SECONDS=10` 控制等待多久显示持续隔离失败，单位为墙钟秒。
它只控制诊断升级，不降低隔离阈值、不延迟应当立即进行的撤水、不授予任何新动作许可。
发生观测断档时保留已有等待记录；恢复状态必须由新鲜证据确认。
新 episode 清理跟踪状态、等待时间、候选缓存及旧的最终结果。

当隔离条件恢复，系统仍通过正常候选生成 → B/C 审核 → 发送前复核 → 唯一设备写入路径恢复喷水。
即使监视器显示候选就绪，B 的振荡限制、C 否决或未知送达仍能阻止执行。
不支持通过临时恢复供电、切换断电器、强制喷水来绕过这些规则。

## 怎样查看

测试结束后，先在原 Proxy 终端停止旧进程，再从仓库目录启动：

```bash
source ../.venv/bin/activate
PROXY_AUTO_RESPONSE=1 python proxy_app.py
```

另一终端可以在测试运行中只读检查：

```bash
python scripts/check_response.py
```

该脚本从本机 `.env` 读取认证信息，访问 `/proxy/response`，不打印 token，不启动或重置模拟器。
返回每柜的实际反馈、上下功率、`reason_codes`、持续不足时长、候选过滤原因及最近一次自动动作结果。
`proposals.status=withheld` 表示候选被预检查挡住；`already_requested` 表示同值请求已存在；
`waiting/RETRY_INTERVAL` 表示重试间隔；`candidate` 仍需 B/C 审核。
`proposal_evaluation_current=false` 时缓存候选统一标记 `not_current`，不能当作当前许可。

简单健康检查仍可用：

```bash
curl --max-time 5 http://127.0.0.1:8081/proxy/health
```

新增 `response_status`、`response_attention_required`、`response_affected_racks`。
原 `ready=true` 仅表示观测链路就绪；即使它为 true，仍可能同时出现
`response_status=attention_required`，表示设备隔离问题需要处理。
场景结束时响应状态为 `inactive`，不把历史故障状态当作仍在执行的任务。

## 日志和结果

新增 `automatic_response_state` 事件：状态、主要阻止原因或候选状态变化时记录，
稳定状态默认每 10 秒记录一次；最多跟踪 10 柜，避免每次采样都写一份完整大快照。
每条记录含 `assessment_id`、`episode_id`、`process_id`、观测版本、每柜状态及候选过滤结果。
该事件 `request_id=null`，不是设备命令，不计入设备请求数或不完整请求数。
实际命令仍保留原有 `request_id` 的 B/C/执行审计链。

批量测试自动将诊断一起导出，新增 `proxy_audit_diagnostic_count`。
只有诊断而没有关联设备请求时为 `diagnostics_only`；存在损坏或缺失警告则为 `partial`。
成功导出不保证整场每一条命令或每个采样步骤都被记录。

## 本次覆盖与未解决的问题

回归覆盖隔离下降后撤水、持续不足升级、持续重新评估、恢复时仍需两路低负载、
最终 B/C 否决、观测失效、跨局清理、未知送达不重试、诊断写入失败和导出计数。
诊断不能代替处理能力：隔离长期无法满足时，仍需要 B/C 与集成人员设计经过验证的后续处置。
实际设备恢复和正式动态成绩必须用重启后的 Proxy 另行验证。

本次完整 `unittest discover` 共 264 项通过。用已有 `cascade_spread` 的 rack2 审计观测离线回放，
第 40 步显示 `isolation_lost`（有效反馈 0.948）；第 93 步显示 `isolation_failed`，
并同时指出有效反馈 0.878、两路负载 0.49/0.45 不满足重新喷水条件。
这是历史证据回放，没有启动新的现场测试或发送设备命令。
