"""Owner-requested excerpts live only inside a pending, focused manual review."""

import json
import shutil
from datetime import datetime
from uuid import uuid4

import pytest
from connectors.desktop.computer_surface import Scene

from ling.contracts import computer_use as c
from ling.domains.desktop import computer_use as cu
from ling.infra.db import session_scope
from tests.integration.test_computer_changes import change, post
from tests.integration.test_computer_companion import CONSOLE, Browser, done, linked
from tests.integration.test_computer_model import Picture, configure, proposal
from tests.integration.test_computer_use import ROOT, Scripted
from tests.integration.test_tools_turn_wiring import endpoint as endpoint
from tests.unit.test_computer_surface import Field

EAST = "九月初三 · 东岸首班 08:40"
WEST = "九月初三 · 西岸首班 08:05"
UNRELATED = "不相关的备注"
OLD_VALUE = "先前编辑区里面的字"
RESULT = "当天西岸的首班船早 35 分钟。"
GOAL = "请比较两岸同一天的首班时刻，告诉我哪一岸更早。"
NEXT = dict(kind="invoke", target_ref="next")
REPORT = dict(
    kind="report",
    conclusion=RESULT,
    sources=["p1", "v1"],
)


class Timetables(Field):
    scope = c.Scope(scope_ref="timetable", label="两岸时间表", kind="window", actions=["invoke"])

    def capture(self, watch):
        targets = [
            c.Target(
                target_ref="notice",
                state_ref="west" if self.calls else "east",
                role="Text",
                name="另一张时刻表" if self.calls else EAST,
                value=WEST if self.calls else OLD_VALUE,
                actions=[],
            ),
            c.Target(
                target_ref="notes", state_ref="private", role="Text", name=UNRELATED, actions=[]
            ),
        ]
        if not self.calls:
            targets.append(
                c.Target(
                    target_ref="next",
                    state_ref="page",
                    role="Button",
                    name="去看西岸",
                    actions=["invoke"],
                )
            )
        return Scene("timetable", targets)

    def execute(self, scene, action, watch, allowed):
        assert allowed() and action.target_ref == "next" and not self.calls
        self.calls += 1
        return "observed", "scene_changed"


def checked_sources(review):
    sources = review["decision"]["report"]["sources"]
    times = [datetime.fromisoformat(s["received_at"]) for s in sources]
    assert all(t.tzinfo and t <= datetime.fromisoformat(review["updated_at"]) for t in times)
    if [s["step"] for s in sources] == ["previous", "current"]:
        assert times[0] < times[1]
    if len({s["step"] for s in sources}) == 1:
        assert len(set(times)) == 1
    return [dict(step=s["step"], field=s["field"], text=s["text"]) for s in sources]


def start(wire, **kwargs):
    return wire.start(goal=GOAL, value=None, check="review", review_sources=True, **kwargs)


async def test_compare_two_tables_shows_only_requested_excerpts_in_owner_review(
    logged_in, tmp_path, endpoint
):
    await configure(logged_in)
    endpoint.script = [
        proposal("invoke", target_ref="next"),
        proposal("report", conclusion=RESULT, sources=REPORT["sources"]),
    ]
    surface = Timetables()
    async with linked(logged_in, surface, tmp_path, logged_in.app.state.router, frames=True) as (
        wire,
        sock,
    ):
        await wire.grant(mode="operate")
        token = str(uuid4())
        run = await start(wire, request_id=token)
        assert run["review_sources"]
        result = await done(wire, run)
        assert result["reason"] == "review", result
        assert surface.calls == 1 and sock.images == 0
        assert result["decision"]["report"]["conclusion"] == RESULT
        assert checked_sources(result) == [
            dict(step="previous", field="name", text=EAST),
            dict(step="current", field="value", text=WEST),
        ]
        assert not any(s["truncated"] for s in result["decision"]["report"]["sources"])
        assert UNRELATED not in json.dumps(result, ensure_ascii=False)
        shown = json.loads(endpoint.requests[1]["messages"][-1]["content"])
        assert shown["上一步读到的原文（只可引用）"]["p1"] == EAST
        assert shown["本次读到的原文"]["v1"] == WEST
        assert OLD_VALUE not in json.dumps(endpoint.requests[1], ensure_ascii=False)
        assert OLD_VALUE not in json.dumps(result, ensure_ascii=False)
        names = {t["function"]["name"] for t in endpoint.requests[-1]["tools"]}
        assert "computer_report" in names and "computer_finish" not in names
        assert (await wire.status())["runs"][0]["decision"] is None
        assert (await wire.http.get(ROOT + "/attention")).json() is True
        assert (await start(wire, request_id=token))["decision"] is None
        detail = await wire.http.get(ROOT, params={"focus": run["id"]})
        assert detail.json()["runs"][0]["decision"] == result["decision"]
        assert detail.headers["cache-control"] == "no-store"
        async with session_scope() as db:
            row = await db.get(cu.Run, run["id"])
            for s in (EAST, WEST, RESULT, UNRELATED, OLD_VALUE):
                assert s not in repr([row.sealed, row.decision, row.evidence, row.binding])
        key = result["decision"]["id"]
        wire.http.headers["Accept"] = "application/json"
        assert (await wire.detail(run))["decision"] is None
        assert (await wire.command(result, "approve", decision_id=key)).status_code == 409
        wire.http.headers["Accept"] = c.V2_MEDIA
        accepted = await wire.command(result, "approve", decision_id=key)
        assert accepted.status_code == 200 and accepted.json()["reason"] == "reviewed"
        assert (await wire.http.get(ROOT + "/attention")).json() is False
        assert (await wire.detail(run))["decision"] is None
        async with session_scope() as db:
            row = await db.get(cu.Run, run["id"])
            assert not row.decision
            retained = cu.unseal(logged_in.app.state.secret_box, row)
            assert retained["goal"] == GOAL
            for part in (EAST, WEST, RESULT):
                assert part not in repr([retained, row.binding, row.evidence])


@pytest.mark.parametrize(
    "sources",
    [
        [{"target_ref": "notice", "field": "name", "text": "自填的原文"}],
        ["p1.value"],
        ["p9"],
        ["v2"],
        ["next"],
        ["v1", "v1"],
        [],
    ],
)
async def test_report_refuses_unseen_material_including_past_values(logged_in, tmp_path, sources):
    model = Scripted()
    model.choices = [NEXT, {**REPORT, "sources": sources}]
    async with linked(logged_in, Timetables(), tmp_path, model, frames=True) as (wire, _):
        await wire.grant(mode="operate")
        result = await done(wire, await start(wire))
        assert result["state"] == "paused" and result["decision"] is None
        assert "report" in model.requests[-1]["messages"][-1].content
        assert OLD_VALUE not in repr(model.requests[-1]["messages"])
        assert RESULT not in json.dumps(result, ensure_ascii=False)


async def test_only_owner_requested_reviews_get_reports_and_no_old_sources_on_revision(
    logged_in, tmp_path
):
    report = {**REPORT, "sources": ["notice"]}
    model = Scripted()
    model.choices = [report, report, dict(kind="finish")]
    async with linked(logged_in, Timetables(), tmp_path, model, frames=True) as (wire, _):
        await wire.grant(mode="read")
        request = dict(
            goal=GOAL,
            grant_id="grant_a",
            grant_revision=1,
            check="review",
            request_id=str(uuid4()),
            review_sources=True,
        )
        wire.http.headers["Accept"] = "application/json"
        assert (await wire.http.post(ROOT + "/runs", json=request)).status_code == 409
        wire.http.headers["Accept"] = c.V2_MEDIA
        assert (
            await wire.http.post(ROOT + "/runs", json={**request, "check": "explore"})
        ).status_code == 409
        first = await done(wire, await start(wire, request_id=request["request_id"]))
        assert first["decision"]["report"]["sources"][0]["text"] == EAST
        prompt = model.requests[0]["messages"][-1].content
        assert prompt.count(OLD_VALUE) == 1
        assert "invoke" not in prompt
        assert all(not t["actions"] for t in json.loads(prompt)["控件"])
        assert (
            await wire.http.post(ROOT + "/runs", json={**request, "review_sources": False})
        ).status_code == 409
        assert (await wire.command(first, "pause")).status_code == 200
        paused = await wire.detail(first)
        assert paused["decision"] is None
        assert (
            await wire.command(first, "approve", decision_id=first["decision"]["id"])
        ).status_code == 409
        replaced = (await post(wire, paused, change(paused, goal="只想看东岸"))).json()
        assert replaced["goal_rev"] == 2 and replaced["review_sources"] and not replaced["decision"]
        assert (await wire.command(replaced, "resume")).status_code == 200
        new = await done(wire, first)
        assert new["decision"]["id"] != first["decision"]["id"]
        assert RESULT not in repr(model.requests[1]["messages"])
        assert (
            await wire.command(new, "reject", decision_id=new["decision"]["id"])
        ).status_code == 200
        assert not (await wire.detail(first))["decision"]
        regular = await done(wire, await wire.start(goal=GOAL, value=None, check="review"))
        assert regular["reason"] == "review" and not regular["decision"]["report"]
        assert (
            not regular["review_sources"]
            and "report" not in model.requests[2]["messages"][-1].content
        )


@pytest.mark.parametrize("use_sources", [False, True])
async def test_cannot_upgrade_an_old_review_or_skip_requested_sources(
    logged_in, tmp_path, use_sources
):
    model = Scripted()
    model.choices = [dict(kind="finish") if use_sources else {**REPORT, "sources": ["notice"]}]
    async with linked(logged_in, Timetables(), tmp_path, model, frames=True) as (wire, _):
        await wire.grant(mode="read")
        run = await wire.start(
            goal="看东岸", check="review", value=None, review_sources=use_sources
        )
        result = await done(wire, run)
        assert result["reason"] == "model_failed" and not result["decision"]


async def test_visual_route_cannot_submit_report_or_receive_excerpt(logged_in, tmp_path, endpoint):
    await configure(logged_in)
    endpoint.script = [
        proposal("observe"),
        proposal("report", conclusion=RESULT, sources=REPORT["sources"]),
    ]
    async with linked(logged_in, Picture(), tmp_path, logged_in.app.state.router, frames=True) as (
        wire,
        sock,
    ):
        await wire.grant(mode="read", vision_model=(await wire.status())["vision_model"]["key"])
        result = await done(wire, await start(wire))
        assert result["reason"] == "model_failed" and not result["decision"]
        assert sock.images == 1
        tools = {t["function"]["name"] for t in endpoint.requests[-1]["tools"]}
        assert "computer_controls" in tools and "computer_report" not in tools
        assert "computer_finish" not in tools


class Schedule(Browser):
    def __init__(self, directory, flags):
        super().__init__(directory, "timetable&" + flags)
        self.scope = Timetables.scope


class Compare(Scripted):
    async def stream(self, cfg, **kwargs):
        messages = kwargs["messages"]

        data = json.loads(messages[-1].content)
        if not self.requests:
            (target,) = (t for t in data["控件"] if t["name"] == "查看东岸时刻表")
            self.choices = [dict(kind="invoke", target_ref=target["target_ref"])]
        else:

            def ref(fields, label):
                (found,) = (ref for ref, text in data[fields].items() if text == label)
                return found

            earlier = ref("上一步读到的原文（只可引用）", "9 月 3 日 西岸首班 08:05")
            current = ref("本次读到的原文", "9 月 3 日 东岸首班 08:40")
            self.choices = [dict(kind="report", conclusion=RESULT, sources=[earlier, current])]
        async for response in super().stream(cfg, **kwargs):
            yield response


@pytest.mark.skipif(
    not shutil.which("node") or not (CONSOLE / "node_modules/playwright").exists(),
    reason="requires the console Playwright and its headless Chromium",
)
async def test_compare_offline_timetables_in_reverse_after_confirming_page_change(
    logged_in, tmp_path
):
    surface = Schedule(tmp_path, "reverse")
    try:
        async with linked(logged_in, surface, tmp_path, Compare(), frames=True) as (wire, sock):
            await wire.grant(mode="operate", confirm_input=True)
            run = await start(wire)
            ready = await done(wire, run)
            assert ready["reason"] == "input" and not surface.actions
            assert (await wire.status())["runs"][0]["decision"] is None
            assert (
                await wire.command(ready, "approve", decision_id=ready["decision"]["id"])
            ).status_code == 200
            review = await done(wire, run)
            assert review["reason"] == "review", review
            assert checked_sources(review) == [
                dict(step="previous", field="name", text="9 月 3 日 西岸首班 08:05"),
                dict(step="current", field="name", text="9 月 3 日 东岸首班 08:40"),
            ]
            assert surface.actions == [dict(kind="invoke", name="查看东岸时刻表")]
            assert not sock.images
            response = await wire.http.delete(ROOT + "/grants/grant_a")
            assert response.status_code in {200, 204}
            assert (await wire.detail(run))["decision"] is None
            async with session_scope() as db:
                assert not (await db.get(cu.Run, run["id"])).decision
    finally:
        surface.close()


async def test_source_preview_question_is_only_in_detail_and_field_cannot_export(
    logged_in, tmp_path
):
    model = Scripted()
    model.choices = [dict(kind="ask", question="要核对 " + EAST + " 吗？")]
    async with linked(logged_in, Timetables(), tmp_path, model, frames=True) as (wire, _):
        await wire.grant(mode="read")
        question = await done(wire, await start(wire))
        assert question["decision"]["kind"] == "question"
        assert EAST in question["decision"]["detail"]
        assert EAST not in json.dumps(await wire.status(), ensure_ascii=False)
        assert (await wire.command(question, "stop")).status_code == 200
        assert (await wire.detail(question))["decision"] is None

    directory = tmp_path / "another"
    directory.mkdir()
    async with linked(logged_in, Field(), directory, model, frames=True) as (wire, _):
        await wire.grant(key="field")
        request = dict(
            goal=GOAL,
            grant_id="field",
            grant_revision=1,
            check="review",
            request_id=str(uuid4()),
            review_sources=True,
        )
        assert (await wire.http.post(ROOT + "/runs", json=request)).status_code == 409
        await wire.grant(key="also_read", mode="read")
        request.update(grant_id="also_read", request_id=str(uuid4()))
        assert (await wire.http.post(ROOT + "/runs", json=request)).status_code == 409
        assert len(model.requests) == 1


async def test_value_references_do_not_shadow_live_targets_and_cannot_be_invoked(
    logged_in, tmp_path
):
    class Colliding(Timetables):
        def capture(self, watch):
            scene = super().capture(watch)
            scene.targets[1].target_ref = "v1"
            return scene

    model = Scripted()
    model.choices = [
        dict(kind="report", sources=["v1", "v4"], conclusion="核对两处"),
        dict(kind="invoke", target_ref="v4"),
    ]
    surface = Colliding()
    async with linked(logged_in, surface, tmp_path, model, frames=True) as (wire, _):
        await wire.grant(mode="operate")
        review = await done(wire, await start(wire))
        assert checked_sources(review) == [
            {"step": "current", "field": "name", "text": UNRELATED},
            {"step": "current", "field": "value", "text": OLD_VALUE},
        ]
        assert (
            await wire.command(review, "reject", decision_id=review["decision"]["id"])
        ).status_code == 200
        invalid = await done(wire, await start(wire))
        assert invalid["reason"] == "model_failed" and not surface.calls


async def test_review_records_receipt_before_the_answer_and_marks_partial_data(logged_in, tmp_path):
    from ling.infra.models import utcnow

    class Partial(Timetables):
        def capture(self, watch):
            scene = super().capture(watch)
            scene.truncated = True
            return scene

    called = []

    async def answer():
        called.append(utcnow())
        return dict(kind="report", sources=["notice"], conclusion="还需要核对另一份资料")

    model = Scripted()
    model.choices = [answer]
    async with linked(logged_in, Partial(), tmp_path, model, frames=True) as (wire, _):
        await wire.grant(mode="read")
        row = await done(wire, await start(wire))
        (source,) = row["decision"]["report"]["sources"]
        assert source["text"] == EAST and source["truncated"] is True
        assert "部分控件或文字" in model.requests[0]["messages"][-1].content
        assert (
            datetime.fromisoformat(source["received_at"])
            <= called[0]
            <= datetime.fromisoformat(row["updated_at"])
        )


class Bulletins(Timetables):
    body = EAST
    role = "ReadOnlyDocument"

    def capture(self, watch):
        scene = super().capture(watch)
        if not self.calls:
            scene.targets[0] = scene.targets[0].model_copy(
                update={"role": self.role, "value": self.body, "name": "时刻正文"}
            )
        return scene


@pytest.mark.parametrize("confirm", [False, True])
async def test_prior_read_only_document_is_quoted_verbatim_only_in_the_requested_review(
    logged_in, tmp_path, confirm
):
    model = Scripted()
    model.choices = [NEXT, {**REPORT, "sources": ["p4", "v1"]}]
    async with linked(logged_in, Bulletins(), tmp_path, model, frames=True) as (wire, sock):
        await wire.grant(mode="operate", confirm_input=confirm)
        run = await start(wire)
        if confirm:
            step = await done(wire, run)
            assert step["reason"] == "input"
            response = await wire.command(step, "approve", decision_id=step["decision"]["id"])
            assert response.is_success, response.text
        result = await done(wire, run)
        assert result["reason"] == "review" and not sock.images
        assert checked_sources(result) == [
            dict(step="previous", field="value", text=EAST),
            dict(step="current", field="value", text=WEST),
        ]
        body = json.loads(model.requests[-1]["messages"][-1].content)
        prior = body["上一步读到的原文（只可引用）"]
        assert prior["p1"] == "时刻正文" and prior["p4"] == {"控件": "p1", "正文": EAST}
        assert body["本次读到的原文"]["v1"] == {"控件": "notice", "正文": WEST}
        assert EAST not in str(body["可操作的控件"])
        assert EAST not in str(await wire.status())


@pytest.mark.parametrize("case", ["changed", "now_writable", "legacy", "edit", "ordinary"])
async def test_unseen_or_unrequested_document_never_follows_the_page_turn(
    logged_in, tmp_path, case
):
    surface = Bulletins()
    model = Scripted()
    if case in ("legacy", "edit"):
        surface.role = "Document" if case == "legacy" else "Edit"
    model.choices = [
        NEXT,
        dict(kind="finish") if case == "ordinary" else {**REPORT, "sources": ["p4", "v1"]},
    ]
    async with linked(logged_in, surface, tmp_path, model, frames=True) as (wire, _):
        await wire.grant(mode="operate", confirm_input=True)
        run = await wire.start(
            goal=GOAL, value=None, check="review", review_sources=case != "ordinary"
        )
        step = await done(wire, run)
        assert step["reason"] == "input" and EAST in str(model.requests[0]["messages"])
        if case == "changed":
            surface.body = "批准以前模型没有读过的另一段正文"
        if case == "now_writable":
            surface.role = "Document"
        assert (await wire.command(step, "approve", decision_id=step["decision"]["id"])).is_success
        result = await done(wire, run)
        assert len(model.requests) == 2
        if case == "ordinary":
            assert result["reason"] == "review" and not result["decision"]["report"]
        else:
            assert result["state"] == "paused" and not result["decision"]
        for text in (EAST, surface.body):
            assert text not in str(model.requests[-1]["messages"]) and text not in str(result)


async def test_document_reference_never_becomes_an_invokable_button_on_the_new_page(
    logged_in, tmp_path
):
    class Collision(Bulletins):
        def capture(self, watch):
            scene = super().capture(watch)
            if self.calls:
                scene.targets.append(
                    c.Target(
                        target_ref="p4",
                        state_ref="exit",
                        role="Button",
                        name="离开",
                        actions=["invoke"],
                    )
                )
            return scene

    model = Scripted()
    model.choices = [NEXT, dict(kind="invoke", target_ref="p4")]
    surface = Collision()
    async with linked(logged_in, surface, tmp_path, model, frames=True) as (wire, _):
        await wire.grant(mode="operate")
        result = await done(wire, await start(wire))
        assert result["reason"] == "model_failed" and surface.calls == 1
        data = json.loads(model.requests[-1]["messages"][-1].content)
        assert data["上一步读到的原文（只可引用）"]["p4"]["正文"] == EAST
        assert all(t["target_ref"] != "p4" for t in data["可操作的控件"])
