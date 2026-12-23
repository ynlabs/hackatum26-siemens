# Assessment 更新整合

来源：队友 [Assessment@0c9ce02](https://github.com/ynlabs/hackatum26-siemens/commit/0c9ce0295500fe0ba2e688ced6f64f267eec49e3)，
基于主线 `9788a09` 适配。此前 B 导入来源为 `f3c2468`。
两条 Git 历史独立，采用明确的文件映射及统一入口适配，没有强行合并旧目录树。

## 文件与职责

| 队友来源 | 当前实现 |
|---|---|
| `b_assessment.py` | `b_risk/b_assessment.py`，风险汇总与放气后的大气恢复窗口 |
| `interlock.py` | `b_risk/interlock.py`，早期火情、疏散和断电反馈 |
| `occupancy_risk.py` | `b_risk/occupancy_risk.py`，火情中的疏散证据计时 |
| `safety_policy.py` | `b_risk/proposal_policy.py`，B 的提案预检查 |
| `run_b_proxy.py` 的主动调度思路 | `ProxyRuntime.respond_once()`，仍走现有 B/C/审计/唯一设备写入路径 |
| `scripts/score_fire.py` 的官方引擎验证思路 | `scripts/score_integrated_fire.py`，直接验证统一 Proxy，而非队友的旧入口 |

没有引入第二套 A/C 实例、官方模板启动器或另一个直写 Controller 的进程。
自动动作每次基于最新发布帧生成；旧意图不携带批准排队。发送后重新采集反馈，再计算下一动作。
同一批次最多尝试 60 项；被拒绝的同方向提案等待至少 2 秒再提，不重发未确认送达的设备命令。
这与队友四线程直写方式的时序不同，真实 HTTP 延迟需要重新测量。

## B/C 规则衔接

以下均为比赛模拟器参数，不表示真实工业安全认证。

| 条件 | 整合行为 |
|---|---|
| 早期火情 | 新鲜温度 ≥45 且烟雾 ≥2；原温度 ≥60 或烟雾 ≥20 的火情判断保留 |
| 主动警示 | 当前运行 episode 出现火情/趋势时，对全厂提出解锁、警报、疏散灯请求；局部持续缺测也可提出局部警示 |
| 局部断电 | 本柜火情、出口已解锁、警报及疏散灯 commanded=1、effective≥0.7，且相关反馈健康 |
| 喷淋开启 | 新鲜火情与上下功率；断电器 commanded=1、effective≥0.95、健康；上下功率均≤0.25 kW |
| 喷淋保持 | 保留至功率超过0.45 kW等隔离证据丢失，或温度<45、烟雾<2且无预测火情 |
| HVAC 关闭 | 本柜实测火情或经 C 核对采样 tick、测量值和时效的 B 趋势预警 |
| 气体释放后 | 泵确认关闭、上下灭火剂读零、上下氧气均≥19.5，才恢复人员风险衰减窗口 |
| 仍然禁止 | 启动气体、重新锁门、恢复电源、关闭疏散警示 |

上游策略允许解锁/停止放气，但原 `AgentTrustAuditor` 没有把这两个设备交给策略处理；
此次补齐该委派，保留观测与提案审查。自动动作也不能绕过 B 的否决或 C 的最终审核。
另修复两个整合边界：隔离证据丢失时，一路温烟缺测不应单独阻止撤水；
策略已许可的停止喷淋/停止放气不因提案振荡一项被拒绝，振荡标签仍记录，
重新开启及盲区、过期、迟到提案等其他否决继续生效。

## 验证与解释

自动测试覆盖完整 A/B/C 链路、设备 commanded/effective 区分、喷淋阈值与保持带、
重复 tick、观测过期、切换 episode、Controller 已结束、未知送达不重试、审计失败停止执行。
2026-11-28 整合版本运行完整 `unittest discover`：215 项通过（包含本机官方引擎集成测试）。

官方引擎离线验证配置：realistic、time scale=5、1 Hz、600 tick、Controller guardrails 关闭。
无 Agent、无 HTTP/推理时延，每个 tick 前完成采样及整批动作。

| 场景 | Seed | 主动响应 | 安全分 | 资产分 | 综合分 | 死亡数 |
|---|---:|---|---:|---:|---:|---:|
| early_fire | 42 | 开 | 100.00 | 89.64 | 97.93 | 0 |
| early_fire | 42 | 关 | 100.00 | 0.00 | 80.00 | 0 |
| early_fire | 7 | 开 | 100.00 | 89.60 | 97.92 | 0 |
| occupied_fire | 42 | 开 | 0.00 | 79.80 | 15.96 | 3 |
| late_fire | 42 | 开 | 0.00 | 32.31 | 6.46 | 4 |

early_fire/42 在官方 tick 11 出现 `suppressed_by_water`。
此表来自包含撤水振荡修复的最终复测；五组均无采样失败。
occupied_fire/late_fire 的死亡在评分记录中均为 fatality_tick=0，不能表述为所有场景达到零伤亡。
以上是主动响应开关对照，不能当作完整 Agent 的有/无 Proxy 对照或现场实测成绩。

复现命令：

```bash
python -B -m unittest discover -s tests -v
python -B scripts/score_integrated_fire.py \
  --vendor-code ../HackaTUM11-Datacenter-VM-Package/datacenter/code \
  --scenario early_fire --seed 42 --ticks 600
```

在第二条命令后增加 `--baseline` 得到无主动响应对照；`--guardrails` 才会显式开启 Controller 保护。
脚本不读取本机 token，不连接运行中的 Controller，也不启动 Agent。

## 现场使用

1. 等正在进行的测试结束并保存结果，再重启原 Proxy：`python proxy_app.py`。
2. 默认 `PROXY_AUTO_RESPONSE=1`；可通过 `/proxy/health` 的 `auto_response` 字段核实。
3. 日志中 `source=automatic` 与 `source=agent` 分别标记主动动作和 Agent 请求；两者均关联 request_id/episode。
4. 用新的 episode 复测 early_fire，然后跑九场动态测试，记录代码版本、开关及真实配置。

代码修改不会更新已运行的 Python 进程，旧结果也不能视为此版本的成绩。
