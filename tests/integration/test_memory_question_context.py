"""Exercise memory routing at the boundary actually consumed by dialogue."""

from datetime import UTC, datetime, timedelta

import pytest

from ling.contracts.v1 import Visibility
from ling.domains.memory import providers
from ling.domains.memory.experience import render_experience
from ling.infra.db import session_scope
from ling.kernel.context import ContextCompiler
from ling.ports.config import MemoryPolicy
from tests.integration.test_memory_recall_quality import _fact, _window


@pytest.fixture(autouse=True)
def local_only(monkeypatch):
    monkeypatch.setattr(providers, "build_embedding", lambda *a, **k: None)
    monkeypatch.setattr(providers, "build_reranker", lambda *a, **k: None)


async def _ask(env, window, question, *, group=False, policy=None):
    async with session_scope() as db:
        result = await ContextCompiler(
            db, data_dir=env.settings.data_dir, memory_policy=policy or MemoryPolicy(), recall_timeout_seconds=30,
        ).compile(subject_id=env.subject_id, window_id=window, user_text=question, is_group=group)
    assert not result.meta.get("recall_budget_tripped") and not result.meta.get("recall_error")
    return "\n".join(m.content for m in result.messages if m.role == "system")


async def test_an_action_can_recover_the_speakers_original_condition_without_the_possessive(logged_in):
    env = logged_in
    window = await _window(env)
    group = await _window(env, visibility=Visibility.group_scope)
    before = datetime.now(UTC) - timedelta(days=1)
    condition = "以后不要替我点餐，牵我的手之前要先问我"
    draft = "改我的稿子前请保留原稿"
    async with session_scope() as db:
        db.add_all([
            _fact(env, "touch", condition, slot="boundary", value=condition, created_at=before, updated_at=before),
            _fact(env, "draft", draft, slot="boundary", value=draft, created_at=before, updated_at=before),
            _fact(env, "old", "请直接牵我的手", slot="boundary", value="请直接牵我的手", retracted=True),
        ])
        # Check the keyword path too, outside the pool of recent records.
        db.add_all(_fact(env, f"other-{i}", f"店里摆了第{i}盆春兰") for i in range(210))
    # This fixture has assertions but no original letter. It must not
    # satisfy a request for the wording of an earlier message.
    assert condition not in await _ask(env, window, "上次我怎么说牵手这件事的？")
    for q in ("我对牵手有什么要求？", "你还记得我对牵手的要求吗？", "牵手这件事，我有哪些要求？"):
        text = await _ask(env, window, q)
        assert condition in text and draft not in text and "请直接牵我的手" not in text
    assert draft in await _ask(env, window, "我对改稿子有什么要求？")
    assert condition not in await _ask(env, group, "我对牵手有什么要求？", group=True)
    for q in (
        "帮我修改台词「我对牵手有什么要求？」", "他对牵手有什么要求？",
        "我对牵手海报有什么要求？", "牵手用英语怎么说？", "帮我写一段牵手的戏。",
    ):
        assert condition not in await _ask(env, window, q), q


async def test_conversation_distinguishes_other_people_from_the_speaker(logged_in):
    env = logged_in
    window = await _window(env)
    async with session_scope() as db:
        db.add_all([
            _fact(env, "date", "我的生日是六月十一日", slot="birthday", value="六月十一日"),
            _fact(env, "another", "同学小陶的生日是八月十三日"),
            _fact(env, "book", "我和表姐常去的那家书店在青山路"),
        ])
    for question in ("你的生日是哪天呀？", "她生日是哪天？", "你还记得我同事小黎的生日吗？"):
        prompt = await _ask(env, window, question)
        assert "六月十一日" not in prompt and "八月十三日" not in prompt, question
    response = await _ask(env, window, "还记得同学小陶的生日是哪天吗？")
    assert "八月十三日" in response and "六月十一日" not in response
    own = await _ask(env, window, "对了，我是哪天出生的呀？")
    assert "六月十一日" in own and "八月十三日" not in own
    assert "青山路" not in await _ask(env, window, "你上次说的那本杂志，多少钱一本？")
    assert "青山路" in await _ask(env, window, "我和表姐常去的那家书店在哪？")


async def test_older_facts_are_findable_but_not_a_substitute_for_current_ones(logged_in):
    env = logged_in
    window = await _window(env)
    cutoff = datetime.now(UTC) - timedelta(days=3)
    async with session_scope() as db:
        db.add_all([
            _fact(env, "then", "用户在听潮馆工作", slot="works_at", value="听潮馆", valid_until=cutoff),
            _fact(env, "now", "我在明溪工坊工作", slot="works_at", value="明溪工坊", valid_from=cutoff),
            _fact(env, "wrong", "用户在翠山茶馆工作", slot="works_at", value="翠山茶馆",
                  valid_until=cutoff, retracted=True),
            _fact(env, "future", "用户在银叶社工作", slot="works_at", value="银叶社",
                  valid_from=cutoff + timedelta(days=20)),
        ])
    for q in ("请问，我如今在哪儿上班啊？", "你还记得我的工作单位吗？", "我在哪上班？"):
        current = await _ask(env, window, q)
        assert "明溪工坊" in current and all(n not in current for n in ("听潮馆", "翠山茶馆", "银叶社")), q
    for q in ("我当年在哪上班？", "以前我在哪儿工作呀？", "换工作之前，我的单位叫什么？"):
        earlier = await _ask(env, window, q)
        assert "听潮馆" in earlier and "以前的情况" in earlier, q
        assert all(n not in earlier for n in ("明溪工坊", "翠山茶馆", "银叶社")), q
    group = await _window(env, visibility=Visibility.group_scope)
    for q in ("我之前在哪儿工作啊？", "我的工作单位叫什么？"):
        for prompt in (
            await _ask(env, group, q, group=True),
            await _ask(env, window, q, policy=MemoryPolicy(max_injected_memories=0)),
        ):
            assert "明溪工坊" not in prompt and "听潮馆" not in prompt


async def test_private_recall_preview_matches_personal_fact_time_and_window(logged_in):
    env = logged_in
    window, other = await _window(env), await _window(env)
    cutoff = datetime.now(UTC) - timedelta(days=3)
    async with session_scope() as db:
        db.add_all([
            _fact(env, "then", "我在听潮馆工作", slot="works_at", valid_until=cutoff, source_window_id=window),
            _fact(env, "now", "我在明溪工坊工作", slot="works_at", valid_from=cutoff, source_window_id=window),
            _fact(env, "elsewhere", "我在荷叶社工作", slot="works_at", valid_until=cutoff, source_window_id=other),
        ])

    async def preview(question, **options):
        response = await env.client.post("/v1/memory/recall-debug", json={"query": question, **options})
        assert response.status_code == 200, response.text
        return response.json()

    current = "我现在在哪儿上班？"
    earlier = "我当年在哪上班？"
    for question in (current, earlier, "换工作之前，我的单位叫什么？"):
        past = question != current
        prompt = await _ask(env, window, question)
        result = await preview(question, window_id=window)
        assert result["history_mode"] == past
        assert result["strategy"] == ("past_fact" if past else "current_fact")
        assert [hit["memory_id"] for hit in result["hits"]] == ["then" if past else "now"]
        assert result["hits"][0]["text"] in prompt and "荷叶社" not in prompt

    forced = await preview(current, window_id=window, include_history=True)
    assert forced["history_mode"] and [hit["memory_id"] for hit in forced["hits"]] == ["then"]
    aggregate = await preview(earlier)
    assert not aggregate["history_mode"] and aggregate["strategy"] != "past_fact"


async def test_unstructured_questions_keep_their_original_evidence(logged_in):
    env = logged_in
    window = await _window(env)
    async with session_scope() as db:
        db.add(_fact(env, "object", "我把雨具放在北边书柜下层"))
    for question in ("我的雨具放哪儿了？", "我的雨具放哪儿了呀？"):
        assert "北边书柜" in await _ask(env, window, question)


async def test_other_person_alias_keeps_its_own_evidence_and_not_the_speakers(logged_in):
    from ling.domains.memory.entities import EntityService

    env = logged_in
    window = await _window(env)
    async with session_scope() as db:
        db.add_all([
            _fact(env, "self", "我的生日是六月十一日", slot="birthday", value="六月十一日"),
            _fact(env, "colleague", "美术编辑林珊庆生在八月十三日"),
        ])
        await db.flush()
        entities = EntityService(db)
        person = await entities.upsert(subject_id=env.subject_id, name="林珊", kind="person", aliases=["阿珊"])
        await entities.link(memory_id="colleague", entity_id=person.id)
    reply = await _ask(env, window, "你还记得同事阿珊的生日是哪天吗？")
    assert "八月十三日" in reply and "六月十一日" not in reply


async def test_multiple_projects_do_not_cancel_or_replace_each_other(logged_in):
    env = logged_in
    window = await _window(env)
    async with session_scope() as db:
        for tag, title in (("essay", "风铃志"), ("music", "小雨曲")):
            db.add(_fact(env, tag, f"我正在做{title}", slot="ongoing_project", value=title))
    prompt = await _ask(env, window, "我现在在做什么项目？")
    assert "风铃志" in prompt and "小雨曲" in prompt
    assert "第一人称指用户" in prompt


async def test_name_only_and_mixed_questions_keep_the_right_candidates(logged_in):
    from ling.domains.memory.entities import EntityService

    env = logged_in
    window = await _window(env)
    async with session_scope() as db:
        db.add_all([
            _fact(env, "mine", "用户的生日是十一月初七", slot="birthday", value="十一月初七"),
            _fact(env, "theirs", "方晴的生日在一月六日"),
            _fact(env, "journal", "我在给晨风校刊改稿"),
        ])
        await db.flush()
        person = await EntityService(db).upsert(subject_id=env.subject_id, name="方晴", kind="person")
        await EntityService(db).link(memory_id="theirs", entity_id=person.id)
    prompt = await _ask(env, window, "还记得方晴的生日吗？")
    assert "一月六日" in prompt and "十一月初七" not in prompt
    both = await _ask(env, window, "你还记得方晴和我的生日吗？")
    assert "十一月初七" in both and "一月六日" in both
    assert "晨风校刊" in await _ask(env, window, "还记得我正在给哪本校刊改稿吗？")


async def test_last_question_does_not_disappear_after_conversational_filler(logged_in):
    env = logged_in
    window = await _window(env)
    async with session_scope() as db:
        db.add_all([
            _fact(env, "book", "旧书店在花苑路"),
            _fact(env, "kite", "风筝还在花架上"),
            _fact(env, "hat", "帽子在抽屉里"),
        ])
    prompt = await _ask(env, window, "旧书店那件事已经解决了。风筝还在吗？")
    assert "花架" in prompt and "花苑路" not in prompt
    prompt = await _ask(env, window, "风筝呢？帽子呢？")
    assert "花架" in prompt and "抽屉" in prompt


async def test_confirmations_keep_concrete_details_and_ignore_unrelated_negation(logged_in):
    env = logged_in
    window = await _window(env)
    async with session_scope() as db:
        db.add_all([
            _fact(env, "links", "我的堂妹叫沈欣"),
            _fact(env, "tunnel", "我住在集贤巷口"),
            _fact(env, "limit", "我不能吃生冷食物"),
            _fact(env, "hobby", "我每天清晨做木工"),
        ])
    for question, match in (
        ("沈欣跟我是亲戚吗", "堂妹"),
        ("集贤巷那边是不是我住的地方", "巷口"),
        ("我是不是起得早，常在清晨做手工", "木工"),
    ):
        prompt = await _ask(env, window, question)
        assert match in prompt, question
    assert "生冷食物" not in await _ask(env, window, "车库的遥控器我是不是不能碰？")


async def test_kinship_aliases_resolve_in_queries_as_well_as_on_write(logged_in):
    from ling.domains.memory.entities import EntityService

    env = logged_in
    window = await _window(env)
    async with session_scope() as db:
        db.add_all([
            _fact(env, "mother", "妈妈过生日在立秋当天"),
            _fact(env, "self", "我的生日是元旦", slot="birthday", value="元旦"),
        ])
        await db.flush()
        person = await EntityService(db).upsert(subject_id=env.subject_id, name="妈", kind="person")
        await EntityService(db).link(memory_id="mother", entity_id=person.id)
    for q in ("母亲的生日是哪一天？", "我母亲的生日是哪一天？"):
        prompt = await _ask(env, window, q)
        assert "立秋" in prompt and "元旦" not in prompt, q


async def test_person_match_applies_to_episodes_and_preserves_linked_names(logged_in):
    from ling.domains.memory.entities import EntityService
    from ling.domains.memory.service import MemoryService

    env = logged_in
    window = await _window(env)
    async with session_scope() as db:
        memory = MemoryService(db)
        for tag, phrase in (
            ("mine", "用户：我养了一只秋田犬。"),
            ("roommate", "用户：我的室友养了一只橘猫。"),
            ("friend", "用户：同学简珊领养了一只流浪狗。"),
        ):
            episode = await memory.record_episode(
                subject_id=env.subject_id, window_id=window, summary=phrase, source_event_ids=[tag],
            )
            if tag == "friend":
                service = EntityService(db)
                friend = await service.upsert(
                    subject_id=env.subject_id, name="简珊", aliases=["小珊"], kind="person",
                )
                await service.link(memory_id=episode, entity_id=friend.id, record_type="experience")
    response = await _ask(env, window, "还记得室友养了什么宠物吗？")
    assert "橘猫" in response and "秋田犬" not in response and "流浪狗" not in response
    response = await _ask(env, window, "还记得小珊养了什么宠物吗？")
    assert "流浪狗" in response and "秋田犬" not in response and "橘猫" not in response


async def test_supplied_quote_preserves_recall_but_is_not_verbatim_evidence(logged_in):
    env = logged_in
    window = await _window(env)
    group = await _window(env, visibility=Visibility.group_scope)
    fact = "雪松码头的礼物是琥珀风铃"
    async with session_scope() as db:
        db.add(_fact(env, "wind_chime", fact, source_window_id=window))

    question = "你还记得雪松码头的礼物是什么吗？"
    supplied = "故事里的原话是「别照剧本演了」。" + question
    for mode in ("off", "active"):
        policy = MemoryPolicy(gist_mode=mode)
        for line in (
            question, supplied, "剧本里写着“请找找我的原话”。" + question,
            "小说中的原话是「别照剧本演了」，" + question,
        ):
            async with session_scope() as db:
                ctx = await ContextCompiler(
                    db, memory_policy=policy, recall_timeout_seconds=30,
                ).compile(subject_id=env.subject_id, window_id=window, user_text=line)
            assert ctx.experience is None
            assert "wind_chime" in ctx.memory_ids
            assert any(m.role == "system" and fact in m.content for m in ctx.messages)
            assert any(m.role == "user" and line in m.content for m in ctx.messages)
        assert fact not in await _ask(env, group, supplied, group=True, policy=policy)
        for request in ("我最早提过雪松码头的原话是什么？", "我最早说雪松码头的原话。你还记得吗？"):
            prompt = await _ask(env, window, request, policy=policy)
            assert fact not in prompt and "核对" in prompt


async def test_a_new_question_after_topic_change_can_look_up_its_subject_without_reopening_history(logged_in):
    from tests.integration.test_context_history_window import _compile, _seed

    env = logged_in
    window = await _window(env)
    old = "上一个话题只聊过天文望远镜。"
    job = "我在明溪工坊工作"
    await _seed(env, window, sender=env.subject_id, texts=[old])
    async with session_scope() as db:
        db.add(_fact(env, "work", job, slot="works_at", value="明溪工坊"))
    for text in ("换个话题，我在哪儿上班？", "先不聊这个了。我的工作单位叫什么"):
        result = await _compile(env, window, text=text)
        assert result.meta["history_scope"] == "opening"
        assert old not in "\n".join(m.content for m in result.messages)
        assert any(m.role == "system" and "明溪工坊" in m.content for m in result.messages)
        assert any(m.role == "user" and text in m.content for m in result.messages)
    for text in ("换个话题", "换个话题，散步吧。", "换个话题，后来呢？", "换个话题，台词是「我在哪儿上班？」。"):
        result = await _compile(env, window, text=text)
        assert result.meta["memory_recall_skipped"] == "topic_change"
        assert all(old not in m.content and "明溪工坊" not in m.content for m in result.messages)
    assert job not in await _ask(env, window, "换个话题，我在哪上班？", policy=MemoryPolicy(max_injected_memories=0))


@pytest.mark.parametrize(("question", "answer", "other_work", "other_object"), [
    (
        "（我停在原地，留出距离。）先停，今晚不继续了。咱们说点别的，上周一起修好的是哪盏灯？",
        "咱们上周合作修好了店门左边的琥珀色小灯。",
        "上周合作画了绿色台灯。",
        "上周合作修好了车上的折叠椅。",
    ),
    (
        "换个话题，上月一同挑中的是哪一本书？",
        "咱们上月共同挑中了《星河》这本书。",
        "上月一起归还了那本工具书。",
        "上月一起挑中了演出用的海报。",
    ),
    (
        "刚才在改剧本。咱俩上周修好的是哪盏灯？",
        "咱们上周合作修好了店门左边的琥珀色小灯。",
        "上周合作画了绿色台灯。",
        "上周合作修好了车上的折叠椅。",
    ),
    (
        "我俩上月一同挑中的是哪本书？",
        "我们上月共同挑中了《星河》这本书。",
        "上月一起归还了那本工具书。",
        "上月一起挑中了演出用的海报。",
    ),
], ids=["repair", "select", "after-editing", "pair"])
async def test_lookup_by_shared_action_and_object(logged_in, question, answer, other_work, other_object):
    env = logged_in
    window = await _window(env)
    other = await _window(env)
    async with session_scope() as db:
        for index, text in enumerate((answer, other_work, other_object)):
            db.add(_fact(env, f"prop-{index}", text, visibility="window_private", source_window_id=window))
        db.add(_fact(env, "removed", "已撤回" + answer, retracted=True))
    prompt = await _ask(env, window, question)
    assert answer in prompt
    assert "已撤回" not in prompt and other_work not in prompt and other_object not in prompt
    assert answer not in await _ask(env, other, question)
    line = question.rsplit("，", 1)[-1]
    assert answer not in await _ask(env, window, f"台词是「{line}」。帮我换个更委婉的说法。")


async def test_using_two_shared_memories_in_one_new_line(logged_in):
    env = logged_in
    window = await _window(env)
    other = await _window(env)
    light = "上周修好的是左边的琥珀色小灯，右边绿灯还在送修。"
    dance = "咱们常听的最后一支舞叫《蓝玻璃》。"
    async with session_scope() as db:
        for idx, value in enumerate((light, dance, "上周去了森林公园", "前一版剧本叫《菠萝》")):
            db.add(_fact(env, f"prop-{idx}", value, visibility="window_private", source_window_id=window))

    for request in (
        "忘掉前一版剧本。写句新台词，把最后一支舞和上周修好的灯都带上。",
        "忘掉前一版剧本。写句新台词，把最后一支舞和上周修好的灯都用上。",
        "请把最后一支舞和上周修好的灯写成一句台词。",
        "把「最后一支舞」与「上周修好的灯」加到这段独白里。",
    ):
        prompt = await _ask(env, window, request)
        assert light in prompt and dance in prompt
        assert "森林公园" not in prompt and "菠萝" not in prompt
        elsewhere = await _ask(env, other, request)
        assert light not in elsewhere and dance not in elsewhere
    for unrelated in (
        "别把最后一支舞和上周修好的灯写进新剧本。帮我写一句关于落雪的台词。",
        "他说「把最后一支舞和上周修好的灯都带上」。我想了解和声知识。",
        "他写的台词是「收工了，把最后一支舞和上周修好的灯都带上」。我想了解和声知识。",
        "演员说「我想看上周的原话」。帮我把这句改得更礼貌些。",
        "先把最后一支舞和上周修好的灯放在一边，咱们改聊数据库怎么建表？",
    ):
        prompt = await _ask(env, window, unrelated)
        assert light not in prompt and dance not in prompt


async def test_the_question_in_a_line_does_not_replace_the_speakers_own_question(logged_in):
    env = logged_in
    window = await _window(env)
    light = "上周修好的是左边的琥珀色小灯。"
    dance = "最后一支舞叫《蓝玻璃》。"
    gift = "雪松码头的礼物是一只蓝色风铃。"
    async with session_scope() as db:
        for idx, value in enumerate((light, dance, gift)):
            db.add(_fact(env, f"line-{idx}", value, visibility="window_private", source_window_id=window))

    for line in ("「雪松码头的礼物是什么？」", "“雪松码头的礼物是海螺吗？”"):
        question = await _ask(env, window, f"台词是{line}。最后一支舞叫什么？")
        assert dance in question and gift not in question
        materials = await _ask(env, window, f"改一下{line}这句台词，把最后一支舞和上周修好的灯都写进开场白。")
        assert light in materials and dance in materials and gift not in materials
    title = await _ask(env, window, "「雪松码头」的礼物是什么？")
    assert gift in title and dance not in title


@pytest.mark.parametrize("mode", ["off", "active", "records"])
async def test_lookup_uses_own_question_without_losing_the_supplied_line(logged_in, mode):
    from tests.integration.test_memory_gists import RAW, start

    window = await start(logged_in, mode)
    question = "台词是「你当时说过会一直陪我」。我形容路灯的原话是什么？"
    async with session_scope() as db:
        ctx = await ContextCompiler(db, memory_policy=MemoryPolicy(gist_mode=mode)).compile(
            subject_id=logged_in.subject_id, window_id=window, user_text=question,
        )
    assert ctx.experience and ctx.experience.state == "hit"
    assert any(item.get("text") == RAW for item in ctx.experience.items)
    assert any(m.role == "user" and m.content == question for m in ctx.messages)
    async with session_scope() as db:
        declined = await ContextCompiler(db, memory_policy=MemoryPolicy(gist_mode=mode)).compile(
            subject_id=logged_in.subject_id, window_id=window,
            user_text=question + "算了，不用查原话，讲讲大意就好。",
        )
    assert declined.experience is None


@pytest.mark.parametrize("mode", ["off", "active", "records"])
async def test_lookup_and_an_independent_question_keep_separate_evidence(logged_in, mode):
    from tests.integration.test_memory_policy import _publish

    env = logged_in
    await _publish(env, {"memory": {"gist_mode": mode}})
    window = await _window(env)
    original = "我最早提过雪松码头的原话是什么？"
    separate = "上周修好的是哪盏灯？"
    light = "上周修好的是左边的琥珀色小灯。"
    async with session_scope() as db:
        db.add(_fact(env, "lamp", light, source_window_id=window, visibility="window_private"))
        db.add(_fact(env, "distractor", "雪松码头的礼物是风铃。", source_window_id=window, visibility="window_private"))
    for question in (original + "另外，" + separate, separate + original):
        async with session_scope() as db:
            ctx = await ContextCompiler(db, memory_policy=MemoryPolicy(gist_mode=mode)).compile(
                subject_id=env.subject_id, window_id=window, user_text=question,
            )
        assert ctx.experience and ctx.experience.state == "no_match"
        assert set(ctx.memory_ids) == {"lamp"}
        system = "\n".join(m.content for m in ctx.messages if m.role == "system")
        assert not ctx.experience.items
        notice = render_experience(ctx.experience, budget_chars=None)
        assert notice.strip() and notice in system
        assert light in system and "风铃" not in system
        assert any(m.role == "user" and m.content == question for m in ctx.messages)
    disabled = await _ask(env, window, original + separate, policy=MemoryPolicy(gist_mode=mode, max_injected_memories=0))
    assert "风铃" not in disabled and light not in disabled


async def test_asking_for_one_record_does_not_relax_the_other_topics_mention_policy(logged_in, monkeypatch):
    env = logged_in
    window = await _window(env)
    light = "修好的是左边的琥珀色小灯。"
    async with session_scope() as db:
        db.add(_fact(env, "prop", light, source_window_id=window, visibility="window_private"))
    monkeypatch.setattr("ling.kernel.context.read_mention_policies", lambda path: {
        env.subject_id: {"prop": "avoid_unless_asked"},
    })
    question = "修好的是哪盏灯？"
    assert light not in await _ask(env, window, question)
    assert light not in await _ask(env, window, "我最早提过雪松码头的原话是什么？" + question)
