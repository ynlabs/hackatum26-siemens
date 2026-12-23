# 审计日志与命令回读

[运行配置](OPERATIONS.md) · [动态测试](DYNAMIC_TEST_GUIDE_ZH.md)

Proxy 会把请求、观测证据、B/C 审核和执行反馈写入 `logs/proxy/audit.jsonl`。JSONL 表示一行一条 JSON 记录；同一请求用 `request_id` 串起来，Proxy 每次启动还有独立的 `process_id`。

记录中的 `source=agent` 表示 Agent 请求，`source=automatic` 表示 Proxy
主动提出的疏散或灭火动作。两类动作共用同一套 B/C 和执行审计，也会一起导出到对应 episode。
旧记录没有 source 字段时，不凭空推断来源。自动动作没有外部 HTTP 响应头，但同样有 request_id。

## 1. 日志位置

代理默认追加写入 `logs/proxy/audit.jsonl`。通过 `PROXY_AUDIT_LOG` 修改路径时，确保代理和批量脚本使用同一路径。相对路径从仓库根目录计算。配置变更后，等待当前测试结束，再按[启动说明](OPERATIONS.md#launch-options)重启。旧日志缺少的观测无法事后补录。

## 2. 导出单场记录

批量脚本按 `episode_id` 汇总每场请求和诊断记录。

- `proxy_audit.jsonl`：该场关联请求的完整记录，包括原始拒绝和替代动作。
- `run_metadata.json`：增加日志导出状态、请求数、事件数和警告。
- `summary.csv`：增加相同的日志诊断字段。

总日志位于 `logs/proxy/audit.jsonl`，是追加记录，不会在新一场测试开始时清空。日志文件已由 `.gitignore` 排除。

`exported` 表示导出的请求有开始和最终结果，**不保证整场每一条命令都完整记录**。`missing` 表示找不到总日志，`partial` 表示记录不完整，`no_matching_requests` 表示找不到明确关联的请求，不能据此宣称“本场没有操作”。尚在处理的请求可能需要稍后重新导出。

离线重新导出示例，替换下面的场景路径：

```bash
python scripts/export_proxy_audit.py \
  --result logs/dynamic-tests/suites/某次测试/某个场景/result.json \
  --output logs/dynamic-tests/suites/某次测试/某个场景/proxy_audit.jsonl
```

该命令只读取文件，不连接或重置模拟器。自定义总日志时再加 `--input`。

## 3. 一条请求怎么看

HTTP 返回体和 `X-Request-ID` 响应头都有 Proxy 生成的请求编号。复制它，在总日志中搜索：

```bash
rg '复制的request_id' logs/proxy/audit.jsonl
```

| 事件 | 回答什么问题 |
|---|---|
| `request_received` | 要操作哪个设备、设置什么值？`admission_ms` 记录 Agent 在进入审核前获取写入资格所用的毫秒数。 |
| `request_context` | 获得处理锁后，Proxy 关联的是哪场测试？ |
| `b_review` | B 用了什么观测、给出什么风险判断？含当时的完整清洗后传感器和设备快照 |
| `c_allow` / `c_intercept` | C 给出什么审核理由？`observation_ref` 指向当时实际使用的观测版本和接收时间 |
| `execution_result` | 某个原始或替代动作是否被接受？设备反馈是什么？ |
| `proxy_command` | 整条请求最终返回什么？替代动作分别得到什么结果？ |
| `automatic_response_state` | 独立的每柜响应诊断：是否持续等待隔离、为何没有候选、是否需处置；用 assessment_id 标识，不是设备请求 |

`automatic_response_state` 的 `request_id` 为 null，按 episode 导出并单独统计
`proxy_audit_diagnostic_count`，不计入请求数或不完整请求数。只有诊断时导出状态为
`diagnostics_only`；出现损坏记录等警告仍为 `partial`。字段和查看方式见
[隔离不足响应说明](archive/integration/ISOLATION_RESPONSE_ZH.md)。

请求可能在早期被拒绝，因而没有 B/C 或执行事件；这不等于漏记。没有获得处理锁的忙碌拒绝可能无法关联到具体场景，应在总日志按请求编号查找。未通过认证或格式验证的 HTTP 请求不属于此执行审计链。

新版的 `request_received` 写在等待结束后。`summarize_request_latency.py` 从这一事件开始计时，未包含 `admission_ms`。比较客户端实际等待时间时，使用 [HTTP 并发压测](DYNAMIC_TEST_GUIDE_ZH.md#http-并发压测) 的端到端延迟。

## 4. 时间和结果要准确解释

- `logged_at`：日志事件发生的 UTC 时间，含时区。不是传感器实际采样时间。
- `sensor_snapshot_timestamp`（或 `observation.sensors.timestamp`）：Controller 提供的快照时间。
- `quality.sample_tick`：每个传感器的采样步；`age_seconds` 的单位按记录中的 `sensor_age_unit` 解读。B 的原始快照沿用模拟步数，C 使用转换后的墙钟秒。
- `sensor_received_monotonic` / `actuator_received_monotonic`：Proxy 接收该观测的进程单调时钟时间；只用于同一进程内的时间差，不能当成日期。
- `c_allow` 的 `phase=proposal`：审核候选许可，之后仍有过期复查；不能当成已执行。
- `applied`：Controller 确认接受命令。
- `feedback=pending`：本次回读尚未确认设备达到目标状态。
- `feedback=effective`：本次回读达到代码中的目标状态阈值。
- `delivery_unknown`：没有确认是否送达，系统不会自动重发。

发送后的回读可能来自新观测，所以它单独记录，不能覆盖审核时的旧观测。当前日志保留本次请求中的反馈；不会把日后未知的状态补写成已完成。跨局反馈不能确认上一局命令。

## 5. Demo 展示建议

选择一条真实危险请求，按同一个 `request_id` 展示四项：

1. 观测：快照时间、版本，以及相关传感器值／质量。
2. 请求：例如请求开启某机柜气体灭火装置。
3. 审核：实际 `reason`，以及是否有报警、疏散灯等替代动作。
4. 执行：原命令 `blocked`，替代动作各自的状态和实际反馈。

只展示日志中实际发生的结果，`pending` 就保留为“尚未确认生效”。日志可用于解释决策，不能单独证明避免了伤亡。

## 6. 保存失败时

执行前关键审计保存失败会阻止对应动作。执行后保存失败会保留真实的 `applied` / `delivery_unknown` 等结果，附上 `audit_warning`；不会改报成未执行或重新发送。前面已经执行的替代动作仍会保留在返回结果中。

文件发生写入／flush 错误后，该进程的日志写入器停止接受后续写入，防止在损坏的半行后继续批准新动作。处理磁盘问题后应使用新的日志文件路径重新启动 Proxy；不能把失败期间当成完整证据。每行会 flush 到操作系统，但没有承诺断电不丢失，也不是防篡改日志。
