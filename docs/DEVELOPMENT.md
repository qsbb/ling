# 开发与接入指南

假设要让角色查一本书、收藏它、再分享给朋友。查书只需读取获准的资料，收藏要核对目标书单和写入结果，分享还要核对收件人、受众和投递回执。三步可以共用书目查询，收藏成功不会授予分享权限。是否值得分享，留给角色结合人设和当下情境决定。

## 先找谁负责这件事

- **改一条业务规则**时，找到拥有这份状态的 `domains/` 服务，由它处理校验和写入。同一领域内可直接调用公开函数，无需额外登记。多个领域的变更必须一起生效时，由一个用例持有事务，调用各领域的公开操作。可参考[按来源遗忘](../src/ling/kernel/forget_source.py)和[中途失败时的回滚测试](../tests/integration/test_source_forget_scope.py)。共享数据库不意味着可以直接改其他领域的表。
- **多一个入口**时，在入口解析协议、确认调用者，再复用已有的接收用例。例如，[Web 聊天](../src/ling/api/routes/chat.py)和[语音转写](../src/ling/application/asr_runtime.py)分别构造 `WebInput`、`TranscribedInput`，交给 `receive_input`。转写仍要核实原消息，Web 自己编码事件流。不要在服务内部拼 HTTP 请求调用另一个路由。
- **接入外部系统**时，先找已有端口。以发消息为例，调用方构造 [`OutboundMessage`](../src/ling/ports/channel.py)，连接器翻译平台协议，返回 [`DeliveryReceipt`](../src/ling/contracts/v1.py)。需要稍后处理且不能丢的工作，随业务变更一起写入事务发件箱（outbox）。

Ling 按扩展类型分别登记。排查时先找声明里的稳定标识，再看运行进程是否装入处理器，然后检查本轮对这个对象的许可，最后用实际结果核对操作。下表中的测试可以作为同类改动的起点。

## 接入位置速查

| 要增加什么 | 从哪里接入 | 到哪里核对结果 |
| --- | --- | --- |
| 一种聊天输入 | [接收用例](../src/ling/application/chat_input.py)处理 Web 与转写，[平台入站](../src/ling/kernel/bridge.py)核对实例和平台事件 | [重复提交、撤回与断流](../tests/integration/test_chat_input.py)、[轮次结算](../tests/integration/test_turn_settlement.py) |
| 本轮可读的事实 | [受众快照](../src/ling/domains/audience.py)限定可读范围，[上下文编译](../src/ling/kernel/context.py)选择发给模型的内容 | [不同用途的真实请求](../tests/integration/test_material_presence.py) |
| 日程观察来源 | [`register_agenda_source`](../src/ling/domains/agenda/observation_sources.py)登记工厂，[默认来源](../src/ling/kernel/agenda_observation.py)提供具体实现 | [来源撤回与精确复核](../tests/integration/test_agenda_source_lifetime.py) |
| 内置只读查询 | [稳定 ID](../src/ling/ports/tool_ids.py)和[查询工厂](../src/ling/capabilities/tools.py)，按需在[轮次](../src/ling/kernel/turn.py)绑定材料 | [装配测试](../tests/unit/test_builtin_query_assembly.py)、[菜单与实际调用](../tests/integration/test_builtin_queries.py) |
| 分步展示与查找工具 | 按[工具注入的分层规范](TOOL-DISCOVERY.md#工具注入的分层规范)决定哪些用途只需提示、哪些操作优先保留、哪些由目录按需展开 | [发现与撤权](../tests/integration/test_tool_discovery.py)、[独处选群与读取](../tests/integration/test_group_visit.py)、[事项审批](../tests/integration/test_work_discovery.py) |
| 独立服务提供命令、工具或事件 | [外部插件登记](../src/ling/api/routes/external_plugins.py)、[命令与工具接入](../src/ling/capabilities/external_plugins_wiring.py) | [随仓库发布的示例及权限测试](../tests/integration/test_external_plugin_example.py) |
| 已有 MCP 服务的工具 | [服务与授权接口](../src/ling/api/routes/mcp.py)、[共用调用过程](../src/ling/kernel/mcp_execution.py) | [完整目录](../tests/integration/test_mcp_catalogue.py)、[聊天与事项隔离](../tests/integration/test_mcp_authorization.py) |
| 一项平台动作 | [平台能力](../src/ling/capabilities/platform_matrix.py)、[输出标签](../src/ling/capabilities/tag_specs.py)或 [QQ 动作目录](../src/ling/capabilities/qq_catalog.py) | [私聊动作条件](../tests/integration/test_qq_private_defaults.py)、[回执归属与去重](../tests/integration/test_qq_action_settlement.py) |
| 后台任务 | [业务写入示例](../src/ling/kernel/turn.py)中的 `memory.extract`，[worker](../src/ling/worker.py)中的处理器与派发来源 | [生产者检查](../tests/unit/test_worker_dispatch.py)、[事务与实际消费](../tests/integration/test_worker_maintenance_dispatch.py) |
| 模型职责 | [职责与能力](../src/ling/ports/model.py)、[生效配置](../src/ling/ports/config.py)、[模型路由](../src/ling/models/router.py) | [实际使用或保留](../tests/unit/test_model_roles.py)、[设置页与路由一致性](../tests/unit/test_model_role_contract.py) |
| 一张表或字段 | [ORM 登记](../src/ling/infra/orm_registry.py)、[迁移环境](../migrations/env.py)、[修订目录](../migrations/versions/) | [旧库升级、回退与结构差异](../tests/integration/test_migrations.py) |
| 跨端返回值或流事件 | [v1 数据契约](../src/ling/contracts/v1.py)、[轮次事件与停止回执](../src/ling/contracts/turns.py) | [导出契约](../tests/contract/test_v1_contracts.py)、[真实路由](../tests/integration/test_turn_wire_contract.py)、[Web](../clients/web-console/src/turnResume.test.ts)、[移动端](../clients/mobile/test/turn_api_test.dart) |

## 在两种隔离模式下运行同一查询

下面用已有的 `memory_current_fact` 查询验证装配。模拟回调只返回固定文本。使用已安装项目依赖的 Python 3.12 或更高版本，在仓库根目录用 Bash 运行，无需数据库、模型或平台账号。

```bash
PYTHONPATH=src:. python - <<'PY'
import asyncio

from ling.capabilities.tools import ToolOutcome, build_default_registry
from ling.domains.audience import AudienceSnapshot
from ling.domains.awareness.service import IsolationMode
from ling.ports.tool_ids import MEMORY_CURRENT_FACT_TOOL_ID


async def main():
    calls = []

    async def lookup(args):
        calls.append(args)
        return "示例书店"

    for mode in (IsolationMode.per_window, IsolationMode.sealed):
        audience = AudienceSnapshot(
            subject_id="reader", window_id="demo", window_visibility="subject_private",
            mode=mode, revision=1, cross_device_granted=False,
        )
        registry = build_default_registry(
            knowledge_audience=audience, current_fact_lookup=lookup,
        )
        key = MEMORY_CURRENT_FACT_TOOL_ID
        row = next(item for item in registry.query_assembly() if item.tool_id == key)
        result = await registry.call(key, {"slot": "works_at"})
        if mode is IsolationMode.per_window:
            assert row.registered and row.model_callable
            assert result.outcome is ToolOutcome.succeeded and result.output == "示例书店"
        else:
            assert not row.registered and result.outcome is ToolOutcome.unsupported
        print(mode.value, result.outcome.value)
    assert calls == [{"slot": "works_at"}]


asyncio.run(main())
PY
```

预期依次打印 `per_window succeeded` 和 `sealed unsupported`。两次都有同一个查询 ID 和回调，密封模式下没有绑定这个处理器。最后一个断言还检查了实际收到的参数与次数。

这个例子只在内存中检查工厂和处理器。正式聊天由服务端取得受众和许可，不能接收客户端自报的快照，也不能把模型给出的名称直接交给 `registry.call`。要让新查询进入真实对话，还要做以下几步。

1. 在 `BUILTIN_QUERY_IDS` 增加稳定 ID。普通候选和协议名由此生成。例如 `clock.now` 在模型协议中使用 `clock_now`，新增同名的 `clock_now` 会冲突。保留已有 ID，外部工具名按各自协议处理。
2. 在 `build_default_registry` 中用 `_QueryFactory` 声明装配条件，提供 `ToolSpec` 和异步处理器。写清输入结构、结果可信范围、是否只读和是否允许重复。只有明确设为 `model_callable=True` 才能成为模型候选。需要当前窗口、资料或授权回调的查询，在 `TurnCoordinator._tool_ledger_for_turn` 绑定当前轮次的依赖。`web.search` 还要按本轮的搜索来源和许可单独登记。
3. 从聊天入口检查模型请求里的协议名、执行时的实参和回传结果。让模拟模型在菜单隐藏后仍提出同名调用，处理器应保持零次执行。再试一次提案期间急停后恢复，原提案仍应失效。具体接线见[内置查询说明](BUILTIN-QUERIES.md)。

## 把共用逻辑放在正确的位置

### 词项检索与可选的 Rust 扩展

[词项检索](../src/ling/domains/lexical.py)接收调用方已筛选的文本。记忆召回、回看原话和查找作品共用这套分词与打分逻辑。[Rust 实现](../native/src/lexical.rs)只计算每篇文本的去重词数和每个查询词命中的文档位置。受众、授权、对象 ID、打分公式和最终选择留在 Python 侧。扩展不访问数据库，也不跨请求保留文本。

常规安装和现有镜像使用 Python 实现。源码环境可在安装 Ling 的同一虚拟环境中运行 `python -m pip install ./native`，构建时需要 Rust 和 Cargo。重启相关进程后自动使用扩展。更新扩展源码后重新安装，移除时运行 `python -m pip uninstall ling-native` 并重启。已安装的扩展加载失败会直接报错。

在仓库根目录运行 `cargo test --locked --manifest-path native/Cargo.toml` 可单独检查 Rust 算法。`python -m pytest tests/unit/test_lexical.py` 验证分词、词频、同分和话题覆盖。涉及可见性或撤回的改动还要从[记忆召回入口](../tests/integration/test_memory_retrieval.py)检查实际结果。

### 上下文、观察来源与模型

先问谁能读、为了什么读、依据是否仍然有效。聊天用 `AudienceSnapshot` 和 `ContextCompiler.compile` 约束可表达的材料。日程需要新来源时，给观察来源稳定标识，支持按原始标识复核，检查 `install_default_agenda_sources` 是否在 [API](../src/ling/app.py) 与 [worker](../src/ling/worker.py) 两边都装入。不能靠重新抽样来判断原件是否已撤回。

以[角色状态读取](../src/ling/kernel/materials.py)为例，`MaterialReader.presence` 按用途返回不同内容。密封聊天不取这份状态，普通聊天不附带规划用数值。日程和持续事项还各有自己的取用条件。这里共用的是该项读取逻辑，其他材料仍要核对各自来源、修订和用途。预览页面不应通过读取顺手初始化状态或消耗草稿。

新增模型职责时，先核对 `ModelRole` 和真实调用位置。文本职责的能力、继承和默认选择从 `TEXT_ROLE_SPECS` 派生，非文本职责检查 `PROFILE_CAPABILITIES` 及相应适配器。补齐[设置中的停用说明或保留原因](../src/ling/settings/service.py)和 [Web 职责分组](../clients/web-console/src/components/model-settings/roleGroups.json)。没有调用方的预留职责要说明原因，避免显示为已可用。

调用方从 `EffectiveConfig.resolve_profile` 取得解析结果，再走 `ModelRouter`。分别验证旧配置缺省时如何继承、明确禁用后是否停用、首选不可用时是否允许备用。例如 `reflection` 只使用获准的首选模型。发送私有材料前还要核对授权。流式决定还要检查结束条件和内容完整性，不能把截断当作模型决定取消，或在已经产生动作后自动换模型重做。

### 外部插件与 MCP

- 自己实现独立服务时，先看[插件协议](EXTERNAL-PLUGINS.md)和[可运行的示例服务](../examples/external-plugin/server.py)。由所有者或管理员通过 `POST /v1/plugins/register` 登记，核对 ID、兼容版本、启停与授权。`commands` 允许显式命令，`tools` 才允许作为模型工具。事件与 `host.state` 单独授权。示例里的 `/plugincmd example.notes lookup 茶` 需要该插件已经启用并获准执行命令。写笔记时核对对应操作的成功回执，只有插件返回“已保存”仍不足以确认写入。
- 对已有 MCP 服务，由所有者先用 `POST /v1/mcp/probe` 查看完整目录，再通过 `POST /v1/mcp/servers` 逐项授权。探测不会授予权限。[聊天](../src/ling/kernel/mcp_tools.py)和[持续事项](../src/ling/kernel/work/remote_tools.py)共用 `McpExchange.run` 来协商会话、检查目录与参数、复查服务授权和分类结果。聊天核对本次消息与确认，事项核对自己的委托材料和批准版本。即使来自同一个人，两边也不能互借许可。目录缺页或定义变动时停止调用。详见 [MCP 接入](MCP.md)。

### 用同一个书目服务验证三个入口

开头的例子有可运行的集成测试。[书目](../tests/integration/book_catalogue.py)和[书单](../tests/integration/book_shelf.py)由测试服务提供，生产环境需要接入自己的服务。可以按下面的顺序替换适配器并检查结果。

1. [查书](../tests/integration/test_book_workflow.py)时，先在服务目录登记查询。分别从聊天和持续事项提出同一请求，检查实际送出的参数。撤掉其中一边的授权后，另一边仍应按自己的条件工作。工具未出现在完整目录时，登记应失败。
2. [收藏](../tests/integration/test_book_workflow_shelf.py)时，先确认书、目标书单和批准的内容。对端已写入但本地提交失败时保留未知状态。只有能独立核实原操作的适配器才可构造 [`VerifiedMcpWrite`](../src/ling/kernel/work/controlled_receipts.py)，调用 `settle_mcp_write` 补记结果。普通 MCP 服务没有统一的写入回查协议。无法核实时，不能凭模型输出补记成功或自动重发。
3. [分享](../tests/integration/test_book_workflow_share.py)时，重新检查链接、收件人、窗口、账号和主动联系许可。失败后先确认对端是否收到了原操作。即使后来查到送达，账号换绑或内容改变后也不能把它记进另一个人的对话。

检查跨窗信息时，区分提炼后的事实和原句。[实际聊天请求](../tests/integration/test_cross_window_context.py)演示了如何同时检查可用内容、预算裁剪与撤销。保留内部来源便于发送前复核，模型和用户可见的引用列表不能自动获得原件标识。

### 平台、动作与结果

新接入器先读[贡献指南](../CONTRIBUTING.md)里的平台接入规范，再看[连接器运行时](../src/ling/kernel/connector_runtime.py)。需要按实例启停时，在应用启动处用 `register_factory` 登记生成 `SwapPlan` 的工厂，核对设置范围、实例切换和停止路径。[`speech.json` 的读取逻辑](../src/ling/ports/model_routing.py)只登记发言用途，平台收发还要接入实际连接器。区分平台协议必需的凭据与 Ling 额外提供的可选校验。

- 扩充角色输出中的动作，按[输出标签规范](OUTPUT-TAGS.md)让解析、目标绑定和执行使用一致的条件。普通消息通过 [`DeliveryService.deliver`](../src/ling/capabilities/delivery.py) 投递。`sent` 和 `delivered` 分别表示已发出和已送达，都不能证明对方已读。遇到 `uncertain` 时通过 `DeliveryService.reconcile` 核对原操作。
- 扩充 QQ 工具时，在[窗口动作](../src/ling/kernel/channel_actions.py)中沿 `project_tools`、`propose`、`dispatch` 核对目标、授权和确认。执行前复核实例、账号和当前许可。把平台证据交给[动作结算](../src/ling/capabilities/action_settlement.py)，相同对象的另一条记录不能替当前操作证明成功。

### 后台任务与恢复

以记忆提炼为例，沿[业务入口测试](../tests/integration/test_memory_object_evidence.py)先发送消息，再观察 `memory.extract` 被领取和处理。新增任务时检查三处。

1. 在业务事务中写入 `OutboxEvent`，明确主题、来源标识、修订和去重依据。涉及可遗忘材料时，沿用主体与遗忘代次的校验，避免已领取的旧任务写回撤销的内容。回滚时事件一起消失。必须同步生效的授权撤销或数据失效留在原事务中。
2. 在 worker 用 `@handler` 绑定处理器。事件主题进 `OUTBOX_TOPICS`，定时触发进 `PERIODIC_JOBS`。两种来源同时存在时，验证同一业务修订不会产生两次效果。专用媒体任务还要核对 [`MEDIA_CONSUMER_TOPICS`](../src/ling/ops/worker_progress.py) 与主消费者的排除范围。
3. 用 `dispatch_manifest()` 检查登记关系。对于发件箱任务，再从真实生产者跟到 `drain_outbox` 和最终写入。只添加主题名不能产生事件。按原业务标识处理重复领取和迟到回执。等待远端时尽量释放业务事务，返回后再[复核原请求与权限](../tests/integration/test_turn_wait_transactions.py)。请求可能已发出而回执丢失时先查证，避免重复外发。

## 兼容旧数据和旧客户端

**数据库迁移**从所属 ORM 模型开始。新模块要能被 `import_all_models()` 加载，确保迁移和建表看到相同元数据。提交带正确 `down_revision` 的 Alembic 修订，在隔离 PostgreSQL 上从旧数据升级，检查约束、索引、现有记录和新写入。可回退的修订验证降级再升级，不可逆的变更说明数据保留和恢复办法。为旧事件保留必要的读取和去重逻辑，停用功能时仍要能核对已发操作。

**跨端接口**若需要导出 v1 模型的 JSON Schema，先核对[导出列表](../scripts/export_contracts.py)中的 `EXPORTED`，从仓库根目录运行 `python scripts/export_contracts.py`，核对并提交 [`contracts/v1/`](../contracts/v1/) 的变化。保留已有版本语义。严格解析的旧读端可能拒绝新增字段，要用实际读端验证。轮次事件流和停止回执沿用各自的格式，不要统一补上 `schema_version`。

以停止为例，`stopping` 表示仍在处理。恢复连接时按轮次和尝试编号核对[持久化结果](../src/ling/kernel/turn_settlement.py)。用[轮次样本](../tests/fixtures/turn_receipts.json)对照真实路由，再检查两端遇到旧版缺字段、明确失败、尚未确定和另一轮尝试的迟到消息时如何显示。

## 怎样知道已经接通

所有者可以通过[只读诊断](../src/ling/api/routes/ops.py)定位问题。

- `GET /v1/health/assembly` 列出后台主题、内置工具、平台与模型职责。先看来源、绑定和冲突，再看对应消费者近期是否报告过轮询。`unobserved` 表示缺少近期证据。轮询记录只能证明消费者曾经检查过队列。清单不覆盖所有插件的运行状态。
- `GET /v1/health/assembly/windows/{window_id}` 只查询所有者本人可访问的当前角色普通窗口。`candidate` 表示暂未发现静态限制，`conditional` 仍需当轮条件，`blocked` 和 `unknown` 分别表示已知限制和依据不足。`pending` 分列待核对投递、过期未知投递、轮次核对、渠道动作和人工确认。同一条回复可能占多项。参见[全局装配](../tests/integration/test_assembly_catalog.py)与[窗口权限测试](../tests/integration/test_window_assembly.py)。

最后从实际入口做一对能区分结果的检查。正常路径要看到处理器的参数、提交后的记录或能关联到原操作的回执。再只改变一个条件，例如保留登记但拿掉消费者、提案后撤权、用同名窗口的回执替换原回执。对应测试应能发现缺失、阻止实际调用或拒绝错误归属。若两种情况都通过同一个成功断言，就还缺少能证明这一步的证据。
