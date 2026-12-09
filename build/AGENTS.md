# 构建开发

`build-v2.sh` 是当前交付入口，从 OBS archive 与明确的 Core/独立 Gateway 制品来源聚合 ADX 服务端、客户端与 Buildinfo。参数与来源见 [构建说明](README-v2.zh.md)。

- 不通过 source 执行带无条件 main 的构建脚本；构建会清理 build/dist 并访问网络，验证用受控工作目录。
- Client 含各平台 TUI wheel；Server 带目标架构后缀；另产 Buildinfo。包名和内容验收以脚本实际产物为准。
- 更新下载来源同时验证架构、必需包、元数据、校验及离线安装行为。保留现有 etcd manifest/SHA256 校验，不因为“下载成功”跳过校验。
- 不把 latest/last_successful_build 当作不可变版本，不把本地主仓 gitlink 当成已下载制品的构建提交。
- 构建成功仅说明制品生成，安装、启动、跨节点和业务调用分别验收。升级发布线时同步双语用户指南和工程契约。
