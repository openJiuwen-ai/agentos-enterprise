---
name: agentos-dev
description: Use when implementing or fixing AgentOS Enterprise build, deployment, configuration, platform tests, or engineering tooling.
---

# AgentOS 开发

本仓交付的是集成行为；明确用户可观察结果、实际输入/输出和安装/升级前提。遵循根与模块 AGENTS，不从编码授权推导部署、发布或 Git 写入授权。

## 从当前状态接入

1. 查看状态与候选范围，保护用户改动；读相关模块、渲染/调用入口、相邻测试和 [依赖边界](../../rules/dependency-boundaries.md)。子模块保持原状，跨仓修复分别报告版本。
2. 查 [工程索引](../../../docs/INDEX.md) 和现行 spec。已有确认设计则复用；明显局部修复直接实现，不补造方案。复杂或跨模块变更按评审需要使用 agentos-design；仅缺会改变实现的关键条件时提问。
3. 列验收场景：正常、失败、缺省、重复与恢复；按改动覆盖安装/启动顺序、配置持久化、迁移和证书边界。

## 实现与验证

按用户和仓库流程选择行为用例，再做最小实现，运行授权范围内的定向回归。测试入口与已知局限以 [tests/AGENTS.md](../../../tests/AGENTS.md) 为准；CI 入口迁移与 CIE 协同，构建相关变更仍按实际影响确定验证范围。

涉及 etcd 数据时读取 [key 约定](../../rules/etcd-keys.md)，区分新增组件命名与存量契约；路径命名调整不能替代兼容和数据迁移设计。

例如修改部署钩子，先检查用例隔离后执行 `python3 -m pytest tests/ut/test_deploy_hooks.py -q`；修改 ADX 渲染则沿具体字段找到对应 Python 用例和实际消费配置。mock 不能证明真实 systemd、挂载、TLS 或多节点成功。缺前提时记录未执行和所需环境，不绕过失败。

## 同步与交接

当前跨模块契约变化按最终实现更新所属 spec；结构约束变化更新局部 AGENTS。普通实施/修复在 Issue/PR 写清实际结果、决策、设计偏差、验证和遗留；需要跨 PR 汇总、复杂迁移或长期追踪时才依 [约定](../../../docs/engineering.md) 维护独立 feature，已有同主题记录优先原位更新，不复制 PR 全文。独立工程记录没有 design 时 designs 填 [] 并说明直接开发依据。用户行为或运维操作变化同步 docs/zh 与 docs/en。

修改 design/specs/features 时运行 `python3 .agents/scripts/manage_docs.py` 和 `--check`；其他文档按影响检查链接与内容。收尾运行 `git diff --check`。交接列候选范围、证据、未执行项与风险；实现、测试、检视、合并和部署分别报告，提交推送按用户明确授权执行。
