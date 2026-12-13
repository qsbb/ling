"""只在 CI 的并行回归命令上通过 -p scripts.ci_shards 启用。"""

from collections import Counter

import pytest

SHARDS = (1, 2, 3)


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption("--ci-shard", type=int, choices=SHARDS, required=True)


def assign_files(items: list[pytest.Item]) -> dict[str, int]:
    """先均衡逐例建表的用例，再补齐普通用例。按文件分配，保留组内收集顺序。"""
    sizes: Counter[str] = Counter()
    db_cases: Counter[str] = Counter()
    for item in items:
        path = item.nodeid.partition("::")[0]
        sizes[path] += 1
        # 这两种函数级夹具每次都要建 schema、全量建表、再清理。
        # fixturenames 包含 logged_in 等嵌套依赖，无需手工维护慢文件名单。
        fixtures = getattr(item, "fixturenames", ())
        if {"web_env", "postgres_session_factory"}.intersection(fixtures):
            db_cases[path] += 1

    db_load: Counter[int] = Counter()
    total: Counter[int] = Counter()
    assignments = {}
    # 大文件先分。相同规模按路径打破平局，所有 runner 与 xdist worker 结果一致。
    for path in sorted(sizes, key=lambda p: (-db_cases[p], -sizes[p], p)):
        if db_cases[path]:
            shard = min(SHARDS, key=lambda n: (db_load[n], total[n]))
        else:
            shard = min(SHARDS, key=total.__getitem__)
        assignments[path] = shard
        db_load[shard] += db_cases[path]
        total[shard] += sizes[path]
    return assignments


@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    # 在 pytest 完成 -m 和 --deselect 过滤之后分组，保留项目默认筛选语义。
    shard = config.getoption("ci_shard")
    assignments = assign_files(items)
    selected: list[pytest.Item] = []
    others: list[pytest.Item] = []
    for item in items:
        target = assignments[item.nodeid.partition("::")[0]]
        (selected if target == shard else others).append(item)
    config.hook.pytest_deselected(items=others)
    items[:] = selected
