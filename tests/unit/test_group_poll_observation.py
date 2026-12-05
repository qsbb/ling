"""Fixed baseline replay for reading, choosing and channel acknowledgement."""

from dataclasses import replace

import pytest

from ling.domains.attention.service import PollResult, _narrate_poll


@pytest.mark.parametrize(
    ("poll", "text", "light", "expected"),
    [
        (PollResult("g", unseen_count=3, decision="skipped"), None, None,
         ("not_looked", 0, "none", "not_attempted")),
        (PollResult("g", unseen_count=3, decision="failed"), None, None,
         ("not_looked", 0, "none", "not_attempted")),
        (PollResult("g", unseen_count=3, decision="missed"), None, None,
         ("not_looked", 0, "none", "not_attempted")),
        (PollResult("g", unseen_count=3, read_count=3, decision="ignored"), None, None,
         ("looked", 3, "pass", "not_attempted")),
        (PollResult("g", read_count=2, decision="replied"), None, None,
         ("looked", 2, "speak", "not_attempted")),
        (PollResult("g", read_count=2, decision="reply_failed"), False, None,
         ("looked", 2, "speak", "unconfirmed")),
        (PollResult("g", read_count=2, decision="replied"), True, None,
         ("looked", 2, "speak", "confirmed")),
        (PollResult("g", read_count=2, decision="ignored", group_interest={"decision": "light_react"}),
         None, None, ("looked", 2, "react", "not_attempted")),
        (PollResult("g", read_count=2, decision="ignored", group_interest={"decision": "light_react"}),
         None, True, ("looked", 2, "react", "confirmed")),
    ],
)
def test_observation_distinguishes_read_and_delivery(poll, text, light, expected):
    observed = poll.observation(text_delivered=text, light_delivered=light)
    assert (observed["read"], observed["read_count"], observed["action"], observed["delivery"]) == expected


def test_throttled_poll_does_not_claim_it_opened_chat():
    skipped = PollResult("g", unseen_count=2, decision="skipped")
    ignored = replace(skipped, decision="ignored", read_count=2)
    assert "没打开" in _narrate_poll(skipped)
    assert "看了下" in _narrate_poll(ignored)
