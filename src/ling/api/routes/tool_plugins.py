"""Read-only operator view of the installed tool plugins and conversation readiness."""

from fastapi import APIRouter, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select

from ling.api.deps import ConfigDep, CurrentAuth, DbSession, RouterDep, SettingsDep
from ling.api.errors import LingError
from ling.api.guards import OwnerAuth, OwnerWrite
from ling.capabilities.external_plugin_contract import SUPPORTED_CAPABILITIES
from ling.capabilities.external_plugins_service import ExternalPluginService, to_public
from ling.capabilities.tool_plugins import PluginManifestError, load_tool_plugins, manifest_revision
from ling.contracts.v1 import ErrorCode
from ling.infra.models import Operation, PromptSnapshot, Window, utcnow
from ling.kernel import channel_actions as qa
from ling.models.tool_wire import latest_wire
from ling.ports.model import NATIVE_TOOLS_PROFILES, kind_may_have_native_tools

router = APIRouter(tags=["tools"])


@router.get("/settings/tool-status")
async def tool_status(
    auth: CurrentAuth, config: ConfigDep, model_router: RouterDep, settings: SettingsDep,
    request: Request, session: DbSession,
) -> dict:
    if auth.user.role not in {"owner", "admin"}:
        raise LingError(ErrorCode.forbidden, "工具设置仅管理员可查看", status_code=403)

    effective = await config.effective()
    profiles: dict[str, str] = {}
    evidence: dict[str, dict | None] = {}
    # Worker and API may be different processes. Read ONLY the bounded tool-evidence projection from
    # unexpired snapshots, never prompts/QQ contents, and never use an observation as a permission bit.
    observations = await session.scalars(select(PromptSnapshot.payload["tool_evidence"]).where(
        PromptSnapshot.actor_id==settings.actor_id, PromptSnapshot.expires_at > utcnow(),PromptSnapshot.payload["tool_evidence"].is_not(None))
        .order_by(PromptSnapshot.created_at.desc()).limit(256))
    previous = [r for item in observations if isinstance(item,dict)
                for r in item.get("requests",()) if isinstance(r,dict) and r.get("tool_count")]
    for profile in sorted(NATIVE_TOOLS_PROFILES):
        resolved = effective.resolve_profile(profile)
        provider = effective.providers.get(resolved.provider_id or "")
        if not resolved.usable or provider is None:
            status = "unbound"
        elif not (kind_may_have_native_tools(provider.kind) and model_router.native_tools_support(effective, profile)
                  or model_router.fallback_encodes_tools(effective, profile)):
            status = "unsupported_protocol"
        else:
            state = latest_wire(provider.provider_id, resolved.model_id or "", effective.revision, profile)
            matches = sorted((r for r in previous if (r.get("provider"),r.get("model"),r.get("profile"),r.get("revision"))==
                (provider.provider_id,resolved.model_id,profile,effective.revision)), key=lambda r: str(r.get("at","")), reverse=True)
            if matches and (state is None or str(matches[0].get("at",""))>str(state.get("at",""))):
                state={k:v for k,v in matches[0].items() if k not in {"names"}}
            evidence[profile] = state
            status = "unverified" if state is None else str(state["state"])
        profiles[profile] = status

    try:
        installed = load_tool_plugins(settings.data_dir)
        manifest_valid = True
    except PluginManifestError:
        installed = ()
        manifest_valid = False
    external = await ExternalPluginService(session).list_registered()
    return {
        "tools_enabled": effective.dialogue.tools_enabled,
        "search_configured": bool(settings.brave_search_api_key),
        "browser_search_enabled": effective.dialogue.browser_search_enabled,
        "bilibili_search_enabled": effective.dialogue.bilibili_search_enabled,
        "profiles": profiles,
        "evidence": evidence,
        "manifest_valid": manifest_valid,
        "manifest_revision": manifest_revision(installed) if manifest_valid else None,
        "plugins": [
            {"id": plugin.id, "name": plugin.name, "enabled": plugin.enabled, "model_callable": plugin.model_callable}
            for plugin in installed
        ],
        "external_plugins": [to_public(row) for row in external],
        "external_capabilities": sorted(SUPPORTED_CAPABILITIES),
    }


class QQGrantRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    revision: int = Field(ge=0)
    tools: list[str] = Field(max_length=512)
    automatic: list[str] = Field(default_factory=list, max_length=2)
    independent_browse_label: str | None = Field(default=None, min_length=1, max_length=60)
    target_window_id: str | None = Field(default=None, max_length=64)


class QQDecisionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    digest: str = Field(pattern=r"^[a-f0-9]{64}$")


def _owner(auth) -> None:
    if auth.user.role not in {"owner", "admin"}:
        raise LingError(ErrorCode.forbidden, "仅管理员可管理平台能力", status_code=403)


def _scope_error(exc: qa.ScopeError) -> LingError:
    if str(exc).endswith("not_found"):
        return LingError(ErrorCode.not_found, "找不到这个窗口或操作", status_code=404)
    if str(exc) in {"proposal_changed","revision_conflict"}:
        return LingError(ErrorCode.conflict, "状态或配置已更新，请重新核对", status_code=409)
    return LingError(ErrorCode.invalid_request, "授权范围或目标绑定不满足条件：" + str(exc), status_code=422)


@router.get("/settings/qq-capabilities")
async def qq_capabilities(auth: OwnerAuth, settings: SettingsDep, session: DbSession) -> dict:
    _owner(auth)
    windows = (await session.scalars(select(Window).where(Window.actor_id == settings.actor_id, Window.archived.is_(False),
        Window.channel.in_(("onebot","qqbot","web"))).order_by(Window.id))).all()
    operations = (await session.scalars(select(Operation).where(Operation.actor_id == settings.actor_id, Operation.kind == qa.KIND)
            .order_by(Operation.created_at.desc()).limit(100))).all()
    return {"catalog": qa.catalog(), "autonomous_life_enabled": settings.autonomous_life_enabled,
            "windows": [{"id":w.id, "title":w.display_name_override or w.title, "channel":w.channel,
            "subject_id":w.subject_id, "visibility":w.visibility, "instance_id":w.origin_instance_id, "receiver":w.platform_account_ref, "bound":qa.origin_allowed(w,w),
            "grant_revision":qa.grant_data(w)["revision"]} for w in windows], "operations":[qa.public_operation(o) for o in operations]}


@router.get("/settings/qq-capabilities/windows/{window_id}")
async def get_qq_grant(window_id: str, auth: OwnerAuth, settings: SettingsDep, session: DbSession) -> dict:
    _owner(auth)
    window = await session.get(Window,window_id)
    if not window or window.actor_id != settings.actor_id:
        raise _scope_error(qa.ScopeError("window_not_found"))
    value = {k:v for k,v in qa.grant_data(window).items() if k not in {"binding", "recipient"}}
    # Read only typed evidence of this one conversation. It is a historical observation,
    # not current permission and not an availability probe against a third-party account.
    snap = (await session.execute(select(
        PromptSnapshot.created_at, PromptSnapshot.payload["tool_evidence"]
    ).where(PromptSnapshot.actor_id == settings.actor_id, PromptSnapshot.window_id == window.id,
            PromptSnapshot.expires_at > utcnow(), PromptSnapshot.payload["tool_evidence"].is_not(None))
      .order_by(PromptSnapshot.created_at.desc(), PromptSnapshot.id.desc()).limit(1))).first()
    value["last_projection"] = None
    if snap and isinstance(snap[1], dict):
        evidence = snap[1]
        requests = [r for r in evidence.get("requests", []) if isinstance(r, dict)]
        names = sorted({n for r in requests for n in r.get("names", []) if isinstance(n,str)})
        value["last_projection"] = {
            "at": snap[0].isoformat(), "forwarded": names, "has_wire": bool(requests),
            "names_complete": not evidence.get("truncated") and all("names" in r for r in requests),
            "gate": evidence.get("gate"),
        }
    return value


@router.put("/settings/qq-capabilities/windows/{window_id}")
async def put_qq_grant(window_id: str, body: QQGrantRequest, auth: OwnerWrite, settings: SettingsDep, session: DbSession) -> dict:
    _owner(auth)
    try:
        return await qa.set_grants(session, actor=settings.actor_id, window_id=window_id, **body.model_dump())
    except qa.ScopeError as exc:
        raise _scope_error(exc) from exc


@router.get("/settings/qq-capabilities/operations/{op_id}")
async def qq_operation(op_id: str, auth: OwnerAuth, settings: SettingsDep, session: DbSession) -> dict:
    _owner(auth)
    try:
        return await qa.inspect_operation(session,settings,op_id)
    except qa.ScopeError as exc:
        raise _scope_error(exc) from exc


@router.post("/settings/qq-capabilities/operations/{op_id}/{decision}")
async def qq_operator_decision(op_id: str, decision: str, body: QQDecisionRequest, request: Request, auth: OwnerWrite,
                               settings: SettingsDep) -> dict:
    _owner(auth)
    if decision not in {"confirm","cancel"}:
        raise _scope_error(qa.ScopeError("operation_not_found"))
    try:
        return await qa.dispatch(settings,op_id,qa.app_resolver(request.app),decision=decision,expected_digest=body.digest,
                                 operator=auth.user.subject_id)
    except qa.ScopeError as exc:
        raise _scope_error(exc) from exc


class NaturalPluginGrant(BaseModel):
    model_config = ConfigDict(extra="forbid")
    revision: str = Field(pattern=r"^[a-f0-9]{64}$")
    enabled: bool


@router.put("/settings/tool-plugins/{plugin_id}/natural")
async def set_plugin_model_grant(plugin_id: str, body: NaturalPluginGrant, auth: OwnerWrite, settings: SettingsDep) -> dict:
    from ling.capabilities.tool_plugins import set_natural_grant
    try:
        revision=set_natural_grant(settings.data_dir,plugin_id,expected_revision=body.revision,enabled=body.enabled)
    except (PluginManifestError,OSError) as exc:
        raise LingError(ErrorCode.conflict,"清单已变化、不可写或插件未启用，请刷新后核对。",status_code=409) from exc
    return {"revision":revision,"enabled":body.enabled}
