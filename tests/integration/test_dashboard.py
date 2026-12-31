"""仪表盘聚合接口：分段结构、三态状态、失败隔离。"""

from __future__ import annotations

import pytest

pytestmark = pytest.mark.w0_web

SECTION_KEYS = {
    "activity",
    "affect",
    "presence",
    "proactive",
    # agenda 仍是"最多几件小事"的旧语义；today_outline / intent_teaser 是
    # 时间轴的摘要与未来意向，**并列**而不是替换它（设计 §7）。
    "agenda",
    "today_outline",
    "intent_teaser",
    "memories",
    "timeline",
    "relationship",
    "connectivity",
    "phone",
    # 媒体活动与「手机」**并列**：看视频 ≠ 看手机，合并会把具体事实说糊
    # （用户原话：「他在忙，可以给他变成他的真实活动状态」）。
    "media",
}


async def test_dashboard_returns_all_sections_with_status(logged_in) -> None:
    """首屏要的每一块都要在，且每块自带 status / as_of。"""
    response = await logged_in.client.get("/v1/dashboard")
    assert response.status_code == 200, response.text
    body = response.json()

    assert body["schema_version"] == "v1"
    assert body["generated_at"]
    assert set(body["sections"]) == SECTION_KEYS

    for name, section in body["sections"].items():
        assert section["status"] in {"ok", "empty", "unavailable"}, (name, section)
        assert section["as_of"], name


async def test_empty_and_unavailable_are_distinguishable(logged_in) -> None:
    """空数据与查询失败必须分开。

    混在一起的话，"她此刻没在做什么"和"读不到她在做什么"长得一模一样，
    而这两件事的处理方式完全不同（前者是事实，后者是故障）。
    """
    body = (await logged_in.client.get("/v1/dashboard")).json()
    # 全新库：活动与待发候选都应该是 empty 而不是 unavailable
    assert body["sections"]["activity"]["status"] == "empty"
    assert body["sections"]["proactive"]["status"] == "empty"


async def test_one_broken_section_does_not_break_the_page(logged_in, monkeypatch) -> None:
    """某一块查询炸了，其它块照常返回，整页不变成错误页。"""
    from ling.domains.activity.service import ActivityService

    async def boom(self, *, visibility=None):  # noqa: ANN001
        raise RuntimeError("模拟数据库抖动")

    monkeypatch.setattr(ActivityService, "current", boom)

    response = await logged_in.client.get("/v1/dashboard")
    assert response.status_code == 200, response.text
    sections = response.json()["sections"]
    assert sections["activity"]["status"] == "unavailable"
    # 其它块仍然正常
    assert sections["affect"]["status"] in {"ok", "empty"}


async def test_connectivity_reports_unbound_models(logged_in) -> None:
    """没绑定模型职责时，首屏必须看得出来——那是"她说不出话"的直接原因。"""
    body = (await logged_in.client.get("/v1/dashboard")).json()
    data = body["sections"]["connectivity"]["data"]
    assert "bound_model_roles" in data
    assert isinstance(data["channels"], list)
    for ch in data["channels"]:
        assert set(ch) >= {"channel", "configured", "reason"}


async def test_connectivity_separates_configured_from_proactive(
    logged_in, monkeypatch
) -> None:
    """「凭据齐全」和「能主动推送」是两件事，不能混成一个 configured。

    实测踩过：`qqbot_connector_status()` 在"有凭据但没申请主动推送"时返回
    (None, 原因)，仪表盘拿它判断 configured，于是把配好的渠道显示成
    "未配置"——用户会去翻凭据，而真正的问题是平台权限。
    """

    from ling.api.routes import dashboard

    monkeypatch.setenv("LING_QQBOT_APP_ID", "fake-dashboard-app")
    monkeypatch.setenv("LING_QQBOT_CLIENT_SECRET", "fake-dashboard-secret")
    # Exercise the actual probe and model binding, not the latency fallback.
    monkeypatch.setattr(dashboard, "CONNECTIVITY_PROBE_TIMEOUT_SECONDS", 30.0)

    body = (await logged_in.client.get("/v1/dashboard")).json()
    data = body["sections"]["connectivity"]["data"]
    assert not data.get("degraded"), data
    qq = next(c for c in data["channels"] if c["channel"] == "qqbot")
    assert qq["configured"] is True, qq
    assert qq["proactive_ready"] is False, qq
    assert "主动推送" in qq["proactive_reason"]
    # 关键：打桩 qqbot 的配置**不能影响**模型绑定那一段。
    # 曾经这里因为局部变量 `config` 遮蔽了外层的 ConfigDep，导致读模型绑定
    # 时调到 QQBotConfig.effective() → AttributeError 被吞 → 显示"未绑定"。
    assert "bound_model_roles" in data
    assert isinstance(data["bound_model_roles"], list)
    # 测试环境有 bootstrap 绑定，所以这里必须非空；
    # 一旦被遮蔽成 AttributeError → 空列表，这条会红
    assert data["bound_model_roles"], "模型绑定被读成空——检查 config 变量是否被遮蔽"


async def test_failed_section_does_not_poison_the_rest(logged_in, monkeypatch) -> None:
    """一块查询失败后，其它块照常返回（整页不变成错误页）。"""
    from ling.domains.memory.service import MemoryService

    # Positive control after the rollback requires an actual relationship.
    posted = await logged_in.client.post("/v1/relationship/events", json={
        "kind": "warmth", "source_event_ids": ["dashboard-input"],
    })
    assert posted.status_code == 200

    async def boom(self, *_args, **_kwargs):  # noqa: ANN001
        raise RuntimeError("模拟数据库错误")

    monkeypatch.setattr(MemoryService, "list_memories", boom)

    response = await logged_in.client.get("/v1/dashboard")
    assert response.status_code == 200, response.text
    sections = response.json()["sections"]
    assert sections["memories"]["status"] == "unavailable"
    assert sections["relationship"]["status"] == "ok"
    assert sections["relationship"]["data"]["last_interaction_at"]
    assert sections["relationship"]["data"]["familiarity"] == 0
    assert sections["connectivity"]["status"] == "ok"


async def test_failed_section_rolls_back_the_shared_session() -> None:
    """失败后必须回滚：所有块共用同一个请求级 session。

    一条失败的查询会让 session 进入"需要回滚"状态，后面每一块都会跟着报错。
    实测在部署实例上就是这个现象：记忆那块失败，把模型绑定也读成空——
    界面上看着"没配模型"，其实模型是好的。**一块坏、全员背锅**的假象
    比直接报错难查得多，所以这里直接断言回滚被调用。
    """
    from ling.api.routes.dashboard import SECTION_UNAVAILABLE, _guard

    class _Session:
        def __init__(self) -> None:
            self.rollbacks = 0

        async def rollback(self) -> None:
            self.rollbacks += 1

    session = _Session()

    async def boom():  # noqa: ANN202
        raise RuntimeError("模拟查询失败")

    result = await _guard("probe", boom(), session)
    assert result["status"] == SECTION_UNAVAILABLE
    assert session.rollbacks == 1, "失败片段没有回滚共享 session"


async def test_rollback_failure_does_not_raise() -> None:
    """回滚本身再失败，也不能把整页拖垮。"""
    from ling.api.routes.dashboard import SECTION_UNAVAILABLE, _guard

    class _BadSession:
        async def rollback(self) -> None:
            raise RuntimeError("回滚也炸了")

    async def boom():  # noqa: ANN202
        raise RuntimeError("查询失败")

    result = await _guard("probe", boom(), _BadSession())
    assert result["status"] == SECTION_UNAVAILABLE


async def test_agenda_keeps_plans_commitments_goals_apart(logged_in) -> None:
    """日程、承诺、目标必须分开给，不许合成一份"今天要做什么"。

    计划是她"打算"做的（`tentative` 时还可能变），承诺是她答应了对方的事。
    合并成一个列表会让人以为两者等价——用户会据此决定能不能当约定依赖。
    """
    body = (await logged_in.client.get("/v1/dashboard")).json()
    section = body["sections"]["agenda"]
    assert section["status"] in {"ok", "empty"}
    if section["status"] == "ok":
        data = section["data"]
        assert {"plans", "commitments", "goals"} <= set(data), list(data)
        for key in ("plans", "commitments", "goals"):
            assert isinstance(data[key], list), key


@pytest.mark.parametrize(
    ("energy", "load", "expected"),
    [(75, 0, "available"), (10, 0, "available"), (10, 90, "low"), (90, 90, "low")],
)
async def test_presence_exposes_single_availability_conclusion(logged_in, energy, load, expected) -> None:
    """只依据社交负担描述交流状态，不展示旧分数或模型指令。"""
    from ling.domains.presence.service import PresenceService
    from ling.infra.db import session_scope

    async with session_scope() as session:
        presence = PresenceService(session, actor_id=logged_in.settings.actor_id)
        row = await presence.settle()
        row.energy = energy
        row.social_load = load
        await session.flush()
        assert bool((await presence.snapshot()).describe()) == (expected != "available")
    response = await logged_in.client.get("/v1/dashboard?scope=core")
    assert response.status_code == 200, response.text
    section = response.json()["sections"]["presence"]
    assert section["status"] == "ok"
    data = section["data"]
    assert data["availability"] == expected and "energy" not in data
    assert data["describe"] == data["describe_note"] == ""
    assert data["scene"]["note"]


async def test_timeline_is_empty_not_fake(logged_in) -> None:
    """没有可展示的生活事件时必须是 empty，不能编一条出来。"""
    body = (await logged_in.client.get("/v1/dashboard")).json()
    section = body["sections"]["timeline"]
    assert section["status"] in {"ok", "empty", "unavailable"}
    if section["status"] == "ok":
        for item in section["data"]["items"]:
            # 每条都要带来源，否则无法判断它是观察到的还是推断的
            assert item["origin"], item
            assert item["occurred_at"], item


async def test_phone_is_empty_not_fake(logged_in) -> None:
    """从没看过手机时是 empty（事实），不是编一条 idle 出来。

    空态和故障必须分开：前者是"她还没拿过手机"，后者是"读不到"。
    混在一起会让人以为功能坏了。
    """
    body = (await logged_in.client.get("/v1/dashboard")).json()
    section = body["sections"]["phone"]
    assert section["status"] in {"empty", "unavailable", "ok"}
    if section["status"] == "empty":
        data = section["data"] or {}
        # 空态里**不许**出现"她拿过手机"的字段（那是编事实）。
        for forbidden in ("state", "last_looked_at", "next_look_at", "watching_app"):
            assert forbidden not in data, data
        # 但"下次该隔多久"是**参数**不是事实：它照样有值，并带来源标记，
        # 否则最常出现的空态里反而看不到"这次用了默认值，因为……"。
        assert data.get("next_look_interval_minutes") is not None, data
        assert "used" in (data.get("fallback") or {}), data
    # 无论哪种状态，都不许把 last_context 那段自由文本透出来
    assert "last_context" not in (section.get("data") or {})


async def test_phone_visible_when_watching(logged_in) -> None:
    """正在看手机时，首屏要能看出"她在看什么"。

    这条是用户明确要的（「总览没有看到当前手机状态」）。她低头看手机那段
    时间不回消息，不是装死——界面得把这件事画出来。
    """
    from ling.domains.phone import PhoneService
    from ling.infra.db import session_scope

    async with session_scope() as session:
        await PhoneService(session).start_watching(
            app="qq", context="群里有新消息"
        )
        await session.commit()

    body = (await logged_in.client.get("/v1/dashboard")).json()
    section = body["sections"]["phone"]
    assert section["status"] == "ok", section
    data = section["data"]
    assert data["state"] == "watching"
    assert data["watching_app"] == "qq"
    assert data["watching_since"], "看手机要有开始时刻，否则界面只能显示一个不动的状态"
    assert data["next_look_at"] is None, "正在看的时候不排下一次（规则 2）"
    # 上下文是自由文本，可能带出聊天内容 —— 只给界面看 app 和时刻
    assert "last_context" not in data
