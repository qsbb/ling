"""离线核对发布预演的来源、任务集合、凭据与两条摘要收集路径。"""

import hashlib
import io
import json
import zipfile
from datetime import UTC, datetime
from itertools import product
from pathlib import Path
from unittest.mock import Mock

import pytest
from scripts import release_candidate as candidate

ROOT = Path(__file__).resolve().parents[2]
SHA = "a" * 40
PAIR = {"api": "sha256:" + "1" * 64, "updater": "sha256:" + "2" * 64}
RECORD = dict(schema=1, sha=SHA, version="1.2.3", run=41, attempt=1, **PAIR)
GATES = ("ci", "mobile", "image", "updater-image")


def _workflow_jobs(path, prefix=""):
    yaml = pytest.importorskip("yaml")
    for key, job in yaml.safe_load(path.read_text(encoding="utf-8"))["jobs"].items():
        name = job.get("name", key)
        if "uses" in job:
            yield from _workflow_jobs(ROOT / job["uses"], name + " / ")
            continue
        axes = job.get("strategy", {}).get("matrix", {})
        for values in product(*axes.values()):
            display = name
            for axis, value in zip(axes, values, strict=True):
                display = display.replace("${{ matrix." + axis + " }}", str(value))
            yield prefix + display


def test_required_jobs_match_expanded_release_workflow():
    job_names = _workflow_jobs(ROOT / ".github/workflows/release.yml")
    assert sorted(job_names) == sorted([*candidate.REQUIRED, "promote", "release"])


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for key, value in {
        "GITHUB_REPOSITORY": "qsbb/ling",
        "GITHUB_EVENT_NAME": "push",
        "GITHUB_SHA": SHA,
        "GITHUB_WORKFLOW_SHA": SHA,
        "GITHUB_REF_TYPE": "tag",
        "GITHUB_REF_NAME": "main",
        "GITHUB_RUN_ID": "43",
        "GITHUB_RUN_ATTEMPT": "1",
        "VERSION": "1.2.3",
        "GITHUB_OUTPUT": str(tmp_path / "output"),
    }.items():
        monkeypatch.setenv(key, value)
    return tmp_path / "output"


@pytest.fixture
def preview(workspace, monkeypatch):
    run = dict(
        id=41,
        workflow_id=7,
        path=".github/workflows/release.yml",
        head_sha=SHA,
        event="workflow_dispatch",
        head_branch="main",
        run_attempt=1,
        repository={"full_name": "qsbb/ling"},
        head_repository={"full_name": "qsbb/ling"},
        status="completed",
        conclusion="success",
        created_at=datetime.now(UTC).isoformat(),
    )
    active = dict(run, id=43, event="push", head_branch="v1.2.3")
    runs = [active, run]
    jobs = [
        dict(
            name=name,
            status="completed",
            run_id=41,
            run_attempt=1,
            head_sha=SHA,
            conclusion="skipped" if name in {"promote", "release"} else "success",
        )
        for name in [*sorted(candidate.REQUIRED), "promote", "release"]
    ]
    owner = dict(id=41, head_sha=SHA, repository_id=5, head_repository_id=5)
    item = dict(id=21, name="ling-candidate-41-1", expired=False, workflow_run=owner)
    record = RECORD.copy()
    files = {"candidate.json": record}
    artifacts = [item]
    archive = io.BytesIO()

    def github(path):
        if path == f"actions/runs?head_sha={SHA}&per_page=100":
            return json.dumps(dict(total_count=len(runs), workflow_runs=runs)).encode()
        if path == "actions/runs/41/attempts/1/jobs?per_page=100":
            return json.dumps(dict(total_count=len(jobs), jobs=jobs)).encode()
        if path == "actions/runs/41/artifacts?per_page=100":
            with zipfile.ZipFile(archive, "w") as z:
                for filename, data in files.items():
                    z.writestr(filename, json.dumps(data))
            item.setdefault("digest", "sha256:" + hashlib.sha256(archive.getvalue()).hexdigest())
            item.setdefault("size_in_bytes", archive.tell())
            return json.dumps(dict(total_count=len(artifacts), artifacts=artifacts)).encode()
        assert path == "actions/artifacts/21/zip"
        return archive.getvalue()

    monkeypatch.setattr(candidate, "github", github)
    return dict(
        run=run,
        active=active,
        runs=runs,
        jobs=jobs,
        job=next(job for job in jobs if job["name"] == "image"),
        item=item,
        artifacts=artifacts,
        files=files,
        owner=owner,
        record=record,
    )


def _outputs(path):
    return dict(line.split("=", 1) for line in path.read_text(encoding="utf-8").splitlines())


def test_plan_reuses_both_verified_digests(preview, workspace):
    candidate.plan()
    assert _outputs(workspace) == dict(mode="reuse", source="41", **PAIR)


@pytest.mark.parametrize(
    "part,key,value",
    [
        ("run", "head_sha", "b" * 40),
        ("run", "head_branch", "feature"),
        ("run", "workflow_id", 8),
        ("run", "path", ".github/workflows/other.yml"),
        ("run", "head_repository", {"full_name": "other/ling"}),
        ("run", "run_attempt", 2),
        ("run", "created_at", "2000-01-01T00:00:00+00:00"),
        ("active", "head_branch", "v1.2.4"),
        ("job", "run_attempt", 2),
        ("job", "conclusion", "failure"),
        ("job", "conclusion", "skipped"),
        ("job", "run_id", 39),
        ("owner", "head_repository_id", 9),
        ("item", "expired", True),
        ("item", "digest", PAIR["api"]),
        ("item", "name", "ling-candidate-41-2"),
        ("item", "size_in_bytes", 20000),
        ("files", "extra.json", {}),
        ("record", "sha", "b" * 40),
        ("record", "attempt", 2),
        ("record", "run", 39),
        ("record", "version", "1.2.4"),
        ("record", "api", PAIR["updater"]),
        ("record", "updater", "latest"),
    ],
)
def test_plan_rejects_mismatched_evidence(preview, workspace, part, key, value):
    preview[part][key] = value
    candidate.plan()
    assert workspace.read_text() == "mode=build\n"


@pytest.mark.parametrize(
    "case", ["retry", "manual", "offline", "duplicate", "two_proofs", "new_failure", "main_pending"]
)
def test_plan_falls_back_without_partial_outputs(preview, workspace, monkeypatch, case):
    if case == "retry":
        monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "2")
    elif case == "manual":
        monkeypatch.setenv("GITHUB_REF_TYPE", "branch")
        monkeypatch.setenv("GITHUB_EVENT_NAME", "workflow_dispatch")
    elif case == "offline":
        monkeypatch.setattr(candidate, "github", Mock(side_effect=TimeoutError))
    elif case == "duplicate":
        preview["jobs"][1] = preview["jobs"][0]
    elif case == "two_proofs":
        preview["artifacts"].append(dict(preview["item"], id=22))
    elif case == "new_failure":
        preview["runs"].append(dict(preview["run"], id=42, conclusion="failure"))
    else:
        preview["runs"].append(
            dict(
                preview["run"],
                id=42,
                workflow_id=8,
                event="push",
                path=".github/workflows/ci.yml",
                conclusion=None,
            )
        )
    candidate.plan()
    assert workspace.read_text() == "mode=build\n"


def _needs(mode):
    info = dict(mode=mode, version="1.2.3")
    if mode == "reuse":
        info.update(source="41", **PAIR)
    needs = {key: {"result": "skipped" if mode == "reuse" else "success"} for key in GATES}
    needs["verify"] = dict(result="success", outputs=info)
    if mode == "build":
        needs["image"]["outputs"] = {"digest": PAIR["api"]}
        needs["updater-image"]["outputs"] = {"digest": PAIR["updater"]}
    return needs


@pytest.mark.parametrize(
    "mode,event",
    [
        ("build", "workflow_dispatch"),
        ("build", "push"),
        ("reuse", "push"),
    ],
)
def test_collect_only_records_a_manual_build(preview, workspace, monkeypatch, mode, event):
    monkeypatch.setenv("GITHUB_EVENT_NAME", event)
    monkeypatch.setenv("GITHUB_REF_TYPE", "branch" if event == "workflow_dispatch" else "tag")
    monkeypatch.setenv("NEEDS", json.dumps(_needs(mode)))
    candidate.collect()
    assert _outputs(workspace) == PAIR
    if event == "workflow_dispatch":
        assert json.loads(Path("candidate.json").read_bytes()) == dict(RECORD, run=43)
    else:
        assert not Path("candidate.json").exists()


@pytest.mark.parametrize(
    "mode,gate,result",
    [
        ("build", "verify", "failure"),
        ("build", "ci", "skipped"),
        ("build", "mobile", "failure"),
        ("build", "image", "cancelled"),
        ("build", "updater-image", "failure"),
        ("reuse", "image", "success"),
        ("reuse", "ci", "failure"),
    ],
)
def test_collect_rejects_mixed_or_failed_jobs(workspace, monkeypatch, mode, gate, result):
    needs = _needs(mode)
    needs[gate]["result"] = result
    monkeypatch.setenv("NEEDS", json.dumps(needs))
    with pytest.raises(ValueError):
        candidate.collect()
    assert not workspace.exists() and not Path("candidate.json").exists()


@pytest.mark.parametrize(
    "mode,ref,workflow_sha",
    [
        ("reuse", "branch", SHA),
        ("build", "tag", SHA),
        ("build", "branch", "b" * 40),
    ],
)
def test_manual_receipt_requires_fresh_branch_build(
    workspace, monkeypatch, mode, ref, workflow_sha
):
    monkeypatch.setenv("GITHUB_EVENT_NAME", "workflow_dispatch")
    monkeypatch.setenv("GITHUB_REF_TYPE", ref)
    monkeypatch.setenv("GITHUB_WORKFLOW_SHA", workflow_sha)
    monkeypatch.setenv("NEEDS", json.dumps(_needs(mode)))
    with pytest.raises(ValueError):
        candidate.collect()
    assert not workspace.exists() and not Path("candidate.json").exists()


@pytest.mark.parametrize(
    "key,value",
    [
        ("GITHUB_REF_TYPE", "tag"),
        ("GITHUB_REF_NAME", "feature"),
        ("GITHUB_WORKFLOW_SHA", "b" * 40),
        ("GITHUB_REPOSITORY", "other/ling"),
    ],
)
def test_invalid_manual_source_never_reaches_build(workspace, monkeypatch, key, value):
    monkeypatch.setenv("GITHUB_EVENT_NAME", "workflow_dispatch")
    monkeypatch.setenv("GITHUB_REF_TYPE", "branch")
    monkeypatch.setenv(key, value)
    with pytest.raises(ValueError):
        candidate.plan()
    assert not workspace.exists()


@pytest.fixture
def main_workflow(preview, monkeypatch):
    github = candidate.github
    proof = dict(
        preview["run"], path=".github/workflows/ci.yml", event="push", id=40, workflow_id=8
    )
    preview["runs"].append(proof)
    jobs = [
        dict(
            name=name,
            status="completed",
            run_id=40,
            run_attempt=1,
            head_sha=SHA,
            conclusion="success",
            labels=["ubuntu-latest" if name == "web" else "ubuntu-24.04"],
            steps=[
                dict(name=n, status="completed", conclusion="success")
                for n in (
                    ["Run pnpm test", "Run pnpm build"]
                    if name == "web"
                    else candidate.SHARD_STEPS[name[-2]]
                )
            ],
        )
        for name in sorted(candidate.MAIN["ci"])
    ]

    def api(path):
        if path == "actions/runs/40/attempts/1/jobs?per_page=100":
            return json.dumps(dict(total_count=len(jobs), jobs=jobs)).encode()
        return github(path)

    monkeypatch.setattr(candidate, "github", api)
    return proof, jobs


def test_main_gate_rechecked_in_preview_and_tag(preview, main_workflow, workspace, monkeypatch):
    monkeypatch.setenv("GITHUB_EVENT_NAME", "workflow_dispatch")
    monkeypatch.setenv("GITHUB_REF_TYPE", "branch")
    monkeypatch.setenv("GITHUB_RUN_ID", "41")
    candidate.plan()
    assert _outputs(workspace) == {"mode": "build", "ci": "40"}
    needs = _needs("build")
    needs["verify"]["outputs"]["ci"] = "40"
    needs["ci"]["result"] = "skipped"
    monkeypatch.setenv("NEEDS", json.dumps(needs))
    candidate.collect()
    record = json.loads(Path("candidate.json").read_text())
    assert record["schema"] == 2 and record["gates"] == {"ci": "40"}
    preview["record"].update(record)
    jobs = preview["jobs"]
    jobs[:] = [j for j in jobs if not j["name"].startswith("ci / ")]
    jobs.append(dict(preview["job"], name="ci", conclusion="skipped"))
    assert candidate.find_candidate(SHA, "1.2.3", 43) == record
    main_workflow[1][0]["conclusion"] = "failure"
    with pytest.raises(ValueError):
        candidate.collect()
    with pytest.raises(ValueError):
        candidate.find_candidate(SHA, "1.2.3", 43)


@pytest.mark.parametrize(
    "case",
    ["run", "branch", "sha", "labels", "skip", "browser", "voice", "agenda", "recovery", "missing", "fork", "failed", "age", "duplicate"],
)
def test_main_gate_requires_exact_evidence(main_workflow, case):
    proof, jobs = main_workflow
    assert candidate.main_gate("ci", SHA, 43) == "40"
    if case == "run":
        proof["run_attempt"] = 2
    if case == "branch":
        proof["head_branch"] = "dev"
    if case == "sha":
        jobs[0]["head_sha"] = "b" * 40
    if case == "labels":
        jobs[0]["labels"] = ["self-hosted"]
    if case == "skip":
        jobs[1]["steps"][-2]["conclusion"] = "skipped"
    required_steps = {
        "browser": ("1", "桌面与通话浏览器验收"),
        "voice": ("2", "实时通话时序验收"),
        "agenda": ("3", "日程生成与时间轴验收"),
        "recovery": ("3", "备份恢复与事项重启验收"),
    }
    if case in required_steps:
        shard, step = required_steps[case]
        match = next(job for job in jobs if job["name"] == f"test (py3.13, {shard})")
        match["steps"] = [s for s in match["steps"] if s["name"] != step]
    if case == "missing":
        jobs.pop()
    if case == "fork":
        proof["head_repository"] = {"full_name": "other/ling"}
    if case == "failed":
        proof["conclusion"] = "failure"
    if case == "age":
        proof["created_at"] = "2020-01-01T00:00:00Z"
    if case == "duplicate":
        jobs[-1] = jobs[0]
    with pytest.raises(ValueError):
        candidate.main_gate("ci", SHA, 43)


@pytest.mark.parametrize("case", ["later_failure", "digest", "run"])
def test_preview_is_rechecked_at_collection(preview, workspace, monkeypatch, case):
    candidate.plan()
    needs = _needs("reuse")
    needs["verify"]["outputs"].update(_outputs(workspace))
    if case == "later_failure":
        preview["run"]["conclusion"] = "failure"
    elif case == "digest":
        needs["verify"]["outputs"]["api"] = "sha256:" + "3" * 64
    else:
        needs["verify"]["outputs"]["source"] = "42"
    workspace.unlink()
    monkeypatch.setenv("NEEDS", json.dumps(needs))
    with pytest.raises(ValueError):
        candidate.collect()
    assert not workspace.exists()
