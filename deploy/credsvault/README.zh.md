# CredVault 部署包说明

`deploy/credsvault` 负责把 CredVault 作为 AgentOS 标准组件部署到本机。

## 1. AgentOS 部署包中的 CredVault 内容

`AgentOS-Server-<arch>.tgz` 解压后，CredVault 相关内容位于包根目录和 `deploy/credsvault/`：

```text
AgentOS-Server-<arch>.tgz
├── credsvault-linux-<arch>.tar.gz              # CredVault 发布包，文件名固定，版本从包内 VERSION 读取
│   └── credsvault-<version>/
│       ├── bin/
│       │   ├── cvstore                         # 常驻服务：凭据存储，监听 /run/credsvault/store.sock
│       │   ├── cvproxyd                        # 常驻服务：透明/MITM 代理，监听 /run/credsvault/mgmt.sock
│       │   └── cvctl                           # 命令行工具：凭据管理、健康检查、CA 管理、seed 导入
│       ├── lib/
│       │   └── sgvaultd.py                     # security_gateway SG 后端 Python 桥，由 cvstore 加载
│       ├── scripts/
│       │   ├── credsvault-ca.sh                # 生成 MITM CA，安装/移除系统 trust
│       │   ├── credsvault-supervisor.sh        # 非 systemd 场景下启动、停止和维护 cvstore/cvproxyd
│       │   └── generate-node-identity.sh       # 生成 security_gateway 节点 TLS 身份
│       ├── config/
│       │   ├── cvstore.sg.template.json        # cvstore SG 后端配置模板
│       │   ├── cvproxyd.deploy.template.json   # cvproxyd 配置模板
│       │   ├── creds.seed.example.json         # 凭据 seed 示例
│       │   └── systemd/
│       │       ├── cvstore.service.tmpl        # cvstore systemd unit 模板
│       │       └── cvproxyd.service.tmpl       # cvproxyd systemd unit 模板
│       ├── requirements.lock                   # CredVault 侧 Python 依赖锁定文件
│       ├── VERSION                             # CredVault 版本
│       └── LICENSE                             # 许可证
└── deploy/
    └── credsvault/
        ├── module.sh                           # AgentOS deploy 框架钩子：install/up/down/status/uninstall
        ├── configure.py                        # 渲染 cvstore.json / cvproxyd.json，推导 sandbox 网络和 capture skip
        └── README.zh.md                        # 本文档
```

安装时，`credsvault-<version>/` 下的内容会安装到：

```text
/opt/credsvault/
```

`config/` 中只有模板，实际配置在安装时渲染到：

```text
/etc/credsvault/cvstore.json
/etc/credsvault/cvproxyd.json
```

## 2. 服务组成与运行模式

CredVault 包含两个常驻业务服务：

```text
cvstore
  → /opt/credsvault/bin/cvstore
  → /run/credsvault/store.sock
  → 凭据存储，支持 file / sdf / sg 后端

cvproxyd
  → /opt/credsvault/bin/cvproxyd
  → 连接 store.sock 加载凭据
  → 数据面监听 0.0.0.0:4100
  → 管理面监听 /run/credsvault/mgmt.sock
```

启动顺序必须是：

```text
cvstore
  → 创建 store.sock
  → cvproxyd
  → 连接 store.sock
  → 加载凭据
  → 创建 mgmt.sock
```

`cvctl`、`sgvaultd.py`、`credsvault-ca.sh`、`generate-node-identity.sh`
都不是常驻服务，只在安装、管理或运维阶段使用。

### systemd

安装时渲染并写入：

```text
/etc/systemd/system/cvstore.service
/etc/systemd/system/cvproxyd.service
```

由 systemd 管理两个服务。

### 非 systemd

由以下脚本管理：

```text
/opt/credsvault/scripts/credsvault-supervisor.sh
```

supervisor 负责启动 cvstore、等待 store.sock、启动 cvproxyd、等待
mgmt.sock，并在进程异常退出时重启。

## 3. 部署时需要确定的配置

发布包只包含二进制、脚本和配置模板。以下内容由部署现场确定：

- etcd endpoints：来自 `~/.agentos/deploy/config.yaml` 的 `cluster.etcd_nodes`，写入 `cvstore.json`，端口固定为 `32379`。
- 节点 IP 和 ingress VIP：来自 `BIND_IP`、`cluster.master_nodes`、`cluster.ingress_virtual_ip`，用于生成 `skip_dest_cidrs`，避免集群地址被捕获到代理。
- sandbox 网络：来自 `/etc/agentos/sandboxd/sandboxd.toml` 的 `plugin.network.ip_range`，用于生成 cvproxyd 的 gVisor gateway/subnet；install 会删除 `.env.custom` 中旧的 `http://<ip>:4100` 条目，并写入实际 gateway 的 `http://<gateway>:4100`。
- 额外 blocked CIDR：来自 `network.blocked_cidrs`，加入 gVisor dnat 规则的 `skip_dest_cidrs`。
- 真实凭据：可选文件 `/etc/credsvault/credentials.seed.json`，或通过 `cvctl` / 管理面写入；发布包只带 `creds.seed.example.json`。
- CA 和节点身份：安装阶段生成，不随包提供；MITM CA 每次 install 重新生成。
- 运行模式：根据主机是否使用 systemd 决定，systemd 使用两个 unit，非 systemd 使用 supervisor。
- 可选路径覆盖：`CREDSVAULT_ROOT`、`CREDSVAULT_ETC`、`CREDSVAULT_DATA`、`CREDSVAULT_LOG`、`CREDSVAULT_RUN`。

## 4. 构建来源

CredVault tar 包可以由 CredVault 仓库生成 release tarball，也可以由
`build-v2.sh` 从 EulerMaker RPM 重打：

```text
RPM /opt/credsvault      → tar 包 credsvault-<version>/ 根目录
RPM /etc/credsvault      → tar 包 config/
RPM /usr/share/licenses  → tar 包 LICENSE
```

`build-v2.sh` 放入 AgentOS-Server 包的文件名为：

```text
credsvault-linux-<arch>.tar.gz
```
