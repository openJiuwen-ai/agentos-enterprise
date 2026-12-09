# 01 快速开始：30 分钟跑通单机 AgentOS

本教程带你在单台 Linux 服务器上完成 AgentOS 的完整部署：获取安装包 → 安装依赖 → 配置拓扑 → 启动组件 → 验证 Gateway 和 Agent 请求。全程约 30 分钟。

完成本教程后，你将获得：

- 一套运行中的 AgentOS（etcd + Redis + AFS + jiuwenbox + ADX + agent-gateway + jiuwenswarm）
- 可由 TUI 或另行部署的管理面连接的 Gateway；默认不部署 5173 静态 Web

## 前置条件

| 类别 | 要求 |
|------|------|
| 服务器 | openEuler 22.03/24.03-LTS（x86_64 / aarch64）或 Ubuntu 22.04/24.04，可访问外网 |
| 账户 | root（部署涉及 systemd、/var/log、/root/.ssh） |
| Python | 3.11（`python3.11 --version` 可用） |
| 磁盘 | ≥ 20 GB |

> 完整环境要求（含默认镜像准备所需的 Docker）见[仓库 README](../../../README.zh.md)。

## 第 1 步：获取安装包

方式 A：下载发布包（以 x86_64 为例，请替换为最新发布路径）：

```bash
wget https://openjiuwen-ci.obs.cn-north-4.myhuaweicloud.com/agent-os/package/release/agentos-26.3.0-B050/last_successful_build/x86_64/AgentOS-Server-x86_64.tgz
```

方式 B：从源码构建，见[如何构建安装包](../how-to/build-package.md)。

## 第 2 步：解压并安装系统依赖

```bash
mkdir -p AgentOS-Server
tar -xzf AgentOS-Server-x86_64.tgz -C AgentOS-Server
cd AgentOS-Server
bash deploy/install_deps.sh
```

`install_deps.sh` 安装 python3.11、iproute、iptables、curl、fuse3、bwrap、jq 及 Python 依赖。已预装部分依赖时，可用 `--skip-system` / `--skip-python` 跳过对应部分。

## 第 3 步：配置集群拓扑（单机）

编辑 `deploy/config.yaml`，以下字段全部填本机 IP。**不要用 `127.0.0.1`**——它不能作为外部入口，默认 AFS 也会拒绝回环节点地址：

```yaml
cluster:
  etcd_nodes:
    - "192.168.100.1"                  # 请替换为本机 IP
  master_nodes:
    - "192.168.100.1"                  # 请替换为本机 IP
  cluster_nodes:
    - "192.168.100.1"                  # 默认 AFS 必填，请替换为本机 IP
  ingress_virtual_ip: "192.168.100.1"  # 请替换为本机 IP
```

多网卡机器需确认填入的 IP 是对外可达的那个；不确定时，后续执行 `agentos.sh` 可加 `--ip <IP>` 显式指定。

## 第 4 步：安装 → 初始化 → 启动

```bash
bash deploy/agentos.sh install    # 安装全部 whl 包（deploy 目录持久化到 ~/.agentos/）
bash deploy/agentos.sh init       # 启动 etcd / Redis（保留已有数据）
bash deploy/agentos.sh up         # 按顺序部署全部应用组件
```

`up` 按默认模块顺序启动 AFS、jiuwenbox、ADX、agent-gateway、jiuwenswarm；etcd/Redis 由 init 管理。首次启动耗时取决于制品与环境。

## 第 5 步：验证

```bash
bash deploy/agentos.sh status
```

确认各预期角色的组件状态及服务可达；`status` 是运行探测，业务验收还需实际发起一次 Agent 请求并确认执行结果。19000 是 Gateway HTTP/WebSocket 入口，前端由独立管理面提供；安装 Client 包中匹配平台的 TUI 或使用已有管理面，按相应版本连接并验证 Agent 请求。

## 停止与清理

```bash
bash deploy/agentos.sh down       # 停应用组件（etcd / Redis 保持运行）
bash deploy/agentos.sh deinit     # 停 etcd / Redis（保留数据）
bash deploy/agentos.sh uninstall  # 卸载全部 whl 包（须与 install 同一 python3.11 环境）
```

## 常见问题

- **`up` 提示 etcd 不可达**：先执行 `bash deploy/agentos.sh init`。
- **Gateway 无法从外部访问**：检查 `config.yaml` 是否误填 `127.0.0.1`；确认防火墙放通 19000 端口。
- **up 中断于沙箱镜像准备**：检查 Docker 可用性和镜像访问。部署先加载已有离线归档，默认工具镜像缺失时再 pull，见[部署配置参考](../reference/cluster-config.md)。
- 更多排障与参数细节见[部署指南](../../../deploy/README.zh.md)。

## 下一步

- [多机集群部署](../how-to/deploy-multi-node.md)
- [部署配置参考](../reference/cluster-config.md)
- [部署架构解析](../explanation/architecture.md)
