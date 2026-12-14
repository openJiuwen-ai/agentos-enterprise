# AgentOS Enterprise：AI 开发入口

本文件适用于各种 AI 编程工具。先遵循用户当次指令，再读取任务目录的补充规范；以下规则不扩大提交、部署或发布授权。

## 项目与边界

本仓负责组件集成、制品聚合、部署编排和平台级验证。Agent 业务、协议和运行时内部实现属于对应子仓。

| 工作 | 入口 | 补充规范 |
|---|---|---|
| 集群配置、安装、启停、迁移 | `deploy/` | [deploy/AGENTS.md](deploy/AGENTS.md) |
| daily/release 制品聚合 | `build/`、`images/` | [build/AGENTS.md](build/AGENTS.md) |
| 平台回归 | `tests/`、`ci/` | [tests/AGENTS.md](tests/AGENTS.md) |
| 密码、TLS、证书、密钥与后量子迁移 | 涉及上述配置的模块 | [密码使用规则](.agents/rules/security.md) |
| etcd key 命名、前缀查询与存量兼容 | 涉及 etcd 读写的模块 | [etcd key 约定](.agents/rules/etcd-keys.md) |
| 用户文档 | `docs/zh/`、`docs/en/` | [docs/AGENTS.md](docs/AGENTS.md) |
| 设计、契约、开发决策 | `docs/design/`、`docs/specs/`、`docs/features/` | [工程文档约定](docs/engineering.md) |
| Agent、网关、ADX、协议、内核、Conch | 对应 submodule | 先读取该子仓自己的规范和测试 |

当前集成运行时是 ADX；gateway 是独立组件。发布包使用 `build/build-v2.sh` 构建。组件路径与来源以 `.gitmodules` 为准，精确源码基线以主仓 gitlink 为准；OBS 制品还须核对 Buildinfo，不能仅凭子模块 commit 声称制品一致。

## 开工顺序

1. 查看 `git status --short`、分支、相关代码及相邻测试，保护已有改动。子模块默认保持主仓记录，不自动更新或切换版本。
2. 按任务读取相关 [规则](.agents/README.md)。代码开发使用 [agentos-dev](.agents/skills/agentos-dev/SKILL.md)；设计使用 [agentos-design](.agents/skills/agentos-design/SKILL.md)；检视使用 [agentos-review](.agents/skills/agentos-review/SKILL.md)。
3. 先写可观察的验收条件，再做最小范围修改。核对安装、启动、失败、恢复和升级影响；测试通过不能替代部署验收。
4. 同步受影响的契约、决策和双语用户文档。按变更复杂度与评审需要维护设计；局部修复无需单独方案，普通问答不自动生成工程记录。
5. 交付说明改动、真实验证、未执行项及风险。不自动 `git add/commit/push`、建 PR 或发布。

## 可用检查

在 Linux 或 WSL 中从仓根运行，测试 Python 使用独立环境；不为运行平台脚本的单测安装全部业务依赖。

```bash
python3 -m pip install pytest pyyaml   # 在开发虚拟环境内，按目标用例补齐依赖
python3 -m pytest tests/ut/test_deploy_hooks.py -q  # 示例：按实际影响选择
python3 .agents/scripts/manage_docs.py --check
python3 -m unittest discover -s .agents/tests -v
git diff --check
```

`ci/run_ci.sh` 的 Shell UT/ST 仍引用已退役的 v1 构建入口，且不收集 Python UT；CI 迁移由 CIE 负责，适用范围与限制见 [测试约定](tests/AGENTS.md)。

## 信息维护

`AGENTS.md` 维护入口和结构约束；spec 维护当前跨模块契约；feature 维护决策及证据；用户文档维护操作方式。代码与资料冲突时先核实实际实现，修正本任务涉及的既有资料，标明尚未实现的设计。机器路径、个人凭据和临时过程记录留在本地，安全贡献规则见 [SECURITY.md](SECURITY.md)。
