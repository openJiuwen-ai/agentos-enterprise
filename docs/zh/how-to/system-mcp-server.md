# 预置 system-mcp-server

测试版 `agentos-mcp` 不会自动迁移：旧服务单元或旧认证文件存在时，新服务拒绝启动；旧连接器存在时，新预置拒绝写入。升级前先用旧版脚本撤销凭据、停止并退役旧服务，清理旧工作区连接器，再按安全要求归档旧认证文件和服务单元；确认旧凭据失效后启动新版本。不要只删除认证文件来绕过撤销。

`agentos.sh install` 随 Server 包安装脚本。`up` 在首个管理节点启动仅提供连通性测试工具的 Streamable HTTP 服务。需要systemd、AgentOS 业务 Python（含 `mcp`、`uvicorn`） 和 curl。默认模块集无需额外操作。若显式覆盖 `AGENTOS_MODULES`，请保留 `agent-runtime` 并将 `system-mcp-server` 排在其后。确认远端 AgentServer 能访问管理节点 TCP 9722；`GET /healthz` 返回 204 只表明服务就绪。

## HTTP 访问范围

与默认 RAG 连接器一致，MCP 使用 `http://<管理节点内网 IP>:9722/mcp`，仅限可信隔离网络。HTTP 不加密长期 Bearer Token，也不验证服务端身份。限制 TCP 9722 仅允许受信的 AgentServer 节点访问；不要对外暴露或经不可信代理转发。旧 HTTPS 绑定不会自动降级，切换时请用 `rotate` 换发令牌并重载实例。独立的 `--platform` 工作区查询仍要求 mTLS。

## 默认方式：管理节点异步预置

首管理节点 `up` 确认 HTTP `/healthz` 返回 204 后，通过 `systemctl --no-block restart` 排队启动 `system-mcp-server-preset.service`。该 root 后台任务采用 `Type=simple` 和 `RemainAfterExit=yes`，开机也可运行，不等待 Manager 安装完成才返回。本机 `/usr/local/mindagent/.venv/bin/python` 不可执行时跳过。只在可信的 MindAgent 安装环境启用。

`auto` 对依赖未就绪的情况前 600 秒每 10 秒重试，之后每 120 秒重试，等待期间释放预置锁。等待时 `status` 显示 `n/a`，不代表失败。成功即退出；再次启动只验证已有绑定，不重置断开选择。撤销（包括首次预置前撤销）后跳过，冲突不覆盖。`active (exited)` 也可能是撤销后跳过，请查看日志。升级时成对保留 `/etc/system-mcp-server/auth.json` 与管理员 `state.json`，保持原权限与管理员 UUID。重建 Manager 导致 UUID 变化、地址改变或记录不一致时不自动换绑；旧摘要不会自动失效，先撤销再处理。不要以删除文件替代撤销。

```bash
systemctl status system-mcp-server.service system-mcp-server-preset.service
journalctl -u system-mcp-server-preset.service -b --no-pager
```

## 维护：手动检查与预置

手动处理前先停止预置单元并暂停其他工作区写入。第一条 Python 命令只检查，第二条仅在确需手动预置时执行；均不后台重试。不要通过删除 `auth.json` 恢复撤销。非默认路径需要显式参数时，在部署阶段先协调自动任务，避免同时写入。

```bash
systemctl stop system-mcp-server-preset.service
```

```bash
python3 /usr/local/lib/system-mcp-server/preset-connector.py install --check
python3 /usr/local/lib/system-mcp-server/preset-connector.py install
```

- 从运行中的 `system-mcp-server.service` 对应的本机安装单元读取服务 IPv4 和端口。不接受回环或通配地址。`--check` 不验证沙箱到服务的网络连通性。
- 从本地 Docker 中唯一的 Compose 项目 `agentos-manager`、服务 `agentos` 容器读取默认管理员。使用容器内 Manager 的数据库模块按 `AGENTOS_ADMIN_USERNAME` 只读查询用户表的 UUID、用户名、角色和启用状态。依赖 Manager 内部数据库结构；不传递登录 Token，不读取其他用户记录。
- 以 `agentos` 身份运行 `/usr/local/mindagent/.venv/bin/python`，复用 Platform 的 `preset_assets_pending` 检查资产和工作区属主。该检查不是跨进程写锁。默认工作区根目录 `/home/agentos/users`，自定义时传入与 Platform 一致的 `--home-base`。
- 默认要求 Manager 容器、Platform 环境和 MCP 服务在同一管理节点。管理员工作区可以归属其他节点。脚本先查询 Workspace API 归属，再核对 `owner`、`state=ready`、访问路径、属主和挂载。即使显式指定输入，也必须能查询归属。
- autofs-nfs 要求用户目录为实际挂载点；AFS 仅接受指向 `<导入根>/<归属节点 ID>/users/<用户名>` 的入口符号链接，并检查 `users` 挂载。远程 NFS 校验节点 IP 与导出路径，本机 bind 校验归属 IP 和目录一致性。默认数据根 `/home/agentos/.users` 与 AFS 导入根 `/run/afs/imports` 可通过 `--storage-root` 和 `--afs-import-root` 指定。未挂载、目录残留或只读时拒绝写入，不在本机另建家目录。
- 若唯一待预置项是已经显式断开的 RAG，保留其状态并继续；缺失的 RAG 或其他未完成资产仍会阻止预置。

## 兼容方式：手动指定输入

在仅 root 可写的目录准备两份刚核实的 JSON 文件（root 所有，不允许组或其他人写入）：

- `admin.json`：从受信 Manager 用户清单选取本机默认管理员的单条记录，字段为 `username`、`user_id`（UUID）、`role`（`admin`）、`is_active`（`true`）。此模式下脚本信任运维提供的记录，不会在线复核角色或数据时效。
- `workspace.json`：对应用户的 `GET /api/v1/workspace` 完整响应，包含 `data`；目录、工作区和配置必须存在，`assets.preset_pending` 应为空对象（已断开的 RAG 除外）。B050 可使用此方式。支持机机认证的版本也可将 `--workspace-record` 及其值换成 `--platform https://192.0.2.10:8088 --ca CA文件 --cert 客户端证书 --key 客户端私钥`。不要把登录凭据写入文件。

以下 IP 仅用于示例，替换成首个管理节点的内网地址。用户根目录默认为 `/home/agentos/users`，按需加 `--home-base`。

```bash
python3 /usr/local/lib/system-mcp-server/preset-connector.py install \
  --admin-record /run/ops/admin.json \
  --workspace-record /run/ops/workspace.json \
  --url http://192.0.2.10:9722/mcp
```

首次预置生成 256 位随机 Bearer Token，工作区 `state.json` 仅属主可读写，`/etc/system-mcp-server/auth.json` 仅保留 SHA-256 摘要与绑定信息。请限制工作区、连接器编辑界面、备份和导出的访问。脚本保留其他连接器，同名冲突时停止；预置未就绪时核实原因并重跑。重复 `install` 沿用原值。已有 AgentServer 须受控重载。

在一体机新会话中确认 `initialize` 成功、`tools/list` 列出 `system_mcp_server_ping`。让助手直接调用该工具（参数 `{}`），不要用脚本替代。`tools/call` 应返回 `{"service":"system-mcp-server","status":"ok","version":"0.1.0"}`。这是经过认证的无副作用测试，不读取主机信息，版本表示测试服务版本而非 Platform 版本。若升级后仍显示旧工具列表，请刷新连接器并新建会话。同时验证普通工作区无预置、无效凭证返回 401、重启后仍可连接和登录后立即发送首条消息的表现。

服务逐请求校验持有者凭证，不追踪登录、角色变更或自动过期。停用管理员或退役前，执行 `python3 /usr/local/lib/system-mcp-server/preset-connector.py revoke`，再清理旧连接器。`revoke` 无需工作区在线，旧配置不会自动删除。对同一管理员换发时用 `rotate` 替代上例 `install` 并重载远端实例。

更换管理员时，先停止预置任务并暂停相关工作区写入，执行 `revoke`，确认旧凭据已失效，手动清理旧工作区的 `system-mcp-server` 条目；随后在 Manager 确认默认管理员已变更且新工作区就绪。新工作区如有同名条目，须先核实并处理，脚本不会覆盖它。然后执行：

```bash
python3 /usr/local/lib/system-mcp-server/preset-connector.py rebind --check
python3 /usr/local/lib/system-mcp-server/preset-connector.py rebind
```

`rebind` 只能处理已撤销的绑定，并从本机 Manager 在线读取当前默认管理员；不接受 `--admin-record`。它写入新工作区和服务端摘要，不自动清理旧工作区。`--check` 不写入或生成凭据；完成后重载远端 AgentServer 并检查新旧凭据。若中途异常留下新工作区条目，应先核实该条目后再清理和重试，不要删除撤销记录。`down` 先停止并禁用预置单元，再停止并禁用 MCP；`uninstall` 删除两个单元和脚本，保留绑定与撤销记录供升级复用。该服务没有主备自动切换。
