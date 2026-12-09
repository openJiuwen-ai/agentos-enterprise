# 如何新增部署模块

`deploy/agentos.sh` 采用"模块注册 + 钩子函数 + 调度引擎"架构（背景见[部署架构解析](../explanation/architecture.md)）。新增模块需实现钩子并注册各阶段顺序；涉及新阶段或全局前提时还需核对调度逻辑。

## 第 1 步：创建模块目录与 module.sh

在 `deploy/` 下新建 `<module>/` 目录，放入 `module.sh` 并实现钩子函数：

```bash
# deploy/mymodule/module.sh

# 部署/启动（up / restart 时按声明顺序调用）
mymodule_up() {
    bash "${SCRIPT_DIR}/mymodule/deploy_mymodule.sh" up "$@"
}

# 停止（down / restart 时逆序调用）
mymodule_down() {
    bash "${SCRIPT_DIR}/mymodule/deploy_mymodule.sh" down "$@"
}

# 安装 whl 包（install 时调用）
mymodule_install() {
    local -a wheels=()
    local wheel
    for wheel in "${AGENTOS_ROOT}"/mymodule-*.whl; do
        [ -f "${wheel}" ] && wheels+=("${wheel}")
    done
    if [ "${#wheels[@]}" -ne 1 ]; then
        echo "Expected exactly one mymodule wheel, found ${#wheels[@]}" >&2
        return 1
    fi
    "python${PYTHON_VERSION}" -m pip install "${wheels[0]}" --quiet
}

# 卸载 whl 包（uninstall 时逆序调用）
mymodule_uninstall() {
    "python${PYTHON_VERSION}" -m pip uninstall -y mymodule
}

# 只读状态探测（可选；输出格式: mymodule|<service>|<state>|<detail>）
mymodule_status() {
    local state=stopped
    if systemctl is-active --quiet mymodule.service; then
        state=running
    elif systemctl is-failed --quiet mymodule.service; then
        state=failed
    fi
    echo "mymodule|mymodule.service|${state}|systemd"
}
```

## 第 2 步：注册到 MODULES 数组

编辑 `deploy/agentos.sh` 顶部数组，在目标存储后端分支中分别核对启动与安装顺序。默认 AFS 示例：

```bash
MODULES=("etcd" "afs" "jiuwenbox" "agent-runtime" "redis" "agent-gateway" "jiuwenswarm" "mymodule")
INSTALL_MODULES=("etcd" "jiuwenbox" "agent-runtime" "afs" "redis" "agent-gateway" "jiuwenswarm" "mymodule")
```

`up` 使用 MODULES，`install` 使用 INSTALL_MODULES；`down` 和 `uninstall` 分别逆序。AFS 安装依赖 ADX 已解包模板，但启动须先于 ADX，因此两数组有意不同。autofs-nfs 分支仍使用 workspace-storage。显式 AGENTOS_MODULES 同时覆盖两数组，需自行确保阶段依赖。etcd/redis 只参与安装/卸载，其服务由 init/deinit 管理。

## 钩子函数一览

| 钩子 | 调用时机 | 参数 | 说明 |
|------|----------|------|------|
| `<module>_up` | `up` / `restart`，按 MODULES | 透传额外参数 | 启动服务 |
| `<module>_down` | `down` / `restart`，逆序 | 透传额外参数 | 停止服务 |
| `<module>_install` | `install`，按 INSTALL_MODULES | 透传 | 本机 pip 安装 whl |
| `<module>_uninstall` | `uninstall`，逆 INSTALL_MODULES | 透传 | 本机 pip 卸载 whl |
| `<module>_status` | `status`，顺序 | 无 | 只读探测，state ∈ running / stopped / failed / disabled / N/A |

未实现的钩子会 warning 后跳过；status 缺失时输出占位。必需能力不能依赖“跳过”来验收：install/up 钩子失败会中止，down/uninstall 继续其他拆除项后汇总失败。restart 是整体 down/up，模块 restart 钩子目前不由主入口直接调度。

## 可用的全局变量

`module.sh` 中可直接引用（由 `agentos.sh` 在 source 前定义）：

| 变量 | 说明 |
|------|------|
| `SCRIPT_DIR` | `deploy/` 目录绝对路径 |
| `AGENTOS_ROOT` | agentos 根目录（whl 包查找处）绝对路径 |
| `PYTHON_VERSION` | 选定的 Python 版本（默认 3.11） |
| `BIND_IP` | `--ip` 指定的本机 IP（多网卡环境），为空时各组件自动探测 |
| `info` / `success` / `warning` / `error` | 日志函数 |

## 命名规范

- 模块名：小写字母 + 数字 + 连字符（如 `agent-gateway`）
- 钩子函数名：`<module名>_<hook>`，hook ∈ up / down / install / uninstall / status
- `module.sh` 内部函数建议加 `_` 前缀（如 `_mymodule_helper`）避免命名冲突

完整模板与现有模块实现见 [deploy/README.zh.md](../../../deploy/README.zh.md) 与 `deploy/*/module.sh`。
