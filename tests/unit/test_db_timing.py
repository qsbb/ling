from ling.infra.db_timing import DatabaseTiming


def test_database_samples_are_bounded_independent_and_ordered() -> None:
    timing = DatabaseTiming()
    assert timing.summary()["acquire"] == {
        "count": 0, "median_ms": None, "p95_ms": None, "trend_ms": [],
    }
    timing.acquire.add(0)
    for ms in range(1, 206):
        timing.query.add(ms * 1_000_000)
    result = timing.summary()
    assert result["acquire"] == {"count": 1, "median_ms": 0, "p95_ms": 0, "trend_ms": []}
    assert result["query"] == {
        "count": 200, "median_ms": 105, "p95_ms": 195, "trend_ms": list(range(10, 201, 10)),
    }
