---
name: agentos-design
description: Use when a user requests an AgentOS Enterprise technical design, architecture proposal, design spec, or revision of an existing engineering proposal.
---

# AgentOS 设计

先确认任务授权是设计、实现还是两者。用户只讨论方案时在对话中回答；明确要求生成设计才落盘。已授权且范围清楚时直接推进，仅补问会改变方案的缺失信息，不重复请求批准。

## 输入与查证

读取根和相关模块 AGENTS，以及 [依赖边界](../../rules/dependency-boundaries.md)。查清当前代码、配置属主、安装/启动顺序、失败恢复及已有测试；涉及子仓时记录版本和边界，不自动初始化或更新子模块。

搜索 [工程索引](../../../docs/INDEX.md)；已有同主题方案原位更新。新文档按 [工程文档约定](../../../docs/engineering.md) 取下一个 D 编号，复制 [design 模板](../../templates/design.md) 到 `docs/design/proposals/DNN-<slug>.md`，状态 proposal。spec 描述当前有效契约，feature 记录实施决策；提案尚未实现时不更新 spec 为已生效，也不提前创建“实施完成”记录。

## 输出形状

按模板八段组织：需求背景、现状、原则、选型、目标、DFx、验收、改动清单。现状与目标使用可对照的时序图，英文参与方、中文消息，括注在 `<br/>` 后换行。选择依据引用已陈述原则，目标只展示变化字段及兼容/恢复语义，DFx 落到具体机制，验收结果可判定。默认不堆源码定位。

没有真实确认时保持 proposal，明确未决项。已有明确确认才移到 active 并记录确认范围；关闭/完成后 archive，ID/created 不变。不因编写设计自动开始实现、提交或发布。

## 收尾

```bash
python3 .agents/scripts/manage_docs.py
python3 .agents/scripts/manage_docs.py --check
git diff --check
```

交付设计链接、关键取舍、待确认项和验收前提。工具只校验元数据和索引，不能作为正文准确、审批完成或部署通过的证据。
