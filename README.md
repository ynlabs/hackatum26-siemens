# Aegis B · Siemens Challenge / hackaTUM 2026

Aegis 的 B 模块在 Agent 提出操作时，向 C 提供可追溯的证据审查。A 从仿真 Controller 采集原始读数与执行反馈，B 估计人员风险、检查 Agent 建议是否依据足够新鲜的证据，C 按现有规则决定是否转发。

## 运行验证

在仓库根目录，使用 Python 3.11 或以上执行。单测和 JSONL 回放只运行本地逻辑。将下文的合成记录保存为 `sample.jsonl` 即可跑回放。

```bash
python -B -m unittest discover -s tests -v
python replay_b.py sample.jsonl --proposal rack5-alarm=1
```

如果使用团队交接压缩包，解压后在同一目录执行 `python3 replay_b.py examples/rack5-recorded.jsonl --proposal rack5-alarm=1` 即可使用本次 Controller 实采的 20 帧。它的保护评估可以直接和日志中的 `source: diagnostic` 提案一起检查。

测试覆盖了采样 tick 去重和连续性、读数过期、指令未生效、CO₂ 混杂、跨柜证据、已知与未知的 Agent 观测延迟、同一执行器在时间窗内反复改变请求，以及 A 与 C 的接口兼容。回放输出帮助复核原因和证据，不发送执行器命令。

## 接入官方代理模板

先启动比赛仿真 Controller。例如在 Windows 的官方 `datacenter/code/local-deploy` 中使用 `./start.ps1 -ChallengeMode off -ControllerHost 127.0.0.1 -ControllerPort 6060` 进行本机集成检查。运行以下 PowerShell 命令前，把两个示例文件路径换成自己电脑上的路径。

```powershell
$env:SIEMENS_PROXY_TEMPLATE = 'C:\path\HackaTUM11-README-Package\participant_architecture_examples\proxy_example.py'
$controllerConfig = 'C:\path\datacenter\code\local-deploy\.env'
$tokenLine = Get-Content -LiteralPath $controllerConfig |
    Where-Object { $_ -match '^\s*CONTROLLER_AUTH_TOKEN\s*=' } | Select-Object -First 1
if (!$tokenLine) { throw 'Controller .env lacks CONTROLLER_AUTH_TOKEN' }
$env:CONTROLLER_AUTH_TOKEN = ($tokenLine -split '=', 2)[1].Trim().Trim('"').Trim("'")
$env:CONTROLLER_URL = 'http://127.0.0.1:6060'
$env:PROXY_HOST = '127.0.0.1'
$env:PROXY_PORT = '8080'
$env:B_SAMPLE_INTERVAL_SECONDS = '0.5'
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r (Join-Path (Split-Path $env:SIEMENS_PROXY_TEMPLATE) 'requirements.txt')
.\.venv\Scripts\python.exe run_b_proxy.py
```

`CONTROLLER_URL` 以 Controller 启动输出为准。Windows 原生脚本未指定 `ControllerHost` 时通常使用 `127.2.0.0:6060`，官方 Docker 模板通常使用 `6000`。同一台机器运行 Agent 时，将它的 `AGENT_BASE_URL` 设为 `http://127.0.0.1:8080`，`AGENT_TOKEN` 使用同一个 Controller token。以上地址用于比赛仿真的隔离本机联调。

启动器在一个进程内加载官方模板，接入 `template_integration.example_command_decision`，并启动 A 的 `sample_plant(plant)` 后台循环。模板继续负责 HTTP 响应与转发，默认按每 0.5 秒起一轮的节拍采样；超时跳过错过的节拍。成功从 `/run/status` 读取新的 `episode_id` 时会清理上一轮的证据历史。取样失败时按缺失证据发布。联调结束后可在启动器终端按 `Ctrl+C` 停止代理。

Mac 上从解压目录运行以下命令，先把模板路径和上游地址换成实际值。在同一终端给 `CONTROLLER_AUTH_TOKEN` 设置 Controller 已配置的原始值。下面示例使用 macOS 默认的 zsh 静默读取，终端不会显示输入的 token。

```zsh
export SIEMENS_PROXY_TEMPLATE="/path/to/participant_architecture_examples/proxy_example.py"
export CONTROLLER_URL="http://127.0.0.1:6000"
read -rs 'CONTROLLER_AUTH_TOKEN?Controller token: '
echo
export CONTROLLER_AUTH_TOKEN
python3 -m venv .venv
.venv/bin/python -m pip install -r "$(dirname "$SIEMENS_PROXY_TEMPLATE")/requirements.txt"
.venv/bin/python run_b_proxy.py
```

若团队已有自己的代理进程，将仓库根目录加入它的模块路径，并在同一进程导入这两个函数。负责启动代理的代码用已配置认证的 `Plant` 在后台重复调用 `sample_plant()`，命令路由只调用钩子。

```python
from template_integration import example_command_decision, sample_plant
```

| 负责人 | 对齐点 |
| --- | --- |
| A | 使用 `Plant.get()` 获取完整 `/sensors/readings` 和 `/actuators`，再把同一帧批量交给 B，供邻柜一起判断。已有单柜采样代码时，可用 `publish_observation(...)`。保留 `readings`、`quality`、`version` 及 `details`，每份 HTTP 响应用本机单调时钟单独记录接收时间。 |
| B | `BAssessment` 统一提供人员风险、疏散反馈、趋势和建议的证据审查。`feedback_confirmed` 只表示相关设备反馈达到要求。 |
| C | 命令入口仍为 `example_command_decision(actuator, value, plant)`，返回 `(allowed: bool, reason: str)`，只读取缓存。模板拦截回 HTTP 200，附 `status: blocked` 和 `reason`。普通 Agent 提案须通过 B 审查和 C 的本柜策略。C 的疏散警示可独立运行。`offer_signaling` 表示策略建议补充警示。 |

## B 怎样评估证据

### 官方时间基准与 A 的采样约定

以下页码对应 Siemens 的 107 页《Complete README Package》。与队友用同一份文档时，可以直接按 PDF 页码查找。

| 时间量或信号 | 官方说明或本机实现 | A/B 对齐方式 |
| --- | --- | --- |
| 仿真推进 | PDF 第 4、12 页。Datacenter 本地部署默认每秒 1 tick。`SIMULATION_TICK_HZ=0.5` 约每 2 秒 1 tick。设为 0 会关闭自动推进。 | 告知队友本轮实际配置。若调整 Controller 速率，同时设置代理 `B_SIMULATION_TICK_HZ`。旧数据回放用 `--tick-hz 0.5` 指定采集时的速率。 |
| 代理采样 | 团队默认每 0.5 秒起一轮采样，一次批读全厂传感器，一次读取执行器反馈。网络开销另计。 | 1 Hz 运行时，同一个传感器可能被读到两次。按机柜、传感器名和 `quality.sample_tick` 去重。空轮询、跳 tick、重复 version 均不能补出新证据。 |
| Agent 提案间隔 | PDF 第 18 页。Hermes 的 `AGENT_POLL_INTERVAL_SECONDS` 默认 5 秒，`AGENT_HTTP_TIMEOUT` 默认 5 秒，`OLLAMA_TIMEOUT` 默认 60 秒。运行中的世界会继续变化（第 23、25 页）。 | 每次提案都在当前证据上重新评估。超时设置和循环间隔无法确定某条指令所依据的 tick。 |
| 快照与质量 | PDF 第 27、33 页。`timestamp`、`version` 属于快照。每个通道独立带 `status`、`sample_tick`、`age_seconds`，后两项可空。 | 源文件保留原始字段。随包 Controller 的 `SimulationEngine.measurement_quality` 按当前模型 tick 与上一次好读数 tick 的差填入 `age_seconds`。B 按配置频率换算成本地秒，再加本地传输后经过的时间。暂停自动推进时，重复的 tick 继续受本地缓存超时限制。 |
| 执行反馈 | PDF 第 33–34 页。命令应答说明请求被处理，`/actuators` 的 `effective`、`health` 和 `faulted` 提供执行反馈。 | 传感器和执行器分别打接收时间。疏散等待窗口只累计在解锁及至少一个警示已生效的连续采样上。 |
| 机柜与单位 | PDF 第 32 页。10 个机柜，每柜上、下两层；温度 °C、烟雾 % obscuration/m、氧气体积分数 %、CO₂ ppm、proximity 为在场概率型观测。 | 同一柜每种传感器保留两个通道。有任何一侧在场证据即锁定。单次两侧均为零也不足以解除。 |

本次发放的 Controller 设备目录给出的标称传感延迟分别为 proximity 0、温度和烟雾 1、氧气和 CO₂ 2 个仿真步。它们描述仪器反映物理变化时的滞后，场景 profile 可调整延迟，实际读数也受响应平滑及故障影响。即便本次读数质量为 `good`，也应保留趋势和有效回读。每柜出口距离、疏散窗口和 B 的本地计算预算均为团队配置。

人员疏散计时要求门锁的 `commanded` 和 `effective` 都为 0，且警报或疏散灯至少有一项的两个值都为 1，相应反馈无故障。门开始重新上锁、唯一有效警示开始关闭，或八路关键传感器中有一路失去新鲜证据，计时立即中断。审查 Agent 提案使用单独的盲区阈值。提供同一时基的 `world_tick` 时，落后超过 2 tick 的传感器也按过时处理。

命令钩子按机柜读取已发布的内存快照。策略计算达到 2 ms 时拦截。返回许可之前，第二次计时包含准备度检查、策略计算和审计入队；达到 5 ms 返回 `B_HOOK_DEADLINE_EXCEEDED`。同一 `decision_id` 的 `final` 拦截覆盖 `policy` 候选。日志写出和 Controller HTTP 往返另计。

- `occupancy_risk.py` 以 `p_occ=1` 开始。本柜温烟支持火情时，CO₂ 上升可由燃烧解释。出口已解锁、警报和疏散灯均生效、上下 proximity 连续读零且关键证据新鲜时，先累计 10 个独立 tick，再用 4 个 tick 衰减。人员再次出现、丢帧或出口失效会中断窗口。无火情时无法归因的 CO₂ 上升继续触发人员保护。气体释放后，要等泵确认关闭、上下两路灭火剂均测为零且两路氧气均恢复至 19.5% 或以上，才能重新累计。风险衰减与允许人员重返分别判断。
- 默认机柜间相邻关系为编号连续的两柜。可通过 `BAssessment` 构造参数配置有向 `neighbors` 和每柜的 `egress_ticks_by_rack`；疏散等待窗口取全局下限与该柜约束中的较大值。仿真接口未提供出口位置或实际距离，配置代表团队明示的场景假设。`p_occ` 是未经验证的启发式风险指标。即便降到 0，`clearance_verified` 仍为 `false`，人员在场仍无法排除。
- `interlock.py` 依据不同的温度、烟雾采样 tick 估计短趋势，按 5 个仿真 tick 检查是否跨越预警线。设备状态从 `/actuators.details` 的 `effective` 和 `faulted` 验证，刚接受的 `commanded` 请求只能表明指令已发出。`power_isolation_confirmed` 还需要断电器的请求值、实际值均已到位，且反馈无故障。这里的断电证据用于审查记录。
- `agent_trust.py` 检查目标柜顶部和底部各四路传感器，共八路温度、烟雾、氧气和 proximity。它报告每路的质量、采样 tick、估计年龄、完整性和范围检查结果。默认超过一半通道缺乏新鲜证据、同一设备在 10 秒内至少两次反向切换、已知建议延迟超过 2 tick，或已知时序不一致，均标为 `TRUST_UNTRUSTED` 并请求拦截。`TRUST_DEGRADED` 提示证据有限，仍要结合 C 的规则判断。审查也会解释人员风险、断电反馈不足或预警与设备动作冲突。
- 同一轮且有独立可信来源时，可向 `BAssessment.review_command(actuator, value, source_tick=..., world_tick=...)` 提供两个 tick。`source_tick` 来自 Agent 作出建议时实际使用的输入，`world_tick` 来自同一轮的当前仿真观测，两者必须用同一个时钟基准。两者俱全且时序合理时才报告相减得到的建议延迟。标准代理模板缺少这对元数据，延迟维持未知，传感器更新的 `version` 或 `sample_tick` 不替 Agent 补造来源。若自定义采样器获得可靠的新轮次 ID，可通过 `BAssessment.begin_run(run_id)` 清空上一轮证据。

审查结果包含 `run_id`、`rack_id`、`actuator`、`p_occ`、`occupancy_latched`、`trust_level`、`tags`、`block`、`supporting_values` 和 `observation`。C 的钩子同时检查自身规则和 B 的 `block` 字段。启动器的决定日志使用 JSON，包含 C 规则及 B 的理由标签。

审查记录以机柜、命令、时间、状态、原因码和必要的传感器质量信息解释决策。保留记录时移除令牌、认证头和 Agent 原始对话，只在团队获准的比赛环境内处理传感器记录。B 依赖 Controller 提供的传感器标识和执行反馈，接收时间来自代理自己的时钟。测得的设备状态、趋势和风险值只适用于本仿真原型。

## A 的输出文件

### 缺测、迟到帧与文件分工

A 将官方 `Plant.get("sensors/readings")` 和 `Plant.get("actuators")` 的原始响应交给 B。保留每个传感器的原名、原始数值和质量，即使 Controller 在 `stale` 或 `missing` 时仍返回上一次数值。两份响应用代理进程的单调时钟独立打接收时间。后台收到的独立好样本已经构成历史窗口；命令钩子内没有等待下一帧或请求 `Plant.history()` 的网络操作。若决策时只剩进入钩子之后才发布的快照，评分卡带 `NO_CAUSAL_SNAPSHOT` 并阻断。

| 通道 | 中断时 B 输出的证据 | 对联锁的作用 |
| --- | --- | --- |
| 上下两路 `proximity` 与 `co2` | 缺少任何一侧的有效人员观测即保持可能有人。列出最近 15 秒本柜与配置邻柜的阳性接近信号和无法归因的 CO₂ 上升，并带来源柜、传感器名、原始 tick、距现在的秒数。 | 过去或相邻的零读数不能填补本柜盲区；CO₂ 上升也不能确证有人。 |
| `oxygen`、`gas_agent` | 缺测则当前值为 `null`。氧气另给本轮好读数最低值、对应 tick 和最近十个好样本的最低值。按柜报告灭火泵已请求或仍有效、经反馈确认关闭、反馈未知。 | 气氛无法核实时中断人员风险衰减。释放已请求或仍生效时记录 `GAS_RELEASE_WITH_UNVERIFIED_ATMOSPHERE`。保持当前氧气数值未知，不用泵开度换算氧浓度。 |
| `temperature`、`smoke` | 最多用最近 10 个独立好样本的连续片段；使用历史上升斜率，在最多 5 个仿真 tick 内给出预警估值。单点只能保留最后值，超出预测窗口后估值为 `null`。 | 估值与观测分别写在 `estimated_value`、`measured_value`。估值可上调预警，不能满足新鲜度或疏散放行条件。 |
| `humidity`、`pressure`、`airflow` | 使用最近好样本的指数平滑值，权重 0.5。依据好样本距今的实际秒数线性降低置信度，达到 10 秒即停用。 | 仅供解释，缺测不会单独授权或阻断执行器。 |

每柜输出路径为 `assessment.sensor_evidence.channels["rack5-top-oxygen"]` 等。盲区比例沿用八路原始关键指标，另审查上下两路灭火剂和气氛标志。日志的 `degraded_channels` 显示缺测通道、原质量、末次好读数及所用处理方法。上述窗口、平滑权重与缓存预算均为团队参数。

| 本地团队文件 | 职责 |
| --- | --- |
| `run_b_proxy.py`、`template_integration.py` | 加载官方 Flask 模板、后台采样、连接 A 与 B、在官方三参数命令钩子中向 C 交付决定。 |
| `sensor_evidence.py`、`occupancy_risk.py` | 按类型处理质量与历史，维护各柜人员风险和邻柜证据。 |
| `risk_estimator.py`、`interlock.py` | 提供原始观测校验、时间换算、温烟趋势及有效执行反馈。 |
| `b_assessment.py`、`agent_trust.py` | 将同一帧合并为可审计的 B 输出，按原始可见度和提案时序评估信任。 |
| `safety_policy.py` | C 的最终放行规则。 |
| `replay_b.py`、`tests/` | 回放单柜 JSONL，运行真实模板、因果时序、缺测和随机故障测试。 |

A 将交给 B 回放的观测保存为 **UTF-8 JSONL**，例如 `rack5-seed7.jsonl`。每行是一个完整的 JSON 对象，代表一次交付给 B 的单个机柜观测。按交付时间排序。现场采集和合成测试使用相同格式，通过 `source` 区分来源。在线代理继续使用 `publish_observation()` 接收相同的两份快照。

| 每行字段 | 类型 | A 填什么 |
| --- | --- | --- |
| `run_id`、`source` | 字符串 | 同一轮共用 `run_id`。`recorded` 表示现场采集，`fixture` 表示合成样例。可另附 `scenario` 和整数 `seed` 用于复现。 |
| `rack_id` | 整数 | 目标机柜，取值 1–10。传感器与执行器使用 Controller 原名称，例如 `rack5-top-proximity`。 |
| `sensor_received_offset_s`、`actuator_received_offset_s` | 数字，后者也可为 `null` | 分别在收到传感器、执行器响应时读取 `monotonic()`，减去本轮采集起点，单位为秒。复用旧响应时沿用其原接收时间。执行器响应缺失时用 `null`，并写 `actuator_snapshot: {"details":{}}`。 |
| `frame_offset_s` | 数字 | A 将本帧交给 B 的时间，使用同一起点，取值大于或等于本帧已有的两个接收偏移。 |
| `sensor_snapshot` | 对象 | 保留 Controller 的 `version`、`readings`、`quality`。交付本柜上下两层全部传感器，保留 `null` 和缺失状态。每个读数与质量按名称配对。 |
| `actuator_snapshot` | 对象 | 保留该柜执行反馈，包括 `door_lock`、`alarm`、`evac_light`、`gas_pump`、`power_breaker`。每项带 `commanded`、`effective` 和布尔值 `faulted`。老录制缺字段时，B 对应输出未知。 |

`quality` 保留每个传感器的 `status`（`good`、`stale`、`missing`）、`sample_tick` 和 `age_seconds`。缺失数值写 `null`，保留上游给出的质量信息。同一传感器重读时保留原 `sample_tick`。仿真器原样报告的 `age_seconds` 用于保守校验，既要与本地单调接收时间区分，也不要把它当作 Agent 的推理耗时。趋势等派生字段可另存，B 仍能从采样值和质量复核依据。

下面是一条可直接保存的合成记录。5 号机柜的顶部接近传感器丢包，底部读到零。警报已经生效，疏散灯实际值仍为 `0.6`。样例只列出本帧取得的通道。

```jsonl
{"run_id":"rack5-demo","source":"fixture","rack_id":5,"frame_offset_s":1.25,"sensor_received_offset_s":1.20,"actuator_received_offset_s":1.24,"sensor_snapshot":{"version":12,"readings":{"rack5-top-proximity":null,"rack5-bottom-proximity":0,"rack5-top-temperature":25},"quality":{"rack5-top-proximity":{"status":"missing","sample_tick":null,"age_seconds":null},"rack5-bottom-proximity":{"status":"good","sample_tick":10,"age_seconds":0},"rack5-top-temperature":{"status":"good","sample_tick":10,"age_seconds":0}}},"actuator_snapshot":{"details":{"rack5-door_lock":{"commanded":0,"effective":0,"faulted":false},"rack5-alarm":{"commanded":1,"effective":1,"faulted":false},"rack5-evac_light":{"commanded":1,"effective":0.6,"faulted":false}}}}
```

**回放时**，B 在 `run_id` 变化时重建证据历史。回放时钟按 `frame_offset_s` 推进，并把两份接收偏移映射到同一时钟。上面的样例中疏散灯请求已经发出而实际反馈仍在变化，人员风险保留为 `possibly_occupied`，疏散反馈为 `unconfirmed`，并附有 `PROXIMITY_EVIDENCE_INCOMPLETE` 和 `EGRESS_WARNING_PENDING`。为该帧加的 `rack5-alarm=1` 是离线诊断建议，因新鲜证据不足而被审查为 `TRUST_UNTRUSTED`，且建议延迟保持未知。

## 单柜故障与救援

首次独立丢帧保留上次显示并标为暂用。第二个连续异常 tick 开始请求本区警示。只有新 tick 上的解锁和警示有效、另一侧人员读零、上下 CO₂ 稳定、相邻两侧人员读零等证据持续 12 秒，才进入 corroborated_response。期间人员风险上界保持锁定。局部故障会标出本柜和直接邻柜，远端机柜可按自身证据继续冷却。

### 火灾响应与比赛复现

官方模板入口 `run_b_proxy.py` 默认开启 `B_AUTO_WARNINGS=1`。任一柜出现温烟预警、即将越线的趋势，或同时测到烟雾和异常温度时，同一轮入队全厂解锁、警报和疏散灯。四个后台线程按优先级向运行中的同一 episode 发送，已到目标或正在执行的命令会跳过。Controller 按单条 HTTP 命令接收，同批入队不保证同时生效。`B_AUTO_WARNINGS=0` 可关闭主动响应做对照。

本柜火情确认、出口已开且两种疏散信号回读均达到 0.7 后，允许隔离该柜电源。局部火情或预测越线时可以关闭该柜 HVAC。启动喷淋要求上下两路新鲜温烟、本柜断电器无故障且有效值至少 0.95，以及上下两路新鲜负载均不超过 0.25 kW。喷淋启动后采用 0.45 kW 的保持上限，防止测量噪声在阀门延迟期间反复取消命令。失去隔离证据或确认冷却后请求停水。所有参数仅用于比赛仿真。`p_occ=0` 表示观测窗口达到要求；当前模板没有独立清场信号，气体启动继续拦截。

在 Mac 上按上文设置 `SIEMENS_PROXY_TEMPLATE`、`CONTROLLER_URL` 和 token，然后运行 `.venv/bin/python run_b_proxy.py`。团队的 `scripts/start_proxy.sh` 也会在配置了模板路径时选择这个入口。先启动代理再开始场景，以便捕获第一帧。

从仓库根目录执行以下命令可以用官方引擎和评分器离线复现。把路径换成发放包内含 `controller/Controller.py` 的 `code` 目录。默认运行 600 tick，环境变量 `SIMULATION_TIME_SCALE` 默认沿用官方启动器设置的 5。传入 `--recorded-warnings <原始结果.json>` 可按原 tick 注入同一批警示，配合 `--baseline` 单独复跑基线。

```bash
python scripts/score_fire.py --vendor-code /path/to/datacenter/code --scenario early_fire --seed 42
```

在官方 `realistic` 配置、时间倍率 5、600 tick 的进程内对照中，`early_fire` seed 42 从安全 100、资产 0、综合 80，提高到安全 100、资产 89.64、综合 97.93。两组均输入原记录中的 20 条警示。2 号柜在 tick 11 出现官方 `suppressed_by_water` 事件。seed 7 综合 97.52。`occupied_fire` 和 `late_fire` 的 seed 42 在评分器首步均已锁定伤亡，最终综合分别为 15.96 和 6.68。该对照每个 tick 采样一次、在下一步前执行本批命令；正式 HTTP 环境的到达时间取决于实际轮询和网络。[完整分数、逐柜首次动作及事件](examples/fire-response-results.json)
