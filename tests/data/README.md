# B 回放数据

`rack5-recorded.jsonl` 原样来自 Assessment 分支的 `examples/rack5-recorded.jsonl`，
提交 `f3c2468b3529e714244c1977ea2b6336aa4f4ed7`，共 20 帧。
队友将其标注为 Controller 实采记录（`source=recorded`）；这不是 Siemens 官方标准测试集，
本次未独立重做采集。采集时的 tick 频率应向队友确认，回放时以 `--tick-hz` 指定。

每行保留 run_id、机柜、相对时间、传感器读数与质量、执行器反馈。
诊断提案由回放参数指定，不能将其当作原 Agent 的真实建议或执行结果。

运行方法见 [B 交接说明](../../b_risk/README.md)。
