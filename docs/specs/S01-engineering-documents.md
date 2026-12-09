---
id: "S01"
type: "spec"
title: "工程文档身份与索引契约"
status: "current"
created: "2026-12-09"
updated: "2026-12-09"
designs: []
---

# 工程文档身份与索引契约

## 1. 需求背景

为新增的 design/spec/feature 文档提供稳定身份、相互关联和可检查索引，使开发、检视和后续修订可以找到有效资料。

## 2. 当前现状

变更前只有用户文档导航，工程方案、当前契约和实施决策没有统一管理入口。

```mermaid
sequenceDiagram
    participant Author
    participant UserDocs
    participant Reviewer
    Author->>UserDocs: 更新用户操作说明
    Reviewer->>UserDocs: 查找实现约束与决策
    Note over Reviewer: 断点1：缺少工程记录身份与关联检查
```

用户文档已有双语分类，本次保留；新增机制只覆盖工程记录。

## 3. 设计原则

身份不随目录移动或修订改变；事实正文由作者核实；索引完全由元数据生成。校验失败不改索引，只读检查不写文件。工具使用 Python 3.11+ 标准库。

## 4. 方案选型

| 方案 | 思路 | 结论 |
|---|---|---|
| 手工索引 | 作者同时维护记录和索引 | 放弃：容易违反 §3 的身份与索引一致性 |
| 元数据生成 | 先校验全部记录再生成相对链接 | 采用：符合 §3，可离线执行 |
| 通用 YAML/文档平台 | 增加解析依赖或外部服务 | 暂不采用：当前元数据无需复杂语法 |

## 5. 目标方案

```mermaid
sequenceDiagram
    participant Author
    participant ManagedDocs
    participant DocumentTool
    participant Reviewer
    Author->>ManagedDocs: 更新记录和元数据
    Author->>DocumentTool: 执行同步
    DocumentTool->>ManagedDocs: 校验身份、状态、日期和设计关联
    alt 所有校验通过
        DocumentTool->>ManagedDocs: 原子更新相对链接索引
    else 存在错误
        DocumentTool-->>Author: 返回非零与定位信息，保留旧索引
    end
    Reviewer->>DocumentTool: 执行只读检查
    DocumentTool-->>Reviewer: 返回元数据和索引一致性结果
```

**新增｜文档协议**：每个记录包含 id、type、title、status、created、updated、designs；具体值域和目录在[维护约定](../engineering.md)单一维护。每行 key: JSON 值是工具支持的 YAML 子集。设计关联必须存在，重复身份、非法日期或目录/状态冲突返回非零。

**新增｜命令接口**：`python3 .agents/scripts/manage_docs.py` 校验并生成 `docs/INDEX.md`；加 `--check` 时仅比较，不写入；`--root <仓根>` 供离线测试。文档正文、日期和设计确认不由工具改写；未维护其他自动索引。

**复用｜版本历史**：使用 Git 保留修订，不按日期复制同一主题。没有独立方案的日常变更 designs 填 []，正文说明直接开发依据。本契约由用户明确要求建立该能力后直接实施。

## 6. DFx 设计

索引替换在同目录原子完成，校验错误保留旧内容。文档/索引 symlink 与越界路径拒绝；元数据不执行代码、不读取凭据。重复 ID、错误关联及移动均可在临时目录验证。校验成功只证明元数据结构与索引一致，不证明正文、评审或产品行为正确。

## 7. 验收用例

| 场景 | 可判定结果 |
|---|---|
| 新增有效记录后同步 | 索引出现相对链接，--check 返回 0 |
| 重复 ID、非法日期、未知设计关联 | 返回非零，已有索引不变 |
| 索引过期执行 --check | 返回非零，文件不变 |
| 设计从 proposals 移到 active | ID/created 不变，修改 status 后索引指向新路径 |
| 文档是越界 symlink | 拒绝处理，外部文件不变 |

## 8. 改动清单

**DocumentTool**：

1. 新增元数据、身份、日期和设计关联校验。
2. 新增原子索引生成与只读一致性检查。

**EngineeringDocs**：

1. 新增 design/spec/feature 目录、模板、生命周期约定和稳定编号。

实施决策与证据见 [F01](../features/F01-ai-engineering-foundation.md)。范围外：CI 接入、自动审批、代码行为验证、子仓文档迁移。
