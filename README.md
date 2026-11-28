# hackatum26-siemens

Siemens Challenge – hackaTUM 2026

## 当前结构

| 路径 | 内容 |
|---|---|
| `proxy_app.py` | 单进程入口：基础持续采样、B/C 对接、HTTP 命令审核与统一执行 |
| `a_continuous_observation/` | A 的空目录，等待队友提交持续观测代码 |
| `b_risk/` | Assessment 分支的 B 风险判断、提案审查与离线回放工具 |
| `c_safety_decision/` | C 的命令审核与安全规则 |
| `tests/` | B/C 独立测试、Proxy 离线集成测试，以及队友提供的回放记录 |
| `docs/C_UNIFIED_HANDOFF.md` | A/B 接入 C 所需的接口约定 |
| `scripts/check_health.py` | 只读检查 Controller、Proxy 及转发链路；完整检查需服务启动后进行 |
| `requirements.txt`、`.env.example` | 依赖和配置模板 |

A 目录仅有 `.gitkeep`，等待队友提交。B 已归入 `b_risk/`，来源为
[Assessment 的 f3c2468](https://github.com/ynlabs/hackatum26-siemens/commit/f3c2468b3529e714244c1977ea2b6336aa4f4ed7)。
**`proxy_app.py` 已接入 B/C，并临时提供基础采样器；A 队友模块、真实 Controller 和 Agent 的现场联调仍待完成。**
入口参照 Siemens `participant_architecture_examples/proxy_example.py` 的 Flask 转发结构，
保留完整观测数据，不采用示例中默认放行及任意 POST 转发的行为。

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

只有运行 `python proxy_app.py` 才启动后台采样；导入文件与 `create_app()` 不会自动启动。
当前只支持一个进程，不使用 Flask reloader 或多个 worker。

## 入口连接方式

1. `sample_once()`：读取 `/run/status`、`/simulation/clock`、完整 `/sensors/readings` 和
   `/actuators`，再次检查运行标识。B 接收原始观测，C 接收同份证据的秒单位副本。
2. `command()`：接收 Agent 命令，调用 B 命令审查和 C 最终裁决。B 的否决不能被 C 的 allow 覆盖。
3. `_send()`：发送前重新检查 C 和有效期；每个替代动作分别审核，只从这里向 Controller 写入。
   发送后重新采样，区分 `effective`、`pending` 和 `unconfirmed`。

C 的 `UnifiedReviewer` 在入口中实例化一次，与同一个 B 实例共用整个运行生命周期。
入口不使用 `safety_adapter.py` 的模块级单例；不要再向那个独立缓存发布数据。
替代动作响应仍为 `status=blocked`（原命令被拒绝），实际替代执行记录见 `replacement_results`。
超时返回 `delivery_unknown`，不自动重试；后续反馈确认前暂停该设备的新命令。

## 当前边界

- A 文件夹仍为空，基础采样器不等于队友的完整 A。后续替换采集部分时必须保留原始质量、
  接收时间和 B→C 证据对应关系，不能只传传感器数值。
- B/C 的算法保持原样。B 目前会否决 C 允许的解锁/停止放气等部分替代动作；入口尊重否决，
  不声称所有救援动作已支持。需团队另行统一规则并测试。
- Agent 请求没有提供可信的提案来源 tick，因此 B 保留 `UNKNOWN_PROPOSAL_SOURCE_TICK`，
  不会伪造新鲜度。当前证据新鲜不代表 Agent 的原始推理新鲜。
- 已识别的新 episode 会清理历史；采样中跨轮的观测会被丢弃。**直接在 Controller 上 reset、
  重启或修改时钟后应重启 Proxy**；相同 episode 下的所有外部 reset 无法可靠自动识别。
  通过 Proxy 不开放 reset、tick、场景注入等管理写操作。
- 本地锁和发送前复核不能消除 HTTP 传输期间现场变化的窗口；当前没有 Controller 原子条件执行协议。
  命令竞争时快速返回 busy，不保留旧批准排队。自动采样与同步反馈查询的耗时需现场测量。
- 尚未取得真实环境的评分、延迟或完整 Agent 对照结果，离线通过不代表现场验证完成。

## B 从哪里开始看

`b_risk/b_assessment.py` 是入口：`observe_many()` 接收观测，`review_command()` 审查具体命令。
导入方式为 `from b_risk import BAssessment`。文件地图、回放命令和待对齐接口见
[B 交接说明](b_risk/README.md)。

## C 的三个主要文件

| 文件 | 作用 |
|---|---|
| `c_safety_decision/safety_adapter.py` | 对外接口：发布风险、审核命令、重置 |
| `c_safety_decision/reviewer.py` | 根据风险和观测返回 allow / block / replace |
| `c_safety_decision/kernel.py` | 设备规则、观测结构、缓存和新鲜度检查 |

`__init__.py` 是 Python 包入口，不需要单独运行。

## 运行现有代码的检查

在仓库根目录、已启用的 Python 环境中执行：

```bash
python -m pip install -r requirements.txt
python -B -m unittest discover -s tests -v
```

原有 94 项 B/C 测试之外，`tests/test_proxy_app.py` 使用模拟 Controller 响应测试真实 B/C
和 HTTP 边界，断言实际发送的命令，不连接真实机房。
下一步接入队友 A，并运行真实 Controller + Agent 的动态对照测试。
真实 Token 放本机 `.env` 或环境变量，不提交到 Git。
