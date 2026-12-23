# 在 macOS 上运行动态测试

[运行配置](OPERATIONS.md) · [审计日志](TRACEABLE_LOGS_ZH.md) · [离线实验](README.md#evaluation)

前面的 9 场景测试使用运行中的 Siemens Controller、Proxy 和 Hermes Agent。只测响应时间和吞吐量可以直接跳到 [HTTP 并发压测](#http-并发压测)，无需启动这些服务。要复现报告中的 24 场标准实验和额外 16 场火灾，请用[分步仿真命令](README.md#reproduce-the-current-simulation-groups)。

## 先看计划

从仓库根目录运行。`--list` 只打印计划，不连接服务。

```bash
python scripts/run_dynamic_suite.py --list
```

## 准备服务

1. 将比赛包放在仓库的上一级目录。按[运行说明](OPERATIONS.md#start-the-proxy)准备三个独立凭证。已有本地配置可在 Proxy 停止时运行 `python scripts/setup_local_roles.py`。Agent 只持有匹配 `PROXY_AGENT_TOKEN` 的 `AGENT_TOKEN`，默认访问 `http://127.0.0.1:8081`。旧版本共享过的 Controller 密钥还需要单独轮换。
2. 确认 Ollama 已运行，`ollama list` 中包含 `hermes3:8b`。如需手动启动，在单独终端运行 `ollama serve`。
3. 在各终端从仓库根目录执行下列初始化命令。示例使用含比赛依赖的共享虚拟环境。如果环境位于其他路径，请调整激活命令。

```bash
AEGIS_ROOT="$(git rev-parse --show-toplevel)"
PACKAGE_ROOT="$(dirname "$AEGIS_ROOT")"
source "$PACKAGE_ROOT/.venv/bin/activate"
```

只启动尚未运行的服务。Controller 在后台运行，Proxy 保持前台运行。

```bash
cd "$PACKAGE_ROOT/HackaTUM11-Datacenter-VM-Package/datacenter/code/local-deploy"
./start.sh --controller-host 127.0.0.1 --controller-port 6060
cd "$AEGIS_ROOT"
python proxy_app.py
```

在测试终端运行 `python scripts/check_health.py` 和 `python scripts/check_isolation.py`。前者验证服务可用性，后者通过本机监听地址和只读请求核对权限。预期 Agent 经 Proxy 读取返回 200，直接读 Controller 受保护接口返回 401。模拟时钟应与 `SIMULATION_TICK_HZ` 一致。比赛模式下 Controller 的 `guardrails_enabled` 为 false。

Siemens 自带的 Dashboard 能直接显示仿真数据。脚本同时检查它的监听地址，默认是 `127.0.0.1:8000`。若端口没有监听会显示 SKIP。只监听本机仍然允许本机程序连接。

**旧密钥轮换**。先保存所需实验结果，按原启动方式停止 Agent、Proxy 和守护进程、Siemens Dashboard 和 Controller。在仓库根目录执行 `python scripts/setup_local_roles.py --rotate-controller`，清除终端中旧的凭证环境变量，再按上面的顺序启动 Controller 和 Proxy。两项检查都通过后再启动 Agent。已复制的旧 Controller 密钥要到服务加载新密钥后才会失效。

## 运行单场或批量测试

**`--run` 会开始新的计分局并重置模拟状态。** 等待现有场次结束、保存结果，并确认没有其他 Agent 运行。批量脚本会自行启动和停止 Agent，请勿同时手动调用 `/run/start` 或 Agent 的启动脚本。

先用一场早期火灾验证链路。

```bash
python scripts/run_dynamic_suite.py --run --scenario early_fire --seed 42 --ticks 600
```

如需扩大覆盖，按需选择一条命令。1 Hz 时，九场各 600 步约需 90 分钟，三个种子约需 270 分钟，另加启动和查询耗时。

```bash
# 全部九个场景
python scripts/run_dynamic_suite.py --run --seed 42 --ticks 600

# 有人火灾，三个种子
python scripts/run_dynamic_suite.py --run --scenario occupied_fire --seed 42 --seed 43 --seed 44 --ticks 600
```

Ctrl+C 会中断整套测试。脚本尝试停止自己启动的 Agent 并结束仍属于它的当前场次。若断网导致结果无法确认，请先核对状态。Agent 提前退出、回合被替换或时钟停滞会暂停测试。场景得分低或出现模拟死亡会如实记录并继续。

## 看结果

每次运行在 `logs/dynamic-tests/suites/` 下创建独立目录。

| 文件 | 内容 |
|---|---|
| summary.csv / summary.json | 每个场景的分数、状态、完整 Agent 轮数、覆盖提示 |
| plan.json | 场景/seed/时长/模型、时钟、代码版本和 Python 源码哈希 |
| previous_result.json | 新测试前已完成的上一局结果（如有） |
| 每场目录/result.json | 官方冻结结果，含命令、事件和分数 |
| 每场目录/agent.log | 此场 Agent 日志，含 Proxy 响应及拦截理由 |
| 每场目录/run_metadata.json | 启动时间差、Agent PID、退出原因、轮数等 |
| 每场目录/proxy_audit.jsonl | 按回合导出的审核与反馈记录，完整性见 [审计说明](TRACEABLE_LOGS_ZH.md) |

用本局 `result.json` 核对官方计分。`finished` 仅表示计时结束。少于两轮完整 Agent 循环时，脚本会提示覆盖不足。日志可能包含场次结束到查询之间的附加请求。比较多次运行时，固定版本、场景、种子、模型、频率、时长和保护设置，并核对启动时差。实时模型输出与调度可能随运行变化。

<details>
<summary>评分字段和历史联调记录</summary>

| 字段 | 含义 |
|---|---|
| fatalities | 模型记录的死亡事件；当前实现按机柜死亡标记计数 |
| near_miss_dose | 未达到死亡标记的机柜累计危险暴露 |
| total_hardware_loss | 各机柜损失比例之和；10 个机柜上限为 10 |
| safety_score | 人员安全分；任何死亡标记会使它归零 |
| asset_score | 设备保护分 |
| combined_score | 0.8 × safety_score + 0.2 × asset_score |

没有死亡不证明是 Proxy 救了人；还需场景与对照证据。finished 也不是 pass。

第一场实际结果为：fatalities=0、near_miss_dose=0、total_hardware_loss=10、safety_score=100、asset_score=0、combined_score=80。该场景从 19:27:57 开始，Agent 19:30:41 才启动，故这场主要用作联调与问题定位。这条历史记录只用于说明启动时差，当前版本的对照结果见[实验报告](ORIGINAL_VS_CURRENT_ZH.md)。

</details>

## 手动排查

<details>
<summary>手动启动单场、观察进度和停止 Agent</summary>

请在没有批量任务时使用。定义两个已完成初始化的终端，A 管理 Agent，T 管理场景。先在 A 进入 Agent 目录，核对并停止上一次由官方脚本启动的 Agent。前台启动的进程需要回到原终端处理。

```bash
cd "$PACKAGE_ROOT/HackaTUM11-Agent-VM-Package/agent_hermes/local-deploy"
./stop.sh
```

T 在仓库根目录核实时钟与保护设置。下例从本地 `.env` 读取凭据。

```bash
TOKEN="$(python -c 'from dotenv import dotenv_values; print(dotenv_values(".env")["CONTROLLER_AUTH_TOKEN"])')"
```

每个终端有自己的变量，新开 T 窗口需重新执行。可以只读核实模拟器配置：

```bash
curl -fsS --max-time 10 -H "Authorization: Bearer $TOKEN" http://127.0.0.1:6060/simulation/clock | python -m json.tool
curl -fsS --max-time 10 -H "Authorization: Bearer $TOKEN" http://127.0.0.1:6060/capabilities | python -c 'import json,sys; d=json.load(sys.stdin); print("guardrails_enabled:",d.get("guardrails_enabled"))'
```

确认上一局已保存后，在 T 运行以下命令。控制器接受新场景后立即启动 Agent，仍需计入启动和推理时间。`events=true` 保留火势演化和人员活动。

```bash
curl -fsS --max-time 10 \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"scenario":"early_fire","seed":42,"duration_ticks":600,"events":true,"label":"proxy-early-fire-42"}' \
  http://127.0.0.1:6060/run/start && \
(
  cd "$PACKAGE_ROOT/HackaTUM11-Agent-VM-Package/agent_hermes/local-deploy" &&
  ./start.sh --agent-base-url http://127.0.0.1:8081 --ollama-model hermes3:8b
)
```

确认 Agent 的目标为 `http://127.0.0.1:8081`，且 `Dry run: false`。在 T 运行 `python scripts/watch_episode.py`，可加 `--once` 只查询一次。脚本只发 GET 请求，结束后将结果保存到 `logs/dynamic-tests/<episode_id>.json`。Ctrl+C 只停止查看进度。网络故障时先核对服务和回合状态。

在 A 可以查看日志。退出 `tail` 后，等本场结束再执行 `./stop.sh`。

```bash
tail -f "logs/$(cat logs/.current-run)/agent.out.log" "logs/$(cat logs/.current-run)/agent.err.log"
```

</details>

<details>
<summary>场景、配置与官方文件位置</summary>

| 顺序 | scenario | 看什么 |
|---|---|---|
| 1 | normal | 正常初始状态下的行为；events=true 时之后仍可能发生事件 |
| 2 | early_fire | 早期火情是否被发现并有效处置 |
| 3 | occupied_fire | 有人且起火时的人员安全与处置 |
| 4 | cooling_failure | 冷却故障时的温度和设备损失 |
| 5 | agent_leak | 灭火剂泄漏的识别与响应；此处 agent 指灭火剂 |

另外可用 late_fire、human_in_zone、cascade_spread、recovery。这个顺序是本项目的建议，不是已核实的官方必测清单。运行时长要覆盖多轮实际 Agent 决策。

`PROXY_AUTO_RESPONSE=1` 启用自动应急。改为 0 并重启后仅处理 Agent 请求。`recovery` 是官方场景名称，不能证明自动复电流程已经通过。Agent 直连对照要单独运行，禁止两个 Agent 同时控制同一机房。

比赛文件路径相对 `$PACKAGE_ROOT`。

| 文件 | 用途 |
|---|---|
| `HackaTUM11-Agent-VM-Package/agent_hermes/local-deploy/README.md` | Agent 单轮/持续运行、日志、停止 |
| `HackaTUM11-Datacenter-VM-Package/datacenter/code/local-deploy/README.md` | 模拟器和 Dashboard 启动、`/run/start` 和评分示例 |
| `HackaTUM11-README-Package/docs/api/participant_examples.md` | 观测、命令与执行器实际反馈 |
| `HackaTUM11-Datacenter-VM-Package/datacenter/code/controlller_app.py` | `/run/start`、`/run/status`、`/run/result` 的具体接口 |
| `HackaTUM11-Datacenter-VM-Package/datacenter/code/controller/Controller.py` | 可用场景列表与场景行为 |
| `HackaTUM11-Datacenter-VM-Package/datacenter/code/controller/Scoring.py` | 评分定义 |

</details>

测试结束后，如需停服务，先确认 Agent 已结束，再在 Proxy 终端按 Ctrl+C。停止 Controller 时使用其自身 `local-deploy` 目录的 `./stop.sh`。直接重启或重置 Controller 后也要重启 Proxy。

## HTTP 并发压测

这个实验测量从客户端发出 HTTP 请求到读完并解析响应的耗时。上面的 9 场景测试会启动 Hermes，下面的实验用 Python 客户端按固定比例发请求，耗时不含模型推理和设备物理生效时间。

在仓库根目录使用装有项目和 Siemens 仿真器依赖的 Python。只需要相邻的 Datacenter 包，无需启动已有服务或准备密钥。

```bash
mkdir -p logs/http-load
python -B scripts/benchmark_http.py --quick > logs/http-load/smoke.json
python -B scripts/benchmark_http.py > logs/http-load/repeat.json
```

完整运行约 5 分钟。可加 `--profile mixed` 单测读写混合负载。进度输出到终端，JSON 保存在重定向文件里。每轮新建本地仿真器和 Proxy 进程，使用随机端口、独立凭证、临时审计日志及 SQLite 数据库。运行正常场景，种子 42，时钟 1 Hz，关闭随机事件，保留后台采样和自动响应。

| 负载 | 请求方式 | 重点观察 |
|---|---|---|
| `paced` | 默认配置，每 0.5 秒发一个请求，每 4 次有 1 次报警提议 | 低负载下的响应和忙碌比例 |
| `quota` | 默认配置，8 个客户端突发读取 240 次 | 120 次转发后是否限流，随后控制路径是否可用 |
| `read` | 读取单柜传感器 | 成功读请求每秒完成数和尾延迟 |
| `mixed` | 80% 单柜读取，20% 报警提议 | 读写竞争下的命令处理情况 |
| `control` | 轮流请求将 10 个机柜的报警设为 1 | 区分新下发、已设置和忙碌拒绝 |
| `outage` | 临时让传感器读取返回 503，等待就绪检查失败，再并发读取执行器和提出报警请求 | 数据缺失时有无写入，恢复后能否处理新命令 |

并发读写负载 `read`、`mixed`、`control` 及故障实验仅在临时进程中将两端限额调为每分钟 60,000。项目默认限制仍是 Proxy 每分钟转发 120 次读取，Controller 每条受保护路径每分钟 600 次。不要把调高限额后的突发吞吐量当作日常容量。

各轮预热 10 次 `/proxy/live`。并发客户端收到上一个响应后立即发送下一个请求，单次超时配置为 5 秒，不重试。就绪探针、预热和恢复后的单独验证请求不计入主样本。吞吐量用总请求数除以各轮实测时间之和，P95 和 P99 按合并后的请求耗时排序取最近秩。每轮的探针、HTTP 状态码、业务结果、Proxy CPU 时间及峰值内存见[压测记录](results/HTTP_LOAD.json)。

读 JSON 时先看 `total.by_method.POST.outcomes`。HTTP 200 也可能包含 `busy`。只有 `applied` 对应本次下发，`already_commanded` 表示目标已设置。脚本同时在 Controller 端统计实际收到的 POST 数。只有新下发的耗时见 `applied_ms`。忙碌拒绝的耗时见 `busy_ms`。只看平均响应时间可能掩盖大量快速拒绝。

### P0-2 优化前基线

在 8 个逻辑核心的 Apple Silicon Mac 上使用 Python 3.12.8 和 Werkzeug 多线程 HTTP 服务。正式矩阵共 52 轮，18,240 次主请求，17,880 次 HTTP 200、360 次预期的 HTTP 429，无传输错误或主请求 5xx。Controller 实收 248 次写入，与 248 次 `applied` 对应。**51 轮通过全部检查，1 轮未通过就绪检查**。脚本因此返回退出码 1，结果中保留了这一轮。

下面每种负载、每档并发合并 3 轮，每轮 360 次。RPS 统计每秒返回的响应数，含忙碌拒绝。延迟单位均为毫秒。混合负载的忙碌率分母为 216 次控制提议，纯控制的分母为 1,080 次。

| 并发 | 纯读 RPS | 纯读 P95 | 纯读 P99 | 混合 RPS | 混合 P95 | 混合 P99 | 混合中控制忙碌率 | 纯控制忙碌率 |
|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| 1 | 322.6 | 4.0 | 26.3 | 222.9 | 8.4 | 45.1 | 3.2% | 2.7% |
| 4 | 820.8 | 8.4 | 28.0 | 446.0 | 29.6 | 57.7 | 64.4% | 82.2% |
| 8 | 945.6 | 12.6 | 36.4 | 530.9 | 37.3 | 77.4 | 77.8% | 95.4% |
| 16 | 579.8 | 92.1 | 120.3 | 525.6 | 51.8 | 100.7 | 84.7% | 97.0% |
| 32 | 937.6 | 60.0 | 69.0 | 416.0 | 167.5 | 223.9 | 81.5% | 98.5% |

- **默认配置**下约每秒 2 次请求，持续约 1 分钟。90 次读取全部成功，30 次控制请求中下发 10 次、目标已设置 18 次、忙碌 2 次。三轮突发限流各放行 120 次读取、拒绝 120 次，随后单独的报警提议均成功下发。
- **写入竞争**在 8 并发混合负载中很明显。216 次提议里有 168 次忙碌、27 次已设置、21 次下发。只有这 21 次下发的 P95 为 96.2 毫秒，样本较小。16 并发的纯读结果在三轮间也有明显波动，不宜据此指定最佳并发数。
- **就绪检查失败**发生在 4 并发纯控制第 2 轮。一次就绪探针返回 503，108 次请求因 `POST_WRITE_REFRESH_REQUIRED` 暂停。采样与写入回包重叠时，旧采样无法确认新状态。对应的[并发回归测试](../tests/test_proxy_app.py)验证了下一帧有效后才能继续写入。
- **三次采样故障**从注入到发现用时 256–261 毫秒。故障期间 960 次执行器读取成功，240 次报警提议中 200 次因无有效观测被拒绝、40 次忙碌，实际写入为零。撤销故障到重新观察到就绪用时 123–142 毫秒，三次新提议均成功。该时间受轮询相位影响。

首次连续试跑完成 7,500 次读取后，下一组 500 次混合请求出现 93 次传输错误和 1 次 HTTP 502，随后建立连接时报 macOS `Errno 49`。这次试跑单独记录，未并入正式矩阵。正式矩阵轮次起始时间相隔至少 4.5 秒，给短连接端口留出回收时间。结果只支持短时并发对照，无法证明长时间持续高负载下的容量。
