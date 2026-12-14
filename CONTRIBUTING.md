# 贡献指南

感谢你对 AgentOS 的关注！本文说明参与贡献的方式与要求。

## 贡献流程

1. Fork 仓库并创建特性分支（如 `feat/my-feature`、`fix/my-bugfix`）。
2. 完成开发与自测（见下文"测试要求"）。
3. 提交 Pull Request 到主仓库，描述清楚背景、变更点与影响面。
4. 等待维护者评审，按评审意见迭代。

## 测试要求

- 使用 Linux/WSL 独立 Python 环境，按影响选择 `python3 -m pytest tests/ut/<目标用例>.py -q`；条件满足后运行 `python3 -m pytest tests/ut -q`。依赖与隔离要求见 [tests/AGENTS.md](tests/AGENTS.md)。
- `ci/run_ci.sh` 的 Shell UT/ST 仍引用已退役的 v1 构建入口，且不收集 Python 测试；CI 迁移由 CIE 负责，适用范围与限制见 [tests/AGENTS.md](tests/AGENTS.md)。
- 工程资料变更执行 `python3 .agents/scripts/manage_docs.py --check`；工具自身测试执行 `python3 -m unittest discover -s .agents/tests -v`。
- 涉及部署行为的变更，按风险在独立 openEuler / Ubuntu 环境验收正常、失败、重复、升级与恢复。PR 分别列实际命令、前提、结果及未执行项，不将 UT 替代真实部署。

## 代码规范

- Shell 脚本使用 `#!/usr/bin/env bash`，启用 `set -euo pipefail`（参考 `deploy/agentos.sh`）。
- 文件与目录命名使用 kebab-case（全小写，单词间中划线）。
- 新增部署组件遵循[模块钩子约定](docs/zh/how-to/add-deploy-module.md)：在适用后端分别核对并注册 `MODULES`（启动/停止）与 `INSTALL_MODULES`（安装/卸载）；按组件能力实现钩子，`status` 为可选只读探测。

## 文档要求

- **文档随 PR**：功能变更的 PR 必须同步更新相关文档（README、docs、脚本帮助文本）。
- **双语主从**：中文为权威源（`README.zh.md`、`docs/zh/`），英文跟随（`README.md`、`docs/en/`），两份参数一致、结构对称。
- docs 按 Diátaxis 四类归位：教程（tutorial，数字前缀编号）、操作指南（how-to）、参考（reference）、解释（explanation），一文件一主题；详见 [docs/README.zh.md](docs/README.zh.md)。
- AI 开发从 [AGENTS.md](AGENTS.md) 开始；工程方案、当前契约和实施决策遵循 [docs/engineering.md](docs/engineering.md)，更新后运行索引同步及只读检查。
- 安全漏洞通过 [SECURITY.md](SECURITY.md) 的私密渠道报告，公开 PR/Issue 不包含未披露细节。
- 临时文件（如 `.tmp`、`.bak`）、planning/progress、个人路径与凭据不得提交到仓库。

## 版本发布

本仓无独立 CHANGELOG.md，版本更新信息通过 GitCode [Release](https://gitcode.com/openJiuwen/agentos-enterprise/releases) 管理。
