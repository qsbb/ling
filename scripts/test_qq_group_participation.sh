#!/usr/bin/env bash
# Offline QQ acceptance. The HTTP entrypoints are exercised with protocol substitutes.
set -euo pipefail

root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$root"
python="${LING_QQ_ACCEPTANCE_PYTHON:-$root/.venv/bin/python}"
db="${LING_TEST_DATABASE_URL:-postgresql+asyncpg://ling@127.0.0.1:55432/ling_test}"
if [[ "$python" != /* ]]; then
  python="$(command -v "$python")"
fi
if [[ -e .env ]]; then
  echo "Use an isolated checkout without .env (the suite must not load live settings)." >&2
  exit 2
fi
"$python" - "$db" <<'PY'
import sys

from sqlalchemy.engine import make_url

try:
    db = make_url(sys.argv[1])
except Exception:
    raise SystemExit("Invalid test database URL") from None
if (
    db.drivername != "postgresql+asyncpg"
    or db.database != "ling_test"
    or db.host not in {"127.0.0.1", "localhost", "::1"}
    or db.query
):
    raise SystemExit("Use a loopback postgresql+asyncpg URL for ling_test without query overrides")
PY

# Follow repository convention when a shared lock is present; otherwise serialize independent
# Cloud runs too. Never remove a lock acquired by a different run.
if [[ -r /tmp/ling_test_lock.sh ]]; then
  source /tmp/ling_test_lock.sh
  acquire_test_lock
  trap release_test_lock EXIT
else
  lock_dir=/tmp/ling-qq-group-acceptance.lock
  if ! mkdir "$lock_dir"; then
    echo "QQ acceptance lock unavailable; retry after the other run exits." >&2
    exit 2
  fi
  trap 'rmdir "$lock_dir"' EXIT
fi
test_home="$(mktemp -d -t ling-qq-acceptance.XXXXXX)"
cleanup() {
  rm -rf -- "$test_home"
  if [[ -n "${lock_dir:-}" ]]; then
    rmdir "$lock_dir"
  else
    release_test_lock
  fi
}
trap cleanup EXIT

# Do not inherit connector, model, proxy or production settings from the caller.
env -i PATH="$PATH" HOME="$test_home" PYTHONUTF8=1   LING_TEST_DATABASE_URL="$db" LING_DATABASE_URL="$db"   "$python" -m pytest -q -ra -m 'not w1_qq and not w2_module'   tests/acceptance/test_qq_group_participation.py   tests/integration/test_onebot_loop.py::test_qq_group_plain_message_defers_attention   tests/integration/test_onebot_loop.py::test_qq_group_mention_still_decides_immediately   tests/integration/test_onebot_loop.py::test_qq_group_urgent_still_decides_immediately   tests/integration/test_onebot_loop.py::test_duplicate_event_processed_once   tests/integration/test_onebot_loop.py::test_group_reply_tracks_quoted_speaker_and_stays_in_its_window   tests/integration/test_attention_polling.py::test_failure_does_not_mark_seen   tests/integration/test_attention_reply_delivery.py::test_replied_decision_really_delivers   tests/integration/test_attention_reply_delivery.py::test_delivery_failure_is_not_marked_replied   tests/integration/test_attention_reply_delivery.py::test_default_config_only_counts_reply_without_delivery   tests/integration/test_attention_tickets.py::test_back_to_back_private_messages_get_one_reply   tests/integration/test_attention_tickets.py::test_busy_waits_for_a_glance_then_replies_with_the_situation   tests/integration/test_attention_tickets.py::test_asleep_postpones_until_awake_without_dropping_the_message   tests/integration/test_attention_tickets.py::test_retracted_message_in_a_burst_is_left_out   tests/integration/test_onebot_negative.py::test_private_content_not_in_group_context   tests/integration/test_onebot_deferred_reply.py::test_onebot_deferred_reply_rechecks_current_input_and_real_receipt   tests/integration/test_qqbot_loop.py::test_private_message_gets_a_passive_reply   tests/integration/test_qqbot_loop.py::test_group_reply_uses_group_endpoint   tests/integration/test_qqbot_loop.py::test_channel_event_type_is_explicitly_unsupported   tests/unit/test_qq_phase3_group_culture.py::test_normal_ingress_plans_ignore_reaction_watch_and_reply
