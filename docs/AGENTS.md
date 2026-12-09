# 文档维护

`zh/` 是中文权威源，`en/` 为结构对称的英文版本；Diátaxis 分类与导航见 [README.zh.md](README.zh.md)。工程方案、spec 和 feature 使用 [工程文档约定](engineering.md)。

- 更新已有主题原文，相关中文/英文命令、参数、默认值和生命周期语义同时校对，不增加重复 doc/ 目录。
- 架构事实核对当前 deploy 模块、ADX 构建和配置渲染；特别区分独立 gateway 与 Swarm、AFS 与兼容存储、安装顺序与启动顺序。
- 示例只含占位 IP/凭据；历史 OBS 命名空间不因仓库改名擅自替换。Release 链接使用 enterprise 仓，下载来源按真实制品路径核实。
- 用户文档不承诺未验证的部署成功。更新后检查相对链接、Shell/YAML 示例、双语结构及相关命令帮助；运行部署命令需独立验收环境和授权。

工程记录与用户文档共同维护在 docs：design 记录方案与确认，specs 记录当前契约，features 记录实施决策及证据。元数据、命名、状态、模板和索引命令统一见 [工程文档约定](engineering.md)，生成索引为 [INDEX.md](INDEX.md)。索引工具仅扫描这三个工程目录，不扫描 zh/en。
