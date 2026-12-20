"""Background image retrieval may wait on a remote platform and a vision model."""
from __future__ import annotations

import httpx
import pytest
from sqlalchemy import update

from ling import worker
from ling.domains.media.service import MediaEvidenceService
from ling.infra.db import session_scope
from ling.infra.models import MediaEvidenceRow
from tests.integration import test_media_describe as media
from tests.integration.turn_transactions import observe_wait

pytestmark = pytest.mark.w0_web


@pytest.mark.parametrize("change", ["keep", "withdraw", "replace", "late-replace", "late-withdraw"])
async def test_image_queue_releases_connections_and_rechecks_source(logged_in, monkeypatch, change):
    await media._clean()
    try:
        await media._grant()
        window = (await logged_in.client.post("/v1/sessions", json={"title": "媒体取回"})).json()["session_id"]
        async with session_scope() as db:
            view = await MediaEvidenceService(db, actor_id=media.ACTOR).record(
                subject_id=media.SUBJECT, window_id=window, media_ref="https://gchat.qpic.cn/test.jpg",
            )

        async def replace_source():
            async with session_scope() as db:
                await db.execute(update(MediaEvidenceRow).where(MediaEvidenceRow.id == view.evidence_id)
                                 .values(media_ref="https://gchat.qpic.cn/changed.jpg"))

        fetches = []

        async def download(request):
            fetches.append(request.url.path)
            await capture("download-enter")
            data, mime = await media._fetch_ok("")
            if change == "withdraw":
                await media._grant(False)
            if change == "replace":
                await replace_source()
            await capture("download-return")
            return httpx.Response(200, content=data, headers={"content-type": mime})

        async def connector(row):
            assert row.id == window
            return media._onebot_download(download)

        class Router(media._StubRouter):
            async def stream(self, *args, **kwargs):
                await capture("vision-enter")
                async for item in super().stream(*args, **kwargs):
                    yield item
                if change == "late-replace":
                    await replace_source()
                if change == "late-withdraw":
                    await media._grant(False)
                await capture("vision-return")

        router = Router(text="照片中的柿子")
        monkeypatch.setattr(worker, "_connector_for_window", connector)
        monkeypatch.setattr(worker, "_MEMORY_ROUTER", router)
        monkeypatch.setattr(worker, "get_settings", lambda: logged_in.settings)
        async with observe_wait(logged_in) as capture:
            await worker.handle_media_describe({})
        if change == "keep":
            await worker.handle_media_describe({})
        assert fetches == ["/test.jpg"]
        assert len(router.seen) == (0 if change in {"withdraw", "replace"} else 1)
        async with session_scope() as db:
            current = await MediaEvidenceService(db, actor_id=media.ACTOR).get(view.evidence_id, window_id=window)
            assert current
            assert current.description == ("照片中的柿子" if change == "keep" else None)
            if "replace" in change:
                assert current.media_ref.endswith("/changed.jpg")
                assert current.describe_failed_at is None
    finally:
        await media._clean()
