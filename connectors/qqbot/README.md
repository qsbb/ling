# QQ 官方与 OneBot：实际接入边界

这里区分三件事：平台有接口、Ling 的适配器实现了、用户说一句话后的整条产品链路已验证。三者不是同一项。下列验收用签名样例、本地数据库和可校验的模拟 HTTP，不证明某个生产机器人已获授权、实际收到消息或在手机播放成功。

| 场景 | QQ 官方机器人（v2） | OneBot V11 / NapCat |
| --- | --- | --- |
| 入站私聊、群内 @ | 已接；身份是此机器人的 openid，不是 QQ 号 | 已接群/私聊消息；按实例和 QQ 身份区分 |
| 无人 @ 的普通群消息 | 需群主授予全量权限、开放平台登记 `GROUP_MESSAGE_CREATE` 回调，并在 Ling 此实例打开 `LING_QQBOT_ACCEPT_FULL_GROUP=1` 与群聊。默认关。只有官方 `is_you: true` 表示 @本机器人；旁听不等于自动发言 | 可接普通群消息，已有另行实现的群文化/互动机制；官方入口接收消息不代表实现了同样的全部行为 |
| 同窗口单张图片 | 已授权的内联 PNG/JPEG，先上传到该目标的 `/files`，再以返回的 `file_info` 发 `msg_type=7`；只有后者返回消息 ID 才记成功 | typed image 与原有图片发送均有路径；受限内联、已知 QQ 媒体主机或受支持的原生图片标识。可与正常文字、引用组合 |
| 同窗口异步语音条 | 与图片一样分两步；仅接受已编码的腾讯 SILK 音频。**不代表**「说一句发语音」自动启用 TTS，也不支持实时电话 | 现有语音适配走 record 段，且应满足编码、大小和实际实例能力约束 |
| 入站附件 | 官方 voice 分类、图片、视频按回调结构分类；不将参考 ASR 当作发言。只从已知腾讯媒体 CDN 读取，不跟随跳转，不带平台凭据，32 MiB 上限 | 图片/语音/视频按消息段处理，下载受渠道白名单、端口和大小约束 |
| 群内撤回 | 平台已有接口；**Ling 此适配器尚未接入**，不会执行删除 | 已有自己发出消息的撤回路径，平台返回失败/过期不能记为成功 |
| 跨群或跨平台转发图片 | 单目标媒体传输不是跨受众授权。不能沿用另一个群的 `file_info` 或消息 ID，更不能把开放平台 openid 当成 OneBot QQ 号。需要上层确认来源、目的会话、可见范围，再由目标渠道独立上传/发出 | 同样需要上层授权及确切目的会话；“发图片”、转发消息卡片和跨平台搬运不是同一项能力 |

主动消息还受平台权限、配额及 Ling 配置限制。没有可用被动窗口且未获主动权限时不发；不尝试以管理员身份删除他人消息。本轮没有适配频道（guild）事件、任意文件/视频上传、群管理、平台全量 API 或跨平台自动路由。

## 协议参考

- [腾讯：群消息事件字段与附件示例](https://bot.q.qq.com/wiki/develop/api-v2/autogen/event/group_message_create.html)
- [腾讯官方 SDK：私聊和群聊的富媒体参数、发送示例](https://github.com/tencent-connect/qqbot-nodejs/blob/main/USAGE.md) / [Python 两阶段示例](https://github.com/tencent-connect/botpy/blob/master/examples/demo_group_reply_file.py)
- [腾讯：群聊撤回接口](https://bot.q.qq.com/wiki/develop/api-v2/autogen/api/v2_groups_group_openid_messages_message_id.delete.html)
- [AstrBot：Webhook 全量群消息订阅与群主授权步骤](https://docs.astrbot.app/en/platform/qqofficial/webhook.html)
- [OneBot V11：消息段](https://github.com/botuniverse/onebot-11/blob/master/message/segment.md) / [NapCat：消息段](https://napneko.github.io/onebot/segment)

## 可复查的测试入口

- `tests/integration/test_qqbot_loop.py`：签名回放、普通群不自作 @、去重与被动配额。
- `tests/unit/test_qqbot_rich_media.py`：单聊/群聊、同目的上传与发送、失败或不确定回执，发送前的权限检查。
- `tests/unit/test_qqbot_{inbound_media_parts,media_download}.py`：声明类型、受限媒体下载。
- `tests/unit/test_onebot_{typed_images,voice_outbound,send_degradation}.py`：结构化图片、语音、装饰失败后的同附件重试。
