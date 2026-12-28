#!/usr/bin/env bash
# 恢复演练：把备份恢复到**隔离数据库**，验证可用性、墓碑一致性与媒体覆盖。
# 用法：deploy/backup/restore_drill.sh [--into-empty-db] DUMP_FILE TARGET_URL
# 直连加 --into-empty-db 时，只向已建的空演练库恢复，不创建或删除数据库。
#
# 绝不覆盖生产库：TARGET_URL 的库名必须以 _drill 结尾。
#
# 本脚本只读备份目录，不碰生产库、不做真实恢复上线；它回答三个问题：
#   1) 这份 dump 能不能恢复（关键表数据在不在）；
#   2) 墓碑与备份时记录**是否一致**（少了墓碑 = 已撤回记忆会复活）；
#   3) 上传原件和仍可用的生成媒体是否都在归档里，生成内容与登记摘要是否一致
#      （不备媒体字节的备份，恢复后引用全部悬空——库看起来完好，图全没了）。
set -euo pipefail

INTO_EMPTY=0
if [[ "${1:-}" == --into-empty-db ]]; then
  INTO_EMPTY=1
  shift
fi
DUMP="${1:?用法: $0 [--into-empty-db] DUMP_FILE [TARGET_URL]}"
TARGET="${2:-}"

# compose 模式：宿主机连不到库（数据库只在 compose 内网），
# 恢复演练要进容器做。TARGET_URL 传库名即可（如 ling_drill）。
#
# **文件组必须与 backup.sh / 安装器 / 运行时完全一致**（主文件 + 可选 override +
# 同一个 --env-file），否则演练命中的可能是另一套拓扑，结论不成立：
#   - LING_COMPOSE_FILE     主 Compose 文件（默认 deploy/compose.yaml）；
#   - LING_COMPOSE_OVERRIDE 可选 override，按"主文件在前、override 在后"拼第二个 -f；
#     非空但文件不存在时 exit 2（配置错误），绝不静默退化成只读主文件；
#   - LING_COMPOSE_ENV_FILE `--env-file`；不设时取**主文件同目录的 .env**，且只在
#     它确实存在时才传（只给 LING_COMPOSE_FILE 的旧调用因此逐字节不变）。
VIA_COMPOSE="${LING_BACKUP_VIA_COMPOSE:-0}"
COMPOSE_FILE="${LING_COMPOSE_FILE:-deploy/compose.yaml}"
COMPOSE_PROJECT="${LING_COMPOSE_PROJECT:-}"
COMPOSE_OVERRIDE="${LING_COMPOSE_OVERRIDE:-}"
COMPOSE_ENV_FILE="${LING_COMPOSE_ENV_FILE:-}"
COMPOSE_ENV_FILE_IS_DEFAULT=0
if [[ -z "$COMPOSE_ENV_FILE" ]]; then
  COMPOSE_ENV_FILE_IS_DEFAULT=1
  case "$COMPOSE_FILE" in
    */*) COMPOSE_ENV_FILE="${COMPOSE_FILE%/*}/.env" ;;
    *) COMPOSE_ENV_FILE=".env" ;;
  esac
fi
COMPOSE_ENV_FILE_USED=""
if [[ "$COMPOSE_ENV_FILE_IS_DEFAULT" == "0" || -f "$COMPOSE_ENV_FILE" ]]; then
  COMPOSE_ENV_FILE_USED="$COMPOSE_ENV_FILE"
fi
# `+=` 而不是 `X=("${X[@]}" …)`：bash 3.2 的 `set -u` 下空数组展开会报
# unbound variable（macOS 默认 bash 就是 3.2）。
COMPOSE_ARGS=()
if [[ -n "$COMPOSE_PROJECT" ]]; then
  COMPOSE_ARGS+=(-p "$COMPOSE_PROJECT")
fi
# 顺序固定：-p → 主文件 -f → override -f → --env-file（与 backup.sh 一致）。
COMPOSE_ARGS+=(-f "$COMPOSE_FILE")
if [[ -n "$COMPOSE_OVERRIDE" ]]; then
  COMPOSE_ARGS+=(-f "$COMPOSE_OVERRIDE")
fi
if [[ -n "$COMPOSE_ENV_FILE_USED" ]]; then
  COMPOSE_ARGS+=(--env-file "$COMPOSE_ENV_FILE_USED")
fi
BACKUP_APP_SERVICE=api
COMPOSE_EXTRA_LABEL=""
if [ "$VIA_COMPOSE" = 1 ] && [ -n "$COMPOSE_ENV_FILE_USED" ] &&
   { [ -f "$(dirname "$COMPOSE_ENV_FILE_USED")/.ling-runtime.json" ] || [ -L "$COMPOSE_ENV_FILE_USED" ]; }; then
  . "$(dirname "${BASH_SOURCE[0]}")/managed.sh"
fi

STAMP="$(basename "$DUMP" | sed -E 's/^ling-(.*)\.dump$/\1/')"
DIR="$(dirname "$DUMP")"
MANIFEST="$DIR/manifest-$STAMP.txt"
TOMB_FILE="$DIR/tombstones-$STAMP.txt"

# ---- 小工具 -------------------------------------------------------------
# 与 backup.sh 使用相同的 SHA-256 工具。
SHA256_TOOL=""
if command -v sha256sum >/dev/null 2>&1; then
  SHA256_TOOL=sha256sum
elif command -v shasum >/dev/null 2>&1; then
  SHA256_TOOL=shasum
elif command -v openssl >/dev/null 2>&1; then
  SHA256_TOOL=openssl
fi

sha256_of() {
  case "$SHA256_TOOL" in
    sha256sum) sha256sum "$1" | awk '{print $1}' ;;
    shasum) shasum -a 256 "$1" | awk '{print $1}' ;;
    *) openssl dgst -sha256 "$1" | awk '{print $NF}' ;;
  esac
}

# 从 manifest 里取 k=v 的值；键不存在时打印空串（旧版 manifest 没有新字段）。
manifest_value() {
  local file line key
  file="$1"
  key="$2"
  [[ -f "$file" ]] || return 0
  while IFS= read -r line || [[ -n "$line" ]]; do
    case "$line" in
      "$key="*) printf '%s\n' "${line#*=}"; return 0 ;;
    esac
  done <"$file"
  return 0
}

verify_hash() {
  local path="$1" key="$2" expected actual
  expected="$(manifest_value "$MANIFEST" "$key")"
  if [[ ! -f "$path" ]]; then
    echo "[drill] 失败：${key} 对应的文件不存在（${path}）" >&2
    exit 1
  fi
  if [[ -z "$SHA256_TOOL" || ! "$expected" =~ ^[0-9a-f]{64}$ ]]; then
    echo "[drill] 失败：无法核验 ${key}，请检查清单和 SHA-256 工具" >&2
    exit 1
  fi
  actual="$(sha256_of "$path")"
  if [[ "$actual" != "$expected" ]]; then
    echo "[drill] 失败：$key 与文件内容不符（$(basename "$path")）" >&2
    exit 1
  fi
  echo "  [drill] $key 一致（$(basename "$path")）"
}

# 先查产物再动演练库，避免损坏的归档仍被导入。
check_archive() {
  local media_state
  if [[ ! -f "$MANIFEST" ]]; then
    echo "[drill] 失败：找不到备份清单 $MANIFEST" >&2
    exit 1
  fi
  if ! awk -F= 'NF < 2 || seen[$1]++ {exit 1}' "$MANIFEST"; then
    echo "[drill] 失败：清单有缺损或重复字段" >&2
    exit 1
  fi
  if [[ "$(manifest_value "$MANIFEST" tombstones_state)" != ok ]]; then
    echo "[drill] 失败：tombstones_state=FAILED、缺失或未知，不能用于恢复" >&2
    exit 1
  fi
  if [[ "$(manifest_value "$MANIFEST" dump)" != "ling-$STAMP.dump" ||
        "$(manifest_value "$MANIFEST" tombstones)" != "tombstones-$STAMP.txt" ]]; then
    echo "[drill] 失败：dump 或墓碑文件名与清单不一致" >&2
    exit 1
  fi
  echo "[drill] 校验产物哈希"
  verify_hash "$DUMP" dump_sha256
  verify_hash "$TOMB_FILE" tombstones_sha256
  MEDIA_NAME="$(manifest_value "$MANIFEST" media)"
  media_state="$(manifest_value "$MANIFEST" media_state)"
  KEYS_ROOT="$(manifest_value "$MANIFEST" keys_root)"
  KEYS_ENV="$(manifest_value "$MANIFEST" keys_env_set)"
  if ! grep -Eq '^(keys_|media[=_])' "$MANIFEST"; then
    return 0  # 早期仅备份数据库的清单，稍后提示人工核对。
  fi
  if [[ "$MEDIA_NAME" == "media-$STAMP.tar" && "$media_state" == present ]]; then
    verify_hash "$DIR/$MEDIA_NAME" media_sha256
  elif [[ "$MEDIA_NAME" != absent || "$media_state" != absent ]]; then
    echo "[drill] 失败：media_state=${media_state}，媒体归档不完整或清单不一致" >&2
    exit 1
  fi
  if [[ "$KEYS_ROOT" == present && "$(manifest_value "$MANIFEST" keys_root_file)" == keys/root.key ]]; then
    # 密钥可能单独保管，或目录中的同名文件已被后续备份替换。
    verify_hash "${LING_DRILL_ROOT_KEY_FILE:-$DIR/keys/root.key}" keys_root_sha256
  elif [[ "$KEYS_ROOT" != absent ]]; then
    echo "[drill] 失败：根密钥归档记录不完整" >&2
    exit 1
  fi
  if [[ "$KEYS_ENV" == true ]]; then
    echo "[drill] 需单独核对备份时生效的 LING_ROOT_KEY，文件哈希无法证明环境密钥可用"
  elif [[ "$KEYS_ENV" != false ]]; then
    echo "[drill] 失败：keys_env_set 缺失或未知" >&2
    exit 1
  fi
}

# ---- 重建隔离库并恢复 ---------------------------------------------------
if [ "$VIA_COMPOSE" = "1" ]; then
  if [[ "$INTO_EMPTY" == 1 ]]; then
    echo "[drill] --into-empty-db 只支持直连 PostgreSQL" >&2
    exit 2
  fi
  # 显式给的文件组路径必须存在：exit 2（配置错误），与"目标库名不是 _drill"同码。
  # 演练的价值在于"用与生产**同一组** -f/env 验证"，静默少一个 -f 会让结论失真。
  if [[ -n "$COMPOSE_OVERRIDE" && ! -f "$COMPOSE_OVERRIDE" ]]; then
    echo "[drill] 拒绝执行：LING_COMPOSE_OVERRIDE 指向的不是一个存在的文件（${COMPOSE_OVERRIDE}）" >&2
    exit 2
  fi
  if [[ "$COMPOSE_ENV_FILE_IS_DEFAULT" == "0" && ! -f "$COMPOSE_ENV_FILE" ]]; then
    echo "[drill] 拒绝执行：LING_COMPOSE_ENV_FILE 指向的不是一个存在的文件（${COMPOSE_ENV_FILE}）" >&2
    exit 2
  fi
  echo "[drill] compose 文件组：${COMPOSE_FILE}${COMPOSE_OVERRIDE:+ + ${COMPOSE_OVERRIDE}}${COMPOSE_EXTRA_LABEL}" \
    "（项目名 ${COMPOSE_PROJECT:-（空，按目录名推导）}，env 文件 ${COMPOSE_ENV_FILE_USED:-（无）}）"
  DRILL_DB="${TARGET:-ling_drill}"
  PG_USER="${LING_DB_USER:-ling}"
  if [[ "$DRILL_DB" != *_drill ]]; then
    echo "拒绝执行：目标库名必须以 _drill 结尾（当前 ${DRILL_DB}）" >&2
    exit 2
  fi
  check_archive
  echo "[drill] 重建隔离库 ${DRILL_DB}（容器 db）"
  docker compose "${COMPOSE_ARGS[@]}" exec -T db \
    psql -U "$PG_USER" -d postgres -c "DROP DATABASE IF EXISTS $DRILL_DB" >/dev/null 2>&1 || true
  docker compose "${COMPOSE_ARGS[@]}" exec -T db \
    psql -U "$PG_USER" -d postgres -c "CREATE DATABASE $DRILL_DB" >/dev/null
  echo "[drill] 恢复 dump"
  if [[ "${LING_DRILL_PARALLEL:-}" == 2 ]]; then
    # pg_restore 并行模式需要可寻址的文件。副本只留在断网的临时演练容器。
    docker compose "${COMPOSE_ARGS[@]}" exec -T db sh -ec '
      umask 077
      archive=$(mktemp)
      trap '\''rm -f "$archive"'\'' EXIT
      cat > "$archive"
      pg_restore --exit-on-error --jobs=2 --no-owner --no-privileges -U "$1" -d "$2" "$archive"
    ' drill "$PG_USER" "$DRILL_DB" < "$DUMP"
  else
    docker compose "${COMPOSE_ARGS[@]}" exec -T db \
      pg_restore --exit-on-error --no-owner --no-privileges -U "$PG_USER" -d "$DRILL_DB" < "$DUMP"
  fi
else
  PG_URL="${TARGET/postgresql+asyncpg:\/\//postgresql://}"
  PG_URL="${PG_URL/postgresql+psycopg:\/\//postgresql://}"
  if [[ ! "$PG_URL" =~ ^postgresql://[^/?#]+/[a-z_][a-z0-9_]*_drill$ ]]; then
    echo "拒绝执行：请提供 PostgreSQL 直连地址，目标库名必须以 _drill 结尾" >&2
    exit 2
  fi
  check_archive
  if [[ "$INTO_EMPTY" == 1 ]]; then
    # 只连指定目标。已有业务表、视图、函数或自建 schema 时不能当作空库。
    empty_db="$(psql -X "$PG_URL" -tAc "
      SELECT current_database()
      WHERE NOT EXISTS (SELECT FROM pg_namespace WHERE nspname !~ '^pg_'
                        AND nspname NOT IN ('public', 'information_schema'))
        AND NOT EXISTS (SELECT FROM pg_class WHERE relnamespace = 'public'::regnamespace)
        AND NOT EXISTS (SELECT FROM pg_proc WHERE pronamespace = 'public'::regnamespace)
        AND NOT EXISTS (SELECT FROM pg_type WHERE typnamespace = 'public'::regnamespace)")"
    if [[ "$empty_db" != "${PG_URL##*/}" ]]; then
      echo "[drill] 失败：目标必须是指定的演练空库" >&2
      exit 1
    fi
    echo "[drill] 恢复到已建空库"
    pg_restore --single-transaction --no-owner --no-privileges --dbname "$PG_URL" "$DUMP"
  else
    echo "[drill] 重建隔离库"
    psql -X "${PG_URL%/*}/postgres" -c "DROP DATABASE IF EXISTS ${PG_URL##*/}" >/dev/null 2>&1 || true
    psql -X "${PG_URL%/*}/postgres" -c "CREATE DATABASE ${PG_URL##*/}" >/dev/null
    echo "[drill] 恢复"
    pg_restore --no-owner --no-privileges --dbname "$PG_URL" "$DUMP"
  fi
fi

# 隔离库查询入口：两种模式共用后面的校验逻辑，只有“怎么连库”不同。
drill_sql() {
  if [ "$VIA_COMPOSE" = "1" ]; then
    docker compose "${COMPOSE_ARGS[@]}" exec -T db \
      psql -U "$PG_USER" -d "$DRILL_DB" -tAc "$1"
  else
    psql -X "$PG_URL" -tAc "$1"
  fi
}

echo "[drill] 校验关键表"
for table in users subjects windows turns messages memories actor_states actor_events activities \
  memory_source_forget_markers memory_import_forget_markers memory_purge_tombstones \
  memory_gist_decisions operations delivery_receipts idempotency_keys outbox_events provider_credentials; do
  if ! count="$(drill_sql "SELECT count(*) FROM $table")" || [[ ! "$count" =~ ^[0-9]+$ ]]; then
    echo "[drill] 失败：无法核对关键表 $table" >&2
    exit 1
  fi
  if [[ "$table" == provider_credentials && "$count" != 0 && "$KEYS_ROOT" == absent && "$KEYS_ENV" != true ]]; then
    echo "[drill] 失败：有 provider_credentials 但没有归档根密钥或环境密钥记录" >&2
    exit 1
  fi
  echo "  $table = $count"
done

# compose 只写 id。直连 psql -tA 默认用竖线分隔 id 和可空的撤回时间。
# 同时接受早期逗号格式。保留重复项，避免错误清单被去重后通过。
echo "[drill] 校验墓碑仍在"
EXPECTED="$(awk -F'[|,]' '{print $1}' "$TOMB_FILE" | sed '/^[[:space:]]*$/d' | sort)"
RESTORED="$(drill_sql "SELECT id FROM memories WHERE retracted = true ORDER BY id" | sed '/^[[:space:]]*$/d' | sort)"
echo "  备份记录 $(printf '%s' "$EXPECTED" | grep -c . || true) 条，恢复后 $(printf '%s' "$RESTORED" | grep -c . || true) 条"

if [[ "$EXPECTED" != "$RESTORED" ]]; then
  echo "[drill] 失败：墓碑不一致——恢复后的库与备份时记录不符" >&2
  echo "  多出来的墓碑可能是备份后新增的撤回（正常，请核对）" >&2
  echo "  **少了的墓碑是危险的**：那些已撤回的记忆会复活" >&2
  exit 1
fi

# ---- 媒体覆盖 -----------------------------------------------------------
if [[ -z "$MEDIA_NAME" ]]; then
  echo "[drill] 旧清单没有媒体记录。请人工核对 /data/media 和 /data/generated_media 的原件。"
  exit 0
fi

REFS_FILE="$(mktemp "${TMPDIR:-/tmp}/ling-drill-refs.XXXXXX")"
trap 'rm -f "$REFS_FILE"' EXIT
# 不导出外部 URL。生成媒体可通过旧 digest 或尚未过期的独立授权读取，
# 只有两条路径都已失效时，清理任务才可以删掉内容。
if ! drill_sql "
  SELECT DISTINCT media_ref FROM media_evidence WHERE media_ref LIKE 'file:%'
  UNION ALL
  SELECT 'generated:' || a.digest || ':' || a.relative_path FROM media_assets a
  WHERE a.ready_at IS NOT NULL AND (
    (a.deleted_at IS NULL AND (a.expires_at IS NULL OR a.expires_at > now()))
    OR EXISTS (SELECT FROM media_asset_grants g WHERE g.blob_digest = a.digest
               AND g.deleted_at IS NULL AND (g.expires_at IS NULL OR g.expires_at > now()))
  )" > "$REFS_FILE"; then
  echo "[drill] 失败：无法核对 media_evidence、media_assets 或 media_asset_grants" >&2
  exit 1
fi

if [[ "$MEDIA_NAME" == absent ]]; then
  if [[ -s "$REFS_FILE" ]]; then
    echo "[drill] 失败：media=absent，但恢复后的库仍引用本地媒体" >&2
    exit 1
  fi
  echo "  [drill] media=absent，且库里没有本地引用"
else
  echo "[drill] 校验媒体覆盖（${MEDIA_NAME}）"
  # 一次流式扫描，不解包。只列名字无法识别空文件、软链接或同名损坏的生成内容。
  python3 -I - "$REFS_FILE" "$DIR/$MEDIA_NAME" <<'PY'
import hashlib
import sys
import tarfile

originals = set()
assets = {}
with open(sys.argv[1], encoding="utf-8") as refs:
    for line in refs:
        ref = line.rstrip("\n")
        if ref.startswith("file:") and "/media/" in ref:
            originals.add("media/" + ref.rsplit("/media/", 1)[1])
        elif ref.startswith("generated:"):
            _, digest, path = ref.split(":", 2)
            if path != f"generated_media/{digest[:2]}/{digest}":
                sys.exit("[drill] 失败：生成媒体路径与摘要不一致")
            assets[path] = digest
        else:
            sys.exit("[drill] 失败：无法识别本地媒体引用")

required = originals.union(assets)
found = set()
try:
    with tarfile.open(sys.argv[2], "r|*") as archive:
        for member in archive:
            name = member.name
            if name not in required:
                continue
            if name in found or not member.isfile() or not member.size:
                sys.exit(f"[drill] 失败：媒体原件重复、为空或不是普通文件（{name}）")
            if name in assets:
                digest = hashlib.sha256()
                with archive.extractfile(member) as stream:
                    for block in iter(lambda: stream.read(1024 * 1024), b""):
                        digest.update(block)
                if digest.hexdigest() != assets[name]:
                    sys.exit(f"[drill] 失败：生成媒体内容与登记摘要不一致（{name}）")
            found.add(name)
except (OSError, tarfile.TarError) as exc:
    sys.exit(f"[drill] 失败：媒体归档损坏（{exc}）")
missing = required - found
print(f"  media_ref 可核对 {len(originals)} 条，归档中缺 {len(originals - found)} 条，生成媒体 {len(assets)} 条")
if missing:
    for name in sorted(missing)[:5]:
        print(f"  [drill] 缺失：{name}", file=sys.stderr)
    sys.exit(f"[drill] 失败：恢复后有 {len(missing)} 个媒体引用悬空")
PY
fi

if [ "$VIA_COMPOSE" = "1" ]; then
  echo "[drill] 完成（隔离库 $DRILL_DB 未触碰生产库，墓碑一致）"
else
  echo "[drill] 完成：数据库已恢复到隔离库，墓碑一致。"
fi
