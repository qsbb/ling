"""Manual review can follow an approved window switch on a dedicated desktop."""

import json

import pytest

from tests.integration.test_computer_companion import done, linked
from tests.integration.test_computer_reports import checked_sources
from tests.integration.test_computer_use import Scripted
from tests.unit.test_computer_desktop import workspace as workspace

pytestmark = pytest.mark.w0_web

EAST = "东岸首班 08:40"
WEST = "西岸首班 08:05"


class Reader(Scripted):
    async def stream(self, cfg, **kwargs):
        data = json.loads(kwargs["messages"][-1].content)
        if not self.requests:
            (target,) = (t for t in data["控件"] if t["name"] == "路线图")
            self.choices = [dict(kind="switch", target_ref=target["target_ref"])]
        else:
            (previous,) = (
                key for key, text in data["上一步读到的原文（只可引用）"].items() if text == EAST
            )
            (current,) = (key for key, text in data["本次读到的原文"].items() if text == WEST)
            self.choices = [
                dict(kind="report", sources=[previous, current], conclusion="西岸早 35 分钟。")
            ]
        async for response in super().stream(cfg, **kwargs):
            yield response


@pytest.mark.parametrize("event", ["switched", "changed", "interrupted"])
async def test_switch_and_compare_only_uses_the_observed_windows(
    logged_in, tmp_path, workspace, event
):
    reader = Reader()
    if event == "interrupted":
        workspace.surface.windows["note"] = workspace.roots[3].win
        activate = workspace.native.activate
        workspace.native.activate = lambda hwnd: activate(3)
    async with linked(logged_in, workspace.surface, tmp_path, reader, frames=True) as (wire, sock):
        await wire.grant(mode="operate", confirm_input=True)
        run = await wire.start(
            goal="对照公告栏与路线图，哪一岸首班更早？",
            check="review",
            review_sources=True,
            value=None,
        )
        first = await done(wire, run)
        assert first["reason"] == "input" and first["decision"]["action"] == "switch", first
        assert "路线图" in first["decision"]["target"]
        assert not workspace.calls
        assert WEST not in reader.requests[0]["messages"][-1].content
        if event == "changed":
            workspace.roots[2].element_info.name = "另一张图"
        approved = await wire.command(first, "approve", decision_id=first["decision"]["id"])
        assert approved.is_success
        result = await done(wire, run)
        assert not sock.images
        if event == "changed":
            assert result["reason"] == "target_changed", result
            assert not workspace.calls and len(reader.requests) == 1
        elif event == "interrupted":
            assert result["decision"]["kind"] == "uncertain", result
            assert workspace.calls == [3] and len(reader.requests) == 1
        else:
            assert result["reason"] == "review", result
            assert workspace.calls == [2] and len(reader.requests) == 2
            assert checked_sources(result) == [
                dict(step="previous", field="name", text=EAST),
                dict(step="current", field="name", text=WEST),
            ]
            assert EAST not in json.dumps(await wire.status(), ensure_ascii=False)
            assert (
                await wire.command(result, "approve", decision_id=result["decision"]["id"])
            ).is_success
            final = await wire.detail(run)
            assert final["state"] == "ended" and not final["decision"]


async def test_read_only_desktop_cannot_switch_windows(logged_in, tmp_path, workspace):
    reader = Reader()
    async with linked(logged_in, workspace.surface, tmp_path, reader, frames=True) as (wire, sock):
        await wire.grant(mode="read")
        run = await wire.start(goal="看看公告栏", check="review", value=None)
        result = await done(wire, run)
        assert result["state"] == "paused" and result["reason"] == "model_failed", result
        assert not workspace.calls and not sock.images
        assert len(reader.requests) == 1 and WEST not in reader.requests[0]["messages"][-1].content
