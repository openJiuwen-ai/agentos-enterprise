# 01 Quick Start: Single-Node AgentOS in 30 Minutes

This tutorial walks you through a complete AgentOS deployment on a single Linux server: get the package → install dependencies → configure the topology → start components → verify Gateway and an Agent request. The whole flow takes about 30 minutes.

When you finish, you will have:

- A running AgentOS (etcd + Redis + AFS + jiuwenbox + ADX + agent-gateway + jiuwenswarm)
- A Gateway reachable by TUI or a separately deployed management plane; static Web on 5173 is not deployed by default

## Prerequisites

| Category | Requirement |
|----------|-------------|
| Server | openEuler 22.03/24.03-LTS (x86_64 / aarch64) or Ubuntu 22.04/24.04, with internet access |
| Account | root (deployment touches systemd, /var/log, /root/.ssh) |
| Python | 3.11 (`python3.11 --version` works) |
| Disk | ≥ 20 GB |

> For the full environment requirements (Docker, etc.), see the [repository README](../../../README.md).

## Step 1: Get the package

Option A: download a release package (x86_64 example; replace with the latest release path):

```bash
wget https://openjiuwen-ci.obs.cn-north-4.myhuaweicloud.com/agent-os/package/release/agentos-26.3.0-B050/last_successful_build/x86_64/AgentOS-Server-x86_64.tgz
```

Option B: build from source — see [How to Build Packages](../how-to/build-package.md).

## Step 2: Extract and install system dependencies

```bash
mkdir -p AgentOS-Server
tar -xzf AgentOS-Server-x86_64.tgz -C AgentOS-Server
cd AgentOS-Server
bash deploy/install_deps.sh
```

`install_deps.sh` installs python3.11, iproute, iptables, curl, fuse3, bwrap, jq, and Python dependencies. If some dependencies are already present, use `--skip-system` / `--skip-python` to skip the corresponding parts.

## Step 3: Configure the cluster topology (single node)

Edit `deploy/config.yaml` and fill the following fields with this machine's IP. **Do not use `127.0.0.1`** — it cannot serve as external ingress and default AFS rejects loopback node addresses:

```yaml
cluster:
  etcd_nodes:
    - "192.168.100.1"                  # replace with this machine's IP
  master_nodes:
    - "192.168.100.1"                  # replace with this machine's IP
  cluster_nodes:
    - "192.168.100.1"                  # required by the default AFS backend
  ingress_virtual_ip: "192.168.100.1"  # replace with this machine's IP
```

On multi-NIC machines, make sure the IP you fill in is the externally reachable one; if unsure, pass `--ip <IP>` to `agentos.sh` in later steps.

## Step 4: Install → initialize → start

```bash
bash deploy/agentos.sh install    # install all wheels (deploy dir persisted to ~/.agentos/)
bash deploy/agentos.sh init       # start etcd / Redis (preserves existing data)
bash deploy/agentos.sh up         # deploy all application components in order
```

`up` starts AFS, jiuwenbox, ADX, agent-gateway and jiuwenswarm in the default module order. etcd/Redis are managed by init; first-start time depends on artifacts and environment.

## Step 5: Verify

```bash
bash deploy/agentos.sh status
```

Check expected role-specific component states and reachability. `status` only probes runtime state. Gateway WebChannel uses port 19000 by default. With certificates, only local connections are accepted and external clients reach Nginx over HTTPS/WSS. The separate management plane provides the frontend. Install the matching TUI from the Client package or use an existing management plane and verify an Agent request with version-specific connection settings.

## Stop and clean up

```bash
bash deploy/agentos.sh down       # stop application components (etcd / Redis keep running)
bash deploy/agentos.sh deinit     # stop etcd / Redis (data preserved)
bash deploy/agentos.sh uninstall  # uninstall all wheels (must use the same python3.11 env as install)
```

## FAQ

- **`up` reports etcd unreachable**: run `bash deploy/agentos.sh init` first.
- If **external Gateway Web access fails**, check the Nginx endpoint and its TLS connection to `127.0.0.1:WEB_PORT` in certificate mode. Without certificates, check `WEB_HOST`, `WEB_PORT` and the firewall rules.
- **`up` fails while preparing sandbox images**: check Docker availability and image access. The deployment loads the offline image archive when present, then pulls its default tool image if absent; see the [Deployment Configuration Reference](../reference/cluster-config.md).
- For more troubleshooting and parameter details, see the [Deployment Guide](../../../deploy/README.zh.md).

## Next steps

- [Deploy a multi-node cluster](../how-to/deploy-multi-node.md)
- [Deployment Configuration Reference](../reference/cluster-config.md)
- [Deployment Architecture Explained](../explanation/architecture.md)
