"""CI 并行组必须恰好覆盖默认回归集，独占用例另跑一次。"""

import json
import shlex
from collections import Counter
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from scripts import ci_shards

ROOT = Path(__file__).resolve().parents[2]
BROWSER_FILES = {
    "test_computer_companion.py",
    "test_computer_console.py",
    "test_computer_reconnect.py",
    "test_computer_reports.py",
    "test_computer_revisions.py",
    "test_voice_call_console.py",
}


@pytest.mark.parametrize("fixture", ["web_env", "service_db", "postgres_session_factory"])
def test_shards_balance_schema_setup_and_keep_files_together(fixture):
    # 普通文件比数据库文件大，单按总数均衡会把三个建表文件全放到同一组。
    items = [
        SimpleNamespace(nodeid=f"tests/test_{i}.py::test_case[{n}]", fixturenames=fixtures)
        for i, (size, fixtures) in enumerate(
            [(9, []), (9, []), (3, [fixture]), (3, [fixture]), (3, [fixture])]
        )
        for n in range(size)
    ]
    assert ci_shards.assign_files(items) == ci_shards.assign_files(items[::-1])
    covered = []
    for shard in ci_shards.SHARDS:
        selected = items.copy()
        config = SimpleNamespace(getoption={"ci_shard": shard}.__getitem__, hook=Mock())
        ci_shards.pytest_collection_modifyitems(config, selected)
        config.hook.pytest_deselected.assert_called_once_with(
            items=[item for item in items if item not in selected]
        )
        db_files = [item.nodeid.split("::")[0] for item in selected if item.fixturenames]
        assert len(db_files) == 3 and len(set(db_files)) == 1
        covered.extend(item.nodeid for item in selected)
    assert Counter(covered) == Counter(item.nodeid for item in items)


@pytest.fixture
def jobs():
    yaml = pytest.importorskip("yaml")
    return yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())["jobs"]


def test_each_python_has_all_shards_and_one_copy_of_serial_gates(jobs):
    job = jobs["test"]
    assert job["strategy"]["fail-fast"] is False
    assert job["strategy"]["matrix"] == {
        "python-version": ["3.12", "3.13"],
        "shard": list(ci_shards.SHARDS),
    }
    assert job["services"]["postgres"]["env"]["POSTGRES_DB"] == "ling_test"
    assert job["env"]["LING_DATABASE_URL"] == job["env"]["LING_TEST_DATABASE_URL"]
    guards = {f"matrix.shard == {n}" for n in ci_shards.SHARDS}
    serial, excluded, benchmarks = [], [], []
    parallel = []
    for step in job["steps"]:
        if (
            step.get("name") == "静态检查"
            or step.get("run") == "python deploy/release/catalog.py validate"
        ):
            assert step["if"] in guards
        for line in step.get("run", "").splitlines():
            if not line.startswith(("pytest ", "python -m pytest ")):
                continue
            args = shlex.split(line.replace("${{ matrix.shard }}", "SHARD"))
            if "tests/integration/test_migrations.py" not in args:
                assert step["env"]["LING_TEST_MODE"] == "1"
            if "tests" in args:
                assert "if" not in step
                assert args[args.index("-n") + 1] == "auto"
                assert args[args.index("-p") + 1] == "scripts.ci_shards"
                assert "--ci-shard=SHARD" in args
                parallel.append(step)
                for arg in args:
                    if arg.startswith(("--ignore=", "--deselect=")):
                        flag, target = arg.split("=", 1)
                        assert flag == ("--deselect" if "::" in target else "--ignore")
                        excluded.append(target)
            else:
                assert step["if"] in guards
                assert "-n" not in args or args[args.index("-n") + 1] == "0"
                if "tests/integration/test_memory_gist_cues.py" in args:
                    assert step["if"] == "matrix.shard == 2"
                    assert args[args.index("-n") + 1] == "0"
                    assert "tests/integration/test_memory_gist_retrieval.py" in args
                targets = [arg for arg in args if arg.startswith("tests/")]
                if targets == ["tests/integration/benchmark_media_read.py"]:
                    assert args[args.index("-n") + 1] == "0"
                    benchmarks.append(step)
                else:
                    serial.extend(targets)

    assert len(benchmarks) == 1
    benchmark = benchmarks[0]
    assert benchmark["if"] == "matrix.shard == 2"
    assert not benchmark.get("continue-on-error")
    from scripts.release_candidate import SHARD_STEPS

    assert benchmark["name"] in SHARD_STEPS["2"]
    assert len(parallel) == 1
    assert Counter(serial) == Counter(excluded)
    assert {x.split("::")[-1].rsplit("/", 1)[-1] for x in serial} == {
        *BROWSER_FILES,
        "test_migrations.py",
        "test_git_boot.py",
        "test_git_checks.py",
        "test_git_environment.py",
        "test_git_executor.py",
        "test_git_supervisor.py",
        "test_git_transition.py",
        "test_git_update.py",
        "test_control_plane_auth.py",
        "test_identity_binding.py",
        "test_git_schema.py",
        "test_git_graph.py",
        "test_git_backup.py",
        "test_outbound_delivery_hardening.py",
        "test_backup_drill.py",
        "test_work_restart.py",
        "test_same_assistant_after_worker_restarts_keeps_only_the_authorized_history",
        "test_another_process_recovers_only_the_saved_version",
        "test_manual_outline_job.py",
        "test_life_timeline.py",
        "test_voice_call_live.py",
        "test_shared_arrangements.py",
        "test_inbound_diagnostic_status.py",
        "test_turn_mention_feedback.py",
        "test_memory_gist_retrieval.py",
        "test_memory_object_evidence.py",
        "test_memory_gist_authority.py",
        "test_memory_gist_choices.py",
        "test_memory_gist_conditions.py",
        "test_memory_gist_cues.py",
        "test_memory_gist_delivery.py",
        "test_memory_gist_exposure.py",
        "test_memory_gist_focus.py",
        "test_memory_gist_source_cues.py",
        "test_memory_gist_partial_delivery.py",
        "test_qqbot_self_recall.py",
        "test_worker_receipt_scheduler.py",
        "test_onebot_fresh_fixture.py",
        "test_onebot_intake.py",
        "test_diagnostics.py",
        "test_desktop_tasks.py",
        "test_work_job_terms.py",
        "test_cancel_after_first_continuation_frame_keeps_tool_snapshot",
        "test_connector_runtime_multi_acceptance.py",
        "test_dashboard_core_returns_while_diagnostics_are_still_waiting",
        "test_one_timed_out_day_read_does_not_hold_the_phone_or_other_cards",
        "test_brief_action_leaves_group_available_until_meal_boundary",
        "test_bad_published_payload_falls_back_to_defaults",
        "test_delivery_completion_keeps_actual_result_and_uses_default_bot_route",
        "test_group_handoff_checks_bot_and_expiration_but_accepts_namespace",
    }
    assert len(serial) == len(set(serial))


def test_parallel_workers_use_separate_databases_before_collection(jobs, monkeypatch):
    from execnet import XSpec
    from sqlalchemy.engine import make_url

    job = jobs["test"]
    parallel = next(step for step in job["steps"] if step.get("name") == "测试")
    services = job["services"]
    ports = [int(service["ports"][0].split(":")[0]) for service in services.values()]
    assert len(set(ports)) == len(ports) > 1
    assert all(service["env"] == services["postgres"]["env"] for service in services.values())
    assert f"--maxprocesses={len(ports)}" in shlex.split(parallel["run"])
    for name, value in job["env"].items():
        monkeypatch.setenv(name, value)
    specs = [XSpec("popen") for _ in ports]
    ci_shards.pytest_xdist_setupnodes(specs)
    base = make_url(job["env"]["LING_TEST_DATABASE_URL"])
    single = XSpec("popen")
    ci_shards.pytest_xdist_setupnodes([single])
    assert single.env == specs[0].env
    for spec, port in zip(specs, ports, strict=True):
        assert spec.env["LING_DATABASE_URL"] == spec.env["LING_TEST_DATABASE_URL"]
        assert make_url(spec.env["LING_TEST_DATABASE_URL"]) == base.set(port=port)


def test_worker_isolation_never_falls_back_to_a_shared_database(monkeypatch):
    from execnet import XSpec

    specs = [XSpec("popen") for _ in range(2)]
    monkeypatch.delenv("LING_CI_POSTGRES_PORTS", raising=False)
    ci_shards.pytest_xdist_setupnodes(specs)
    assert all(not spec.env for spec in specs)
    for ports in ("55432", "55432 55432"):
        monkeypatch.setenv("LING_CI_POSTGRES_PORTS", ports)
        with pytest.raises(pytest.UsageError):
            ci_shards.pytest_xdist_setupnodes(specs)
        assert all(not spec.env for spec in specs)
    monkeypatch.setenv("LING_CI_POSTGRES_PORTS", "55432 55433")
    monkeypatch.setenv("LING_TEST_DATABASE_URL", "postgresql+asyncpg://127.0.0.1/other")
    with pytest.raises(pytest.UsageError):
        ci_shards.pytest_xdist_setupnodes(specs)
    assert all(not spec.env for spec in specs)


def test_browser_acceptance_installs_locked_console_and_chromium_on_its_runner(jobs):
    steps = jobs["test"]["steps"]
    setup = next(i for i, step in enumerate(steps) if step.get("name") == "安装浏览器依赖")
    check = next(i for i, step in enumerate(steps) if step.get("name") == "桌面与通话浏览器验收")
    assert setup < check
    assert steps[setup]["if"] == steps[check]["if"] == "matrix.shard == 1"
    assert steps[setup]["working-directory"] == "clients/web-console"
    assert steps[setup]["run"].splitlines()[:2] == [
        "pnpm install --frozen-lockfile",
        "pnpm exec playwright install --with-deps chromium",
    ]
    args = shlex.split(steps[check]["run"])
    assert args[args.index("-n") + 1] == "0"
    assert {a for a in args if a.startswith("tests/")} == {f"tests/integration/{f}" for f in BROWSER_FILES}


def test_web_build_still_runs_the_type_checker_once(jobs):
    commands = [step.get("run") for step in jobs["web"]["steps"]]
    assert commands.index("pnpm build") < commands.index("pnpm test")
    assert commands.count("pnpm build") == 1
    build = jobs["web"]["steps"][commands.index("pnpm build")]
    assert build["working-directory"] == "${{ runner.temp }}/ling-web"
    assert "pnpm typecheck" not in commands
    scripts = json.loads((ROOT / "clients/web-console/package.json").read_text())["scripts"]
    assert scripts["build"].split(" && ") == ["tsc --noEmit -p tsconfig.json", "vite build"]


def test_upgrade_checks_run_before_business_tests_and_remain_release_gates(jobs):
    from deploy.update.git_checks import SHARDS
    from scripts.release_candidate import SHARD_STEPS

    for shard, required in SHARDS.items():
        steps = [
            step for step in jobs["test"]["steps"]
            if "if" not in step or step["if"] == f"matrix.shard == {shard}"
        ]
        names = [step.get("name") for step in steps]
        assert required <= set(SHARD_STEPS[shard])
        last = max(names.index(name) for name in required)
        for step in steps[:last + 1]:
            if "pytest " in step.get("run", ""):
                assert step["name"] in required
                assert not step.get("continue-on-error")
        assert last < names.index("测试")
