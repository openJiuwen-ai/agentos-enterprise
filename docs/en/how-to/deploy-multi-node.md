# How to Deploy a Multi-Node AgentOS Cluster

This guide uses a two-node HA setup to explain topology planning, node roles and per-node execution order. For single-node deployment, see [Quick Start](../tutorial/01-quick-start.md).

## Topology planning

| Role | Recommended count | Notes |
|-------|-------------------|-------|
| etcd nodes | 3 (odd number for raft consensus) | Declared in `etcd_nodes`; start the etcd/Redis roles with `init` before application `up` |
| master nodes | 2 (primary/backup) | Declared in `master_nodes`; only the node holding the ingress VIP starts Gateway / Registry |
| ingress VIP | 1 | Unified external entry; must be bound to the master's NIC beforehand |

jiuwenbox and workspace backends are deployed per node. ADX assembles control-plane and node roles from master_nodes, so nodes are not identical. VIP binding and failover require external networking/operations; this script does not elect a VIP owner.

## Step 1: Prepare the environment on every node

Run on **every node**:

```bash
# install system dependencies (same as single-node)
bash deploy/install_deps.sh
```

ADX lifecycle and tool execution do not require SSH key distribution. If a business component separately provides SSH access, follow its instructions and distribute private keys only to nodes that need them.

## Step 2: Bind the ingress VIP

Bind the dedicated VIP to the master node's NIC (example):

```bash
ip addr add 192.168.100.200/24 dev eth0
```

Role determination: a node whose NIC holds the VIP is the ingress master — it starts Gateway / Registry; backup nodes listed in `master_nodes` but not holding the VIP skip those services (`status` showing `n/a` is normal standby).

## Step 3: Configure config.yaml

All nodes use the same `deploy/config.yaml` (two-node HA example):

```yaml
cluster:
  etcd_nodes:            # 2-node example; production recommends 3 nodes
    - "192.168.100.1"
    - "192.168.100.2"
  master_nodes:
    - "192.168.100.1"    # current VIP holder
    - "192.168.100.2"    # standby Master
  cluster_nodes:
    - "192.168.100.1"
    - "192.168.100.2"
  ingress_virtual_ip: "192.168.100.200"
```

Address fields must use real, mutually reachable IPs; default AFS also requires a complete nonempty cluster_nodes list — never `127.0.0.1` or `0.0.0.0`.

## Step 4: Install and start node by node

Run on **every node** (master first, then agents; add `--ip` on multi-NIC machines):

```bash
bash deploy/agentos.sh install

# role-specific nodes must finish init first; continue when etcd / Redis are ready
bash deploy/agentos.sh init

# up on the master node first, then the agent nodes
bash deploy/agentos.sh up --ip 192.168.100.1   # replace with this machine's IP; --ip can be omitted on a single-NIC host
```

`up` checks etcd / Redis reachability and prompts for init when unavailable; it does not start those services instead of init.

## Step 5: Verify

Run `bash deploy/agentos.sh status` on each node and check the expected state for its role. Only the master holding the VIP starts Gateway. Without certificates, WebChannel serves HTTP/WS on port 19000 by default. With certificates, WebChannel and the dynamic WebProxy ports listen only on `127.0.0.1`. Verify HTTPS/WSS and third-party page redirects through Nginx.

The management plane provides the frontend. The static web service on port 5173 is disabled by default. Send an Agent request through the TUI or management plane to verify execution.

## Teardown (reverse order)

```bash
# agent nodes first, then the master node
bash deploy/agentos.sh down
bash deploy/agentos.sh deinit      # on each etcd / Redis role node
bash deploy/agentos.sh uninstall   # on every node; must use the same python3.11 env as install
```

For field descriptions and per-module configuration, see the [Deployment Guide](../../../deploy/README.zh.md).
