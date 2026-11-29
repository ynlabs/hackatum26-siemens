# hackatum26-siemens

Siemens Challenge – hackaTUM 2026

## 当前结构

| 路径 | 内容 |
|---|---|
| `proxy_app.py` | 单进程入口：调度 A、对接 B/C、HTTP 命令审核与统一执行 |
| `a_continuous_observation/` | A 的采集、数据清洗、去重历史、整场观测帧与录制工具 |
| `b_risk/` | Assessment 分支的 B 风险判断、提案审查与离线回放工具 |
| `c_safety_decision/` | C 的命令审核与安全规则 |
| `tests/` | A/B/C 模块测试、Proxy 离线集成测试，以及队友提供的回放记录 |
| `docs/C_UNIFIED_HANDOFF.md` | A/B 接入 C 所需的接口约定 |
| `scripts/check_health.py` | 只读检查 Controller、Proxy 及转发链路；完整检查需服务启动后进行 |
| `requirements.txt`、`.env.example` | 依赖和配置模板 |

A 来自 PR #7 的 `observation_cleaning_service`，已接入统一入口。
B 已归入 `b_risk/`，来源为
[Assessment 的 0c9ce02](https://github.com/ynlabs/hackatum26-siemens/commit/0c9ce0295500fe0ba2e688ced6f64f267eec49e3)。
**本次已整合主动疏散和局部灭火响应；新版仍需重新运行真实 HTTP + Agent 动态测试。**
C 同时吸收 [jiaqi_Cpart 的 3937493](https://github.com/ynlabs/hackatum26-siemens/commit/3937493199c6d8d5d1c4c1871eeb10ecfde2b1ac)
中的独立 HVAC 火情审核、阈值常量和联合测试，保留已集成的预测与停水保护，见 [C/B 对齐说明](docs/C_B_PROXY_ALIGNMENT.md)。
入口参照 Siemens `participant_architecture_examples/proxy_example.py` 的 Flask 转发结构，
保留传感器质量与原始接收时间，由 A 清洗无效数值，不采用示例中默认放行及任意 POST 转发的行为。

## 启动统一入口

在仓库根目录执行（如果已激活自己的环境，可以直接使用 `python`）：

```bash
source ../.venv/bin/activate
python -m pip install -r requirements.txt
# 仅首次创建；已有 .env 时不要覆盖
test -f .env || cp .env.example .env
# 编辑 .env，填写 CONTROLLER_AUTH_TOKEN；SIMULATION_TICK_HZ 必须与 Controller 一致
python proxy_app.py
```

默认 Controller 为 `http://127.0.0.1:6060`，团队 Proxy 为 `http://127.0.0.1:8081`。
另一个终端运行 `python scripts/check_health.py`。`/proxy/health` 在尚未取得观测、
观测过期或采样失败时返回 503/degraded，准备好后返回 200/ok。
确认就绪后，把 Agent 的 `AGENT_BASE_URL` 设为 `http://127.0.0.1:8081`，
`AGENT_TOKEN` 使用同一个 Controller token。Agent 在另一台机器/VM 时应使用可达的主机地址，
并相应配置 `PROXY_HOST`。真实 token 不写入代码、命令示例或 Git。

### 实时决策页面

启动本分支的 `python proxy_app.py` 后打开 [AEGIS Live Decision Monitor](http://127.0.0.1:8081/aegis/ui)，输入本机已配置的 Controller token。页面每秒读取一次 `GET /aegis/decisions`，从本进程的 JSONL 审计中按请求 ID 关联原提案、B 风险审查、C 裁决、替代动作和执行回读。默认显示 Agent proposals，切换到 Automatic response 可查看后台动作。点击一条指令可固定查看它的详情，再点一次恢复跟随最新提案。尚未提交给代理的模型推理不会产生审计记录。

页面显示当前轮次及无法归属轮次的请求，每种来源最多保留最近 60 条。日志缺失、积压、记录不完整和观测离线均有独立提示。标记“已接收”表示 Controller 接受了命令；设备是否到位以该次回读为准。浏览器仅在当前页面内存中保存 token，读监控页不会向设备发命令。

只有运行 `python proxy_app.py` 才启动后台采样；导入文件与 `create_app()` 不会自动启动。
当前只支持一个进程，不使用 Flask reloader 或多个 worker。
**运行团队 Proxy 时不需要另起 A 的命令行服务，也不要调用 `runtime.a.start()`。**

`PROXY_AUTO_RESPONSE=1`（默认）让 Proxy 在场景运行时主动提出解锁、警报、疏散灯、
关闭 HVAC、局部断电及喷淋启停命令，无须等待 Agent 请求。每个命令仍通过完整 B/C 审核。
设置 `PROXY_AUTO_RESPONSE=0` 后重启 Proxy，可单独检查 Agent 请求路径。
不要同时启动队友旧版 `run_b_proxy.py`；它的独立写入路径未导入主线。

对已请求断电但隔离效果不足的机柜，Proxy 会持续跟踪并在默认 10 秒后显示需要处置。
用 `python scripts/check_response.py` 查看每柜反馈、等待原因、被过滤的候选和最近执行结果；
条件恢复后仍通过 B/C 重新审核喷水。详情见 [隔离不足响应说明](docs/ISOLATION_RESPONSE_ZH.md)。

自动响应按实际发送尝试判断振荡，避免被拒绝的 Agent 提案干扰后续处理；
危险机柜疏散优先，已请求喷水通过 B/C 保持检查后返回确认而不重复发送。
修改范围与排风/阈值实验结果见 [B/C 响应优化](docs/BC_RESPONSE_OPTIMIZATION_ZH.md)。

## 入口连接方式

1. `sample_once()`：检查 `/run/status` 和 `/simulation/clock`，调用 A 的 `collector.collect()`
   获取完整 `/sensors/readings` 和 `/actuators`，再次检查运行标识，丢弃跨轮采集。
2. `a.ingest()` + `a.latest_frame()`：使用 A 的清洗、重复 tick 检查与历史记录，汇总 10 柜观测。
   保留 200 路传感器位置、8 类共 80 个设备反馈的位置（实际缺测/坏反馈不伪造有效数据）。
   A、B、C 使用同一个 Proxy epoch；新一轮同时清理三者历史。
3. `_publish()`：B 接收 A 清洗后的整帧，C 接收同一帧及 B 风险结果。
   A 保留上游 tick 年龄，B 内部换算，C 使用独立换算为秒的副本，保留原接收时间。
   执行器读取失败时 A 保留 partial 状态，但 Proxy 停止放行，直到取得新的完整观测。
4. `command()`：接收 Agent 命令，调用 B 命令审查和 C 最终裁决。B 的否决不能被 C 的 allow 覆盖。
5. `_send()`：发送前重新检查 C 和有效期；每个替代动作分别审核，只从这里向 Controller 写入。
   发送后重新采样，区分 `effective`、`pending` 和 `unconfirmed`。
6. `respond_once()`：后台每次采样后，根据最新 B 证据提出主动动作，再交给同一个 `command()`。
   每个动作之后重新计算意图；不排队保存旧批准。发送前核对 Controller 的 episode 和 running 状态。
   自动动作日志标记 `source=automatic`，Agent 请求为 `source=agent`，均有 request_id 和观测、B/C、执行记录。

A 的 `ObservationService`、B 的 `BAssessment` 和 C 的 `UnifiedReviewer` 各实例化一次。
Proxy 是唯一调度者：A 使用同步 `ingest/latest_frame` 模式，不额外启动 A 的后台线程。
`PROXY_MAX_AGE_SECONDS` 同时控制 A 的本地有效期和 B/C 的证据期限；所有模块在同一进程内用单调时钟。
入口不使用 `safety_adapter.py` 的模块级单例；不要再向那个独立缓存发布数据。
替代动作响应仍为 `status=blocked`（原命令被拒绝），实际替代执行记录见 `replacement_results`。
超时返回 `delivery_unknown`，不自动重试；后续反馈确认前暂停该设备的新命令。

## 当前边界

- A 的清洗/去重是数据准备，不是安全批准。缺测、越界或过期数据交给 B/C 解释，
  不能用历史数值填充出一份“安全”证据。原始采集保留在 A 的 `latest()`，清洗帧经 `latest_frame()` 获取。
- B/C 已对齐早期火情、疏散反馈、局部断电与喷淋启停条件；B 审查器同步支持解锁和停止放气。
  气体启动、重新上锁、恢复电源仍不放行。阈值及变更来源见 [本次整合说明](docs/ASSESSMENT_UPDATE_ZH.md)。
- Agent 请求没有提供可信的提案来源 tick，因此 B 保留 `UNKNOWN_PROPOSAL_SOURCE_TICK`，
  不会伪造新鲜度。当前证据新鲜不代表 Agent 的原始推理新鲜。
- 已识别的新 episode 会清理历史；采样中跨轮的观测会被丢弃。**直接在 Controller 上 reset、
  重启或修改时钟后应重启 Proxy**；相同 episode 下的所有外部 reset 无法可靠自动识别。
  通过 Proxy 不开放 reset、tick、场景注入等管理写操作。
- 本地锁和发送前复核不能消除 HTTP 传输期间现场变化的窗口；当前没有 Controller 原子条件执行协议。
  命令竞争时快速返回 busy，不保留旧批准排队。自动采样与同步反馈查询的耗时需现场测量。
- 自动响应串行使用现有执行入口，没有移植队友四线程直写 Controller 的路径。
  大批疏散命令的 HTTP 时延与 Agent 请求竞争需现场测量；离线通过不代表现场验证完成。

## B 从哪里开始看

`b_risk/b_assessment.py` 是入口：`observe_many()` 接收观测，`review_command()` 审查具体命令。
导入方式为 `from b_risk import BAssessment`。文件地图、回放命令和待对齐接口见
[B 交接说明](b_risk/README.md)。

## C 的三个主要文件

| 文件 | 作用 |
|---|---|
| `c_safety_decision/safety_adapter.py` | 旧接口兼容层；标准 Proxy 直接持有 reviewer，不使用此单例 |
| `c_safety_decision/reviewer.py` | 根据风险和观测返回 allow / block / replace |
| `c_safety_decision/kernel.py` | 设备规则、观测结构、缓存和新鲜度检查 |

`__init__.py` 是 Python 包入口，不需要单独运行。

## 运行现有代码的检查

在仓库根目录、已启用的 Python 环境中执行：

```bash
python -m pip install -r requirements.txt
python -B -m unittest discover -s tests -v
```

原有 B/C 测试之外，`tests/test_proxy_app.py` 使用模拟 Controller 响应测试真实 A/B/C
和 HTTP 边界，断言实际发送的命令，不连接真实机房。
下一步运行真实 Controller + Agent 的动态对照测试。
真实 Token 放本机 `.env` 或环境变量，不提交到 Git。

使用官方物理引擎快速离线检查统一 Proxy（不连接正在运行的 Controller，也不启动 Agent）：

```bash
python -B scripts/score_integrated_fire.py \
  --vendor-code ../HackaTUM11-Datacenter-VM-Package/datacenter/code \
  --scenario early_fire --seed 42 --ticks 600
```

加 `--baseline` 运行同场景无 Agent、无主动响应的对照。默认关闭 Controller 自带 guardrails，
与比赛模式一致。结果明确记录模式和配置；每步执行完整动作批次，不包含 HTTP 或模型推理时延，
不能作为现场实时成绩或完整 Agent 的有/无 Proxy 对照。

## 可控的观测过期检查

保持 Controller 和 8081 上的 Proxy 正常运行，另开终端执行：

```bash
python scripts/check_stale_observation.py
```

脚本在独立进程内创建真实 A/B/C + Flask 路由实例，只读取一次 Controller，
不启动采样线程，等待观测超过配置有效期，再向这个实例提交警报命令。
预期 `blocked / OBSERVATION_EXPIRED`、Controller 写入尝试次数为 0，最后打印 PASS。
它不会暂停 8081 的 Proxy，也不会修改设备；额外的只读传输保护会拒绝所有写入，
且任何写入尝试都会让检查失败，避免把保护层拦截误当成业务逻辑通过。
这是“停止采样后本地观测过期”的可控集成检查，不是对 8081 服务进行故障注入，
也不替代单独验证重复 tick 或单个传感器上游过期的测试。
