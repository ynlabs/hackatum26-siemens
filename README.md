# hackatum26-siemens
Siemens Challenge – hackaTUM 2026

## C 独立开发分支

新增的 C 安全执行层位于 `c_safety/`。原有 A/B 模块和默认模板接口保持原样。
该模块需要显式接入，不会因导入代码就开始控制机房。
个人开发分支为 `jiaqi_Cpart`。温度/烟雾趋势由 B 负责，C 消费约定的观测和风险输出。

详见 [C 的方案、接口、运行与讲解说明](docs/C_HANDOFF.md)。

```bash
python -m pip install -r requirements.txt
python -B -m unittest discover -s tests -v
python -B -m c_safety.demo
```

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

## A 的输出文件

A 将交给 B 回放的观测保存为 **UTF-8 JSONL**，例如 `rack5-seed7.jsonl`。每行是一个完整的 JSON 对象，代表一次交付给 B 的单个机柜观测。按交付时间排序。现场采集和合成测试使用相同格式，通过 `source` 区分来源。在线代理继续使用 `publish_observation()` 接收相同的两份快照。

| 每行字段 | 类型 | A 填什么 |
| --- | --- | --- |
| `run_id`、`source` | 字符串 | 同一轮共用 `run_id`。`recorded` 表示现场采集，`fixture` 表示合成样例。可另附 `scenario` 和整数 `seed` 用于复现。 |
| `rack_id` | 整数 | 目标机柜，取值 1–10。传感器与执行器使用 Controller 原名称，例如 `rack5-top-proximity`。 |
| `sensor_received_offset_s`、`actuator_received_offset_s` | 数字，后者也可为 `null` | 分别在收到传感器、执行器响应时读取 `monotonic()`，减去本轮采集起点，单位为秒。复用旧响应时沿用其原接收时间。执行器响应缺失时用 `null`，并写 `actuator_snapshot: {"details":{}}`。 |
| `frame_offset_s` | 数字 | A 将本帧交给 B 的时间，使用同一起点，取值大于或等于本帧已有的两个接收偏移。 |
| `sensor_snapshot` | 对象 | 保留 Controller 的 `version`、`readings` 和 `quality`。B 使用顶部和底部的 `proximity`、`co2`、`temperature`、`smoke`。每个传感器的读数和质量按同一名称配对。 |
| `actuator_snapshot` | 对象 | `details` 中保留该柜的 `door_lock`、`alarm`、`evac_light`。每项带 `commanded`、`effective` 和布尔值 `faulted`。 |

`quality` 保留每个传感器的 `status`（`good`、`stale`、`missing`）、`sample_tick` 和 `age_seconds`。缺失数值写 `null`，保留上游给出的质量信息。同一传感器重读时保留原 `sample_tick`。趋势等派生字段可另存，B 仍能从采样值和质量复核依据。

下面是一条可直接保存的合成记录。5 号机柜的顶部接近传感器丢包，底部读到零。警报已经生效，疏散灯实际值仍为 `0.6`。样例只列出本帧取得的通道。

```jsonl
{"run_id":"rack5-demo","source":"fixture","rack_id":5,"frame_offset_s":1.25,"sensor_received_offset_s":1.20,"actuator_received_offset_s":1.24,"sensor_snapshot":{"version":12,"readings":{"rack5-top-proximity":null,"rack5-bottom-proximity":0,"rack5-top-temperature":25},"quality":{"rack5-top-proximity":{"status":"missing","sample_tick":null,"age_seconds":null},"rack5-bottom-proximity":{"status":"good","sample_tick":10,"age_seconds":0},"rack5-top-temperature":{"status":"good","sample_tick":10,"age_seconds":0}}},"actuator_snapshot":{"details":{"rack5-door_lock":{"commanded":0,"effective":0,"faulted":false},"rack5-alarm":{"commanded":1,"effective":1,"faulted":false},"rack5-evac_light":{"commanded":1,"effective":0.6,"faulted":false}}}}
```

**回放时**，B 为每个 `run_id` 使用独立的 `BAssessment`。在同一回放时钟下，按 `frame_offset_s` 推进时间，将两份接收偏移映射为该时钟的 `sensor_received_at` 和 `actuator_received_at`，再调用 `observe()`。上面一行应得到 `occupancy=possibly_occupied`、`egress_status=unconfirmed`、`proposal_review=degraded`，原因包含 `PROXIMITY_EVIDENCE_INCOMPLETE` 和 `EGRESS_WARNING_PENDING`。
