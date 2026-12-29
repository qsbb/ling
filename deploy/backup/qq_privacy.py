"""Read only identifiers, restriction versions and cutoffs from a stopped deployment."""

# No platform configuration, verification codes, drafts, chat text or review payloads.
# Both operands of a restore are untrusted until the kernel checks their identities.
AVAILABLE = """
    to_regclass('group_transfers') IS NOT NULL
    AND to_regclass('private_continuity') IS NOT NULL
    AND to_regclass('archive_reviews') IS NOT NULL
    AND to_regclass('qq_account_claims') IS NOT NULL
    AND to_regclass('group_sources') IS NOT NULL
"""

READ = """
SELECT json_build_object(
    'accounts', COALESCE((
        SELECT json_object_agg(id, json_build_array(subject_id, updated_at))
        FROM actor_accounts WHERE revoked_at IS NULL AND proof IN ('proven','admin')
          AND private_route IS NOT NULL
    ), '{}'),
    'revoked', COALESCE((
        SELECT json_agg(id) FROM actor_accounts WHERE revoked_at IS NOT NULL
    ), '[]'),
    'claims', COALESCE((
        SELECT json_agg(id) FROM qq_account_claims WHERE status = 'confirmed' AND ended_at IS NULL
    ), '[]'),
    'grants', COALESCE((
        SELECT json_object_agg(id, json_build_array(subject_id, revision, valid_until))
        FROM consent_rules WHERE scope = 'memory.cross_device' AND granted
    ), '{}'),
    'modes', COALESCE((
        SELECT json_object_agg(subject_id, json_build_array(mode, revision)) FROM session_policies
    ), '{}'),
    'edges', COALESCE((
        SELECT json_object_agg(subject_id, json_build_object(
            'revision', revision,
            'directions', COALESCE((
                SELECT json_object_agg(k, CASE WHEN value->>'enabled'='true' THEN value->>'request' ELSE NULL END)
                FROM json_each(choices) AS entry(k, value)
            ), '{}')
        )) FROM private_continuity
    ), '{}'),
    'reviews', COALESCE((
        SELECT json_agg(id) FROM archive_reviews WHERE ended_at IS NULL
    ), '[]'),
    'groups', COALESCE((
        SELECT json_object_agg(g.id, json_build_object(
            'actor', g.actor_id, 'namespace', g.namespace, 'external_id', g.external_id,
            'paused', g.paused OR g.ended_at IS NOT NULL, 'primary', g.primary_window,
            'held', COALESCE(g.settings->'held_instances', '[]'::jsonb),
            'forgotten', COALESCE(g.settings->'forgotten', '{}'::jsonb),
            'request', g.settings->'handover'->>'request',
            'included', COALESCE((
                SELECT json_agg(s.id) FROM group_sources s
                WHERE s.group_id = g.id AND NOT s.excluded
            ), '[]')
        )) FROM group_identities g
    ), '{}'),
    'withdrawals', COALESCE((
        SELECT json_object_agg(m.id, json_build_array(m.window_id, m.retracted_at, m.recalled_at))
        FROM messages m JOIN windows w ON w.id = m.window_id
        WHERE w.channel IN ('onebot','qqbot') AND (m.retracted_at IS NOT NULL OR m.recalled_at IS NOT NULL)
    ), '{}'),
    'withdrawn_events', COALESCE((
        SELECT json_agg(json_build_array(scope, key)) FROM idempotency_keys
        WHERE scope LIKE 'connector:onebot:%:recall'
    ), '[]')
)
"""
