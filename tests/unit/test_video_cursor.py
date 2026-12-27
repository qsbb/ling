"""Cross-check sparse positions against literal, non-contiguous coverage."""

from itertools import permutations

from ling.domains.media.library import merge_progress


def test_partial_replay_order_never_invents_a_forward_cue():
    times = [0, .05, .35, 1, 1.05, 3, 4, 4.5, 5, 9.25, 12, 17.5]
    total = len(times)
    for order in permutations([(1, 4), (7, 12), (0, 3), (4, 7), (5, 10)]):
        progress: dict = {}
        left = set(range(total))
        for a, b in order:
            record = {
                "kind": "subtitles", "digest": "same", "ranges": [[a, b]], "total": total,
                "adjacent": {str(i): times[i] for i in {0, total - 1, a - 1, b} if 0 <= i < total},
            }
            progress = merge_progress(progress, record)
            left.difference_update(range(a, b))
            forward = [times[i] for i in left if i >= b]
            older = [times[i] for i in left if i < a]
            assert progress["count"] == total - len(left)
            assert progress["more"] is bool(left)
            assert progress.get("next_sec") == min(forward, default=None)
            assert progress.get("earlier_sec") == min(older, default=None)
            assert progress.get("last_unread_sec") == max((times[i] for i in left), default=None)


def test_change_does_not_use_positions_from_another_version():
    progress = merge_progress({}, {
        "kind": "frames", "digest": "before", "samples_ms": [0, 10, 35], "seen_ms": [10],
    })
    assert progress["next_sec"] == .035 and progress["earlier_sec"] == 0
    changed = merge_progress(progress, {
        "kind": "frames", "digest": "after", "samples_ms": [0, 200, 400], "seen_ms": [0, 200],
    })
    assert changed["next_sec"] == .4 and "earlier_sec" not in changed
    assert changed["seen_ms"] == [0, 200]
