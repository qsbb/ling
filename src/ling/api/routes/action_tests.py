"""Owner-only actions, with no cacheable transcripts or side effects on reads."""

from fastapi import APIRouter, Request, Response
from pydantic import BaseModel, ConfigDict, Field, StrictBool

from ling.api.deps import ConfigDep, SettingsDep
from ling.api.errors import invalid
from ling.api.guards import OwnerAuth, OwnerWrite
from ling.application.action_tests.catalog import catalog
from ling.application.action_tests.run import execute, failures, outcome

router = APIRouter(prefix="/action-tests", tags=["maintenance"])


class TestAction(BaseModel):
    model_config = ConfigDict(extra="forbid")
    feature: str = Field(min_length=1, max_length=40)
    request_id: str = Field(pattern=r"^[a-f0-9]{32}$")
    target: str | None = Field(default=None, max_length=64)
    confirmed: StrictBool


@router.get("")
async def actions(_owner: OwnerAuth, settings: SettingsDep, response: Response, config: ConfigDep):
    response.headers["Cache-Control"] = "no-store"
    return await catalog(settings, config)


@router.get("/failures")
async def recent_failures(_owner: OwnerAuth, settings: SettingsDep, response: Response):
    response.headers["Cache-Control"] = "no-store"
    return await failures(settings.actor_id)


@router.post("")
async def run_action(
    body: TestAction,
    _owner: OwnerWrite,
    request: Request,
    response: Response,
    settings: SettingsDep,
    config: ConfigDep,
):
    if not body.confirmed:
        raise invalid("请先确认本次测试的影响")
    response.headers["Cache-Control"] = "no-store"
    return await execute(
        request.app, settings, config, body.feature, body.request_id, body.target,
        subject_id=_owner.user.subject_id,
    )


@router.get("/works")
def written_works(_owner: OwnerAuth, settings: SettingsDep, response: Response):
    """Read the same bounded, immutable actor works as the private workshop."""
    from ling.domains.desktop import local_workshop as desk

    response.headers["Cache-Control"] = "no-store"
    root, actor = settings.data_dir, settings.actor_id
    status = desk.inspect_desk(root, actor)
    if status.read_error:
        raise invalid(status.read_error)
    items = []
    for name in status.files:
        try:
            receipt = desk.read_work(root, actor, name)
            text = desk.saved_text(root, actor, name, receipt["sha256"])
        except (OSError, ValueError):
            continue
        items.append({"title": name, "text": text})
    if status.files and not items:
        raise invalid("作品区内的文字作品无法读取，请检查文件权限和版本")
    return items


@router.get("/results/{request_id}")
async def result(request_id: str, _owner: OwnerAuth, settings: SettingsDep, response: Response):
    response.headers["Cache-Control"] = "no-store"
    return await outcome(settings.actor_id, request_id)
