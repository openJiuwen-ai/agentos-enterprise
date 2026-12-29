# agentos 统一部署脚本

## 简介

Python Gateway + Supervisor AgentServer + gVisor（runsc）工具沙箱接线、发布包 SDK 安装及配置步骤，见 [ADX 部署接线](agent-runtime/README.adx.zh.md)。

本目录是 agentos 的统一部署入口，采用**可插拔架构**编排各组件的安装与部署。

当前已注册模块（按部署顺序）：

| 模块 | 说明 | 部署/安装内容 |
| --- | --- | --- |
| `jiuwenbox` | 沙箱服务 | 每台机器同构启动 jiuwenbox-server（随 jiuwenswarm whl 安装） |
| `etcd` | etcd 独立二进制安装 | 从发布包内置压缩包安装 etcd 3.5.24，校验 SHA256、ELF 架构及版本；无需安装元戎 wheel |
| `workspace-storage` | workspace 存储（autofs-nfs 兼容/回退后端，需显式选择） | NFS + autofs 共享挂载 + 每节点 agentos-workspace 服务（HTTP API / watchdog / autofs 缓存） |
| `afs` | workspace 存储（默认后端） | Agent DX AFS 集群（afs-meta + afs-node，systemd 托管；二进制随 `--with-afs` ADX release 分发） |
| `agent-runtime` | Agent 分布式运行时（具体选型: Agent DX 集群） | adxctl 安装/启停（systemd 托管；install 支持 adx-release 本地目录兜底） |
| `credsvault` | 凭证隔离代理 | `cvstore` + `cvproxyd`；使用 AgentOS Python（不创建 venv）、SG/etcd 后端、MITM CA 和节点身份；提供 bwrap/gVisor 的 80/443 透明捕获 |
| `agent-gateway` | A2X 注册中心 | a2x-registry 后端（sqlite 存储），优先 systemd 托管，抢占 ingress VIP 的节点启动 |
| `jiuwenswarm` | Python Gateway 与应用配置 | Gateway 代码来自独立 openjiuwen-agent-gateway wheel，随本模块 `--no-deps` 安装；静态 Web 默认不启动 |
| `skillscan` | 技能/包安全扫描 REST 服务 | `security_skill_scan`（由 `openjiuwen-security` 提供，systemd/nohup 双模式） |

## 目录结构

```
deploy/
├── agentos.sh                # agentos 部署总脚本（不含模块特有逻辑）
├── erofs.sh                  # EROFS 独立脚本（OBS/包内产物、加载）
├── etcd.sh                   # etcd 独立启停脚本（init/deinit 委托给它）
├── redis.sh                  # 外置 redis 独立启停脚本（init/deinit 委托给它）
├── check-ingress-master.sh   # ingress VIP 持有检查（agent-gateway systemd ExecStartPre）
├── config.yaml               # 集群拓扑配置（cluster_nodes/etcd_nodes/master_nodes/ingress_virtual_ip）
├── README.zh.md                 # 本文档
├── jiuwenbox/
│   ├── module.sh             # jiuwenbox 钩子
│   ├── jiuwenbox_deploy.sh   # up/down/restart
│   └── default-policy.yaml   # policy 模板（含 extensions 占位符）
├── etcd/
│   ├── module.sh             # etcd 独立二进制安装钩子
│   ├── install.py            # 校验与版本目录安装
│   └── artifacts.json        # ARM/x86 产物 URL、SHA256 和文件校验和
├── agent-runtime/
│   ├── module.sh             # agent-runtime 钩子函数
│   ├── agent_runtime_deploy.sh         # agent-runtime 部署脚本（Agent DX 安装/启停）
│   └── adx-release/          # （可选）ADX 发布包目录，install 兜底安装源
├── credsvault/
│   ├── module.sh             # CredVault 安装/启停/状态/卸载钩子
│   ├── configure.py          # 配置生成辅助（sandbox 网段、capture skip 合并）
│   └── README.zh.md          # CredVault 模块说明（包结构、服务、部署配置）
│   # systemd unit 模板随 CredVault release 包交付（config/systemd/*.service.tmpl）
├── afs/
│   ├── module.sh             # afs 钩子（up/down/install/uninstall/status；install 校验 release 包 with_afs 并补装二进制；migrate 为 no-op）
│   ├── afs_deploy.sh         # AFS 部署脚本（install/up/down/restart/uninstall/status/clean/user-init/user-delete）
│   └── afs.conf              # AFS 配置文件（端口/outlet 路径/迁移模式等）
│   # 无 units/、无 templates/、无 TLS 脚本副本：unit 由 afs_deploy.sh 内联生成，
│   # meta.toml/node.toml 单一来源是 ADX 包 etc/examples/afs/，证书模式读取 material.env
├── workspace-storage/
│   ├── module.sh             # workspace-storage 钩子（autofs-nfs 后端）
│   ├── deploy.sh             # agentos-workspace 服务部署（install/up/down/migrate）
│   └── workspace_storage.conf # workspace-storage 配置文件
├── redis/
│   └── module.sh             # redis 安装校验钩子（仅 install/uninstall；服务生命周期在 ../redis.sh）
├── agent-gateway/
│   └── module.sh             # agent-gateway 钩子（A2X 注册中心，systemd/nohup 双模式）
├── jiuwenswarm/
│   ├── module.sh             # jiuwenswarm 钩子函数
│   └── .env.custom           # jiuwenswarm 配置文件
├── skillscan/
│   └── module.sh             # skillscan 钩子（security_skill_scan REST 服务，systemd/nohup 双模式）
└── scripts/
    ├── config.py             # 集群配置解析与角色推导工具
    └── security_certs.py     # 请求认证证书校验 / 部署侧分发 / check 实现
```

## 架构设计

核心机制：**模块注册 + 钩子函数 + 调度引擎**。

1. **模块注册**：`agentos.sh` 按存储后端（`AGENTOS_STORAGE_BACKEND`，默认 `afs`）动态选择模块数组及其部署顺序：
   - `afs`（默认）：`MODULES=("etcd" "afs" "jiuwenbox" "agent-runtime" "redis" "agent-gateway" "jiuwenswarm" "skillscan" "credsvault")`
   - `autofs-nfs`（显式回退）：`MODULES=("etcd" "workspace-storage" "jiuwenbox" "agent-runtime" "redis" "agent-gateway" "jiuwenswarm" "skillscan" "credsvault")`（`workspace-storage` 顶替 `afs`；两后端互斥，切换流程见下文「afs」）
   其中 `etcd`、`redis` 为**仅安装型模块**（`INSTALL_ONLY_MODULES`）：只参与 `install`/`uninstall`，`up`/`down`/`restart`/`status` 不调度（服务生命周期由 `etcd.sh` / `redis.sh` 的 `init`/`deinit` 管理）。
2. **钩子约定**：每个模块在 `deploy/<module>/module.sh` 中实现 5 个钩子函数：
   - `<module>_up` — 启动/部署
   - `<module>_down` — 停止/卸载
   - `<module>_install` — 安装 whl 包（本机）
   - `<module>_uninstall` — 卸载 whl 包（本机）
   - `<module>_status` — 只读状态探测（可选，未实现时占位 "not supported"）
3. **调度引擎**：`run_hooks` 函数遍历模块调用对应钩子。
   - `up` / `install`：按 `MODULES` 声明顺序
   - `down` / `uninstall`：自动逆序
4. **模块加载**：`load_modules` 在启动时 `source` 所有 `module.sh`，使钩子函数在当前 shell 中可用。
 5. **etcd / redis 委托**：etcd 与外置 Redis 作为全集群前置依赖，独立于 `up/down`，由 `etcd.sh` / `redis.sh` 单独管理（`init`/`deinit` 委托）。Redis 从 ADX coordinator 部署（supervisor 托管）中拆出，单独部署为 `agentos-redis.service`，ADX 经 `redis_url` 外置接入。

### 生命周期（三对互逆操作，嵌套如括号）

```
install  ↔  uninstall     装/卸 whl（最外层）
  init   ↔  deinit        bootstrap / 拆 etcd + redis（中层，一次性）
    up   ↔  down          起/停应用服务（最内层，可反复）
```

拆除顺序天然逆序：`down → deinit → uninstall`（需要同时清空本机数据时用 `uninstall --clean [--yes]`）。

## 使用方法

### 前置要求

- **操作系统**：基于 openEuler 22.03-LTS-SP1/SP4 或 24.03-LTS-SP1/SP4（x86_64 和 aarch64），需支持 systemd
- **Python**：目标主机需预装指定版本的 Python（默认 3.11）
- **systemd**：etcd 和 agent-gateway 强依赖 systemd（`systemctl` 可用且 `/run/systemd/system` 存在）；jiuwenswarm 自动检测
- **多网卡环境**：多网卡服务器需通过 `--ip` 显式指定本机使用的 IP 地址，避免自动探测不准导致 down/up 的 IP 对不上
- **系统命令**：目标主机需预装 jiuwenbox 所需的命令：`bwrap`、`ip`、`iptables`（或 `iptables-nft` / `iptables-legacy`）；agent-gateway 需 `curl`
- **集群配置**：`deploy/config.yaml` 需按实际拓扑配置 `cluster_nodes`、`etcd_nodes`、`master_nodes`、`ingress_virtual_ip`。各字段均须为可达的真实 IP（单机也填本机局域网 IP），`cluster_nodes` 为集群全部节点列表（workspace 归属 HRW 候选集），`ingress_virtual_ip` 作为统一外部入口，**不要用 `127.0.0.1`**（不能作为外部入口，默认 AFS 也会拒绝回环节点地址），详见下文「集群配置」
- **Docker API**：运行 Docker 类型沙箱要求 Docker API 支持 `v1.45`。API 1.45 由 Docker Engine 26.0 引入，因此目标主机 Docker Engine 需 **≥ 26.0**；建议直装 **27.x ~ 28.x 稳定版**（如 27.5.1），最新 29.x 仍兼容（其最低支持 API 为 1.44），但 1.45 已处兼容窗口下沿。版本对照见 [Docker Engine API 文档](https://docs.docker.com/reference/api/engine/)

### runsc 网络配置

AgentOS 不生成节点级 `network_baseline`，也不为 sandboxd 安装额外的 nftables
宿主机/桥接防护规则。AgentServer 和工具沙箱的访问范围由各自的 `network`
配置决定，不额外限制为公网 80/443。`platform_ingress_sources` 仍限制平台控制
端口的访问来源；`network_peer_aliases` 独立地将逻辑 Ingress peer 解析为当前节点
的桥接地址，支持恢复后切换节点。该配置要求使用支持独立 peer 映射的 ADX 发布包。

升级时仅清理旧版创建的 `inet/bridge agentos_sandbox` 表，保留其他防火墙规则；
新安装不要求 `nft` 命令或 bridge metadata 内核支持。沙箱 ACL 所需的 iptables、
ipset 和 bridge netfilter 仍保留。这些配置不宣称提供 IPv6 或完整二层隔离。

### 安装包获取

下载或自行构建 `AgentOS-Server.tgz` 安装包并解压，执行 `deploy` 目录中的 `agentos.sh` 脚本。

- 下载地址示例：
  - x86：`https://openjiuwen-ci.obs.cn-north-4.myhuaweicloud.com/agent-os/package/release/dist/20260715/x86_64/AgentOS-Server.tgz`
  - arm：`https://openjiuwen-ci.obs.cn-north-4.myhuaweicloud.com/agent-os/package/release/dist/20260715/aarch64/AgentOS-Server.tgz`
- 自行构建：见 [agentos/README.zh.md](../README.zh.md)

### 集群配置

安装部署前需编辑 `deploy/config.yaml` 配置集群拓扑。**各字段都必须填其他节点可达的真实 IP，不能配成 `127.0.0.1` / `0.0.0.0`**：`cluster_nodes` 是集群全部节点列表（workspace 归属 HRW 计算的候选集，须与集群实际拓扑一致）；`ingress_virtual_ip` 是统一外部入口和入口角色判定地址；Registry 绑定该地址，Gateway 的 Web 监听地址单独配置。回环地址不能作为外部入口。

**示例一：单机部署**（各字段均填本机局域网 IP，外部通过该 IP 访问 Gateway）：

```yaml
cluster:
  # 集群全部节点（workspace 归属 HRW 候选集，单机即本机）
  cluster_nodes:
    - "192.168.100.1"

  # etcd 集群节点
  etcd_nodes:
    - "192.168.100.1"

  # master 节点
  master_nodes:
    - "192.168.100.1"

  # 统一入口虚拟 IP（单机即本机局域网 IP）
  ingress_virtual_ip: "192.168.100.1"
```

**示例二：一台 master 和一台 worker**（两台均启动 Gateway，只有持有 VIP 的 master 启动 Registry）：

```yaml
cluster:
  # 集群全部节点（workspace 归属 HRW 候选集）
  cluster_nodes:
    - "192.168.100.1"
    - "192.168.100.2"

  # 生产建议 3 节点（奇数，保证 raft 共识）；此处按 2 机示例
  etcd_nodes:
    - "192.168.100.1"
    - "192.168.100.2"

  # master 节点
  master_nodes:
    - "192.168.100.1"

  # 专用虚拟 IP，需先绑定到 master 网卡（如 ip addr add 192.168.100.200/24 dev eth0）
  ingress_virtual_ip: "192.168.100.200"
```

| 字段 | 说明 |
| --- | --- |
| `cluster_nodes` | 集群全部节点 IP 列表（workspace 归属 HRW 计算的候选集）；启用 AFS 时必填。须与集群实际拓扑一致——漏节点/含错 IP 会导致归属漂移，用户数据被跳过或指向错误节点 |
| `etcd_nodes` | etcd 集群节点 IP 列表（单机 1 节点 / 多机 HA 3 节点，奇数保证 raft 共识）。必须为节点间互通的真实 IP——etcd 的 advertise 地址取自该字段，填 `127.0.0.1` 会让其他节点无法连接 |
| `master_nodes` | master 节点列表（单机 1 节点 / 多机 HA 2 节点）。`cluster_nodes` 中不在此列表的节点为 worker |
| `ingress_virtual_ip` | 统一入口和 Registry 绑定地址。单机填本机局域网 IP；多机填专用 VIP，不填回环或通配地址 |

持有 VIP 的 master 启动 Gateway 和 Registry。纯主备集群的备 master 继续待命；含 worker 时，备 master 和 worker 均启动本机 `jiuwenswarm-gateway`，不启动 Registry，`status` 显示实际状态。这些本机 Gateway 的 SSH 默认监听 `ADX_NODE_IP`。无证书时，第三方 WebProxy 也默认在该地址监听并通告。详见[多机定时任务配置](../docs/zh/how-to/deploy-multi-node.md)。

`config.yaml` 随 `install` 持久化到 `~/.agentos/deploy/config.yaml`。修改节点角色后，使用 `agentos.sh restart` 重新生成 Gateway 配置和 systemd 启动条件，不能只重启 systemd 服务。

### 应用配置与升级

`agent-runtime` 准备 ADX 配置并转换历史配置，`jiuwenswarm` 入口复用 Swarm 制品中的应用启停与手动模板刷新脚本。`agentos.sh migrate` 可显式执行配置迁移，`up` 也会幂等执行；单个用户配置错误只阻止该用户沙箱启动。

新用户模板保持 `<目录>/config/config.yaml`、`<目录>/config/.env` 布局。create-user 和 Workspace API 使用同一个初始化入口；已有文件和值、所有者与权限保留。没有应用描述文件时，默认模板目录为 `~/.jiuwenswarm`。

通常，非空 `.env.custom` 的优先级高于已安装 `.env`，其次为部署默认值。Gateway TUI/ACP 默认监听 `0.0.0.0:19001`。`WEB_PORT` 默认 19000，升级保留原端口。Python 默认 3.11。

- 无证书时，WebChannel 在 `WEB_HOST`（默认 `0.0.0.0`）上提供 HTTP/WS，第三方 `web_proxy` 沿用配置的监听和通告地址。
- 启用证书时，部署脚本向 Gateway 传入 `WEB_HOST=127.0.0.1`，并为已启用的第三方 Web 代理设置 `web_proxy.listen_host=127.0.0.1`，保留 `advertise_host` 原值。外部统一通过 Nginx 访问 HTTPS/WSS。`.env` 中的 `WEB_HOST` 保留供关闭证书后使用。旧配置 `AGENT_GATEWAY_WEB_PLAINTEXT_HOST` 不再生效。
- 启用证书的环境在升级前，请确认平台已配置 Nginx 到本机 `WEB_PORT` 和第三方动态端口的 TLS 回源，并将 Web 客户端、探针和第三方页面跳转切换到 Nginx 入口。Gateway 和部署脚本须配套升级或回退。执行 `agentos.sh restart`（服务运行中）或 `agentos.sh up`（服务已停止）重新渲染配置。仅重启 systemd 服务不会更新配置。

静态 Web（`jiuwenswarm-web`，5173）在 AgentOS 场景默认不启动，前端由管理面提供；如需浏览器直访调试，显式执行 Swarm 制品的 `deploy.sh up web`。未显式选择 `web` 模块时，`up` / `down` 都会停用并清理旧版本遗留的 `jiuwenswarm-web` systemd 服务（含 drop-in 与开机自启链接）及 nohup 进程，standby 节点同样生效，避免升级后仍随开机自启。

静态 Web 使用 `WEB_STATIC_HOST` / `WEB_STATIC_PORT` 配置，生成的 `.env` 中也保留其前端监听映射，供显式启动时使用。模型、向量模型、etcd、实例名、扩展目录与 SessionMap 使用各自配置入口。运行脚本统一使用 `PYTHON_VERSION`。

Gateway 和新用户模板沿用主干的 `config.yaml` 顶层 `trace_otlp_endpoints` 开关：取第一个 collector 的 OTLP gRPC 地址，空列表关闭。配置准备继续使用 `scripts/agentos_trace.py`，保持 `trace_enabled`、telemetry 和 Agent/Team observability 同步。AgentServer 的 Front/Worker 生命周期轨迹由顶层 `runtime_observability` 块控制：`scripts/agentos_trace.py` 与另外两个 observability 块一样改写它的 `enabled`/`exporter`/`endpoint`，导出到同一个 collector。AgentOS 运行期跳过包内模板迁移，因此存量网关和用户配置缺少该块时，会在 `telemetry` 块后自动补入块头再写入三个键。

ADX（agent-runtime）复用同一开关：`up` 把地址渲染为 `tracing.endpoints` 写入 coordinator / node / ingress-api 三份部署 YAML。ADX 只导出 OTLP/HTTP，列表中的 `4317` 自动映射为同地址的 `4318`，其他端口保持不变。`Collector` 需同时开放 gRPC `4317`（Gateway/Swarm）与 HTTP `4318`（ADX），且地址必须从沙箱内 Execd 可达（不能写 `127.0.0.1`/`localhost`）。关闭时三份 YAML 不写 `tracing`，新启动的 ADX 进程不注入 trace 环境变量；默认 `shutdown_mode: preserve` 下既有沙箱内的 Execd 保持启动时环境，需重建 Environment 才能切换。

### agent-runtime 前置（ADX）

`install` 前需满足以下其一：本机已有 `adxctl`、设置 `ADX_RELEASE_TARBALL` 指向发布包 tarball、或将解压后的发布包目录放置于 `deploy/agent-runtime/adx-release/`（install 兜底调用其 install.sh）。安装需要 root 权限（写入 `/opt/adx` 与 `/usr/local/bin`）及本机 `python3`（发布包完整性校验）。

AgentServer 生命周期和工具执行通过 ADX HTTP/Relay 接入。业务 SSH 通道是可选入口，单独配置业务密钥与 known_hosts。升级时 `up` 停用遗留的 `agentos-executor` 服务，`uninstall` 清理其 unit 与安装包。

### 命令

#### 单机部署

```bash
# 1. 本机安装全部 whl 包（会把 deploy 目录持久化到 ~/.agentos/）
bash agentos.sh install

# 2. bootstrap etcd + redis（非对应角色节点自动跳过，保留已有数据）
bash agentos.sh init

# 3. 一键部署全部组件到本机（自动前置检查 etcd / redis 可达性）
bash agentos.sh up

# 4. 重启全部应用组件（先 down 再 up，不含 init/deinit）
bash agentos.sh restart

# 5. 停止全部应用组件（etcd / redis 保持运行）
bash agentos.sh down

# 6. 一键查询各组件运行状态（只读，不修改系统状态）
bash agentos.sh status

# 7. 拆除 etcd + redis（停服务 + 删 unit，保留数据）
bash agentos.sh deinit

# 8. 卸载本机全部 whl 包（仅卸包，保留 etcd/Redis/workspace 数据）
bash agentos.sh uninstall

# 如需彻底清空本机数据（etcd、Redis、AFS 元数据与 workspace 数据）：
bash agentos.sh uninstall --clean --yes
```

> **注意**：卸载与 install 严格使用同一 Python 环境（默认 python3.11，需在 PATH 中）。若卸载时 python3.11 已不可用，脚本不回退其他解释器。正确做法是先执行 `export PATH=/opt/buildtools/python3.11/bin:$PATH`（按实际安装路径）恢复环境后再卸载。

#### 多机部署

单机与多机部署的流程完全一致，区别仅在于 `config.yaml` 的拓扑配置不同。多机部署时，**需在各个节点上分别执行** `agentos.sh`，建议先在 master 节点执行，再在 agent 节点执行。多网卡环境需通过 `--ip` 指定本机 IP。

> **注意**：多机部署时 etcd 需全集群先就绪——所有 etcd 节点完成 `init` 后，各节点才能执行 `up`（`up` 会自动检测 etcd / redis 可达性）。redis 随 `init` 仅在 master 节点启动。主机重启后 `/run` 证书清空，`agentos-certs-prepare.service` 会先于 etcd/redis 从证书源重建证书：Platform 集成部署由 `platform-security-materialize.service` 提供证书源，独立部署需由外部机制恢复 `/run` 证书源；证书源不可用时 etcd/redis 不会启动（fail-closed），需恢复证书后重新执行 `init` 再 `up`。

```bash
# ---- 在每个节点上分别执行（先 master，后 agent）----
# 多网卡环境需通过 --ip 指定本机 IP，如：bash agentos.sh up --ip 192.168.100.1

# 1. 各节点安装全部 whl 包（会把 deploy 目录持久化到 ~/.agentos/）
bash agentos.sh install

# 2. 所有 etcd 节点 bootstrap etcd + redis（非对应角色节点自动跳过；全集群 init 完成后再进入下一步）
bash agentos.sh init

# 3. 各节点部署全部应用组件（先 master 节点 up，再 agent 节点 up）
bash agentos.sh up

# 4. 停止全部应用组件（etcd / redis 保持运行；先 agent 节点 down，再 master 节点 down）
bash agentos.sh down

# 5. 一键查询各组件运行状态（只读，不修改系统状态）
bash agentos.sh status

# 6. 各节点拆除 etcd + redis（保留数据）
bash agentos.sh deinit

# 7. 各节点卸载全部 whl 包（需清空本机数据时加 --clean --yes，每台节点分别执行）
bash agentos.sh uninstall
```

> **注意**：同单机部署，卸载前先在各节点恢复 python3.11 环境（`export PATH=/opt/buildtools/python3.11/bin:$PATH`，按实际安装路径）。

#### 数据迁移（migrate）

> 升级工作流：`migrate`（数据迁移）→ `down` → `uninstall` → `install` → `init` → `up`。
> `migrate` 必须在旧集群仍在运行、旧存储可读、etcd 可用时执行，且**先于 `down`**。

autofs-nfs 的数据搬迁在 down 前完成；AFS 由 afs-node 启动扫描并原地认领，不搬迁数据。`agent-runtime` 使用已准备的 ADX 部署参数迁移应用配置。
配置迁移脚本集中在 `deploy/agent-runtime/configure.py` 和 `migration.py`；
保留业务配置、会话及文件，单个用户配置不兼容仅阻止该用户沙箱启动。

```bash
# 下载新版本安装包并解压，在【新解压目录】的 deploy/ 下执行（须先于 down；幂等可重跑）
bash agentos.sh migrate

# 随后依次执行标准流程完成升级
bash agentos.sh down
bash agentos.sh uninstall
bash agentos.sh install
bash agentos.sh init
bash agentos.sh up

# 多机环境：各节点分别执行（多网卡需用 --ip 指定本机 IP）
bash agentos.sh --ip 192.168.100.1 migrate
```

> **重要**：`migrate` 必须在**新解压的安装包目录**中执行，**不可在持久化目录 `~/.agentos/deploy` 中执行**。
> autofs-nfs 数据迁移按新安装包 `deploy/config.yaml` 的 `cluster_nodes` 计算 HRW 归属，须使用新包里的脚本与配置。
> `install` 流程会把 `deploy` 目录持久化到 `~/.agentos/deploy`（实现为「先删除目标目录，再从脚本所在目录拷贝过去」）；脚本已内置自保护——从 `~/.agentos/deploy` 执行 `install` 会被直接拒绝（不会清空部署树）。
> install 后可在 `~/.agentos/deploy` 执行运行期命令。若从安装包目录执行 init/up/restart，入口会校验并同步包内配置到持久化副本，操作前须核对其内容。

#### etcd / redis 数据清理（独立操作）

```bash
# 彻底删除 /var/lib/agentos/etcd 数据（交互确认，-y/--yes 跳过确认）
bash etcd.sh clean

# 彻底删除 /var/lib/agentos/redis 数据（交互确认，-y/--yes 跳过确认）
bash redis.sh clean

```

### 参数说明

| 参数 | 说明 |
| --- | --- |
| `install` | 在本机安装全部组件的 whl 包（不启动服务，会把 deploy 目录持久化到 `~/.agentos/`） |
| `init` | bootstrap etcd + 外置 redis（委托 `etcd.sh up` / `redis.sh up`，非对应角色节点自动跳过；etcd 保留已有数据自动选 existing/new，redis 保留 AOF 数据与口令） |
| `up` | 按声明顺序部署全部应用组件（前置检查 etcd / redis 可达，不可达则提示先 `init`） |
| `down` | 逆序停止全部应用组件（不动 etcd / redis） |
| `status` | 一键查询各组件运行状态（只读探测，输出状态表 + 汇总计数；含 etcd + redis + 各模块；退出码：0=全 running/stopped，1=有 failed） |
| `check` / `preflight` | 只读部署校验，可重复执行且不修改系统状态。当前阶段只校验请求认证证书：`security.certificate_path` 开关、`/run` 证书源目录布局/权限、source tmpfs、有效期、SAN（含节点 IP 与回环地址；配置了 `ingress_virtual_ip` 时 `public`/`common` 需覆盖 VIP）、EKU、密钥强度、私钥匹配、证书链。开关为空时提示严格模式关闭并返回 0；证书缺失/非法时返回非零并定位检查项 |
| `deinit` | 停 etcd + redis + 删 unit（委托 `etcd.sh down` / `redis.sh down`，保留数据）；结束清理明文证书副本 |
| `uninstall` | 在本机卸载全部组件的 whl 包。**与 install 严格使用同一 Python 环境（默认 python3.11，需在 PATH 中）**：whl 包装在该解释器的 site-packages 下，卸载前请先恢复该环境（如 `export PATH=/opt/buildtools/python3.11/bin:$PATH`）；缺失时不回退其他解释器，所有卸载直接判失败并在结尾汇总告警（不中断、不误报全部成功）。加 `--clean` 时额外停止 etcd/Redis 并清空本地 etcd、Redis、AFS 元数据/TLS/token 与 workspace 数据（`/home/agentos/.users`；`autofs-nfs` 后端清 workspace-storage 数据根），并清理 AFS outlet egress 残留（`/home/agentos/users`，仅无挂载时），日志保留；交互确认，`--yes` 跳过确认，多机需逐节点执行 |
| `--clean` / `-y` / `--yes` | `uninstall --clean [--yes]` 专用：`--clean` 清空本地数据，`--yes` 跳过交互确认（非交互脚本必须显式传入）；不加 `--clean` 时保留全部数据 |
| `restart` | 重启全部应用组件（先 down 再 up；不含 init/deinit） |
| `migrate` | 数据迁移（须先于 `down` 执行）：从 `config.yaml` 的 `cluster_nodes` 取节点 → HRW 归属 → rsync 本节点归属用户到存储目录 → 写 etcd 归属记录（一次完成，幂等可重跑）。**须在新解压的安装包目录中执行，不可在 `~/.agentos/deploy` 持久化目录中执行**（原因见上文「数据迁移（migrate）」） |
| `--ip IP` | 指定本机使用的 IP 地址（多网卡环境必用）。指定后所有子组件的 IP 探测统一使用该 IP，并校验该 IP 必须是本机真实持有的 IP，否则报错退出。不指定时各组件各自自动探测 |
| `-h, --help` | 显示帮助信息 |

### 配置

#### config.yaml（集群拓扑）

配置文件：`deploy/config.yaml`。角色推导由 `scripts/config.py` 解析，支持 `local-ip`、`is-etcd-node`、`is-master-node`、`etcd-name`、`initial-cluster`、`etcd-advertise-ip`、`cluster-nodes`、`etcd-nodes`、`ingress-vip`、`effective-config`、`security-certificate-path`、`all` 等子命令。

#### security（请求认证证书）

`security` 段由 `agentos.sh` 统一读取，证书相关逻辑集中在 `scripts/security_certs.py`：

```yaml
security:
  certificate_path: ""                # 非空=开启；空/缺省=关闭
```

- **开关语义**：`certificate_path` 非空即严格模式。`install` 先做只读预检，`init`/`up` 在启动任何组件前执行证书校验与复制；证书缺失、不可读、过期、SAN 不匹配、EKU 缺失、私钥不匹配、证书链不通或明文材料不在 tmpfs 都会 **fail-closed**，不会回退明文。Platform 集成部署推荐 `/run/mindagent-platform-tls`；独立部署不使用 Platform，可使用任意满足约束的专用 `/run` 源目录（实际文件系统为 tmpfs）；模板默认留空（关闭）。若启用 AFS，该路径为空时 AFS 使用无证书 Plain，非空时使用全程加密 mTLS。
- **证书来源**：Platform 集成部署由 Platform 签发证书，并由 `platform-security-materialize.service` 把明文材料写到 `/run/mindagent-platform-tls/`；独立部署不依赖 Platform，由运维/外部机制将符合相同布局的明文材料放到 `certificate_path` 指向的 `/run` 源目录。布局为根下 `ca.crt`，子目录 `public/`、`internal/`、`common/`，每个档位含 `server.crt`（叶子证书链）与明文 `server.key`。本工具不生成/续签/解密证书，只校验并复制路径；不再使用 `cert.json`/`agentos_certs`/CBB。
- **档位与消费方**：`internal` 用于 ADX（agent-runtime）、AFS、Redis 客户端（ADX/`redis-cli`），以及 Gateway 访问 Registry/auth 等 AgentOS 内部服务的客户端身份；`common` 用于 etcd、Redis 服务端、workspace-storage 的 etcd 客户端。`redis` 模块因此同时需要 `common` 与 `internal` 两档。`public` 用于 jiuwenswarm（Gateway 19000 服务端）；19001 的 TUI/ACP 入口不在 TLS 管理范围内。`jiuwenswarm` 需要 `public`+`common`+`internal`：分别用于 Web 服务端、etcd 客户端和 Registry/auth 客户端。Execd / Runtime Control 无证书，不参与校验；`jiuwenbox` 使用 `common` 作为 etcd 客户端；`agent-gateway` 模块是 A2X Registry，服务端与 etcd 客户端都使用 `common`。档位按最终 `MODULES` 自动推导，也可用 `security_certs.py check --profiles ...` 显式指定；最终 `MODULES` 中没有证书消费模块（或显式 `--profiles` 为空）时，只校验 `ca.crt` 并显式告警，不会静默跳过。
- **升级须知**：本版本起严格模式下 `jiuwenswarm` 默认要求 `public`+`common`+`internal` 三档；旧部署若只准备了 `public`+`common`，`init`/`up` 会在证书预检阶段 fail-closed。升级前必须重新准备包含 `internal/` 的三档目录（Platform 集成部署由 Platform 重新 materialize；独立部署由运维更新 `/run` 证书源），或在 `security.certificate_path` 为空时保持关闭。
- **部署侧分发**：证书源需在 `/run` 提供明文 `server.key`（Platform 集成部署由 materialize 提供；独立部署由运维/外部机制提供）；`prepare` 只做校验并把 `server.crt` 与 `server.key` 原子复制到受保护运行目录（默认 `/run/agentos/certs`，tmpfs），同时复制 `ca.crt`。目标模式位按运行权限档位决定（见下条：`agentos` 组存在时统一 0640，否则 crt 0644 / key 0600 / ca 0444）。不再解口令、不依赖 `agentos_certs`/CBB；`check` 对三档输出 `[SKIP] <profile>:decrypt`。`source` 必须是 tmpfs：`certificate_path` 指向 `/run`、`/dev/shm` 之外或实际 fstype 不是 tmpfs 时 fail-closed。
- **运行权限**：运行目录默认 `/run/agentos/certs`（tmpfs）。`prepare` 拒绝 symlink、非当前用户所有、group/world-writable 或非空但无本工具 manifest 的目录；`AGENTOS_CERT_RUNTIME_DIR` 指到 `/run`、`/dev/shm` 之外或实际文件系统不是 tmpfs 时会 **fail-closed** 拒绝写入（不回退 0600 磁盘目录）。ADX/AFS/etcd/redis/agent-registry/gateway 等组件已降权为 `agentos` 用户运行且开机自启：`prepare` 检测到 `agentos` 组时，物化落盘即统一带组读授权——运行目录与档位子目录 `root:agentos 0750`（组可穿越、不可写），`ca.crt` 与档位 `server.crt`/`server.key` `root:agentos 0640`（组只读，不交属主），授权随开机链的 `agentos-certs-prepare.service` 重建即生效；组缺失时维持 `root:root 0700`/`0600` 私有形态并输出 WARN（不阻断物化）。`material.env` 与 `.manifest.json` 仅 root 部署侧读取，恒为 `root:root 0600`；各组件部署脚本 up 路径的组授权保留为幂等兜底（契约一致：0750/0640、不交属主），不放宽为 world-readable。
- **组件路径契约**：`prepare` 生成 `${AGENTOS_CERT_RUNTIME_DIR}/material.env` 并由 `agentos.sh` 导出：
  - `AGENTOS_CERT_CA`
  - `AGENTOS_CERT_PUBLIC_{DIR,CERT,KEY}`
  - `AGENTOS_CERT_INTERNAL_{DIR,CERT,KEY}`
  - `AGENTOS_CERT_COMMON_{DIR,CERT,KEY}`
  - `AGENTOS_CERT_PROFILES`、`AGENTOS_CERT_NODE_IP`、`AGENTOS_CERT_SANDBOX_BRIDGE_IP`

- **Gateway systemd 映射**：`deploy/jiuwenswarm/agentos_handler.sh` 把 `AGENTOS_CERT_PUBLIC_*` 映射为 `AGENT_GATEWAY_WEB_TLS_CERT_FILE`/`AGENT_GATEWAY_WEB_TLS_KEY_FILE`；`AGENTOS_CERT_CA` + `AGENTOS_CERT_COMMON_*` 映射为 etcd 三项，且仅在 `ETCD_ENDPOINTS` 含 `https://` 时注入。Registry 启用 mTLS 时，`AGENTOS_CERT_CA` + `AGENTOS_CERT_INTERNAL_*` 注入 `AGENT_GATEWAY_REGISTRY_TLS_*`。auth_service 采用同样的显式 scheme 契约：`AGENTOS_AUTH_SERVICE_URL` 为 HTTP 时清空 `AGENT_GATEWAY_AUTH_SERVICE_TLS_*`；为 HTTPS 时要求 `AGENTOS_CERT_CA` 并映射 internal 客户端身份，材料与 scheme 矛盾时 fail-closed，不做运行时降级。该判断以 Gateway 实际加载的 `gateway.agentos.auth_service_url` 为准：`configure.py variables` 会用渲染后的配置覆盖 `DEPLOY_VARS[AGENTOS_AUTH_SERVICE_URL]`，避免 `.env.custom` 或 check_handler 默认值与渲染配置分歧，导致 https endpoint 被清空 TLS 材料。ADX 仍保持现有传输，只有对应 ingress URL 切 HTTPS 时才注入 `AGENT_GATEWAY_ADX_TLS_*`。WebChannel 主端口默认使用**可选 mTLS**。客户端不带证书仍可连接，带了证书则由 `AGENTOS_CERT_CA` 校验。设置 `AGENT_GATEWAY_WEB_TLS_CLIENT_AUTH=required` 时，Nginx 回源必须提供客户端证书，设置 `off` 时使用单向 TLS。在证书模式下，`web_proxy` 动态端口共用服务端证书，使用单向 TLS。19001 的 TUI/ACP 入口保持明文，不参与本部署的 TLS 管理。
- **证书准备时机**：`install` 先做只读预检；`init`/`up` 前由 `security_certs.py prepare` 统一准备。启用严格模式时安装 `agentos-certs-prepare.service`（内部执行 `/usr/local/libexec/agentos-certs-prepare.sh`）并给以下 unit 写 drop-in `Requires/After=agentos-certs-prepare.service`（etcd/redis/ADX/AFS/workspace/agent-registry/jiuwenbox/skillscan/cvstore/cvproxyd 及 jiuwenswarm-gateway 实例）：开机先准备证书，再启动消费服务。`agentos-certs-prepare.service` 对 Platform 的 `platform-security-materialize.service` 仅声明弱依赖 `Wants/After`：Platform 集成部署中仍排在 materialize 之后；独立部署无该 unit 时 systemd 忽略，不影响启动。主机重启后 `/run` 证书清空，由该 unit 重新执行 prepare：Platform 集成部署由 materialize 恢复证书源；独立部署需由外部机制在 prepare 前将证书放到 `certificate_path` 指向的 `/run` 目录（也可通过 prepare unit 的 drop-in 配置自有证书放置服务的 `After/Wants`），否则 fail-closed。手工部署仍只用 `install`/`init`/`up`，不新增命令。可选的 5173 前端不在本部署的 TLS 管理范围内。
- **A2X Registry mTLS**：未显式配置 `A2X_REGISTRY_TLS_ENABLED` 时，`agentos.sh` 按严格模式派生：`security.certificate_path` 非空则设为 `1`，否则设为 `0`。显式输入兼容大小写不敏感的 `1/true/yes/on` 与 `0/false/no/off`，由 `agentos.sh` 统一规范化为 `0/1` 后再 export；其他取值在部署入口直接报错（不提供 `auto`）。严格模式下规范化结果为 `0` 会直接报错，不允许静默降级。开关为 `1` 时，`agent-gateway` 模块使用 `common` 证书/私钥和 `ca.crt` 开启 mTLS，Registry 的 etcd 后端同时映射 `A2X_REGISTRY_ETCD_TLS_*` 并使用 `https://` endpoint。Gateway 侧使用 `internal` 客户端证书注入 `AGENT_GATEWAY_REGISTRY_TLS_*`，托管 endpoint 的 scheme 由配置渲染按开关双向对齐；外部 endpoint 不改写，但与开关矛盾的 scheme（开关开启时的 `http://`、开关关闭时的 `https://`）会在部署期被拒绝。Registry 是 mTLS-only，Platform/Manager 等 4003 调用方也必须同步配置客户端证书。

  `agent-runtime`/`afs`/`etcd.sh`/`redis.sh` 等部署脚本应直接读取这些路径，不再自行解密或解析 `cert.json`。
- **SAN 契约**：`public`/`internal`/`common` 证书 SAN 都必须包含节点 IP 与回环地址；多机对外使用 `ingress_virtual_ip` 时，签发给本节点的 `public`/`common` 证书还必须覆盖该 VIP，以满足入口证书预检和 Registry mTLS 的客户端校验。`security_certs.py check/prepare` 在所选档位包含 `public`/`common` 时读取 `cluster.ingress_virtual_ip` 并要求 SAN 覆盖该地址，缺失时在部署阶段 fail-closed；未配置、回环或通配的入口地址不产生任何要求（与 `check-ingress-master.sh` 的单机兼容一致），只有配置了非 IPv4 取值才判失败。沙箱入口 `10.88.0.1:8080` 保持 HTTP。不要求 `external`、`host.docker.internal` 等 DNS SAN，也不产生相关告警。节点 IP 由 `--ip`/`cluster_nodes`/本机地址推导；多节点环境无法唯一确定时 `check` 失败并要求显式 `--ip`。
- **生命周期**：`install` 在持久化部署树后先做证书只读预检（严格模式），再执行模块 install；启用 AFS 时由 AFS `install` 在 ADX 发布包解包后准备证书并渲染 Plain/mTLS；`init`/`up` 前 `prepare`；`deinit`/`uninstall` 在确认所有证书消费服务（etcd/redis/workspace/ADX/AFS/agent-registry/jiuwenbox/jiuwenswarm，含 Gateway）均已停止后才 `clean`；仍有服务运行时保留材料并提示先 `down`。`down` 不删除（etcd/redis 可能仍在运行并使用 `common` 证书）。重复 `init`/`up` 幂等，内容未变化时不重写证书。
- **重启语义**：`init` 会为 etcd/redis unit 设置开机自启。主机重启时，若 Platform 集成部署存在
  `platform-security-materialize.service`，systemd 按其弱依赖（`Wants/After`）关系将
  `agentos-certs-prepare.service` 排在 materialize 之后，先准备 `/run` 证书，再启动
  `agentos-etcd.service`/`agentos-redis.service`；
  独立部署没有该 Platform unit，由 `agentos-certs-prepare.service` 直接校验并分发
  `certificate_path` 指向的 `/run` 证书源。`etcd.sh`/`redis.sh` 的 drop-in 仍硬依赖
  `agentos-certs-prepare.service`，证书就绪失败时消费服务不会启动（fail-closed）。
  `init` 仍用于首次安装后的 bootstrap 和拓扑/证书变更；`up` 只做 etcd/redis 可达性检查，
  若开机后 systemd 尚未完成启动，需要等待或稍后重试 `up`（不会由 `up` 拉起 etcd/redis）。
- **check 当前范围**：只做证书相关检查（开关、布局、权限、有效期、SAN、EKU、密钥强度、私钥匹配、证书链、source tmpfs）。`public`/`internal`/`common` 的 SAN 至少覆盖节点 IP 与回环地址。主节点的 `public`/`common` 还校验配置的 `cluster.ingress_virtual_ip`。请另行验证 Nginx 对外证书和到本机 Gateway 的 TLS 连接。证书链校验兼容 OpenSSL 1.1.1/3.x（`-no-CAstore` 仅在 `openssl verify` 支持时传入）。`peers`/`trusted_node_certs`、ACL、workspace token、监听矩阵等检查项待对应组件开发完成后再接入。
- **只读约束**：`check` 不创建/修改任何文件（含不写 `__pycache__`）；`prepare` 只写 `AGENTOS_CERT_RUNTIME_DIR`，且只复用空目录或带 `security_certs` manifest、runtime 指针一致的目录（允许 `certificate_path` 切换后复用；写材料前先写占位 manifest，半途失败后仍可重新 prepare/clean）；`clean` 只删除带 `security_certs` manifest 的目录，未知目录（含空目录）默认拒绝，`--force` 仅用于确认过的目录。

#### workspace-storage

workspace 目录通过 NFS + autofs 共享，归属记录存放在 etcd 单键空间 `/agent-runtime/workspace/<owner>`（值为归属节点 IP），
每节点部署一个 `agentos-workspace` 服务（代码入口 `workspace_service.py`），单进程内同时运行 HTTP API、watchdog 巡检与 autofs 缓存写入。
新建/删除 workspace 为**同步语义**：API 返回 201 时目录已在本机就绪（`mkdir` + `chown` + `chmod` 已落盘），不存在 202 轮询或后台对账队列；
删除采用 rename 到 `.trash` 原子下线后立即后台硬删。有 systemd 时由 `agentos-workspace.service` 托管，无 systemd 时回退 nohup 进程模式（PID 文件 `/var/run/agentos/agentos-workspace.pid`，由 `up`/`down` 同生命周期管理，`status` 可查运行状态）。`WORKSPACE_STORAGE_USE_SYSTEMD=auto/yes/no` 控制托管方式。

- 配置文件：`deploy/workspace-storage/workspace_storage.conf`（完整变量见 `deploy.sh -h`）
- 服务与端口：对外 `tcp/18889`（`WORKSPACE_API_LISTEN`，默认仅 `127.0.0.1`，只提供 `/healthz` `/metrics` `/v1/workspaces`）；内部 `tcp/18890`（`WORKSPACE_INTERNAL_LISTEN`，只提供 `/internal/ensure` `/internal/remove` 与 `/healthz`，需集群内可达且受 `WORKSPACE_INTERNAL_ALLOW` 约束；该白名单留空时按 `config.yaml` 的 `cluster_nodes`（安装时写入 `WORKSPACE_CANDIDATE_NODES`）自动派生出逐节点 `/32`（IPv6 为 `/128`），集群外来源一律 403；内部监听访问 `/v1/*` `/metrics`、对外监听访问 `/internal/*` 均返回 404）。默认 HTTP 无认证，建议内部端口只绑集群网卡并限制来源。NFS 需放通 rpcbind 与 `tcp/2049`
- 日志：`/var/log/agentos/workspace-storage/workspace-api.log`（unit 的 `StandardOutput/StandardError` 追加写入，文件 0640、目录 0750）；`/etc/logrotate.d/agentos-workspace` 按每日或 100M 轮转、保留 14 份（`copytruncate`，无需重启）。仍可用 `journalctl -u agentos-workspace` 查看
- 稳定 node_id：`WORKSPACE_NODE_ID` → `ADX_NODE_ID` → `node-<本机 IP 去点>`；与 ADX 同时配置且不一致时 install 直接失败（归属按 node_id 分组）
- 挂载点：`WORKSPACE_ACCESS_ROOT`（默认 `/home/agentos/users`）；配置了 `AGENTOS_HOME_BASE` 时必须与之一致，否则 agent 看到的是空目录
- etcd 访问：`WORKSPACE_ETCD_ENDPOINTS`（逗号分隔，可省略 scheme）留空时按 `ETCD_ENDPOINT` → `config.yaml` 的 `etcd_nodes` → `127.0.0.1:32379` 推导；TLS 由 `WORKSPACE_ETCD_TLS` + `WORKSPACE_ETCD_TLS_CA/CERT/KEY` 控制。安装时把端点与 TLS 固化到 `/etc/agentos/workspace-storage/workspace_storage.conf` 供 automount 子进程使用
- 归属候选集：`WORKSPACE_CANDIDATE_NODES`（逗号分隔）留空时取 `config.yaml` 的 `cluster_nodes`；新建归属前先按 `WORKSPACE_PROBE_TIMEOUT` 探活候选节点（`GET /healthz`），在存活节点集合上重算 HRW，避免单节点临时故障导致创建失败；已有归属不改派。HRW（Rendezvous Hashing）选出的归属节点在 etcd 事务内用 CAS 写入，保证多节点 API 并发下唯一
- autofs program map：每次 lookup 查一个 etcd 键；命中且为本机 → `bind` 挂载本地目录，命中远端 → NFS 挂载 `ip:WORKSPACE_STORAGE_ROOT/<owner>`；**etcd 传输层故障（超时/不可达）时回落本地 TSV 缓存** `/var/lib/agentos-workspace/owners.cache`（`owner<TAB>node_ip`），etcd 权威返回“无记录”时不读缓存，直接输出空
- `.trash` 目录与存储根同一文件系统、权限 `root 0700`，不参与 NFS 导出与孤儿目录巡检；watchdog 按 `WORKSPACE_TRASH_RETENTION` 回收过期项
- 安装产物：`/opt/agentos/workspace-storage/`（代码）、`/etc/agentos/workspace-storage/service.env`（0600）、`/var/lib/agentos-workspace/owners.cache`（autofs 故障回落缓存）
- 升级/回滚：升级仍走 `migrate` → `down` → `uninstall` → `install` → `init` → `up`（`migrate` 负责搬迁旧存储数据并写 etcd 归属，幂等可重跑）；`down`/`uninstall` 默认保留本地数据与 etcd 归属，回滚用旧版本包重复标准流程即可；仅显式 `uninstall --clean` 会清空本地 etcd/Redis/AFS workspace 数据

#### afs

AFS（OwnerFs）是默认 workspace 存储模块，顶替 `workspace-storage`（autofs + NFS）成为 workspace 后端。`install` 校验 ADX release 包 `manifest.json` 的 `with_afs` 标记（`true` 才放行），并把包内 `bin/{afs-meta,afs-node}` 装到 `${AFS_ROOT}/bin`（默认 `/opt/agentos/afs`）——逐字节比对后**内容不同才覆盖**，换新 release 包重装即完成二进制升级；包内无 AFS 载荷（离线重跑、未打 AFS 的包）时保留现有二进制并告警，首次安装则会硬失败。`certificate_path` 非空时 AFS 读取 `material.env` 中的 Root CA、本节点 `internal` 证书链和私钥路径，节点间启用加密 mTLS。路径为空时 AFS 渲染无证书 Plain 配置。两种模式都要求 `cluster_nodes` 为具体、非回环且不重复的 IPv4 地址，并将其渲染进两份 TOML，AFS 内部 NFS export 也仅向这些节点开放。

Meta 只在 `master_nodes[0]` 启动。`afs.conf` 中的 `AFS_META_STORE` 默认为 `local-file`，操作日志写入该节点独占的本地目录 `${AFS_DATA_ROOT}/meta`，无需配置 Meta 的 etcd 地址。**切换后端不会迁移元数据。** 已使用 etcd 的集群如需继续读取原有元数据，请在升级前将新安装包的 `deploy/afs/afs.conf` 中的 `AFS_META_STORE` 设为 `etcd`。

新安装包默认由归属节点为新工作区初始化九问用户配置和工作区资源。开关、复制范围和分阶段升级方式见 [AFS 工作区初始化](../docs/zh/reference/cluster-config.md#afs-工作区初始化)。

仅在 `etcd` 模式下，Meta 依次从 `AFS_META_ETCD_ENDPOINTS`、`ETCD_ENDPOINT`、`config.yaml` 的 `etcd_nodes` 获取地址。mTLS 模式使用内部证书连接 etcd，无协议地址补全 `https://`。Plain 模式补全 `http://`。显式协议不匹配时在启动前失败。

`up` 幂等重渲染 unit 后启动 `agentos-afs-meta` / `agentos-afs-node`（systemd 托管，ExecStartPre 只准备本地 outlet 与 egress tmpfs）；Meta 就绪由 Node 的 AFS 注册重试判断。unit 内容有变化且服务已在跑时会 restart 使之生效。独立 `restart` 和 `agentos.sh restart` 都会在停服前按当前配置生成候选 TOML，并调用已安装 AFS 二进制校验；首个 master 校验 Meta 和 Node，其他节点只校验 Node。校验通过后才停服并替换配置，启动时直接复用已校验文件。AFS mTLS 使用实际 TCP 对端 IP 校验证书 SAN，多网卡主机必须通过 `--ip` 指定实际集群网卡，节点间不支持 SNAT/NAT 地址转换。

**显式切回 autofs-nfs 后端必须走完整拆除链路 `down → deinit → uninstall`，不能只 `down` 后改环境变量再 `up`。**

`afs_do_down` 只 `systemctl stop`，不 `disable`，`agentos-afs-node` 与 `agentos-afs-meta` 仍是开机自启（`WantedBy=multi-user.target`，`up` 时 `enable --now`）。只 `down` 就改回 `autofs-nfs` 执行 `up`，两套 unit 会并存，重启后互相争抢两处互斥资源：

- **egress 根**（`/home/agentos/users`）：`agentos-afs-node` 的 `ExecStartPre` 调用 `afs-prepare-outlets.sh`，遇到 `autofs`/`autofs4` 会先 `umount -l` 再挂 tmpfs，autofs 的挂载面随之失效；
- **`127.0.0.1:18889`**：既是 `AFS_WORKSPACE_API_LISTEN` 也是 `WORKSPACE_API_LISTEN`，两者不能同时绑定。

`agentos-workspace` 是 `Type=simple` 且与 afs unit 无 `After`/`Before` 约束，谁先起不保证。无论哪种结果都不健康：afs 先起则 autofs 挂载被拆、`agentos-workspace` 绑不上端口；workspace-storage 先起则 AFS 初始化冲突。`uninstall` 会 `disable` 并删除 unit，从根上消除并存。

完整切换流程（每个节点执行，按生命周期逆序拆除）：

```bash
AGENTOS_STORAGE_BACKEND=afs bash deploy/agentos.sh down
AGENTOS_STORAGE_BACKEND=afs bash deploy/agentos.sh deinit       # 停 etcd + redis
AGENTOS_STORAGE_BACKEND=afs bash deploy/agentos.sh uninstall   # 关键：disable 并删除 afs unit
# 确认 /etc/systemd/system/agentos-afs-{node,meta}.service 已不存在
AGENTOS_STORAGE_BACKEND=autofs-nfs bash deploy/agentos.sh install
AGENTOS_STORAGE_BACKEND=autofs-nfs bash deploy/agentos.sh init
AGENTOS_STORAGE_BACKEND=autofs-nfs bash deploy/agentos.sh up
```

`deinit` 与随后的 `init` 对称：停掉 etcd + redis 并删 unit、保留数据，确认旧后端不依赖它们后再以新后端 bootstrap。

`uninstall` 默认保留 AFS 的 data/tls/bin，回切 afs 后端无需重新准备数据；仅 `uninstall --clean` 会清空 AFS 元数据、TLS/token、workspace 数据与 outlet egress 残留（`/home/agentos/users`，仅无挂载时；二进制与日志仍保留）。

#### jiuwenbox

- 配置文件：`deploy/jiuwenbox/default-policy.yaml`（`__JIUWENSWARM_EXTENSIONS_DIR__` 在各机启动时按该机已安装的 `jiuwenswarm` 模块路径替换）
- `module.sh` 为薄封装；启停逻辑在 `jiuwenbox_deploy.sh`
- 每台机器各启动一份 jiuwenbox（无 master/agent 差异）
- 已有实例时只报错、不自动清理（对齐 agent-runtime）；需先 `down` 再 `up`
- 前置：各目标机已安装 jiuwenswarm（含 `jiuwenbox-server`）
- 日志：`/var/log/agentos/jiuwenbox/jiuwenbox.log`（systemd `StandardOutput/StandardError` 追加写入，文件 0600；无 systemd 时 nohup 追加到同一文件）。`/etc/logrotate.d/agentos-jiuwenbox` 按每日或 100M 轮转、保留 14 份（`copytruncate`，无需重启）。仍可用 `journalctl -u jiuwenbox` 查看。旧路径 `/var/log/agentos/jiuwenbox.log` 不再写入，升级后也不会自动搬迁。可用 `JIUWENBOX_LOG_DIR` 覆盖日志目录。

#### agent-runtime

Agent 分布式运行时模块，具体选型为 **Agent DX 集群**（通过 `adxctl` 管理）。`install` 校验本机 `adxctl` 是否就绪，安装来源按优先级依次尝试：

1. 本机已有 `adxctl`（此前已安装过 release 包）
2. `ADX_RELEASE_TARBALL` 环境变量指定的发布包 tarball（解压后调用包内 install.sh）
3. `deploy/agent-runtime/adx-release/` 本地发布包目录（install 兜底调用其 install.sh；把解压后的发布包放置于此即可）

运行策略使用 `agent-runtime/defaults/` 中的固定 YAML，用户只配置集群 IP。
脚本准备私有环境绑定，由 ADX 原生变量展开，详见 [ADX 部署说明](agent-runtime/README.adx.zh.md)。
Workspace owner 软亲和默认开启；执行 `up`/`restart` 前设置 `AGENTOS_WORKSPACE_AFFINITY_ENABLED=false` 可关闭（显式设置需要支持 `workspace_affinity.enabled` 的 ADX 包）。
`master-nodes` 查询全部 Master IP；`coordinator-ip` 查询首个 Master IP，用于 Worker 引导连接。

`up` 默认 systemd 托管（`--no-systemd` 切进程模式）；`down` 停止本机组件；
`uninstall` 停止服务并移除 systemd unit（保留 `/opt/adx` 包）。

#### etcd

`install` 读取发布包根目录的 `etcd-linux-<arch>.tar.gz`（由 `build/build-v2.sh` 的
`build_etcd` 按 `x86_64`/`aarch64` 从 `deploy/etcd/artifacts.json` 固定 OBS 地址下载并校验后打入）。
每包包含配套的 `etcd`、`etcdctl`、Apache 许可证及来源清单。安装前校验压缩包和文件 SHA256、
ELF 架构与实际版本，然后切换 `/opt/agentos/etcd/current` 到不可变版本目录。
不修改已有 etcd 数据或自动重启服务；`uninstall` 也保留 etcd 二进制及数据，仅 `uninstall --clean` 会停止 etcd 并删除 `/var/lib/agentos/etcd`。

可用 `AGENTOS_ETCD_ROOT` 指定安装根目录，install 会将其持久化到
`/etc/agentos/etcd-root`（并写入 `~/.agentos/etcd-root`）；后续 `init`/`deinit`/`status`
以及 workspace/autofs 会自动复用该值，无需在每条命令前重复 export。需要回到默认目录时，
显式传入 `AGENTOS_ETCD_ROOT=/opt/agentos/etcd` 重新 install。断网安装时设置
`ETCD_ARCHIVE` 为对应架构的本地压缩包，仍须匹配清单中的 SHA256。服务优先使用此
安装目录的二进制，workspace 和 autofs 也使用配套 `etcdctl`。已有部署仍兼容 yr 包路径。

独立脚本 `deploy/etcd.sh` 管理 etcd unit 生命周期，`agentos.sh` 的 `init`/`deinit` 委托给它。

| 子命令 | 说明 |
| --- | --- |
| `up` | 生成并启动 `agentos-etcd.service`（非 etcd 节点跳过） |
| `down` | 停止并删除 unit（保留 `/var/lib/agentos/etcd` 数据） |
| `status` | 报告 `agentos-etcd.service` 的 systemd 状态 + client 端口连通性（非 etcd 节点显示 N/A） |
| `check` | 探测 etcd 集群是否可达（TCP 连通任一 etcd_node 的 client port 即通过） |
| `wait-migration` | 供 `agentos.sh up` 调用，先等待本地迁移完成，再检查目标集群；不启动服务 |
| `clean` | 清理 etcd 数据目录（交互确认，`-y/--yes` 跳过）；仅用于显式重置、数据损坏修复或全新 bootstrap，拓扑增减节点保留数据请用 `--etcd-inherit-node` |

| 环境变量 | 说明 | 默认值 |
| --- | --- | --- |
| `YR_ETCD_CLIENT_PORT` | etcd client 端口 | `32379` |
| `YR_HEALTH_CHECK_RETRIES` | up 健康检查重试次数 | `30` |
| `ETCD_JOIN_WAIT_SECONDS` | 非继承节点等待发现集群的秒数 | `300` |
| `ETCD_JOIN_RETRY_SECONDS` | 等待/加入重试间隔（秒） | `3` |
| `ETCD_INHERIT_WAIT_SECONDS` | 继承节点自举前发现窗口（秒） | `10` |

etcd 使用独立安装目录中的二进制。角色推导读取 `~/.agentos/deploy/config.yaml`（由 `scripts/config.py` 解析）。

- `init` 委托 `etcd.sh up`，保留已有数据（有数据用 existing 状态恢复；空数据在不传 `--etcd-inherit-node` 时全新 bootstrap）
- `down` 保留数据，便于 `restart`；`./etcd.sh clean` 仅用于显式重置、数据损坏修复或全新 bootstrap，**不要**为拓扑增减节点而清数据（保留数据增减节点用 `--etcd-inherit-node`）
- `up` 前置检查 etcd 可达性（`etcd.sh check`），不可达则报错引导先 `init`
- **TLS**：`security.certificate_path` 非空时，`etcd.sh up` 使用 `/run` 证书源提供的 common 证书/私钥/CA 启动
  `https://` client/peer URL，并启用 `client-cert-auth` / `peer-client-cert-auth`；`check`/`status`
  只探测 TCP 连通性。监听只绑回环或节点 IP，不使用 `0.0.0.0`；
  `etcd_nodes: ["0.0.0.0"]` 的单机调试配置会在 `up` 时解析为本机具体地址。
  **scheme 双向自动迁移**：`etcd.sh up` 会对比已有数据记录的 peer scheme 与当前目标 scheme
  （`certificate_path` 非空为 `https`，为空为 `http`）。标记缺失视为来源未知，会先离线读取 etcd backend
  成员表核实原 Peer 协议；核实为 `https` 时同协议重启，不会误触发 HTTP → HTTPS 迁移；无法判定时 fail-closed
  并输出保数据恢复路径，详见 [etcd 升级路径](../docs/zh/how-to/etcd-upgrade-paths.md)。单机直接按目标协议启动，健康后核对实际 Peer URL，仅在协议不一致时执行 `member update`。
  多机切换协议或已有 `.peer-migration.json` 时，原 unit 通过 `scripts/etcd_peer.py run` 在原数据目录迁移或续跑。
  先停业务，在全部 etcd 成员上执行 `init`，随后 `agentos.sh up` 自动调用 `wait-migration`，无需额外步骤。多机维护期间节点间需允许 TCP 32381，并隔离不可信网络。
  多机 `init` 返回只表示迁移服务已启动；单机等待正式实例健康后返回。不要执行 `clean`，也不要手工改写标记或删除状态文件。
  无迁移时 unit 直接启动 etcd。

  **HTTPS → HTTP 前提**：单成员直接启动目标协议并按实际成员表校正，不需要旧证书；多成员迁移要求原 HTTPS 的 tmpfs `material.env` 和 common 材料必须可读。默认目录为
  `/run/agentos/certs`（可通过 `AGENTOS_CERT_RUNTIME_DIR` 指定），文件为 `ca.crt`、`common/server.crt`、
  `common/server.key`（私钥权限 `0600` 或 `0400`）。unit 只传递清单中的 `AGENTOS_CERT_CA`、
  `AGENTOS_CERT_COMMON_CERT`、`AGENTOS_CERT_COMMON_KEY` 路径。若 `deinit`、`uninstall` 或重启清空了 tmpfs，
  须先用原 HTTPS 配置重新准备材料；缺失时迁移失败，不使用 `/etc/agentos/etcd-tls` 磁盘副本。

  **完成条件**：有数据的本机 etcd 成员须等 `agentos-peer-scheme` 与目标一致且 `.peer-migration.json` 已删除
  （本地等待上限 `ETCD_JOIN_WAIT_SECONDS`，默认 300 秒）。各角色在 Python 3、脚本和 etcdctl 可用时
  调用 `etcd_peer.py check`（最多等待 150 秒），核对正式成员地址、线性一致读和迁移完成状态。普通启动无需全员在线或探测 32381。
  多机迁移时各成员交叉检查临时 Peer 后在 `/_agentos/internal/peer-transition/` 下写入确认，全部确认后才更新成员表；正式实例健康后删除各自的键。该前缀保留给内部使用，迁移会增加全局 Revision；
  检查失败或工具缺失时返回非零，阻止业务启动。
  **限制**：`jiuwenswarm` 的 etcd 地址由 `configure.py` 在严格模式下渲染为 `https://`。
  `jiuwenbox` 在 `security.certificate_path` 非空时使用 `https://`。进程只读公共参数
  `JIUWENBOX_ETCD_TLS_CA/CERT/KEY`；部署脚本在三者都为空时，按 etcd 的方式从已导出的
  `AGENTOS_CERT_*` 或 `material.env` 填入 common 客户端证书。`agent-gateway` 的
  agent-registry 在 Registry TLS 打开时映射 `A2X_REGISTRY_ETCD_TLS_*` 并使用 `https://`。

##### 升级/扩容与数据继承

完整的升级路径支持矩阵、协议切换限制及不支持场景的兜底方案见
[etcd 升级路径](../docs/zh/how-to/etcd-upgrade-paths.md)。

升级或扩容（`etcd_nodes` 追加节点）时，可显式指定唯一的**数据继承节点**，由它把新节点加入现有集群并保留数据：

```bash
./agentos.sh init --etcd-inherit-node <IP>   # 等价于 ./etcd.sh up --etcd-inherit-node <IP>
./agentos.sh init --etcd-inherit-node=<IP>   # 也支持等号形式
```

- `<IP>` 必须是当前 `config.yaml` 的 `cluster.etcd_nodes` 成员；脚本按其在列表中的下标推导成员名 `etcd0/etcd1/...`。
- 仅当传入该参数时才启用发现/加入逻辑；未传时完全保持原有行为（有 `member/` 用 existing，空数据用 new），**不会**自动继承数据。
- 单节点部署无需指定：唯一 etcd 节点天然是数据节点。

多节点行为：

- 有数据的节点仍按 WAL 以 existing 恢复，不做发现/加入。
- 空数据节点先通过其他 etcd 节点的 peer `/members` 发现已有集群；已在成员表则直接 existing 加入，不在则自动 `member add` 后 existing 加入。
- 只有继承节点在完全发现不到集群时才允许 new 自举；其他空节点等待继承节点，超时报错，不会自举空集群。
- 全新部署（所有节点都无数据）即使传了参数也能正常拉起：继承节点 new 自举后集群尚未形成 quorum，peer `/version` 返回 `etcdcluster=not_decided`，此时其余空节点会同样按 new 完成同一次 bootstrap（成员 ID 由 `initial-cluster` 确定性生成），而不是用 existing 加入——etcd 会以 `incompatible with current running cluster` 拒绝尚未形成集群的 existing 加入。

启动顺序与拓扑约束：

- 升级/扩容时先启动全部旧 etcd 节点，再启动新增节点。
- 扩容新增节点只能追加在 `etcd_nodes` 末尾，保持旧节点顺序、成员名、IP、端口不变；改变顺序/名字会被成员表校验拒绝。
- 所有参与本次部署的 etcd 节点必须传同一个 `--etcd-inherit-node` 值，尤其新增空节点；遗漏的节点会按旧逻辑自举新集群，属于**错误用法**。

失败处理：

- `member add` 依赖与所有 voting member 连通（`--strict-reconfig-check=true`）；旧节点未全部启动会重试并最终报错，先启动全部旧 etcd 成员再重试。
- 多个 peer 返回不同 cluster-id、同名成员 peer URL 不一致、同名成员已有 client URL 但本机无数据时，`up` 会 fail-closed 拒绝启动。
- 加入后 `up` 会校验本机 peer `/members` 的 cluster-id、成员和 peer URL；失败时查看 `journalctl -u agentos-etcd`。

不在自动范围（需 etcd 快照恢复或手工 `etcdctl member remove/add`）：所有 etcd 数据目录都丢失、旧继承节点被移出新 `etcd_nodes`、成员记录残留但数据丢失。

#### redis（外置）

Redis 从 ADX coordinator 部署（supervisor 托管服务）中拆出，单独部署为
`agentos-redis.service`，生命周期随 `init`/`deinit`（与 etcd 同层，bootstrap 基础设施）：
仅 master 节点启动，ADX coordinator / worker 经 `redis_url` 外置接入。

`redis` 是**仅安装型模块**（`MODULES` 中排在 `agent-runtime` 之后，因二进制由 ADX 发布包交付）：

- `install`（`redis/module.sh:redis_install`）只做**可用性校验**（早失败）：
  依次尝试 `REDIS_BIN_PATH` → ADX release 内 `redis-server` → 系统 PATH；
  均不可用时 install 失败中止并提示（自备 redis 设 `REDIS_BIN_PATH`）。不安装任何文件。
- `uninstall`（`redis_uninstall`）默认保留数据与运行中的服务（仅 `uninstall --clean` 会停止 redis 并删除 `/var/lib/agentos/redis`），
  仅打印提示「停服务请用 `agentos.sh deinit`」。

- 二进制复用 ADX release 内的 `redis-server`（`agent-runtime install` 解压；`REDIS_BIN_PATH` 可覆盖）
- 数据落 `/var/lib/agentos/redis`（AOF，`appendfsync everysec`），`down`/`deinit`/`uninstall` 默认均保留，仅 `uninstall --clean` 清空
- 内置 Redis 在明文和 mTLS 下均免密码。部署网络须受信；明文模式下能连到 Redis 端口的客户端均可读写，mTLS 模式还要求有效的客户端证书。多机只绑定回环和本机 Master 地址，`cluster_nodes` 可省略。升级先在 Master 执行 `agentos.sh init` 应用 Redis 配置，再在各节点执行 `agentos.sh up` 更新连接。
- `up` 前置检查 redis 可达性（`redis.sh check`；master 探测本机，非 master 探测 coordinator-ip；设置了 `ADX_REDIS_URL` 时跳过）

独立脚本 `deploy/redis.sh` 管理 unit 生命周期，`agentos.sh` 的 `init`/`deinit` 委托给它。

| 子命令 | 说明 |
| --- | --- |
| `up` | 生成并启动 `agentos-redis.service`（非 master 节点跳过；保留数据） |
| `down` | 停止并删除 unit（保留 `/var/lib/agentos/redis` 数据） |
| `status` | 报告 `agentos-redis.service` 的 systemd 状态 + PING 探测（非 master 节点显示 N/A） |
| `check` | 探测 redis 是否可达（master 探测本机 127.0.0.1，非 master 探测 coordinator-ip） |
| `clean` | 清理 redis 数据目录（交互确认，`-y/--yes` 跳过） |

| 环境变量 | 说明 | 默认值 |
| --- | --- | --- |
| `ADX_REDIS_PORT` | redis 端口（与 agent-runtime 部署一致） | `6379` |
| `REDIS_BIN_PATH` | redis-server 显式路径 | ADX release 内 |

**mTLS**：`security.certificate_path` 非空时，`redis.sh up` 使用 common 档位证书
启动 `tls-port`（`port 0`）并设置 `tls-auth-clients yes`，启用 TLS1.2/1.3 与显式安全套件，
`bind` 收敛为 `127.0.0.1` + 本机节点 IP（多 master 拓扑取本机匹配到的 master IP，不固定 `master_nodes[0]`）；
健康检查使用 `redis-cli --tls --cacert <common CA> --cert <internal 证书> --key <internal 私钥>`。
redis-server 必须由 `BUILD_TLS=yes` 构建；ADX 侧 `redis_url` 使用 `rediss://`，
CA 与客户端证书/私钥通过 `ADX_REDIS_TLS_CA/CERT/KEY` 注入各 ADX 进程（客户端使用 internal 档位，
与服务端 common 私钥分离）。外置 Redis 设置 `ADX_REDIS_URL` 时直接使用该 URL（`rediss://` 必须同时
提供 `ADX_REDIS_TLS_CA/CERT/KEY`），不依赖本机 common 档位/口令文件，外置服务所需的用户名和密码仍可写在该 URL 中。
内置服务配置或证书变化时，重复运行 `init` 将重启 Redis 并复用原数据目录。
Redis 在 `init` 时设置开机自启；主机重启后由 `agentos-certs-prepare.service`
从 `/run` 证书源重建证书后，再启动 `agentos-redis.service`（Platform 集成部署中
prepare 以弱依赖排在 `platform-security-materialize.service` 之后；独立部署需由
外部机制在 prepare 前恢复 `/run` 证书源，否则 fail-closed）。

#### agent-gateway

A2X 注册中心（a2x-registry 后端 + sqlite 存储），优先 systemd 托管，无 systemd 时回退 nohup 后台进程。

| 环境变量 | 说明 | 默认值 |
| --- | --- | --- |
| `A2X_REGISTRY_PORT` | 注册中心监听端口 | `4003` |
| `A2X_REGISTRY_TLS_CERTFILE` | mTLS 服务端证书路径（三者齐全才开启） | 空（纯 http） |
| `A2X_REGISTRY_TLS_KEYFILE` | mTLS 服务端私钥路径 | 空 |
| `A2X_REGISTRY_TLS_CA_CERTS` | mTLS CA 证书路径 | 空 |
| `A2X_REGISTRY_RUN_DIR` | 运行目录（PID 文件） | `/var/run/agentos` |
| `A2X_REGISTRY_LOG_DIR` | 日志目录（nohup 模式按天新建日志） | `/var/log/agentos` |
| `A2X_REGISTRY_LOG_RETENTION_DAYS` | 日志保留天数 | `7` |
| `HEALTH_CHECK_RETRIES` | up 健康检查重试次数 | `15` |
| `STOP_WAIT_RETRIES` | down 停止等待重试次数 | `10` |

监听地址（`A2X_REGISTRY_BIND`）推导优先级：
1. `config.yaml` 的 `cluster.ingress_virtual_ip`（VIP）
2. `--ip` 指定的 IP（`BIND_IP` 环境变量）
3. 本机网卡 IP（`hostname -I`）
4. `127.0.0.1`

> 注意：注册中心后端禁止 `A2X_REGISTRY_BIND=0.0.0.0`，故只能绑定具体 VIP。

systemd 模式下，`install` 时会复制 `check-ingress-master.sh` 到 `/usr/local/bin/agentos-check-ingress-master`，作为 unit 的 `ExecStartPre`：本机未持有 `ingress_virtual_ip` 时阻止服务启动（fail-closed）。`up` 钩子只做幂等启动，不做 master 判定。

whl 包来源：`install` 时从 agentos 根目录匹配 `a2x_registry-*-py3-none-any.whl`。

#### jiuwenswarm

通过 `module.sh → deploy.sh → agentos_handler.sh` 部署 Python Gateway/Web；最后一层由 OS 提供，Swarm 原有 Gateway/Web handler 保持原版。部署脚本来自 Swarm archive 的 `deploy/yuanrong`；本仓库负责本机 wheel 安装、状态查询、卸载及 ADX 配置准备。Gateway 通过本节点 ADX HTTPS Ingress，AgentServer 使用 Supervisor，
工具使用 gVisor（runsc）；配置和凭据由发布包脚本闭环准备。

`deploy/jiuwenswarm/.env.custom` 仅保留可选的模型业务参数：
`MODEL_PROVIDER`、`MODEL_NAME`、`API_BASE`、`API_KEY`，以及 `EMBED_MODEL`、
`EMBED_API_BASE`、`EMBED_API_KEY`。已有模型、IAM、会话与 workspace 数据保留。

#### skillscan

运行配置：`~/.agentos/skillscan/skillscan.env`（默认 600）。主要变量：

| 变量 | 说明 |
| --- | --- |
| `SKILLSCAN_HOST` / `SKILLSCAN_PORT` | 监听地址/端口，默认 `127.0.0.1:8310`；需要对外时在 env 中显式改 host。该 REST 服务无内置认证（`SCANNER_AGENTOS_AUTH_TOKEN` 服务端不校验），绑定非回环地址时 `up` 会打印警告，须用防火墙按来源限制或加带认证的反向代理 |
| `SKILLSCAN_SRC` | 可选；指向包含 `src/security_skill_scan` 的仓库根目录（开发/当前目录模式）；留空则使用已安装的 `openjiuwen-security` 包 |
| `API_BASE` / `API_KEY` / `MODEL_NAME` | LLM 凭据；节点级配置，由管理员在 `skillscan.env` 直接填写 vLLM/SGLang/任意 OpenAI 兼容服务。`API_BASE` 须写到 OpenAI 兼容入口的 `/v1`（服务端在其后拼 `/chat/completions`）。注意：LLM 阶段调用失败只会降级为 `stage_warning`，扫描仍返回 `completed`/`none`，因此 `up` 会用一次 `max_tokens=1` 请求探测端点，失败即告警 |
| `SKILLSCAN_RUN_DIR` / `SKILLSCAN_LOG_DIR` | PID/日志目录，默认 `/var/run/agentos`、`/var/log/agentos` |

LLM 配置：`skillscan` 是节点级服务，只读取 `~/.agentos/skillscan/skillscan.env`，**不读取任何 jiuwenswarm 用户实例的模型配置**（同一节点可能有多个用户、各自不同模型），也不继承调用方 shell 里的 `API_*` 变量。管理员在该文件直接填 `API_BASE`（vLLM/SGLang 的 OpenAI 兼容入口，如 `http://127.0.0.1:8000/v1`）、`API_KEY`、`MODEL_NAME` 即可；修改后 `module.sh up` 或重启 `agentos-skillscan` 生效。首次 `install` 生成的 `~/.agentos/skillscan/llm_config.yaml` 使用 `${API_BASE:-}` 等占位符，由 `security_skill_scan` 在加载配置时展开，密钥不进入 unit 文件。未配置时服务可以启动，但扫描会失败，`install`/`up` 会打印告警。依赖：`deploy/requirements.txt` 中的 `openjiuwen-security==0.0.3b4`。启停：`bash deploy/skillscan/module.sh up|down|status`，或随 `agentos.sh` 统一编排。

#### whl 包来源

`install` 时统一从 agentos 根目录（`deploy` 的同级目录）获取 whl 包：

- **jiuwenswarm**：匹配 `jiuwenswarm-*-py3-none-any.whl`
- **gateway**：匹配 `openjiuwen_agent_gateway-*-py3-none-any.whl`（拆仓后的 `openjiuwen-agent-gateway`，随 jiuwenswarm 模块以 `--no-deps` 一并安装；兼容旧名 `agent_gateway-*-py3-none-any.whl`）
- **a2x-registry**：匹配 `a2x_registry-*-py3-none-any.whl`（agent-gateway 模块）

ADX SDK 从包内 `adx-release.tar.gz` 校验 manifest 后安装。

---

## 开发者指南：新增模块

模块通过 `deploy/<module>/module.sh` 提供钩子。安装与启动使用不同顺序，失败处理与只读状态输出也有独立约定；完整示例和注册说明见[新增部署模块](../docs/zh/how-to/add-deploy-module.md)。

## Python Gateway + ADX 发布包部署

统一入口默认采用 ADX Gateway，参数、包内 Core/Swarm/SDK 安装、Supervisor/gVisor（runsc）
接线与服务生命周期见 [ADX 部署接线](agent-runtime/README.adx.zh.md#发布包统一部署入口)。
启动等待实际 ADX API 就绪。

### Supervisor cgroup 后端

Supervisor 由 Jiuwenbox 自动选择 cgroup 后端：优先使用提供 memory、cpu、pids
controller 的 cgroup v2，其次选择提供这些 controller 的 cgroup v1。ADX 节点启动时
按相同规则预检可用性，使用 v1 时还需 Linux pidfd 支持。发布包模板沿用自动探测，
只下发资源限制；已有沙箱的恢复和清理按实际 cgroup 层级执行。
