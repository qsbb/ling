"""The scope and condition of a life preference must travel to the actual model together."""
import json

import pytest

from ling import worker
from ling.domains.persona.profile import PersonaProfile, ProfileEntry
from ling.infra.db import session_scope
from ling.infra.models import Persona
from ling.kernel import independent_activity
from ling.models.request_limits import estimate_input_tokens
from ling.ports.config import EffectiveConfig, ProfileBinding, ProviderConfig, ProviderModel
from ling.ports.model import ChatMessageIn
from ling.settings.service import ConfigService
from tests.integration.test_gap_solitude_life import gap as gap  # noqa: F401
from tests.integration.test_phone_attention import _enqueue, _prepare
from tests.integration.test_schedule_outline import _seed_persona
from tests.integration.test_solitude import route as route  # noqa: F401
from tests.integration.test_tools_turn_wiring import endpoint as endpoint  # noqa: F401
from tests.integration.test_work import Model

pytestmark = pytest.mark.w0_web
NOTE = "对屋檐下那个新巢感到好奇"
CONDITION = "只能隔着窗留意，不能靠近或打扰"
SHORT = "会在手工书上盖章"
SHORT_WHEN = "只在书已经装订好之后"
PRIOR = "不管什么时候都会去看鸟"
LIMIT = "不把小动物当作表演道具"
NARRATIVE = "她曾在放学路上看着云从钟楼旁飘过。"
SECRET = "专属关系不可给选群时参考"


async def _long_profile():
    await _seed_persona(system_prompt="旧屋外的墙上全是雨迹。" * 241 + NARRATIVE + PRIOR, boundaries=[LIMIT])
    async with session_scope() as db:
        row = await db.get_one(Persona, "persona_ling")
        row.profile = PersonaProfile(entries=(
            ProfileEntry(id="bird", text=NOTE + "\n" + "屋檐有落叶。" * 302, condition=CONDITION, replaces=PRIOR),
            ProfileEntry(id="book", text=SHORT, condition=SHORT_WHEN),
            ProfileEntry(id="private", text=SECRET, audience="private"),
            ProfileEntry(id="tone", text="语气专属句", section="expression"),
        )).model_dump(mode="json")


def _assert_scope(text, *, full=True):
    assert (NOTE in text) == (CONDITION in text) == full
    assert (NARRATIVE in text) == full
    assert text.count(SHORT) == text.count(SHORT_WHEN) == text.count(LIMIT) == 1
    assert PRIOR not in text and SECRET not in text and "语气专属句" not in text


@pytest.mark.parametrize("window", [None, 32768, 1120])
async def test_action_fits_actual_prompt_and_preserves_complete_conditions(logged_in, monkeypatch, window):
    await _long_profile()
    cfg = EffectiveConfig(
        revision=7, test_mode=True,
        providers={"p": ProviderConfig("p", "fake", models=(ProviderModel("a", context_window_tokens=window),))},
        profiles={"life.action": ProfileBinding("life.action", "p", "a")},
    )

    async def shown(self):
        return cfg

    monkeypatch.setattr(ConfigService, "effective", shown)
    data = {"当下的事实": "保留这个现场" * 53}
    model = Model({"action": "rest"})
    prompt = "这一次只决定自己想做什么。" * 12
    assert await independent_activity._decision(
        logged_in.settings, model, prompt, data, profile="life.action",
    ) == {"action": "rest"}
    actual = json.dumps(model.inputs[0], ensure_ascii=False)
    _assert_scope(actual, full=window != 1120)
    assert data["当下的事实"] == model.inputs[0]["当下的事实"]
    if window == 1120:
        assert "人设范围" in actual
        assert estimate_input_tokens([ChatMessageIn("system", model.rules[0]), ChatMessageIn("user", actual)]) <= 840
    else:
        assert "人设范围" not in actual


async def test_phone_selection_gets_long_authorized_preferences_but_no_private_preview(logged_in, endpoint, monkeypatch):
    await _prepare(logged_in, monkeypatch)
    await _long_profile()
    await _enqueue(logged_in)
    endpoint.script.append(({"content": '{"action":"leave"}'}, "stop"))
    await worker.handle_attention_tick({})
    assert len(endpoint.requests) == 1
    content = endpoint.requests[0]["messages"][1]["content"]
    assert "群通知" in content and "仅供本群" not in content
    _assert_scope(content)


async def test_solitude_gets_the_same_conditions_in_the_nested_persona(gap, route):
    await _long_profile()
    await gap({"decision": "pass", "basis": []})
    assert len(route.entries) == 1
    _assert_scope(str(json.loads(route.last_observation)["persona"]))
