# 部署配置参考

AgentOS 的配置分两层：`deploy/config.yaml` 声明集群拓扑；各模块的运行参数由模块配置文件或环境变量传入。本文列出核心项；完整参数表见[部署指南](../../../deploy/README.zh.md)。

## 集群拓扑：deploy/config.yaml

`config.yaml` 随 `install` 持久化到 `~/.agentos/deploy/config.yaml`，角色推导（etcd 节点、master 节点、VIP 持有）由 `deploy/scripts/config.py` 解析。修改后通过对应生命周期命令重新渲染配置并启动；仅 systemctl restart 不保证配置重建。etcd/Redis 由 init 管理，应用由 up 管理，拓扑变化还需核对迁移与数据兼容。

| 字段 | 说明 |
|------|------|
| `etcd_nodes` | etcd 集群节点 IP 列表（单机 1 节点 / 多机 HA 3 节点，奇数保证 raft 共识）。必须为节点间互通的真实 IP——etcd 的 advertise 地址取自该字段 |
| `cluster_nodes` | 所有部署节点的具体 IPv4 名单；默认 AFS 后端必填、非空且不得重复，本机 IP 必须在名单中 |
| `master_nodes` | master 节点列表（单机 1 节点 / 多机 HA 2 节点）。持有 VIP 的 master 启动 Gateway 和 Registry；含 worker 时，备 master 和 worker 也启动本机 Gateway，不启动 Registry |
| `ingress_virtual_ip` | 入口角色判定及通告地址。Registry 绑定该地址，Gateway 的 Web 监听地址单独配置。单机填本机局域网 IP，多机填专用 VIP |
| `agent_memory.remote_url` | 可选共享 Agent Memory HTTP 服务地址（默认空=关闭；非回环地址必须使用 `https://`，禁止内嵌凭据/query/fragment）。配置后 `up` 自动同步 Swarm 模板与存量用户的 `memory.plugin.remote_url`，并把非回环 origin 加入 AgentServer 沙箱 `allowed_internal_origins` |

地址字段均须为可达的真实 IP。回环与通配地址不能作为节点清单或外部入口地址，默认 AFS 会拒绝无效节点地址；Gateway 监听地址由下表单独配置。

单机示例：

```yaml
cluster:
  etcd_nodes:
    - "192.168.100.1"
  master_nodes:
    - "192.168.100.1"
  cluster_nodes:
    - "192.168.100.1"
  ingress_virtual_ip: "192.168.100.1"
```

在每个节点的 `deploy/config.yaml` 中，`agentos_user.uid` 和 `agentos_user.gid` 仅用于安装时创建缺失的 `agentos` 账号。UID 默认为 2000，GID 默认与 UID 相同。编号冲突会导致安装失败。

已有账号保留原 UID 和 GID。若缺少 `agentos` 组，安装脚本会用账号当前的主 GID 补建该组。若该组已存在但不是账号的主组，安装会失败。请执行 `usermod -g agentos agentos` 后重试。跨节点共享工作区前，请确认各节点的实际 UID 和 GID 一致。运行时账号缺失会报错。

## 模块配置文件一览

| 模块 | 配置方式 | 关键项 |
|------|----------|--------|
| afs | `deploy/afs/afs.conf` | [新建工作区初始化](#afs-工作区初始化) |
| jiuwenbox | `deploy/jiuwenbox/default-policy.yaml` | policy 模板（`__JIUWENSWARM_EXTENSIONS_DIR__` 启动时自动替换） |
| agent-runtime | `.env.custom` + config.yaml | `PYTHON_VERSION`（默认 3.11）、下表工具参数；tracing 使用 config.yaml 顶层 `trace_otlp_endpoints`，详见 [ADX 运行时部署](../../../deploy/agent-runtime/README.adx.zh.md) |
| etcd | 环境变量 | `YR_ETCD_CLIENT_PORT`（默认 32379） |
| agent-gateway | 环境变量 | `A2X_REGISTRY_PORT`（默认 4003）、`A2X_REGISTRY_TLS_*`（三者齐全开启 mTLS） |
| agent-memory（可选） | `/etc/agentos/agent-memory/config.yaml` + 环境变量 | 通过 `AGENTOS_MODULES` 显式加入（置于 `jiuwenswarm` 之前）；默认 `127.0.0.1:8137`（前接 TLS 反代）、`AGENT_MEMORY_AUTH_MODE=required`，密钥经 `/etc/agentos/agent-memory/env`（0600）注入；KV/授权/委托/审计默认 SQLite 落盘，0.2.0 单机 `key_store` 与全文索引为内存态（重启后需重签用户 key） |
| jiuwenswarm | `deploy/jiuwenswarm/.env.custom` | 见下表 |

## AFS 工作区初始化

新包的 `deploy/afs/afs.conf` 默认开启本地初始化。非空同名环境变量优先。

```bash
AFS_WORKSPACE_INIT_ENABLED="yes"
```

部署脚本在各节点的 `node.toml` 中写入 `[ownerfs_workspace_init]` 和 `enabled = true`。开关设为 `no` 或旧配置缺少开关时，省略整个配置段，AFS 默认关闭。

仅新建工作区时，归属节点从本机 `/root/.jiuwenswarm/` 读取以下内容，写入工作区的 `.jiuwenswarm/`。

- 将 `config/agentos-user-template.yaml` 和 `config/agentos-user-template.env` 分别复制为 `config/config.yaml` 和 `config/.env`。
- 递归复制 `agent/workspace/`，包含隐藏文件。请确认其中的内容适合分发给所有用户。
- 创建空的 `agent/sessions/`、`agent/.checkpoint/`、`agent/.logs/`、`.agent_teams/agent_groups/built_in/` 和 `.agent_teams/agent_groups/local/`。其他内容不复制。

各候选归属节点须准备好两份用户模板和 `agent/workspace/`。缺少任一项，或复制范围内含符号链接或特殊文件时，创建失败，修复后可重试。使用 `AFS_CREATE_MODE=fuse` 时，部署脚本通过 util-linux 的 `setpriv` 以目标 UID/GID 创建工作区。

重新安装会用新包的 `afs.conf` 替换旧配置。分阶段升级时先在新包的 `deploy/afs/afs.conf` 中设为 `no`。所有节点升级并准备好模板后，在 `~/.agentos/deploy/afs/afs.conf` 中开启并重启。回退旧二进制前先关闭并重新生成配置。

## jiuwenswarm 关键配置（.env.custom）

| 变量 | 说明 |
|------|------|
| `MODEL_PROVIDER` / `MODEL_NAME` / `API_BASE` / `API_KEY` | 大模型接口配置（`API_KEY` 请替换为你的密钥） |
| `EMBED_MODEL` / `EMBED_API_BASE` / `EMBED_API_KEY` | 向量模型接口配置 |
| `GATEWAY_HOST` / `GATEWAY_PORT` | Gateway TUI/ACP 监听地址 / 端口；无已安装值和显式覆盖时为 `0.0.0.0:19001` |
| `WEB_HOST` / `WEB_PORT` | 无证书时，HTTP/WS 监听 `WEB_HOST:WEB_PORT`，默认 `0.0.0.0:19000`。启用证书后，部署保留 `WEB_HOST` 原值，HTTPS/WSS 仅监听 `127.0.0.1:WEB_PORT` |
| `WEB_STATIC_HOST` / `WEB_STATIC_PORT` | 可选静态 Web 的监听配置，默认端口 5173；仅显式执行 Swarm `deploy.sh up web` 时启动 |
| `ETCD_ENDPOINTS` | Cron etcd 地址，留空时自动从 `config.yaml` 拼接 |
| `TOOL_SANDBOX_ENABLE` / `TOOL_SANDBOX_EXECUTOR` | 工具开关及运行时，默认 `true`、`runsc`；历史 `docker` 映射为 runsc |
| `TOOL_SANDBOX_IMAGE` | 部署默认工具镜像，由 `agentos.sh up` 准备，见下文 |
| `TOOL_SANDBOX_CPU` / `TOOL_SANDBOX_MEMORY` / `TOOL_SANDBOX_IDLE_TIMEOUT` | 工具 CPU（毫核）、内存（MiB）及空闲超时（秒） |
| `TOOL_SANDBOX_USER` / `TOOL_SANDBOX_GROUP` | 工具执行身份 |
| `AGENTOS_AGENT_NETWORK_PROFILE` / `TOOL_SANDBOX_NETWORK_PROFILE` | AgentServer 与工具分别选择 N0/N1/N2 网络档位，实际支持范围取决于运行时 |
| `AGENTOS_ALLOWED_INTERNAL_ORIGINS` / `TOOL_SANDBOX_ALLOWED_ORIGINS` | 额外网络白名单，值为 JSON 数组 |

启用证书时，部署脚本向 Gateway 传入 `WEB_HOST=127.0.0.1`，并为已启用的第三方 Web 代理设置 `web_proxy.listen_host=127.0.0.1`，保留 `advertise_host` 原值。原 `AGENT_GATEWAY_WEB_PLAINTEXT_HOST` 设置不再生效。

证书模式下，外部用户通过 HTTPS/WSS 访问 Nginx。升级前请确认 Nginx 已配置到本机 `WEB_PORT` 和第三方动态端口的 TLS 回源，第三方页面跳转已改用 Nginx 入口。Gateway 和部署脚本须配套升级或回退。执行 `agentos.sh restart`（服务运行中）或 `agentos.sh up`（服务已停止）重新渲染配置。

其他部署输入优先使用非空 `.env.custom`，再使用已安装 `.env`，最后使用部署默认值。
节点地址、挂载、凭据路径及 Local rootfs 元数据由部署上下文推导。
prepare-env 使用这些输入准备镜像，并为新用户及历史 workspace 生成 ADX provider 配置。

注册中心监听端口与 Gateway 注册中心地址共用部署环境变量 `A2X_REGISTRY_PORT`（默认 4003）。
相关节点应使用相同值；修改后重启注册中心和 Gateway，使两者使用新的端口。

### 工具沙箱镜像由部署准备

`TOOL_SANDBOX_IMAGE` 选择部署默认工具镜像，默认值为
`swr.cn-southwest-2.myhuaweicloud.com/yuanrong-dev/tool-sandbox:latest`。
`agentos.sh up` 的 prepare-env 会：

1. 若固定离线 tar `/root/resources/MindAgent-image/<arch>/tool-sandbox_latest.tar` 存在，先 `docker load`；
2. 检查本地 Docker 镜像；
3. 本地缺失时始终执行 `docker pull`；
4. 导出为 Local rootfs 并登记给 sandboxd/runsc。

修改部署镜像后，先执行 `up` 准备镜像，再重建受影响的工具环境以应用变更。
其他显式选择的 Agent/用户镜像仍只使用本地已有内容，准备过程不执行 registry pull。

```bash
# 离线环境：有网机器导出 -> 传输 -> 目标主机导入
docker save -o tool-sandbox_latest.tar \
  swr.cn-southwest-2.myhuaweicloud.com/yuanrong-dev/tool-sandbox:latest
docker load -i tool-sandbox_latest.tar
```

## 可选业务 SSH

ADX 生命周期与工具执行无需 SSH 密钥。仅当所用业务组件另行提供 SSH 入口时，按该组件说明配置密钥、挂载与权限；生成密钥本身不会启用平台 SSH 入口。私钥仅分发给明确需要它的节点，`authorized_keys` 与其目录不能被 group/other 写入。

## 安装制品来源

`install` 从安装包根目录（`deploy/` 的同级目录）获取 wheel 与二进制资产，A4P 离线依赖位于 `wheels/a4p/`。ADX 使用同层 `adx-release.tar.gz`，可通过 `ADX_RELEASE_TARBALL=/other/path/adx-release.tar.gz bash deploy/agentos.sh install` 覆盖。
