from copy import deepcopy
from types import SimpleNamespace

import pytest

from ling.kernel.onebot_quote_recovery import _same_file_payload, _Target


@pytest.fixture
def packet():
    return dict(
        self_id=41000021,
        message_type="group",
        post_type="message",
        message_id=-401,
        group_id=6200031,
        user_id=3300014,
        sender={"user_id": 3300014, "role": "member"},
        time=1780000000,
        message=[{"type": "file", "data": {"file": "notes.md", "file_id": "opaque"}}],
    )


def target():
    return _Target(SimpleNamespace(account="41000021", group="6200031"), "-401")


def test_exact_packet(packet):
    assert _same_file_payload(packet, target(), source_time=packet["time"])
    assert _same_file_payload(
        {**packet, "message": "[CQ:file,file=a.md,file_id=a]"}, target(), source_time=packet["time"]
    )


@pytest.mark.parametrize(
    "key,value",
    [
        ("self_id", None),
        ("self_id", 123),
        ("message_type", "private"),
        ("post_type", "notice"),
        ("post_type", "message_sent"),
        ("message_id", True),
        ("message_id", "-402"),
        ("group_id", 6200032),
        ("user_id", 41000021),
        ("user_id", None),
        ("sender", {}),
        ("sender", {"user_id": 3300014}),
        ("sender", {"user_id": 3300014, "role": "unknown"}),
        ("sender", {"user_id": 22}),
        ("time", 1780000000000),
        ("time", 1780000001),
        ("message", []),
        ("message", [{"type": "text", "data": {"text": "[file]"}}]),
        ("message", [{"type": "onlinefile", "data": {}}]),
        ("message", "[CQ:file,file=a.md]hello"),
        ("message", "[CQ:file,file=a][CQ:image,file=b]"),
    ],
)
def test_inconsistent_scope_or_mixed_message(packet, key, value):
    changed = deepcopy(packet)
    changed[key] = value
    assert not _same_file_payload(changed, target(), source_time=packet["time"])
