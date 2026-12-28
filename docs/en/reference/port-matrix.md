# Port Matrix

## 1. Northbound Interfaces

| Component | systemd Unit | Port | Bind Address | Protocol | Semantics |
|---|---|---|---|---|---|
| Gateway | jiuwenswarm-gateway | **19001** | 0.0.0.0 (default, configurable) | As defined by the delivered Gateway | Gateway client ingress |
| Gateway Web/WS | jiuwenswarm-gateway | **19000** | With certificates, loopback only (`127.0.0.1`). Otherwise, `0.0.0.0` by default | HTTPS/WSS from Nginx with certificates. Otherwise, HTTP/WS | [Gateway WebChannel configuration](cluster-config.md) |
| JiuwenSwarm Static Web | jiuwenswarm-web | **5173** | 0.0.0.0 | HTTP | Started only by an explicit `up web` for debugging; not deployed by default on AgentOS (the management plane serves the frontend) |
| Business SSH (optional) | Business component | **2223** | Component-specific | SSH | Deployment provides the SSH_PORT default; actual listener and enablement depend on delivered components |
| A2X Registry | agent-gateway module | **4003** | Ingress VIP | HTTP or HTTPS (mTLS) | agent-registry |
| ADX Data-Plane Ingress | agentos-adx-ingress | **8080** | sandbox bridge IP | HTTP | Sandbox-side entry |
| ADX Data-Plane Ingress (local) | agentos-adx-ingress | **8080** | 127.0.0.1 | HTTP | Local full-route entry |
| Workspace API | agentos-afs-node / agentos-workspace | **18889** | 127.0.0.1 | HTTPS (mTLS) for AFS with certificates, HTTP for AFS without certificates or autofs-nfs | Workspace management API |
| Third-party agent `web_proxy` (reserved) | jiuwenswarm-gateway | **19101–19200** | With certificates, loopback only (`127.0.0.1`). Otherwise, `listen_host` | HTTPS/WSS from Nginx with certificates. Otherwise, HTTP/WS | Registry assigns dynamic ports. Keep this range free |
| JiuwenSwarm A2A Service | jiuwenswarm-gateway | **19100** | 127.0.0.1 | HTTP | A2A protocol service (disabled by default; fixed port excluded from allocation) |
| a2x-registry (standalone) | — | **8000** | 0.0.0.0 | HTTP/REST | Standalone default port; fixed to 4003 in the AgentOS integrated deployment |

## 2. Platform Internal Interfaces

| Interface | Process | Port | Bind Address | Semantics |
|---|---|---|---|---|
| Coordinator API | adx-coordinator | **19500** | node IP | Cluster control plane |
| Node API | adxlet | **19501** | node IP | Node control plane |
| Node Relay | adxlet | **19502** | node IP | Data-plane business traffic proxy |
| Runtime Control | adxlet | **19503** | sandbox bridge IP (runsc) / node IP | Control interface that the in-sandbox Execd connects back to |
| APIServer Control Plane | adx-apiserver | **8888** | 127.0.0.1 | Management-plane control API (loopback only; upstream of the ingress management-plane routes) |
| Ingress Health | adx-apiserver | **18080** | 127.0.0.1 | Data-plane ingress health check / metrics |
| Relay Health | adxlet | **18443** | 127.0.0.1 | Relay health check |
| Coordinator Metrics | adx-coordinator | **19090** | 127.0.0.1 | Prometheus metrics (cluster/scheduling state) |
| Node Metrics | adxlet | **19091** | 127.0.0.1 | Prometheus metrics (readiness gauges such as `adx_node_accepting_allocations`) |
| APIServer Metrics | adx-apiserver | **19093** | 127.0.0.1 | Prometheus metrics |
| Sandboxd HTTP | sandboxd | **23199** | 127.0.0.1 | Sandbox daemon management API |
| Sandboxd DNS | sandboxd | **53** | sandbox bridge IP | In-sandbox DNS resolution (UDP + TCP) |
| Workspace Internal API | workspace_service | **18890** | 0.0.0.0 | Inter-node internal port |
| Ingress TLS | adx-apiserver | **8443** | — | Enabled when a certificate is configured |
| Browser Runtime MCP | jiuwenswarm | **8940** | 127.0.0.1 | Local MCP port of the browser channel (on demand) |
| Desktop Control Bridge | jiuwenswarm | **18766** | — | Control bridge of the desktop channel (on demand) |

## 3. Storage and Infrastructure

| Component | Port | Bind | Notes |
|---|---|---|---|
| etcd client | **32379** | node IP + 127.0.0.1 (dual-bind in both forms) | Cluster metadata |
| etcd peer | **32380** | single-node 127.0.0.1 / multi-node node IP | Raft inter-node communication (members only, no local callers) |
| Redis | **6379** | single-node 127.0.0.1 / multi-node node IP + 127.0.0.1 | ADX coordination cache (password required) |
| NFS/nfsd | **2049** | 0.0.0.0 | Workspace storage (NFS backend data plane) |
| rpcbind | **111** | 0.0.0.0 | NFS discovery (TCP+UDP) |
| rpc.mountd | **20048** | 0.0.0.0 | NFS mount negotiation |
| rpc.statd | random | 0.0.0.0 | NFS lock recovery (NLM, random port) |
| sshd | **22** | 0.0.0.0 | In-container SSH (the container's own management channel) |
| Platform auth service | **8088 / 8090** | Ingress VIP | Gateway uses 8088 (mTLS) by default when certificates are configured and 8090 (HTTP) otherwise. Override with `AGENTOS_AUTH_SERVICE_URL` |
| OTLP Collector | **4317 / 4318** | — | Trace export target when tracing is enabled (gRPC / HTTP; the gRPC port maps to the HTTP port on the same address) |
| AFS storage backend | **7400 / 7401 / 7500 / 7501** | node IP for gRPC / 127.0.0.1 for REST | gRPC / REST ports of meta / node; enabled when the AFS backend is selected |
| conch service | **4063** | — | conch tool-sandbox backend |

## 4. Unix Sockets

| Socket Path | Owner | Purpose |
|---|---|---|
| `/run/jiuwenbox/jiuwenbox.sock` | jiuwenbox | jiuwenbox daemon API |
| `/run/agentos-sandboxd/sandboxd.sock` | sandboxd | Sandbox management channel |
| `/opt/adx/run/control/supervisor.sock` | adxctl(coordinator) | Process supervision control |
| `/opt/adx/run/node/supervisor.sock` | adxctl(node) | Process supervision control |
| `/opt/adx/run/ingress/supervisor.sock` | adxctl(ingress) | Process supervision control |
| `/opt/adx/run/node/route.sock` | adxlet | Node-internal routing |
| `/opt/adx/run/node/adxlet-admin.sock` | adxlet | adxlet admin interface |
| `/root/.jiuwenbox/workspace/*/control.sock` | jiuwenbox | Per-workspace control socket (created on demand at runtime) |

## 5. Sandbox / Instance-Internal Network (Not Visible on the Host)

| Interface | Port | Notes |
|---|---|---|
| Execd | **50090** | Listening inside each sandbox (same value as the E2B-compat header `E2b-Sandbox-Port`); reached via the sandbox network namespace |
| AgentServer | **18092** | Default AgentServer listen port inside agent instances (RL training / evaluation); fixed port excluded from allocation by the node port allocator |
| Supervisor address pool | — | Default pool `100.64.0.0/10` (a network segment, not a port; address pool for sandbox supervisors; falls back to the next default pool in order upon route conflicts with the host) |
