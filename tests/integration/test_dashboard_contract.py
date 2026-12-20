"""Verify the declared JSON shape against real HTTP and the Web client's examples."""

from __future__ import annotations

import json
from copy import deepcopy
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

from ling.api import errors
from ling.api.routes import dashboard

EXAMPLES = Path(__file__).parents[1] / "fixtures" / "dashboard-panels.json"


def _validator(app):
    schema = app.openapi()
    success = schema["paths"]["/v1/dashboard"]["get"]["responses"]["200"]
    return Draft202012Validator({
        **success["content"]["application/json"]["schema"],
        "components": schema["components"],
    })


async def test_openapi_describes_every_dashboard_layout_and_its_nested_values(logged_in):
    validate = _validator(logged_in.app)
    for query in (
        {}, {"scope": "all"}, {"scope": "core"}, {"scope": "details"},
        {"scope": "core", "layout": "overview"}, {"scope": "details", "layout": "overview"},
    ):
        response = await logged_in.client.get("/v1/dashboard", params=query)
        assert response.status_code == 200, response.text
        body = response.json()
        validate.validate(body)
        missing = deepcopy(body)
        missing["sections"].pop(next(iter(missing["sections"])))
        assert not validate.is_valid(missing), query
        corrupt = deepcopy(body)
        corrupt["sections"]["relationship"] = {
            "status": "ok", "data": {"familiarity": "wrong"}, "as_of": body["generated_at"],
        }
        assert not validate.is_valid(corrupt), query
    examples = json.loads(EXAMPLES.read_text())
    core, details = examples["core"], examples["details"]
    validate.validate(core)
    validate.validate(details)
    assert not validate.is_valid(examples["legacy"])
    core["sections"]["media"]["data"]["activity_id"] = "private"
    assert not validate.is_valid(core)
    del core["sections"]["media"]["data"]["activity_id"]
    core["sections"]["timeline"]["data"]["items"][0]["summary"] = 7
    assert not validate.is_valid(core)
    details["sections"]["memories"]["data"] = {"items": []}
    assert not validate.is_valid(details)


@pytest.mark.parametrize("problem", ["forbidden", "error", "shape"])
async def test_panel_failure_is_local_and_access_denial_is_distinct(logged_in, monkeypatch, problem):
    from types import SimpleNamespace

    async def broken(*args, **kwargs):
        if problem == "forbidden":
            raise errors.forbidden("private marker")
        if problem == "shape":
            return SimpleNamespace(
                familiarity="private marker", trust=0.5, boundaries=[], last_interaction_at=None,
            )
        raise ValueError("private marker")

    monkeypatch.setattr(dashboard.RelationshipService, "current", broken)
    result = await logged_in.client.get("/v1/dashboard?scope=details")
    assert result.status_code == 200 and "private marker" not in result.text
    sections = result.json()["sections"]
    panel = sections["relationship"]
    assert panel["status"] == "unavailable" and panel["data"] is None
    assert panel.get("reason") == ("forbidden" if problem == "forbidden" else None)
    assert sections["connectivity"]["status"] == "ok"


async def test_dashboard_denies_unauthenticated_reader(web_env):
    result = await web_env.client.get("/v1/dashboard?scope=core&layout=overview")
    assert result.status_code == 401 and "sections" not in result.json()
