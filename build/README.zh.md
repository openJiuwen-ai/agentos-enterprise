# AgentOS 构建入口

当前交付使用 `build/build-v2.sh`，聚合 ADX、Swarm、Registry、Core 与独立 Gateway 等制品，产出 Client、目标架构 Server 和 Buildinfo 压缩包。

在仓根执行，先将占位值替换为已发布且相互兼容的版本：

```bash
export OPENJIUWEN_VERSION='<已发布的Core版本>'
export GATEWAY_VERSION='<已发布的Gateway版本>'
bash build/build-v2.sh --build-type=release --build-target=agentos_b050
```

构建需要 Linux、Bash 4.3+、下载/归档工具，以及带 pip 的 Python 3.11+。`--build-type` 和 `--build-target` 均必填；目标架构由 `ARCH` 指定，默认本机架构。构建会清空 `build/dist/` 并访问制品与依赖来源；制品聚合成功不代表部署或业务验收通过。

完整输入、来源、包结构与校验规则见 [构建详细说明](README-v2.zh.md)；双语操作指南见 [中文](../docs/zh/how-to/build-package.md) / [English](../docs/en/how-to/build-package.md)。
