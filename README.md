# hackatum26-siemens

Siemens Challenge – hackaTUM 2026

## 当前结构

| 路径 | 内容 |
|---|---|
| `a_continuous_observation/` | A 的空目录，等待队友提交持续观测代码 |
| `b_risk/` | Assessment 分支的 B 风险判断、提案审查与离线回放工具 |
| `c_safety_decision/` | C 的命令审核与安全规则 |
| `tests/` | B 独立测试、C 独立测试，以及队友提供的回放记录 |
| `docs/C_UNIFIED_HANDOFF.md` | A/B 接入 C 所需的接口约定 |
| `scripts/check_health.py` | 只读检查 Controller、Proxy 及转发链路；完整检查需服务启动后进行 |
| `requirements.txt`、`.env.example` | 依赖和配置模板 |

A 目录仅有 `.gitkeep`，等待队友提交。B 已归入 `b_risk/`，来源为
[Assessment 的 f3c2468](https://github.com/ynlabs/hackatum26-siemens/commit/f3c2468b3529e714244c1977ea2b6336aa4f4ed7)。
**B→C 命令审核已通过 `c_safety_decision/b_bridge.py` 对接；A 的采样与统一执行入口仍待完成。**
本次只导入 B 模块及相关测试，未导入该分支携带的旧 Proxy、C 副本或演示。

## B 从哪里开始看

`b_risk/b_assessment.py` 是入口：`observe_many()` 接收观测，`review_command()` 审查具体命令。
导入方式为 `from b_risk import BAssessment`。文件地图、回放命令和待对齐接口见
[B 交接说明](b_risk/README.md)。

## C 的主要文件

| 文件 | 作用 |
|---|---|
| `c_safety_decision/b_bridge.py` | 将 B 的具体命令审查与对应观测交给 C，统一时间单位 |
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

本次对齐后，108 项 B/C 测试全部通过，没有跳过项。
这不代表 A/B/C 端到端联调已完成。下一步接入 A 的后台采样与统一执行入口。新桥接器的接法、边界和验证见
[B/C 对齐说明](docs/B_C_ALIGNMENT.md)。
真实 Token 放本机 `.env` 或环境变量，不提交到 Git。
