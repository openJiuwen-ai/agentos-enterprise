# AI 工程导航

根 [AGENTS.md](../AGENTS.md) 是统一入口。这里维护通用、可版本化的项目规则与流程；具体编程工具的配置由使用者在本地维护，个人设置和过程文件不入库。

| 按任务读取 | 内容 |
|---|---|
| [依赖与边界](rules/dependency-boundaries.md) | 子模块、源码与交付制品的责任边界 |
| [代码与错误](rules/code-and-errors.md) | Shell/Python、失败、清理和日志 |
| [密码与后量子迁移](rules/security.md) | 密码库、TLS、密钥、遗留算法与迁移约束 |
| [测试](rules/testing.md) | 隔离、回归层次、证据与现有入口限制 |
| [文档](rules/documentation.md) | 当前事实、契约、设计与用户操作的维护位置 |
| [Git](rules/git-workflow.md) | 改动保护、版本更新和提交授权 |
| [设计流程](skills/agentos-design/SKILL.md) | 创建或修改技术方案 |
| [开发流程](skills/agentos-dev/SKILL.md) | 功能、修复、重构与测试 |
| [检视流程](skills/agentos-review/SKILL.md) | 代码与集成影响审查 |

工程记录入口：[约定](../docs/engineering.md) / [索引](../docs/INDEX.md)。

```bash
python3 .agents/scripts/manage_docs.py          # 校验并生成索引，不改正文
python3 .agents/scripts/manage_docs.py --check  # 只读检查，错误或索引过期返回非零
python3 -m unittest discover -s .agents/tests -v
```

工具仅依赖 Python 3.11+ 标准库，不安装 hook、不提交 Git、不启动服务。当前未接入 CI；需在任务收尾主动运行。
