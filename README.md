# B 站点播与解析 · Bili Relay

在 QQ 群发送 B 站视频链接、短链、分享卡片或单独的 BV / av 号，机器人会解析视频并发送信息卡和视频。支持分 P、引用消息、群级防重复和 QQ 表情仲裁。解析过程不需要大语言模型。

1.1.0 新增点歌、视频搜索、音视频点播和 Google Gemini 原生理解。保留原插件 ID、数据路径和链接解析配置。关闭 `player_enabled` 可单独停用这些新功能。

1.1.1 为短片转码预留更多空间，减少不同 FFmpeg 版本下因码率波动导致的体积超限。

## 点播

| 群聊消息 | 响应 |
| --- | --- |
| `搜视频 海边电车`、`搜歌 海风来信` | 列出最多 5 项，包含序号、标题、UP 主和时长 |
| `听歌 海风来信`、`看视频 海边电车` | 直接把首个匹配结果作为语音或视频发送，也可以用 BV 号或链接代替关键词 |
| `2`、`第 2 个`、`2 音频`、`2 视频`、`2 链接` | 选择候选。搜歌默认发语音，搜视频默认发视频 |
| `换一批`、`上一批`、`取消点播` | 翻页或结束选择 |
| `只听声音`、`发视频`、`只要链接` | 切换当前视频的投递方式，也可以引用 B 站链接后说「转语音」 |
| `分析视频 BV1xx411c7mD 画面里发生了什么？` | Gemini 直接理解带声音的 MP4，也可用候选序号或引用消息指定视频 |
| `分析音频 BV1xx411c7mD` | Gemini 只听 MP3 音轨 |
| `提取字幕 BV1xx411c7mD` | 取现有字幕，优先中文，过长时标出截断。部分视频无字幕或需要登录 |

指令可带斜杠。按群、机器人和发送人分别保留最近的选择，3 分钟后过期，重载后清空。选择完成后单独的数字不会再次触发。自然语言点播需要会话模型支持工具调用并按 AstrBot 的唤醒设置触发。群白名单、黑名单和 @ 要求同样适用于工具。

HTTP 模式下，网关通过带随机令牌的临时地址拉取语音，需支持 URL 形式的 OneBot record 消息，FFmpeg 需支持 libmp3lame。非 HTTP 模式仅支持 3 MiB 以内的内联语音。音频与视频共用缓存容量和过期设置。

### 音视频理解

1.2.0 新增可选的 [Native Media](https://github.com/niconieryr/astrbot_plugin_native_media) 联动。启用后，分析指令和 bili_understand 会把音视频交给当前 Gemini 主会话，保留人设和会话上下文。媒体在 Native Media 插件数据目录按会话归档，可按时间段追问。该模式使用当前会话的供应商，受两个插件的体积限制及 Native Media 的群权限约束。读取失败不使用其他供应商。直接点播、普通链接解析和提取字幕仍按原规则处理。

提供给模型的工具有 `bili_search`、`bili_info`、`bili_play`、`bili_understand` 和 `bili_subtitle`。播放和分析只接受当前请求中的 B 站视频、该用户最近的点播或候选序号。用户没有要求取字幕时不调用字幕接口。Gemini 失败时直接提示原因，不自动用字幕生成总结。

未安装或已卸载 Native Media 时，独立模式可在 `gemini_provider` 下拉框中指定原生 Google GenAI 供应商。留空时优先用当前会话的原生 Gemini，再检查默认识图模型。使用提供商已有的异步 Google SDK 客户端，依赖该适配器的 `client.models.generate_content` 接口。理解请求会把媒体及相关问题发给所选供应商，可能产生费用。普通链接解析、指令搜索、点歌、取字幕均不自动发起理解请求。

默认单次理解上限 10 分钟、16 MiB。超过体积限制时用 FFmpeg 降低码率并保留整段，视频会降帧，细节可能丢失。仍超限时请选较短的分 P。单次只处理一个理解任务。默认语音上限 15 分钟。另受原有下载总量和时长上限约束。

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
