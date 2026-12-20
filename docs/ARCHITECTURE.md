# Ling 架构

Ling 用一个角色标识串联日程、对话、记忆、主动联系与持续事项。用户可以在另一个设备接续同一段关系。每次使用材料、调用工具或向外发送时，系统都要重新核对当前对象、受众和许可。

**行为归人设，决策交给模型，代码负责正确性。** 人设描述她如何看待世界。模型根据当时可见的材料决定回应、沉默、推迟或行动。代码保证任务归属、并发顺序、授权、额度和结果可核对。角色想分享，用户允许分享，渠道确认送达，分别需要各自的依据。

[如何增加功能](DEVELOPMENT.md) · [安装与运行](DEPLOYMENT.md) · [接口契约](API-WEB-V1.md) · [测试与贡献](../CONTRIBUTING.md)

## 一张图读懂运行路径

```mermaid
flowchart TB
    User["Web 和手机"] --> API["HTTP 与事件流"]
    Channel["渠道与设备"] <--> Connector["接入器"]
    Connector --> Intake["接收、绑定与去重"]
    API --> Input["网页与转写输入"]
    Intake --> Turn["对话轮次"]
    Input --> Turn
    Worker["后台任务与媒体处理"] --> Life["日程、活动、持续事项"]
    Turn --> Context["按用途读取材料"]
    Life --> Context
    Context --> Domain["领域服务和受众规则"]
    Turn --> Router["模型路由"]
    Life --> Router
    Turn --> Action["查询与受控动作"]
    Life --> Action
    Action --> Connector
    Action --> Tool["本地能力、插件、MCP"]
    Domain --> DB[("PostgreSQL")]
    Turn --> Settlement["轮次与交付结算"]
    Connector --> Settlement
    Settlement --> DB
    DB --> Worker
```

图中箭头表示运行时的数据流。后台工作可以独立运行，实际部署由[部署配置](../deploy)决定。API 响应、后台轮询、任务推进和渠道回执是四种不同的观测。排查时先确认观察的是哪一种。

## 一次对话如何结束

假设一位用户在私聊里纠正了昨天的偏好，随后切到另一个设备查看。可能同时发生模型生成、停止请求、平台送达和原消息撤回。

1. **确认是谁、在哪儿说的。** [网页与转写](../src/ling/application/chat_input.py)共用输入接收用例。[平台接收](../src/ling/kernel/inbound_intake.py)和[渠道编排](../src/ling/kernel/bridge.py)保留原实例、事件、说话人、窗口和消息。合并几条输入时，收信影响仍按持久化原件登记。跨端使用系统确认的身份关联，同名联系人不能互相代替。
2. **选取这次能看到的材料。** [受众快照](../src/ling/domains/audience.py)确定候选范围，[上下文编译](../src/ling/kernel/context.py)组合人设、近期原件、当前状态和允许召回的依据。筛选应先于候选上限，避免不可见记录挤掉可见记录。身份已绑定也不意味着群聊、窗口私人材料和未发草稿可以共享。
3. **决定是否回应以及怎样回应。** [轮次协调](../src/ling/kernel/turn.py)组织本次尝试。[模型路由](../src/ling/models/router.py)按职责选择提供方。处理工具提案时先核对响应完整性，再检查实际调用条件。模型输出了一段文字，客户端看到了片段，都不能单独证明回复已经成立。
4. **提交或核对。** [轮次结算](../src/ling/kernel/turn_settlement.py)按轮次和尝试号约束结果，另一个尝试的迟到写入不能覆盖当前结果。遇到提交结果不明，先从持久化记录核对。已提交的结果复用，缺少证据时保留待核对状态。重试之前还要考虑已发生的外部动作。
5. **分别记录听到与说过的内容。** [生活影响](../src/ling/kernel/living_effects.py)区分收信、实际表达及后续影响。沉默也可能已经收信。外部渠道分两段发送，只确认第一段时，第二段仍需核对。计划、未发送稿、送达、对方读过和对方认可均有不同含义。

恢复事件里的 `complete` 说明能否从给定游标接续。停止响应里的 `was_running` 只表示本进程有没有通知到任务。判断结果请组合 `turn_id`、`attempt`、`state` 和后续可核对的消息，参见[恢复和停止契约](../src/ling/contracts/turns.py)及[轮次实测](../tests/integration/test_turn_settlement.py)。

## 代码边界

| 需要解决的问题 | 首先查看 | 边界 |
| --- | --- | --- |
| 启动后有哪些服务 | [应用装配](../src/ling/app.py)、[后台派发](../src/ling/worker.py) | 在入口连接具体实现。领域规则无须知道 HTTP 或后台进程怎样启动 |
| Web、渠道、桌面和手机如何接入 | [API](../src/ling/api)、[接入器](../connectors)、[客户端](../clients) | 每种协议解释自己的输入与回执。业务授权在执行端生效 |
| 多个入口要完成同一件事 | [应用用例](../src/ling/application)、[内核](../src/ling/kernel) | 前者承接已抽取的输入与身份等用例，后者保留跨领域的轮次、调度协作与操作编排。还存在直接由入口调用领域服务的路径 |
| 数据由谁解释和修改 | [领域模块](../src/ling/domains)、[基础设施](../src/ling/infra) | 所属领域提供规则与写入口。共享 ORM 定义不授予其他领域直接改写的职责 |
| 请求与结果如何传递 | [端口](../src/ling/ports)、[版本化契约](../src/ling/contracts) | 以渠道为例，请求使用端口定义的进程内对象，回执用可校验和序列化的契约。SSE 事件与 HTTP 响应沿用各自已有格式 |
| 如何接入可替换实现 | [能力服务](../src/ling/capabilities)、[模型适配](../src/ling/models)、[设置](../src/ling/settings) | 登记说明有哪些选择。启用、当前授权、操作认领与结果确认逐层检查 |

### 共享规则与独立授权

读状态、决定动作、执行有副作用的请求、确认结果有不同的边界。选择复用位置时，可以从下面四组现有调用入手。

- [材料读取](../src/ling/kernel/materials.py)用明确的用途传递可用范围。日程、对话和工作可共享体感来源，各自决定能使用哪些信息。管理页读取未建立的关系时保留缺失状态，真实事件才建立关系投影。
- [内置查询](BUILTIN-QUERIES.md)以稳定 ID 连接模型协议名、声明和处理器。普通查询、需要确认的动作和后台任务各有入口。同一个查询在登记表里存在，仍可能因为窗口、材料或当前开关而不可用。
- 聊天与持续事项使用[共同的 MCP 交换实现](../src/ling/kernel/mcp_execution.py)。两者分别核对本次输入、允许使用的参数、审批和目标。插件返回的内容作为工具结果处理。详见 [MCP](MCP.md) 和 [HTTP 插件](EXTERNAL-PLUGINS.md)。
- [消息投递](../src/ling/capabilities/delivery.py)保留分段与退避语义。[平台动作结算](../src/ling/capabilities/action_settlement.py)在原操作锁下核对动作及证据。桌面观察到的记录只能在可归因时推进对应操作，不能替其他账号或窗口确认。

### 一致性与恢复

| 场景 | 需要保持的不变量 | 对应入口或测试 |
| --- | --- | --- |
| 同一角色并发发生两件事 | 角色事件版本由数据库协调，旧预期不能覆盖新状态。角色版本和轮次尝试号各自独立 | [角色版本测试](../tests/integration/test_actor_revisions.py) |
| 用户要求按来源遗忘或拆分身份 | 编排者确定处理范围，各领域处理自己的记录。需要一起生效的变更共用事务，失败整体回滚 | [遗忘协调](../src/ling/kernel/forget_source.py)、[身份拆分](../src/ling/application/subject_split.py) |
| 提交后还需异步处理 | 需要与业务记录一起成立的后续工作在同一事务入队。消费者处理重放、失效和已完成记录 | [回执后续工作](../src/ling/domains/conversation/notices.py)、[任务清单](../src/ling/worker.py) |
| 外部操作耗时或中断 | 在业务确定的边界保存必要占位、归还连接。等待后复核对象、授权和任务归属。对可能已经产生费用或外发的动作，不能凭超时盲目重发 | [语音合成](../src/ling/capabilities/voice_reply.py)、[等待期测试](../tests/integration/test_provider_wait_transactions.py) |
| 慢任务中有回执到期 | 已发投递的核对可以独立推进。同一操作互斥，续发与恢复仍受原调度边界约束 | [调度回归](../tests/integration/test_worker_receipt_scheduler.py) |

PostgreSQL 事务保护本地状态。对端已接收、进程尚未写入回执时可能中断。恢复要依赖原操作、分段身份和可归因的对端证据。不同平台的查询能力不同，部分结果会持续未知。数据结构及历史记录处理见[迁移目录](../migrations/versions)。

## 从哪个入口排查

所有者可在控制台的系统检查中查看登记清单，再按本人有权查看的私聊窗口核对条件。两个只读接口分别回答不同问题。

| 问题 | 接口 | 如何解读 |
| --- | --- | --- |
| 哪些平台、职责、工具与后台主题已装配 | [`GET /v1/health/assembly`](../src/ling/ops/assembly.py) | 对照注册来源、进程、启停状态、轮询和队列进展。没有近期轮询时先查消费者，空队列本身无法确认消费者存活 |
| 为什么这个窗口还不能调用，或执行后还在等待 | [`GET /v1/health/assembly/windows/{window_id}`](../src/ling/ops/window_assembly.py) | 能力候选与未决证据分开展示。过期的未知投递仍未知。按段、轮次、操作统计的数量可能描述同一件事，不能相加 |

如果出现“她已经说过了吗”的疑问，应先查原轮次和尝试，再查渠道对应分段的回执，最后查看后续可见记录。仅凭任务入队、模型生成成功、后台进程存活或列表计数都无法回答这个问题。

[领域依赖检查](../tests/unit/test_domain_boundaries.py)覆盖显式导入，[写入归属检查](../tests/unit/test_source_forget_ownership.py)覆盖按来源遗忘的指定入口。动态调用、第三方实现、真实送达和长期运行表现需要额外的行为验证。
