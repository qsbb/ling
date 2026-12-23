# Ling 通用接入器 v1

同一个角色可以在面前点头，口头答一句「我把地址发给你」，向手机私发「西门」。动作端只收到动作参数。消息、台词、动作各有一条执行记录。角色可以只选其中几项，也可以保持安静。

## 先跑通一个设备

1. 将数据库升级至包含 `0170_universal` 的版本。启动 API 和网页，建立一个本人的私聊窗口。若要由模型选工具或独立表达，请为对话开启工具并配置支持工具调用的模型。只有正文同步可以独立于模型工具调用工作。
2. 在「渠道与设备 → 接入 → 通用接入器」填连接名，设备标识填 `demo`，选「反向 WebSocket」，勾选启用后保存。复制设备地址。初始无任何授权。
3. 将 [universal.py](../connectors/sdk/universal.py) 与 [universal_demo.py](../connectors/sdk/universal_demo.py) 放进同一目录。用 Python 3.11 或更高版本，在独立环境运行以下命令。示例中的地址换成面板给出的地址。若设置了令牌，通过运行环境变量 `LING_DEVICE_TOKEN` 传给示例。

```sh
python -m pip install 'websockets>=15,<18' 'httpx>=0.27,<1' 'jsonschema>=4.20,<5' 'uvicorn>=0.35,<1'
python universal_demo.py reverse_ws --url ws://127.0.0.1:8080/v1/universal/INSTANCE/ws --journal demo.json
```

4. 面板显示在线后选择来源窗口。将 `mic` 设为长期允许，`screen` 选择同步回复正文，`face` 选独立指定或由前端编排，分别保存。按需给 `voice`、`places` 和 `sms` 授权。若只要一台设备接管全部交互，将所有需要的能力分配给这台设备即可。
5. 等面板显示设备在线、目录就绪并完成授权后，在示例终端输入「查一下公园地址，点头告诉我你听到了，把地址单独发到手机」。模型自主选择操作。示例用固定数据查询，模拟播音、形象和收件箱。终端的输出只证明本地处理。真实平台发送、读到、听到分别需要对应证据。

终端指令有 `/remove`、`/add`（撤销、恢复形象声明）、`/stop`（中断呈现）、`/records`（回执）。HTTP 服务示例只响应调用。断开再启用时保持相同设备标识和资源标识。演示日志包含本地结果，请保存在受保护目录，每个进程使用独立文件。

## 四端组合

建立四条连接，为它们选择同一个本人窗口，各授权相应能力。下表假定 Ling 和示例运行在同一主机。容器内的回环地址指向容器自身，跨机器请使用受信地址、TLS 和令牌。

| 设备标识 | 面板方式及地址 | 用途 |
|---|---|---|
| scene | 反向 WebSocket，复制面板地址 | mic 定稿、voice 独立台词、screen 可选同步 |
| face | 正向 WebSocket，`ws://127.0.0.1:8765` | face 动作 |
| directory | HTTP 服务，`http://127.0.0.1:8766/` | places 查询 |
| phone | HTTP 领取，复制面板地址 | sms 私信 |

```sh
python universal_demo.py reverse_ws --device scene --role scene --url ws://127.0.0.1:8080/v1/universal/SCENE/ws --delay 4
python universal_demo.py forward_ws --device face --role face --port 8765
python universal_demo.py http --device directory --role directory --port 8766
python universal_demo.py poll --device phone --role phone --url http://127.0.0.1:8080/v1/universal/PHONE/frames --journal phone.json
```

- 将手机改成每次确认。模型提交私信时，面板先显示准确正文。允许这一次之后手机才会收到。拒绝不回滚已经完成的点头。关闭手机授权再批准旧操作必须失败。
- 给手机命令加 `--drop-first`，模拟本地完成但回执丢失。看到模拟提示后结束进程，保留日志，去掉此参数重新运行。Ling 查询原操作，手机不重复输出私信。删除演示日志再启动只能得到未知结果。不可拿真实写操作做丢包演习。
- 原 QQ、直播和电脑配对仍用各自的配置。要向本人的 QQ 发独立文字，在 QQ 窗口授权中选同一个网页私聊为来源，再选已验证的本人私聊为目标，可设每次确认或允许自主发送。换绑后重新授权。QQ 官方机器人仍受平台回复窗口和次数限制。私聊发文字的许可不包含跨窗口自主撤回。也可将已绑定 QQ 窗口作为通用呈现端的来源。电脑配对沿用专用设备授权，通用声明无法开启原生电脑操作。直播只接受当前场次的公开动作、显示和朗读。

## 协议边界

这是 Ling 独立协议，版本字符串 `"1"`。它借鉴工具目录的 JSON Schema 表达，不能直接代替 MCP、OneBot 或其他客户端协议。传输层只需提供有界收发、握手、断开通知。服务侧按设备登记，每条登记绑定一个设备和一个当前资源，允许一台客户端提供多种能力。多条登记通过同一个来源组合。一个登记同时只有一个有效连接代次。需要多条独立连接时分别登记。

UTF-8 JSON 对象，每帧最多 256 KiB。WS 每个文本消息一帧。HTTP 使用 POST 和 `application/json`，响应同样是一帧。标识符为 1 至 96 个字符，可用 ASCII 字母、数字及 `_.:-`。不认识的协议版本不得降级执行，未协商的字段不要发送。实现应忽略无业务作用的已知确认帧，遇未知操作停止执行。

### 连接、身份和刷新

| 方式 | 首次交换和后续调用 |
|---|---|
| reverse_ws | 客户端连接 `/v1/universal/{id}/ws`，客户端先发 hello，Ling 回 welcome，随后主动发 catalog.list |
| forward_ws | Ling 连接登记的 ws 或 wss 地址。握手成功后依然由设备先发 hello，后续与反向一致 |
| http | Ling 向登记的完整 URL 发送 `{"type":"hello","version":"1"}`，设备回带 device 的 hello。之后 Ling 将租约放在 X-Ling-Link 头，每次 POST 一个请求。catalog.list 另含 generation，设备返回 catalog.result。invoke、status、cancel 回对应回执。空闲约 20 秒刷新目录 |
| poll | 设备 POST `/v1/universal/{id}/frames` 发 hello，获取 welcome。后续每帧带 X-Ling-Link。发送 `{"type":"claim"}` 领取 catalog.list、invoke、status、cancel 或 idle。空闲仍需定期领取或 ping |

```json
{"type":"hello","version":"1","device":"face"}
```
```json
{"type":"welcome","version":"1","generation":7,"lease":"opaque-example"}
```

- 附加令牌和来源 IP 默认空。配置了令牌时使用 `Authorization: Bearer <token>`。连入的 WS 也可在 hello 的 token 字段提交。HTTP 领取后续每次都带 Authorization。正向和 HTTP 服务端要自行核验 Ling 带来的凭据。来源 IP 限制只用于设备连入，多个地址用半角逗号分隔。配置的校验同时生效。无令牌仅适合受信直连，浏览器来源、转发头和公网来源不能靠局域网豁免。不要把密钥放进 URL。设备标识和资源名称本身不能证明身份。
- 租约有效期 45 秒，连接活动续期。领取端建议每 10 秒以内保持活动。WS 初次 hello 限时 10 秒。协议 ping 返回 pong。重连后旧租约失效，重新发现才能派发。HTTP 服务若先回 accepted，需要自行向上述 frames 入口附租约和必要凭据上报后续进度。服务调用单次读取超时为 8 秒，长任务宜先回受理。设备主动输入也可使用这个入口。
- 对端无需网页登录。所有管理操作必须使用所有者网页会话和现有写入来源校验。不要向设备下发管理凭据、会话历史或完整角色上下文。

### 反查目录

```json
{"type":"catalog.list","request_id":"7"}
```
```json
{
  "type": "catalog.result", "request_id": "7", "revision": "r1", "resource": "desk",
  "capabilities": [
    {"id":"mic","kind":"input"},
    {"id":"face","kind":"action","modes":["exact","intent"],"supports":["cancel","status"],
     "inputSchema":{"properties":{"motion":{"enum":["点头","微笑"]}},"required":["motion"]},
     "intentSchema":{"properties":{"mood":{"enum":["赞同","开心"]}},"required":["mood"]}},
    {"id":"places","kind":"tool","description":"按地名查地址",
     "inputSchema":{"properties":{"place":{"type":"string"}},"required":["place"]},
     "outputSchema":{"properties":{"address":{"type":"string"}},"required":["address"]}},
    {"id":"voice","kind":"speech","supports":["status","cancel"]},
    {"id":"screen","kind":"display"},
    {"id":"sms","kind":"message","supports":["status"]}
  ]
}
```

设备以完整清单替换旧清单。最多 128 项，id 唯一，description 最多 300 字符。有变化时更新 revision。WS 或领取端可发 `{"type":"catalog.changed"}`，接到 catalog.list 后交新目录。Ling 返回 `{"type":"catalog.accepted","revision":"r1"}`。同一资源同一版本不能覆盖定义。删除能力、更换资源、改变参数或语义会使受影响的授权失效，重新添加后须重新核对。设备离线时缓存只供管理查看。resource 要唯一标识真正的执行对象，例如某个形象、音箱或接收账号，不能让模型填写收件地址。

| kind | 参数和约束 |
|---|---|
| input | 定稿或打断。一个定稿源只绑定一个本人网页窗口，一个窗口只选一个定稿源 |
| speech、display、message | 自动采用仅含 text 的对象，1 到 8000 字符。只给 speech 和 display 提供管理端 mirror，设备收到的仍是 exact |
| action | exact 使用 inputSchema，intent 使用 intentSchema。只有声明了对应 modes 才能选。动作字段须用枚举、布尔或数值，不接受自由正文 |
| tool | inputSchema 定义查询入参，成功返回对象 result，可给 outputSchema。普通对话只从本条输入提取查询参数。结果作为外部数据回到模型 |

Schema 采用 JSON Schema 2020-12 的受限对象形式，顶层禁用额外属性，省略 properties 视为空。禁止外部引用、动态引用和正则匹配。每个 Schema 序列化后最多 12000 字符，深度不超过 10。声明 modes 默认只有 exact，supports 默认为空。只承诺真实实现的查询与取消能力。

### 受限语音引用

speech 可以在 supports 中声明 audio。当授权方式为 mirror、该轮已经提交、镜像正文与原消息匹配，且这条角色消息已生成语音时，invoke 才附带 audio_ref。语音可能使用同一条消息单独编写的口语稿，内容不一定与屏幕文字逐字相同。其值为本次 operation_id，不包含媒体库地址或文件名。设备向预配置的 Ling 服务 GET `/v1/universal/{id}/audio/{audio_ref}`，附带 X-Ling-Link 和配置的 Bearer 令牌。SDK 可调用 `mime, data = await client.audio(base_url, endpoint, frame)`。只有本执行端在 sent、accepted 或 started 状态和有效期内可读。撤权、取消、重连、过期、终态或源消息撤回后拒绝。没有引用时可以按获准的正文在本地合成，不能自行检索其他媒体。获取音频不作为已播放的证据。

### 输入和执行

```json
{"type":"input.final","capability":"mic","event_id":"utterance.38","text":"查公园地址"}
```
```json
{"type":"interrupt","capability":"mic","event_id":"break.39"}
```

只提交非空转写定稿。重试保留事件号，设备与事件号共同去重。同样文字的新发言使用新编号。返回 input.accepted 带 event_id 和 turn_id，拒绝为 input.rejected。打断返回 interrupt.accepted。可附 turn_id 指定要中断的轮次，省略时仅涉及首次接收时同一窗口已有的呈现和生成中的轮次。重发原事件不会打断新轮，不撤回私信。设备应先本地停播。输入授权允许代表本人发言，请勿授予公共麦克风。设备输入不接受斜杠命令和定向遗忘操作。

```json
{"type":"invoke","operation_id":"uc_example","generation":7,"capability":"face","revision":"r1","resource":"desk","mode":"intent","args":{"mood":"赞同"},"remaining_ms":12300}
```

执行前检查 resource、revision、能力、模式、参数、剩余时间和原操作记录。有记录只返回原结果。音箱或屏幕只接收获准文字，动作端只接收参数。用户没有要求同步时，各端独立表达。在普通对话中，若工具定义带有 _part，角色可以用 1 至 8 区分同一轮的不同段落，默认 1。分段号只在系统内用于去重。动作可以立即执行，或在模型先选择朗读后依赖其实际开始或完成。时机由 Ling 等待证据后派发，跨端不保证帧级同步。等待开始时若已结束就跳过。动作、朗读和显示自入队有效 15 秒，其他任务 300 秒。正文独立派发等待生成轮次提交。工具在同轮至多等待 10 秒，超时不等于失败。

```json
{"type":"progress","operation_id":"uc_example","generation":7,"sequence":1,"state":"started","evidence":{"position_ms":0}}
```
```json
{"type":"receipt","operation_id":"uc_example","generation":7,"sequence":2,"state":"completed","evidence":{"actual":"点头"}}
```
```json
{"type":"result","operation_id":"uc_query","generation":7,"sequence":1,"state":"completed","result":{"address":"西门"}}
```

sequence 在原操作内严格增加，取正整数且小于 2³¹。HTTP 上报返回 recorded、state 和 applied。WS 的回执不再逐条应答。evidence 是可选对象，序列化后最多 4096 字符，保留实际动作或播放进度，避免附带原始正文。工具完成必须附 result。动作意图完成时请回报真正执行的动作。其他帧不得附 result。

| 状态 | 说明 |
|---|---|
| confirm、queued、sent | Ling 内部记录，分别表示待确认、已排队、已交给传输层 |
| accepted、started | 对端已经受理、实际开始，可多次报告播放位置 |
| completed、failed、rejected、cancelled | 对端证实结果，后续重复或晚到回执不能覆盖。合成音频不能证明已播放，发出消息也不能证明对方已读 |
| cancelling、expired | Ling 请求取消中或派发前已过期 |
| unknown | 结果无法确定，禁止自动改道或重复执行。仅补充原操作的可靠证据 |

```json
{"type":"cancel","operation_id":"uc_example","generation":7}
```
```json
{"type":"status","operation_id":"uc_example","generation":8,"original_generation":7}
```
```json
{"type":"receipt","operation_id":"uc_example","generation":8,"original_generation":7,"sequence":3,"state":"completed","evidence":{"actual":"点头"}}
```

cancel 只请求中止，仍须明确回执。断线后排队项取消，已发项保留未知。支持 status 且仍绑定原资源时可以查询，按原操作和新连接代次回答。执行历史丢失或上一次只写了受理记录时返回 unknown，绝不重新执行。连接中断发生在设备产生副作用和记录结果之间时，系统无法保证端到端恰好一次。

## 更新和回退

上线前备份数据库及加密配置，先应用迁移，再更新 API、执行后台任务的进程和网页。未创建连接的系统不会自动登记设备。升级后先核对原渠道、会话历史与待确认操作，再逐台启用。首次联调建议使用示例收件箱。

需要回退时先停用通用连接，记录已发和结果未知的操作，确认预设连接可独立工作，再切回兼容版本。保留新表有助于之后核对结果。执行 0170 的数据库降级会删除三张通用接入表，包含授权、目录和历史记录。恢复连接时重新发现，按原操作核对结果，禁止将历史写操作当新请求回放。

## 管理接口与排错

所有路径相对于 `/v1/universal/instances`。写入 JSON 使用网页现有 Content-Type 和来源校验。

| 方法和路径 | 内容 |
|---|---|
| GET 根路径 | instances、sources、rules、calls。token_set 仅表示是否已保存令牌。snapshot 是本次观察的目录凭据 |
| POST 根路径 | name、device、transport 必填，url 仅连出时必填，ips、token 可省，enabled 默认 false |
| PUT /{id} | 完整配置加 version，token 省略或 null 保留，空字符串清除。切换地址或设备时显式处理令牌 |
| DELETE /{id}?version=N | 停用、删除配置并清除凭据 |
| POST /{id}/refresh | 暂停派发并重新反查目录 |
| PUT /{id}/grant | source、capability、policy、mode、version、revision、snapshot。新增授权 version 为 0，更新填原授权版本。关闭时允许离线撤销 |
| POST /{id}/calls/{operation_id} | `{"allow":true}` 仅批准该待确认项，false 拒绝或请求取消 |

policy 可选 off、confirm、allow，具备受众约束的本人私聊还可为独立动作、显示、朗读和消息选择 allow_activity，允许关联后台活动使用。input 仅允许关闭或长期授权。mode 可选 exact、intent、mirror。多个设备可订阅不同目标，重复的执行目标需先撤销旧授权。所有授权都受紧急停止、来源、平台能力和配置变化约束。目录本身不授予权限。

- HTTP 403 优先检查设备标识、来源、凭据、租约和角色授权。422 检查版本冲突、未支持的字段、目录与参数。WS 1008 时核对同类条件后重新握手。已提交的写入先回读操作状态。
- 设备在线却没有操作时，确认已选择来源、目录已就绪、会话未暂停外部工具、模型具备工具调用能力。模型可以选择不调用。后台活动还需单独许可和有效的来源。确认时长超过有效期须重新决策。
- 参考客户端的异步处理器签名为 `async handler(frame, progress)`。用 `await progress(position_ms=...)` 报告开始或进度，返回工具结果或实际执行证据。用 `register(spec, handler)` 发布，`remove(id)` 撤下。输入用 `await client.event("mic", text, event_id)`。对不可安全取消的硬件操作请自行核对真实结果，不能把取消协程等同于设备停机。
- 首版通过转写和文字指令支持客户端本地播音，不传原始音视频或任意文件，未提供实时音轨同步。每条连接独立登记，设备间同步取决于各自回执。真实设备在上线前需单独验证身份、播放进度、断线恢复和实际效果。
