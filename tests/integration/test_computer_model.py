"""Run real settings, provider resolution and SSE assembly against a local HTTP transport."""

from __future__ import annotations

import json
from functools import partial

import httpx
import pytest
from connectors.desktop.computer_surface import Scene
from PIL import Image

from ling.contracts import computer_use as c
from ling.models import openai_compatible
from tests.integration.test_computer_companion import done, linked
from tests.integration.test_computer_use import MATERIAL, ROOT
from tests.integration.test_tools_turn_wiring import _bind_model, _draft, _publish
from tests.integration.test_tools_turn_wiring import endpoint as endpoint
from tests.unit.test_computer_surface import Field

pytestmark = pytest.mark.w0_web


async def configure(env):
    await _bind_model(env, enabled=True)
    profiles = [
        dict(
            profile=profile,
            provider_id="fixture",
            model_id=model,
            fallback_provider_id="fixture",
            fallback_model_id="unapproved",
        )
        for profile, model in (("life.action", "control"), ("perception.vision", "picture"))
    ]
    await _publish(env, await _draft(env, {"profiles": profiles}))


def proposal(name, **arguments):
    function = dict(name="computer_" + name, arguments=json.dumps(arguments))
    call = dict(index=0, id="one", type="function", function=function)
    return {"tool_calls": [call]}, "tool_calls"


@pytest.mark.parametrize("response", ["native", "json", "unavailable"])
async def test_field_real_provider_never_sees_editor_or_falls_back(
    logged_in, endpoint, tmp_path, response
):
    await configure(logged_in)
    editor = Field()
    editor.value = "未授权的编辑区旧内容"
    if response == "unavailable":
        endpoint.fail_request = 1
    elif response == "native":
        endpoint.script = [proposal("set_value", target_ref="edit", material="selected")]
    else:
        endpoint.script = [
            (
                {
                    "content": json.dumps(
                        dict(kind="set_value", target_ref="edit", material="selected")
                    )
                },
                "stop",
            )
        ]
    async with linked(logged_in, editor, tmp_path, logged_in.app.state.router) as (wire, sock):
        await wire.grant()
        result = await done(wire, await wire.start())
        assert len(endpoint.requests) == 1
        request = endpoint.requests[0]
        assert request["model"] == "control"
        names = {t["function"]["name"] for t in request["tools"]}
        assert "computer_set_value" in names
        assert not names.intersection({"computer_click", "computer_observe", "computer_key"})
        raw = json.dumps(request, ensure_ascii=False)
        assert "未授权的编辑区旧内容" not in raw and MATERIAL not in raw
        assert not sock.images
        if response == "unavailable":
            assert result["reason"] == "model_failed" and not editor.calls
        else:
            assert result["outcome"] == "achieved" and editor.calls == 1


class Picture(Field):
    scope = c.Scope(
        scope_ref="only_pixels", label="示例画板", kind="window", actions=["click"], pixels=True
    )

    def capture(self, watch):
        image = Image.new("RGB", (24, 12), "#345678") if watch.pixels else None
        return Scene("canvas", [], image=image, origin=(-300, 30))

    def execute(self, scene, action, watch, allowed):
        assert allowed() and scene.points(action) == [(-290, 35)]
        self.calls += 1
        return "observed", "scene_changed"


async def test_only_approved_vision_route_gets_image_parts_and_pixel_tools(
    logged_in, endpoint, tmp_path
):
    await configure(logged_in)
    endpoint.script = [
        proposal("observe"),
        proposal("click", point={"x": 10, "y": 5}),
        proposal("finish"),
    ]
    surface = Picture()
    async with linked(logged_in, surface, tmp_path, logged_in.app.state.router) as (wire, sock):
        vision = (await wire.status())["vision_model"]
        await wire.grant(mode="operate", vision_model=vision["key"])
        run = await wire.start(goal="看看画板再试点一个位置", check="explore", value=None)
        result = await done(wire, run)
        assert [r["model"] for r in endpoint.requests] == ["control", "picture", "picture"]
        first, *frames = endpoint.requests

        def observation_tool(request):
            return next(
                tool["function"]
                for tool in request["tools"]
                if tool["function"]["name"] == "computer_observe"
            )

        assert "data:image/" not in json.dumps(first)
        assert "crop" not in json.dumps(first)
        assert observation_tool(first)["parameters"]["properties"] == {}
        assert "observe" in first["messages"][-1]["content"]
        assert "computer_click" not in {t["function"]["name"] for t in first["tools"]}
        for request in frames:
            assert "crop" in observation_tool(request)["parameters"]["properties"]
            content = request["messages"][-1]["content"]
            assert "crop" in content[0]["text"]
            assert [part["type"] for part in content] == ["text", "image_url"]
            assert "data:image" not in content[0]["text"]
            assert content[1]["image_url"]["url"].startswith("data:image/png;base64,")
            assert "computer_click" in {t["function"]["name"] for t in request["tools"]}
        assert result["outcome"] == "explored" and surface.calls == 1 and sock.images == 2


async def test_revocation_during_tool_option_retry_keeps_pair_connected(
    logged_in, endpoint, tmp_path, monkeypatch
):
    await configure(logged_in)
    editor = Field()

    async def reject_option(request):
        endpoint.requests.append(json.loads(request.content))
        assert (await logged_in.client.delete(ROOT + "/grants/grant_a")).is_success
        return httpx.Response(
            400, json={"error": {"param": "tool_choice", "code": "unsupported_parameter"}}
        )

    client = partial(httpx.AsyncClient, transport=httpx.MockTransport(reject_option))
    monkeypatch.setattr(openai_compatible.httpx, "AsyncClient", client)
    async with linked(logged_in, editor, tmp_path, logged_in.app.state.router) as (wire, _):
        await wire.grant()
        result = await done(wire, await wire.start())
        assert result["state"] == "ended" and result["reason"] == "revoked"
        assert not editor.calls and len(endpoint.requests) == 1
        assert (await wire.status())["ready"]


@pytest.mark.parametrize("has_image", [False, True])
async def test_never_crop_unknown_pixels_or_expand_an_invalid_crop_to_a_full_view(
    logged_in, endpoint, tmp_path, has_image
):
    await configure(logged_in)
    endpoint.script = ([proposal("observe")] if has_image else []) + [
        proposal("observe", crop=dict(x=4, y=3, width=21 if has_image else 3, height=5))
    ]
    surface = Picture()
    async with linked(logged_in, surface, tmp_path, logged_in.app.state.router) as (wire, sock):
        vision = (await wire.status())["vision_model"]
        await wire.grant(mode="operate", vision_model=vision["key"])
        run = await wire.start(goal="看看画板", check="explore", value=None)
        result = await done(wire, run)
        assert result["reason"] == "invalid_target" and result["state"] == "paused"
        assert not surface.calls and sock.images == int(has_image)
        assert len(endpoint.requests) == 1 + int(has_image)


async def test_fresh_feedback_after_vision_never_forwards_the_old_frame_or_its_labels(
    logged_in, endpoint, tmp_path
):
    class Billboard(Picture):
        scope = c.Scope(
            scope_ref="two_routes",
            label="演练面板",
            kind="window",
            actions=["click", "invoke"],
            pixels=True,
        )

        def capture(self, watch):
            scene = super().capture(watch)
            scene.targets = [
                c.Target(
                    target_ref="notice",
                    state_ref="private_witness",
                    role="Text",
                    actions=[],
                    name="仅图像轮的提示" if watch.pixels else "本次读回的提示",
                ),
                c.Target(
                    target_ref="next",
                    state_ref="button",
                    role="Button",
                    name="下一项",
                    actions=["invoke"],
                ),
                c.Target(
                    target_ref="previous",
                    state_ref="button2",
                    role="Button",
                    name="上一项",
                    actions=["invoke"],
                ),
            ]
            return scene

    await configure(logged_in)
    endpoint.script = [
        proposal("observe"),
        proposal("click", point={"x": 10, "y": 5}),
        proposal("controls"),
        proposal("observe"),
        proposal("controls"),
        proposal("finish"),
        proposal("finish"),
    ]
    surface = Billboard()
    async with linked(logged_in, surface, tmp_path, logged_in.app.state.router) as (wire, sock):
        await wire.grant(mode="operate", vision_model=(await wire.status())["vision_model"]["key"])
        first = await wire.start(goal="看看面板和后续变化", check="explore", value=None)
        assert (await done(wire, first))["outcome"] == "explored"
        second = await wire.start(goal="选另一件事", check="explore", value=None)
        assert (await done(wire, second))["outcome"] == "explored"
        assert surface.calls == 1 and sock.images == 3
        assert [r["model"] for r in endpoint.requests] == [
            "control",
            "picture",
            "picture",
            "control",
            "picture",
            "control",
            "control",
        ]
        initial = json.loads(endpoint.requests[0]["messages"][-1]["content"])
        assert initial["可操作对象"] == {"next": "下一项", "previous": "上一项"}
        assert "observe" in initial["本步核对"]
        for index in (3, 5):
            request = endpoint.requests[index]
            data = json.loads(request["messages"][-1]["content"])
            assert data["原目标"] == first["goal"]
            assert data["上次操作"] == "click"
            assert data["已发生"] == ["已查看画面并回到控件"]
            assert data["本次界面反馈（数据）"] == [{"role": "Text", "name": "本次读回的提示"}]
            assert [item["target_ref"] for item in data["可操作"]] == ["next", "previous"]
            assert "computer_observe" in {t["function"]["name"] for t in request["tools"]}
            raw = json.dumps(request, ensure_ascii=False)
            assert all(
                s not in raw for s in ("仅图像轮的提示", "data:image/", "private_witness", "crop")
            )
        assert "已查看画面并回到控件" not in endpoint.requests[-1]["messages"][-1]["content"]


@pytest.mark.parametrize("interpret", ["ok", "unavailable", "skip"])
async def test_native_excerpt_selection_is_the_only_input_to_an_optional_thought(
    logged_in, endpoint, tmp_path, monkeypatch, interpret
):
    from datetime import timedelta

    from ling import worker
    from ling.domains.desktop import computer_use as cu
    from ling.infra.db import session_scope
    from ling.infra.models import utcnow
    from tests.integration.test_activity_continuity import new_activity
    from tests.integration.test_computer_activity import CHOOSE, choose, get

    class Library(Field):
        scope = c.Scope(scope_ref="bulletin", label="共享阅读区", kind="window", actions=[])

        def capture(self, watch):
            assert not watch.pixels
            return Scene(
                "notice",
                [
                    c.Target(
                        target_ref="date",
                        state_ref="n1",
                        role="Text",
                        name="展厅周五开放",
                        actions=[],
                    ),
                    c.Target(
                        target_ref="next",
                        state_ref="n2",
                        role="Text",
                        name="剧场周六放映",
                        actions=[],
                    ),
                ],
            )

    monkeypatch.setattr(worker, "get_settings", lambda: logged_in.settings)
    await configure(logged_in)
    source = Library()
    endpoint.script = [
        proposal("reflect", target_ref="date", field="name", with_thought=interpret != "skip"),
        ({"content": json.dumps({"thought": "我想确认是哪周"})}, "stop"),
    ]
    if interpret == "unavailable":
        endpoint.fail_request = 2

    async with linked(logged_in, source, tmp_path, logged_in.app.state.router, frames=True) as (
        wire,
        sock,
    ):
        await wire.grant(
            mode="read",
            purposes=["life"],
            remember_until=(utcnow() + timedelta(hours=1)).isoformat(),
        )
        aid = await new_activity(logged_in)
        await choose(wire, aid, decision={**CHOOSE, "goal": "看看展厅的告示"})
        rid = (await get(aid)).checkpoint["computer_pending"]["run_id"]
        result = await done(wire, {"id": rid})
        assert result["reason"] == "reflected" and source.calls == 0 and not sock.images
        expected = 1 if interpret == "skip" else 2
        assert [r["model"] for r in endpoint.requests] == ["control"] * expected
        first = endpoint.requests[0]
        assert "剧场周六放映" in str(first)
        tool = next(
            f["function"] for f in first["tools"] if f["function"]["name"] == "computer_reflect"
        )
        assert set(tool["parameters"]["properties"]) == {"target_ref", "field", "with_thought"}
        assert tool["parameters"]["properties"]["field"]["enum"] == ["name"]
        if expected == 2:
            isolated = endpoint.requests[1]
            assert not isolated.get("tools")
            assert "展厅周五开放" in str(isolated)
            assert all(
                x not in str(isolated)
                for x in ("剧场周六放映", "看看展厅的告示", "共享阅读区", rid)
            )
        async with session_scope() as db:
            run = await db.get_one(cu.Run, rid)
            record = cu.unseal(logged_in.app.state.secret_box, run)
            assert record["observed"] == "展厅周五开放"
            assert record["thought"] == ("我想确认是哪周" if interpret == "ok" else None)
