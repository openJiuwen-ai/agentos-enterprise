# 部署开发

## 模块地图

`agentos.sh` 编排节点配置、证书预检与模块钩子；`scripts/config.py` 读取集群配置；`agent-runtime/` 安装 ADX 并生成配置；`agent-gateway/` 装配独立网关和 registry；`agent-memory/` 提供可选共享 Agent Memory HTTP 服务模块（`scripts/agentos_memory.py` 同步 `memory.plugin.remote_url` 与沙箱允许 origin）；`jiuwenswarm/` 对接应用部署资产；`afs/` 和 `workspace-storage/` 分别服务默认 AFS、显式 autofs-nfs 后端。etcd/redis 由独立脚本管理服务生命周期。

## 行为约束

- `MODULES` 决定 up 顺序，`INSTALL_MODULES` 决定 install 顺序，down/uninstall 分别逆序；AFS 模式两者有意不同。显式 AGENTOS_MODULES 同时覆盖两者，调用者负责依赖顺序。
- etcd/redis 的模块钩子仅参与 install/uninstall；服务 init/deinit 独立处理。down 保留服务，deinit 保留数据。升级遵循 [etcd 数据兼容约定](../.agents/rules/etcd-keys.md)，不得自动调用 clean。
- Conch 和 agent-memory 均需通过 `AGENTOS_MODULES` 显式加入模块并自备运行时产物；外部独立部署的 agent-memory 只需在 `deploy/config.yaml` 配置 `agent_memory.remote_url` 即可自动联动 Swarm。moosefs 仅历史清理，workspace-storage 在 autofs-nfs 模式仍是有效后端。
- install 从新安装包持久化部署目录；运行配置以实际持久化副本及渲染优先级为准，不把编辑仓库模板等同于线上生效。
- 保持安全严格模式、只读 check/status、迁移与重复执行语义；先读对应脚本及测试，再改部署逻辑。

## 验证与边界

相邻 Python 用例在 tests/ut；先跑定向回归，触及生命周期补正常、失败、重复与恢复路径。真实安装、systemd、网络、挂载及证书使用独立验收环境。子组件内部行为到子仓修改，不能靠平台 fallback 掩盖契约失败。
