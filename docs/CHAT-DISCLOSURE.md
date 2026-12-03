# 隔离试聊：权限不是发言指令

本入口只把回答交给登录的角色所有者，**不会给模拟对象发消息**。用既有 Web 私聊窗口代表目标受众；服务端取自然人、角色、人设和隔离策略，不用昵称、模型猜测或对方自称匹配。B 的 Web 窗口可供所有者模拟 B 的视角，不会把继承批次的 owner_private 内容开放给 B。群、QQ 和归档窗口不开放试聊。

1. 从所有者日历或继承预览取得记录 ID 与当前修订。支持 `agenda_plan:<id>`（独立旧计划或 life_calendar 固定安排）、`schedule_intention:<id>`（本人录入的长日历意向）、`role-inheritance:<batch-id>:<claim-id>`（确认批次中角色知情的一项）。无授权时连忙闲也不提供。未能验证完整父来源的准备段、复合派生和周规则不提供。
2. `PUT /v1/disclosure/{window_id}/grant`，JSON 例如 `{"source_ref":"agenda_plan:…","source_revision":0,"expected_revision":0,"level":"busy","expires_at":"2030-01-01T00:00:00Z"}`。级别 none / busy / summary / detail。busy 对已确认约定只含时间范围，不含标题、地点或同行人；软意向不占时段，不能转为 busy。源修订、人设修订、遗忘代次、隔离修订改变或授权过期，旧权限失效；设为 none 即撤回。用 `GET /v1/disclosure/{window_id}/grants` 查授权修订，修改须带最新 expected_revision。
3. `GET /v1/disclosure/model` 查看供应方、目标主机、模型、配置版本和指纹。同意将**本次提问和获准字段**发送给该目标后，把返回对象原样作为 approved_target 传给 `POST /v1/disclosure/{window_id}/trial`，另传 message。目标变化拒绝调用，不回退到第二家。模型可主动提、被问到再提或不提，不逐句确认。
4. 试用未激活的候选人设时，grant/trial 都可带 preview_persona_id；必须是当前所有者的已确认可读批次。试聊不改活跃人设，无历史、工具、PromptSnapshot、连接器投递或逐字外发。收齐模型回复后重读登录身份、受众、来源和授权，只做一次结果交付；版本变化则丢弃正文返回 409。不会追溯收回已交付的信息或已发出的模型请求。

**普通聊天兼容性：** 此前任何私聊都可能读到角色的 upcoming 两条计划。普通聊天不再把未获授权的原始行程用于自我状态、日程对账或 prompt 透视；其余原有记忆/场景逻辑不变。普通 SSE、QQ 分段、离线 outbox 尚无端到端逐段复核，故不挂接新披露；不能用隔离试聊替代实群验收。

**验证：** 本地专用 PostgreSQL ling_test，设好 LING_DATABASE_URL 和 LING_TEST_DATABASE_URL。运行 `python -m pytest -q tests/integration/test_chat_disclosure.py tests/integration/test_self_view.py`。使用合成资料和离线模型替身，不涉及真实 QQ 或对外模型。
