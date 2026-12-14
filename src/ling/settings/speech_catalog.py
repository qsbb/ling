"""发言用途与稳定连接身份的交集。可分配不保证在线，也不授予发送权。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from sqlalchemy.ext.asyncio import AsyncSession

from ling.infra.models import DEFAULT_INSTANCE_ID, ConnectorInstance
from ling.ports.model_routing import SpeechRegistration, speech_registrations
from ling.settings.connector_fields import SOURCE_DEFAULT
from ling.settings.connector_instances import ConnectorInstanceService
from ling.settings.connector_overrides import resolve_field_values


@dataclass(frozen=True)
class Destination:
    label: str
    state: Literal["unconnected", "available", "disabled", "deleted"] = "available"
    reason: str = ""

    @property
    def available(self) -> bool:
        return self.state == "available"


async def _destination(
    session: AsyncSession, entry: SpeechRegistration, row: ConnectorInstance | None,
) -> Destination:
    name = entry.label
    if row is not None:
        feature = (row.custom_config or {}).get("feature")
        if isinstance(feature, str):
            name = entry.feature_labels.get(feature, name)
        if row.display_name != DEFAULT_INSTANCE_ID:
            name += f" · {row.display_name}"
        if row.deleted_at is not None:
            return Destination(name, "deleted", "已删除，请从分组中移除")
        if not row.enabled:
            return Destination(name, "disabled", "连接已停用")
    if entry.pending:
        return Destination(name, "unconnected", entry.pending)
    if entry.required or entry.switch or (entry.default_evidence and not row):
        cfg = await resolve_field_values(
            session, scope=entry.scope, instance_id=row.instance_id if row else DEFAULT_INSTANCE_ID,
        )
        if not all(cfg.fields[k].configured for k in entry.required):
            return Destination(name, "unconnected", "未接入，账号凭据不完整")
        if not row and entry.default_evidence and not any(
            cfg.fields[k].source != SOURCE_DEFAULT and cfg.fields[k].configured for k in entry.default_evidence
        ):
            return Destination(name, "unconnected", "尚未接入账号")
        if entry.switch and not cfg.flag(entry.switch):
            return Destination(name, "disabled", "渠道已停用")
    return Destination(name)


async def speech_catalog(session: AsyncSession) -> dict[str, Destination]:
    service = ConnectorInstanceService(session)
    catalog: dict[str, Destination] = {}
    for entry in speech_registrations().values():
        if not entry.instances:
            catalog[entry.key()] = await _destination(session, entry, None)
            continue
        rows = await service.list_instances(scope=entry.scope, include_deleted=True)
        # 升级前只用环境配置的默认实例可能还没有目录行。读取时不补写。
        if (entry.required or entry.default_evidence) and not any(
            row.instance_id == DEFAULT_INSTANCE_ID for row in rows
        ):
            catalog[entry.key()] = await _destination(session, entry, None)
        for row in rows:
            catalog[entry.key(row.instance_id)] = await _destination(session, entry, row)
    return catalog
