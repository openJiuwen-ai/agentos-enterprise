---
name: agentos-design
description: Use when a user requests an AgentOS Enterprise technical design, architecture proposal, design spec, or revision of an existing engineering proposal.
---

# AgentOS 设计

先明确任务是设计、实现还是两者。普通方案问答在对话中回答；工程变更按复杂度和评审需要维护设计。已授权且范围清楚时直接推进，仅补问会改变方案的缺失信息，不重复请求批准。

## 输入与查证

读取根和相关模块 AGENTS，以及 [依赖边界](../../rules/dependency-boundaries.md)。查清当前代码、配置属主、安装/启动顺序、失败恢复及已有测试；涉及子仓时记录版本和边界，不自动初始化或更新子模块。

搜索 [工程索引](../../../docs/INDEX.md)；已有同主题方案原位更新。新文档按 [工程文档约定](../../../docs/engineering.md) 取下一个 D 编号，复制 [design 模板](../../templates/design.md) 到 `docs/design/proposals/DNN-<slug>.md`，状态 proposal。spec 描述当前有效契约，feature 记录实施决策；提案尚未实现时不更新 spec 为已生效，也不提前创建“实施完成”记录。

## 输出形状

design 按 [工程文档约定](../../../docs/engineering.md) 的八段结构组织，保留标题与顺序，篇幅按复杂度控制；不适用项说明原因，已有结论通过链接复用。图示按交互、状态或部署关系选择，标识与正文一致，不限定语言、格式或文件类型。关键事实可附必要的代码或契约引用，便于复核；不复制无关实现。

方案分析与选择先列适用的业界参考，再说明候选取舍；无合适参考时可省略参考小节。总体设计先用通俗思路或例子说明方案，再列原则；详细设计展开流程、职责和接口，不重复产品类比或选型论证。改动清单只列实际修改的组件及内部模块行为，测试、联调和发布工作不混入其中。具体标题与内容边界以工程文档约定为准，不另维护一套模板。

spec 维护当前完整有效契约，feature 维护实际实施、偏差、验证和遗留，不套 design 的八段式，也不重复抄写方案。提案里的拟议契约不能提前写成现行 spec。

涉及 etcd key 时遵循 [key 约定](../../rules/etcd-keys.md)，说明路径段、数据属主与存量兼容，不从个别既有 key 推断全仓统一层级。

没有真实确认时保持 proposal，明确未决项。已有明确确认才移到 active 并记录确认范围；关闭/完成后 archive，ID/created 不变。不因编写设计自动开始实现、提交或发布。

## 收尾

```bash
python3 .agents/scripts/manage_docs.py
python3 .agents/scripts/manage_docs.py --check
git diff --check
```

交付设计链接、关键取舍、待确认项和验收前提。工具只校验元数据和索引，不能作为正文准确、审批完成或部署通过的证据。
