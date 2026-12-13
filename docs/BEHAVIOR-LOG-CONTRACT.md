# 行为日志口径（`ling.behavior`）

本文是 `ling.audit.behavior_event` 的**口径契约**：什么算行为日志、哪些事能进、
哪些事绝对不进、动作名怎么起。代码在 `src/ling/audit.py:174`。

一句话：行为日志回答「**她经历了什么、怎么想的、做了什么**」，读起来像日记。
它不是事实源、不是审计证据、不落库（进程内环形缓冲，500 条上限）。

---

## 1. 与另外三条日志的分工

| 管道 | 回答的问题 | 留存 | 能放正文吗 |
| --- | --- | --- | --- |
| `audit` | 到底**谁改了什么**（可追责的事实） | 长期 | **不能**（只放计数/枚举/ID） |
| `security` | 谁被**拒绝**了、为什么（安全边界） | 长期 | 不能 |
| `behavior` | 她收到谁的话、看了哪个群、接不接、为什么 | 环形缓冲 500 条 | **能**（没有正文无法还原） |
| 运行日志（`logger.*`） | 运维排障 | 文件/控制台 | 尽量不放 |

选错管道不是"风格问题"：把可追责的事实写进环形缓冲，等于**过几小时就消失**；
把叙事写进审计，等于把用户聊天内容长期留存。

---

## 2. 硬规矩

### 2.1 `message` 必须是**人话**

写「看了下 XX 群，他们在聊游戏，插不上嘴，没说话」，不要写
「poll_window result=silent」。事件名放 `action`，正文说人话。

### 2.2 `action` 是**稳定的 `snake_case`**，动态信息进 `attributes`

事件名拿来检索聚合，所以不能把变量拼进去——否则每个 trace_id 都会变成
一个新事件名，聚合就废了。

### 2.3 动作与理由**必须来自不同字段**

`reason` 只放理由（「群里的普通消息」），动作（「先放着，等她刷到」）来自
`BridgeResult.action`。两处各写一份必然重复，这正是历史上那句
「先放着，等她刷到（群里的普通消息，先放着，等她刷到）」的成因。

### 2.4 不写事实表

行为日志是**观测**，不是写入路径。一条行为日志**不得**伴随
`activities` / `self_experiences` / `memories` / `scene_commits` 的写入——
除非那条写入本来就有自己的业务理由（那就不是"为了记日志而写"）。

判据：**把这条行为日志整行删掉，业务行为必须完全不变。**
做不到就说明有逻辑藏进了日志函数里。

### 2.5 降噪要合并，不要静默丢弃

每次桥接受理只记一条 `inbound_received`，摘要同时写场景、说话人、正文预览和处置。

纯媒体成功写库但尚未生成回复时，摘要显示「已登记媒体」（`media_recorded`）；
附件登记异常在有相关信息时写入可展开的 `media_note`，不输出附件链接。
原因、决策与分段送达计数放在展开详情；不把部分送达写成已回复，也不跨消息合并处置。

### 2.6 不记录敏感原文

- 不放 prompt、密钥、token、完整人设；
- 正文只放**摘要级**片段（`inbound_received` 截 60 字）；
- 撤回事件不记录消息原文。出站撤回的审计字段见 §4A.5。

---

## 3. 已知动作名（按域）

新加动作名请追加到本表，并遵守 §2。

| 域 | 动作名 | 一句话 |
| --- | --- | --- |
| 入站 | `inbound_received` | 在哪里收到谁的话，以及这条消息的处置结果 |
| 入站 | `platform_message_id_record_failed` | 没记下平台 id（她没法引用这条） |
| 撤回 | `message_retracted_after_seen` | **她看手机之后才撤回**：见过、照常处理，之后引用时注明已被撤回 |
| 撤回 | `message_retracted_unseen` | **她还没看到就被撤回**：等同没看见，不进上下文 |
| 撤回 | `recall_unmatched` | 撤回的 id 在库里找不到（正常情况，不是告警） |
| 撤回 | `recall_self` | 她自己撤回了自己的消息（不是"对方撤回"） |
| 撤回（出站审计） | `message_recalled` | 记录处理结果，须核对 `recall_state`，详见 §4A.5 |
| 撤回（出站审计） | `message_recall_refused` | 手动接口拒绝目标，不请求平台 |
| 媒体 | `video_watched` / `video_watch_skipped` | 看了 / 没看成那个视频，为什么 |
| 媒体 | `video_quota_exhausted` | 看视频的 **token 额度**用完了（含 used/limit 与供应商，便于排障） |
| 上游回退 | `upstream_fallback` | 这次用了领域默认参数（上游不可用），附原因 |

> 模型侧失败**不是**行为日志：它走运行日志（`ling.models.router` 的
> 「模型调用失败 provider=… code=…」）。行为日志只说"她这一侧发生了什么"，
> 供应商 5xx 不是她的经历。

---

## 3A. 看视频的额度口径（2026-11-09 改）

### 从"次数"改成"token 账本"

原来是"每窗口每小时 ≤2、每天 ≤20"，两份**进程内**计数器（注释自己写着
"重启清零可以接受"）。已删除。理由三条：

1. **次数与成本脱钩**：5 秒的短片和 3 分钟的长片都记"1 次"，而后者抽帧更多、
   token 多一个量级。按次数限等于把成本管错了对象。
2. **进程内计数不是额度**，是限流——重启即清零，多副本各算各的。
3. **真正该管的那份账已经存在**：`models/quota.py::TokenQuotaStore` 按
   (供应商, 本地日) 累计真实 token 到 `provider_token_usage` 表，`router`
   每次调用前都会查。看视频走同一个 router、同一家供应商，所以额度**天然共用**
   ——再维护第二套计数器必然对不上，而对不上的时候用户看到的是
   "额度页说还有、视频却看不了"。

### 判据（与 router 完全一致，不另立一套）

```
limit = providers[perception.video 绑定的供应商].daily_limit_effective()
limit is None        → 放行（没设限额）
used >= limit        → 拒绝
```

`used` 来自 `TokenQuotaStore.used(provider_id)`。**不自己维护任何计数器**。

### 没看成之后：把事实交给主回复链路

用户原话：「看视频额度如果没了的话，直接把事实告诉主回复链路，让他进行按人设
自然的回复，例如懒得看或者什么样」。

`WatchOutcome` 除了 `observed`（看到了什么）还有结构化的：

| 字段 | 含义 |
| --- | --- |
| `observed` | 她看到了什么。**失败时必为空**——走了二次生成不等于"看到了" |
| `skipped` | 没看成的**人话**原因 |
| `denied_kind` | `quota` / `missing` / `error`（`None` = 没失败） |

`kernel/turn.py` 在 `observed` 为空但 `skipped` 非空时，**同轮再生成一次**，
把下面这条作为 `user` 角色的**事实**喂进去：

- **`quota`**：「你本来想看一眼这个视频，但今天的看视频额度用完了（已用 X /
  上限 Y tokens）。这不是视频坏了，是你今天已经没有余力再去看了。用你自己的
  方式回应——比如表示今天懒得看、有点累、改天再看。」
- **`missing` / `error`**：「你本来想看一眼这个视频，但取不到视频内容。用你
  自己的方式回应——比如表示打不开、看不到、让对方说说里面有什么。」

两类的共同硬边界：**不要说你看过了，也不要说视频里是什么**。

### 为什么两类必须说不同的话

- 额度用完**不是故障**，是她今天真的没有余力。说成"打不开"就是谎报技术故障，
  用户会去查网络和视频文件。
- 取不到内容**是真的没读到**。说成"不想看"会让用户以为她敷衍。

### 为什么断言要看提示词

用户看到的是她最终说的那句话。"她有没有假装看过"必须从**喂进去的提示词**与
**生成的内容**两头看——只看 `WatchOutcome` 的字段会漏掉"字段正确、提示词里
却写着观察内容"的情况（那样她照样会说"我看到一只猫"）。

---

## 4. 对方撤回消息（入站）

撤回**分两种**，判据是**事实**而不是猜测：撤回那一刻她是否已经看过这条消息
（`messages.attention_state` / `seen_at` / `handled_as` 三档，见
`domains/conversation/service.py::saw_it_before_recall`）。判定结果冻结在
`messages.retracted_after_seen`（迁移 0056）——之后 `attention_state` 还会变，
读取时再推就是用今天的状态解释撤回那一刻的事实。

| 情况 | 上下文 | 已发出的回复 | 行为日志 |
| --- | --- | --- | --- |
| **看手机之后才撤回**（`after_seen=true`） | 原文**保留**，末尾加「（这条消息后来被撤回了）」；压进摘要时也带「（后来被撤回了）」 | 不回滚、不修改 | `message_retracted_after_seen` |
| **还没看到就被撤回**（`false` / 旧数据 NULL） | **整条不进**任何模型上下文（连 `dropped` 都不进，不会被摘要捞回来） | 不适用（没有回复） | `message_retracted_unseen` |
| 库里没有这条 | —— | —— | `recall_unmatched` |

三条推论，都属于本口径：

1. 处理入站撤回通知时不写 `activities` / `self_experiences`，不调模型
   （`behavior_model_calls` 计数不变）；
2. **不物理删除**：`retracted_at` 非空、行还在——"她当时为什么没接那句话"
   要能追溯；
3. **已沉淀的记忆不主动回改**：撤回是"以后别再引用"，不是"过去没发生"。
   用户要清除记忆走 `retract` / `forget`，那是另一件事（`forget` 现在是
   真删，见 §4B）。

---

## 4B. `POST /v1/memory/forget`：真删与审计（2026-11 变更）

`forget` 从"软清除"（打撤回/归档标记，原文仍在库里）改成了**真删**：
请求阶段同步封住读写，清理阶段由后台 worker 物理删除原文与全部派生数据。
完整契约见 `docs/API-WEB-V1.md` §10.2.1/§10.2.2，这里只记**审计口径**。

### 4B.1 为什么审计要分三段

「用户点了删除」和「数据真的没了」在审计里必须长得不一样。混成一条时，
出事查不出它停在哪个阶段——是请求没落库、还是清理一直失败。

| 动作 | 何时写 | `attributes` |
| --- | --- | --- |
| `memory_forgotten` | 请求阶段（`POST /v1/memory/forget` 提交时） | `{tombstone_id, generation, events_cancelled, mode:"purge"}` |
| `memory_purged` | 清理阶段完成（`state=done`） | `{tombstone_id, memories_deleted, episodes_deleted, core_deleted, awareness_deleted, embeddings_deleted, entities_deleted, retrieval_logs_deleted, events_scrubbed, media_evidence_deleted, knowledge_items_deleted, prompt_snapshots_deleted, relationship_notes_scrubbed}` |
| `memory_purge_failed` | 清理失败（`state=failed`） | `{tombstone_id}`；原因码放 `reason_code` |

**字段口径变更**：`memory_forgotten` 原来带 `retracted_count`（软清除的影响
行数）。真删的请求阶段**还不知道**真实删除数（物理删除在后台），返回它只能
是假的——所以换成 `tombstone_id` + `generation` + `events_cancelled`。真实行数
在 `memory_purged` 里，那时才知道。

`memory_purged` 的后四个计数（媒体描述 / 私有知识 / 提示词快照 / 关系事件
`note`）**只出现在审计与 worker 日志里**，墓碑表没有对应的列，所以
`GET /v1/memory/purge/status` 不报它们。这不是遗漏：墓碑只存"能撑起状态
机的那几个数"，其余属观测细节。

### 4B.2 审计里**不能**出现被删内容

三条都只带 id、计数、状态码。`attributes` 里出现正文（哪怕一句摘要）就把
审计管道变成了"不存在"的副本——而审计是长期保留的。

同理，墓碑表（`memory_purge_tombstones`）不存正文：备份恢复后能凭
`subject_id + generation` 阻止旧数据复活，却读不出她被删了什么。

### 4B.3 相关不变式

- **对话里不能删**：工具注册表里没有任何遗忘/删除类工具
  （`tests/unit/test_memory_purge_no_chat_path.py` 用封闭集合钉住）；唯一入口
  是后台管理页的这个端点。
- **投递失败也必须收敛**：`memory.purge` 事件与墓碑同一事务落库；另有
  `memory.purge.sweep` 周期任务扫描 `pending|running|failed` 墓碑兜底。
- **失败不放行读**：`state=failed` 期间读侧仍然返回空——用一次清理失败换一次
  泄漏是不可接受的。

---

## 4A. 出站撤回的记录与权限

§4 处理对方撤回的消息。这里记录 Ling 撤回自己发言的过程。
区分模型选择、执行请求和确认结果。只有 `recalled` 能表示已撤回。

### 4A.1 行为决策

普通对话首次生成时，如有可撤回的发言，先为这项选择发起独立的行为请求。
`dialogue.fast` 的选择预算为 2 秒，不调用工具或备用模型。语言请求看不到撤回菜单和决策码。
行为请求的耗时与用量计入轮次统计，回复首帧耗时取语言请求的首帧。

- 选择继续、行为请求超时、断流或输出无效时，正常进入语言生成。
  无候选时省去这次选择。旧标记 `<<撤回 rX>>`、`<<撤回>>` 仅在回复中清理，
  不发起撤回，也不创建待确认提议。
- 选中本次候选后，本轮只处理撤回，不再生成正文。
  `turn.completed` 中的 `decision="recall"` 记录选择，`recall_result.state`
  记录处理结果。执行前复核未通过时可返回 `rejected`，不请求平台。
  已完成轮次重放复用原结果。

### 4A.2 目标和执行条件

自主撤回只从本窗口对当前受众可见的已完成模型发言中选取，最多三条。
已撤回、已隐藏、空正文、仅供恢复或已有撤回尝试的消息均排除。
外部渠道在执行前复核实例、账号、窗口、群私类型、权限和原发送回执。
其他窗口的原文、平台 ID 和临时短号都不能作为本轮的执行凭据。

| 范围 | 判据 |
| --- | --- |
| 纯 Web 自主撤回 | 本窗口记录在 120 秒内创建，只更新本地状态 |
| 外部自主撤回 | OneBot 私聊或群聊，或 QQ 官方机器人可核实为本进程同账号发往该群的消息。需首次尝试、唯一成功的单段发送操作和对应回执 |
| 平台发送凭据 | 经 `operations.payload.reply_plan` 关联 `delivery_receipts`，状态为 `sent` 或 `delivered`，带平台消息 ID，距回执时间不超过 120 秒 |
| 限频 | 同一进程按窗口计算，60 秒内最多放行 3 次 |

Owner 手动接口另行检查归属、消息来源、发送凭据、时限和频次。
手动操作拒绝码包括 `not_actor_message`、`not_recallable_origin`、`no_receipt`、
`not_delivered`、`already_recalled`、`expired` 和 `rate_limited`。
历史提议由 Owner 确认，先将 `proposed` 条件更新为 `confirming`。
未取得执行权的重复确认返回 409。提议进入 `confirmed` 也可能是工具失败。

### 4A.3 执行结果与重试

外部自主撤回先持久化 `recall_attempted_at` 和 `recall_state="uncertain"`，
防止进程中断后自动重发。执行前复核发现条件变化时可撤销占用并拒绝执行。
外部回执必须与连接器渠道和目标平台消息 ID 匹配，且回执 ID 有效。

| 结果 | 记录口径 |
| --- | --- |
| `recalled` | 纯 Web 本地撤回完成或平台确认成功，才写 `recalled_at` |
| `not_found` | 未找到目标，不能据此认定之前已撤回 |
| `expired` | 平台报告超时等拒绝结果，区别于发请求前的本地过期检查 |
| `unsupported` | 接入方式或目标不支持，可能未发出请求 |
| `uncertain` | 尚未取得可靠结果，包括请求异常、断连、无效或错配回执 |

`recall_attempted_at` 只能说明已登记尝试。外部请求确认结果后按回执更新
`recall_state`，只有有效回执才提供 `recall_receipt_id`。
结果未知时不自动重试。Owner 可通过手动接口显式重试，可能向平台再次发出同一请求。
重试返回 `not_found` 也无法确认上一次是否成功。

### 4A.4 后续上下文

撤回保留原消息行。发言仍在后续可见历史中时，成功加「（我后来撤回了这条）」，
结果未知加「（我尝试过撤回，结果还没有确认。）」，记录为失败时注明没有成功。
对方撤回沿用 §4 的注记。撤回不会自动删除已沉淀的记忆。

### 4A.5 审计

以下事件由 `ling.audit.audit_event` 记录，均不写入消息正文。

| 事件 | 口径 |
| --- | --- |
| `message_recalled` | 自主或手动接口记录处理结果。确认成功时 `outcome=ok`，其他结果为 `degraded`。查看 `recall_state` 区分五种结果 |
| `message_recall_refused` | 手动接口解析目标时拒绝，`outcome=denied`，记录原因码和 HTTP 状态码 |

两类事件均含触发者、窗口、本地消息 ID 和原因码。结果事件还包含回执 ID、
是否有平台消息 ID、发送操作 ID 和消息年龄（秒），无对应凭据时相关字段可为空。
自主撤回的前置拒绝从轮次结果查询，不要假定每次都会生成上述审计事件。
接口和历史提议状态见[消息撤回](RECALL-TOOL.md)。

---

## 5. 不在本口径内的事

- 梦、日程、意向的生成日志：归 `docs/DREAM-SCHEDULE-DESIGN.md` §214 的清单；
- 投递对账的终态：归 `docs/OUTBOUND-DELIVERY-RESEARCH.md`；
- 访问拒绝的计数与逐条：归 `security` 管道 + `denied_total`。
