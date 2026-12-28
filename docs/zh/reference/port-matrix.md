# 端口矩阵

## 1. 北向接口

| 组件 | systemd 单元 | 端口 | 绑定地址 | 协议 | 接口语义 |
|---|---|---|---|---|---|
| Gateway | jiuwenswarm-gateway | **19001** | 0.0.0.0（默认，可配置） | 以交付 Gateway 协议为准 | Gateway 客户端入口 |
| Gateway Web/WS | jiuwenswarm-gateway | **19000** | 启用证书时仅 `127.0.0.1`，无证书时默认 `0.0.0.0` | 启用证书时由 Nginx 通过 HTTPS/WSS 回源，无证书时使用 HTTP/WS | [Gateway WebChannel 配置](cluster-config.md) |
| JiuwenSwarm 静态 Web | jiuwenswarm-web | **5173** | 0.0.0.0 | HTTP | 仅显式 `up web` 调试时启动；AgentOS 默认不部署（前端由管理面提供） |
| 业务 SSH（按需） | 由业务组件决定 | **2223** | 由业务组件决定 | SSH | 部署配置提供 SSH_PORT 默认值；实际入口与启用状态以交付组件为准 |
| A2X 注册中心 | agent-gateway 模块 | **4003** | 入口 VIP | HTTP 或 HTTPS（mTLS） | agent-registry |
| ADX 数据面 Ingress | agentos-adx-ingress | **8080** | 沙箱网桥ip | HTTP | 沙箱侧入口 |
| ADX 数据面 Ingress（本机） | agentos-adx-ingress | **8080** | 127.0.0.1 | HTTP | 本机全路由入口 |
| Workspace API | agentos-afs-node / agentos-workspace | **18889** | 127.0.0.1 | AFS 配置证书时使用 HTTPS（mTLS），未配置证书或使用 autofs-nfs 时使用 HTTP | 工作区管理 API |
| 三方 Agent `web_proxy`（预留） | jiuwenswarm-gateway | **19101–19200** | 启用证书时仅 `127.0.0.1`，无证书时按 `listen_host` 监听 | 启用证书时由 Nginx 通过 HTTPS/WSS 回源，无证书时使用 HTTP/WS | 注册中心分配动态端口，请勿占用 |
| JiuwenSwarm A2A 服务 | jiuwenswarm-gateway | **19100** | 127.0.0.1 | HTTP | A2A 协议服务（默认关闭；固定避让口） |
| a2x-registry（独立运行） | — | **8000** | 0.0.0.0 | HTTP/REST | 独立运行默认口；AgentOS 集成部署固定为 4003 |

## 2. 平台内部接口

| 接口 | 所属进程 | 端口 | 绑定地址 | 语义 |
|---|---|---|---|---|
| Coordinator API | adx-coordinator | **19500** | 节点ip | 集群控制面|
| Node API | adxlet | **19501** | 节点ip | 节点控制面 |
| Node Relay | adxlet | **19502** | 节点ip | 数据面业务流量代理 |
| Runtime Control | adxlet | **19503** | 沙箱网桥ip(runsc)/节点ip | 沙箱内 Execd 回连的控制接口 |
| APIServer 控制面 | adx-apiserver | **8888** | 127.0.0.1 | 管理面控制 API（仅绑定回环，Ingress 管理面路由的上游） |
| Ingress Health | adx-apiserver | **18080** | 127.0.0.1 | 数据面 ingress 健康检查/指标 |
| Relay Health | adxlet | **18443** | 127.0.0.1 | Relay 健康检查 |
| Coordinator Metrics | adx-coordinator | **19090** | 127.0.0.1 | Prometheus 指标（含集群/调度状态） |
| Node Metrics | adxlet | **19091** | 127.0.0.1 | Prometheus 指标（`adx_node_accepting_allocations` 等就绪判据） |
| APIServer Metrics | adx-apiserver | **19093** | 127.0.0.1 | Prometheus 指标 |
| Sandboxd HTTP | sandboxd | **23199** | 127.0.0.1 | 沙箱守护进程管理 API |
| Sandboxd DNS | sandboxd | **53** | 沙箱网桥ip | 沙箱内 DNS 解析（UDP + TCP） |
| Workspace 内部 API | workspace_service | **18890** | 0.0.0.0 | 集群节点间内部口 |
| Ingress TLS | adx-apiserver | **8443** | — | 配置证书后启用 |
| 浏览器运行时 MCP | jiuwenswarm | **8940** | 127.0.0.1 | 浏览器通道按需启用的本地 MCP 口 |
| 桌面控制桥 | jiuwenswarm | **18766** | — | 桌面通道按需启用的控制桥 |

## 3. 存储与基础设施

| 组件 | 端口 | 绑定 | 说明 |
|---|---|---|---|
| etcd client | **32379** | 节点ip+127.0.0.1（两种形态均双绑） | 集群元数据 |
| etcd peer | **32380** | 单机 127.0.0.1 / 多节点 节点ip | raft 节点间通信（仅成员间，无本机调用方） |
| Redis | **6379** | 单机 127.0.0.1 / 多节点 节点ip+127.0.0.1 | ADX 协调缓存（访问需口令） |
| NFS/nfsd | **2049** | 0.0.0.0 | workspace 存储（NFS 后端数据面） |
| rpcbind | **111** | 0.0.0.0 | NFS 发现（TCP+UDP） |
| rpc.mountd | **20048** | 0.0.0.0 | NFS 挂载协商 |
| rpc.statd | 随机 | 0.0.0.0 | NFS 锁恢复（NLM，端口随机） |
| sshd | **22** | 0.0.0.0 | 容器内 SSH（容器自身管理通道） |
| Platform 认证服务 | **8088 / 8090** | 入口 VIP | Gateway 回查鉴权时，配置证书默认使用 8088（mTLS），未配置时使用 8090（HTTP）。可通过 `AGENTOS_AUTH_SERVICE_URL` 覆盖 |
| OTLP Collector | **4317 / 4318** | — | 链路追踪启用时的上报目标（gRPC / HTTP，gRPC 口自动映射为同地址 HTTP 口） |
| AFS 存储后端 | **7400 / 7401 / 7500 / 7501** | gRPC 节点ip / REST 127.0.0.1 | meta / node 的 gRPC / REST 口；选用 AFS 后端时启用 |
| conch 服务 | **4063** | — | conch 工具沙箱后端 |

## 4. Unix Socket 面

| Socket 路径 | 所属 | 用途 |
|---|---|---|
| `/run/jiuwenbox/jiuwenbox.sock` | jiuwenbox | jiuwenbox 守护进程 API |
| `/run/agentos-sandboxd/sandboxd.sock` | sandboxd | 沙箱管理通道 |
| `/opt/adx/run/control/supervisor.sock` | adxctl(coordinator) | 进程监督控制 |
| `/opt/adx/run/node/supervisor.sock` | adxctl(node) | 进程监督控制 |
| `/opt/adx/run/ingress/supervisor.sock` | adxctl(ingress) | 进程监督控制 |
| `/opt/adx/run/node/route.sock` | adxlet | 节点内部路由 |
| `/opt/adx/run/node/adxlet-admin.sock` | adxlet | adxlet 管理接口 |
| `/root/.jiuwenbox/workspace/*/control.sock` | jiuwenbox | 每工作区控制 socket（运行时按需创建） |

## 5. 沙箱 / 实例内网（宿主不可见）

| 接口 | 端口 | 说明 |
|---|---|---|
| Execd | **50090** | 每个沙箱内 `adx-execd` 监听（E2B 兼容头 `E2b-Sandbox-Port` 同值）；经沙箱网络命名空间访问 |
| AgentServer | **18092** | agent 实例内 AgentServer 默认监听（RL 训练 / 评测场景）；节点端口分配器的固定避让口 |
| Supervisor 地址池 | — | 默认池 `100.64.0.0/10`（网络段，非端口；沙箱 supervisor 地址分配池，与本机路由冲突时按序回退其它默认池） |
