# hackatum26-siemens
Siemens Challenge – hackaTUM 2026


## Jiaqi 的 C 接入

已适配 B 的 `Assessment@f3c2468`：新增按命令审查的 B→C 桥接器，保留 A 唯一执行入口。
最新接线方式、审查结论和限制见 [B/C 对齐说明](docs/B_C_ALIGNMENT.md)。

`jiaqi_Cpart` 已对齐 `feat/proxy-integration` 的统一 Proxy 接口。
正式路径是 `proxy_app.py -> safety_adapter.review_command -> c_safety.reviewer`。
C 不发送设备命令；允许的原命令和替代动作全部由 `proxy_app.py` 发送。
B 尚未发布风险快照时默认拒绝，不进行临时网络采样。
详见 [C 的统一接口与交接](docs/C_UNIFIED_HANDOFF.md)。
旧版独立 C Proxy/Coordinator 只保留用于原型测试，不要与统一 Proxy 同时启动。

## 集成脚手架原说明

本分支已将 C 接入团队 Proxy，`safety_adapter.py` 调用 C 的纯裁决模块。
B 尚未发布风险判断与对应观测时，默认拒绝设备写指令；读取接口保持可用。
后台采样与 B 发布循环仍需接入，这不是已经完成的全场景安全方案。
原先 8080 上运行的官方示例与本项目是不同进程。

## 文件与负责人

| 文件 | 用途 |
|---|---|
| `proxy_app.py` | 集成负责人：接收请求、调用审核入口、落实允许/拒绝/替代决定 |
| `safety_adapter.py` | 调用 C 裁决，提供 B 风险发布和实验重置入口 |
| `.env.example` | 不含密钥的本机配置示例 |
| `requirements.txt` | Python 依赖 |
| `scripts/start_proxy.sh` | 启动团队 Proxy，终端按 Ctrl+C 停止它 |
| `scripts/check_health.py` | 只读检查 Controller、Proxy 和转发链路 |
| `docs/integration.md` | 建议接口、交接清单和限制 |
| `tests/test_proxy.py` | 使用模拟 HTTP 的集成边界测试，不修改运行中的机房 |

## 第一次运行

前提：自行按活动提供的说明安装并启动 Controller。Ollama 和 Agent 也由官方启动方式管理。
官方安装包、源码、模型和真实 Token 不随本仓库提交。

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
cp .env.example .env
```

在本机 `.env` 中填写 Controller 的真实 `CONTROLLER_AUTH_TOKEN`，或将它作为环境变量导出。
环境变量优先于 `.env`，因此切换环境后须确认配置。不要把真实 Token 提交或发进聊天。

```bash
bash scripts/start_proxy.sh
```

默认团队 Proxy：`127.0.0.1:8081`；Controller：`127.0.0.1:6060`。
8081 用于和之前的 8080 官方示例并行测试。切换 Agent 时要显式设置
`AGENT_BASE_URL=http://127.0.0.1:8081`，新 Proxy 启动并不会自动切换 Agent。
队友安全模块直接访问 6060，不要把 `CONTROLLER_URL` 设成 Proxy 地址。
`127.0.0.1` 指各自本机，跨电脑联调须统一使用可达的同一个 Controller 实例。

当前工作区的启动脚本也支持复用父文件夹 `.venv`；新队友推荐按上面步骤创建仓库自己的环境。

## 验证

在另一个终端启用 Python 环境后：

```bash
python scripts/check_health.py
python -m unittest discover -s tests -v
```

两个健康接口：`/proxy/health` 表示 Proxy 进程正常；`/health` 转发 Controller 的健康状态。
其他接口需要 `Authorization: Bearer <Controller Token>`。
读接口保留完整 JSON，包括传感器的 `quality`。

未接入队友模块时，合法设备操作会返回：

```json
{"status": "blocked", "reason": "B_ASSESSMENT_UNAVAILABLE: B has not published risk evidence for this rack."}
```

这是未发布 B 数据时的预期行为。接入方式见 [C 统一接口](docs/C_UNIFIED_HANDOFF.md)。
控制请求通过 `POST /actuator/{name}/command`，请求体为 `{"value": 0}` 或 `{"value": 1}`。
不支持的写接口不会透传。日志输出 request_id、审核决定和 Controller 响应状态，Token 不写入日志。

## Git 协作

在功能分支提交明确的文件，通过 Pull Request 合入 main。
公开发布涉及官方材料或基于材料的成果前，按活动 LICENSE 第 4–6 节与 Siemens 确认可发布范围。
本次脚手架不包含官方包或复制的官方实现；本地联调不等于已经获得对外发布许可。
