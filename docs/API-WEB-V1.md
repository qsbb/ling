# Web API v1（W0 冻结）

浏览器只调这些受权 API。常规 JSON 响应使用 `Content-Type: application/json`。SSE 和 WebSocket 采用各自的流式协议。
错误统一为 `ErrorResponse`：

```json
{ "schema_version": "v1",
  "error": { "code": "provider_timeout", "message": "模型响应超时", "retriable": true,
             "detail": null, "trace_id": "tr_..." } }
```

错误码集合见 `src/ling/contracts/v1.py`。HTTP 状态码：400/422 请求问题、401 未登录、
403 越权、404 不存在、405 不支持该方法、409 冲突、429 限速、500 内部、503 供应商不可用。
框架参数校验返回 `422 invalid_request`，`error.field` 与 `error.detail` 标明首个出错的字段；
无法识别字段时只报告请求位置，不回显输入或解析器原文。端点明确提供的固定操作提示仍保留。
平台回调用于验签或确认收件的响应仍遵循各自协议。

## 1. 认证

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/v1/auth/login` | `{username, password}` → `{user, config_revision, test_mode}`，并下发 HttpOnly cookie |
| POST | `/v1/auth/logout` | 撤销当前会话 cookie |
| GET | `/v1/auth/me` | 当前用户；未登录 401 |

`user` 形状：`{id, username, role, subject_id, display_name}`。

会话、记忆和个人偏好仍按登录身份与数据归属授权。修改全局设置、接入器、人格、
对话策略、身份绑定、触发安装或手动检查更新、手动告警和直接调用管理工具均要求 `owner`。
这些操作以 Cookie 认证时必须带与请求 URL 同源的 `Origin`；只用 Bearer 认证时不检查
`Origin`。两者同时出现时仍优先使用会话 Cookie。管理请求携带的数据默认用
`application/json`；无请求体的管理操作不用为校验补一个空对象，音色上传保持 `multipart/form-data`。
运维摘要、实例级统计和提示词快照只对所有者开放；运行日志仍允许 `owner` 或 `admin` 查看。
这些是控制台 API 的要求，不改变各平台回调的配置和鉴权。

## 2. 会话（窗口）

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/v1/sessions` | `{sessions: SessionRecord[]}`，按登录权限列出可见会话，同群来源汇总后搜索、分页 |
| POST | `/v1/sessions` | `{title?}` → `SessionRecord` |
| GET | `/v1/sessions/{id}` | `SessionRecord` |
| PATCH | `/v1/sessions/{id}` | `{title?, archived?}` → `SessionRecord` |
| DELETE | `/v1/sessions/{id}` | 归档（软删除） |
| GET | `/v1/sessions/{id}/messages?limit=50&before_sequence=N` | `{messages: HistoryMessage[], active_turn: TurnView \| null, recalls: RecallMark[]}` |
| GET | `/v1/messages/{message_id}/prompt` | 「查看本次提示词」：这条回复当时真正发给模型的上下文（只读、owner 限定，见 §12） |
| POST | `/v1/sessions/{conversation_id}/messages/{message_id}/recall` | Owner 手动撤回她的发言（见 §3A.2） |
| GET | `/v1/sessions/{id}/recall-proposals` | 查询历史待确认提议（见 §3A.3） |
| POST | `/v1/sessions/{id}/recall-proposals/{pid}/confirm` | Owner 确认历史提议并尝试撤回 |
| POST | `/v1/sessions/{id}/recall-proposals/{pid}/decline` | 拒绝历史提议，返回 `204`，不请求平台 |
| GET / PUT | `/v1/sessions/{id}/onebot-deferred` | 所有者读取或更新 OneBot 私聊的晚回设置。请求和响应使用 `{"enabled": true}` 或 `{"enabled": false}`。默认关闭。开启时须有已确认的接入实例，否则返回 409。 |

OneBot 会话的 `avatar_url` 是已知对端的腾讯头像地址：私聊对应 QQ 号，群聊对应群号。
入站消息可带 `sender_avatar_url`，群聊依据当时的发信账号，不从昵称或后来的绑定推断。
无可靠账号、匿名或她自己的消息不提供该头像。浏览器可独立加载图片，失败时保留首字头像。

聊天历史中，本人提交的 Web 用户消息可带 `client_turn_id`。首帧前断线时，客户端可在同一会话用它核对尚未收到 `turn_id` 的发送。旧服务端可能省略该字段。文字相同不能证明是同一次发送。平台会话、他人消息和设备内部请求不返回请求号。

已加载一段历史的客户端轮询新消息时，可用 `after_sequence` 指定已知的最后序号，同时传 `recall_from_sequence` 指定页面上最早的序号。响应的 `recalls` 包含这个闭区间内的撤回标记，以及这些消息直接引用的同窗原件的撤回标记。每项带 `message_id`、`retracted_at` 和 `recalled_at`。合并时同步更新引文，旧页面的迟到响应不能清除已经看到的撤回标记。

`ChatMessage` 来自 `contracts/v1`。`TurnView`：

```json
{ "turn_id": "turn_...", "state": "streaming", "attempt": 1,
  "model_label": "fake/deterministic", "error_code": null, "retriable": false,
  "partial_text": "已经说出的半句" }
```

`partial_text` 是当前进程内存里已产出的文本，供刷新后继续显示；进程重启后为空
（那时轮次会被标记 `failed` 并允许重试）。

### 2.1 QQ 账号和群接入

操作顺序见[换接指南](QQ-ACCOUNT-SWITCH.md)。沿用控制台认证和写请求校验。本人验证、导入复核、群配置、换接和历史核对使用所有者权限。每次写入只针对预览所示对象，遇到 `409` 需刷新相关对象并重新核对。一次性指令、预览凭据和确认凭据不应写入日志或 URL。

| 操作 | 请求与关键字段 |
| --- | --- |
| 本人接入 | `GET /v1/onebot/private-identity` 返回当前登录的 `endpoints`、`accounts` 和待完成验证状态。读取不建聊天窗口 |
| 本人验证 | `POST /v1/onebot/instances/{instance_id}/private-claims` 传 `{account}`。生成响应单独返回 `command`。在这个路径下用 `GET /{claim_id}` 检查收件，`POST /{claim_id}/confirm` 确认，`DELETE /{claim_id}` 取消 |
| 解绑 | `GET /v1/onebot/private-identity/{account_id}/impact` 查看影响。向 `DELETE /v1/accounts/{account_id}` 传带双引号的 `If-Match`。通常使用影响预览的 `revision`。统计不可用且本人另行确认停止使用时，用本人接入返回的 `binding_revision`，仍检查当前绑定 |
| 私聊授权 | `GET /v1/consents/private-continuity?target={window_id}` 查看来源、批次和预览版本。在同一路径 `PUT` 提交 `{source, target, preview, enabled, batches, until?}`。来源和目标都是具体窗口，反向单独保存 |
| 旧档复核 | `GET /v1/onebot/private-identity/{account_id}/archive` 取批次、证明和目标。其下 `POST /preview` 提交 `{batch, proof, target}`，仅核准出处时目标为 `null`。`POST /confirm` 提交相同范围及 `preview`。`DELETE /{review_id}` 撤回该项复核 |

会话列表支持 `search`、`offset` 和 `limit`。群汇总行提供 `group_id`、`group_revision`、`group_paused` 和 `group_source_count`。群 ID、来源区间 ID 和原窗口 ID 分别使用。查询原消息、查看附件和手动发送仍使用实际窗口。

| 操作 | 请求与关键字段 |
| --- | --- |
| 群汇总 | `GET /v1/groups/{group_id}` 查来源和状态，`GET /v1/groups/{group_id}/messages` 支持 `before`、`limit`、`search`、`source`、`speaker`、`view`。按来源窗口和原消息 ID 打开原件 |
| 人物的群发言 | `GET /v1/accounts/subjects/{subject_id}/details?section=accounts` 的账号行在有可见记录时带 `group_records`（群 ID、群号、来源窗口 ID）。用该行的 `account_id` 作为群消息的 `speaker`，按原接入和原始发送账号筛选，切换筛选后从第一页开始 |
| 纠正与参与 | `PUT /v1/groups/{group_id}/sources/{source_id}` 提交 `{revision, excluded, start?, end?}`，序号属于原窗口。`PUT /v1/groups/{group_id}/participation` 提交 `{revision, primary, paused}`，普通入口 `primary` 为窗口 ID 或 `null` |
| 群遗忘 | `GET /v1/groups/{group_id}/forget` 先查范围，确认后在同一路径 `POST` 提交 `{revision, token, confirm_group}`。不得自动重试确认 |
| 附件预览 | 按附件提供的 `preview_url` 读取 `GET /v1/sessions/{session_id}/messages/{message_id}/attachments/{attachment_id}/preview`。用附件 ID 和 `preview_version` 区分来源变化。原件无权读取时不披露失败细节 |
| 交接 | `GET /v1/onebot/instances/{instance_id}/handover` 列出可核对的群。在这个路径下用 `POST /{group_id}/inspect` 传 `{target}`，然后 `PUT /{group_id}` 传 `{target, token, action}`。按当前可执行动作选择 `prepare`、`disconnect`、`activate`、`restore` 或 `release` |
| 历史核对 | 在相同换接路径下，`POST /{group_id}/history/preview` 传带时区的 `start` 和 `end`，可附 `candidates`。确认时携带相同范围和 `token`，操作为 `record` 或 `archive`。用 `GET /{group_id}/records` 查核对记录 |

## 3. 发送与流式回复

`POST /v1/sessions/{id}/turns`

请求：`{ "client_turn_id": "uuid", "text": "在吗" }`（`client_turn_id` 是幂等键；
相同 id 重复提交返回同一轮次，不重复扣费）

所有者在自己同人设的网页私聊里发送文字时，可附 `video_observation_id` 引用一批已确认的视频记录。引用只对这一轮生效。不能与语音、设备验收或遗忘指令合用。来源、授权或人设不再匹配时需重新选择。片段选择见第 5.3.1 节。

响应为 `text/event-stream`。以下列出常见事件，完成和失败为不同终态。自主撤回的无正文终态见 §3A.1。

```
event: turn.started
data: {"turn_id":"turn_...","user_message":{ChatMessage},"state":"streaming","decision":"pending","typing_chars_per_second":10}

event: delta
data: {"text":"嗯"}

event: turn.completed
data: {"turn_id":"turn_...","message":{ChatMessage},"state":"completed","decision":"reply","model_label":"..."}

event: turn.failed
data: {"turn_id":"turn_...","error":{"code":"provider_timeout","message":"...","retriable":true}}
```

从 0.3.0 起，`turn.started` 的 `decision` 除了 `reply` 和 `silence`，还可能为 `pending`。
这表示本次私聊由主对话模型同时决定是否开口和回复内容，轮次的 `state` 仍是 `streaming`。
客户端可以显示等待状态，收到 `delta` 后再逐段显示文字。

新生成和重试的 `turn.started` 带有该次人设快照的 `typing_chars_per_second`。
客户端依此控制可见文字的显示速度，不阻塞事件消费。需要核对后才能公开的回复
可能到终帧才有正文。幂等回放、历史消息和语音不重播打字效果。

- `turn.completed` 的 `decision="silence"` 表示选择沉默，无需创建空回复气泡。
- 若先收到 `turn.deferred`，请用其中的 `due_at` 显示延后安排。随后到达的 `turn.completed`
  即使带有 `decision="reply"`，也不代表已发出回复。

失败时**已产出的文本仍保留**（`message.state = "failed"`，`text` 为已交付部分），
前端不得把它当作完整回复。`turn.stopped` 同形状，`state = "stopped"`。

### 按尝试读回

`GET /v1/turns/{turn_id}/resume?attempt=2&since=0` 返回一次 `text/event-stream` 回放。
省略 `attempt` 则读取当前尝试。首次读回从 0 开始，后续使用同一尝试已接收的
最大 `sequence`。每帧的 `data` 是 JSON，包含 `turn_id` 和正整数 `attempt`。
旧版可省略尝试号，客户端保留未知值。不同轮次、不同尝试的帧不能互相补全。
OpenAPI 在 `text/event-stream` 的 `x-itemSchema.oneOf` 列出各事件，
每项的 `properties.data.contentSchema` 描述解码后的 JSON 字段。

| 事件 | 其他字段 | 含义 |
| --- | --- | --- |
| `turn.resumed` | `from`、`complete`、`state`、`retriable` | 读回时的状态。仅当 `complete=true` 且 `from=0` 时从头重建文本 |
| `delta` | `sequence`、`text` | 按序号去重追加 |
| `turn.snapshot` | `text`、`reason` | 片段已清理时用快照替换已有文本。无可用快照时保留进度 |
| `turn.deferred` | 记录中的延后计划，可含 `applied_seconds`、`requested_seconds`、`clamped` 和 `due_at` | 本轮选择延后，后续投递须另行确认 |
| `turn.finished` | `state`、`retriable`，可含 `decision` 和 `recall_result` | 本次尝试的终态为 `completed`、`failed` 或 `stopped` |

`complete` 只说明片段是否连续。未收齐终帧时保留进度，继续核对原尝试。
已保存的旧尝试可以读回，但不能直接重试。找不到该次尝试或无法核实时返回 409。
空正文不能证明角色选择沉默，需核对决定或消息记录。

### 停止与重试

`POST /v1/turns/{turn_id}/stop?attempt=2` 的响应示例如下。

```json
{"turn_id":"t","attempt":2,"state":"stopping","was_running":false}
```

`was_running` 只表示本进程是否通知到了运行中的任务。收到 `stopping` 时继续等待
终帧或读回。停止和提交可能同时发生，已确定的 `completed`、`failed`、`stopped`
会原样返回。重复停止时，没有运行中任务的 `stopping` 可以转为 `stopped`。
省略尝试号时目标为当前尝试。明确指定过期尝试会返回 409，不停止新尝试。

未登录返回 401，轮次不存在或不属于当前用户返回 404。请求被拒绝、断线、返回字段
缺失或状态无法识别时，不能仅凭停止请求宣布已停。核对完成后从消息接口读取已保存的回复。

`POST /v1/turns/{turn_id}/retry?attempt=2` 返回与发送相同的 SSE。只有当前尝试
`failed` 或 `stopped` 且允许重试时才可重试。成功轮次重试返回 409。
若协调器仍在收尾，服务端会有界等待（最多约 3 秒）后继续。

### 近期分段回执

所有者和管理员可通过 `GET /v1/logs/inbound` 核对近期入站消息。
`items[].current` 和 `items[].history[]` 使用相同的阶段结构，历史不含当前阶段。
当两项均有记录时，`parts_sent` 是渠道已确认的段数，`parts_total` 是正整数总段数。
例如 `1 / 2` 时，`send_failed` 表示已知发送失败，`delivery_unknown` 表示其余结果尚未确认。
`0 / 2` 表示尚无已确认的段。缺项、越界或相互矛盾时，不补零或推断全部成功。
整条回复有独立确认时可以只返回 `delivered` 而没有分段计数。渠道确认不能证明已读。
普通成员访问返回 403。按 OneBot 实例核对连接仅限所有者。

## 3A. 撤回她自己的发言

### 3A.1 对话中的自主撤回

普通对话首次生成时，有合格候选才为撤回发起独立的行为模型请求。决策预算为
2 秒，不含平台执行和语言生成。选择继续、超时或输出无效时走正常回复流程。
有效的撤回选择独占本轮，不再生成正文。回复中的旧撤回标记只做清理，不执行也不产生提议。

自主撤回的 SSE 终态示例（节选）如下。

```
event: turn.completed
data: {"turn_id":"turn_...","state":"completed","decision":"recall","message":null,"recall_proposals":[],"recall_result":{"state":"recalled","message_id":"msg_...","recalled_at":"2026-12-12T07:40:00Z","note":"已在本窗口撤回"}}
```

- `decision="recall"` 表示选择了动作。用 `recall_result.state` 判断执行结果。
  除下表的五种结果外，执行前复核不通过可返回 `rejected`，此时 `message_id`
  和 `recalled_at` 均为 `null`。即使没有撤成也不追加回复气泡。
- `message_id` 指本窗口的原消息。只有 `recalled` 可显示已撤回。
  纯 Web 只更新本地记录。外部渠道须核对原窗口、账号、接入实例和平台回执。
- 同一 `client_turn_id` 重放已完成轮次时，`turn.completed` 可带回原结果。
  `GET /v1/turns/{turn_id}/resume` 在 `turn.finished` 中返回对应尝试的结果。
  两者都不重新发起撤回。客户端不要再调用手动接口补做动作。

### 3A.2 Owner 手动撤回

`POST /v1/sessions/{conversation_id}/messages/{message_id}/recall`

仅限 Owner 操作本人窗口内 Ling 发出的消息。客户端传本地消息 ID。服务端从
发送回执定位平台目标，不接受客户端指定平台 ID 或跳过时间窗的参数。
此接口需要平台发送回执，纯 Web 的自主撤回另按 §3A.1 处理。

| 状态码 | 含义 |
| --- | --- |
| 200 `state=recalled` | 平台确认撤回 |
| 200 `state=uncertain` | 未取得可核实的结果，请求可能已生效 |
| 200 `state=not_found` | 找不到目标，不能证明已撤回 |
| 200 `state=expired` | 平台返回过期等拒绝结果 |
| 200 `state=unsupported` | 接入方式或目标不支持，可能未发请求 |
| 403 `not_owner` / `not_actor_message` | 非 Owner 或目标并非她的发言 |
| 404 `not_found` | 目标不在该会话中，或窗口不可见 |
| 409 `no_receipt` / `not_delivered` / `already_recalled` / `not_recallable_origin` | 缺少有效发送回执、已撤回或消息不可撤 |
| 422 `expired` | 超过本地预检的 120 秒时间窗 |
| 429 `rate_limited` | 同一进程内该窗口 60 秒内已放行 3 次 |

上述前置检查返回 4xx 时不请求平台。成功响应的 `RecallMessageOut` 示例如下。

```json
{ "schema_version": "v1", "message_id": "msg_...", "state": "recalled",
  "note": "撤回了", "recalled_at": "2026-11-09T07:40:00Z",
  "receipt_id": "rcpt_...", "attempts": 1, "reason_code": null }
```

界面显示 `note`，稳定码 `reason_code` 用于诊断，拒绝原因码可出现在错误体
`detail` 中。`receipt_id` 可为空，不能根据 HTTP 200 或 `attempts` 推断平台已收到请求。
遇到 `uncertain` 不自动重试。Owner 仍可显式重试，可能再次请求撤回同一目标。

`ChatMessage.retracted_at` 表示对方撤回，`recalled_at` 表示她已撤回，
`recall_state` 记录撤回状态。两个时间戳同时存在时，徽标以 `recalled_at` 为准。

### 3A.3 历史提议和手动工具

`GET /v1/tools` 中的 `message.recall` 仍需确认。工具条目示例如下。

```json
{ "tool_id": "message.recall", "version": "1.0.0",
  "risk": "irreversible", "requires_confirmation": true, "reversible": false,
  "timeout_seconds": 20.0,
  "description": "手动撤回她自己发出去的一条消息。此工具由用户确认后执行。只在她自己的发言、有真实送达回执、且在平台撤回时间窗内时可用" }
```

工具超时与自主撤回的决策预算相互独立。通用端点
`POST /v1/tools/message.recall/call` 按未确认调用，不能执行撤回。
顶层 `confirmed` 字段会被拒绝（422）。

旧版本已保存的提议仍可按窗口查询。新对话不再推送待确认项。
实时事件中的兼容字段 `recall_proposals` 为空数组，重放时可能省略。

```
GET /v1/sessions/{id}/recall-proposals
→ [{ "schema_version": "v1", "proposal_id": "recall_...",
     "message_id": "msg_...", "window_id": "win_...",
     "note": "她要撤回这条，确认吗？", "created_at": "..." }]
```

| 方法 | 路径 | 结果 |
| --- | --- | --- |
| POST | `.../recall-proposals/{pid}/confirm` | Owner 确认后尝试执行，返回 200 `RecallMessageOut`。已处理返回 409，非 Owner 返回 403，跨窗口返回 404 |
| POST | `.../recall-proposals/{pid}/decline` | 204，待确认项标为 `declined`，不请求平台 |

确认只作用于提议原先绑定的消息。工具拒绝时可能返回
`state="not_found"` 和 `reason_code="tool_refused"`，不能据此推断平台删除了消息。
详见[消息撤回](RECALL-TOOL.md)和[行为日志 §4A](BEHAVIOR-LOG-CONTRACT.md)。

## 3B. 视频后台取证作业（2026-11 新增，裁决 §3 第 1、2 步）

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/v1/sessions/{id}/media/{evidence_id}/read-jobs` | 安排一次**后台**视频读取 → `202` + `MediaReadJobOut` |
| GET | `/v1/sessions/{id}/media/read-jobs/{call_id}` | 查当前状态 |
| POST | `/v1/sessions/{id}/media/read-jobs/{call_id}/cancel` | 取消 |

### 3B.1 请求体（只有两个字段，都必填）

```json
{ "feedback_mode": "evidence_only", "request_key": "前端生成的唯一键" }
```

- `feedback_mode` **必填**且首期只接受 `evidence_only`。缺字段的报错会明说
  "必填"，因为真正的坑是"以为不写就等于 evidence_only"——将来放开主动补话时，
  那批老客户端会**静默**变成"会说话"。别的值 → 422，不静默降级。
- `request_key` 必填：后台作业要扛住"双击了两次 / 前端重试"。服务端不生成
  （每次新 id 就永远不幂等）。
- **多余字段 → 422**（`extra="forbid"`）。例如按旧文档传 `wait=true` 会被拒，
  而不是被无视。

### 3B.2 响应

```json
{ "schema_version": "v1", "call_id": "mread_...", "window_id": "win_...",
  "evidence_id": "ev_...", "state": "pending",
  "note": "已安排，尚未读到结果", "error_code": null, "result_ref": null,
  "requested_at": "...", "started_at": null, "completed_at": null,
  "deadline": "...", "cancel_requested_at": null, "feedback_mode": "evidence_only" }
```

**`note` 由服务端固定映射，前端直接显示，不要自己拼**：

| state | note |
| --- | --- |
| `pending` | 已安排，尚未读到结果 |
| `running` | 正在读这个视频，还没读到结果 |
| `succeeded` | 读完了，结果已存为这条视频的内容 |
| `failed` | 这次没读成（可以再试一次） |
| `timeout` | 读取超时，没读完（可以再试一次） |
| `unknown` | 不确定读到没有：读取过程被中断，结果没存下来 |
| `cancelled` | 已取消，没有读 |
| `expired` | 排太久了，已失效（可以再试一次） |
| `budget_denied` | 这次额度不够，没有读 |

三条纪律：**入队 ≠ 读到结果**（`pending` 不许出现"看到了"）；**`unknown` ≠
失败**（模型可能已经调用并收费，说成失败会诱导重复收费的重试）；文案只有一个
来源（服务端），前端拼文案会让两条路各说各话。

### 3B.3 拒绝

| 状态码 | 什么时候 |
| --- | --- |
| 403 | 没有 `media.inbound` 授权（报文给出"去哪儿授权"） |
| 404 | 会话不存在 / 证据不在这个会话 / 证据已过期 / 作业不属于这个窗口 |
| 422 | 证据不是视频（图片、语音走既有的自动描述）/ 缺字段 / 多余字段 / `feedback_mode` 不是 `evidence_only` |
| 409 | 同 `request_key` 但**参数不同**（`detail=request_key_conflict`）/ 同一证据已有在途作业（`detail=evidence_read_in_flight`） |

**每一条拒绝都是零副作用**：不建作业、不投 outbox。一条"排上了但永远排不上"
的 pending 行比报错更糟。

跨窗口一律按 404 处理（403 会变成"这个 id 存在吗"的探测口）。

### 3B.4 幂等与互斥

- `UNIQUE(actor_id, window_id, request_key)`：同一人同一窗口的同一键 → **同一个**
  `call_id`（重放 202）。别人/别的窗口拿到同一个键互不影响。
- 同键**不同参数** → 409，不悄悄返回旧作业（否则调用方以为新请求生效了）。
- 部分唯一索引 `(evidence_id, tool_version) WHERE state IN ('pending','running')`：
  同一视频同一工具版本**最多一个在途作业**；**终态之后允许再排**（想再读一遍 /
  上次失败重试）。不做成普通唯一约束，否则"重试"永远做不了。

### 3B.5 取消的两种语义

- `pending`（还没开始）→ 直接 `cancelled`。什么都没发生，不用等。
- `running` → **状态不变**，只置 `cancel_requested_at`。执行方看到标记后尽力停，
  真停下来才落 `cancelled`。直接写 `cancelled` 会让"还在跑、可能正在花钱"和
  "库里说取消了"同时成立，而晚到的结果还会被写进证据。
- 已是终态 → 200 + 当前状态，**不改任何东西**（终态不可再变，点两次不该报错）。

`cancel_requested_at` 非空**不等于**已取消。

### 3B.6 执行与恢复（第 3 步已落地）

作业由**专用媒体 worker**执行（topic `media.video.read`，并发固定 1）。普通
worker 用 `exclude_topics` 把它排除——现有 outbox 是串行 `await`，一条慢视频
会把撤回/摘要/日程全堵在后面。

**状态会真的推进了**：`pending → running → succeeded/failed/timeout/unknown/
cancelled/expired`。所以前端可以放心轮询 GET。

#### 崩溃后各自收敛到哪

| 死在哪 | 库里的样子 | 谁收 | 结果 |
| --- | --- | --- | --- |
| 入队后、认领前 | `pending`，事件租约到期 | outbox 租约回收 | 重新排队 |
| 认领后、模型前 | `running`，`model_started_at` 为空，租约过期 | 清理任务 | **退回 `pending` 重跑**（还没花钱） |
| 模型开始后 | `running`，`model_started_at` 非空，租约过期 | 清理任务 | `unknown`，**不自动再烧一次** |
| 结果提交后 | 终态 + `result_ref` | 事件重放 | 只读已有结果，**零模型调用** |

第三行与第二行的唯一判据是 `model_started_at`——它在调模型**之前**单独提交。
把它和结果放同一个事务，崩溃时一起回滚，"模型可能收过费"就查不到，重排后
第二次收费。

#### 重试语义（裁决 §3.3 的硬结论）

`outbox` 只对**异常**退避重排，`ToolRegistry` 的 `failed`/`timeout` 返回值
不会触发重试。所以：

- **业务终态由 handler 自己落库**；`failed`/`timeout` 正常确认 outbox `done`；
- **只有"模型调用前的取件类故障"抛异常**（下载抖动、路由未就绪）——那时还没
  花钱，重排安全。最多 5 次，退避上限 300 秒，到 dead 时业务作业同步终结为
  `failed`（`error_code=outbox_dead`），不留悬空行。

#### 取消

执行前与提交结果前各重检一次 `cancel_requested_at`。若取消发生在模型之后，
**晚到的内容不会成为可消费证据**（描述被 `mark_describe_failed` 逐出可读集合）。

#### 清理（零模型）

`media.read.cleanup` 每 60 秒跑一次，只读作业表、不调模型：排队超时→`expired`，
租约过期按上表分岔。`deadline` 可空，用 `requested_at + 15 分钟` 兜底。

### 3B.7 尚未实现（第 4 步）

**预算**：不检查、不预留 `behavior_model_calls`，也不记录 `actual_tokens`。
所以 `budget_denied` 目前只有定义、没有写入方；媒体并发固定为 1 就是在没有
持久账本时唯一可靠的额度上限。读侧再开放（哪条结果能进上下文）也在第 4 步。

## 3C. 实时语音通话

所有者通过 `/v1/sessions/{window_id}/voice-calls` 查询拨号信息并申请邀请，通过 `/v1/settings/speech/call-voices` 管理声线。已授权设备使用 `/v1/universal/{key}/voice-calls`，媒体统一走 `/v1/voice-calls/media`。邀请在首个控制帧中绑定，票据不能放在 URL。详见 [ling.call.v1 握手、音频和播放确认](../contracts/voice-calls/README.md)。

## 4. 模型设置

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/v1/settings/config` | `{revision, test_mode, log_access_denials, request_policy, providers[], profiles[], model_routing, speech_endpoints[], slots[], profile_resolutions[], revisions[]}` |
| PUT | `/v1/settings/models` | `{expected_revision, request_policy?, providers?, profiles?, model_routing?, test_mode?, log_access_denials?}` → `{published_revision}`。所有者保存并发布模型分配，修订冲突返回 409 |
| PUT | `/v1/settings/draft` | `{request_policy?, providers?, profiles?, slots?, test_mode?, log_access_denials?}` → 新草稿修订 `{revision, validation_errors}` |
| POST | `/v1/settings/publish` | `{revision}` → `{published_revision}`（校验失败 422 + 错误列表） |
| POST | `/v1/settings/rollback` | `{to_revision}` → `{published_revision}` |
| GET | `/v1/settings/health` | `{revision, test_mode, profiles, health}`；`health` 键为 `provider_id/model_id`，**不含**上游错误原文（必鉴权） |
| PUT | `/v1/settings/providers/{provider_id}/secret` | `{secret}` → `{last4, fingerprint}`（永不回显原文） |
| DELETE | `/v1/settings/providers/{provider_id}/secret` | 删除凭据 |
| POST | `/v1/settings/providers/{provider_id}/probe` | `{ok, detail, latency_ms, models[], checked_at}`（只读，不写修订） |
| GET | `/v1/settings/usage` | `{day, shared_daily_limit, total_tokens, total_estimated, usage, limits, profile_usage}`。按实例时区的日历日统计，详见下文 |
| GET | `/v1/settings/connectors` | `{schema_version: "v2", as_of, can_edit, connectors: [{id, label, configured, enabled, status, status_reason, status_message, guidance, editable, storage, generation, activation, fields[], runtime}], access: {id, generation, activation, editable, fields[]}}`；接入器诊断 **+ 可配置字段**；`fields[].kind=secret` 只回 `configured`/`preview`，`value` 恒 null（必鉴权） |
| PUT | `/v1/settings/connectors/{scope}` | `{set: {KEY: value}, clear: [KEY]}` → `{operation_id, generation, state, changed, timings, error_code}`；scope 为 `onebot`/`qqbot`/`access`。`If-Match: <generation>` 必带（并发保存只有一个赢家）。202 = 已受理并尝试过，**终态看 `state`**（`active`/`unchanged`/`rolled_back`/`degraded`）。要求 `owner`，Cookie 登录时必须同源 |
| GET | `/v1/settings/connectors/operations/{operation_id}` | `{operation_id, scope, state, generation, active_generation, started_at, activated_at, error_code, error_safe}`；202 之后用它确认**真的**生效了（必鉴权，owner） |
| POST | `/v1/settings/connectors/reset` | 清空三个 scope 的覆盖（回退 env/默认）→ `{ok, results: [{scope, state, cleared[], operation_id?, error_code?}]}`；任一 scope 失败则 `ok=false` 并保留原 active（**不出现"部分恢复默认却报成功"**）（必鉴权，owner） |
| POST | `/v1/settings/resolve` | `{request_policy?, providers?, profiles?, model_routing?, slots?, test_mode?}` → `{revision, request_policy, providers[], model_routing, speech_endpoints[], slots[], profile_resolutions[], memory_sources}`。只预览，不写入 |
| POST | `/v1/settings/quick-config/preview` | 同上的 body → `{rows[], profiles[], inherited_changes[], summary}`。确认后按职责合并返回的 `profiles` |
| GET | `/v1/settings/preferences` | `{schema_version, timezone, source, stored, env, default, common[], video_mode, video_modes[], video_mode_default}`；`source` 为 `preference` / `env` / `default`（必鉴权） |
| PUT | `/v1/settings/preferences` | `{timezone?, video_mode?}` → 同上；**缺字段 / `null` = 这次不改，显式空串 `""` = 清掉**；非法值 `400 invalid_request`。**不进配置修订**：保存即生效，不跟发布/回滚走（详见 §4.3） |

`providers[]` 每项：`{provider_id, kind, base_url, enabled, models[], secret_last4,
request_mode, first_response_seconds, timeout_seconds, max_output_tokens, effective_max_output_tokens, daily_token_limit, ...}`。
`GET /v1/settings/config` 的 `known_kinds` 列出协议，`kind_capabilities` 将协议映射到能力列表。
新建供应商或修改协议时，客户端按这张表和 `profile_capabilities` 筛选候选。旧服务端未返回映射时，等发布后使用 `providers[].capabilities`。最终校验以服务端为准。
`models[]` 每项包含 `{model_id, note, enabled, context_window_tokens?, max_output_tokens?}`。明确停用的模型不能用于新选择、备用调用或检索装配，旧绑定中未登记的模型 ID 仍可用。

**全局请求设置**由 `request_policy` 保存。预览和保存都可只提交改动的字段。

| 字段 | 默认值 | 生效方式 |
| --- | --- | --- |
| `first_response_seconds` | 60 | 等待正文、有效推理进度或工具调用。空包和心跳不会结束等待 |
| `timeout_seconds` | 120 | 包含首次等待。主备与协议重试共用本次期限。工具执行后发起的新请求重新计时 |
| `max_output_tokens` | `null` | 单次输出上限。最终还受供应商、型号与可用窗口约束 |
| `daily_token_limit` | `null` | 所有供应商共享的当日额度 |

两个时限取值为 1 到 600 秒，首次等待不能长于整体时限。两个额度字段填正整数，`null` 或 `-1` 取消该层限制。
供应商的 `request_mode` 可选 `inherit`（跟随全局）或 `custom`（单独设置）。单独设置可改用自己的时限，
共享日额度和全局输出上限仍然生效。`effective_max_output_tokens` 取全局和供应商两层上限中的较小值，
不含型号和当前输入的影响。跟随全局的供应商返回 `daily_token_limit: null`，表示没有额外的单家日额度。

**今日用量**以 `GET /v1/settings/usage` 的 `total_tokens` 为准，包含当天已移除供应商的用量。
`usage[provider_id]` 返回当前供应商的 `used_tokens` 和 `estimated` 等信息。
`total_estimated` 或 `estimated` 为真表示相应合计中含本地估算。总数缺失或为 `null` 时应显示用量未知。
`shared_daily_limit` 是共享日额度，`limits[provider_id]` 是额外的单家日额度。
每次调用前检查已记用量，进行中的请求结算后可能超过额度。单家用尽时仍可尝试符合条件的备用供应商，
共享日额度用尽时暂停所有受该额度管理的新请求。

`profiles[]` 每项：`{profile, provider_id, model_id, fallback_provider_id?, fallback_model_id?,
enabled, mode}`。原来这里的 `temperature / max_tokens / timeout_seconds / daily_cost_limit`
已经移除。时限和额度按上述设置计算，温度使用上游模型自己的默认值。
旧客户端仍可带这些键，服务端会忽略。

**默认模型和备用模型**　`model_routing.default_model` 包含 `provider_id` 和 `model_id`。
可同时指定 `fallback_provider_id` 和 `fallback_model_id` 作为唯一备用，两者须成对提供。
主备可用不同供应商的同名型号，也可用同一供应商的不同型号。
编辑时保留读取到的其他 `model_routing` 字段，尤其是场景和分组。移除备用时只在
`default_model` 中保留首选的两个字段，省略整个 `model_routing` 会沿用已有设置。

选择 `mode=default` 的文本职责共用该主备配置。群聊选话跟随行动判断时可沿用它的备用。
独立分配的职责、场景和分组各用自己的设置。自主反思只使用首选。
请求允许重试且尚未输出文字或提出工具调用时，首选失败才会尝试备用。
`profile_resolutions[].effective` 仍显示首选，实际尝试顺序见调用记录。

### 4.1 默认槽位与「实际生效」

五个默认槽位（`slots[]` 每项 `{slot, label, hint, provider_id, model_id, configured,
usable, roles[]}`，键固定为 `fast / creation / vision / video / daily`，中文名
`快速 / 创作 / 识图 / 视频 / 日常`）。它们和职责绑定一样**存在配置修订里**，跟着发布/回滚走。
`video`（看视频）与 `vision`（识图）是**两个**槽位：能看图片的模型大多看不了视频，
合成一个用户就只能二选一。`perception.video` 的能力仍按 `chat` 判——不新增 `video`
能力，否则所有现有供应商都会被判不匹配。

服务端用 `PROFILE_SLOTS` 和 `PROFILE_FOLLOWS` 指定默认来源。

| 职责 | 默认来源 |
| --- | --- |
| `dialogue.fast` | 快速 |
| `dialogue.group` | 日常 |
| `perception.vision` | 识图 |
| `perception.video` | 视频 |
| `memory.extract` | 创作 |
| `life.plan` | 跟随 `memory.extract` 的最终选择 |
| `life.action` | 跟随 `dialogue.fast` 的最终选择 |
| `memory.embed` / `memory.rerank` / `speech.asr` / `speech.tts` | 无槽位，单独绑定。检索另有环境变量来源 |

`profiles[].mode` 缺省为 `explicit`，沿用旧修订的显式绑定。选择 `slot` 时清空主备模型字段，恢复该项默认来源。未写入的生活职责也按默认来源解析。下面的补丁只恢复日程安排的跟随关系并启用它。

```json
{"profiles": [{"profile": "life.plan", "mode": "slot", "enabled": true}]}
```

仅在草稿和预览请求中，`mode=unbound` 表示移除 `memory.embed`、`memory.rerank`、`speech.asr` 或 `speech.tts` 的指定绑定。省略某一项会保留它。其他职责使用 `unbound` 返回 422。解除检索绑定后，部署环境中已有的检索配置可能接管。草稿和发布配置中的 `memory_sources` 使用 `binding`、`env` 或 `null` 区分来源。

`GET /v1/settings/config` 返回已发布配置，`POST /v1/settings/resolve` 返回草稿预览。二者都用 `EffectiveConfig.resolve_profile` 计算 `profile_resolutions[]`。每项含 `{profile, slot, follows?, source, effective, requested, fell_back, enabled, reason}`。生活职责的 `slot` 为 `null`，`follows` 指定可跟随的目标。实际是否跟随由 `source` 判断。`effective` 为 `{provider_id, model_id}` 或 `null`。

- `explicit` 表示使用单独指定的可用模型。供应商须启用，模型在目录中明确停用时不可用。未登记的模型 ID 仍兼容。
- `slot` 表示使用所属槽位。显式模型失效后改用槽位时，`fell_back=true`，`requested` 保留原选择。
- `legacy_fallback` 仅用于记忆提炼、群聊在自身模型和槽位均不可用时借日常对话。
- `inherited` 表示沿用指定职责的生效模型，包括其单独指定或旧版兼容的选择。
- `unavailable` 的原因见 `reason`。主动停用的职责不会回退。生活职责单独指定的模型不可用时，也不会擅自改回跟随。上游停用只影响跟随项。

`POST /v1/settings/quick-config/preview` 返回五个槽位职责的绑定补丁，保留各自启用状态。`rows[].change_kind` 为 `override / same / repair / unavailable / legacy`。间接受影响的生活职责列在 `inherited_changes[]`，每项为 `{profile, follows, before, after}`，前后模型沿用 `effective` 的格式。客户端按 `profile` 合并补丁，保留其余草稿，再保存并发布。

`GET /v1/settings/usage` 的 `profile_usage` 按本地日汇总正常结束的 ModelRouter 流式请求。每项为 `{profile, calls, tokens, estimated}`。跟随项的请求只归调用职责。切换供应商后仍保留当天原有的计数。任一次采用估算即标记 `estimated=true`。`[]` 表示当日没有记录，`null` 表示无法读取。独立语音、检索接口与升级前的历史总量不补入明细，供应商额度继续按原来的 `usage` 计算。

### 4.2 接入器（渠道，可配置）

> 设计文档：`docs/CONNECTOR-CONFIG-DESIGN.md`。契约：
> `contracts/v1/ConnectorsOut.schema.json`、`ConnectorChangeRequest.schema.json`、
> `ConnectorChangeAccepted.schema.json`。

接入器配置**不再只从 `.env` 来**：生产容器非 root、根文件系统只读，写不了 `.env`
也重启不了自己，所以值落**数据库覆盖层**，由进程读出来构造连接器。优先级：

```text
DB 已生效覆盖  >  进程启动时的 env 快照  >  代码默认值
```

**诊断仍然只读**：`GET` 回答凭据齐不齐（`configured`）、现在通不通（`status`）、
有效值来自哪一层（`fields[].source`）。`status` 四值：`not_configured`（还没填齐）/
`disabled`（凭据齐了但渠道开关关着，只在 QQ 官方机器人上出现）/
`configured_disconnected`（配齐了但当前没连上）/ `connected`。**不要把它压成
"可用/不可用"**：这四者的下一步完全不同。`status_reason` 是稳定的码，
`status_message` 是它对应的中文（码表见 `ling/settings/connectors.py::CONNECTOR_REASON_TEXT`）。

#### 字段

`fields[]` 每项：

| 字段 | 含义 |
| --- | --- |
| `key` | 注册表里的固定键（= 环境变量名）。`name` 是它的兼容别名 |
| `kind` | `secret` / `text` / `switch` / `list` |
| `source` | `db`（本 scope active 修订里有覆盖）/ `env`（启动时 env 有值）/ `default` |
| `configured` | **有效值非空**（不等于"DB 有覆盖"）。`set` 是兼容别名 |
| `value` | 非密钥的规范化值：文本、布尔（switch）、字符串数组（list，**前导零保留**）；`secret` 恒 `null` |
| `preview` | 仅 `secret`：前 `min(7, len-1)` 个 Unicode 字符 + 固定 `••••`；空值为 `null`。**非 owner 一律 `null`** |
| `editable` | owner 为 true；非 owner 只读 |

字段清单是**服务端白名单**（`ling/settings/connector_fields.py`，onebot 12 项 /
qqbot 12 项 / access 3 项）。请求里出现白名单之外的键（`LING_ROOT_KEY`、
`DATABASE_URL`…）一律 `422 invalid_field`——不能把"任意环境变量写入"开成口子。

#### 保存

`PUT /v1/settings/connectors/{scope}`：

- `set` 里没出现的键 = 不改；**密钥给空串 = 不改**（密码框总是空的，不能因此变成删除）；
- `clear` = 删除该键在本修订的覆盖，**回退到 env**（不是写空串）；
- 同一个键同时出现在 `set` 与 `clear` → `422 invalid_field`；
- 校验分两层：字段级（URL scheme / 禁 userinfo / 禁敏感 query / 控制字符 / 端口范围）
  与**合并后的整体**（配了 WS 端口没令牌、白名单模式但名单空…）。**任何一层失败都
  在停连接之前**，所以用户填错一个端口号不会让她的 QQ 掉线；
- 有效值没变 → `200` + `state=unchanged`，**不建修订、不重连**；
- 真实切换失败 → `202` + `state=rolled_back`：旧配置与旧连接已恢复，`generation`
  **不推进**；回退本身也失败才是 `degraded`（如实上报，绝不报成功）。

#### 生效

`generation` 是每个 scope 的单调代际号。`PUT` 用 `If-Match: <generation>` 做并发
控制：两个保存同时到达只有一个赢家，输家拿 `409 conflict` + `detail=generation_conflict`
或 `detail=activation_in_progress`（候选已落库、正在切换）。

一次 `PUT` 的顺序是**先校验、再落候选修订、最后在事务外切换**：长连接
`stop()`/`start()` 绝不在事务里，否则拿着行锁等网络。切换失败时用**旧配置重新
构造**一份（旧对象 stop 之后不保证能再 start，见设计 §4），并让
`app.state` 继续指向可用的那份。

`access` 支持发送者名单 `LING_ACCESS_LIST` 和群聊名单 `LING_ACCESS_GROUPS`。
群名单只在 `whitelist` 模式生效：名单内的群可响应真实的 @，不会让普通群消息主动触发回复。
保存 `[]` 表示显式清空名单；用 `clear` 才回到启动配置。

**白名单不需要重连**：它换掉进程里的 `Settings` 快照（一次赋值，asyncio 单线程里
原子可见），入站判断下一条消息就按新名单走。这样不会出现"验签读旧 token、授权读
新名单"——同一个请求读到的永远是一份完整快照。

#### 中断窗口（`timings`）

回包带 `timings`：`disconnect_started_at`（开始停旧实例）、`listener_ready_at`
（新实例 `start()` 返回）、`remote_connected_at`（远端在等待窗口内报告已连上）。
**"任务已创建"不等于"已连上"**，所以远端那一步有独立的有界等待（3 秒）：
超时只影响 `health/state`（`degraded`），不影响"本地已切换"。量化目标是本地
代际切换 500ms 内完成（`listener_ready_at - disconnect_started_at`）。

#### 审计

一次保存记两条：`connector_config_changed`（改了哪些**字段名**、每个字段的
`旧指纹>新指纹`、结果）与 `connector_activated` / `connector_rolled_back`。
指纹是**带域分离的 HMAC-SHA256 截断**（低熵字段如端口 `5700` 用无盐 SHA 能被
穷举反推）。审计里**没有值、也没有预览**；请求体本身不进访问日志。

#### `runtime` 与 `activation`

`runtime` 报进程里能直接看到的连接数与已收帧数（没有可观察的连接对象时为 null）；
**这条端点不发网络探测**，设置页会被反复打开，不能拿它当探活。
`activation` 是 `{state, generation, active_generation, candidate_generation,
active_revision_id, candidate_revision_id, last_revision_id, last_state, started_at,
activated_at, error_code, error_safe, ack_count, expected_count}`：
`activating` 表示候选已落库、正在切换；`rolled_back` / `degraded` 都**不是**成功。

`log_access_denials`（实例级，与 `test_mode` 同层）：是否逐条记录入站白名单拒绝。
**只影响日志量**——拒绝本身与 `denied_total` 计数不受影响；默认 `true`，未发布过
修订时取环境变量 `LING_LOG_ACCESS_DENIALS`。

### 4.3 用户偏好（时区 / 视频读取方式）

`GET` / `PUT /v1/settings/preferences` 读写**用户自己的**两条偏好：时区
（`timezone`）与视频读取方式（`video_mode`）。它们存在 `user_preferences`
（按 subject 一行），**不进配置修订**：保存即生效，不跟发布/回滚走——回滚一次旧配置
不该把"我在东八区"一起回滚掉。

**请求体：两个字段都可选**

| 字段 | 类型 | 缺字段 / `null` | 显式 `""` | 合法值 |
| --- | --- | --- | --- | --- |
| `timezone` | `str \| null` | 这次不改 | 清掉（回退环境变量 → 默认 `Asia/Shanghai`） | IANA 名，如 `Asia/Shanghai` |
| `video_mode` | `"frames" \| "native" \| null` | 这次不改 | 清掉（回退默认 `frames`） | `frames`（抽帧）/ `native`（原生视频输入） |

**缺字段 ≠ 清空（这条是本端点最重要的约定）**：两个偏好共用同一条 PUT，前端也是
各发各的（改时区只发 `timezone`、切视频方式只发 `video_mode`）。如果缺字段等于清空，
切一次视频方式就会把时区**静默**清回默认——页面显示「已保存」，刷新后才变成
"没有设置过"。所以只有**显式空串 `""`** 才表示清空；`null` 与缺字段一律按"不改"。

非法值返回 `400 invalid_request`（`timezone` 的 `detail` 会给出 IANA 名的正确写法），
**整条请求不落库**：同一次请求里的另一个字段也不会生效（事务回滚）。

**响应**

| 字段 | 含义 |
| --- | --- |
| `timezone` | 时区**生效值**（已按 DB 偏好 → `LING_USER_TIMEZONE` → 默认 的优先级解析） |
| `source` | 这个时区从哪来：`preference`（你自己设的）/ `env`（环境变量）/ `default`（`Asia/Shanghai`） |
| `stored` | 库里存的时区原值；`null` = 没设过。与生效值分开，界面才能说清"这是默认值，不是你设的" |
| `env` / `default` | 环境变量里的值（`null` = 没配）/ 默认值 |
| `common` | 常用时区**建议**；不是白名单，任何合法 IANA 名都能填 |
| `video_mode` | 视频读取方式**生效值**（没设过就是 `frames`） |
| `video_modes` | 可选值列表（顺序即展示顺序） |
| `video_mode_default` | 默认值（当前 `frames`；原生输入不被供应商支持时，运行期会退回抽帧并记原因） |

> 响应里**没有** `video_mode_source` / `stored_video_mode`：视频方式只有"显式设过"
> 与"回退默认"两态，界面用 `video_mode === video_mode_default` 即可表达。将来若要
> 区分"选过 `frames`"和"从没选过"，需要另加字段（属接口变更，不是文档遗漏）。

### 4.4 话题边界与表达习惯

`GET /v1/relationship/preferences` 返回当前用户的主动分享暂停状态和偏好列表。话题的 `scope` 为 `private` 或来源群聊的窗口 ID。不同受众各自生效。已撤回或已遗忘的消息不再提供对应设置。

- 用 `POST /v1/relationship/preferences/boundary` 提交私聊话题 `text` 和布尔值 `proactive_only`。同一话题可重复提交以更新范围。
- `proactive_only=true` 表示不主动提起，对方主动谈到时仍可回应。网页新增默认选择这一项。旧客户端新增时省略该字段，沿用 `false`，即始终避开。
- 用 `PATCH /v1/relationship/preferences/{id}` 传入 `state`（`active` 或 `disabled`），可同时改名或更改话题范围。省略范围会保留原值。重命名与同一受众的另一条话题冲突时返回 409。表达习惯不使用这个字段。

## 5. 角色与时间线

多套人格可同时保存。已发布配置的 `persona_id` 选择全局默认人设。接入实例和会话可以覆盖这个选择。
对话、主动联系和角色活动从实际生效的人设读取已发布修订。

### 5.1 人格列表与增删改

| 方法 | 路径 | 权限 | 说明 |
| --- | --- | --- | --- |
| GET | `/v1/personas` | 登录 | `{items: PersonaListItem[], active_persona_id, total}` |
| POST | `/v1/personas` | **owner** | 新建 → `201` + `PersonaOut`；**不自动设为当前** |
| GET | `/v1/personas/{id}` | 登录 | `PersonaOut`；不存在 → `404 not_found` / `persona_not_found` |
| PUT | `/v1/personas/{id}` | **owner** | 部分字段 → `PersonaOut`；**行不存在 → 404，不会建行** |
| DELETE | `/v1/personas/{id}` | **owner** | `204`；见下面三种冲突 |
| POST | `/v1/personas/{id}/activate` | **owner** | `{persona_id, config_revision}`：切换当前激活人格 |

`PersonaOut`（详情/更新/创建的返回体）：

```json
{
  "persona_id": "persona_温柔-a1b2c3",
  "revision": 3,
  "name": "persona_温柔-a1b2c3",
  "display_name": "温柔",
  "typing_chars_per_second": 10,
  "system_prompt": "……",
  "traits": {"tone": "偏冷"},
  "boundaries": ["不编造现实履历"],
  "scenario_prompts": {"group": "群里基本不接话"},
  "scenarios": [{"key": "private", "label": "…", "when": "…",
                 "text": "…", "default_text": "…", "custom": false}]
}
```

`PersonaListItem`（列表页一张卡）：`{persona_id, revision, name, display_name,
is_active, has_content, system_prompt_chars, trait_count, boundary_count,
scenario_count, published, typing_chars_per_second}`。

- `is_active`：就是当前激活的那一套（判据只能有一份，所以由服务端算）；
- `has_content` 用于卡片展示，检查原有人设内容及群聊可用的已发布档案条目。
- 列表**不带**正文（`system_prompt` 上限 20 万字符，带上会让列表变成几百 KB），
  要正文点开详情。

`POST /v1/personas` 请求体（全部可选）：`{display_name?, system_prompt?, traits?,
boundaries?, scenario_prompts?, typing_chars_per_second?}`。`persona_id` **由服务端生成**：
`persona_<display_name 转出的 slug>-<6 位随机 hex>`（中文名转不出 slug 时用
`persona_<8 位随机 hex>`）。用可读前缀 + 随机后缀的理由：id 会出现在 URL、日志、
`actor_events.persona_id` 与窗口里，纯 uuid 排查时认不出是谁；纯 slug 则会
"删除重建后 id 复用"，让历史事件被误认成新人格。

编辑器从详情读取完整内容和修订号，只提交改动字段并附上 `expected_revision`。
两种 PUT 都在写入前核对该修订号，冲突返回 409 `persona_revision_conflict`，保留服务器上的新内容。
旧客户端可以省略修订号。显示名使用 `display_name`，`name` 为只读标识。
正文最多 200,000 个 Unicode 码点，每条场景补充去掉首尾空白后最多 600 个。超限返回 422，不保存部分内容。

创建和更新人设时，`typing_chars_per_second` 接受 0.1 至 100 的 JSON 数字，单位是字/秒。
新建时省略该字段或从旧版本升级时取 10，部分更新省略时保留原值。此设置不写入模型提示词。
降级到迁移 `0139_diagnostics` 会移除自定义速度。

删除的三种拒绝：

| 情况 | 状态码 | `code` | `detail` |
| --- | --- | --- | --- |
| 删的是**当前激活**的人格 | 409 | `conflict` | `persona_active`（先 `activate` 别的） |
| 名下还有**有内容的会话** | 409 | `conflict` | `persona_in_use:<窗口数>` |
| id 不存在 | 404 | `not_found` | `persona_not_found` |

窗口与 `actor_events` 的 `persona_id` 是**纯字符串列**（不是外键），删除人格**不会**
连带删除，也不改写历史事件（事件记的是"当时是哪一套人设在说"）。

### 5.2 当前激活人格（单例快捷方式，保留）

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/v1/persona` | 当前激活人格，返回 `PersonaOut` + `{active: true, exists}` |
| PUT | `/v1/persona` | 改当前激活人格（同形状，部分字段） |

保留这两个路由是因为既有前端与脚本已经在调，语义在多实例下依然成立（"现在是哪一套"）。

- `exists: false` = **库里还没有这一行**（新装）。此时仍返回完整形状的全空视图，
  前端据此显示"暂无人设 / 创建人格"；旧版这里会顺手建一行 `persona_ling`，
  现在**不建**。
- `PUT /v1/persona` 在行不存在时会**按当前激活的 id 建一行再写入**
  （这是"当前人格的编辑器"的语义，与 `PUT /v1/personas/{id}` 的"必须已存在"不同）；
  若配置里连激活 id 都没有，则 `409 invalid_request` / `no_active_persona`。
- 注入行为与"有没有这一行"无关：三列全空 = 什么都不注入，所以新装（无行）与老库
  （有 `persona_ling` 一行但为空）表现一致。

`scenarios[]` 每项：`{key, label, when, text, default_text, custom}`。`scenario_prompts`
只存**覆盖**（键：`private` / `group` / `group_mentioned` / `group_unaddressed`）；
某个键给空串或整组不带该键 = 使用内置默认。未知键返回 400，不会静默丢弃。

### 5.3 人设档案草稿、发布与视频选择

这些接口供 owner 使用。草稿与导入证据由创建者读取，运行时按设定的用途和受众裁剪发布内容。

| 方法 | 路径 | 用途 |
| --- | --- | --- |
| GET / POST | `/v1/persona-profiles/drafts` | 列出未发布的草稿或创建草稿，传 `persona_id` 可基于现有档案继续编辑 |
| GET / PUT / DELETE | `/v1/persona-profiles/drafts/{id}` | 读取、保存或撤回草稿及来源 |
| POST | `/v1/persona-profiles/drafts/{id}/import` | 用 `multipart/form-data` 提交 `text` 或 `file`，并提供 `model_ref` 和 `expected_revision` |
| POST | `/v1/persona-profiles/drafts/{id}/preview` | 按 `purpose`、`audience` 查看可用设定，可在原模型确认流程下隔离试用 |
| POST | `/v1/persona-profiles/drafts/{id}/publish` | 提交 `expected_revision` 并发布修订。新建的人设可通过既有 activate 接口启用 |
| GET | `/v1/persona-profiles/{id}/versions` | 列出历史修订及作者可撤回的来源 |
| POST | `/v1/persona-profiles/{id}/versions/{revision}/restore` | 带当前 `expected_revision` 将历史档案恢复为一个新修订 |
| POST | `/v1/media/feed/select` | 为最多八个 B 站候选按兴趣排序，保留分集和起点。传 `preview: true` 可只看排序。单次字幕读取与下方的片库浏览独立 |

「相处倾向」使用既有档案条目。方向为 `section=relationships`，类型为 `kind=preference`。`condition` 描述适用情境，`text` 描述角色自己的倾向。控制台快捷添加时使用 `audience=private` 和 `purposes=["dialogue"]`。私聊范围覆盖所有私聊对象，个人背景由关系设定单独提供。

草稿预览接受可选的 `situation`。当 `purpose=dialogue`、`audience` 为 `private` 或 `group` 且 `message` 非空时，模型分别收到作者虚构的情境和对方来信。每项最多 2,000 个字符。省略情境时只发送原有来信。只填情境不会调用模型。隔离试用沿用 `expected_revision`、`model_ref` 和必要的 `allow_model_transfer` 确认，不读取真实关系或历史，不写入会话或档案。

#### 5.3.1 视频应用与片库

以下均限所有者。路径相对 `/v1/media/videos`，`{platform}` 取 `bilibili` 或 `douyin`。读取列表、历史、缩略图和当前状态只访问本地数据。涉及原站、提交建议或邀请的操作由显式 POST 发起。使用流程见[视频应用与片库](VIDEO-APPS.md)。

| 方法 | 相对路径 | 用途 |
| --- | --- | --- |
| GET | `/{platform}` | 当前及上一轮、跨平台占用、待选、最近记录和来源能力 |
| POST | `/{platform}/resolve` | `links` 为一至八条。按输入行返回作品和可选分集，或给出该行的 `issue`。解析抖音链接不会访问原站 |
| POST | `/{platform}/items` | 提交 `links` 与 `action`。`suggest` 附可选 `message`，`save` 为本地保存。抖音链接仅可保存。B 站可传与输入逐行对应的 `expected_cids`，分集变更时该行不写入 |
| GET | `/{platform}/items` | `view` 可选 `all`、`pending`、`continue`、`saved`、`favorite`、`history`、`hidden`。抖音还可选 `feed`、`links`、`local`。支持 `q`、`limit`、`before` |
| GET | `/{platform}/items/{id}` | 作品、累计进度及分批记录。可传 `activity_id` 限定历史，`before` 继续向前翻页 |
| POST | `/{platform}/items/{id}` | 传 `revision` 和 `action`。支持 `save`、`unsave`、`favorite`、`unfavorite`、`hide`、`unhide`、`withdraw`、`remove`。撤回指定 `suggestion_id`，移除单个稍后看起点指定 `start_sec` |
| GET | `/{platform}/history` | 按批次倒序查询。`kind` 取 `frames`、`subtitles`、`intro` 或 `album`。`source` 取 `owner`、`autonomous` 或 `popular`。`start`、`end` 使用带时区的时间，含开始、不含结束。支持 `q`、`limit`、`before` |
| GET | `/{platform}/reviews/{observation_id}` | 核对片段、同人设的可用网页私聊窗口和新建资格。此请求不发送消息 |
| POST | `/{platform}/sessions` | 用 `request_id` 去重。可指定 `item_id`、`replay`，对保留的 B 站分集起点可加 `start_sec`。单独传 `popular_page` 邀请她浏览一页 B 站公开热门 |
| POST | `/{platform}/sessions/{activity_id}` | 传活动控制 `version` 和 `action`，支持 `pause`、`resume`、`end`。状态变更冲突时刷新后再操作 |
| POST | `/bilibili/discover` | `source` 取 `search`、`popular`、`related`，分别使用 `query`、页码 `page` 或 `bvid`。返回候选及下一页 |
| POST | `/bilibili/materials` | `links` 传单条作品，可附 `expected_cid`。取得允许读取的简介、字幕、评论和弹幕摘要 |
| POST | `/douyin/items/{id}/preview` | 只核对已保存的公开视频或短链接，返回官方预览所需的作品编号、标题及画幅。前端按编号构造播放器地址 |
| POST | `/douyin/local` | `multipart/form-data` 上传 `files`、`title`、`authorized` 和可选 `message`。要求有权提供和分析。一次一段短片或最多 16 张图，合计不超过 20 MiB |
| GET | `/douyin/local/{id}/{index}` | 自有素材对应的 JPEG 样本，序号从 1 开始 |

写入建议后按 `results` 逐行核对 `line`、`item_id`、`changed` 或 `issue`。列表的 `next` 返回下一次请求的 `before`。`latest` 对应最近一批，`progress` 按材料类型累计，`seen_ms` 只表示已确认的离散位置。`next_sec` 和 `earlier_sec` 分别指向后续材料与更早的空缺。平台列表、资料页和用户自己的预览不会生成她的观看回执。

### 5.4 时间线

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/v1/actor/timeline?limit=50` | `{events: [{id, type, origin, visibility, occurred_at, summary}]}` |
| GET | `/v1/life/timeline?date=YYYY-MM-DD` | 只读生活时间轴（双时区 / 段 / 事实 / 未来意向 / 梦卡片），字段见 §11 |
| GET | `/v1/proactive` | 当前主体的主动联系候选、门控和最近记录，字段见 §14 |

`actor/timeline` 按**角色**（`actor_id`）取事件、**不按人格过滤**：人格是多套
轮换的，时间线要能追溯"上一套人设说过什么"。每条事件自带 `persona_id`（记在
**实际被操作的那一套**上），所以切换前后的事件都能在同一个时间轴里追到。

Web 角色页展示人设，记忆页通过 `GET /v1/memory` 读取记忆记录。时间线接口供需要读取角色事件的调用方使用。

## 6. 健康

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/healthz` | 进程存活 |
| GET | `/readyz` | 数据库就绪（含迁移版本） |
| GET | `/v1/health/model` | 当前生效 profile 的可用性摘要 |

## 7. 版本与更新

更新通道默认关闭（`LING_UPDATE_ENABLED=0`）。打开后 API 也只**写一条请求**，
不执行部署：构建/切换由宿主机上的独立执行器完成（见
[UPDATES.md](UPDATES.md)）。API 容器没有 Docker socket。

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/v1/version` | `{schema_version, current, commit, web_manifest_sha256}`；`commit` 读构建注入的 `LING_COMMIT`，未知为 `null` |
| GET | `/v1/version/check-release` | 手动检查 GitHub 最新 Release；保留 `status/current/latest/published_at/html_url/is_newer`，追加 `release_id/target_commit/update_eligible/update_reason` |
| GET | `/v1/version/update` | 更新通道视图（只读固定 JSON，不发起网络请求） |
| POST | `/v1/version/update-requests` | owner 提交一次更新请求，`201` + job |
| GET | `/v1/version/image-update` | **镜像模式**的「检查更新」卡片（四态 + 诊断，见 §7.1） |
| POST | `/v1/version/image-update-requests` | owner 提交一次固定 digest 的镜像更新，`201` |
| POST | `/v1/version/image-update-checks` | owner 发起一次**按需检查**（只写刷新请求），`202` 已排队 / `200` 幂等去重 |

`GET /v1/version/update`：

```json
{ "schema_version": "v1", "enabled": false, "reason": "disabled",
  "executor": { "online": false, "last_seen_at": null },
  "current_job": null }
```

`current_job` 非空时：

```json
{ "request_id": "upd_<32 hex>", "state": "queued|running|succeeded|failed|needs_manual",
  "stage": "queued|preflight|backup|fetch|verify_source|build|deploy|verify|complete",
  "target_tag": "v0.2.0", "target_commit": "<40 hex>",
  "created_at": "...", "updated_at": "...", "error_code": null,
  "message": "服务端固定码表生成" }
```

`POST /v1/version/update-requests`（owner 专属）：必须
`Content-Type: application/json`、请求头 `X-Ling-Update: 1`，Cookie 认证必须同源
（带匹配的 `Origin`）。请求体只接受：

```json
{ "confirm_tag": "v0.2.0",
  "expected": { "release_id": 123, "tag": "v0.2.0", "commit": "<40 hex>",
                "current_version": "0.1.0", "current_commit": "<40 hex>" } }
```

服务端会重新核验远端 Release 与当前运行版本，任何变化返回 `409`
（`release_changed` / `installed_version_changed`）。**没有取消或关闭接口**：
失败只保留 `needs_manual` 语义，由人按 `docs/UPDATES.md` 的恢复步骤处理。

`reason` 固定码：`disabled`、`not_owner`、`executor_offline`、
`channel_unavailable`、`installed_commit_unknown`、`version_drift`、
`update_in_progress`、`release_unverifiable`、`not_newer`。

### 7.1 镜像模式：`GET /v1/version/image-update`

镜像部署（`LING_APP_IMAGE` / `LING_RUN_MIGRATIONS=0` / 更新器状态文件任一存在）下，
网页的「检查更新」用这个端点。**发现版本只有一个事实源**：更新器写的
`status.json` 顶层 `release_check`（它自己查 GHCR 的 tags/manifest）。API 不读
可信发布目录——`deploy/releases.json` / `catalog.py` / `min_from` 已经删除
（[UPDATE-SIMPLIFICATION-DESIGN.md](UPDATE-SIMPLIFICATION-DESIGN.md) §3/§6/§8）。

```json
{ "schema_version": "v1",
  "state": "available",              // latest | available | newer_unavailable | unknown
  "message": "发现新版 v0.0.4，可以更新。",
  "checked_at": "2026-11-09T06:20:00Z",
  "current": { "version": "0.0.3", "commit": "<40 hex>", "digest": "ghcr.io/qsbb/ling-api@sha256:…" },
  "newer": [ { "version": "0.0.4", "commit": null, "has_migration": null,
               "digest": "ghcr.io/qsbb/ling-api@sha256:…", "compatible": true,
               "incompatible_reason": null, "incompatible_reason_message": null,
               "summary": "…", "notes": ["…"], "notes_url": "https://…" } ],
  "target": { "version": "0.0.4", "digest": "ghcr.io/qsbb/ling-api@sha256:…",
              "commit": null, "has_migration": null },
  "task": null,
  "details": { "release_check": { "state": "ok", "checked_at": "…",
                                 "check_id": "<32 hex>", "source": "registry",
                                 "reason": null, "reason_message": null,
                                 "current": { "version": "0.0.3", "digest": "sha256:…" },
                                 "latest": { "version": "0.0.4", "digest": "sha256:…",
                                             "commit": null },
                                 "tag_count": 12 },
               "catalog": { "…": "旧形状，从 release_check 派生，一个版本后移除" },
               "updater": { "online": true, "state": "idle", "protocol": 1, "version": "0.0.3" },
               "backup_gate": { "restore_point": true, "…": "…" } } }
```

判定顺序（服务端算，前端不自己比较版本）：

| `state` | 条件 | 主按钮 |
| --- | --- | --- |
| `unknown` | 通道/更新器不可用、`release_check` 缺失、`current.version` 读不到，或这次 tags 列表不可信（不可达/认证/限流/超时/没有稳定 tag） | 重新检查 |
| `newer_unavailable` | 已确认有更高版本，但拿不到安装包摘要或没有本机平台（`target=null`） | 重新检查（**不**提交安装） |
| `available` | 更高版本 + 摘要已解析 + 安装门禁全过 | 更新到 `target.version` |
| `latest` | 检查完成（`state=ok`）且没有更高版本 | 检查更新 |

- `message` 是**一句话人话**：不含原因码、`sha256`、路径、原始 ISO 时间
  （时间形如「检查于 11 月 9 日 14:20」，按用户生效时区）。
- `checked_at` 只来自 `release_check.checked_at`；**绝不**拿更新器的
  `updated_at` 顶替（那是"状态文件被写过"的时间）。
- `newer[].digest` / `target.commit` 允许为 `null`；`has_migration` 只是过渡字段，
  现在恒为 `null`（迁移是否需要由迁移器判断，见设计 §8）。
- `details.release_check` 是更新器事实的白名单投影（`reason_detail` 只投影 `null` 或 `throttled`（闭集，自由文本不投影）：
  那是自由文本，可能带 URL/凭据/异常）。
- 旧字段 `image_mode/enabled/installable/reason/reason_message/next_actions/
  updater/backup_gate/catalog/available_targets/request` 保留一个版本；它们的值
  现在全部从 `release_check` 派生，`reason` 里不再有目录类原因码。

`POST /v1/version/image-update-requests` 仍只接受固定 5 键请求体，且
`target_digest` 必须等于**这次发现的目标**摘要（否则 `409 target_not_available`）。
`POST /v1/version/image-update-checks` 的请求体固定为
`{"request_id": "<32 hex>"}`：只原子写 `refresh-<request_id>.json` 进更新器的
requests 目录，**不**访问 registry、**不**改 `status.json`。它是只读动作，所以
**不要求最近登录**（安装请求仍要求）。更新器会把这个 ID 回填进
`release_check.check_id`，前端据此确认"这次检查"真的完成了。

`release_check.reason` 的闭表（未知码一律降级为「这次查不到」，不回显原文）：

| 类别 | 码 | 首屏那句话 |
| --- | --- | --- |
| 列表类（→ `unknown`） | `registry_unreachable` | 连不上镜像仓库 |
| | `registry_auth_failed` | 认证失败（私有包/凭据失效） |
| | `registry_rate_limited` | 镜像仓库暂时限流，这次没查完整 |
| | `registry_timeout` | 查询镜像仓库超时 |
| | `no_stable_tags` | 镜像仓库里还没有稳定版发布 |
| 制品类（→ `newer_unavailable`） | `digest_unresolved` | 新版已发布，但取不到安装包 |
| | `platform_unsupported` | 新版本没有适合这台机器的镜像 |

`release_notes`（`{state: ok|missing|invalid, notes: {"<version>": {summary, items, url}}}`）
只影响 `newer[].summary/notes/notes_url`；取不到说明**不阻断**安装。

## 8. 前端必须遵守

1. 浏览器不保存权威历史；刷新后从 `/v1/sessions/{id}/messages` 重建。
2. 流式渲染是**增量展示**，不落本地存储；断线后重取消息接口。
3. `test_mode = true` 时必须在界面显著位置显示“测试模式：回复由确定性 fake provider 生成”。
4. 失败必须显示可执行提示（重试按钮 + 具体原因），不得静默吞掉。
5. 移动端（375×667 起）与桌面（1440×900）都要能完成发送、停止、切换会话。
6. 更新状态只能按服务端 `enabled/reason/executor/current_job` 展示；`message`
   直接显示服务端文案，不自行拼接宿主路径或日志。通道关闭（`enabled=false`）
   时不得显示可点的“更新”入口。
7. 镜像模式按 `state` 展示四态、按 `message` 显示那句话：**不得**自己比较版本、
   自己拼「已是最新」或从 `task`/旧 `available_targets` 造安装目标。`unknown`
   与 `newer_unavailable` 都没有可提交目标，主按钮只能是「重新检查」。

## 9. 仪表盘与管理查询：日期 / 状态语义（2026-10 变更）

### 9.1 `GET /v1/dashboard` 的「今天的安排」

- `timezone` 仍是响应顶层字段，取解析后的用户时区：DB 偏好（`PUT /v1/settings/preferences`）
  > `LING_USER_TIMEZONE` > `Asia/Shanghai`；`timezone_source` 标明来源（`preference` / `env` / `default`）。
  **「今天」按这个本地时区的日历日 `[00:00, 次日 00:00)` 计算**，不是 UTC，
  也不是服务器所在时区。
- `sections.agenda.data.plans[]` 只含 `start_at` 落在上述本地日内的
  `planned` / `active` 计划（最多 5 条）。跨午夜的计划按 `start_at` 归日：
  23:30 开始、次日 00:30 结束属于开始那天；昨天开始、今天结束的不算今天。
- 每条计划仍带 `start_at`（ISO-8601，含 UTC 偏移）。前端继续用它显示日期
  并做“不是今天”的兜底；**字段名与语义未变**。正常情况下后端已过滤，
  前端不会再看到“不是今天”的日程。
- `sections.agenda.data.commitments[]` 默认只含 `state="active"` 的承诺。

### 9.2 `GET /v1/commitments`

| 查询参数 | 含义 |
| --- | --- |
| 不传（默认） | `state="active"`：仍待履行 |
| `?state=cancelled`（或 `undeliverable` / `delivered` / `missed` / `uncertain`） | 只查该历史状态 |
| `?state=all` | 全部状态（含历史） |
| 其它值 | `422 invalid_request`，不静默返回空列表 |

这是**对外契约变更**：2026-10 之前该端点不过滤状态，已取消/送不出去的
承诺会和待履行的一起返回。数据**没有删除**，只是默认可见集收窄。
响应新增 `state_filter` 回显实际生效的过滤值（默认 `"active"`）。

只能查看和操作自己的约定。每条返回 `commitment_id`、`text`、`due_at`、`timezone`、
`window_id`、`duration_minutes`、`state`、`delivery_operation_id` 和 `delivery_state`。
提醒送达只代表消息收到。投递结果不明时保留 `uncertain`，不据此认定已经履约或再次自动发送。

- `POST /v1/commitments` 至少传 `text` 和带时区的 `due_at`。创建重试可复用正文里的
  `request_key`。同一角色与当事人重试相同内容返回原记录，改用同一键创建不同约定返回
  `409`。已经取消或改期的记录不会因重试恢复到原来的时间。
- `duration_minutes: 0` 只在到点时提醒。正整数从 `due_at` 起预留对应分钟数，提醒送达
  后仍保留这段时间。省略或传 `null` 沿用旧约定的规则，待履行期间预留 60 分钟。
- `POST /v1/commitments/{commitment_id}/reschedule` 传原 `expected_due_at` 与新的
  `due_at`，保留收件人、时区和时长。创建和改期返回 `commitment_id` 和 `due_at`。
- `POST /v1/commitments/{commitment_id}/cancel` 可传 `expected_due_at` 和 `reason`。
  时间冲突时重新读取后再决定是否操作。原日和新日已生成的安排会按变动重新核对。

### 9.3 生活时间轴的两块新摘要（2026-11）

`sections.today_outline` 给出角色当日的计划摘要，`sections.intent_teaser` 展示未来一周
有来源的意向。原有的 `sections.agenda` 继续单独提供登记事项、承诺和目标。
其中的 `plans` 为空时，日程仍可能已生成。各字段见 §11.9。

## 10. 记忆读契约（2026-11 冻结，IA Step 0.5）

适用于 `/v1/memory` 与 `/v1/core-memory` 共 8 个端点。全部要求登录；
`retract` / `supersede` / core `DELETE` 对非本人记录返回 **404**（不返回 403，
避免泄漏 id 是否存在）。端点测试见 `tests/integration/test_memory_api_contract.py`。

本节所有端点的**参数校验失败**——`GET /v1/memory` 的 `limit`/`include`、
`POST /v1/memory` 的 `kind`/`text`/`confidence`/`source_event_ids`、`retract` 的
`reason`（含整个 body 缺失）、`supersede` 的 `text`、core `PUT` 的
`scope`/`priority`——统一返回 `422 invalid_request` 的 `ErrorResponse` 形状
（`{"schema_version":"v1","error":{code,message,retriable,detail,trace_id}}`），
不是 FastAPI 默认的 `{"detail":[...]}`。pydantic 校验失败时，`error.detail`
与 `error.field` 给出字段名、`error.message` 说明该字段不合法；端点级 `LingError`
（`limit` 越界、`include` 非法）仍返回同一种 `ErrorResponse` 形状，但
`error.detail` 为 `null`、`error.message` 是端点自己写的说明；整个 body
完全缺失时 `error.message` 是「请求体 参数不合法」。

约束仍留在 pydantic；`ling.api.error_handlers` 负责把 `/v1` 下的框架错误翻译成统一形状。
`/openapi.json` 与运行时的对应关系如实列举如下：

- `kind`/`text`/`confidence`/`source_event_ids`/`reason`/`scope`/`priority`：
  约束在 pydantic 里，`required`/`pattern`/`minLength`/`maxLength` 与运行时是
  **同一条约束**，生成客户端不会拼出"看起来合法、必被 422"的请求。
- `GET /v1/memory` 的 `include`：允许值
  `enum: ["retracted", "archived", "all"]` 已写进 OpenAPI，与运行时一致。
- `GET /v1/memory` 的 `limit`：范围 `1..200` 只在端点里判定，OpenAPI 只声明
  `integer`、**没有** `minimum` / `maximum`，越界照样 422——见 §10.1。

### 10.1 `GET /v1/memory`

查询参数：

| 参数 | 默认 | 取值 | 说明 |
| --- | --- | --- | --- |
| `limit` | `50` | 整数 `1..200` | 单次最多返回条数，记忆库搜索可从指定位置开始读取 |
| `include` | 不传（`null`） | `retracted` / `archived` / `all` | 显式取回墓碑；其它值 `422 invalid_request` |
| `view` | 不传 | `library` | Web 记忆库使用的附加视图。省略时读取原有记忆条目 |
| `kind` | 不传 | `assertion` / `episode` / `procedure` / `knowledge` / `plan` / `impression` / `material` | 在 `view=library` 中按类型筛选后分页 |

`view=library` 按记录时间列出对话经历、提炼结果和可见资料。经历的 `record_type` 为
`experience`，角色活动为 `self_experience`。感受沿原发言显示作者和发言时间。
知识和有资料依据的做法可返回 `source_url`。承诺记录返回 `plan_state` 和 `due_at`，
区分待履行、到期、取消和提醒投递。素材仅在来源窗口和登记时的授权均可核对时显示。
列表与写操作按当前账号对应的自然人授权。
`extraction` 是最近一次提炼任务的状态与时间，无任务时为 `null`；`done` 只表示任务结束，
是否有现行内容以列表为准。

默认可见集**只含现行记忆**：`retracted=false` **且** `archived_at IS NULL`。
已撤回（`retracted=true`）与已归档（`archived_at` 非空）的行只是**默认不可见**，
数据仍在库里，供证据链与审计追溯——本契约**不删除、不改写**任何行。
旧记忆条目仍可显示 `valid_until` 已过的事实供核对。依赖资料或素材的记录按当前来源
状态筛选，来源失效后退出记忆库。

`include` 的语义是“在默认集合上追加哪一类墓碑”，不是“只查哪一类”：

| `include` | 返回集合 |
| --- | --- |
| 不传 / `null` | 未撤回且未归档 |
| `retracted` | 未撤回 + 已撤回（仍排除已归档） |
| `archived` | 未归档 + 已归档（仍排除已撤回） |
| `all` | 全部行（含同时撤回且归档） |

响应（`200`）：

```json
{ "memories": [ { "memory_id": "mem_...", "kind": "assertion", "text": "...",
                  "origin": "user_statement", "visibility": "subject_private",
                  "confidence": 0.8, "retracted": false, "retract_reason": null,
                  "supersedes": null, "superseded_by": null,
                  "source_event_ids": ["evt_..."],
                  "valid_until": null, "created_at": "2026-11-01T00:00:00+00:00",
                  "archived_at": null } ],
  "limit": 50, "total": 1, "has_more": false, "include": null, "note": "..." }
```

- 既有字段 `memory_id/kind/text/origin/visibility/confidence/retracted/
  retract_reason/supersedes/superseded_by/source_event_ids/valid_until` 名称与含义不变。
- 新增 `created_at`、`archived_at`：ISO-8601（含 UTC 偏移）；无值时为 `null`。
- `total`：当前 `include` 过滤口径下的总行数（不受 `limit` 截断）。
- `has_more`：`total > len(memories)`，即 `limit` 是否截掉了结果。
- `include`：回显请求里的原始值；默认不传时为 `null`。
- 排序：`created_at DESC, memory_id DESC`。`memory_id` 是**稳定次级键**：
  同一 `created_at`（同秒/同微秒）的多行顺序也是确定的，同一查询重复执行
  不会漏行或重复。`total` 与当前页使用同一过滤口径。
- 普通列表按 `limit` 截断。要浏览较旧记录，可使用下方记忆库搜索或导入来源分页。

错误：未登录 `401`；`limit` 非整数、`limit` 越界或 `include` 非法 →
`422 invalid_request`，使用统一 `ErrorResponse` 形状（见 §10 开头），
不是 FastAPI 默认的 `{"detail":[...]}`。（`limit` 的 `1..200` 范围在端点内
判定，OpenAPI 只声明 `integer`、无 `minimum`/`maximum`；非整数由 pydantic
拦。`include` 的三值由 OpenAPI 的 `enum` 声明；非法值仍由端点拒绝，
`error.detail` 为 `null`。）

#### 记忆库搜索与导入来源分页

使用 `GET /v1/memory?view=library&q=杭州%20散步&limit=50&offset=0`，服务端会在当前自然人的可见范围内查询记忆正文和经历摘要。搜索词按空白分隔，每个词都需出现。搜索忽略大小写和全半角差异，`%` 与 `_` 作为普通字符匹配。`q` 最长 200 字符，空白按普通列表处理。

可按来源筛选，`source=astrbot` 同时查两种插件，`astrbot_memory_companion` 和 `astrbot_livingmemory` 分别查询。已核实的同源副本只保留一条，按最初保存的来源显示。来源、对象、会话范围、类型和搜索词可叠加。非零 `offset` 需要至少一项筛选条件。分页使用 `created_at DESC, memory_id DESC` 顺序。

`GET /v1/memory/{memory_id}/source` 在每次访问时重验来源。适用记录可读取原发言或获准的素材描述。
保留外部资料出处的做法通过 `POST /v1/memory` 引用一条 `knowledge:<id>`，并使用资料中的原文。
记录为私人范围，资料过期或失效后退出召回。

搜索与按来源浏览响应仍包含 `memories`、`total`、`limit`、`has_more`、`include`、`extraction`，并回传 `offset`。指定来源时回传 `source`。`total` 是当前过滤下的完整命中数，`has_more` 依据该数和当前页位置。清理进行中返回空列表。改查询或筛选时，客户端从 `offset=0` 开始。

#### 旧记忆导入与经历整理

操作路径和导出范围见[从 AstrBot 导入旧记忆](ASTRBOT-MEMORY-IMPORT.md)。上传接口使用所有者会话，Cookie 请求沿用控制台同源要求。预览不写入记忆，不调用模型。

| 请求 | 说明 |
| --- | --- |
| `POST /v1/memory/import/preview` | 选择来源时返回 `sources`。正常预览返回 `destination`、`accepted`、`sample`、`windows`、`window_id`、`gist_mode`、`can_consolidate`、`confirmation_token`、`expires_at` 和计数 |
| `POST /v1/memory/import/commit` | 携带 `X-Ling-Import-Token`，提交相同文件和范围。返回 `destination`、`imported`、`queued` 和计数。后两项分别是实际入库数和已排队的短摘要数 |

两次请求都使用 `Content-Type: application/x-ndjson`，单个 JSONL、JSON 或 CSV 直接发送原始字节。多文件请求以一行 UTF-8 JSON 清单和一个 LF 开始，随后按顺序紧接各文件的原始字节，不加分隔符。文件名不参与判断。以下函数生成两次请求共用的请求体。

```ts
function importBody(files: File[]) {
  if (!files.length) throw new Error('请选择导出文件')
  if (files.length === 1) return files[0]
  const manifest = { format: 'ling-astrbot-files', version: 1, sizes: files.map(file => file.size) }
  return new Blob([JSON.stringify(manifest) + '\n', ...files], { type: 'application/x-ndjson' })
}
```

- 第一次预览可省略账号。若返回多组 `sources`，选中一组后通过 `X-Ling-Import-Owner-QQ`、`X-Ling-Import-Bot-QQ` 和 `X-Ling-Import-Persona` 重新预览。原生文件确认时分别采用 `destination.qq`、`destination.bot_qq` 和 `source_persona`。LivingMemory 导出未提供旧 Bot 时，旧 Bot 值可为空。单份 Ling 迁移 JSONL 使用文件头指定的账号。
- 同一本人 QQ 有多个合格实例时，预览会返回 `bindings`，每项包含 `id`、`namespace`、`receiver` 和 `account`。按接收账号选择绑定，将所选 `id` 作为查询参数 `binding_id` 重新预览并提交。正常预览返回 `binding_id` 和 `binding_namespace`。切换依据后需要新的预览凭据。
- 可选的 `X-Ling-Import-Library` 标识旧库，同一库保持一致。库名最长 64 个可见字符，库名与旧人格请求头都按 `encodeURIComponent` 编码。不指定库名时使用空字符串。
- `include_group=true` 另选合格的群聊记录。`window_id` 指定接续私聊，使用预览返回的 `windows[].id`。两个参数都放在查询串。只有一个符合条件的窗口时可自动选中。改选后重新预览，确认以最新预览为准。
- `total = accepted + duplicates + skipped`，确认后用 `imported` 替代 `accepted`。`formats` 按格式统计文件数，`incomplete` 提示数量不符的类别。`scope_counts` 和 `scope_skip_reasons` 分范围统计，`skip_reasons` 只列非零项。`sample` 最多 12 条，每条最多 400 字符。
- `experiences` 和 `needs_model` 分别表示可直接整理的短摘要和需要另行确认的长摘要。`changed` 提示同源正文差异，`speaker_links` 和 `linked_sources` 分别表示人物关联和同源编号。`inherited_forgets` 是同源编号中沿用遗忘选择、只增加无正文标记的数量。`withdrawn` 表示因来源限制、替换或已知遗忘关系需要停用的旧记录。不得把这些计数与新增条数相加。
- 无需写入时，确认凭据和过期时间均为 `null`。即使没有新增，仍可确认补充关联或停用旧记录。凭据有效期为 15 分钟，绑定文件内容和顺序、会话用户、账号绑定、目标、范围、受影响的旧记录、遗忘代次和保留策略。重复提交不会再新增同一来源。若收到 `409 preview_invalid`，先重新预览。

| 跳过原因 | 含义 |
| --- | --- |
| `invalid_record`、`unsupported_memory` | 记录不完整、超出单条限制或类型不支持 |
| `outside_private_pair`、`group_not_selected` | 身份、会话或人格不匹配，或未选群聊 |
| `inactive`、`not_reviewed`、`restricted`、`forgotten` | 已失效、待审核、受来源权限限制或已遗忘 |
| `not_yet_valid`、`expired`、`retention_expired` | 尚未生效、超过原有效期或超过 Ling 保留期 |

错误沿用统一响应。身份未确认、清理中等冲突返回 409。编码、文件格式、长度或数量校验失败，或找不到匹配的私聊来源时返回 422。反代拒绝过大的上传时可能收到 413。

**整理与核对**使用当前登录账号的可见范围。下表的路径前缀均为 `/v1/memory`。整理任务和修改请求使用同源写入规则。

| 接口 | 说明 |
| --- | --- |
| `GET /gists/history?window_id=…` | 读取批次状态、`messages` 与 `imports`。后者含候选私聊、`eligible`、`covered`、`needs_window`、`needs_model`、`model_characters`、`section_length`、`model`、`scope_ref` |
| `POST /gists/history` | `{"action":"start","scope":"imports","window_id":"…"}` 仅补齐可直接整理的导入记录。`scope` 还可取 `messages` 或默认值 `all`。暂停、继续或停止后续批次时传 `action=pause\|resume\|cancel` 和原 `run`。`projected` 计已直接整理数，`queued` 计已排队数 |
| `GET /gists/imports/{memory_id}?window_id=…` | 查看单条摘要的状态、可选私聊、处理范围和已有经历 `items`。多窗口时可按提示选择后重查 |
| `POST /gists/imports/{memory_id}` | 传 `window_id` 和单条预览的 `scope_ref`。长摘要另传模型确认字段 |
| `GET /gists/{id}?revision=…` | 查看大意和 `related`，从 `via` 和 `label` 判断关联依据。可用 `GET /gists/{id}/source/{position}?revision=…` 核对来源。位置从 0 开始，旧摘要角色为 `archive`。可选的 `span` 是按 Unicode 码点计数、左闭右开的原文区间 |
| `GET /gists/{id}/review?revision=…&q=…` | 从一段导入经历查找同私聊的独立经历，返回候选和接收模型。候选的 `review_state` 仅对应两段当前版本，可为 `pending`（处理中）、`interrupted`（上次未完成）、`empty`（未建立关联）或 `reviewed`（有整理结果）。没有相应记录时省略 |
| `POST /gists/{id}/review` | 传 `revision`、`other_id`、`other_revision` 和模型确认字段。返回 `state=pending` 或 `reviewed` |
| `POST /gists/{id}` | 详情含 `can_unmerge=true` 时可传 `{"action":"unmerge","revision":1}` 分开保留误合并的两段经历。限导入对照产生的首次合并或更新，且两段仍可读。操作移除该合并结果，保留两段原经历 |
| `GET /recall-debug/windows` | 返回可模拟的本人私聊、`gist_mode` 与注入条数上限 `budget` |
| `POST /recall-debug` | `{"scope":"private","window_id":"…","query":"还记得那家旧书店吗？"}` 按所选私聊模拟召回，返回 `hits` 和 `rendered_evidence`。经历大意（`kind=gist`）的 `has_archive` 表示是否含导入依据。`diagnostics.gist_candidates` 为大意候选数，`episode_fetched` 单独统计原话。群聊模拟不接受私聊窗口 |

长摘要和两段经历比较均需明确确认目标模型，传入预览中的 `model.model_ref` 作为 `model_ref`，并传 `allow_model_transfer: true`。批量处理长摘要还必须传对应窗口的 `imports.scope_ref`。默认不发送长摘要。未确认返回 403，接收方、来源版本或范围已经变化时重新预览。短摘要可直接整理，不传模型确认字段。

#### 记忆星图

`GET /v1/memory/graph` 按当前登录主体和时间范围读取。可用 `from_at` 和 `to_at` 指定左闭右开的时间范围。星图分两步加载。

1. `part=events` 返回事件页和总数，默认每页 100 件，最多 200 件。此时归属未知。收到 `snapshot` 时，后续分页和星云查询沿用它及相同的时间范围。
2. `part=themes&atlas=true` 返回该范围的星云及 `points`。每个元素为 `[事件编号, 时间, 标题]`，也包含没有归属的记忆。经历大意使用本人时区的提及日期，来源汇整使用事件起始时间。省略 `atlas` 时沿用只返回主题的格式。清理中没有全图索引。

星云按 `summary_origin` 区分依据。按经历展示阶段印象（`period_gist`）和明确后续（`followup`），按对象展示共同对象（`shared_object`），按话题展示有依据的名称或标签（`shared_topic`）以及时期关键词汇整（`topic_compilation`）。同一事件可以出现在多组 `event_ids` 中，计数按事件编号去重。年份和月份用于定位。

`GET /v1/memory/graph/themes/{theme_id}` 在相同的时间范围内重新核对成员。传 `include_sources=false` 可省去成员的来源正文，保留来源数量。点开单件记忆时再请求 `GET /v1/memory/graph/events/{event_id}`。快照只固定浏览范围，每次读取都按当下权限和来源状态核对。响应禁止缓存。

### 10.2 记忆写端点

| 方法 | 路径 | 成功响应（`200`） | 关键错误 |
| --- | --- | --- | --- |
| POST | `/v1/memory` | `{memory_id}` | `source_event_ids` 为空 / `kind` 非 `episode\|assertion\|procedure` / `origin=model_inference` / 非法 `origin` 或 `visibility` → `422 invalid_request`（**不再 500**，且为统一 `ErrorResponse`） |
| POST | `/v1/memory/{memory_id}/retract` | `{memory_id, retracted:true}` | 不存在或非本人 `404`；`reason` 缺失/空串/超过 500 字符 → `422 invalid_request`（统一形状）；重复撤回幂等返回 `200` |
| POST | `/v1/memory/{memory_id}/supersede` | `{memory_id: 新id, supersedes: 旧id}` | 不存在或非本人 `404`；旧行被置 `retracted=true` 且 `superseded_by=新id`，新行 `supersedes=旧id` |
| POST | `/v1/memory/forget` | `{tombstone_id, generation, events_cancelled, state}` | 无 body；只清当前 subject；主体不存在 `404`。**这是真删的请求阶段**（见 10.2.1） |

#### 10.2.1 `POST /v1/memory/forget`：真删（两段式）

2026-11 起 `forget` 不再软清除。原软清除（撤回/归档/停用/失效、原文仍在
`memories.text` 里、`?include=all` 还能读回来）与用户原话「真删：原文和派生
数据都从库里清掉」直接冲突，已按后者改写。

响应字段：

| 字段 | 含义 |
| --- | --- |
| `tombstone_id` | 本次清理的墓碑 id（`purge_…`）；查进度用它 |
| `generation` | 该 subject 递增后的遗忘代次（从 1 开始，单调递增） |
| `events_cancelled` | 本次取消并脱敏的在途事件数 |
| `state` | **恒为 `pending`**：描述墓碑此刻的状态，不是"已经删完了" |

`state=pending` 不是失败也不是"没删"。请求阶段（同步）已经封住了读写：

- 代次 +1 ⇒ 此前入队、此后才跑的记忆提取一律作废（含已经被认领的
  `in_flight` 事件——改状态抓不住它们，只有代次能）；
- 在途事件置 `cancelled` 且 payload 换成 `{"purged": true}`；
- 读侧硬门：`GET /v1/memory`、`GET /v1/core-memory`、`GET /v1/awareness`
  全部返回空，召回（`MemoryService.recall`）返回空结果——**这一步之后，
  下一轮对话就不会再提到那些事了**，即使物理删除还没跑；
- 墓碑与清理任务在同一事务里落库（`outbox_events.topic=memory.purge`），
  所以"墓碑存在 ⇒ 清理任务必然存在"。

清理阶段（后台 worker）**物理删除**这些表里该 subject 的行：

| 表 | 为什么算"记忆" |
| --- | --- |
| `memories` | 提炼后的断言正文，就是"你记住的关于我的事"本身 |
| `memory_episodes` | 叙事化摘要，含用户原话的转述 |
| `core_memories` | 称呼/边界/禁忌正文（每轮常驻） |
| `awareness_items` | 跨会话事实投影（第三人称转述） |
| `memory_embeddings` | 向量能从语义反推内容，是派生数据 |
| `memory_entities` | 关联行暴露"这条记忆关于谁" |
| `entities` | `name`/`aliases` 是从原话抠出来的对象名（"我妈""家里那条狗"） |
| `memory_retrieval_logs` | `query` 列**就是用户原话** |
| `media_evidence`（`subject_id` 非空时） | `description` 是对用户图片/视频的文字化 |
| `knowledge_items`（`owner_subject_id` 非空时） | `source_kind=user_statement` 的 `claim` 是用户自述 |
| `prompt_snapshots` | `payload` 是**整份实际发给模型的 messages**，即用户原话的完整副本 |

另外两处**脱敏但不删行**：

- `outbox_events.payload` → `{"purged": true}`（含 `subject_id` 为 NULL 的历史行，
  按 payload 里的 `subject_id` 匹配）；
- `relationship_events.note` → `NULL`（它等于 `user_text[:200]`；行本身是
  熟悉度/信任度投影的可重算来源，删了就再也算不回来）。

**明确不删**：`messages`（对话记录不等于记忆，删它会把"忘了我"变成"清空聊天"）、
`window_contexts` / `handoff_capsules`（对保留中 messages 的摘要）、
`speech_segments`（她自己的语音）、`owner_subject_id IS NULL` 的公共知识。

完成后墓碑置 `done` 并记下各项计数。

前端应该：

1. 点完删除立刻按"已清空"渲染列表（服务端读侧已经这么做），**不要**因为
   `state=pending` 就显示"失败/还在删除中"；
2. 需要给用户一个"彻底完成"的确认时，轮询 `GET /v1/memory/purge/status`，
   等 `state=done`；
3. `state=failed` 才算异常：此时数据没删干净，读侧**仍然**返回空（失败不放行），
   后台会自动重试。

#### 10.2.2 `GET /v1/memory/purge/status`

返回当前 subject 最近 5 条清理记录（新→旧）：

```json
{
  "items": [
    {
      "tombstone_id": "purge_ab12…",
      "state": "done",
      "requested_at": "2026-11-09T05:12:00+00:00",
      "completed_at": "2026-11-09T05:12:03+00:00",
      "memories_deleted": 128,
      "episodes_deleted": 41,
      "core_deleted": 3,
      "awareness_deleted": 6,
      "embeddings_deleted": 128,
      "entities_deleted": 17,
      "retrieval_logs_deleted": 240,
      "events_cancelled": 2,
      "events_scrubbed": 96,
      "error_code": null
    }
  ],
  "note": "…"
}
```

`state` 取值：`pending` / `running` / `done` / `failed`。**只有 `done` 代表
物理删除真的完成了。** `error_code` 是失败原因码（不是异常正文——异常里常常
带着被删数据的片段）。

响应里**不含任何被删内容**：墓碑表本身不存正文，这里也不额外拼文本。
`retrieval_logs_deleted` 单列一项，因为 `memory_retrieval_logs.query` 存的是
**用户原话**，是"原文真的清掉了吗"的直接证据。

媒体描述 / 私有知识 / 提示词快照 / 关系事件 `note` 这四类的计数**不在这个
响应里**（墓碑只有上面这几列），它们进的是 `memory_purged` 审计事件的
`attributes`（`media_evidence_deleted` / `knowledge_items_deleted` /
`prompt_snapshots_deleted` / `relationship_notes_scrubbed`）与 worker 日志。
要查"那几类清了多少"请看审计，不要指望状态端点——它只报墓碑上有的列。

`GET /v1/memory` 与 `GET /v1/core-memory` 在清理进行中（`pending`/`running`/
`failed`）返回空列表、`total=0`，与"物理删除完成后"看到的样子一致；
`GET /v1/awareness` 同样返回空 `items`（`scope="purge_pending"`）。

### 10.3 `GET /v1/core-memory`

响应 `items[]` 在既有 `core_id/label/text/priority/scope/origin_kind`
之外新增：

- `created_at`、`updated_at`：ISO-8601（含 UTC 偏移），来自 `core_memories`
  表；无值时为 `null`。

列表仍只含 `active=true`，按 `priority ASC, label ASC` 排序，每 subject
上限 20 条。查询带硬 `LIMIT 20`，响应 `limit` 字段回显 `20`——两者一致，
即使历史/并发数据超过 20 条也不会“回显 20 却返回 21 条”。`PUT /v1/core-memory`
同 label 覆盖并重新激活；`scope` 非 `private|group|global`、超过上限 →
`422 invalid_request`（统一 `ErrorResponse` 形状）；`DELETE /v1/core-memory/{id}`
是软删除（`active=false`），不存在或非本人 `404`。

`PUT /v1/core-memory` 的 `200` 响应回**完整记录**，字段与列表行完全一致：
`{core_id, label, text, priority, scope, origin_kind, created_at, updated_at}`
——写完不必再 `GET` 一次就能刷新优先级/作用域/时间戳。

`created_at` / `updated_at` 必须与 `core_memories` 表逐字相等，返回“当前时间”
占位不算满足契约。

## 11. 生活时间轴（只读，2026-11 新增）

设计依据：`docs/DREAM-SCHEDULE-DESIGN.md` §7（用户可见性与可观测性）与 §9 阶段 5。
实现：`src/ling/api/routes/life_timeline.py`；契约：`contracts/v1/LifeTimelineOut.schema.json`。

`GET /v1/life/timeline` 把**已经存在**的表（`day_plans` / `schedule_segments` /
`schedule_intentions` / `activities` / `scene_commits` / `dream_reports`）投影成
一天的视图。它**不生成、不重排、不调模型**，也**不写任何表**。

### 11.1 查询参数

| 参数 | 默认 | 取值 | 说明 |
| --- | --- | --- | --- |
| `date` | 当前登录者时区的今天 | `YYYY-MM-DD` | **展示日**（不是角色计划日）；格式非法由 pydantic 返 `422` |

时区**一律由服务端解析**（`settings/user_preferences.py`：DB 偏好 >
`LING_USER_TIMEZONE` > `Asia/Shanghai`）。前端**不要**用浏览器本地时区再判一次
"今天"，也不要自己把 `start_at` 归日。

### 11.2 双时区：展示侧与角色侧

同一个响应里给两套窗口，因为**"你看到的今天"和"她的今天"可以是不同的时间区间**：

| 字段 | 含义 |
| --- | --- |
| `display_date` | 这次请求的展示日（用户时区） |
| `display_timezone` / `display_timezone_source` | 用户时区的生效值与来源（`preference` / `env` / `default`） |
| `display_window_start_at` / `display_window_end_at` | 展示日的 UTC 半开区间 `[D 00:00, D+1 00:00)`（**用户**时区） |
| `actor_timezone` / `actor_timezone_source` | 角色规范时区（owner subject 的同一套解析）与来源 |
| `plan_day` | **角色**计划日（角色本地午夜日）——展示窗口起点落在哪个计划日 |
| `plan_window_start_at` / `plan_window_end_at` | 该计划日的 UTC 半开区间（**角色**时区） |
| `outline_due_at` | 生成到期时刻：`plan_day − 1` 角色本地 21:00 的 UTC 瞬时 |
| `generated_at` | 当前计划行最后修改时间（`day_plans.updated_at`）。失败标记等操作也会更新它 |
| `last_model_outline_at` | 该角色所有计划日中，最近一次实际提交模型大纲的时间。没有可确认的提交时为 `null` |

只有主人可读最后修改时间和模型大纲提交时间。两者都不能用来判断某项活动已经开始。
遇到夏令时切换，当天窗口可能是 23 或 25 小时，按响应中的边界展示。

**当天打算与稍后再想**随这一份时间轴返回。两个字段各为至多 120 字的文本或 `null`，只向主人提供内容。

- `day_focus` 是与当前主安排和可用来源相符的打算。角色可以留白。仅细化步骤时仍可保留当天打算。
- `revisit_note` 是角色想在某个时刻或某餐有进食记录后再考虑的事。条件满足只会触发重新评估，不代表已经执行或答应了某事。

当复看结束、暂停或依据失效时，提示及只为这次复看写下的打算会收起，独立有效的打算可继续保留。
客户端每次读取时都要用本次值替换旧值，包括同一版日程中字段变空的情况。

### 11.3 状态：`state` 与 `plan_state`

`plan_state` 是库里 `day_plans.state` 的原值（`pending` / `ready` / `degraded`；
没有计划行时 `null`）。`state` 是给界面用的投影，**六种必须分别处理**：

| `state` | 含义 | 界面该说什么 |
| --- | --- | --- |
| `empty` | 这一天没有计划行 | "这一天还没有安排" |
| `pending` | 行已建、还没生成（例如 21:00 到期前） | "还没生成" |
| `ready` | 模型或规则大纲已提交 | 正常展示 |
| `degraded` | 内容是**规则兜底**（模型不可用/输出被拒收） | "来自规则兜底"，并把 `last_error_code` 作为原因 |
| `failed` | 最近一次生成**失败**（行仍是 `pending` 且带原因码） | "生成失败" + `last_error_code` |
| `unavailable` | 这一次**读取出错** | "暂时无法读取" + 重试；**不是**"没安排" |

`degraded_late` / `needs_review` 是 `last_error_code` 里的**原因码**，不是新的
`day_plans.state` 枚举值。`unavailable` 仍返回 `200`（时区字段照常给出），
因为界面必须能分辨"没安排"和"读不到"；`401` 只用于未登录。

### 11.4 `segments[]`：计划层（父子段都在）

顶层 `day_focus` 为角色给自己留下的一句话，仅主人可看，最多 120 字。她可以留空。
日历、约定或依赖的记录发生变化后，过时的取舍不再展示。这个字段不能证明活动已开始。

每条：`segment_id`、`plan_id`、`plan_day`、`parent_id`、`layer`（`block|hour|minute`）、
`is_leaf`、`status`（恒为 `current`）、`revision`（创建它的计划版本）、`source`
（`model|rule|baseline|user`）、`anchor_kind`（`''` 可变 / `sleep` / `commitment`）、
`commitment_level`（`tentative|confirmed`）、`place_id`、`title`、
`start_at` / `end_at`（**原始**区间）、`display_start_at` / `display_end_at`
（**裁剪到展示日窗口**后的区间）、`continues_from_previous_day` /
`continues_next_day`。

角色实际睡眠和小休另见段上的 `rest_periods[]`，只向 `role=owner` 提供。
每条含 `kind`（`sleep` 或 `rest`）和实际 `started_at`。进行中的 `ended_at` 留空，
`valid_until` 只表示本次状态的有效期，到期要重新读取。结束后的 `ended_at` 是记录的
结束时刻，`valid_until` 为空，`interrupted` 区分中途唤醒或停止。一次跨午夜的睡眠可
在相邻两天保留同一组原始时间，汇总时只计一次。空数组表示没有可展示的记录。
如果同一响应的 `facts[]` 里也有对应的模拟活动，休息记录的 `activity_id` 指向它。
一次小休只记一次，原计划留在计划层。该时段内另有喝水动作或独立工具回执时，仍分别记录。
总览摘要不含活动明细，休息记录不提供这项关联。

未来时段可以显示「预计休息」。时段开始后，有记录时显示入睡、小休或醒来的实际时间，
缺少记录时仅显示原安排。时钟到点不能证明确实入睡。用户输入和角色写下的原文原样保留。

- 查询条件是**相交**（`start_at < window_end AND end_at > window_start`），不是
  "按 `start_at` 归到某一天"：23:30–00:30 的段在两天各自被裁剪成
  `[23:30,24:00)` 与 `[00:00,00:30)`，并分别带 `continues_next_day=true` /
  `continues_from_previous_day=true`。**裁剪值不是段的真实起止**，`start_at` /
  `end_at` 才是。
- 父子段都会返回（前端要能折叠层级）。子段的 `parent_id` 指父段。
- `plan_day` **逐段给出**：跨午夜的段属于前一天的计划，这个值与顶层 `plan_day`
  可能不同。前端不要用 `start_at` 反推归属日。
- 已替代（`superseded`）的段**不返回**（它们与当前段在时间上重叠），只由顶层
  `superseded_segment_count` 计数——用来标"计划改动过"。
- `anchor_kind=sleep` 表示为休息预留的时段。是否开始睡觉要核对实际记录。

#### 身体详情与模拟睡眠

仅主人账号可以访问 `GET /v1/life/body`。响应不缓存。`timezone` 为角色作息时区，
`sleep_sessions[]` 按最近一次入睡倒序列出最近七个本地日的记录，归入醒来日
（仍在睡时归到当前日）。同一就寝时段内明确续睡的记录合并展示。闭目小休、
尝试失败、已撤回或失效的记录不计入睡眠。昨晚的主睡还会提供 `recap_day`，
供当天摘要使用。即使在午夜前已醒，次日仍可回顾，时长只计入原来的归属日。

| 字段 | 含义 |
| --- | --- |
| `id`、`kind`、`day` | 首段记录 ID、主睡 `main` / 小睡 `nap` / 打盹 `doze` / 补觉 `catch_up`、归属日 |
| `summary`、`feeling` | 自然语言经过与可空的醒后自述。自述异步生成，未生成时只显示经过 |
| `started_at`、`through`、`ended_at` | 开始、已记录到的时刻、实际结束时刻。未结束时最后一项为 `null` |
| `sleep_seconds`、`awake_seconds`、`longest_seconds`、`awakenings` | 实睡、间隙、最长连续睡眠的秒数，以及中途醒来的次数 |
| `interrupted`、`wake_reason` | 最后一段是否中断及来源。手动 `owner`、轻唤 `gentle`、即时响应 `immediate`、来电 `call`，无来源为 `null` |
| `stages[]` | 每段含 `started_at`、`ended_at` 和 `stage`。浅睡 `N1` / `N2`、深睡 `N3`、快速眼动 `REM`、确认的清醒间隙 `W`、已睡但未分期 `S` |

分期只模拟已过去的时间。中途醒因已知时，对应的 `W` 段还提供 `wake_reason`。
通过 `POST /v1/life/body` 的 `action=profile` 保存
`profile.sleep_stages`，默认开启，修改只影响新入睡的片段。历史时长不补造分期。
所有操作带上当前的 `generation`。轻声叫醒用 `action=gentle_wake`，每次新尝试提供
独立的 `stimulus_id`，重试复用同一个值。`wake_result` 可为 `awake`、`stirred`、
`asleep` 或 `unknown`。只有 `awake` 结束这次睡眠。直接结束休息用 `action=interrupt`。
若记录已经变化，收到 HTTP 409 时先重新读取。

### 11.5 `facts[]` 中的活动与选择

每条包含 `activity_id`、`kind`、`state`、`origin`、`evidence_kind`、`started_at`、
`ended_at`、`place_id` 和 `scene_valid_until`。双方都可见且关联有效时才会给出
`schedule_segment_id`。同一时段可能先产生一次选择，再产生一条独立的工作记录。
`state` 除了 `running`、`paused`、`completed` 和 `failed`，还可能是日程机会的
`proposed` 或 `cancelled`。不能把 `facts` 的长度直接当成做过的事的数量。

| `schedule_outcome` | 如何理解 |
| --- | --- |
| `null` | 独立活动，按它自己的状态和回执判断 |
| `pending` | 尚未选择。时段过去后仍无回执，只能说明执行未确认 |
| `elapsed` / `skipped` | 时段已过或她明确略过了这一次 |
| `delegated` | 转去执行其他行动，结果看对应的工作或工具回执 |
| `simulating` | 已选择并开始模拟。只有对应场景仍有效时才显示正在进行 |
| `simulated` | 这段模拟已结束，只确认参与，不推断产生了计划里的成果 |
| `unverified` | 现有依据不足，或关联已失效，不能据此声称做过 |

`evidence_kind=clock_only` 只证明时间到了。`simulated_outcome` 记录模拟中的经过。
外部事实需要 `observed` 或 `user_confirmed` 等实际依据。`scene_valid_until` 只挂在
当前仍有效的对应活动上，到期需要重新读取。仅凭 `state=running` 不能断定她此刻在做什么。

`simulation_name` 给出可展示的活动类别。原题「打算去河堤散步，看看水鸟」可保留在
计划里。模拟散步已结束时，活动一栏写「散步」，看到水鸟需要单独的依据。
`body_actions[]` 逐条给出 `occurred_at` 和 `description`，只包含展示日内已核实的
模拟动作。例如同一顿早餐可有「08:05 喝了水」和「08:08 吃了一部分」两条记录。
时段跨午夜时，每个动作只出现在对应的展示日。活动后来暂停、取消或失败，
已经核实的具体动作仍可保留。此时整项进展仍待核实，不能把喝水写成完成了整理工作。
撤回动作后不再显示。休息起止见 §11.4。

只有 `role=owner` 的账号可获得具体身体动作和顶层 `body_generation`。其他账号的
动作数组为空，版本为 `null`。同步读取时间轴和 `/v1/life/body` 时，若两边均有版本号，
将 `body_generation` 与身体响应的 `generation` 比较，补读版本较早的一侧。
某次动作被撤回后，旧响应不能再用于显示它仍然有效。

`GET /v1/activity` 的 `current` 和 `history[]` 也使用 `simulation_name` 与
`schedule_outcome` 展示活动。例如只喝过水的用餐时段统一标为「日常活动」。
公开的日程仍可显示已结束，但取自身体动作的 `completion_evidence` 只给
`role=owner`，其他账号此字段为 `null`。独立的公开工具回执保留原文。

### 11.6 `intents[]`：未来 7 天的意向（不是日计划）

每条：`intention_id`、`target_start_day`、`target_end_day`、`state`、`source_kind`
（`model|user|actor|recurrence`）、`visibility`、`priority`。

窗口是角色计划日 **D+1 … D+7**（闭区间），最多 20 条，按状态、优先级、
目标日和 ID 排序。`horizon_unplanned=true` 仅标识意向列表。`state=confirmed`
表示已确认目标或日期，具体时段与当天的生成状态以对应日期的时间轴为准。

### 11.7 `dream`：梦卡片（模拟叙事）

`{status, origin, visibility, title, narrative, restricted}` 或 `null`。
`null` 表示没有可供当前账号查看的梦卡片。若卡片标有 `restricted=true`，不得展示正文。

- 库里固定 `origin=simulated`、`visibility=actor_private`；
- 非 owner 不查询梦记录，返回 `dream=null`；
- `sleep_date` 取角色计划日（醒来所在的角色本地日）。

### 11.8 受众裁决与 `hidden_*` 计数

`visibility=actor_private` 的**段、活动、意向**与**梦**只对 owner 返回正文。
owner 的判定：`role=owner`，或登录账号绑在 owner 的 subject 上。
`visibility` 为 `null` 的旧段表示"未知"，**不猜**成私有（按可见处理）。

| 字段 | 含义 |
| --- | --- |
| `has_private_content` | 这次响应里有内容被受众裁决隐藏 |
| `hidden_segment_count` | 被隐藏的当前段数 |
| `hidden_fact_count` | 被隐藏的活动数 |
| `hidden_intent_count` | 被隐藏的意向数 |
| `dream.restricted` | 梦有记录但正文被隐藏 |

非 owner 不返回私有部分的存在性。计数为零，`has_private_content` 为假，
不可据此推断是否有私有安排，亦不能把视图中的空白当作可约时间。
私聊产生的承诺按当事人隔离。即使是主人，也不能读取别人的约定内容。
实际休息记录、具体身体动作与身体版本均要求账号具有 `owner` 角色，
与 `/v1/life/body` 的权限一致。仅绑定到相同主体的账号不能读取这些字段的内容。

### 11.9 `GET /v1/dashboard` 的两块新摘要（与旧 `agenda` 并列）

`sections.agenda` 的语义**一点不改**（"最多几件小事"：计划/承诺/目标）。
另加两块：

**`sections.today_outline.data`**（`TodayOutlineOut`）

| 字段 | 含义 |
| --- | --- |
| `state` | 同 §11.3（`empty`/`pending`/`ready`/`degraded`/`failed`/`unavailable`） |
| `display_date` / `display_timezone` | 你的今天（展示时区） |
| `plan_day` / `actor_timezone` | 她的今天（角色时区）——两者可以不是同一天 |
| `items[]` | 最多 3 条 `{segment_id, relation, title, source, anchor_kind, start_at, end_at, rest_periods}`。标题来源和休息记录与时间轴共用 §11.4 的语义和权限 |
| `note` | 一句纯文本状态说明（空态/降级/失败各不相同） |

`now` 表示覆盖此刻的计划段，`next` 是下一条普通计划或预计睡眠，
`anchor` 是即将开始的已确认约定。普通计划选最细的时段，固定约定与睡眠
即使标记为非叶段也会展示。已结束的时段不参与摘要。`ready` 且无 `now`
表示日程已生成，当前没有可展示的计划段。实际活动另见 `sections.activity`。

摘要和设备预期先按查看者过滤时段，子段继承父段的隐私范围。
私人日历只对主人可见。源自个人承诺的时段只向该承诺对应的主体返回，
并复核承诺是否仍有效。

**`sections.agenda.data.appointments`** 仅向主人展示当天尚未结束的手录约定，按
查看者的本地日截取，最多 5 项。每项包括 `plan_id`、`title`、`start_at`、`end_at`。
当天的日程尚未生成时也可展示。已出现在本次摘要中的同源约定会去重。
月历仍可查看完整记录。

**`sections.intent_teaser.data`**（`IntentTeaserOut`）

| 字段 | 含义 |
| --- | --- |
| `horizon_unplanned` | 兼容字段，`true` 表示此处只列意向 |
| `items[]` | 最多 2 条：`{intention_id, title, target_start_day, target_end_day, state, source_kind}` |
| `note` | 可选说明，无补充信息时为 `null` |

只给**有来源**的意向（`source_ref` 非空）；`proposed` 候选不会因为上了首屏
就升级。两个区块各自独立标 `status`（`ok`/`empty`/`unavailable`），一块失败
不影响整页。

### 11.10 聊天侧复用同一投影

聊天按当前受众能读到的记录区分时间。未来的计划可以说「打算九点吃早餐」。
已经过去却只有安排时，可以说「原来留了九点吃早餐」。有可见的模拟散步记录时，
可以说明散步已结束。只有活动和对应场景都仍有效，才能表示此刻正在进行。
这些例子说明记录能支持的范围，实际措辞由角色决定。网页上的主人权限不随聊天转交。
`tentative` 不能说成约好，`confirmed` 必须附来源。梦只有用户明确问且受众允许时，
才以「模拟梦景」呈现。


### 11.11 月历与固定日程

所有者通过 `GET /v1/life/calendar?month=YYYY-MM` 查看当月预约、班表、课表、临时调整和冲突。
新建或修改班表、请假、调课及撤销时，先请求 `POST /v1/life/calendar/schedules/preview`，
核对原日与目标日，再携带预览令牌请求 `POST /v1/life/calendar/schedules/apply`。
固定日程表示已确认的时间要求。是否出发或到场单独记录。

[月历接口与示例](API-CALENDAR.md)列出了完整请求、单双周和轮班规则、单次调整、重试和兼容方式。

## 12. 「查看本次提示词」（只读，2026-11 新增）

对话页里她发出的每条消息可以展开"这次她看到的上下文"：**这一轮真正发给模型的
messages** + 每一段属于哪个语义块。用来回答"她为什么这么说 / 为什么没接上话"。

只读、owner 限定。非 owner 与消息不存在返回**逐字节相同**的 404（只差每次请求
各自的 `trace_id`），不泄露"这条消息存在但你没权限"。

### 12.1 `GET /v1/messages/{message_id}/prompt`

```json
{
  "schema_version": "v1",
  "state": "available",
  "message_id": "msg_...",
  "turn_id": "turn_...",
  "created_at": "2026-11-08T03:00:00+00:00",
  "expires_at": "2026-11-15T03:00:00+00:00",
  "model": {
    "schema_version": "v1",
    "provider_id": "fake",
    "model_id": "deterministic",
    "profile": "dialogue.fast",
    "config_revision": 12,
    "source": "explicit"
  },
  "token_total": 18234,
  "truncated": false,
  "dropped_items": 0,
  "sections": [
    {
      "schema_version": "v1",
      "key": "system",
      "label": "人设与规则",
      "role": "system",
      "tokens": 4210,
      "collapsed": false,
      "items": [
        {"schema_version": "v1", "index": 0, "role": "system", "content": "……",
         "tokens": 3810, "sender": null, "at": null, "truncated": false,
         "lane": "persona"}
      ]
    },
    {
      "schema_version": "v1",
      "key": "history",
      "label": "之前的对话",
      "role": "mixed",
      "tokens": 5120,
      "collapsed": true,
      "items": [
        {"schema_version": "v1", "index": 12, "role": "user",
         "content": "阿岚：昨天说的那件事", "tokens": 18, "sender": "阿岚",
         "at": "2026-11-07T15:20:00+00:00", "truncated": false, "lane": "history"}
      ]
    }
  ],
  "note": null
}
```

| 字段 | 含义 |
| --- | --- |
| `state` | `available` / `expired` / `unavailable`，见 §12.2。**三态不可合并** |
| `message_id` / `turn_id` | 这条消息与它所属的轮次（快照一轮一份，`turn_id` 唯一） |
| `created_at` / `expires_at` | 快照写入时刻 / 保留期截止（写入 + **7 天**） |
| `model` | 这一轮**实际解析到**的模型（与设置页"实际生效"同一份结论）。`source` 为 `explicit` / `slot` / `inherited` / `legacy_fallback` / `unavailable` |
| `token_total` | 这一轮**实际发出去**的 token 估算总量。**截断时它仍包含没存进 `sections` 的部分**，所以不必等于 `sum(sections[].tokens)` |
| `truncated` | 快照超过 256KB 被截断（见 §12.4） |
| `dropped_items` | 因超限没存进快照的条目数（`truncated=true` 时 > 0） |
| `sections[]` | 按语义块分组的内容，顺序固定（见 §12.3） |
| `note` | 一句纯文本状态说明（`expired` / `unavailable` 时解释原因，可空） |

`items[].index` 是**真实 messages 数组里的下标**，不是序号。截断后会出现跳号
——跳号正是"中间被丢掉了"的证据，前端**不要重新编号**。

### 12.2 三种状态

| `state` | 含义 | 前端该怎么说 |
| --- | --- | --- |
| `available` | 快照在保留期内，`sections` 是真正发出去的内容 | 正常展示 |
| `expired` | **曾经有过**快照，但已过保留期 / 正文已被清理任务清空。元数据（时间、模型、`token_total`）仍在，`sections` 为空 | 「提示词已过保留期（7 天）清理」——不是"没存过" |
| `unavailable` | **从来没存下来**（捕获失败，或这条消息早于该功能） | 「这次没有保存提示词」 |

`available` 之外的情况**一律 200**（不是 404）：消息本身存在，只是内容没了。
只有"消息不存在 / 不属于你"才是 404。

### 12.3 `sections[]` 的 key 与 label

`label` 由服务端给出，**前端直接显示，不要在前端再翻译一遍**（两处各写一份，
改文案时只有一边生效）。顺序也是服务端固定的：

| `key` | `label` | 里面是什么 |
| --- | --- | --- |
| `system` | 人设与规则 | 人设、边界、此刻的场景、表达方式（system 车道） |
| `persona` | 人设 | 人设本体（如果单独注入） |
| `memory` | 记忆与关系 | 检索到的证据、核心记忆、知识库、短记忆、关系、自我状态 |
| `plan` | 计划与目标 | 与"打算做什么"有关的目标 |
| `media` | 媒体 | 图/语音/视频的描述（"她是不是假装看过"就看这块） |
| `summary` | 更早的对话（摘要） | 已滚出原文窗口的早期对话 |
| `history` | 之前的对话 | 最近的原文消息（`collapsed=true`，默认折叠） |
| `input` | 这次她收到的 | **这一轮**用户说的那句 |
| `other` | 其他注入 | 没登记进映射表的新车道（仍然看得见，只是没归组） |

块归属由**编译器在装配那一刻**标注（车道 → 分组是服务端一张显式表），不是
事后按正文猜的。所以"历史块里的条数"就等于编译时真正喂进去的历史条数。

`sections[].role`：组内所有条目同角色时就是那个角色；历史这种 `user`/`assistant`
交替的为 `mixed`（不挑代表角色，免得读者误判这一段的结构）。

`items[]` 上：`sender` 只有群聊历史才有（"这条是谁说的"）；`at` 是那条消息的
时间；`truncated` 表示**这一条**正文被截过（与整份快照的 `truncated` 是两件事）；
`lane` 是原始车道名（排查"这块到底是谁注入的"用）。

### 12.4 截断（256KB）

单条快照序列化后上限 **256KB**。超了按这个顺序处理，并置 `truncated=true`：

1. 先保住**所有非历史段**（人设/规则/记忆/摘要/媒体/本次输入）与**最后 N 条历史**；
2. 仍超（某一段自己就巨大）→ 从最长的那条正文开始砍半，逐轮直到装得下，
   被砍的条目标 `truncated=true`；
3. 丢了几条如实写进 `dropped_items`。

`token_total` 不受截断影响（它描述的是真正发出去的量）。

### 12.5 保留期与清理

`expires_at` = 写入 + 7 天。worker 的小时级维护任务（`session.purge`）到期后：

1. 先**清空正文**（`payload` 只留 model / token_total），行本身留作"这一轮曾经
   有过快照"的墓碑 → 读接口继续报 `expired`；
2. 墓碑再放 7 天 → 真删（之后才退化成 `unavailable`）。

所以"过期"和"从没存过"在保留期后的一段时间里仍然可分。清理不删任何对话数据。


## 13. 上游不可用时回退到领域默认（2026-11 新增）

设计依据：`docs/UX-FIXES-2026-11-09.md` §4；实现：`src/ling/domains/fallback.py`。

### 13.1 一句话规则

日程空档、尚未生成、生成失败或读取超时时，设备预期保持未知，并保留各自的上游状态。
场景缺失或过期时返回 `unknown`。这两个结果都不代表发生了新的活动。

### 13.2 `fallback` 标记（`FallbackNotice`）

凡是会回退的区块，`data.fallback` 都给同一个形状（契约
`contracts/v1/FallbackNotice.schema.json`）：

| 字段 | 类型 | 含义 |
| --- | --- | --- |
| `upstream` | string | 上游是谁：`schedule` / `scene` |
| `used` | boolean | 这次是否用了**领域默认参数** |
| `state` | enum | 上游当时的状态：`ready`/`degraded`/`empty`/`pending`/`failed`/`unavailable`/`unknown` |
| `source` | enum | `upstream`（用上游值）或 `domain_default`（回退） |
| `reason` | string \| null | 给人看的一句话；没回退时为 `null` |

**没有回退时这个字段也在**（`used=false`、`reason=null`）。缺字段会让前端
分不清"没用回退"和"后端没实现"。

**它不是事实**，也不能被读成事实：

- `used=true` 只说"上游这次没给出可用的值"，不代表上游坏了，更不代表她做了什么；
- 默认值**绝不**写进 `activities` / `self_experiences` / 位置 / `day_plans` /
  `scene_commits`——回退只影响**本次**的参数，写入仍归各自的状态机；
- 上游恢复后，下一次调用直接读新鲜值；回退结果不会被缓存成事实。

### 13.3 当前两处落点

**`sections.phone.data`**（消息查看）

| 字段 | 含义 |
| --- | --- |
| `expected_devices` | 仅主人可见。可选的 `phone` 和 `computer` 对象表示本段日程的预期 |
| `next_look_at` | 已明确安排的复看时间，仅主人可见。换了处境或到期后不再展示旧时间 |
| `last_device` | 最近确认查看时所选的设备，取 `phone`、`computer` 或未知，仅主人可见 |
| `last_result` | 最近一次查看的结果，仅主人可见 |
| `fallback` | 见 §13.2，`upstream=schedule` |

每种设备的 `available`、`in_use`、`notices` 分别表示方便切到聊天、正在使用、能察觉提醒。三个字段各自允许 `true`、`false` 和 `null`。设备预期不包含用途、重要性或其他日程原文。

空态返回 `fallback`，有依据时还可返回 `expected_devices`。查看事实以 `last_looked_at` 等实际记录为准。接口移除了原来的 `next_look_interval_minutes`，客户端应允许没有预约的情况。

**`sections.media.data`**（正在忙什么：媒体活动）

与 `phone` **并列**，不是它的一部分：看视频 ≠ 看手机。她可能在看 B 站而
根本没在"看手机"，合并会把具体事实说成一句更含糊的话。

| 字段 | 含义 |
| --- | --- |
| `kind` | `video_watch` / `bilibili_feed` / `livestream`；三者争同一个全局槽位 |
| `started_at` | 这次媒体动作真正开始的时刻（`phase=active` 时才有） |
| `in_my_session` | 是否发生在本用户主体的会话里 |
| `activity_id` | **仅当 `in_my_session=true`** 才给 |

- 只报 `phase=active`：`held` 是"已拿到执行权、还在准备"（解析短号、看缓存、
  准备下载），把它报成"正在看"是编造状态。
- 没有有效占用时整段是 `empty`（不编一个 idle）——"她这会儿没在看媒体"和
  "她此刻闲置"是两件事。
- **受众**：`in_my_session=false` 时不给 `activity_id`，也从不给 `window_id`。
  窗口 id 是别人的会话标识，透出去等于告诉用户"她在跟谁说话"。

**`sections.presence.data`**（当前场景）

| 字段 | 含义 |
| --- | --- |
| `scene.state` | `chat`/`focus`/`rest`/`errand`/`unknown`；`valid_until` 过期即 `unknown` |
| `scene.expired` | 仅当已记录的具体场景自然过期时为 `true`，从未记录、主动清空时均为 `false` |
| `scene.origin` | `simulated`、`tool_receipt`、`user_stated` 等来源，场景未知时为 `unknown` |
| `scene.note` | 面向查看者的简短状态或缺失原因 |
| `scene.simulation_name` | 有权查看进行中的日程模拟时，提供活动名称。散步和外出办事都可使用 `errand` 处理消息节奏，界面用此名称区分两者 |
| `scene.valid_until` | 这次模拟场景的有效期限。到期收起正在发生的描述，重新读取后核对结果 |
| `availability` | `available` 或 `low`，仅描述交流负担，不能据此判断是否在忙或睡着 |
| `social_load` | 当前模拟社交负担，与睡眠记录独立 |
| `sleep_summary` | 可选的自然语言睡眠经过，仅主人可见。无可用记录或无权查看时为 `null`。醒后本人感受只在主人的身体详情中显示 |
| `describe`、`describe_note` | 为兼容旧客户端保留的空字符串 |
| `fallback` | 见 §13.2，`upstream=scene` |

场景不返回活动或地点 ID。来自主人日历的场景对其他查看者按无记录处理。

### 13.4 判定表（与 §11.3 的 `TimelineState` 对齐）

| 上游状态 | 能否当当前输入 | 消费点行为 |
| --- | --- | --- |
| `ready` | 有值时能 | 有时段且可用时取 `upstream`，空档按默认间隔处理 |
| `degraded` | **只能作计划参考** | 行为参数可以用（`used=false`、`state=degraded`，标记里如实写"规则兜底"）；**任何断言"她正在做 X"的地方都不能用**，那种地方回退到领域默认 |
| `empty` / `pending` / `failed` / `unavailable` / `unknown` | 不能 | 用领域默认，`used=true`，理由说清是哪种 |
| 读超过 300 ms 预算 | 不能 | 按 `unavailable` 回退，具体预算见日志 |

### 13.5 还没接上的调用点（下一批）

下面这些也读上游，但本批**没有**改（各有各的理由，按风险排）：

| 调用点 | 读什么 | 当前行为 | 下一批怎么做 |
| --- | --- | --- | --- |
| `api/routes/dashboard.py::today_outline()` | `load_actor_day` | 读取失败 → 整块 `unavailable`；状态原样透出，本就不伪造 | 加 `fallback`（仅"无值可展示"时），不改状态语义 |
| `api/routes/life_timeline.py::_load_facts()` | `SceneCommitRow.valid_until` | 过期 → `scene_valid_until=null`（已按 §11.5 处理） | 加 `input_sources.scene` 标记 |
| `kernel/self_view.py::_add_scene()` | `PresenceService.scene()` | 过期/读失败 → 丢弃（不注入提示词） | 复用 `resolve_scene()`，在 `SelfView.dropped` 里带原因 |
| `kernel/autonomy.py` 的处境读取 | presence / 负担 / 情绪 | 读失败 → 用默认值继续（已有 try/except） | 统一走 `read_within_budget`，标记进决策事件 |
| `worker.py` 的 `life.tick` 场景提交 | 日程段 | 无段就不提交；过期靠 TTL 自然转 unknown | **写路径**，需单独设计（本批只做只读） |

## 14. 主动联系的只读记录

`GET /v1/proactive` 返回当前主体的候选、当前外部渠道门控快照及 `recent`：最多
50 条按创建时间倒序排列的机会。读取不会创建或投递机会。`recent` 只保留来源
类型、理由、最近一次调度门控与投递证据；不返回平台错误原文、平台消息 ID 或草稿正文。

- 读取私聊跟进时会按当前许可、对话来源和人设复核。总览和 `pending` 收起无法核实的草稿。
  `recent` 中的这类候选可带 `preview_unavailable: true`，表示暂时无法预览。它保留原有状态，
  无法核实的私人缘由以空串返回。已有投递证据仍然有效。单纯读取不会改期、撤销或重发。
- `pending[].reconsider_at` 是角色选择稍后再考虑时的最早时刻，采用含时区的 ISO 8601 时间。
  系统重试、临时暂停或已进入起草阶段时省略。到时角色仍可选择放下。她明确选择这次不联系时，
  `recent[].terminal_reason` 才可以给出相应说明。
- `gate.allowed` 为 `true` / `false` / `null`，分别表示当时检查允许、暂缓、没有检查记录。
  `gate.reasons` 与 `gate.checked_at` 对应这次实际检查；发送关闭、草稿未生成、旧版数据
  和尚未扫描的候选可能没有检查记录。它不是当前状态，也不是完整的检查历史。
- `receipt` 为 `null` 或 `{state, channel, observed_at}`。只有 operation 同属当前角色
  与主体，且其 payload 标识此机会为来源时才关联回执。回执持久化失败、Web 文本投递或
  旧记录可能没有独立回执；不能从允许门控推断已经发送。`web_saved` 仅代表 Web 文本
  已按现有结算路径写入会话。
- 默认参与者只读本人 `subject_private` / `public` 的机会；机会未记录窗口归属时，
  窗口私有、群聊、角色私有和管理员专用记录不向参与者返回。owner/admin 显式传
  `view=operator` 可读取本人其他可见范围；语音草稿只在该视图可见。两个视图均按
  主体隔离。`recent` 不返回草稿正文；`pending[].draft_available` 表示草稿是否生成，
  即使语音正文被隐藏也能与未生成区分。
- 迁移 `0072_proactive_gate_snapshot` 新增的三个列仅保存最近检查。降级会删除这些
  列和已记录的门控快照，不删除机会和既有投递记录。
