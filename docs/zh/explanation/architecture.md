# 部署架构解析

本文解释当前 ADX 集成链路、制品来源及部署阶段边界。

## AgentOS 在 openJiuwen 体系中的位置

AgentOS Enterprise 负责平台装配、构建聚合与部署；组件内部业务分别维护在子仓。

| 组件 | 源码位置 | 当前职责 |
|---|---|---|
| ADX | `agent-runtime/agent-dx/` | 分布式执行，Coordinator、API/Ingress、节点 adxlet/Relay 与沙箱控制 |
| agent-gateway | `agent-gateway/` | 独立网关，渠道/协议接入、认证与 Agent 路由 |
| jiuwenswarm | `jiuwenswarm/` | AgentServer、智能体、Web/TUI 与应用部署资产 |
| agent-protocol | `agent-protocol/` | Agent 协议与 A2X registry |
| agent-core | `agent-core/` | Agent SDK 与内核能力 |
| Conch | `conch/` | 显式启用的可选工具沙箱后端；当前 Server 包不附带其运行时产物 |

源码路径和来源由 `.gitmodules` 描述，精确源码版本由主仓 gitlink 固定。OBS `last_successful_build` 是可移动制品入口，必须另查组件 Buildinfo 和包元数据，不能将主仓源码指针等同于实际交付制品的构建版本。

## 构建分发模型

当前 b050 线使用 `build/build-v2.sh` 聚合 Swarm、ADX、registry 等 archive，并按指定版本取得 Core 与独立 Gateway wheel，加入部署脚本、etcd、EROFS 等目标架构资产。它产出全平台 TUI 的 `AgentOS-Client.tgz`、`AgentOS-Server-<arch>.tgz` 和 `AgentOS-Buildinfo.tgz`。

必填版本输入见[构建指南](../how-to/build-package.md)，制品结构见 [v2 说明](../../../build/README-v2.zh.md)。

## 模块注册与阶段顺序

`agentos.sh` 同时处理全局预检、持久化、迁移和生命周期编排；组件逻辑主要通过 `deploy/<module>/module.sh` 钩子委托。

- 默认 AFS：up 使用 `etcd afs jiuwenbox agent-runtime redis agent-gateway jiuwenswarm` 的模块顺序，etcd/redis 从应用调度剔除；install 使用 `etcd jiuwenbox agent-runtime afs redis agent-gateway jiuwenswarm`。
- AFS 安装需要 ADX 先解包模板/二进制；启动则需要 AFS 先提供工作空间，再启动消费它的 ADX。因此 `INSTALL_MODULES` 与 `MODULES` 有意分开。
- `autofs-nfs` 必须显式选择，此时 workspace-storage 是有效后端；moosefs 只用于历史清理。
- down 逆 MODULES，uninstall 逆 INSTALL_MODULES；显式 AGENTOS_MODULES 同时覆盖两者，调用者负责阶段依赖。
- etcd/redis 模块仅参与 install/uninstall，其服务由 init/deinit 独立管理。Conch 默认不调度，显式启用时还须准备独立运行时产物。

扩展与钩子语义见[新增模块指南](../how-to/add-deploy-module.md)。

## 生命周期与失败语义

install 安装 wheel/二进制并持久化部署资产；init 启动 etcd/Redis 且保留数据；up 检查前置服务并启动应用。down 停应用、保留 etcd/Redis；deinit 按逆序停止 Redis/etcd、保留数据；删除数据是独立 clean 操作。

install/up 的钩子失败中止并报告；down/uninstall 继续其余拆除项，最终汇总失败。check/status 是只读检查，不代表业务已验收。严格证书模式在材料非法时拒绝启动，不自动降级；详细范围见[部署指南](../../../deploy/README.zh.md)。

## ingress VIP 与角色判定

ADX 控制面与节点角色由集群配置推导；gateway/registry/Web 的入口装配使用 VIP 持有关系。VIP 绑定、外部网络可达与切换由运维或外部机制负责，本脚本不提供 VIP 选举。

节点地址选择、监听和 advertise 地址有不同用途，不能用一个统一 fallback 描述；本机地址受 `--ip`、cluster_nodes 和路由/接口校验约束，默认 AFS 还要求完整 cluster_nodes。配置字段见[配置参考](../reference/cluster-config.md)。

## 部署配置持久化

install 从新解压目录将 deploy 持久化到 `~/.agentos/deploy/`，供后续生命周期使用。修改持久化配置后需通过相应命令重新渲染，不是所有字段都能靠 systemctl restart 生效；重新 install 会重新同步部署资产，操作前须核对现有配置保存规则。

全局 tracing 输入统一为 `trace_otlp_endpoints`；ADX 使用 OTLP/HTTP 并映射 4317→4318，既有沙箱的生效条件见[命令参考](../reference/agentos-commands.md)。
