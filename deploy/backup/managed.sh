# Sourced only when an installation record exists. This file ships with the
# scripts so cron, the old CLI and manual backups all select the same volumes.
ling_backup_select_installation() {
  local root directory data file python candidate
  root="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
  # Ordinary source installs also record their Compose project. Leave their
  # original backup routine independent of the optional maintenance toolkit.
  directory="$(python3 -IB - "$COMPOSE_ENV_FILE_USED" <<'PY'
import json, os, sys
from pathlib import Path
env = Path(sys.argv[1]).resolve()
path = env.parent / ".ling-runtime.json"
if os.path.lexists(path):
    if not path.is_file() or path.is_symlink():
        sys.exit("无法核实备份所属实例")
    data = json.loads(path.read_bytes())
    if data.get("env") != str(env):
        sys.exit("部署记录与备份的环境文件不一致")
    if data.get("maintainer") or data.get("restore"):
        print(env.parent)
PY
)" || return 2
  [ -n "$directory" ] || return 0
  python=""
  for candidate in "${LING_PYTHON:-}" "$root/.venv/bin/python" python3.13 python3.12 python3.11 python3; do
    if [ -n "$candidate" ] && "$candidate" -I -B -c 'import sys;sys.exit(sys.version_info < (3, 11))' 2>/dev/null; then
      python="$candidate"
      break
    fi
  done
  if [ -z "$python" ]; then
    echo "读取安装记录需要 Python 3.11 或更新版本，请用 LING_PYTHON 指定解释器" >&2
    return 2
  fi
  # The descriptor stays open in this shell through the last read. Reject
  # overlapping upgrades before reading the file group or the backup volume.
  if [ ! -f "$directory/.ling-install.lock" ] || [ -L "$directory/.ling-install.lock" ]; then
    echo "无法核对安装锁，请先检查维护状态" >&2
    return 2
  fi
  if ! exec 9<>"$directory/.ling-install.lock"; then return 2; fi
  data="$("$python" -IB - "$root" "$COMPOSE_ENV_FILE_USED" "$COMPOSE_PROJECT" <<'PY'
import fcntl
import sys
from pathlib import Path
sys.path[:0] = [sys.argv[1], sys.argv[1]+"/src"]
from deploy.maintenance.installation import read_runtime
from deploy.maintenance.journal import Journal
from ling.updates import protocol

env = Path(sys.argv[2]).resolve()
project = sys.argv[3] or (protocol.read_json_file(env.parent / ".ling-runtime.json") or {}).get("project")
try:
    fcntl.flock(9, fcntl.LOCK_EX | fcntl.LOCK_NB)
except BlockingIOError:
    sys.exit("已有安装或维护任务，请稍后运行备份或演练")
try:
    record = read_runtime(env, project)
    Journal(env).require_idle()
except ValueError as error:
    sys.exit(str(error))
if not record or any("\n" in value for value in [project, *record["files"]]) or not all(Path(p).is_file() for p in record["files"]):
    sys.exit("无法核对原实例的配置文件组")
print(project)
print("app" if record["layout"] == "combined" else "api")
print(record.get("app_image", ""))
print(*record["files"], sep="\n")
PY
)" || return 2
  [ -n "$data" ] || return 0
  {
    IFS= read -r COMPOSE_PROJECT
    IFS= read -r BACKUP_APP_SERVICE
    IFS= read -r LING_BACKUP_APP_IMAGE
    unset LING_APP_IMAGE
    IFS= read -r COMPOSE_FILE
    COMPOSE_ARGS=(-p "$COMPOSE_PROJECT" -f "$COMPOSE_FILE")
    COMPOSE_OVERRIDE=""
    while IFS= read -r file; do
      COMPOSE_ARGS+=(-f "$file")
      COMPOSE_EXTRA_LABEL="${COMPOSE_EXTRA_LABEL:-} + $file"
    done
    COMPOSE_ARGS+=(--env-file "$COMPOSE_ENV_FILE_USED")
  } <<<"$data"
}
ling_backup_select_installation || exit 2
