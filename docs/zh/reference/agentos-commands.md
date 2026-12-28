# agentos 命令参考

`deploy/agentos.sh` 是统一部署入口，按 `MODULES` 数组声明的顺序编排各组件。当前注册模块：`etcd`、`workspace-storage` / `afs`（按存储后端二选一）、`jiuwenbox`、`agent-runtime`、`redis`、`agent-gateway`、`jiuwenswarm`、`skillscan`、[system-mcp-server](../how-to/system-mcp-server.md)。

## 生命周期

三对互逆操作，嵌套如括号：

```
install  ↔  uninstall     装/卸 wheel 与二进制（最外层）
  init   ↔  deinit        bootstrap / 停 etcd + Redis（中层，保留数据）
    up   ↔  down          起/停应用服务（最内层，可反复）
```

拆除顺序天然逆序：`down → deinit → uninstall`。

## 命令

```bash
bash deploy/agentos.sh <COMMAND> [OPTIONS]
```

| 命令 | 说明 |
|------|------|
| `install` | 在本机安装全部组件的 whl 包（不启动服务；deploy 目录持久化到 `~/.agentos/`） |
| `init` | 启动 etcd + Redis（委托独立脚本，非对应角色节点跳过）。保留已有 etcd 数据实现平滑升级；彻底清理数据需显式执行 `./etcd.sh clean` |
| `up` | 按声明顺序部署全部应用组件（前置检查 etcd / Redis 可达，不可达则提示先 `init`） |
| `down` | 逆序停止全部应用组件（不动 etcd / Redis） |
| `restart` | 重启全部应用组件（先 down 再 up；不含 init / deinit） |
| `status` | 查询全部组件运行状态（只读探测，含 etcd / Redis；退出码 0 = 全部 running/stopped，1 = 存在 failed） |
| `deinit` | 停止 Redis + etcd 并删除对应 unit（委托独立脚本，保留数据） |
| `check` / `preflight` | 只读证书部署校验，当前不代表全部安全/业务检查 |
| `migrate` | 在新安装包目录执行迁移；autofs-nfs 路径在 down 前搬迁数据，AFS 原地认领，只运行时配置迁移 |
| `create-user <username>` | 创建用户家目录和模板；--force 会删除重建，需独立确认数据影响 |
| `uninstall` | 按组件钩子移除安装资产，保留各模块约定的数据/二进制目录。**与 install 严格使用同一 Python 环境（默认 python3.11，需在 PATH 中）**；失败钩子在结尾汇总并返回非零。加 `--clean` 时额外停止 etcd/Redis 并清空本地 etcd、Redis、AFS 元数据与 workspace 数据（`autofs-nfs` 后端清 workspace-storage 数据根），并清理 AFS outlet egress 残留（`/home/agentos/users`，仅无挂载时）；交互确认，`--yes` 跳过确认，多机需逐节点执行 |

## 选项

| 选项 | 说明 |
|------|------|
| `--clean` | 仅 `uninstall` 支持：卸载后清空本地数据（etcd `/var/lib/agentos/etcd`、Redis `/var/lib/agentos/redis`、AFS 元数据/TLS/token 与 workspace `/home/agentos/.users`；`autofs-nfs` 后端清 workspace-storage 数据根），并清理 AFS outlet egress 残留（`/home/agentos/users`，仅无挂载时）；日志保留。不加时保留全部数据 |
| `-y`, `--yes` | 仅 `uninstall --clean` 支持：跳过交互确认；非交互脚本必须显式传入 |
| `--ip IP` | 指定角色判定与节点配置使用的本机非回环 IPv4；监听和通告地址仍遵循各组件配置。配置了 `cluster.cluster_nodes` 时须属于该名单；字段缺省时须为本机持有的非通配地址。可置于命令前或命令后 |
| `--etcd-inherit-node IP` | 仅 `init` 支持。多机升级或扩容时指定持有旧 etcd 数据的节点 IP（须在 `etcd_nodes` 中）；所有 etcd 节点传同一个值。未传时保持原有语义：有数据目录按 `existing` 恢复，空数据节点按 `new` 自举 |
| `-h`, `--help` | 显示帮助信息 |

`cluster.cluster_nodes` 为可选字段，但启用 AFS 时必须配置非空节点名单，名单须由具体、非回环且不重复的 IPv4 地址组成，且本机 IP 必须包含在名单中，指定 `--ip` 不能替代该字段。未配置该字段且未指定 `--ip` 时，按 `master_nodes`、`etcd_nodes` 的顺序查询 IPv4 路由，选取其中属于本机接口的非回环、非通配 `src` 地址；先尝试 Master，再尝试 etcd。列表中的控制节点是路由目标，Agent 的源地址无需出现在这些列表中。若均无法选出地址，会提示检查路由或显式指定 `--ip`。配置了 `cluster_nodes` 时，自动选址仍限定在该名单与本机接口地址的交集中。

## 常用环境变量

| 变量 | 说明 | 默认值 |
|------|------|--------|
| `AGENTOS_STORAGE_BACKEND` | workspace 存储后端：`afs` / `autofs-nfs` | `afs` |
| `AFS_META_STORE` | AFS Meta 存储后端。默认使用首个 master 上的 `${AFS_DATA_ROOT}/meta`。升级时如需沿用 etcd，请显式设置 `etcd`，切换后端不会迁移元数据。 | `local-file` |
| `PYTHON_VERSION` | Python 版本 | `3.11` |
| `ADX_RELEASE_TARBALL` | ADX 离线安装包路径 | deploy 同层 adx-release.tar.gz |
| `AGENTOS_MODULES` | 显式覆盖 install/up 模块及顺序 | 按存储后端推导 |

## Tracing 配置

统一输入为持久化 `~/.agentos/deploy/config.yaml` 顶层的 `trace_otlp_endpoints`。通过 up 重新渲染并启动对应服务；修改安装包模板与修改持久化副本不是同一操作，重新 install 前须核对配置保存规则。

```yaml
trace_otlp_endpoints: ["10.0.0.1:4317"]
# trace_otlp_endpoints: []  # 关闭
```

```bash
bash deploy/agentos.sh up
```

使用 `host:port`；当前部署向组件注入第一个地址，其余地址不表示自动故障切换。Python 组件使用 OTLP/gRPC，ADX 将其转换为 OTLP/HTTP，4317 映射为 4318；Collector 需开放对应协议且从沙箱 Execd 可达，不能填写仅宿主可见的 localhost。

up 会同步相关模板和存量用户 trace 字段；运行中 Agent 需要重启。ADX 默认 shutdown_mode=preserve 下，既有 Environment/沙箱需要重建才能切换沙箱侧 tracing。Collector 可达性和实际 span 接收仍需单独验证。

## etcd.sh 子命令

`deploy/etcd.sh` 独立管理 etcd unit 生命周期（`agentos.sh` 的 `init` / `deinit` 委托给它）：

| 子命令 | 说明 |
|--------|------|
| `up` | 生成并启动 `agentos-etcd.service`（非 etcd 节点跳过） |
| `down` | 停止并删除 unit（保留 `/var/lib/agentos/etcd` 数据） |
| `status` | 报告 systemd 状态 + client 端口连通性（非 etcd 节点显示 N/A） |
| `check` | 探测 etcd 集群是否可达（TCP 连通任一 etcd_node 的 client port 即通过） |
| `clean` | 彻底清理 etcd 数据目录（交互确认；-y / --yes 跳过确认） |

| 环境变量 | 说明 | 默认值 |
|----------|------|--------|
| `YR_ETCD_CLIENT_PORT` | etcd client 端口 | `32379` |
| `YR_HEALTH_CHECK_RETRIES` | up 健康检查重试次数 | `30` |
