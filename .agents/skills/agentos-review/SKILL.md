---
name: agentos-review
description: Use when reviewing AgentOS Enterprise working changes, commits, branches, or pull requests affecting platform integration, build, deployment, configuration or engineering documents.
---

# AgentOS 检视

检视默认只读，先固定基线/候选和未提交范围，再读根与相关目录 AGENTS、现行 spec、设计与实际 diff；未初始化子模块或缺制品版本时注明覆盖边界。未经用户要求不改待审文件、不提交、不部署。

## 沿行为审查

- 从真实入口追踪配置解析、持久化/渲染、钩子与消费服务，核对默认值、环境覆盖、角色和历史配置。文档与代码不一致时报告实际差异，不按历史方案要求代码回退。
- 分别检查 MODULES 与 INSTALL_MODULES、仅安装型模块、反向拆除和半失败恢复。组件源码指针与 OBS 制品版本分别核实。
- 安全关注凭据、证书严格模式、命令/路径输入、只读探测、清理归属和数据保留。执行检查前核实副作用；不为复查启动真实服务。
- etcd key 按 [路径段约定](../../rules/etcd-keys.md) 核对属主、前缀边界和存量兼容；不能将单个历史 key 的结构当作全仓既有规范。
- 对证据逐层判断：单测断言、受控子进程、部署装配、真实服务、升级与业务结果。历史 ci 入口或 mock UT 通过不能替代系统验收；缺部署证据时列出所需前提和重验场景，不宣称可以上线。
- 按影响核对用户双语文档、模块约束、当前 spec、Issue/PR 的实施证据，以及存在时的 feature 与工程索引。不要求普通变更新建三类工程文档，元数据校验不证明正文准确。

## 报告格式

先列按影响排序的问题：定位、触发条件、当前行为、实际后果和修复/回归方向。不要把纯风格偏好当故障。随后说明覆盖范围、实际运行检查、未验证项和结论边界；无问题也说明检视范围。

修复后只沿用仍有效的证据；候选、依赖或配置变化会使相关结果需要重验。不自动批准发布，不把文档标为已验收，不以“未发现问题”证明不存在风险。具体测试规则见 [tests/AGENTS.md](../../../tests/AGENTS.md)，文档维护见 [工程约定](../../../docs/engineering.md)。
