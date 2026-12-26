"""Join the private turn coordinator to one output on a bound call."""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable, Mapping

from sqlalchemy.ext.asyncio import AsyncSession

from ling.api.errors import forbidden
from ling.application.chat_input import AcceptedTurn, WebInput, receive_input
from ling.domains.conversation.service import ConversationService
from ling.infra.db import session_scope
from ling.infra.voice_calls import VoiceCall
from ling.kernel.call_delivery import SpokenContext
from ling.kernel.pending_reply import pending_sources_current
from ling.kernel.turn_settlement import TurnSourceChanged
from ling.ports.voice_calls import Phrase
from ling.voice_calls import evidence
from ling.voice_calls.access import config_for
from ling.voice_calls.decisions import SCENE
from ling.voice_calls.media import Media
from ling.voice_calls.playback import Output
from ling.voice_calls.tickets import revalidate

# Keep punctuation, closing quotes and white space on their original side of the boundary.
_SENTENCE = re.compile(r"""(?:[。！？!?；;]+|(?<!\d)\.(?=\s|$)|……+|\n+)[”’」』）"']*\s*""")


def phrasing(phrase: Phrase) -> list[Phrase]:
    """Do not infer word timing. Split only where the text itself gives a natural pause."""
    if not phrase.text.strip():
        return []
    ends = [match.end() for match in _SENTENCE.finditer(phrase.text)]
    if not ends or ends[-1] < len(phrase.text):
        ends.append(len(phrase.text))
    result: list[Phrase] = []
    start = 0
    for end in ends:
        text = phrase.text[start:end]
        if not text.strip():
            continue
        result.append(
            Phrase(
                text,
                phrase.instruction,
                phrase.effect if not result else "",
                phrase.action if not result else "",
            )
        )
        start = end
    return result


class CallReply:
    """Sole bridge for this input. Only a committed user turn may register a cancel handler."""

    def __init__(
        self, media: Media, output: Output, source: str, hint: str, gestures: Mapping[str, str]
    ) -> None:
        self.media = media
        self.output = output
        self.source = source
        self.reconsider_after: int | None = None
        self.scene = (
            SCENE
            + ("\n对方此刻用键盘输入。" if source == "text" else "\n你听到的是对方说话的转写。")
            + hint
        )
        self.gestures: Mapping[str, str] = gestures
        self.floor_id = f"{media.call.id}:{output.id}"
        self._stopped: Callable[[], bool] = lambda: False

    async def verify(self, session: AsyncSession) -> None:
        row = await session.get(VoiceCall, self.media.call.id, populate_existing=True)
        if not row or self.media.closing.is_set() or self.media.current is not self.output:
            raise forbidden("通话已结束")
        await revalidate(session, self.media.ws, row)

    async def attach(self, session: AsyncSession, turn_id: str, attempt: int) -> None:
        await evidence.attach_turn(
            session, self.media.call.id, self.output, self.source, turn_id, attempt
        )

    def generating(self, stop: Callable[[], None], stopped: Callable[[], bool]) -> None:
        self._stopped = stopped
        if not self.output.active:
            stop()
        else:
            self.output.abort_inference = stop
            self.media.prepare_synthesis()

    async def play(
        self,
        phrase: Phrase,
        *,
        guard: Callable[[], Awaitable[None]],
        allowed: bool,
        context: SpokenContext,
    ) -> str:
        out = self.output
        out.abort_inference = None
        if not allowed or self._stopped():
            if out.state is None:
                out.seal("interrupted" if self._stopped() else "failed")
            return out.text

        async def visible() -> None:
            if self._stopped() or self.media.current is not out or self.media.closing.is_set():
                raise TurnSourceChanged
            await guard()

        out.context = context
        out.verify_attempt = visible
        try:
            if out.active and phrase.action and not phrase.text:
                await self.media.check(out)
                await self.media.cue(out, phrase.action, 0, silent=True)
            result = await self.media.render(out, phrasing(phrase))
            return result.text
        finally:
            out.verify_attempt = None

    async def settle(self, session: AsyncSession, message_id: str | None) -> None:
        if self.output.state is None:
            self.output.seal("silent")
        context = self.output.context
        if message_id and context and context.context_sources:
            target = self.media.target
            assert target.window_id
            if not await pending_sources_current(
                session,
                target.window_id,
                message_id,
                target.subject_id,
                context.context_sources,
                None,
            ):
                raise TurnSourceChanged
        await evidence.settle(session, self.media.call.id, self.output, message_id=message_id)

    async def receive(self, text: str) -> AcceptedTurn:
        media = self.media
        settings = media.state.settings
        target = media.target
        assert target.window_id and self.output.input_id
        source = WebInput(
            target.subject_id,
            target.owner,
            f"call:{media.call.id}:{self.output.input_id}",
            text,
            voice_call=True,
            verify_device=self.verify,
            live_reply=self,
        )
        runtime = media.state.chat_runtime(settings, media.state.router)
        async with session_scope() as db:
            conversation = ConversationService(
                db, actor_id=settings.actor_id, persona_id=target.persona_id
            )
            return await receive_input(
                runtime,
                window_id=target.window_id,
                source=source,
                conversation=conversation,
                config=config_for(db, media.ws),
            )
