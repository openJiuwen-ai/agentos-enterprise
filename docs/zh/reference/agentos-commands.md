# agentos 命令参考

`deploy/agentos.sh` 是统一部署入口，按 `MODULES` 数组声明的顺序编排各组件。当前注册模块：`etcd`、`workspace-storage` / `afs`（按存储后端二选一）、`jiuwenbox`、`agent-runtime`、`redis`、`agent-gateway`、`jiuwenswarm`。

## 生命周期

三对互逆操作，嵌套如括号：

```
install  ↔  uninstall     装/卸 whl（最外层）
  init   ↔  deinit        bootstrap / 拆 etcd（中层，一次性）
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
| `init` | 启动 etcd（委托 `etcd.sh up`，非 etcd 节点自动跳过）。保留已有 etcd 数据实现平滑升级；彻底清理数据需显式执行 `./etcd.sh clean` |
| `up` | 按声明顺序部署全部应用组件（前置检查 etcd 可达，不可达则提示先 `init`） |
| `down` | 逆序停止全部应用组件（不动 etcd） |
| `restart` | 重启全部应用组件（先 down 再 up；不含 init / deinit） |
| `status` | 查询全部组件运行状态（只读探测，含 etcd；退出码 0 = 全部 running/stopped，1 = 存在 failed） |
| `deinit` | 停止 etcd + 删除 unit（委托 `etcd.sh down`，保留数据） |
| `uninstall` | 在本机卸载全部组件的 whl 包。**与 install 严格使用同一 Python 环境（默认 python3.11，需在 PATH 中）**；缺失时不回退其他解释器，卸载失败在结尾汇总告警 |

## 选项

| 选项 | 说明 |
|------|------|
| `--ip IP` | 指定本机使用的非回环 IPv4，所有子组件统一使用该地址。配置了 `cluster.cluster_nodes` 时须属于该名单；字段缺省时只校验为本机持有的非回环、非通配地址。可置于命令前或命令后 |
| `-h`, `--help` | 显示帮助信息 |

`cluster.cluster_nodes` 为可选字段，但启用 AFS 时必须配置非空节点名单，名单须由具体、非回环且不重复的 IPv4 地址组成，且本机 IP 必须包含在名单中，指定 `--ip` 不能替代该字段。未配置该字段且未指定 `--ip` 时，按 `master_nodes`、`etcd_nodes` 的顺序查询 IPv4 路由，选取其中属于本机接口的非回环、非通配 `src` 地址；先尝试 Master，再尝试 etcd。列表中的控制节点是路由目标，Agent 的源地址无需出现在这些列表中。若均无法选出地址，会提示检查路由或显式指定 `--ip`。配置了 `cluster_nodes` 时，自动选址仍限定在该名单与本机接口地址的交集中。

## 常用环境变量

| 变量 | 说明 | 默认值 |
|------|------|--------|
| `AGENTOS_STORAGE_BACKEND` | workspace 存储后端：`afs` / `autofs-nfs` | `afs` |
| `YR_PYTHON_VERSION` | Python 版本 | `3.11` |
| `YR_PKG_BASE` | yuanrong whl 来源（URL 基址或本地目录） | agentos 根目录 |
| `AGENTOS_SSH_KEY` | agent SSH 直连私钥路径 | `/root/.ssh/agent_key` |
| `AGENTOS_SSH_BACKEND_PUBLIC_DIR` | 挂进实例的公钥目录（须含 `authorized_keys`） | `/root/.ssh/agent_pub` |

> tracing 开关用法（由 `~/.agentos/deploy/config.yaml` 顶层 `trace_otlp_endpoints` 控制，部署时一键配置，重启 agentos-executor 后生效；Gateway 侧重启 jiuwenswarm-gateway 后生效）：
>
> ```yaml
> # 编辑 ~/.agentos/deploy/config.yaml（install 持久化的副本，up 直接读它）
> trace_otlp_endpoints: ["10.0.0.1:4317"]        # 开启：取第一个地址注入全部组件
> # trace_otlp_endpoints: ["10.0.0.1:4317", "10.0.0.2:4317"]   # 主备（备用项为配置储备）
> # trace_otlp_endpoints: []                     # 关闭（默认）
> ```
> ```bash
> ./agentos.sh up
> ```
>
> 配置文件生效规则：`up` 读取的是 `install` 时持久化到 `~/.agentos/deploy/config.yaml` 的副本——直接修改该副本后 `up` 立即生效；修改仓库/安装包内的 `deploy/config.yaml` 则需重新执行 `install` 同步（`install` 会用安装包 deploy 目录整体覆盖 `~/.agentos/deploy`，注意此前对副本的修改会被覆盖）。
> 地址为 **host:port 形式，不要带 `http://` 前缀**（otel-go v1.24.0 限制；带前缀会被部署脚本剥离并告警）；参考栈 `jiuwenswarm/deploy/observability`（collector 4317，需先拉起）。主备语义：**取第一个地址注入**（部署级主备），主地址不可达时修改列表后重新 `up` 切换。关闭时不注入任何 tracing 管道（等价现状默认）；collector 不可达不影响业务，仅 span 丢失。
>
> AgentRuntime（ADX）复用同一开关：`up` 将地址写入 coordinator / node / ingress-api 三份部署 YAML 的 `tracing.endpoints`。ADX 只支持 OTLP/HTTP，列表中的 `4317` 会自动映射为同地址的 `4318`；Collector 需同时开放 `4317`（gRPC）与 `4318`（HTTP），且地址必须从沙箱内 Execd 可达（不能写 `127.0.0.1`/`localhost`）。默认 `shutdown_mode=preserve` 下，开关只对之后新建的 Environment/沙箱生效，既有沙箱需重建才能切换。

## etcd.sh 子命令

`deploy/etcd.sh` 独立管理 etcd unit 生命周期（`agentos.sh` 的 `init` / `deinit` 委托给它）：

| 子命令 | 说明 |
|--------|------|
| `up` | 生成并启动 `agentos-etcd.service`（非 etcd 节点跳过） |
| `down` | 停止并删除 unit（保留 `/var/lib/agentos/etcd` 数据） |
| `status` | 报告 systemd 状态 + client 端口连通性（非 etcd 节点显示 N/A） |
| `check` | 探测 etcd 集群是否可达（TCP 连通任一 etcd_node 的 client port 即通过） |
| `clean` | 彻底清理 etcd 数据目录（默认无交互确认） |

| 环境变量 | 说明 | 默认值 |
|----------|------|--------|
| `YR_ETCD_CLIENT_PORT` | etcd client 端口 | `32379` |
| `YR_HEALTH_CHECK_RETRIES` | up 健康检查重试次数 | `30` |
