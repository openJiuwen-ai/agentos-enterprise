# etcd Upgrade Paths and Compatibility Matrix

This guide lists the data-preserving upgrades, Peer protocol transitions and node expansion paths supported by the built-in AgentOS etcd deployment logic, together with fallback procedures for unsupported cases. See the [deployment guide](../../../deploy/README.zh.md) and [multi-node deployment](./deploy-multi-node.md) for parameters and lifecycle basics.

## Rules

- The **target protocol** is determined by `security.certificate_path`: non-empty means `https`, empty means `http`.
- The recorded protocol of existing data comes from `/var/lib/agentos/etcd/agentos-peer-scheme`; a missing marker means **unknown source**, so startup verifies the original Peer protocol (`http`/`https`) offline from the etcd backend member table instead of assuming `http`. If it cannot be determined, startup fails closed and prints a data-preserving recovery path.
- Built-in automatic migration preserves the original data directory, WAL, snapshots, Cluster ID and Member IDs, and updates member Peer URLs through the native etcd `member update` operation. It does not rebuild the cluster.
- "Supported" below means no extra Deployer/Platform orchestration is needed and no `clean`, `--force-new-cluster` or independent snapshot restore is used; however, **expansion must explicitly use `init --etcd-inherit-node <IP>`** and cannot be done by only editing `config.yaml` and running plain `init/up`.
- The order of `etcd_nodes` determines member names `etcd0`, `etcd1`, ...; expansion may only append nodes. Do not insert, remove, reorder, or change the name/IP/order of existing nodes.
- Default ports: client `32379`, permanent Peer `32380`, temporary multi-member migration Peer `32381`.
- During a multi-member protocol migration, all old etcd members must remain online and TCP `32381` must be reachable between nodes in an isolated trusted network.
- Stop business before a protocol transition. Afterward, `agentos.sh up` uses `wait-migration` to ensure migration completion before business starts.

## Check first: whether the default lifecycle applies

**The default `down -> deinit -> uninstall -> install -> init -> up` only covers same-topology upgrades and same-topology protocol transitions**, meaning the `etcd_nodes` member set and order stay unchanged. It does not automatically expand, shrink or replace nodes, nor can it change topology and protocol in one step.

| Scenario | Command form | Notes |
| --- | --- | --- |
| Same-topology upgrade or HTTP <-> HTTPS transition | Plain `init` on all nodes (without `--etcd-inherit-node`) | Keep `etcd_nodes` unchanged in `config.yaml`; a full package upgrade follows `down -> deinit -> uninstall -> install -> init -> up`, while a protocol-only switch can use `down -> init -> up` |
| Appending nodes (single -> multi, multi node append) | `./agentos.sh init --etcd-inherit-node <old-etcd-node-IP>` on every etcd node | **The flag is mandatory** and every etcd node passes the same old member IP; `up` does not accept this flag, only `init` does |
| Topology and protocol changed together | Split into two steps: one protocol-only step (plain `init`), one expansion-only step (`init` with `--etcd-inherit-node`) | Cannot be completed in a single `init` |
| Scale-in, remove/replace nodes, change IP/order | Not covered by the default lifecycle | Requires manual `etcdctl member remove/add`, or snapshot/clean rebuild |
| Clean rebuild, snapshot restore, standalone-script workaround | Use Options B/C/D at the end of this guide | Not part of the default upgrade flow |

> **Expansion warning**: editing `etcd_nodes` in `config.yaml` and running plain `./agentos.sh init` / `./agentos.sh up` does not add new nodes to the existing cluster; a new empty node bootstraps a separate cluster with `state=new`. You must use `./agentos.sh init --etcd-inherit-node <old-etcd-node-IP>`, start all old etcd nodes first, then start new nodes one by one.

## Protocol transition and node expansion matrix

Automatic migration only handles "topology unchanged" and "append nodes at the end of `etcd_nodes`". Each cell indicates whether the HTTP/HTTPS transition is supported in that topology scenario; expansion cells require the `--etcd-inherit-node` flow above, not plain `init/up`:

| Topology scenario | HTTP -> HTTP | HTTP -> HTTPS | HTTPS -> HTTPS | HTTPS -> HTTP |
| --- | --- | --- | --- | --- |
| Single (no expansion) | Supported | Supported | Supported | Supported (no old certificates needed) |
| Multi (no expansion) | Supported | Supported | Supported | Conditional (original HTTPS certificate material must be readable; see below) |
| Single -> Multi (expansion) | Supported | Not in one step; split into two | Supported | Not in one step; split into two |
| Multi node append (expansion) | Supported | Not in one step; split into two | Supported | Not in one step; split into two |

Notes:

- **HTTP -> HTTPS**: target HTTPS certificate material (`security.certificate_path` and the corresponding CA/common certificate) must be prepared first.
- **HTTPS -> HTTPS**: all etcd members must use the same compatible certificate/CA material; when rotating certificates, restart every etcd process to load them. During expansion, new and old nodes must trust each other's certificates.
- **HTTPS -> HTTP**: single-member works directly without old certificates; multi-member requires the original HTTPS cluster's `/run/agentos/certs/material.env` and its CA, common certificate and private key to remain readable. See "Multi HTTPS -> HTTP: old certificates" below. Single HTTPS -> Multi HTTP can be split without old certificates.
- Changing topology and protocol together cannot be done in one step; see "Topology and protocol changed together: split into two steps".

Other topology changes not supported automatically:

| Scenario | Support | Handling |
| --- | --- | --- |
| Multi -> Single / remove nodes | Not automatic | Manual `etcdctl member remove` (Option A), or snapshot/clean rebuild (Options B/C) |
| Replace a node, change IP, reorder, insert/remove in the middle | Not automatic | Existing member name/IP mismatch is rejected; manual remove/add (Option A), or snapshot/clean rebuild |
| All etcd data directories lost, or the inherit node is removed from `etcd_nodes` | Not automatic | Restore from an existing snapshot or redeploy cleanly (Options B/C); do not rely on `--etcd-inherit-node` to recover an old cluster from empty data |
| Mixed certificates or mixed HTTP/HTTPS members | Not supported | Unify protocol and certificate material on all etcd nodes first; otherwise startup fails closed |

### Same-topology transition steps

Applies to the "Single (no expansion)" and "Multi (no expansion)" rows above, using the default lifecycle without extra `init` flags:

```bash
# 1. Stop business on all business nodes
./agentos.sh down

# 2. Update security.certificate_path in config.yaml on all nodes (or clear it)
#    Keep the etcd_nodes order and IPs unchanged

# 3. Run on every etcd node (do not add --etcd-inherit-node)
./agentos.sh init

# 4. Follow the normal up lifecycle; business up waits for migration completion
./agentos.sh up
```

For a full release upgrade, run `deinit -> uninstall -> install` after step 1, then steps 3 and 4; these steps can be skipped for a protocol-only switch without uninstall/reinstall.

During multi-member migration, do not run `clean`, do not edit `agentos-peer-scheme`, and do not delete `.peer-migration.json`.

### Missing scheme marker: verify the original protocol before startup (data-preserving)

`agentos-peer-scheme` is written after etcd starts or migration completes. If a historical data directory has `member/` but no marker, the scripts distinguish "unknown source" from "confirmed HTTP" by reading `peerURLs` from the `members` bucket in `member/snap/db` offline. A verified `http` source starts normally or runs the HTTP -> HTTPS migration; a verified `https` source restarts on the same protocol without falsely triggering HTTP -> HTTPS migration, preserving the original Cluster ID, Member ID and business data.

If the backend member table is corrupt, mixed or unparseable, startup fails closed instead of guessing the listener protocol and prints recovery guidance. Data-preserving recovery steps:

1. Stop all business and etcd, and back up the original `/var/lib/agentos/etcd` directory or disk snapshot.
2. Confirm the original Peer protocol from other healthy members' markers, old configuration, or `etcdctl member list` against a healthy member using the original protocol parameters.
3. On every etcd node missing the marker, write only `http` or `https` to `/var/lib/agentos/etcd/agentos-peer-scheme`, then run `init`/`up` with the target configuration. Original data and member identity are retained.
4. If the original protocol truly cannot be confirmed, do not guess the marker; keep the backup and use Option C (self-taken snapshot and clean rebuild).

### Adding nodes

Applies to same-protocol expansion (HTTP -> HTTP, HTTPS -> HTTPS) above; new nodes must have empty data directories. **This scenario is not part of the default `init/up` flow and must use `--etcd-inherit-node`**:

```bash
# 1. Stop business on all business nodes; complete package upgrade as needed (deinit -> uninstall -> install)
./agentos.sh down

# 2. Use the same config.yaml on all nodes; append new nodes at the end of etcd_nodes.
#    Keep old order, member names, IPs and ports unchanged.
#    For HTTPS expansion, all nodes also need the same mutually compatible HTTPS certificate material.

# 3. Start all old etcd nodes first (nodes with data resume as existing; no member add)
./agentos.sh init --etcd-inherit-node <old-etcd-node-IP>

# 4. Start new etcd nodes one by one, passing the same inherit node IP on every etcd node
./agentos.sh init --etcd-inherit-node <old-etcd-node-IP>

# 5. Run up and confirm all target members appear before starting business
./agentos.sh up
```

Notes:

- Plain `./agentos.sh init` (without `--etcd-inherit-node`) does not perform cluster discovery or `member add` and cannot be used for expansion.
- `<old-etcd-node-IP>` must be an existing member IP in `cluster.etcd_nodes` in the current `config.yaml`; it cannot be a new node's own IP.
- Every etcd node (both old nodes with data and new empty nodes) must pass the same `--etcd-inherit-node`; old nodes with local data start directly with existing state.
- Never omit `--etcd-inherit-node` on a new empty node: it would bootstrap a separate cluster.
- Add nodes one at a time to avoid concurrent `member add`.
- `member add` requires connectivity to all voting members. Start all old etcd members first; otherwise the operation retries and finally fails.

### Topology and protocol changed together: split into two steps

The automatic migrator requires the target topology to match the existing member set, so a protocol migration and expansion cannot complete in one `init`. When split, the protocol step uses plain `./agentos.sh init` (no flags), and the expansion step uses `./agentos.sh init --etcd-inherit-node <old-etcd-node-IP>`. Recommended split:

| Target path | Recommended steps |
| --- | --- |
| Single HTTP -> Multi HTTPS | Option A: keep single-node `etcd_nodes`, perform single HTTP -> HTTPS, then append nodes with HTTPS expansion. Option B: keep `certificate_path` empty, expand under HTTP first, then perform multi HTTP -> HTTPS |
| Single HTTPS -> Multi HTTP | Option A (works without old certs): keep single-node, clear `certificate_path` and perform single HTTPS -> HTTP, then append nodes with HTTP expansion. Option B: if old HTTPS material is readable, expand under HTTPS first, then migrate back |
| Multi HTTP -> Multi HTTPS (with expansion) | Option A: perform multi HTTP -> HTTPS on the original `etcd_nodes`, then add HTTPS nodes. Option B: keep HTTP, add nodes first, then perform multi HTTP -> HTTPS |
| Multi HTTPS -> Multi HTTP (with expansion) | Only if original HTTPS material is available: perform multi HTTPS -> HTTP on the original topology, then add HTTP nodes; or expand under HTTPS first and migrate afterward. If material is gone, automatic completion is impossible; use fallback procedures |

Verify etcd health and business recovery after each step before proceeding.

## Multi HTTPS -> HTTP: old certificates

An existing multi-member HTTPS cluster persists Peer URLs as `https://IP:32380` and enables Peer mTLS. To migrate back to HTTP:

1. `member update` must be committed through the old member-table quorum and old TLS identity.
2. During the transition, the old HTTPS Peer connections and the new temporary Peer listener must coexist, so the **original HTTPS cluster's** CA, common certificate and private key must be available.
3. By default the material lives in tmpfs `/run/agentos/certs/material.env` and the files referenced by the manifest.

Therefore:

- If old certificates are still present (for example, only business was stopped and config changed in place without a full `deinit`/`uninstall` or reboot), perform the "Multi (no expansion)" HTTPS -> HTTP automatic migration above first, then complete the upgrade lifecycle.
- If a full uninstall is required, the old version's `deinit`/`uninstall` may clean tmpfs certificates before the new `init`:
  - Prefer completing multi HTTPS -> HTTP migration before uninstall.
  - Alternatively, keep the original HTTPS configuration, re-run the certificate preparation flow in the new version (regenerating CA, common certificate, private key and `material.env` under `/run/agentos/certs` from the `/run` certificate source; in Platform-integrated deployments this is provided by `platform-security-materialize.service`, while standalone deployments provide it through the operator or an external mechanism), then switch to the target HTTP configuration for migration. Never back up the plaintext private key to disk, logs or external media.
  - Missing original material makes migration fail and blocks business startup; it will not silently downgrade. In that case, keep HTTPS or use the snapshot/clean rebuild fallbacks below.

Single-member HTTPS -> HTTP in the normal direct-start path does not use old certificates or peer TLS communication, so it is not affected by this limitation. Only when a leftover `.peer-migration.json` from an interrupted migration requires resuming does the resume flow still require source-protocol material as originally planned.

## Fallback procedures for unsupported paths

The following are manual fallbacks, not built-in automatic upgrade paths. Stop all business, back up the original data directory, and rehearse in a test environment first.

### Option A: Manual `etcdctl member remove/add`

Use for scale-in to single, removing nodes, replacing nodes/IPs, and cleaning up residual members.

1. Stop business, ensure the cluster still has a healthy quorum, and prepare etcdctl access for the current protocol (HTTP directly; HTTPS with `--cacert`, `--cert`, `--key`).
2. List members:

   ```bash
   ETCDCTL_API=3 etcdctl --endpoints=<current-scheme>://<healthy-node-IP>:32379 [TLS options] member list -w table
   ```

3. Remove members one at a time:

   ```bash
   ETCDCTL_API=3 etcdctl --endpoints=<current-scheme>://<healthy-node-IP>:32379 [TLS options] \
     member remove <member-id>
   ```

   Do not remove multiple members at once; verify cluster health after each removal to avoid losing quorum. If `member remove` transiently fails with `local member has not been connected to all peers, reconfigure breaks active quorum`, peer connections have not stabilized yet; verify all members are healthy and retry.
4. Keep the data-bearing survivors as existing cluster members. Update `etcd_nodes` in `config.yaml`, retaining only the contiguous prefix starting from `etcd0` (or otherwise keep each survivor's index and `etcdN` name unchanged).
5. On nodes that are no longer used, run `./etcd.sh down` to stop etcd, then `./etcd.sh clean -y` to remove their stale data directories so they cannot rejoin by mistake.
6. Run `./agentos.sh init` and `./agentos.sh up` with the target config, then verify members, Peer URLs and business data.

Limitation: if the current HTTPS cluster's old certificates are gone, etcdctl cannot perform member operations; use snapshot/clean rebuild instead.

### Option B: Clean data and redeploy (etcd business data discarded)

Use only when business data can be discarded or restored from business backups, or a clean cluster is intended. `clean` deletes etcd data, the scheme marker and migration state.

```bash
# 1. Stop business on all business nodes
./agentos.sh down

# 2. Stop etcd on all etcd nodes (deinit also stops etcd/Redis and cleans certificates;
#    ./etcd.sh down stops the service only)
./agentos.sh deinit

# 3. Clean data on all etcd nodes
./etcd.sh clean -y

# 4. Set target topology/protocol in config.yaml; run install first if uninstalled or reinstalling
./agentos.sh install
./agentos.sh init
./agentos.sh up
```

For a fresh multi-node deployment, run `init`/`up` on each node according to the [multi-node deployment guide](./deploy-multi-node.md).


Run `clean` only after confirming all target nodes are being rebuilt and a backup is available. Do not clean only one member of a multi-member cluster and expect to preserve the old cluster.

### Option C: Take your own snapshot then clean/restore rebuild

Use when a point-in-time data copy must be retained but the target path is unsupported by automatic migration (scale-in, node replacement, multi HTTPS -> HTTP after old certificates are gone). Snapshot restore rebuilds member metadata and is not equivalent to built-in same-cluster member migration; whether the original Cluster ID/Member IDs are retained depends on the restore procedure. Always back up the original data directory.

1. While the original cluster is healthy, save one snapshot from any healthy member and record its revision; do not mix snapshots from lagging members:

   ```bash
   # HTTP cluster
   ETCDCTL_API=3 etcdctl --endpoints=http://<etcd-node-IP>:32379 \
     snapshot save /var/backups/etcd-$(date +%Y%m%d%H%M%S).db

   # HTTPS cluster (use AGENTOS_CERT_* paths from /run/agentos/certs/material.env)
   ETCDCTL_API=3 etcdctl --endpoints=https://<etcd-node-IP>:32379 \
     --cacert=/run/agentos/certs/ca.crt \
     --cert=/run/agentos/certs/common/server.crt \
     --key=/run/agentos/certs/common/server.key \
     snapshot save /var/backups/etcd-$(date +%Y%m%d%H%M%S).db
   ```

   Also back up `/var/lib/agentos/etcd` or the underlying disk snapshot.

2. Stop all business and etcd:

   ```bash
   ./agentos.sh down       # all business nodes
   ./agentos.sh deinit     # or ./etcd.sh down, all etcd nodes
   ```

3. For a clean rebuild, follow Option B (`clean -y`, update config, `init`/`up`) and restore business data from business backups.

4. To restore data from the etcd snapshot:
   - With all target etcd nodes stopped, use the bundled `etcdctl snapshot restore` (if `etcdutl` is available, the equivalent is `etcdutl snapshot restore`) to restore the same snapshot into each target member's data directory with consistent `--initial-cluster`, `--initial-advertise-peer-urls` and `--initial-cluster-token`.
   - Check ownership of `/var/lib/agentos/etcd`, target-protocol Peer metadata and the scheme marker.
   - Run `init`/`up` with the target config and verify members and business data.

   Use the installed etcd version's `etcdctl snapshot restore --help` or `etcdutl snapshot restore --help` for exact arguments. This is a manual disaster-recovery procedure, not an automatic upgrade path; do not use it in production without rehearsal.

### Option D: Downstream-provided standalone `etcd-migrate-tls.sh`

Some downstream deployment packages provide a standalone `etcd-migrate-tls.sh` script (**not included in this repository; the repository does not contain `deploy/etcd-migrate-tls.sh`**) for **legacy plaintext HTTP clusters -> new mTLS HTTPS clusters requiring `security.certificate_path`**. Use it when the old version lacks built-in automatic migration or downstream explicitly chooses this workaround.

If you use a downstream-provided script, follow its header; the typical lifecycle is:

```bash
./agentos.sh down
./agentos.sh deinit
./agentos.sh uninstall
./agentos.sh install
<downstream-script-path>/etcd-migrate-tls.sh   # run independently on every etcd node
./agentos.sh init
./agentos.sh up
```

The script backs up the old data directory on each etcd node, saves or offline-copies a snapshot, uses `etcdctl snapshot restore` to generate new HTTPS Peer metadata and writes `agentos-peer-scheme=https`. Limitations:

- Supports **HTTP -> HTTPS only**; it does not support HTTPS -> HTTP, expansion/shrink, node replacement or topology changes.
- Requires a non-empty new `security.certificate_path` and an existing old etcd data directory.
- Run independently on every etcd node; it does not share snapshots across nodes. Stop all business before running.
- It is a standalone fallback outside the `agentos.sh init/up` automatic path. Back up the original data directory and validate in a test environment first.

Built-in automatic migration already supports data-preserving HTTP -> HTTPS upgrades for single- and multi-member clusters; use this script only when the built-in path is unavailable or the old version does not include it.

## Prohibited operations and troubleshooting

- Do not run `./etcd.sh clean -y`, edit `agentos-peer-scheme` manually, or delete `.peer-migration.json` during migration.
- Do not mix old/new certificates or HTTP and HTTPS members; all etcd members must use the same target protocol and compatible certificate material.
- During multi-member protocol migration, do not shut down nodes early or block TCP `32381`; losing quorum prevents the migration from committing.
- Single-member reverse migration does not require old certificates. If old certificates are missing for a multi-member reverse migration, do not use `--force-new-cluster` or edit member metadata directly; restore the material as described in "Multi HTTPS -> HTTP" or use snapshot/clean rebuild.
- If the member table differs from `config.yaml` after expansion, check `journalctl -u agentos-etcd`; verify all old members were started and the same `--etcd-inherit-node` was passed everywhere.
