# B 站视频解析 · Bili Relay

在 QQ 群发送 B 站视频链接、短链、分享卡片或单独的 BV / av 号，机器人会解析视频并发送信息卡和视频。支持分 P、引用消息、群级防重复和 QQ 表情仲裁。解析过程不需要大语言模型。

## 安装

1. 使用 AstrBot 4.30.5 或兼容的 4.x 版本，连接 OneBot v11（aiocqhttp）。在 AstrBot 的运行环境中安装 FFmpeg，确保可执行文件在 PATH 中，或设置 `ffmpeg_path`。
2. 在 AstrBot 插件管理页选择从链接安装，填入 `https://github.com/niconieryr/astrbot_plugin_bili_relay`。
3. 图片信息卡需要在相同 Python 环境和运行账号下执行 `python -m playwright install chromium`。也可以将 `card_mode` 设为 `text`。截图失败时会自动使用文字摘要。

## 配置与权限

在插件配置页调整以下选项。修改后保存并重载插件。

- `group_whitelist` 和 `group_blacklist` 使用英文逗号分隔群号。默认允许所有群，黑名单优先。可开启 `require_at` 限制为仅在提及机器人时响应。
- 默认使用 `http` 投递。将 `media_bind` 设为 OneBot 可达的内网接口，将 `media_origin` 设为对应地址。示例 `http://astrbot:6197` 适用于同一容器网络且服务名为 astrbot 的部署。不要将媒体端口暴露到公网。视频使用临时随机链接，任何持有链接的人在过期前都可以下载。
- 选择 `astrbot_file` 时需要设置 OneBot 可以访问的 `astrbot_file_base`。使用 `base64` 仅适合小文件，且不能同时启用 AstrBot 的回调地址。
- 默认游客访问。可通过 `cookie_file` 指定私有 JSON 文件，内容为 Cookie 名到字符串值的映射。相对路径从插件数据目录解析。请限制读取权限，勿将文件放入源码仓库。
- 需要群消息接收、发送视频与合并转发权限。启用 `arbiter` 时需要 OneBot 支持设置和查询消息表情。若网关不支持，可关闭该选项。运行账号需要访问 B 站、执行 FFmpeg 并读写插件数据目录。

## 使用

单独发送 `BV1xx411c7mD 2` 可选择第 2 P，或在群里发送视频网址。识别到视频后插件会停止该消息的后续处理。请避免同时启用其他监听相同消息的解析器。通过 `max_size_mb`、`max_duration_minutes` 和 `debounce_seconds` 控制下载与冷却限制。仅在有权使用和分享相关内容时使用。

## 来源与测试

基于 niconieryr 的 AstrBot 移植版 1.0.0。视频解析和表情仲裁源自 [astrbot_plugin_parser](https://github.com/Zhalslar/astrbot_plugin_parser)，经 Koishi 版移植。原始上游提交号未随移植版记录。保留原作者署名和 [MIT 许可](LICENSE)。

本版使用独立插件名 `astrbot_plugin_bili_relay`，补充浏览器依赖声明，修复同一 BV 号在消息链和原始消息重复出现时的识别问题。从旧版切换时，请停用旧插件，按新插件名迁移配置和所需的私有文件，避免重复回复。

在安装了依赖和 AstrBot 的环境中，运行 `python -m unittest discover -s tests`。测试使用模拟消息与临时文件，无需登录 QQ。
