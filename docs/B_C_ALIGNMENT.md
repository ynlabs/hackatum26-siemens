# C 跟随 main 的 B/C 对齐

基线：main `0e09bc6`，B 源于 Assessment `f3c2468`。
沿用 main 的 `a_continuous_observation/`、`b_risk/`、`c_safety_decision/` 结构。
没有恢复旧根目录 B 文件、旧 Proxy、自动警报写入线程、启动器或独立执行器。
B 算法与 main 一致；C 的桥接与命令级否决支持从 Jiaqi 既有实现迁移。

## A 应如何接入

```python
from c_safety_decision.safety_adapter import configure_b_assessment

# 同一进程，启动时一次性配置。episode 与频率来自实际 Controller。
bridge = configure_b_assessment(epoch=confirmed_episode_id,
                               controller_url=controller_url,
                               simulation_tick_hz=actual_tick_hz)

# A 后台采样后调用，输入完整原始 readings/quality/version 和 details。
bridge.publish_frame(raw_sensors, raw_actuators,
                     sensor_received_at=sensor_received_at,
                     actuator_received_at=actuator_received_at)

# A 的未来统一入口调用，返回 allow/block/replace，不会自行写设备。
result = bridge.review_command({"name": "rack5-gas_pump", "value": 1},
                               controller_url=controller_url, token=runtime_token)

# Controller 重置确认后、下一帧发布前；同名 epoch 也会清空 B/C。
bridge.reset(confirmed_new_episode_id)
```

模块级 `safety_adapter.review_command` 与 `reset_assessments` 也会调用上述配置的同一实例。
不要同时使用旧的 `publish_risk_assessment` 手动发布模式。
桥接器负责调用 B，A 无需重复创建和更新另一套 B 缓存。
B 的风险与趋势算法不由 C 重算。

## 裁决逻辑与保障

- 检查 B 的 run/rack/设备/操作值与当前请求一致，不接受错配的判断。
- B 命令级 `block` 或 TRUST_UNTRUSTED 必须拦截原命令。
  火情及温度/烟雾证据有效时，可独立审核警报、疏散灯替代；不重发被否决的同一命令。
- B 允许仍需通过 C：喷水必须有实际断电与低功率反馈，人员概率零不是无人证明，
  放气和锁门仍不放行。根本不把概率清零转换为物理安全证书。
- 官方 age_seconds 是模拟器 tick 差。给 B 原始数据，仅给 C 换算后的秒值；
  原始数据不被修改，重复 version 不更新任何证据寿命，版本倒退先清空并报错。
- 所有接收时间使用同一进程 monotonic；不能跨电脑直接比较单调时间戳。
- source_tick/world_tick 可选，仅在独立可靠时提供，不拿 version 冒充。
- 写完审计后复核 reset generation、快照修订和 B/C 证据截止时间。
  允许 HVAC 时还限制在 B 的邻柜空气证据有效期内。
- 对外仍返回 decision/reason/actions；执行侧负责只发送许可的原命令或替代动作。

## 当前限制

main 的 A 目录只有占位，当前没有 HTTP 代理或真实执行入口，不能直接启动完整系统。
本次没有补写另一套 A，也没有操作运行中的 Controller。

B 的内部 proposal_policy 也包含动作规则，现在采用 B/C 双重约束，可能偏保守；
需要共同做场景评测，不能仅凭“拦得多”认定比赛效果好。
C 2 秒新鲜度上限保持原样，B 的窗口随 tick 频率变化；最终取更保守条件。
桥接器串行化发布与审核，当前不承诺 2ms 或其他硬实时性能。
B 子模块生产环境使用同进程 monotonic；测试显式统一其时钟。

C 返回后到设备真正发送之间的过期/重置竞态、命令去重与 effective 反馈闭环，
仍需 A 的统一执行侧落实。审核 allow 不是设备已生效。

## 验证

```bash
python -B -m unittest discover -s tests -q
```

main 保留的 94 项测试加本次 14 项 B/C 对接测试，108 项全部通过，无跳过。
新增测试覆盖 B 否决、振荡、重复帧、版本回退、同名重置、命令绑定、年龄换算、
人员概率零、日志期间证据过期/重置、安全替代和新包的公共配置接口。
测试没有恢复已删除的 A Proxy；不宣称完成 A/B/C 端到端验证。
