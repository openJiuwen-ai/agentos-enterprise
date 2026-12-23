# etcd 升级路径与兼容性矩阵

本文列出当前 AgentOS 内置 etcd 部署逻辑支持的数据保留升级、Peer 协议切换、节点扩容路径，以及不支持场景的处理方式。部署参数和基础生命周期见[部署指南](../../../deploy/README.zh.md)和[多机集群部署](./deploy-multi-node.md)。

## 判定规则

- **目标协议**由 `security.certificate_path` 决定：非空为 `https`，为空为 `http`。
- 已有数据记录的协议来自 `/var/lib/agentos/etcd/agentos-peer-scheme`；标记缺失视为**来源未知**，启动前会从 etcd backend 成员表离线核实原 Peer 协议（`http`/`https`），不再默认按 `http` 处理；无法判定时 fail-closed 并给出保数据恢复路径。
- 内置自动迁移保留原数据目录、WAL、快照、Cluster ID 和 Member ID，通过 etcd 原生 `member update` 修改成员 Peer URL，不重建集群。
- 下表“支持”指无需 Deployer/Platform 额外编排，也不使用 `clean`、`--force-new-cluster` 或独立快照恢复；但**扩容必须显式使用 `init --etcd-inherit-node <IP>`**，不能只改 `config.yaml` 后执行普通 `init/up`。
- `etcd_nodes` 的顺序决定成员名 `etcd0`、`etcd1`……；扩容只能追加节点，不能插入、删除、重排或修改已有节点的名称/IP/顺序。
- 默认端口：Client `32379`，正式 Peer `32380`，多机迁移临时 Peer `32381`。
- 多机协议迁移期间所有旧 etcd 成员需要同时在线；节点间需放通 TCP `32381` 并隔离不可信网络。
- 协议切换时必须先停止业务；切换完成后由 `agentos.sh up` 中的 `wait-migration` 确认迁移完成，再启动业务。

## 先看场景：是否走默认生命周期

**默认的 `down → deinit → uninstall → install → init → up` 只适用于“同拓扑升级/同拓扑协议切换”**，即 `etcd_nodes` 成员集合和顺序不变。它不会自动完成扩容、缩容、节点替换，也不能在一步内同时改拓扑和协议。

| 场景 | 命令形态 | 说明 |
| --- | --- | --- |
| 同拓扑升级、同拓扑 HTTP ↔ HTTPS 切换 | 所有节点执行普通 `init`（不带 `--etcd-inherit-node`） | 修改 `config.yaml` 时保持 `etcd_nodes` 不变；完整包升级按 `down → deinit → uninstall → install → init → up`，仅切协议可走 `down → init → up` |
| 追加节点扩容（单机 → 多机、多机追加节点） | 所有 etcd 节点执行 `./agentos.sh init --etcd-inherit-node <旧etcd节点IP>` | **必须显式传参**，且所有 etcd 节点传同一个旧节点 IP；`up` 不接受该参数，只在 `init` 传入 |
| 拓扑和协议同时变化 | 拆成两步：一次只做协议切换（普通 `init`），一次只做扩容（带 `--etcd-inherit-node` 的 `init`） | 不能在同一次 `init` 中完成 |
| 缩容、删除节点、节点替换、IP/顺序变化 | 不走默认生命周期 | 需手工 `etcdctl member remove/add`，或快照/清库重建 |
| 清理重建、快照恢复、独立脚本规避 | 按文末方案 B/C/D | 不属于默认升级流程 |

> **扩容注意事项**：只修改 `config.yaml` 的 `etcd_nodes` 后直接执行普通 `./agentos.sh init` / `./agentos.sh up` 不会把新增节点加入原集群；新增空节点会按全新 `state=new` 自举出一个独立集群。必须使用 `./agentos.sh init --etcd-inherit-node <旧etcd节点IP>`，并先启动全部旧 etcd 节点，再逐台启动新增节点。

## 协议切换与节点扩容支持矩阵

自动迁移只处理“拓扑不变”或“在 `etcd_nodes` 末尾追加节点”两类拓扑场景；每个单元格表示该场景下 HTTP / HTTPS 之间切换是否支持。其中扩容列均按上文的 `--etcd-inherit-node` 方式执行，不是普通 `init/up`：

| 拓扑场景 | HTTP → HTTP | HTTP → HTTPS | HTTPS → HTTPS | HTTPS → HTTP |
| --- | --- | --- | --- | --- |
| 单机（不扩容） | 支持 | 支持 | 支持 | 支持（不需要旧证书） |
| 多机（不扩容） | 支持 | 支持 | 支持 | 有条件支持（需要原 HTTPS 证书材料可读，见下文） |
| 单机 → 多机（扩容） | 支持 | 单步不支持，拆两步 | 支持 | 单步不支持，拆两步 |
| 多机追加节点（扩容） | 支持 | 单步不支持，拆两步 | 支持 | 单步不支持，拆两步 |

说明：

- **HTTP → HTTPS**：目标 HTTPS 证书材料（`security.certificate_path` 及对应 CA/common 证书）必须先准备好。
- **HTTPS → HTTPS**：所有 etcd 成员必须使用同一套兼容的证书/CA 材料；更换证书时需要重启全部 etcd 进程加载新证书。扩容时新增节点与旧节点证书必须互信。
- **HTTPS → HTTP**：单机直接生效，不依赖旧证书；多机需要原 HTTPS 集群的 `/run/agentos/certs/material.env` 及其 CA、common 证书、私钥仍可读，详见“多机 HTTPS → HTTP：旧证书问题”。单机 HTTPS → 多机 HTTP 可拆两步且不依赖旧证书。
- 拓扑和协议同时变化不能一步完成，拆分方式见“拓扑和协议同时变化：拆成两步”。

其他不支持自动迁移的拓扑变化：

| 场景 | 支持情况 | 处理方式 |
| --- | --- | --- |
| 多机缩容到单机 / 删除节点 | 不支持自动 | 手工 `etcdctl member remove`（方案 A），或快照/清库重建（方案 B/C） |
| 节点替换、IP 变更、顺序调整、中间插入/删除 | 不支持自动 | 旧成员未移除时同名/IP 校验会拒绝启动；手工 remove/add（方案 A），或快照/清库重建 |
| 全部 etcd 数据目录丢失，或继承节点被移出新 `etcd_nodes` | 不支持自动 | 使用已有快照恢复或清库重新部署（方案 B/C）；不要依赖 `--etcd-inherit-node` 从空数据恢复旧集群 |
| 多节点证书不一致、混合 HTTP/HTTPS 成员 | 不支持 | 先统一所有 etcd 节点的协议和证书材料；否则 fail-closed 拒绝启动 |

### 同拓扑协议切换步骤

适用于上表中“单机（不扩容）”和“多机（不扩容）”两行，使用默认生命周期，`init` 不带额外参数：

```bash
# 1. 所有业务节点停止业务
./agentos.sh down

# 2. 修改所有节点 config.yaml 中的 security.certificate_path（或保持为空）
#    保持 cluster.etcd_nodes 的成员顺序、IP 不变

# 3. 所有 etcd 节点执行（不要加 --etcd-inherit-node）
./agentos.sh init

# 4. 按部署生命周期执行 up；业务 up 会检查等待迁移完成
./agentos.sh up
```

完整发布包升级时在第 1 步后按既有流程执行 `deinit → uninstall → install`，再执行第 3、4 步；仅切换协议且未卸载重装时可省略这几个步骤。

多机迁移期间不要执行 `clean`，不要手工改写 `agentos-peer-scheme`，不要删除 `.peer-migration.json`。

### 协议标记缺失：核实原协议后再启动（保数据）

`agentos-peer-scheme` 在 etcd 启动或迁移完成时写入。若历史数据目录存在 `member/` 但标记缺失，脚本会区分“来源未知”和“已确认是 HTTP”：先离线读取 `member/snap/db` 中的成员表 `peerURLs` 核实原协议。核实为 `http` 时按原协议启动或执行 HTTP → HTTPS 迁移；核实为 `https` 时同协议重启，不会误触发 HTTP → HTTPS 迁移，从而保留原 Cluster ID、Member ID 和业务数据。

若 backend 成员表损坏、混合协议或无法解析，启动会 fail-closed 拒绝猜测监听协议，并输出恢复指引。保数据恢复步骤：

1. 停止全部业务和 etcd，备份 `/var/lib/agentos/etcd` 原目录或磁盘快照。
2. 通过同集群其它健康成员的标记、旧配置，或用原协议参数连接健康成员执行 `etcdctl member list`，确认原 Peer 协议。
3. 确认后，在每个缺少标记的 etcd 节点把原协议（仅 `http` 或 `https`）写入 `/var/lib/agentos/etcd/agentos-peer-scheme`，再按目标配置执行 `init`/`up`；原数据和成员身份会保留。
4. 若确实无法确认原协议，不要手工猜测写入标记；保留备份后按方案 C 自打快照并清库重建。

### 追加节点扩容步骤

适用于上表中同协议扩容（HTTP → HTTP、HTTPS → HTTPS）场景（新节点必须是空数据节点）。**此场景不属于默认 `init/up` 流程，必须使用 `--etcd-inherit-node`**：

```bash
# 1. 所有业务节点停止业务；按需完成发布包升级（deinit -> uninstall -> install）
./agentos.sh down

# 2. 所有节点使用同一份 config.yaml；etcd_nodes 仅在末尾追加新节点
#    保持旧节点的顺序、成员名、IP、端口不变
#    HTTPS 扩容还需所有节点准备好同一套相互兼容的 HTTPS 证书材料

# 3. 先启动全部旧 etcd 节点（有数据节点会按 existing 恢复，不执行 member add）
./agentos.sh init --etcd-inherit-node <旧etcd节点IP>

# 4. 再逐台启动新增 etcd 节点（所有 etcd 节点传同一个继承节点 IP）
./agentos.sh init --etcd-inherit-node <旧etcd节点IP>

# 5. 执行 up，确认成员表已包含全部目标节点后启动业务
./agentos.sh up
```

注意：

- 普通 `./agentos.sh init`（不带 `--etcd-inherit-node`）不会触发集群发现和 `member add`，不能用于扩容。
- `<旧etcd节点IP>` 必须是当前 `config.yaml` 中 `cluster.etcd_nodes` 的旧成员 IP，不能填新增节点自己的 IP。
- 所有 etcd 节点（包括已有数据的旧节点和空数据的新节点）都要传同一个 `--etcd-inherit-node`；旧节点有本地数据时会直接按 existing 启动。
- 不要漏传 `--etcd-inherit-node`：新增空节点遗漏该参数会自举一个独立新集群。
- 建议逐台新增节点，避免并发 `member add`。
- `member add` 依赖与所有投票成员连通；旧节点没有全部启动时会重试并最终失败，先启动全部旧 etcd 成员后重试。

### 拓扑和协议同时变化：拆成两步

自动迁移器要求目标拓扑与原成员集合一致，协议迁移和扩容不能在同一次 `init` 中完成。拆分后：协议切换步骤使用普通 `./agentos.sh init`（不带参数），扩容步骤使用 `./agentos.sh init --etcd-inherit-node <旧etcd节点IP>`。推荐按以下方式拆分：

| 目标路径 | 推荐步骤 |
| --- | --- |
| 单机 HTTP → 多机 HTTPS | 方案 A：保持单机 `etcd_nodes`，先执行单机 HTTP → HTTPS；验证无迁移状态后追加节点，执行 HTTPS 扩容。方案 B：保持 `certificate_path` 为空先执行 HTTP 扩容，再执行多机 HTTP → HTTPS |
| 单机 HTTPS → 多机 HTTP | 方案 A（无旧证书也可用）：保持单机，清空 `certificate_path` 执行单机 HTTPS → HTTP；再追加节点执行 HTTP 扩容。方案 B：若旧 HTTPS 材料可读，先 HTTPS 扩容再反向迁移 |
| 多机 HTTP → 多机 HTTPS（同时扩容） | 方案 A：保持原 `etcd_nodes` 执行多机 HTTP → HTTPS，再追加 HTTPS 节点。方案 B：保持 HTTP 先追加节点扩容，再执行多机 HTTP → HTTPS |
| 多机 HTTPS → 多机 HTTP（同时扩容） | 仅在原 HTTPS 材料可用时：保持原拓扑执行多机 HTTPS → HTTP，再追加 HTTP 节点；或先 HTTPS 扩容再反向迁移。材料已缺失时无法自动完成，按兜底方案处理 |

每一步完成后先检查 etcd 状态和业务恢复情况，再进入下一步。

## 多机 HTTPS → HTTP：旧证书问题

多机 HTTPS 集群的旧成员表持久化的是 `https://IP:32380`，旧成员之间启用了 Peer mTLS。反向迁移到 HTTP 时：

1. 需要用旧成员表 quorum 和旧 TLS 身份完成 `member update`；
2. 过渡阶段还要同时维持旧 HTTPS Peer 连接和新的临时 Peer 监听，因此需要**原 HTTPS 集群**的 CA、common 证书和私钥可用；
3. 原材料默认位于 tmpfs `/run/agentos/certs/material.env` 及清单指向的文件。

因此：

- 如果旧证书仍在（例如只停业务后原地改配置，没有执行完整 `deinit`/`uninstall` 或重启）：按上表“多机（不扩容）”的 HTTPS → HTTP 直接执行自动迁移，完成后即可卸载旧配置。
- 如果必须执行完整卸载，旧版本的 `deinit`/`uninstall` 可能在新的 `init` 前清理 tmpfs 证书：
  - 推荐在卸载前完成多机 HTTPS → HTTP 迁移，再执行后续生命周期；
  - 或保留原 HTTPS 配置，在新版本中重新执行证书准备流程（由 `/run` 证书源重新生成 `/run/agentos/certs` 下的 CA、common 证书、私钥和 `material.env`；Platform 集成部署由 `platform-security-materialize.service` 提供证书源，独立部署由运维/外部机制提供），再切换到目标 HTTP 配置执行迁移；不得将明文私钥备份到磁盘、日志或外部介质；
  - 缺少旧材料时迁移会报错并阻止业务启动，不会自动降级。此时只能保持 HTTPS，或采用下面的快照/清理重建兜底方案。

单机 HTTPS → HTTP 在正常直接启动路径下不使用旧证书，也不要求旧成员之间的 TLS 通信，因此不受该限制；仅当存在上次中断遗留的 `.peer-migration.json` 迁移状态需要续跑时，才按原迁移方向要求源协议材料。

## 不支持路径的解决方案

以下方案属于手工兜底，不作为内置自动升级路径。执行前务必停止全部业务、备份原数据目录，并先在测试环境演练。

### 方案 A：手工 `etcdctl member remove/add`

适用于缩容到单机、删除节点、替换节点/IP，以及清理残留成员。

1. 停止业务，确保当前集群仍有健康 quorum，并准备好当前协议的 etcdctl 访问参数（HTTP 直接访问；HTTPS 需带 `--cacert`、`--cert`、`--key`）。
2. 查询成员列表：

   ```bash
   ETCDCTL_API=3 etcdctl --endpoints=<当前协议>://<健康节点IP>:32379 [TLS参数] member list -w table
   ```

3. 逐个移除要删除的成员：

   ```bash
   ETCDCTL_API=3 etcdctl --endpoints=<当前协议>://<健康节点IP>:32379 [TLS参数] \
     member remove <member-id>
   ```

   不要一次删除多个成员；每次删除后确认剩余集群健康，避免丢失 quorum。`member remove` 若暂时报错 `local member has not been connected to all peers, reconfigure breaks active quorum`，通常是成员间连接尚未稳定，确认所有成员健康后重试即可。
4. 保留的数据节点作为原集群的现有成员继续运行；更新 `config.yaml` 中 `etcd_nodes`，只保留原列表从 `etcd0` 开始的连续前缀成员（或保持保留节点下标与原成员名一致），避免下标前移导致 `etcdN` 成员名变化。
5. 对不再使用的节点先执行 `./etcd.sh down` 停止 etcd，再执行 `./etcd.sh clean -y` 清理其旧数据目录，避免后续误加入。
6. 按目标配置执行 `./agentos.sh init` 和 `./agentos.sh up`，确认成员表、Peer URL、业务数据正常。

限制：如果当前是 HTTPS 集群且旧证书已丢失，无法通过 `etcdctl` 完成成员操作；此时只能走快照/清理重建。

### 方案 B：清理数据重新部署（不保留 etcd 业务数据）

适用于业务数据可丢弃、可从业务备份恢复，或仅需一个干净集群的场景。注意 `clean` 会删除 etcd 数据目录下的数据、scheme 标记和迁移状态。

```bash
# 1. 所有业务节点停止业务
./agentos.sh down

# 2. 所有 etcd 节点停止 etcd（deinit 会同时停止 etcd/Redis 并清理证书；
#    仅停服务也可用 ./etcd.sh down）
./agentos.sh deinit

# 3. 所有 etcd 节点清理数据目录
./etcd.sh clean -y

# 4. 按目标拓扑和协议修改 config.yaml；如已卸载或需要重装，先执行 install
./agentos.sh install
./agentos.sh init
./agentos.sh up
```

多机全新部署时按[多机集群部署](./deploy-multi-node.md)在各节点执行 `init`/`up`。


`clean` 只应在确认所有目标节点都要重建、且已有可用备份后执行；不要只清理多成员集群中的某一个节点后尝试保留原集群。

### 方案 C：自打快照后清理/恢复重建

适用于必须保留某个时点的数据、但目标路径不支持自动迁移（如缩容、节点替换、旧证书已丢失的多机 HTTPS → HTTP）的场景。快照恢复会重建成员元数据，不等同于内置原集群成员迁移；快照之后新写入的数据和原 Cluster ID/Member ID 是否保留需以实际恢复方式为准，务必保留原数据目录备份。

1. 在原集群健康时，从任意健康成员保存一份快照并记录当前 revision；不要混用不同步节点的不同快照：

   ```bash
   # HTTP 集群
   ETCDCTL_API=3 etcdctl --endpoints=http://<etcd节点IP>:32379 \
     snapshot save /var/backups/etcd-$(date +%Y%m%d%H%M%S).db

   # HTTPS 集群（证书路径以 /run/agentos/certs/material.env 中 AGENTOS_CERT_* 为准）
   ETCDCTL_API=3 etcdctl --endpoints=https://<etcd节点IP>:32379 \
     --cacert=/run/agentos/certs/ca.crt \
     --cert=/run/agentos/certs/common/server.crt \
     --key=/run/agentos/certs/common/server.key \
     snapshot save /var/backups/etcd-$(date +%Y%m%d%H%M%S).db
   ```

   同时备份 `/var/lib/agentos/etcd` 原目录或所在磁盘快照。

2. 停止全部业务和 etcd：

   ```bash
   ./agentos.sh down       # 所有业务节点
   ./agentos.sh deinit     # 或 ./etcd.sh down，所有 etcd 节点
   ```

3. 若目标只是干净重建，按方案 B 执行 `./etcd.sh clean -y`、调整配置、`init`/`up`，业务数据从业务备份恢复。

4. 若需要用 etcd 快照恢复数据：
   - 在所有目标 etcd 节点停止后，用发布包自带的 `etcdctl snapshot restore`（若环境提供 `etcdutl`，等价命令为 `etcdutl snapshot restore`）将同一份快照恢复为各目标成员的数据目录，传入一致的 `--initial-cluster`、`--initial-advertise-peer-urls` 和 `--initial-cluster-token`；
   - 恢复后核对 `/var/lib/agentos/etcd` 的属主、目标协议 Peer 元数据和 scheme 标记；
   - 再按目标配置执行 `init`/`up`，检查成员表和业务数据。

   具体恢复参数应以所安装 etcd 版本的 `etcdctl snapshot restore --help` 或 `etcdutl snapshot restore --help` 为准。这是手工灾备流程，不属于自动升级支持范围；没有演练前不要直接用于生产。

### 方案 D：下游独立提供的 `etcd-migrate-tls.sh`

部分下游部署包会独立提供 `etcd-migrate-tls.sh` 脚本（**不在本仓库内，仓库不包含 `deploy/etcd-migrate-tls.sh`**），用于旧版本**明文 HTTP 集群 → 新版本要求 `security.certificate_path` 的 mTLS HTTPS 集群**，在旧版内置自动迁移不可用或下游明确选择该规避方案时使用。

如使用下游独立提供的脚本，按其脚本头部约定执行；典型生命周期为：

```bash
./agentos.sh down
./agentos.sh deinit
./agentos.sh uninstall
./agentos.sh install
<下游脚本路径>/etcd-migrate-tls.sh   # 每个 etcd 节点独立执行
./agentos.sh init
./agentos.sh up
```

脚本会在每个 etcd 节点本地备份旧数据目录、保存或离线复制快照，再通过 `etcdctl snapshot restore` 生成新的 HTTPS Peer 元数据并写入 `agentos-peer-scheme=https`。使用限制：

- 仅处理 **HTTP → HTTPS**；不支持 HTTPS → HTTP，不支持扩容/缩容、节点替换或拓扑变化；
- 要求新版本 `security.certificate_path` 非空，且 etcd 旧数据目录存在；
- 每个 etcd 节点独立执行，不使用跨节点共享快照；执行前必须确保所有业务已停止；
- 脚本是独立兜底工具，不在 `agentos.sh init/up` 自动链路中，执行前请备份原数据目录并先在测试环境验证。

当前版本内置自动迁移已经支持单机/多机的 HTTP → HTTPS 数据保留升级；只有无法使用内置迁移或旧版本不包含该能力时，才需要使用此脚本。

## 禁止操作与排查提示

- 不要在迁移过程中执行 `./etcd.sh clean -y`、手工改写 `agentos-peer-scheme` 或删除 `.peer-migration.json`。
- 不要混用新旧证书或让部分成员使用 HTTP、部分成员使用 HTTPS；所有 etcd 成员必须使用同一目标协议和兼容证书材料。
- 多机协议迁移时不要提前关闭节点或阻塞 TCP `32381`；缺少 quorum 会导致迁移无法提交。
- 单机反向迁移不需要旧证书；多机反向迁移缺少旧证书时不要尝试 `--force-new-cluster` 或直接改成员元数据，应按“多机 HTTPS → HTTP”章节恢复材料或采用快照/清理重建。
- 扩容后如果成员表与 `config.yaml` 不一致，先查看 `journalctl -u agentos-etcd`，确认旧成员是否全部启动、是否漏传统一的 `--etcd-inherit-node`。
