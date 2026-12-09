# AgentOS for Enterprise

English | [简体中文](README.zh.md)

AgentOS is a one-stop integration and delivery repository for the openJiuwen agent infrastructure: it integrates ADX, the standalone agent-gateway, jiuwenswarm, agent-protocol/registry and agent-core through Git submodules, assembles the gVisor (runsc) tool sandbox, and provides unified build and cluster deployment.

## Core Features

- **Layered architecture**: the standalone agent-gateway handles channels, authentication and routing; ADX provides distributed execution; jiuwenswarm supplies agents, Web and TUI; agent-protocol supplies protocols and the A2X registry; agent-core provides the Agent SDK/kernel. Conch is an explicitly enabled optional sandbox backend.
- **Artifact aggregation**: the current ADX/b050 delivery uses `build/build-v2.sh` and produces Client, architecture-specific Server and Buildinfo packages.
- **Modular deployment**: `deploy/agentos.sh` orchestrates the etcd, workspace-storage (or afs), jiuwenbox, agent-runtime, redis, agent-gateway, and jiuwenswarm modules via pluggable hooks; module extensions register hook functions and phase orders.
- **Single-machine and cluster modes**: single-machine deployment works out of the box; multi-machine clusters declare etcd nodes, master nodes, and an ingress VIP in `deploy/config.yaml` with externally managed VIP binding and failover; this script does not elect a VIP owner.
- **Full lifecycle management**: `install → init → up → down → deinit → uninstall` covers the whole install / start-stop / teardown flow, and `status` probes the running state of every component read-only.

## Related Documentation

- [Documentation Hub](docs/README.zh.md): tutorials / how-tos / reference / explanation
- [Examples](examples/README.zh.md) ｜ [Deployment Guide](deploy/README.zh.md)
- [Build Guide](build/README.zh.md) ｜ [Build Guide v2 (b050 product line)](build/README-v2.zh.md)
- [Open Source Software Notice](OPEN_SOURCE_SOFTWARE_NOTICE.md) ｜ [Contributing Guide](CONTRIBUTING.md)
- [Release Notes](https://gitcode.com/openJiuwen/agentos-enterprise/releases)
- [AI Development](AGENTS.md) ｜ [Engineering Documents](docs/engineering.md) ｜ [Security Policy](SECURITY.md)

## Environment Requirements

| Category | Requirement |
|----------|-------------|
| OS | openEuler 22.03-LTS-SP1/SP4 or 24.03-LTS-SP1/SP4 (x86_64 / aarch64) with systemd; Ubuntu 22.04 / 24.04 also works |
| Python | 3.11 recommended; check each delivered wheel's ABI/Requires-Python |
| Bash | 4.3 or later |
| Download tools | `curl` or `wget` (with access to Huawei Cloud OBS and gitcode.com) |
| System commands | `bwrap`, `ip`, `iptables`, `jq`, `fuse3` (installable via `deploy/install_deps.sh`) |
| Docker | Required by the default deployment to prepare images as Local rootfs; tool execution uses runsc |

## Installation

**Option 1: Download a release package (recommended)**

```bash
# x86_64 (for aarch64 change x86_64 to aarch64)
wget https://openjiuwen-ci.obs.cn-north-4.myhuaweicloud.com/agent-os/package/release/agentos-26.3.0-B050/last_successful_build/x86_64/AgentOS-Server-x86_64.tgz
```

**Option 2: Build from source**

```bash
git clone --recurse-submodules https://gitcode.com/openJiuwen/agentos-enterprise.git
cd agentos-enterprise
export OPENJIUWEN_VERSION='<published-core-version>'
export GATEWAY_VERSION='<published-gateway-version>'
bash build/build-v2.sh --build-type=release --build-target=agentos_b050
# See docs/en/how-to/build-package.md for full options
```

If the repository was cloned without submodules, or after pulling upstream updates, sync submodules to the recorded commits:

```bash
git submodule update --init --recursive
```

To switch a submodule to a specific tag (jiuwenswarm as an example):

```bash
cd jiuwenswarm && git fetch --tags && git checkout JiuwenSwarm0.2.2 && cd ..
git add jiuwenswarm
```

## Quick Start

Single-machine deployment example (for multi-machine deployment see the [Deployment Guide](deploy/README.zh.md)):

```bash
# 1. Extract the package and install system dependencies
mkdir -p AgentOS-Server
tar -xzf AgentOS-Server-x86_64.tgz -C AgentOS-Server
cd AgentOS-Server
bash deploy/install_deps.sh

# 2. Configure the cluster topology: edit deploy/config.yaml and replace
#    etcd_nodes / master_nodes / cluster_nodes / ingress_virtual_ip with this machine's IP (do not use 127.0.0.1)
vi deploy/config.yaml

# 3. Install artifacts -> initialize etcd/Redis -> start application components
bash deploy/agentos.sh install
bash deploy/agentos.sh init
bash deploy/agentos.sh up

# 4. Verify the running state of every component
bash deploy/agentos.sh status
```

Port 19000 is the Gateway HTTP/WebSocket ingress, not a default static frontend. The AgentOS frontend is provided by a separately deployed management plane; this repository retires legacy static Web on port 5173 by default. Install the matching TUI wheel from AgentOS-Client.tgz and use its version-specific connection configuration to issue an Agent request.

> For a complete step-by-step tutorial and FAQ, see [Quick Start](docs/en/tutorial/01-quick-start.md); for advanced configuration such as LLM endpoints and tool sandbox images, see the [Deployment Configuration Reference](docs/en/reference/cluster-config.md).

## Compliance Disclaimer

This product serves solely as a workflow orchestration tool and does not embed any AI model capabilities. When users integrate AI models for specific business scenarios, they shall bear full responsibility for compliance obligations under the EU AI Act and other relevant regulatory frameworks.

## License

This project is open-sourced under the [Apache License 2.0](LICENSE).
