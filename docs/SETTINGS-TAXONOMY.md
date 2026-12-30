# 功能设置分类法（现状）

> **这份文档描述现状，不是许愿池。**
> 每条结论后面都给 `文件` + 符号锚点（导出常量 / 函数名 / 测试用例名）。文档与代码不一致时以代码为准，并修文档。
>
> 后端分类描述数据和接口归属。前端按使用场景组织入口。切换人设不改变系统能力，也不授予任何窗口权限。

---

## 0. 权威在哪里（以及「两类权威」）

有两套不同的东西，历史上一直被混为一谈，这次分开：

| 权威 | 位置 | 回答什么问题 | 本次 IA 是否改动 |
|---|---|---|---|
| **后端分类法** | `src/ling/settings/taxonomy.py` 的 `CATEGORIES` | 「这个设置项属于哪一类决策」「它从哪个 API 编辑」 | **未改**（仍是 9 类） |
| **前端导航** | `Navigation.tsx` 的 `NAV_REGISTRY` 和 `SettingsHub.tsx` 的 `SETTINGS_GROUPS` | 哪些角色能看见哪些入口 | 系统能力从人设页移出 |

- `editable_route` 指向后端编辑接口，各功能在控制台的入口见 §1。
- 记忆、对话、生活策略共用 `/v1/settings/config` 的不同段。语音、回复规则、群聊回复和工具选项共用 `dialogue`，各页只提交本页字段。
- 唯一例外是**用户自己的时区**（`GET/PUT /v1/settings/preferences`，存
  `user_preferences` 表）：它不是"她的行为调参"，而是**你在哪儿**，同时改变 ⑤（何时开口）
  与 ⑧（"今天"的边界）两个决策，没有哪一类独占它；因此它以「你的本地时间」小节的形式
  直接放在 `/settings` 页首，**不进配置修订、不走草稿/发布**。
  解析优先级 DB 偏好 > `LING_USER_TIMEZONE` > `Asia/Shanghai`，
  唯一实现在 `ling/settings/user_preferences.py`。

### 0.1 当前事实（一句话版）

- 后端：**9 类**，其中 `editable_route` 非 None 的 **6 类**。
  被测试锁死：`tests/unit/test_settings_taxonomy.py` 的 `test_editable_count_is_exactly_six_today`
  （断言 `labels == ["对话与主动性","权限与隐私","模型与生成","生活与活动","记忆与学习","身份与人格"]`）。
- 个人设置提供时间偏好、账号与隐私。对话、模型、渠道和工具在系统导航中各有独立入口。

## 1. 控制台入口

| 位置 | 功能 | 地址 |
|---|---|---|
| 日常 → 人设 | 身份、性格、打字速度、场景、叙事边界与角色档案 | `/persona` |
| 日常 → 对话设置 | 回复规则、免打扰、主动联系和调试 | `/settings/dialogue` |
| 日常 → 对话设置 → 群聊 | 群聊回复、点名、发言预算和分群设置 | `/settings/dialogue?tab=groups` |
| 日常 → 对话设置 → 语音 | 语音意愿、消息音色与参考素材、[实时通话声线](VOICE-CALLS.md) | `/settings/dialogue?tab=voice` |
| 日常 → 对话设置 → 表情包 | 表情库、审核和平台能力 | `/settings/dialogue?tab=expressions` |
| 系统 → 工具与插件 → 通用能力 | 工具调用、网页和 B 站搜索、工具状态、插件授权与手动选视频 | `/extensions?tab=capabilities` |
| 系统 → 工具与插件 → QQ 授权 | 窗口和设备授权、确认和回执 | `/extensions?tab=qq` |
| 系统 → 工具与插件 | 标准 MCP、外部插件 | `/extensions?tab=mcp`、`/extensions?tab=plugins` |
| 系统 → 渠道与设备 | 消息接入、群消息接收状态、直播间与电脑配对 | `/extensions` |
| 系统 → 模型与生成 | 实例、职责绑定、密钥 | `/settings/model` |
| 系统 → 个人设置 | 时区、权限与隐私、登录名与密码 | `/settings` |

对话设置和工具与插件由所有者管理。管理员仍可通过外部插件页 `/settings/plugins` 查看工具状态。前端通过 `allowedPages` 和 `mainPage` 控制导航、搜索和直接访问，实际权限以服务端校验为准。

## 2. 旧地址与重定向

| 旧地址 | 新地址 |
|---|---|
| `/persona?tab=dialogue` | `/settings/dialogue` |
| `/persona?tab=expressions` | `/settings/dialogue?tab=expressions` |
| `/settings/memory` | `/memory?tab=settings` |
| `/settings/life` | `/world?tab=rhythm` |
| `/settings/identity` | `/relationships` |

`route.ts` 的 `parseRoute` 对人设页的旧参数单独处理，其他路径查 `LEGACY_REDIRECTS`。未知的设置路径返回 `notFound`。壳层的 `legacyTo` 通过 `replaceState` 替换旧书签，不增加后退次数。`tabs.ts` 的 `dialogueTabFromHref` 与 `extensionsTabFromHref` 读取分区，未知值分别回到回复规则、消息渠道。

## 3. 后端分类树（9 类，未改）

```
功能设置
│
├─① 身份与人格 ────────────── 改「它是谁」
│   ├─ 运行身份 ····· persona_id / actor_id
│   └─ 稳定人格 ····· 名字·自称·system_prompt·traits·boundaries
├─② 语言与声音 ────────────── 改「它说成什么样」
│   ├─ 说话方式 ····· 正式度·分句长度·口语化·颜文字
│   └─ 声音呈现 ····· 语速·音色·何时发语音而非文字
├─③ 模型与生成 ────────────── 改「谁来算」
│   ├─ 职责绑定 ····· ModelRole 全集（见 §7），可跟随默认槽位或指定职责（见 §7.1）
│   ├─ 供应商与凭证 · provider(fake/openai_compatible/anthropic/chat_responses/local) + 密钥
│   ├─ 请求设置 ····· 首次有效响应与整体时限·单次输出上限·每日共享额度
│   │                  供应商可单独设置时限、收紧输出上限、另设单家日额度
│   └─ 主备模型 ····· 备用顺序·主备共用一次请求的整体时限
│                      （温度不再是配置项：请求不发该字段，用上游默认值）
├─④ 记忆与学习 ────────────── 改「它记住/学会什么」
│   ├─ 记忆形成 ····· 抽取阈值·保留期·压缩级联
│   ├─ 召回 ········· top_k·融合权重·重排开关
│   └─ 学习 ········· 黑话采纳阈值·口癖习得·风格漂移上限
├─⑤ 对话与主动性 ──────────── 改「要不要开口」
│   ├─ 对话节奏 ····· 回复延迟·打断策略·分段阈值
│   └─ 主动联系 ····· 每日上限·免打扰时段·各原因开关
├─⑥ 渠道与连接 ────────────── 改「从哪条线走」
│   ├─ 接入配置 ····· OneBot api_base·self_id·token / 微信开关
│   └─ 渠道能力 ····· supports_group·supports_proactive（只读）
├─⑦ 权限与隐私 ────────────── 改「准不准」
│   ├─ 能力授权 ····· camera·location·publish·跨设备读取
│   └─ 信息边界 ····· 隔离模式·记忆保留期·跨窗口可见范围
├─⑧ 生活与活动 ────────────── 改「它自己在干嘛」
│   ├─ 作息与场景 ··· 睡眠时段·专注时长·场景 TTL·精力衰减
│   └─ 活动与目标 ··· 活动配比·目标回顾间隔·日程来源
└─⑨ 系统与部署 ────────────── 改「服务怎么跑」
    ├─ 启动与数据 ··· host·port·database_url·data_dir
    └─ 运行管理 ····· test_mode·拒绝日志·告警 webhook·备份·引导管理员
```

**9 个动词**：是谁 → 怎么说 → 谁算 → 记什么 → 开不开口 → 走哪条线 → 准不准 → 在干嘛 → 怎么跑。

分类轴只有一条：**这个设置直接改变哪一个系统决策。**
不是按代码模块分，不是按存储位置分，不是按生效阶段分。

### 3.1 每类的 `editable_route` 与「前端入口在哪」

| # | 类 | `editable_route` | 类 `key` | 前端编辑入口（现状） |
|---|---|---|---|---|
| ① | 身份与人格 | `/v1/persona` | `identity` | `/persona`（人设页，**不在设置**） |
| ② | 语言与声音 | `None` | `expression` | 语音意愿和音色由 `dialogue` 保存，见 §9 |
| ③ | 模型与生成 | `/v1/settings/config` | `model` | **`/settings/model`** |
| ④ | 记忆与学习 | `/v1/settings/config` | `memory` | `/memory?tab=settings`（**不在设置**） |
| ⑤ | 对话与主动性 | `/v1/settings/config` | `dialogue` | `/settings/dialogue`、`/extensions?tab=capabilities` |
| ⑥ | 渠道与连接 | `None` | `channel` | `/extensions` |
| ⑦ | 权限与隐私 | `/v1/consents` | `privacy` | **`/settings/privacy`** |
| ⑧ | 生活与活动 | `/v1/settings/config` | `life` | `/world?tab=rhythm`（**不在设置**） |
| ⑨ | 系统与部署 | `None` | `system` | 无（部署/env） |

工具开关在 `dialogue` 段。QQ 窗口授权由 `/v1/settings/qq-capabilities` 相关接口独立管理。有效绑定的 OneBot 群可在 QQ 授权页单独允许[独处时浏览本群](TOOL-DISCOVERY.md)。只授予群聊清单读取权限不会自动开放独处浏览。角色档案、服务配置和平台回执分别保存。

### 3.2 为什么 ③④⑤⑧ 共用 `/v1/settings/config`

那是同一份修订的不同段落，不是四份权威——它们本来就该在同一份配置里原子发布、一起回滚。
`editable_route` 表达的是「从哪进去」，不是「存在哪张表」。

④⑤⑧ 的表单共用 `PolicyForm` 组件：结构一样，复制三份会让上一轮踩过的坑
（输入框 `min=1 step=5` 让默认值 120 非法，浏览器静默拦截提交）在其中一份里重演。
⑤ 的免打扰用 `kind: 'minutes'`——存的是「当天第几分钟」，但界面上是时间选择器。

---

## 4. 每类的硬边界

边界必须是**可执行的判别问题**，不是形容词。

| # | 一级类 | 它控制的决策 | 硬边界问题 |
|---|---|---|---|
| ① | 身份与人格 | 由哪个角色行动，其跨情境的稳定行为倾向 | 固定模型、表达格式、当前情境后，改它是否仍改变角色身份或稳定偏好？ |
| ② | 语言与声音 | 一次交互如何被表述 / 呈现为文字或语音 | 已决定要交互、引擎与渠道已定后，改它是否改变措辞或声音呈现？ |
| ③ | 模型与生成 | 哪个模型执行职责、推理预算、解码与回退 | 期望表达不变时，改它是否改变 provider/model/凭证引用或推理控制？ |
| ④ | 记忆与学习 | 哪些经历被提取、保存、召回或转化为习得内容 | 允许处理的数据范围不变时，改它是否改变记忆形成/召回/学习决策？ |
| ⑤ | 对话与主动性 | 是否、何时、以何频率开始或接续交流 | 生活状态与表达形式不变时，改它是否改变发起/应答交流的决策？ |
| ⑥ | 渠道与连接 | 经哪个适配器、账号、端点、协议能力传递 | 交流意图与内容不变时，改它是否只改变连接或渠道可承载能力？ |
| ⑦ | 权限与隐私 | 某项能力或数据流在当前范围内是否被允许 | 功能策略不变时，改它是否改变调用能力/读写数据/可见范围的准许结果？ |
| ⑧ | 生活与活动 | 角色何时处于什么场景、做什么活动、推进什么目标 | **完全不发送消息时**，改它是否仍改变日程/presence/activity/goals 的状态转移？ |
| ⑨ | 系统与部署 | 服务如何启动、连接数据源、运行管理 | 换掉角色及其交流策略后，改它是否仍决定监听/DB连接/test_mode/告警？ |

### 几个容易混的实例

| 设置 | 归 | 理由 |
|---|---|---|
| 主动联系的频率 | ⑤ | 行为偏好 |
| 是否允许用摄像头 | ⑦ | 准许裁决，独立于偏好 |
| 记忆最大保留期限 | ⑦（**实现寄存在 ④ 的 memory 段**，见 §5.1） | 信息边界（数据能留多久） |
| 为提升召回调整的记忆衰减 | ④ | 检索质量，不是保留边界 |
| `speech.tts` 用哪个 provider | ③ | 决定*谁执行*语音职责 |
| 语速 / 音色 / 何时发语音 | ② | 决定*这次语音交互怎么进行* |
| 日程何时结束 | ⑧ | 生活事件 |
| 日程结束后要不要联系用户 | ⑤ | 把状态转成交流的决策 |
| 学到的口癖、群聊黑话 | ④ | 习得内容，不是配置 |
| 明确设定的长期偏好 | ① | 人格配置 |
| 当前情绪 / 当前目标 | —— | **业务事实，不是设置** |
| `supports_proactive` | ⑥ 只读 | 平台能力探测结果，不是用户策略 |

---

## 5. 归属判定序列

**先原子化，再按序问，第一个「是」即答案。**

```
0. 原子化
   ├─ 复合开关拆成原子项
   └─ 排除业务事实（当前情绪/当前目标/学到的口癖/一次授权记录）
   ↓
1. 直接改变"准不准"？                  → ⑦ 权限与隐私
2. 期望表达不变，改变执行引擎？          → ③ 模型与生成
3. 交流意图不变，改变通路？              → ⑥ 渠道与连接
4. 允许处理范围不变，改变记忆/学习？      → ④ 记忆与学习
5. 完全不对外说话，仍改变生活状态？      → ⑧ 生活与活动
6. 生活状态不变，改变"何时开口"？        → ⑤ 对话与主动性
7. 引擎已定，改变措辞或声音呈现？        → ② 语言与声音
8. 脱离具体交互，改变身份/稳定倾向？     → ① 身份与人格
9. 改变启动/连接/告警？                → ⑨ 系统与部署
   ↓
都不是 → 不要硬塞进⑨。先查它是不是根本不是设置，或分类法缺了一种决策
```

> 这个序列判的是**归属**，不是**入口**。判出「这是 ⑤ 对话与主动性」之后，
> 还需按 §1 确认用户可见的设置位置。

### 顺序本身是防线：三个最容易误判的位置

| 位置 | 错法 | 为什么必须保持这个顺序 |
|---|---|---|
| **⑦ 在 ④ 之前** | 「允许跨窗口读记忆」被放进记忆类 | 它是数据边界，不是记忆策略。读的对象是记忆不代表归类是记忆 |
| **③ 在 ② 之前** | `speech.tts` 因名字带 `speech` 被放进声音类 | 名字不是证据，决策点才是 |
| **⑧ 在 ⑤ 之前** | 「日程结束」被主动性吞掉 | 若先按触发结果分类，一切生活设置都会被主动性吸走 |

**⑨ 放最后**有实际理由：防止「今天存在 env 里」变成归类理由。
`LING_HOST` 是部署类，但一个值来自 env **并不使它**成为部署类。

---

## 5.1 存储与生命周期

功能分类与存储位置**分开判定**。对每个原子值按序处理：

| 序 | 判定问题 | 存放位置 |
|---|---|---|
| 1 | 是运行中产生/改变的事实、事件、学习结果、一次具体授权记录？ | **业务表** |
| 2 | 必须在配置服务可用前提供，且不覆盖已发布配置？ | **环境变量** |
| 3 | 是 provider/渠道运行时使用的秘密值？ | **加密凭证库** |
| 4 | 是你选择的、需要草稿→校验→发布→回滚的持续策略？ | **DB 配置修订** |

配置修订的不变式（`src/ling/settings/service.py`）：同一时刻只有一个 `published`；
已发布不可变，改动一律新建草稿；密钥只存密文 + 后四位 + 指纹，快照里只有
`has_secret` / `secret_last4`。

### 为什么权限授权不能只存环境变量

环境变量只负责启动必需项，且**不能覆盖已发布配置**。它无法表达：
可发布/可回滚的运行策略、`per_window` 这类范围化授权、带 `valid_until` 有效期且可撤销的授权记录。

一次界面动作可能涉及不同记录，但**不应压成一个键**。例：「允许摄像头」可能同时涉及
宿主是否提供该能力 / 已发布的授权策略 / 某次交互中的具体授权记录——三者生命周期不同。

### 5.2 ④ 记忆与学习 的实际实现与生效口径

④ 的 memory 段通过 `GET /v1/settings/config` 读取，通过草稿和发布接口修改。
**2026-11 之前它们能存、能发布、能回显，但运行时根本不读**——`MemoryService.__init__`
支持 `policy=`，所有生产构造点却都是 `MemoryService(session)`，于是永远用代码默认值。
现在改成下面这样，改任何一条都要同时改本节。

| 参数 | 真正作用于 | 生效时机 | 没配置时的默认 |
|---|---|---|---|
| `relative_score_floor` | `MemoryService.recall` 的最终相关性下限：低于 `第一名分数 × floor` 的命中被丢掉 | 下一轮对话 | 0.35 |
| `recency_half_life_days` | 召回排序的「新近度」一路（RRF 的一个排名信号） | 下一轮对话 | 120 |
| `rerank_top_n` | **只在配置了重排模型时**决定前 N 条送去精排 | 下一轮对话 | 20 |
| `max_retention_days` | 保留期硬上限：召回过滤 + `memory.archive` 归档 + 写入时盖章 | 立刻对「上限下调」生效；上调只影响之后写入的行 | 3650 |
| `max_injected_memories` | 每轮自动带入的旧记忆上限，范围为 0 到 12 条。0 关闭自动召回 | 下一轮对话 | 3 |

**生效路径（谁把策略交给谁）**

| 进程/入口 | 构造点 | 策略来源 | 时机 |
|---|---|---|---|
| api / web 轮次 | `kernel/turn.py` → `ContextCompiler(..., memory_policy=config.memory)` | 本轮 `EffectiveConfig` | **下一轮**生效；进行中的轮次用旧快照 |
| worker `memory.extract` | `worker.py` → `MemoryService(policy=await published_memory_policy(session))` | 已发布修订 | 下一个 outbox 事件 |
| worker `memory.archive` | 同上 | 已发布修订 | 下一次维护事件 |
| 手工写入 / 纠正 | `api/routes/manage.py` 的 `POST /v1/memory`、`.../supersede` | 请求时的 `ConfigService.effective()` | 立刻 |
| 列表/看板读取 | `GET /v1/memory` 等 | 不消费策略 | —— |

**多进程可见性**：设置没有进程内缓存。每个进程在自己那一轮/那个事件里
`SELECT ... WHERE state='published' ORDER BY revision DESC LIMIT 1`，
所以 "api×2 + worker" 三个进程都在**下一次查库**时看到新修订，不需要重启、也不需要缓存失效广播。
已开始的轮次不会中途换策略。

**`max_retention_days` 与行级 `retention_days` 的裁决**

1. **策略是硬上限**：实际保留期 = `min(行内 retention_days, max_retention_days)`。
   调小上限**立即**对所有存量行生效（隐私边界要能立刻收紧）。
2. **行内值是写入时的快照 + 可以更短的请求**：行内只能更短，不能更长。
3. **写入时按当时的策略盖章**：`propose()` 写 `retention_days = max_retention_days`。
   不盖的话列默认 365 会把策略默认 3650 永远压住——这正是「设置里填 3650 永远不生效」的另一半原因。
4. **上调上限不改写存量行**：已写入的行保留期是审计事实，不回头改。
5. **情节（Episode）没有行级保留期**：它的**召回**受同一上限约束（按 `occurred_at` 起算），
   **归档**仍由 `memory.archive` payload 的 `episode_days`（默认 180 天）决定。两个旋钮管两件事。

**`rerank_top_n` 在没配重排模型时不生效（已明标）**

重排提供方走环境变量 `LING_RERANK_*`（`domains/memory/providers.py`），
**不经过设置页的模型绑定**。没配时：检索只有 BM25 与向量两路融合排序，`rerank_top_n` 是纯空转；
`MemoryService` 构造时每个进程打一条 INFO；记忆页「记忆与学习」明确写「这一项在未配置重排模型时不生效」；
`GET /v1/settings/config` 的 `memory` 段**形状不变**（值照常回显），假的是「存下来就等于生效」——
后者由 UI/文档澄清。要让它真生效：配 `LING_RERANK_API_KEY` 后重启进程。
`memory.rerank` 这个模型职责仍是保留角色（见 `RESERVED_PROFILES`），绑它不会改变这里的行为。

---

## 6. 缺陷记录

### 6.1 公开发布授权两套并行机制

**原状**：`LING_ALLOW_PUBLIC_PUBLISH` 在 `capabilities/publishing.py` 里被当作最终授权闸门；
同时 `ConsentRule(scope="public_publish")` 被 `domains/consent/service.py` 真实读写。
两者互不知情——env=1 绕过一切授权记录，consent 授权了又因 env=0 发不出去。

**修法**：把两层拆开，各自只答自己的问题。

| 层 | 存哪 | 答什么 | 实现 |
|---|---|---|---|
| 宿主能力 | 启动配置 `LING_ALLOW_PUBLIC_PUBLISH` | 这台部署是否提供发布能力 | `PublishingService(capability_enabled=...)` |
| 主体授权 | 业务表 `ConsentRule(scope="public_publish")` | 这个 subject 是否被允许发布 | `create_draft(..., consent=ConsentService)` 内 `is_active` |

- `create_draft` 由 sync 改 async，**必须**传 consent；传 None 失败关闭
- 错误文案改为指路 `scope=public_publish`，不再误导人去改环境变量
- `GET /v1/publishing` 改报三态：`capability_enabled` / `consent_granted` / `can_publish`，
  并**移除**旧的单布尔 `enabled`

**回归**：4 项单元 + 2 项集成。已实测把 consent 检查去掉后两条测试变红。

### 6.2 OneBot 的主动联系能力

部署变量 `LING_ONEBOT_PROACTIVE` 默认开启。实际投递还需核对已发布配置和目标范围。QQ 官方接入仍需独立授权。

**原状**：`capabilities/channels.py` 里有两处把它读成 `supports_proactive`：
`onebot_config()` 的 `OneBotConfig(...)` 调用里读 `LING_ONEBOT_PROACTIVE`，
`qqbot_config()` 的 `supports_proactive=bool(get("qqbot_proactive"))`，
但这个事实没有暴露在任何接口上，设置面看起来像一个可以随便开关的偏好。

**修法**：`GET /v1/channels` 新增 `onebot.capabilities_readonly`
（`supports_group` / `supports_proactive`），并注明「只读展示、不可在设置里开关；
要改请调环境变量后重启」。设置界面不得把它做成开关。

---

## 7. ModelRole 全集（③ 职责绑定的实际内容）

`src/ling/contracts/v1.py` 声明了 16 个职责，其中 11 个可在「模型与生成」配置。

```
dialogue.fast        dialogue.deep        dialogue.group
life.plan            life.action
memory.extract       memory.embed         memory.rerank
perception.vision    perception.video     speech.asr
speech.tts           realtime.voice       moderation.advisory
reflection           planning
```

`reflection`、`planning`、`dialogue.deep`、`moderation.advisory` 与 `realtime.voice` 保留兼容，不在设置页提供选择。日程使用 `life.plan`，旧的 `planning` 绑定不会自动启用。

`perception.video`（看视频）是后加的：职责名与「视频」槽位先落地，
**但媒体描述链路没有给它自动路由**——用户的要求是「不是每个视频都去读，只有
她自己主动想读那个视频时才读」（逐条自动描述白烧 token）。所以
`domains/media/describe.py` 的默认行为与以前完全一致（构造时给的 `profile`，即识图）；
接线时由「她想看才看」那一侧显式传 `VIDEO_PROFILE`（`kind=video` 不会自动切换）。

能力仍按 `chat` 判——**不新增 `video` 能力**，否则所有现有供应商都会被判不匹配、
绑定全红。能不能看懂视频取决于**具体模型**（同一 kind 下既有纯文本也有多模态），
所以那句话写在槽位说明（`SLOT_HINTS`）里，由用户挑模型。

### 7.1 五个默认槽位

五个默认槽位可按需设置。生活职责默认沿用原有选择，单独指定后独立生效。

| 职责 | 默认来源 |
| --- | --- |
| `dialogue.fast` | 快速 |
| `dialogue.group` | 日常 |
| `perception.vision` | 识图 |
| `perception.video` | 视频 |
| `memory.extract` | 创作 |
| `life.plan` | 跟随 `memory.extract`，负责日程大纲、细化和临时重排 |
| `life.action` | 跟随 `dialogue.fast`，负责自主活动的动机和下一步选择 |
| `memory.embed` / `memory.rerank` | 可单独绑定。未绑定时检查环境配置 |
| `speech.asr` / `speech.tts` | 可单独绑定语音识别和合成服务 |

槽位和职责随配置修订发布、回滚。`explicit` 表示单独指定，`slot` 表示跟随默认来源。
`unbound` 仅用于请求删除检索或语音的绑定，不写入修订。

`EffectiveConfig.resolve_profile` 同时供路由、草稿预览和生效配置使用。
有槽位的职责在单独指定失效时可改用本槽位。群聊、记忆提炼仍兼容旧版借用日常对话的规则。
生活职责默认跟随原职责的实际结果。单独指定后模型不可用，或主动停用时，不会自动换回上游。
详见[生效规则和用量范围](API-WEB-V1.md#41-默认槽位与实际生效)。

---

## 8. 未验证 / 待补（现状）

| 项 | 状态 |
|---|---|
| ②语言与声音、⑥渠道与连接、⑨系统与部署 | 分类上的 `editable_route` 为 `None`。音色和接入配置的实际入口见 §1。 |
| ①④⑤⑧ 的编辑面 | 见 §1 和 §3.1。 |
| 9 类是否最优、两级导航是否有依据 | **未验证**。现有事实只证明「13 个绑定一页放得下」和「748 扁平键会烂」，两者都不能推出 9 或 2。验证方法见下 |
| 实时语音 | [角色通话](VOICE-CALLS.md)使用独立的 `dashscope_call` 连接和人设声线。`realtime.voice` 仍不作为通用模型槽位分配 |
| 隔离模式能否运行中切换 | 未验证。`awareness/service.py` 有连续↔按窗口迁移的约束注释 |
| `moderation` 未来策略 | 若出现独立内容裁决设置，需确认它改的是准许裁决/对话决策/表达决策，**不能因同属一个代码域就预先归类** |

> 与旧版的差别：旧版这里写「3 类尚无设置面」并把 ⑤⑧ 也列进去，与 §0 自相矛盾。
> 现在如实写：⑤⑧ **有设置面**，只是入口在领域页。

### 9 类是否可用的验证方法

拿一份接近未来规模的设置清单（数百项），做「我要改 X」的定位任务，记录：首次选中的类别、
最终是否找到、回退次数、用时。与「合并争议类别」的版本对比。
若 9 类持续使定位更慢或首次归属更不一致，就合并或改名。
单用户产品以该用户的任务表现为准。**在拿到这组数据之前，本文档的 9 类是一个待验证方案，不是已验证结论。**

---

## 9. 语言与声音的界面约束

「系统 → 模型与生成」负责语音合成与识别模型绑定。「日常 → 对话设置 → 语音」负责语音意愿与音色。修改消息音色不会调整引擎绑定。实时通话声线按人设保存到 `dialogue.call_voices`，指向已试听的本地版本。设备的私聊与字幕权限由「渠道与设备」单独管理。

## 10. 新增设置项时的检查清单

1. 使用 §5 确定后端分类。
2. 按作用范围选择角色、个人、系统或会话入口。系统能力与账号授权放在人设外。
3. 导航和搜索同步应用访问限制，检查直接访问和旧书签。
4. 若放领域页：用 `tabs.ts` 的 `*TabHref` 约定，`?tab=` 深链，**未知值回默认 tab 且不抛异常**。
5. 后端 `taxonomy.py` 的 `editable_route` 指向**真实存在**的 GET 端点（`test_settings_taxonomy.py` 的 `test_editable_route_exists_in_app` 会验）。
   若因此改变了「可编辑类数」，**主动**更新 `test_editable_count_is_exactly_six_today`。
6. 加/改设置项要同时改本文件对应小节，并给 `文件` + 符号锚点。

---

## 11. 依据索引（本文件所有断言的出处）

| 断言 | 出处 |
|---|---|
| 个人设置 | `clients/web-console/src/components/SettingsHub.tsx` 的 `SETTINGS_GROUPS` |
| 迁出项只指路 | `SettingsHub.tsx` 的 `MOVED_HINT` 定义与 `MOVED_HINT.map(...)` 渲染处 |
| taxonomy 失败不挡路 | `SettingsHub.tsx` 的 `load` / `decorate`、错误 banner 渲染块 |
| 重定向表三条 | `clients/web-console/src/route.ts` 的 `LEGACY_REDIRECTS` |
| 精确查找 + notFound 兜底 | `route.ts` 的 `parseRoute`（精确键查找、`notFound` 兜底） |
| `/settings/about` 仍在 | `route.ts` 的 `parseRoute` 里 `/settings/about` 分支、`Navigation.tsx` 的 `VERSION_NAV`、`update_browser.mjs` 的 `openAbout` |
| `replace: true` | `App.tsx` 的 `AppShell` 里 `legacyTo` effect、`route.ts` 的 `navigate` 中 `replace` 分支 |
| 首帧渲染目标页 | `App.tsx` 的 `mainPage` 里 `legacyRedirect` 分支 |
| tab 深链 | `tabs.ts` 中的对话、扩展和世界页签函数，以及 MemoryPage 的记忆分区函数 |
| 后端 9 类 | `src/ling/settings/taxonomy.py` 的 `CATEGORIES`（各 `label` 见各类的 `label=` 字段） |
| 可编辑恰好 6 类（测试锁） | `tests/unit/test_settings_taxonomy.py` 的 `test_editable_count_is_exactly_six_today` |
| `editable_route` 诚实性锚 | `taxonomy.py` 模块头注释里 `editable_route` 的说明、`Category.editable_route` 字段、`test_settings_taxonomy.py` 的 `test_editable_route_exists_in_app` |
| 表外必须 notFound（测试） | `dashboard.test.ts` 的「表外路径一律 notFound（重定向不许掩盖真 404）」、`nav.test.ts` 的「表外路径一律 notFound（重定向表不许变成通配）」、`about.test.ts` 的「未知设置子路径落到 notFound，不再静默回聊天页（契约修正）」 |
| tab 契约测试 | `clients/web-console/src/tabs.test.ts` |
</content>
