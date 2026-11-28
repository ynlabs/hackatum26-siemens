# hackatum26-siemens
Siemens Challenge – hackaTUM 2026

## A、B、C 接口

将仓库中的五个 Python 模块放在官方 `participant_architecture_examples/proxy_example.py` 同一目录，或将仓库根目录加到代理进程的 `PYTHONPATH`。在团队使用的模板中，用下面的导入替换原 `example_command_decision` 函数定义。模板负责 HTTP 响应与转发。

```python
from template_integration import example_command_decision
```

| 负责人 | 对齐点 |
| --- | --- |
| A | 后台采样循环可调用 `sample_plant(plant)`。如果 A 已有清洗代码，就调用 `publish_observation(...)`，保留传感器的 `readings`、`quality`、`version` 及执行器的 `details`。`Plant.get()` 会返回完整响应。每个传感器保留自己的 `sample_tick`，每份响应单独记录在代理进程里收到的单调时间。 |
| B | `b_assessment.py` 共用同一个机柜缓存。B 输出人员与疏散状态、证据是否足以审查和 `reason_codes`。`feedback_confirmed` 表示疏散设备反馈齐全，人员仍可能在场。 |
| C | 模板钩子签名为 `example_command_decision(actuator, value, plant)`，返回 `(allowed: bool, reason: str)`。命令目标仍为 `rackN-设备名`，现有规则接收 Agent 的二值数字。命令钩子只查缓存，最终判定由 `safety_policy.py` 负责。`checkable` 表示证据可审查。 |

A 的采样循环与 C 的命令钩子由同一个代理进程加载。`sample_plant()` 是单次采样，调用频率与失败处理由 A 的后台循环负责。模板现有的拦截响应是 HTTP 200，JSON 中含 `status: blocked` 和 `reason`。`offer_signaling` 是策略层的补充警示建议，若 C 要执行补充警示，需要自行接入复查与执行流程。

运行仓库的接口测试可检查 A 的快照是否能给 B 提供有效证据，以及 C 调用是否符合模板的返回格式。

```bash
python -B -m unittest discover -s tests -v
```
