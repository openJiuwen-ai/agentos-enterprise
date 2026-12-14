# AI 工程导航

根 [AGENTS.md](../AGENTS.md) 是统一入口。这里维护通用、可版本化的项目规则与流程；具体编程工具的配置由使用者在本地维护，个人设置和过程文件不入库。

| 按任务读取 | 内容 |
|---|---|
| [依赖与边界](rules/dependency-boundaries.md) | 子模块、源码与交付制品的责任边界 |
| [代码与错误](rules/code-and-errors.md) | Shell/Python、失败、清理和日志 |
| [etcd key](rules/etcd-keys.md) | 路径段含义、新增组件数据命名与存量兼容 |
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

工具仅依赖 Python 3.11+ 标准库，不安装 hook、不提交 Git、不启动服务。当前未接入 CI；修改 design/specs/features 时同步索引并执行只读检查，修改工具本身时运行其测试。其他变更按实际影响选择检查。

## 团队规范与本地偏好

团队规范维护可验证的工程约束、公共契约与评审流程；新增规则应说明适用范围和依据，经仓库评审后维护。单次任务的禁改范围、跳过验证等要求只约束该任务，不写成永久规则；可复现的入口限制另行记录并随实现更新。

个人工具配置、机器路径、文档归档位置与写作排版偏好在本地维护。design 采用团队约定的八段结构，spec/feature 按各自职责组织，具体见 [工程文档约定](../docs/engineering.md)；图示语言、换行和源码引用的个人偏好不作为团队贡献的验收条件。本地约定不作为跳过仓库安全、兼容或验证要求的依据。
