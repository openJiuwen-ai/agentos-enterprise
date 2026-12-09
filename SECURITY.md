# 安全策略 / Security Policy

## 漏洞报告 / Reporting a vulnerability

发现可利用漏洞、凭据泄漏或隔离绕过时，请通过 openJiuwen 社区联系邮箱 [contact@openjiuwen.com](mailto:contact@openjiuwen.com) 私密报告，并注明仓库为 `openJiuwen/agentos-enterprise`。该地址沿用社区参考仓库公开的联系渠道。

Report exploitable vulnerabilities, exposed credentials, or isolation bypasses privately to the openJiuwen community contact above, identifying this repository. Do not include undisclosed vulnerability details, credentials or working exploits in public Issues, PRs, logs, or generated AI documents.

私密报告请提供影响的发布版本与组件 Buildinfo、部署拓扑和架构、前置条件、脱敏复现步骤、实际与预期结果、影响范围及可选修复建议。凭据已经暴露时，应由部署负责人及时撤销或轮换，报告仅包含脱敏证据。

非敏感加固建议可提交到 [Issues](https://gitcode.com/openJiuwen/agentos-enterprise/issues)。修复、验证和披露安排由维护者与报告者协调；本文件不额外承诺响应 SLA、长期支持期限或披露日期。维护版本与修复交付范围以 [Release](https://gitcode.com/openJiuwen/agentos-enterprise/releases) 说明及维护者确认为准。

## 贡献安全约束

- 不提交密码、token、私钥、生产证书或带凭据 URL；示例使用占位值，日志、Buildinfo、测试报告和 AI 文档都要脱敏。`.gitignore` 不能替代内容检查。
- 外部参数作为数据传递；Python 调用优先使用参数列表，Shell 对路径和参数正确引用。修改现有命令拼装时检查注入、路径穿越和 symlink 影响。
- 保持证书严格模式的失败关闭语义，不以明文回退掩盖配置错误。测试应覆盖禁用、严格、材料错误和恢复路径。
- 清理、迁移、卸载和测试必须有明确目标，验证目录归属和数据保留语义；单测隔离 HOME、运行目录、systemd、网络与凭据，不能操作真实部署。
- 不因添加 AI 工具配置而预授权全部 Git、Shell 或网络操作；部署、删除数据、推送和发布继续遵循用户授权。
- 本仓处理平台装配边界问题；涉及子组件的漏洞同时标明子仓和精确版本，由相应维护者协调修复。制品来源、架构和校验失败时不得静默放行。
