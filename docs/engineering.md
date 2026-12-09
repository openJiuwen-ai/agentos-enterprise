# 工程文档约定

工程记录统一放在 `docs/design/`、`docs/specs/` 和 `docs/features/`；用户文档继续归 `docs/zh/` 与 `docs/en/`。不复制子仓规范或个人文档归档目录。

| 类型 | 记录什么 | 目录与状态 |
|---|---|---|
| design | 开发前的问题、取舍、方案、验收与真实确认 | `design/proposals/` proposal → `design/active/` active → `design/archive/` archived |
| spec | 当前有效契约、不变量、字段语义与兼容边界 | `specs/` current / deprecated |
| feature | 实施决策、设计偏差、拒绝的方案、验证与遗留；修复也使用该类型 | `features/` implemented / partial |

模块地图、稳定本地约束归相应 AGENTS.md。feature 不复制接口全文；spec 不堆执行日志；design 不把提案冒充实现。普通明确修复可直接开发，不为补齐目录制造设计文档。

## 身份、元数据和关联

使用 `DNN-<slug>.md`、`SNN-<slug>.md`、`FNN-<slug>.md`，各类型全库唯一递增编号，至少两位；不填空号、不重排旧编号。slug 为小写英文与连字符，跨主题引用使用 Markdown 相对链接和完整 ID。

文件以 `---` 包围元数据。工具支持 **YAML 子集：每行 key: JSON 值**；字符串双引号，列表单行 JSON。这样仅用 Python 标准库即可校验，不支持 YAML 多行值、别名和任意附加字段。

```yaml
---
id: "F01"
type: "feature"
title: "AI 工程基础设施"
status: "implemented"
created: "2026-12-09"
updated: "2026-12-09"
designs: []
---
```

所有字段必填。created 为首次建档日期，后续只更新 updated；创建者与修改历史由 Git 保留，不把个人邮箱或机器路径复制进公共模板。designs 引用已存在的 D ID；没有独立设计时填 []，在正文说明直接开发依据，不补造确认记录。`implemented` 仅表示该记录所列实现已落地，不代表合并、上线或产品验收。

## 维护与生命周期

1. 创建前搜索 [INDEX.md](INDEX.md) 和相关主题；同一能力原位更新，新增方案明确其取代范围并链接旧方案。
2. design 经实际确认后才移到 active 并改状态；完成或关闭后移到 archive，ID 和 created 保持不变。正文分别记录确认结论、日期与范围，不用目录移动伪造审批。
3. 实施完成后同步受影响的现行 spec 和 feature；feature 链接相关设计、spec、真实验证及遗留。同一连贯变更不按提交或日期拆多份记录。
4. 新建、移动、修改或删除记录后运行：

   ```bash
   python3 .agents/scripts/manage_docs.py
   python3 .agents/scripts/manage_docs.py --check
   ```

工具先完整校验再原子替换索引；校验错误不刷新索引。它检查身份、元数据、日期、目录/状态、设计关联；不验证正文真实性、审批或测试通过。仅 `INDEX.md` 为生成文件，不手工编辑。工具不更新正文日期、不自动迁移文件、不运行 Git。

## 写作与模板

按阶段复制 [design 模板](../.agents/templates/design.md)、[spec 模板](../.agents/templates/spec.md) 或 [feature 模板](../.agents/templates/feature.md) 到对应目录，替换元数据和占位内容。模板不进入正式索引。当前已维护的契约见 [S01](specs/S01-engineering-documents.md)。

技术设计与设计 spec 采用八段：需求背景、当前现状、设计原则、方案选型、目标方案、DFx 设计、验收用例、改动清单。现状/目标用 Mermaid 时序图，参与方英文、消息中文，括注换到 `<br/>` 后；部署视图需要时作为 SVG 附件。只描述本次增量和必要背景，图后说明机制和字段影响；每组件改动清单从 1 编号。feature 保持决策日志结构，不机械套八段。

设计正文不默认堆源码定位；spec 的文档协议、路径和命令作为本能力的接口可直接写明。只对实际影响的已有资料做同步，缺证据标为待核实。安全内容遵循 [SECURITY.md](../SECURITY.md)。
