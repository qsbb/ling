"""Membership tests with fictional evidence, independent of storage or a model."""

from datetime import UTC, datetime

import pytest

from ling.domains.memory.gist_links import _group, cues
from ling.domains.memory.graph import _theme_groups
from ling.infra.models import MemoryGist, MemoryGistBatch

AT = datetime(2026, 6, 2, tzinfo=UTC)


def _stories(titles: list[str], *, archived: bool = True):
    items = []
    for i, title in enumerate(titles):
        ref = f"source-{i}"
        event = MemoryGist(
            id=str(i), title=title, mentioned_at=AT, gist="", cues=cues(title, ""),
            evidence={"gist": [[ref]], "title": [ref], "detail": []},
        )
        batch = MemoryGistBatch(
            id=f"batch-{i}", kind="archive" if archived and i == 0 else "live",
            window_id="room", version=1, basis={"archive_scope": "one"},
        )
        items.append((event, batch))
    return items


def _weak(titles: list[str]) -> list[set[str]]:
    events = [
        {"id": str(i), "summary": text, "occurred_start": AT, "visibility": "subject_private",
         "source_visibility": "subject_private"}
        for i, text in enumerate(titles)
    ]
    return [{item["id"] for item in group} for _, group, _ in _theme_groups(events)]


@pytest.mark.parametrize("titles", [
    ["周三下午两点去看牙", "周五下午两点送洗窗帘"],
    ["散步时在河堤遇见小橘", "散步时拍下山坡的晚霞"],
    ["多休息两天再去爬山", "多休息一会儿再回信"],
    ["凌晨五点出发等日出", "凌晨五点坐首班车回家"],
])
def test_search_fragments_are_not_map_titles(titles: list[str]) -> None:
    items = _stories(titles)
    assert _group(items, {}, items[0][0], for_recall=True)
    assert not _group(items, {}, items[0][0])  # The same clue is not shown as a relationship.
    assert _group(items, {}, None) == []
    assert _weak(titles) == []


def test_bridge_preserves_both_memberships_without_merging_the_topics() -> None:
    assert _weak(["帮隔壁小店修理胶片相机", "修理胶片相机后去河湾书店买书", "河湾书店即将搬迁"]) == [
        {"0", "1"}, {"1", "2"},
    ]


def test_two_objects_and_a_work_can_share_members_without_collapsing() -> None:
    items = _stories(["在旧书店遇见蓝鲸猫，借了《月亮河》", "蓝鲸猫睡在旧书店的《月亮河》旁"], archived=False)
    objects = {f"source-{i}": {"shop": "旧书店", "cat": "蓝鲸猫"} for i in range(2)}
    links = _group(items, objects, None)
    assert {(g.reason, g.label) for g in links} == {("object", "旧书店"), ("object", "蓝鲸猫"), ("topic", "月亮河")}
    assert len({g.key() for g in links}) == 3
    items[1][1].window_id = "different"
    assert _group(items, objects, None) == []


def test_frequent_supported_group_survives_the_501st_member() -> None:
    titles = ["一起看了《河湾书店》"] * 501
    assert _weak(titles) == [{str(i) for i in range(len(titles))}]
    link, = _group(_stories(titles), {}, None)
    assert link.label == "河湾书店" and len(link.members) == 501


def test_counted_noun_remains_a_topic_but_does_not_establish_identity() -> None:
    items = _stories(["在小桥发现了一只小刺猬。", "小刺猬第二天回到了树丛里。"])
    for focus in (None, items[0][0], items[1][0]):
        link, = _group(items, {}, focus)
        assert (link.reason, link.label) == ("topic", "小刺猬")
    items[1][1].kind = "archive"
    items[1][1].basis = {"archive_scope": "different"}
    assert _group(items, {}, None) == []
