# 实时通话协议 ling.call.v1

一次试听或通话独占一条媒体 WebSocket。Web 和设备使用同一套音频、播放和打断协议。设备继续保留原通用接入连接，媒体连接不接管它的身份或普通指令。

- [配置与交谈流程](../../docs/VOICE-CALLS.md) · [请求和帧类型](../../src/ling/contracts/voice_calls.py) · [HTTP 路由](../../src/ling/api/routes/voice_calls.py)
- [可执行样例](vectors.json) 里的 `c` 是客户端帧，`s` 是服务端帧。`audio` 合并连续 PCM 包，`test` 只在测试中注入。ID、声线和台词均为示例。

## 1. 选人、授权和邀请

Web 沿用所有者登录态、来源校验和写请求保护。设备沿用该通用接入实例的访问凭据及当前连接的 `X-Ling-Link`，HTTP 和媒体握手都要携带。设备不能自行指定私聊、收件人、音色 ID 或处理服务。

| 请求 | 作用 |
| --- | --- |
| `GET /v1/settings/speech/call-voices` | 列出本地版本、固定系统声线、ASR/TTS 模型名。克隆与设计音色的上游 ID 只在添加时提交 |
| `POST /v1/settings/speech/call-voices` | 提交 `provider_id`、`alias`、`source_kind`（`clone`、`design`、`system`）、`voice_id` 和已核实的 `authorized: true` |
| `POST /v1/settings/speech/call-voices/{version}/preview` | 提交 `request_id` 和 `sample`（`warm`、`quiet`、`long`），返回一次试听邀请。完整播放后才可经原设置发布流程保存 `dialogue.call_voices[persona_id] = version` |
| `DELETE /v1/settings/speech/call-voices/{version}` | 停用本地版本、清除加密的上游 ID、终止使用它的会话。上游资产独立管理 |
| `GET /v1/universal/instances/{key}/call-grant?source={window_id}` | 所有者预览此私聊与当前在线资源，读取 `profile`、`revision`、`snapshot` 和已有授权 |
| `PUT /v1/universal/instances/{key}/call-grant` | 原样带回 `revision`、`snapshot`。开启时带 `enabled: true`、`source`、`resource`、`captions`。撤销时带 `enabled: false` |
| `GET /v1/sessions/{window_id}/voice-calls` 或 `GET /v1/universal/{key}/voice-calls` | 分别从 Web 或设备查拨号信息。核对 `available`、`reason`、`recipient_label`、`voice_alias`、`destinations`、`retention`、`mic_allowed` 和 `captions_allowed` |
| 对上一个 GET 的同一路径发 `POST` | 用户确认后以刚读到的 `profile_ref` 申请邀请。每个私聊同时只容纳一份未过期邀请或一通电话 |

```json
{"protocol":"ling.call.v1","request_id":"dial-1","profile_ref":"profile-demo","input":"pcm","captions":true}
```

`input` 可取 `pcm` 或 `text`。两种模式都可键入。`text` 不允许本次通话中途打开麦克风。字幕单独授权，默认关闭。成功返回 `call_id`、`media_path`、一次性 `ticket`、`purpose` 和 `expires_at`。同一身份和请求号在未绑定且未过期时重发相同请求，只轮换票据。已使用的请求不能复活。收到 `stale_binding` 时重新展示数据去向和对象，让用户重新确认。

## 2. 握手与存活

连接同一服务的 `/v1/voice-calls/media`，对外使用 WSS。禁止查询参数。请勿把票据放入 URL、访问日志、崩溃上报或持久存储。邀请有效期为 60 秒。下面是一通开启字幕的 Web 语音电话，省略了等待和可能插入的续期。

```mermaid
sequenceDiagram
    participant C as 当前终端
    participant S as Ling
    participant R as 角色
    C->>S: bind(call_id, ticket)
    S-->>C: bound(protocol, purpose, capture, captions, 采样率, ttl_ms, mic_window)
    C->>S: ready(capture, playback, resources)
    S->>R: 在当前私聊判断是否接听
    alt 接听
        S-->>C: connected(mic_id)
        C->>S: 麦克风 PCM
        S-->>C: mic.ack(mic_id, received_until)
    else 暂不接听或许可失效
        S-->>C: ended(reason)
    end
```

1. 第一个控制帧是 `bind`。核对 `bound` 中 `protocol`、`purpose`、`capture`、`captions`、`up_hz` 和 `down_hz` 与申请一致。`bind` 和 `ready` 各自等待上限为 10 秒。入站控制帧是 UTF-8 JSON 对象，最多 32 KiB，不允许额外字段。
2. `ready.playback` 必须为真，`capture` 与许可一致，`resources` 的每项有 `resource`、`revision`、`attachment`。本版伴夏传当前挂载的一项，无动作资源时可传空数组。Web 和试听传空数组。试听只播放固定文案，不接收用户输入，不建聊天轮次。
3. 只有 `connected` 或随后 `mic.state` 给出非空的当前 `mic_id` 才能传音。`mic_id: null` 表示不采集。识别不可用时，正式通话仍可打字。
4. 从 `bound.ttl_ms` 开始按本机单调时钟倒计时，当前为 30 秒。每收到通过授权复核后的 `grant`，以其 `ttl_ms` 重新计时。`grant_until` 是服务端时间。续期缺失、断网、页面离开或设备失效时停止采集、播放和待执行动作。重拨要新邀请。

## 3. 二进制音频

每条二进制消息一包，前 16 字节按网络字节序编码。之后为单声道有符号 PCM16 小端。无 WAV 头。两方向各自从 0 开始计数，位置单位是采样点，区间左闭右开。

| 偏移 | 类型 | 含义 |
| --- | --- | --- |
| 0 | uint32 BE | 上行 `mic_id` 或下行 `output_id`，非零 |
| 4 | uint32 BE | `seq`，同一流逐包递增 |
| 8 | uint64 BE | `start_sample`，与上一包的末位置相同。上限 `2^53−1` |
| 16 | int16 LE 数组 | 上行 16 kHz，通常每 20 ms 发 320 点。下行 24 kHz，每包最多 480 点，句尾可为短包 |

- 已收过的包不重复处理。上行缺包、位置跳变或队列堆积会关麦。下行断档必须停播并报告失败，不能靠补零确认台词。
- `mic.ack.received_until` 每跨过约 200 ms 更新，仅表示服务端收包。未确认上行不得超过 `bound.mic_window`（当前 16,000 点）。超限时就地关麦，恢复后以新的 `mic_id` 重新起算。
- 服务端最多领先已回报播放位置 9,600 个采样点。客户端应定期报告已消耗的源采样点，重采样后仍换算回 24 kHz。仅入队的音频不能计入进度。

## 4. 一次说话、一次打断

`listen.start` 开始一个听取区间。启用字幕时以 `listen_id + utterance_id` 归并 `transcript`，大于当前 `revision` 才能更新，`final` 后不再覆写。一个区间可以有多个已识别短句。`listen.end` 关闭区间。键盘输入用 `input.text(event_id, text)`，最多 4,000 字符。相同 `event_id` 重发仅接受完全相同的内容。

| 服务端事件 | 客户端处理 |
| --- | --- |
| `output.open` | 创建唯一 `output_id`。`kind` 为 `reply`、`listener`、`initiative` 或 `preview`。此时可手动打断，即便尚无音频 |
| `input.accepted` | 已接收正式输入，以 `input_id` 对应回复。`source=asr` 带 `listen_id`，`source=text` 带 `event_id`。听者应声和主动开口没有虚构的用户输入 |
| `output.part` | 新句段的 `part_id` 与 `start_sample`。字幕获准时才有 `text`。与播放进度对齐显示 |
| 二进制包及 `output.boundary` | 服务端按段发音频，随后标明 `end_sample`。客户端持续回报 `playback(output_id, played_until, state=playing)` |
| `output.end` | `total_samples` 宣告音频发送完毕。实际播到末端再报 `state=done`。设备失败报 `state=failed`。无声动作可以是零点输出 |
| `settled` | `state` 可能为 `completed`、`interrupted`、`failed`、`unknown`、`silent`。`confirmed_until` 只覆盖有边界且完整播过的句段 |

假设第一句结束在 9,600 点，用户在 12,000 点插话。终端先暂停本地播放，发 `hold(event_id, output_id, played_until=12000)`。音频留在本机等待决定。

- 若对方只是附和，`resume` 必须与本次 `hold_id` 和输出匹配。原地继续播放，无需重新合成。
- 若用户在纠正，服务端停止生成并发 `cancel`。终端清空余音，发 `interrupt(event_id, output_id, played_until, reason)`。用户主动点打断时直接执行这一步。结算仅包含第一句。
- `played_until` 不可倒退、超过已发送位置或在暂停中继续前进。旧输出回执不能推进新输出。失联时仅恢复已持久化、来源和受众仍有效的完整句段，不重播也不重跑工具。
- 静音先本机停采再发 `mute(event_id, muted=true)`。复开需新的 `mic.state`。挂断本机立即生效，`hangup` 带 `event_id`，可以同时带当前 `output_id` 和 `played_until`。`ended` 表明服务端收尾，不能等待它才关麦。

## 5. 伴夏动作与故障

设备只执行匹配当前资源、版本、挂载实例且已授权的 `cue`。`anchor` 可为正在听取的 `listen_id`、`opportunity.open` 到 `opportunity.end` 之间的 `opportunity_id`，或者 `output_id` 上的 `[at_sample, until_sample)` 起动窗口。后一种目前为相应语句开始后的 250 ms。错过时报告过期。`cue.cancel` 只取消匹配的动作。

`cue.receipt` 同时绑定 `cue_id` 和 `operation_id`。`accepted` 表示收到或排队。动作 `started` 要有 `playback_started`，`completed` 要有 `playback_completed`。表情生效以 `completed + expression_applied` 为准。取消、拒绝、过期、失败和结果未知分别报告。通话音频的播放进度不证明动画已执行。

`error` 带 `scope`、`code` 和 `retryable`。区分输入、输出、动作和整通电话。遇到 `scope=output`、`code=private_chat_required` 时，当前指令未执行。服务端发送对应的 `settled(state=failed)`，不会发送 `input.accepted`。终端提示改用网页私聊，保留通话和当前麦克风状态。下一次输入被接受后清除该提示。

不要在失败后自动重新拨号、换声线、补发录音或重复执行指令。可回放 [七条交互样例](vectors.json) 检查进度与打断，再使用 [真实媒体回环测试](../../tests/integration/test_voice_call_console.py) 核对服务端和 Web 客户端的联动。
