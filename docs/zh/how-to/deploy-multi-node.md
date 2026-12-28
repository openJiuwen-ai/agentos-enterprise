# 如何部署多机 AgentOS 集群

本指南以双机 HA 为例，说明多机部署与单机的差异：拓扑规划、节点角色与逐节点执行顺序。单机部署见[快速开始](../tutorial/01-quick-start.md)。

## 拓扑规划

| 角色 | 数量建议 | 说明 |
|------|----------|------|
| etcd 节点 | 3（奇数，保证 raft 共识） | 在 `etcd_nodes` 声明；应用 `up` 前先在对应角色节点执行 `init` 启动 etcd / Redis |
| master 节点 | 2（主备） | 在 `master_nodes` 声明；持有 ingress VIP 的 master 启动 Gateway 和 Registry |
| worker 节点 | 按需 | 在 `cluster_nodes` 中但不在 `master_nodes` 中；启动本机 Gateway，不启动 Registry |
| ingress VIP | 1 | 统一外部入口，需预先绑定到 master 网卡 |

jiuwenbox 和工作空间后端按节点部署；ADX 根据 master_nodes 装配控制面与节点运行时，不能把各节点视为完全相同角色。VIP 绑定和故障切换由外部网络/运维机制负责，本脚本不提供 VIP 选举。

## 第 1 步：各节点准备环境

在**每个节点**上执行：

```bash
# 安装系统依赖（同单机）
bash deploy/install_deps.sh
```

ADX 生命周期与工具执行无需分发 SSH 密钥。仅当所用业务组件另行提供 SSH 入口时，按其说明配置，并将私钥限定分发给需要它的节点。

## 第 2 步：绑定 ingress VIP

在 master 节点的网卡上绑定专用 VIP（示例）：

```bash
ip addr add 192.168.100.200/24 dev eth0
```

持有 VIP 的 master 启动 Gateway 和 Registry。备 master 不启动 Registry；没有 worker 时，备 master 也不启动 Gateway（`status` 显示 `n/a` 属正常待命）。有 worker 时，备 master 和 worker 一样启动本机 Gateway，负责本机工作空间的定时任务。

## 第 3 步：配置 config.yaml

所有节点使用同一份 `deploy/config.yaml`（双机 HA 示例）：

```yaml
cluster:
  etcd_nodes:            # 此处按 2 机示例；生产建议 3 节点
    - "192.168.100.1"
    - "192.168.100.2"
  master_nodes:
    - "192.168.100.1"    # 当前持有 VIP
    - "192.168.100.2"    # 备用 Master
  cluster_nodes:
    - "192.168.100.1"
    - "192.168.100.2"
  ingress_virtual_ip: "192.168.100.200"
```

地址字段必须是节点间可达的真实 IP，默认 AFS 还要求完整非空 cluster_nodes，不能填 `127.0.0.1` / `0.0.0.0`。

### 含 worker 的集群如何调度定时任务

当 `cluster_nodes` 中有非 master 节点时，所有节点必须使用同一份完整名单、同一组 etcd 和支持按工作空间调度且不要求聊天验票的 Gateway 包（agent-gateway #603）。**每个工作空间所在节点都必须运行一个 Gateway**。上面的纯主备示例只有一个活动 Gateway，不启用归属过滤。

启动脚本为各 Gateway 设置 `AGENTOS_WORKSPACE_AFFINITY=true` 和本机 `AGENTOS_NODE_IP`。这些部署变量不从 `.env` 或 `.env.custom` 继承，与 ADX 的 `AGENTOS_WORKSPACE_AFFINITY_ENABLED` 无关。无用户归属、工作空间未就绪或归属查询失败时不派发；全局 `proactive.tick` 也不自动运行。

Workspace API 必须开启且可通过 `127.0.0.1` 访问。使用 autofs-nfs 时，`WORKSPACE_STORAGE_ENABLED` 和 `WORKSPACE_SERVICE_ENABLED` 都须为 `auto` 或 `yes`，只启用挂载不能满足定时任务调度要求。监听地址取 `AFS_WORKSPACE_API_LISTEN`（AFS）或 `WORKSPACE_API_LISTEN`（autofs-nfs），非空环境变量优先于存储配置文件，默认 `127.0.0.1:18889`。安装和启动时请使用一致的配置。AFS mTLS 模式复用客户端证书。

升级和回退时先协调停止所有 Gateway，再统一更新并启动，避免新旧调度策略并存。验证时在 worker 所属用户下创建一条定时任务，按同一轮请求 ID 核对 master 派发 0 次、worker 派发 1 次。归属过滤不保证故障或迁移时严格只执行一次。

## 第 4 步：逐节点安装与启动

在**每个节点**上执行（建议先 master 后 agent；多网卡加 `--ip`）：

```bash
bash deploy/agentos.sh install

# 对应角色节点先完成 init，etcd / Redis 就绪后再继续下一步
bash deploy/agentos.sh init

# 先 master 节点 up，再 agent 节点 up
bash deploy/agentos.sh up --ip 192.168.100.1   # 请替换为本机 IP；单网卡可省略 --ip
```

`up` 检查 etcd / Redis 可达性，不可达会提示先 init；它不会替代 init 启动这两个服务。

## 第 5 步：验证

各节点执行 `bash deploy/agentos.sh status`。含 worker 的集群中，所有节点的 `jiuwenswarm-gateway` 都应为 `running`。worker 和此时的备 master 默认使用 `ADX_NODE_IP` 作为 SSH 监听地址及第三方 WebProxy 通告地址。VIP 切换后，在受影响的 master 上重新执行 `down`、`up`，先拉起新的入口节点，再验证各节点的任务归属。

无证书时，WebChannel 默认在 19000 端口提供 HTTP/WS，WebProxy 默认监听其通告地址。启用证书时，WebChannel 和第三方 WebProxy 动态端口都只监听 `127.0.0.1`，请通过 Nginx 验证 HTTPS/WSS 和第三方页面跳转。

前端由独立管理面提供，默认不部署 5173 静态 Web。还需用 TUI 或管理面发起 Agent 请求验证实际执行。

## 拆除（逆序）

```bash
# 先 agent 节点、后 master 节点
bash deploy/agentos.sh down
bash deploy/agentos.sh deinit      # 对应 etcd / Redis 角色节点执行
bash deploy/agentos.sh uninstall   # 各节点执行；须与 install 同一 python3.11 环境
```

字段说明与各模块配置详见[部署指南](../../../deploy/README.zh.md)。
