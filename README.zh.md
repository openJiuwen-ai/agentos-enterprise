# AgentOS Enterprise

[English](README.md) | 简体中文

AgentOS Enterprise是 openJiuwen 体系的一站式 Agent 基础设施集成交付仓：通过 Git Submodule 集成 agent-dx（ADX）分布式运行时、独立 agent-gateway、jiuwenswarm 智能体与客户端、agent-protocol/注册中心及 agent-core，并提供 gVisor（runsc）工具沙箱的部署装配，提供统一构建与一键集群部署能力。

## 核心特性

- **分层解耦架构**：agent-gateway 承接渠道、认证与路由；ADX 提供分布式执行；jiuwenswarm 提供智能体、Web 与 TUI；agent-protocol 提供协议与 A2X 注册中心，agent-core 提供 Agent SDK/内核。Conch 为显式启用的可选沙箱后端。
- **制品聚合**：当前 ADX/b050 交付使用 `build/build-v2.sh`，产出 Client、带架构后缀的 Server 和 Buildinfo。
- **模块化部署**：`deploy/agentos.sh` 以可插拔钩子编排 etcd、workspace-storage/afs、jiuwenbox、agent-runtime、redis、agent-gateway、jiuwenswarm 各模块，模块扩展需注册钩子函数和阶段顺序。
- **单机 / 集群双模式**：默认单机开箱即用；多机通过 `deploy/config.yaml` 声明 etcd 集群、master 节点与 ingress VIP，可配合外部 VIP 绑定与切换机制部署；脚本本身不负责 VIP 选举。
- **全生命周期管理**：`install → init → up → down → deinit → uninstall` 覆盖安装、启停、拆除全流程，`status` 一键只读探测各组件运行状态。

## 相关文档

- [文档中心](docs/README.zh.md)：教程 / 操作指南 / 参考 / 解释
- [示例工程](examples/README.zh.md) ｜ [部署指南](deploy/README.zh.md)
- [构建说明](build/README.zh.md) ｜ [构建说明 v2（b050 产品线）](build/README-v2.zh.md)
- [开源软件声明](OPEN_SOURCE_SOFTWARE_NOTICE.md) ｜ [贡献指南](CONTRIBUTING.md)
- [版本发布记录](https://gitcode.com/openJiuwen/agentos-enterprise/releases)
- [AI 开发入口](AGENTS.md) ｜ [工程文档](docs/engineering.md) ｜ [安全策略](SECURITY.md)

## 环境要求

| 类别 | 要求 |
|------|------|
| 操作系统 | openEuler 22.03-LTS-SP1/SP4 或 24.03-LTS-SP1/SP4（x86_64 / aarch64），需 systemd；Ubuntu 22.04 / 24.04 亦可 |
| Python | 推荐 3.11；实际以各制品 wheel ABI / Requires-Python 为准 |
| Bash | 4.3 及以上 |
| 下载工具 | `curl` 或 `wget`（需可访问华为云 OBS 与 gitcode.com） |
| 系统命令 | `bwrap`、`ip`、`iptables`、`jq`、`fuse3`（可通过 `deploy/install_deps.sh` 安装） |
| Docker | 默认部署需要，用于将镜像准备为 Local rootfs；工具执行使用 runsc |

## 安装指南

**方式一：下载发布包（推荐）**

```bash
# x86_64（aarch64 将 x86_64 改为 aarch64）
wget https://openjiuwen-ci.obs.cn-north-4.myhuaweicloud.com/agent-os/package/release/agentos-26.3.0-B050/last_successful_build/x86_64/AgentOS-Server-x86_64.tgz
```

**方式二：源码构建**

```bash
git clone --recurse-submodules https://gitcode.com/openJiuwen/agentos-enterprise.git
cd agentos-enterprise
export OPENJIUWEN_VERSION='<已发布的Core版本>'
export GATEWAY_VERSION='<已发布的Gateway版本>'
bash build/build-v2.sh --build-type=release --build-target=agentos_b050
# 全部参数见 docs/zh/how-to/build-package.md
```

已克隆但未初始化 submodule，或拉取主仓库更新后同步 submodule 至记录的 commit：

```bash
git submodule update --init --recursive
```

如需将某个 submodule 切换到指定 tag（以 jiuwenswarm 为例）：

```bash
cd jiuwenswarm && git fetch --tags && git checkout JiuwenSwarm0.2.2 && cd ..
git add jiuwenswarm
```

## Quick Start

以单机部署为例（多机部署见[部署指南](deploy/README.zh.md)）：

```bash
# 1. 解压安装包并安装系统依赖
mkdir -p AgentOS-Server
tar -xzf AgentOS-Server-x86_64.tgz -C AgentOS-Server
cd AgentOS-Server
bash deploy/install_deps.sh

# 2. 配置集群拓扑：编辑 deploy/config.yaml，
#    将 etcd_nodes / master_nodes / cluster_nodes / ingress_virtual_ip 替换为本机 IP（请勿使用 127.0.0.1）
vi deploy/config.yaml

# 3. 安装制品 → 初始化 etcd/Redis → 启动应用组件
bash deploy/agentos.sh install
bash deploy/agentos.sh init
bash deploy/agentos.sh up

# 4. 确认各组件运行状态
bash deploy/agentos.sh status
```

启动完成后，19000 是 Gateway HTTP/WebSocket 入口，不是默认静态前端。AgentOS 前端由另行部署的管理面提供；本仓默认会停用遗留的 5173 静态 Web。客户端可安装 `AgentOS-Client.tgz` 中匹配平台的 TUI wheel，并按对应版本连接配置发起 Agent 请求。

> 完整分步教程与常见问题见[快速开始教程](docs/zh/tutorial/01-quick-start.md)；大模型接口、工具沙箱镜像等进阶配置见[部署配置参考](docs/zh/reference/cluster-config.md)。

## 合规声明

本产品仅作为流程编排工具，不包含 AI 模型能力；用户在连接 AI 模型用于特定业务场景时，需自行承担欧盟 AI 法案等相关合规义务。

## License

本项目基于 [Apache License 2.0](LICENSE) 开源。
