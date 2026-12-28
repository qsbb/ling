"""Register every table on the shared SQLAlchemy metadata before schema operations."""


def import_all_models() -> None:
    from ling.infra import (  # noqa: F401
        asr_jobs,
        chat_disclosure,
        computer_use,
        conversation_policy_audit,
        group_jargon,
        media_assets,
        media_playback,
        models,
        motives,
        private_practice,
        proactive_quota,
        qq_references,
        role_inheritance,
        solitude,
        sticker_candidates,
        video_library,
        voice_calls,
        work_trial,
        worldbook_scope,
    )
