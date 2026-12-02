# 群聊性格 / 群黑话 / 兴趣度门控：Web 控制台对接说明（QQ Phase 3）

后端：`feat/memory-graph-v2` 上的提交 04fc7be「feat(onebot): 实现 QQ 群文化与兴趣度门控」
（`src/ling/api/routes/group_culture.py`、`domains/memory/group_jargon.py`、`kernel/cadence.py`）。
前端：`clients/web-console/src/{api.ts,types.ts,groupCulture.ts}`、
`components/GroupCulturePanel.tsx`、`components/GroupDecisionBadges.tsx`、`components/LogsPage.tsx`。

## 前端依赖的后端行为

| 接口 | 前端怎么用 |
|---|---|
| `GET /v1/group-culture/groups` → `CultureOut[]`（裸数组） | 群选择器。没存过设置的群带默认值、`updated_at=null`，选项上标「默认设置」。后端不给群名，只显示群号。 |
| `PATCH /v1/group-culture/{gid}/settings`（`exclude_unset`） | 只发改了的键。性格三项（`activity_level` / `repeat_willingness` 0–1、`poke_preference`）点「保存」才发；两个黑话开关点了就发，失败回滚。 |
| `GET /v1/group-culture/{gid}/jargon` → `JargonOut[]` | 词条列表。 |
| `POST /v1/group-culture/{gid}/jargon` | 按「群 + 归一化词条」upsert，`extra=forbid`，**不能带 `id`**。`meaning` 必填，所以切可见性 / 启停也发整条（term、meaning、usage_example、tone、weight、visibility、enabled）。 |
| `DELETE /v1/group-culture/{gid}/jargon/{id}` → 204 | 两步确认后删除。 |
| 日志事件 `group_interest_decided` | 日志行下显示 `群聊决策: <decision> · score=<0.00> · <原因>`，只认这个事件名。 |

由 upsert 语义带来的界面取舍：

- **编辑时词条名只读**。改名在后端等于新建一条，旧的还在；要改名就删掉再新增。
- **新增同名词条前端先拦下**（按与后端 `normalize_term` 相同的 NFKC + 空白 + 大小写归一化比较），
  否则会静默覆盖已有词条的释义。
- **任何保存都会把来源记为 `manual`**（后端行为）：给自动学到的词条切一下可见性或启停，
  它就变成「手动」，此后不再参与自动衰减与合并。界面以服务端返回为准显示来源。

## 后端还缺的（前端已预留，数据到了就会显示）

1. **跨群接梗提示没有数据源**。`context.py` 把 `mutual_group_jargon_count` 写进了
   `compiled.meta`，但 `turn.py` 的 `context_compiled` 事件只拷贝白名单里的键
   （`experience_recall`、`light_turn` 等），这个计数进不了日志。前端会在任何日志属性里
   出现 `mutual_group_jargon_count > 0` 时显示「命中共同群友的跨群梗 ×N（来源群不公开）」。
   后端把这个键加进那个白名单即可。按后端设计，来源群与群友身份不对外暴露，前端也不显示。
2. **轮次遥测不含群聊决策**。决策写在 `turns.group_interest` 和 `group_interest_decided`
   日志里，`GET /v1/telemetry/turns` 读的是另一份文件存储，没有这个字段，所以只在日志页显示。
3. **没有群名**。`/groups` 只返回群号。

## 原因码文案

与 `kernel/cadence.py::evaluate_group_interest` 同步，见 `groupCulture.ts::DECISION_REASON_LABELS`：
`directly_addressed`、`quiet_hours`、`group_budget_exceeded`、`topic_interest`、`repeat_chain`、
`watch_topic`、`light_interest`、`watch_complete`、`low_interest`。不认识的码原样显示。
