"""`StreamLog.since` 的游标完整性：续传接口据此决定"能续"还是"只能给快照"。

判据（先于实现写定）：

1. 片段没被裁剪时，`since(0)` 返回全部片段且 `complete=True`；
2. 片段被 `MAX_CHUNKS_PER_TURN` 裁掉了开头时，`since(0)` **必须**报
   `complete=False`——前端续传从 0 起步（实时 delta 里没有序号），
   把裁剪后的尾巴当成全文拼出来就是静默丢字；
3. 已经读到裁剪边界之后的游标（`since(n)` 且 n+1 仍在日志里）照常续传；
4. 游标落在被裁掉的区间里（n+1 已不在）→ `complete=False`。

第 2 条是这次修的缺陷：原实现只在 `last_sequence > 0` 时检查边界，
`since(0)` 永远 `complete=True`。第 1 条与第 2 条是同一输入形态（游标 0）
的正反两例，能区分"永远 True"与"永远 False"两种错误实现。
"""

from __future__ import annotations

from ling.kernel.stream_log import MAX_CHUNKS_PER_TURN, StreamLog


def _fill(log: StreamLog, count: int) -> None:
    for index in range(count):
        log.append(turn_id="t1", attempt=1, text=f"{index},")


def test_untrimmed_log_from_zero_is_complete_and_whole() -> None:
    log = StreamLog()
    _fill(log, 5)

    chunks, complete = log.since(turn_id="t1", attempt=1, last_sequence=0)

    assert complete is True
    assert [chunk.sequence for chunk in chunks] == [1, 2, 3, 4, 5]
    assert "".join(chunk.text for chunk in chunks) == "0,1,2,3,4,"


def test_trimmed_log_from_zero_reports_incomplete() -> None:
    log = StreamLog()
    _fill(log, MAX_CHUNKS_PER_TURN + 3)

    chunks, complete = log.since(turn_id="t1", attempt=1, last_sequence=0)

    # 开头 3 段已被裁掉：从 0 起步拼不出全文，必须改走快照。
    assert complete is False
    assert chunks == []


def test_cursor_past_trim_boundary_still_resumes() -> None:
    log = StreamLog()
    _fill(log, MAX_CHUNKS_PER_TURN + 3)
    first_kept = MAX_CHUNKS_PER_TURN + 3 - MAX_CHUNKS_PER_TURN + 1  # = 4

    chunks, complete = log.since(turn_id="t1", attempt=1, last_sequence=first_kept - 1)

    assert complete is True
    assert chunks[0].sequence == first_kept
    assert chunks[-1].sequence == MAX_CHUNKS_PER_TURN + 3


def test_cursor_inside_trimmed_range_reports_incomplete() -> None:
    log = StreamLog()
    _fill(log, MAX_CHUNKS_PER_TURN + 3)

    chunks, complete = log.since(turn_id="t1", attempt=1, last_sequence=1)

    assert complete is False
    assert chunks == []


def test_unknown_turn_is_incomplete() -> None:
    chunks, complete = StreamLog().since(turn_id="missing", attempt=1, last_sequence=0)

    assert complete is False
    assert chunks == []
