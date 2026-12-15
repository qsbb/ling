"""Server preview, publication and quick setup must agree on the actual life model."""


import pytest

pytestmark = pytest.mark.w0_web


def target(model):
    return {"provider_id": "fake", "model_id": model}


def resolution(response, name):
    return next(item for item in response["profile_resolutions"] if item["profile"] == name)


async def publish(client, payload):
    draft = await client.put("/v1/settings/draft", json=payload)
    assert draft.status_code == 200
    assert not [e for e in draft.json()["validation_errors"] if e["severity"] == "error"]
    result = await client.post("/v1/settings/publish", json={"revision": draft.json()["revision"]})
    assert result.status_code == 200, result.text
    return (await client.get("/v1/settings/config")).json()


async def test_model_preview_publish_stop_follow_and_rollback(logged_in):
    client = logged_in.client
    initial = await publish(
        client,
        {
            "profiles": [
                {"profile": "memory.extract", **target("memorize")},
                {"profile": "dialogue.fast", **target("talk")},
            ]
        },
    )
    for role, parent, model in [
        ("life.plan", "memory.extract", "memorize"),
        ("life.action", "dialogue.fast", "talk"),
    ]:
        assert role in initial["known_profiles"] and initial["profile_capabilities"][role] == "chat"
        r = resolution(initial, role)
        assert (r["slot"], r["source"], r["follows"], r["effective"]) == (
            None,
            "inherited",
            parent,
            target(model),
        )
    assert "planning" not in initial["known_profiles"]
    patch = {
        "profiles": [
            {"profile": "life.action", **target("tool-model")},
            {"profile": "life.plan", "mode": "slot", "enabled": False},
        ]
    }
    preview = (await client.post("/v1/settings/resolve", json=patch)).json()
    assert resolution(preview, "life.action")["effective"] == target("tool-model")
    assert resolution(preview, "life.action")["source"] == "explicit"
    assert not resolution(preview, "life.plan")["enabled"]
    assert resolution(preview, "life.plan")["effective"] is None
    assert resolution((await client.get("/v1/settings/config")).json(), "life.action")[
        "effective"
    ] == target("talk")
    saved = await publish(client, patch)
    assert saved["profile_resolutions"] == preview["profile_resolutions"]
    assert "life.plan" in saved["unbound_degradations"]
    assert resolution(saved, "memory.extract")["effective"] == target("memorize")
    restored = await publish(
        client,
        {
            "profiles": [
                {
                    "profile": "life.action",
                    "mode": "slot",
                    **target("old"),
                    "fallback_provider_id": "dropped",
                    "fallback_model_id": "old",
                },
                {"profile": "life.plan", "mode": "slot"},
            ]
        },
    )
    assert restored["profile_resolutions"] == initial["profile_resolutions"]
    binding = next(p for p in restored["profiles"] if p["profile"] == "life.action")
    assert binding["provider_id"] == binding["model_id"] == ""
    assert binding["fallback_provider_id"] is binding["fallback_model_id"] is None
    result = await client.post("/v1/settings/rollback", json={"to_revision": saved["revision"]})
    assert result.status_code == 200
    assert (await client.get("/v1/settings/config")).json()["profile_resolutions"] == saved[
        "profile_resolutions"
    ]


async def test_quick_preview_preserves_unsaved_override_and_reports_indirect_changes(logged_in):
    client = logged_in.client
    slots = [{"slot": "fast", **target("default")}, {"slot": "creation", **target("writer")}]
    parents = [
        {"profile": "dialogue.fast", **target("talk")},
        {"profile": "memory.extract", **target("memorize")},
    ]
    await publish(client, {"profiles": parents, "slots": slots})
    override = {"profile": "life.action", **target("tools")}
    url = "/v1/settings/quick-config/preview"
    all_changes = (await client.post(url, json={})).json()["inherited_changes"]
    assert {item["profile"] for item in all_changes} == {"life.action", "life.plan", "reflection"}
    preview = (await client.post(url, json={"profiles": [override]})).json()
    assert preview["inherited_changes"] == [
        {
            "profile": role,
            "follows": "memory.extract",
            "before": target("memorize"),
            "after": target("writer"),
        }
        for role in ("life.plan", "reflection")
    ]
    assert not any(item["profile"].startswith("life.") or item["profile"] == "reflection"
                   for item in preview["profiles"])
    result = await publish(client, {"profiles": [override, *preview["profiles"]]})
    assert resolution(result, "life.action")["effective"] == target("tools")
    assert resolution(result, "life.plan")["effective"] == target("writer")
    assert resolution(result, "reflection")["effective"] == target("writer")
    assert resolution(result, "dialogue.fast")["effective"] == target("default")
    assert (await client.post(url, json={})).json()["inherited_changes"] == []


async def test_multiple_providers_are_a_valid_split_and_incompatible_choices_are_rejected(
    logged_in,
):
    client = logged_in.client
    payload = {
        "providers": [{"provider_id": "background", "kind": "fake", "enabled": True}],
        "profiles": [{"profile": "life.action", "provider_id": "background", "model_id": "action"}],
    }
    draft = (await client.put("/v1/settings/draft", json=payload)).json()
    assert not [e for e in draft["validation_errors"] if e["field"] == "providers"]
    saved = await publish(client, payload)
    assert resolution(saved, "life.action")["effective"]["provider_id"] == "background"
    assert resolution(saved, "dialogue.fast")["effective"]["provider_id"] == "fake"
    payload["providers"] = [
        {
            "provider_id": "embedding",
            "kind": "openai_embedding",
            "base_url": "https://example.test/v1",
        }
    ]
    payload["profiles"][0]["provider_id"] = "embedding"
    blocked = (await client.post("/v1/settings/resolve", json=payload)).json()
    assert resolution(blocked, "life.action")["source"] == "unavailable"
    invalid = (await client.put("/v1/settings/draft", json=payload)).json()
    assert any(
        e["field"] == "profiles.life.action.provider_id" and e["severity"] == "error"
        for e in invalid["validation_errors"]
    )


async def test_chain_backup_pairs_and_group_inheritance_round_trip(logged_in):
    client = logged_in.client
    roles = ("life.plan", "life.action", "dialogue.fast", "memory.extract", "perception.vision")
    patch = {
        "profiles": [
            {
                "profile": role, **target(role), "fallback_provider_id": "fake",
                "fallback_model_id": f"{role}-backup",
            }
            for role in roles
        ] + [{"profile": "dialogue.group", "mode": "slot"}]
    }
    preview = (await client.post("/v1/settings/resolve", json=patch)).json()
    saved = await publish(client, patch)
    for payload in (preview, saved):
        group = resolution(payload, "dialogue.group")
        assert group["follows"] == "life.action" and group["effective"] == target("life.action")
        assert group["source"] == "inherited"
    stored = {item["profile"]: item for item in saved["profiles"]}
    for role in roles:
        assert stored[role]["model_id"] == role
        assert stored[role]["fallback_provider_id"] == "fake"
        assert stored[role]["fallback_model_id"] == f"{role}-backup"


async def test_invalid_backup_pairs_cannot_be_published(logged_in):
    client = logged_in.client
    payload = {
        "providers": [{"provider_id": "other", "kind": "fake", "enabled": True}],
        "profiles": [
            {
                "profile": "life.plan", **target("same"), "fallback_provider_id": "fake",
                "fallback_model_id": "same",
            },
            {"profile": "life.action", **target("act"), "fallback_model_id": "without-provider"},
            {
                "profile": "perception.vision", **target("image"), "fallback_provider_id": "other",
                "fallback_model_id": "other-image",
            },
        ],
    }
    draft = (await client.put("/v1/settings/draft", json=payload)).json()
    fields = {e["field"] for e in draft["validation_errors"] if e["severity"] == "error"}
    assert {
        "profiles.life.plan.fallback_model_id", "profiles.life.action.fallback_provider_id",
        "profiles.perception.vision.fallback_provider_id",
    } <= fields
    assert (await client.post(
        "/v1/settings/publish", json={"revision": draft["revision"]}
    )).is_error
