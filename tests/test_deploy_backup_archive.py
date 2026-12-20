"""``deploy/backup/backup.sh``（compose 模式）与 ``deploy/backup/restore_drill.sh``
的隔离回归测试。

回归的是 TASK29 判定的 Medium-1：**默认 compose 模式的备份只含 dump + 墓碑 +
manifest，既没有 ``app-data`` 卷里的 ``/data/root.key``，也没有 ``/data/media``
字节**。恢复到一个新卷后，DB 里的 provider 凭据全部解不开、``media_ref`` 全部悬空。

覆盖：

- compose 模式把 ``/data/root.key`` 与 ``/data/media`` 纳入备份，manifest 写
  ``keys_root=`` / ``media=`` 与各产物 ``sha256=``；未生成时**显式写 absent**；
- 失败路径必须非零退出，且不留半成品（``.part`` / 半截产物 / manifest）；
- **失败清理绝不能碰历史备份的 ``keys/root.key``**（cron 每天写同一个目录，这个
  文件没有日期戳，所以它同时就是前一天那份成功备份的密钥归档）；本次新建的才删，
  本次覆盖过的要把原字节放回去（compose 与直接模式各验一遍）；
- 日志里不能出现 DSN 口令或 root.key 内容（只允许哈希）；
- 恢复演练的媒体覆盖检查：``media_ref`` 指向的文件必须在媒体归档里；
  旧版备份（manifest 没有 ``media``）退化为人工核对提示。

不跑真实 Docker / Compose / pg_dump / pg_restore / psql：
``docker``、``cp``、``psql``、``pg_restore``、``pg_dump``、``tar`` 全部是**严格
fake**（未声明的 argv 直接以非零退出并留痕），备份目录用 ``tmp_path``。
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import os
import re
import subprocess
import sys
import tarfile
import time
from dataclasses import dataclass
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
BACKUP_SH = REPO_ROOT / "deploy" / "backup" / "backup.sh"
DRILL_SH = REPO_ROOT / "deploy" / "backup" / "restore_drill.sh"

# 日志里绝不允许出现的值（root.key 内容就是"口令级"秘密）。
ROOT_KEY_BODY = "cm9vdC1rZXktc2VjcmV0LWJvZHktZm9yLXRlc3Q="
DSN_PASSWORD = "S3cr3t-Db-Pa55w0rd"

# 严格 fake docker：只认 backup.sh 真正用到的 argv；其余一律非零退出。
_DOCKER_FAKE_TEMPLATE = r"""#!/usr/bin/env bash
# 严格 fake：未声明的 compose 子命令/服务直接失败（不允许"默认成功"）。
set -euo pipefail
printf 'docker %s\n' "$*" >> "${DOCKER_CALLS:?}"

fail() {
  echo "fake-docker: $*" >&2
  exit 90
}

# 容器内脚本：api 的 `docker compose exec` 与"api 已停时的一次性只读容器"
# **共用同一份语义**——真 backup.sh 也是这样：同一条 `sh -c` 脚本，只换取数通道。
# 退出码 3 = 文件/目录不存在，其它非零 = 真失败。
container_script() {
  local SCRIPT="$1"
    case "$SCRIPT" in
      *"/data/root.key"*)
        [[ "${ROOT_KEY_EXISTS:-0}" == "0" ]] || exit 3
        [[ "${ROOT_KEY_CAT_FAIL:-0}" == "0" ]] || exit 1
        # 与 backup.sh 里那条容器内命令**同一语义**：先对同一份字节算 sha256 写到
        # stderr（`sha256=<hex>`），再把字节写到 stdout —— 宿主因此能在**一次** exec
        # 里同时拿到"内容"与"容器侧真实哈希"两份证据。
        if [[ "${ROOT_KEY_NO_HASH_TOOL:-0}" == "1" ]]; then
          exit 6            # 容器里没有任何哈希工具（真脚本的 exit 6）
        fi
        KEY_HASH="$('__PYTHON__' -c 'import hashlib, sys
sys.stdout.write(hashlib.sha256(open(sys.argv[1], "rb").read()).hexdigest())' "${ROOT_KEY_PAYLOAD:?}")"
        # TTY 语义的两个开关（都模拟"pty 层"对流的加工，容器自己读到的还是原字节）：
        #   MERGED    ：stdout 与 stderr 被合并成一条流（真 pty 就是这样）
        #   POLLUTED  ：字节流被加料（前导 NUL + LF→CRLF）。注意这 2 字节的增量
        #               是桩里构造的**最坏形态**，不是真机契约：Docker 29.6.2 +
        #               Compose v5.3.1 上复现不出来（P3-REAL-REVERIFY.md §5）。
        #               桩要验的是"一旦被污染能否抓到"，不是"一定会多 2 字节"。
        MERGED=0
        if [[ "${FAKE_ROOT_KEY_MERGE_STREAMS:-0}" == "1" ]]; then MERGED=1; fi
        if [[ "$TTY_ALLOCATED" == "1" && "${FAKE_NO_T_MODE:-}" == "pty" ]]; then MERGED=1; fi
        POLLUTED=0
        if [[ "$TTY_ALLOCATED" == "1" ]]; then POLLUTED=1; fi
        if [[ "${FAKE_ROOT_KEY_TTY_POLLUTION:-0}" == "1" ]]; then POLLUTED=1; fi
        if [[ "$MERGED" == "1" ]]; then
          # 合并流：容器侧哈希和密钥字节一起从 stdout 出来，宿主在 stderr 上
          # **拿不到任何哈希** —— 只能 fail closed。
          '__PYTHON__' -c 'import sys
data = open(sys.argv[1], "rb").read()
sys.stdout.buffer.write(b"\0" + data.replace(b"\n", b"\r\n"))' "${ROOT_KEY_PAYLOAD:?}"
          printf 'sha256=%s\r\n' "${KEY_HASH}"
          exit 0
        fi
        printf 'sha256=%s\n' "${KEY_HASH}" >&2
        if [[ "$POLLUTED" == "1" ]]; then
          # 哈希是容器**在 TTY 之外**对原文件算的，内容却被 TTY 层改过 →
          # 宿主侧"容器哈希 vs 归档字节哈希"必然对不上。
          '__PYTHON__' -c 'import sys
data = open(sys.argv[1], "rb").read()
sys.stdout.buffer.write(b"\0" + data.replace(b"\n", b"\r\n"))' "${ROOT_KEY_PAYLOAD:?}"
          exit 0
        fi
        cat "${ROOT_KEY_PAYLOAD:?}"
        ;;
      *"/data/media"*)
        [[ "${MEDIA_DIR_EXISTS:-0}" == "0" ]] || exit 3
        # 记录 stdout（宿主侧的 `.media-*.tar.part`）在**本条命令刚启动**这一刻的
        # 权限位 = 脚本 chmod 之前的"创建瞬间" mode。fd 3 才是脚本自己的 stdout：
        # `>>` 重定向会把子进程的 fd 1 换成本日志文件。
        #
        # 模拟钩子（默认空操作）：NAS 用例把它换成"chmod 700 $MEDIA_PART_GLOB"，
        # 复现 btrfs + trimacl 上"创建即 0700"的语义（见
        # `test_compose_media_part_nas_btrfs_0700_is_also_safe`）。
        _DOCKER_CREATE_HOOK
        if [[ -n "${DOCKER_STDOUT_MODE_LOG:-}" ]]; then
          exec 3>&1
          '__PYTHON__' -c 'import os, stat, sys
try:
    st = os.fstat(3)
except OSError:
    sys.exit(0)
sys.stdout.write("%o\n" % (st.st_mode & 0o777))' >> "${DOCKER_STDOUT_MODE_LOG}" || true
          # 同一个文件再取一次，但换成**按路径**：`fstat(3)` 只在"stdout 本身
          # 就是 `.part`"时才有意义（宿主 `> .part` 由外层 shell 打开，`exec`
          # 进来后 fd 3 正是它）。一旦改成 `docker … | cat > .part`，fd 3 是管道，
          # `fstat` 会静默报成 `0o600`（管道没有 0644 这回事）——**检测能力就丢了**。
          # 路径 stat 不会：文件不存在就一行都不写，用例照样红成 `<未观察到>`。
          # 所以这两条是各自独立的证据，两条都必须 group/other 位为 0 才算过。
          '__PYTHON__' -c 'import glob, os, sys
try:
    st = os.stat(glob.glob(os.environ["MEDIA_PART_GLOB"])[0])
except Exception:
    sys.exit(0)
sys.stdout.write("%o\n" % (st.st_mode & 0o777))' >> "${DOCKER_STDOUT_MODE_LOG}" || true
        fi
        # 测试注入点：在"媒体阶段失败"**之前**跑一条宿主命令。默认不启用；
        # 用来模拟"回填历史密钥时目录已经写不进去"（`chmod 500 keys/`）。
        if [[ -n "${MEDIA_STEP_HOOK:-}" ]]; then
          bash -c "${MEDIA_STEP_HOOK}" || fail "MEDIA_STEP_HOOK 失败"
        fi
        # 让 `.part` 活久一点，好让主线程的紧循环真的能观察到它（默认不睡）。
        if [[ -n "${MEDIA_STALL_SECONDS:-}" ]]; then
          sleep "${MEDIA_STALL_SECONDS}"
        fi
        cat "${MEDIA_TAR_PAYLOAD:?}"
        exit "${MEDIA_TAR_EXIT:-0}"
        ;;
      *)
        fail "未声明的容器内脚本: $SCRIPT"
        ;;
    esac
}

[[ $# -ge 1 ]] || fail "没有任何参数"

# ---- 一次性只读取数容器（api 已停时的路径）----
# 严格校验 backup.sh 声明的形状：--rm / --network none / --read-only /
# --pull=never / --entrypoint sh / -v <卷>:/data:ro。任何一项缺失都以 90 失败：
# "受信任的一次性只读取数工具"不能靠默认值碰巧成立。
if [[ "$1" == "run" ]]; then
  shift
  RM=0
  NETWORK=""
  READ_ONLY=0
  PULL_NEVER=0
  ENTRYPOINT=""
  VOLSPEC=""
  IMAGE=""
  SCRIPT=""
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --rm) RM=1; shift ;;
      --network) NETWORK="${2:-}"; shift 2 ;;
      --read-only) READ_ONLY=1; shift ;;
      --pull=never) PULL_NEVER=1; shift ;;
      --entrypoint) ENTRYPOINT="${2:-}"; shift 2 ;;
      -v) VOLSPEC="${2:-}"; shift 2 ;;
      -c) SCRIPT="${2:-}"; shift 2 ;;
      *) IMAGE="$1"; shift ;;
    esac
  done
  [[ "$RM" == "1" ]] || fail "run 必须带 --rm"
  [[ "$NETWORK" == "none" ]] || fail "run 必须 --network none（只读取数工具不得联网）"
  [[ "$READ_ONLY" == "1" ]] || fail "run 必须 --read-only"
  [[ "$PULL_NEVER" == "1" ]] || fail "run 必须 --pull=never（禁止偷偷 pull）"
  [[ -n "$VOLSPEC" && -n "$IMAGE" && -n "$SCRIPT" ]] || fail "run 缺 -v/镜像/-c"
  case "$VOLSPEC" in
    *:/data:ro) RUN_VOLUME="${VOLSPEC%:/data:ro}" ;;
    *) fail "run 的卷挂载必须是 <卷>:/data:ro，收到 $VOLSPEC" ;;
  esac
  printf 'run-volume=%s\nrun-image=%s\nrun-entrypoint=%s\n' \
    "$RUN_VOLUME" "$IMAGE" "$ENTRYPOINT" >> "${DOCKER_CALLS:?}"
  # 真镜像的 ENTRYPOINT 是 deploy/entrypoint.sh，它**先往 stdout 打一行**
  # `[entrypoint] mode=…`。不绕过它，密钥字节流/媒体 tar 就被这行污染
  # （退出码仍是 0 的那种坏）。桩照此实现，让"漏了 --entrypoint sh"必然红。
  if [[ "$ENTRYPOINT" != "sh" ]]; then
    printf '[entrypoint] mode=sh env=dev\n'
  fi
  TTY_ALLOCATED=0
  container_script "$SCRIPT"
  exit $?
fi

# ---- 本地镜像/卷探测（backup.sh 用它们做 fail closed；绝不 pull/创建）----
if [[ "$1" == "image" && "${2:-}" == "inspect" ]]; then
  shift 2
  [[ $# -ge 1 ]] || fail "image inspect 缺镜像名"
  [[ "${FAKE_IMAGE_EXISTS:-1}" == "1" ]] || fail "No such image: $1"
  exit 0
fi
if [[ "$1" == "volume" && "${2:-}" == "inspect" ]]; then
  shift 2
  [[ $# -ge 1 ]] || fail "volume inspect 缺卷名"
  [[ "${FAKE_VOLUME_EXISTS:-1}" == "1" ]] || fail "no such volume: $1"
  exit 0
fi

[[ "$1" == "compose" ]] || fail "只支持 compose / run / image inspect / volume inspect，收到 $1"
shift

COMPOSE_FILE_ARG=""
COMPOSE_PROJECT_ARG=""
COMPOSE_ENV_FILE_ARG=""
SUBCOMMAND=""
while [[ $# -gt 0 ]]; do
  case "$1" in
    -f)
      [[ $# -ge 2 ]] || fail "-f 缺参数"
      COMPOSE_FILE_ARG="$2"
      shift 2
      ;;
    -p)
      [[ $# -ge 2 ]] || fail "-p 缺参数"
      COMPOSE_PROJECT_ARG="$2"
      shift 2
      ;;
    --env-file)
      [[ $# -ge 2 ]] || fail "--env-file 缺参数"
      COMPOSE_ENV_FILE_ARG="$2"
      shift 2
      ;;
    exec|config|ps)
      SUBCOMMAND="$1"
      shift
      break
      ;;
    *)
      fail "未声明的 compose 参数 $1"
      ;;
  esac
done

[[ -n "$COMPOSE_FILE_ARG" ]] || fail "compose 调用必须带 -f（否则项目名/文件不可控）"
# 本仓库约定：cron/执行器都会显式给项目名，避免按目录名推导。
[[ -n "$COMPOSE_PROJECT_ARG" ]] || fail "compose 调用必须带 -p（项目名不能靠目录名推导）"
# `--env-file` 不是必须的（没有 .env 的部署就不传），但一旦传了就必须是一个
# **真实存在的文件**：真 compose 对缺失的 --env-file 会直接报错，桩不能更宽松。
if [[ -n "$COMPOSE_ENV_FILE_ARG" && ! -f "$COMPOSE_ENV_FILE_ARG" ]]; then
  fail "--env-file 指向的文件不存在: $COMPOSE_ENV_FILE_ARG"
fi

# `config -q`：backup.sh 的前置静态校验（compose 文件坏掉时 exit 2 fail fast）。
# `config --format json`：api 已停时解析 app-data 卷的**实际名称**（一次性容器
# 必须挂到那个卷上；解析不到时 backup.sh 要 fail closed，桩要能复现这些形状）。
# 真 docker 的行为：解析失败 → 非零 + 诊断到 stderr。这里用 COMPOSE_CONFIG_EXIT
# 注入"坏文件"，用 COMPOSE_CONFIG_ERR 注入诊断文案。
if [[ "$SUBCOMMAND" == "config" ]]; then
  if [[ "${1:-}" == "-q" ]]; then
    shift
    [[ $# -eq 0 ]] || fail "config -q 之后不应再有参数，收到 $1"
    # 与真 docker 一致：文件不存在本身就是一个解析失败。
    if [[ "${COMPOSE_CONFIG_EXIT:-0}" != "0" || ! -f "$COMPOSE_FILE_ARG" ]]; then
      printf '%s\n' "${COMPOSE_CONFIG_ERR:-fake-docker: compose 文件无法解析}" >&2
      exit "${COMPOSE_CONFIG_EXIT:-1}"
    fi
    exit 0
  fi
  [[ "${1:-}" == "--format" && "${2:-}" == "json" ]] \
    || fail "config 只声明了 -q 与 --format json，收到 ${1:-}"
  shift 2
  [[ $# -eq 0 ]] || fail "config --format json 之后不应再有参数，收到 $1"
  if [[ "${COMPOSE_CONFIG_EXIT:-0}" != "0" || ! -f "$COMPOSE_FILE_ARG" ]]; then
    printf '%s\n' "${COMPOSE_CONFIG_ERR:-fake-docker: compose 文件无法解析}" >&2
    exit "${COMPOSE_CONFIG_EXIT:-1}"
  fi
  if [[ -n "${COMPOSE_CONFIG_JSON_PAYLOAD:-}" ]]; then
    cat "${COMPOSE_CONFIG_JSON_PAYLOAD}"
    exit 0
  fi
  case "${COMPOSE_CONFIG_JSON_MODE:-ok}" in
    ok)
      printf '{"name":"%s","volumes":{"app-data":{"name":"%s_app-data"},"db-data":{"name":"%s_db-data"}}}\n' \
        "$COMPOSE_PROJECT_ARG" "$COMPOSE_PROJECT_ARG" "$COMPOSE_PROJECT_ARG"
      ;;
    missing_app_data)
      printf '{"name":"%s","volumes":{"db-data":{"name":"%s_db-data"}}}\n' \
        "$COMPOSE_PROJECT_ARG" "$COMPOSE_PROJECT_ARG"
      ;;
    no_name)
      printf '{"volumes":{"app-data":{}}}\n'
      ;;
    renamed)
      printf '{"name":"%s","volumes":{"app-data":{"name":"%s-renamed_app-data"}}}\n' \
        "$COMPOSE_PROJECT_ARG" "$COMPOSE_PROJECT_ARG"
      ;;
    broken)
      printf 'not-json\n'
      ;;
    *)
      fail "未声明的 COMPOSE_CONFIG_JSON_MODE: ${COMPOSE_CONFIG_JSON_MODE}"
      ;;
  esac
  exit 0
fi

# 存活探测：`compose ps -q api`。没有 -a 时 compose 只列 running，正是 backup.sh
# 用来选"exec api"还是"一次性只读容器"的依据。
if [[ "$SUBCOMMAND" == "ps" ]]; then
  [[ "${1:-}" == "-q" ]] || fail "compose ps 只声明了 -q"
  shift
  [[ "${1:-}" == "api" ]] || fail "compose ps 只声明了 api 服务"
  shift
  [[ $# -eq 0 ]] || fail "compose ps 参数多余: $*"
  if [[ "${FAKE_API_STATE:-running}" == "running" ]]; then
    printf 'c-api-fake\n'
  fi
  exit 0
fi

# `-T`：cron 场景必须带（不加会分配 TTY）。默认桩**直接拒绝**（与历史一致）；
# `FAKE_NO_T_MODE` 打开时按真 docker 的行为**分配 pty**（模拟"宿主有 TTY"）：
#   - `pollute`：内容被 TTY 层加料（前导 NUL + LF→CRLF），容器侧哈希仍走 stderr
#     —— 宿主的"容器侧哈希 vs 归档字节哈希"比对必须**红**；
#   - `pty`：完全按真 pty 行为，stdout/stderr 被合并成一条流 —— 宿主连哈希都收不到。
# 两个模式用来做"去掉 -T 会不会被抓住"的变异验证（见文件末尾的用例）。
TTY_ALLOCATED=0
if [[ "${1:-}" == "-T" ]]; then
  shift
elif [[ -n "${FAKE_NO_T_MODE:-}" ]]; then
  # 变异模式：**任何一条** exec 少了 `-T` 都当"分配了 pty"处理。
  # 必须对**所有** exec 生效（不能只对根密钥那条）——否则第一个没带 `-T` 的
  # db exec 会以 90 失败，脚本在根密钥阶段之前就以 4 退出，于是"红"得毫无意义
  # （分不清是密钥自校验抓到的，还是别的命令撞死的）。
  # 注意**不能 shift**：`-T` 本来就没出现，`$1` 已经是服务名了。
  TTY_ALLOCATED=1
else
  fail "exec 必须带 -T（不加会在 cron 里分配 TTY）"
fi

SERVICE="${1:-}"
shift
[[ -n "$SERVICE" ]] || fail "exec 缺服务名"
case "$SERVICE" in
  db)
    case "${1:-}" in
      pg_dump)
        shift
        [[ "${1:-}" == "--no-owner" ]] || fail "pg_dump 必须带 --no-owner"
        # 非空即可：backup.sh 只检查 -s，真正解析 dump 的是执行器。
        printf 'PGDMP-fake-dump-payload\n'
        ;;
      psql)
        shift
        # 形式：psql -U <user> -d <db> -tAc <sql>
        SQL=""
        for arg in "$@"; do SQL="$arg"; done
        case "$SQL" in
          *"select id from memories where retracted = true"*)
            # backup.sh 的导出查询（小写 select）
            cat "${TOMBSTONES_PSQL_PAYLOAD:?}"
            ;;
          *"SELECT id FROM memories WHERE retracted = true"*)
            # restore_drill.sh 的对比查询（大写 SELECT）；只在 drill 模式下放开
            [[ -n "${DRILL_MODE:-}" ]] || fail "非 drill 调用里出现了 drill 的墓碑查询"
            cat "${DRILL_RESTORED_TOMBSTONES:?}"
            ;;
          *"DROP DATABASE"*|*"CREATE DATABASE"*)
            [[ -n "${DRILL_MODE:-}" ]] || fail "非 drill 调用里出现了 DROP/CREATE DATABASE"
            exit 0
            ;;
          *media_evidence*)
            [[ -n "${DRILL_MODE:-}" ]] || fail "非 drill 调用里出现了 media_evidence 查询"
            cat "${DRILL_REFS_PAYLOAD:?}"
            ;;
          *"SELECT count(*) FROM"*)
            [[ -n "${DRILL_MODE:-}" ]] || fail "非 drill 调用里出现了计数查询"
            echo "3"
            ;;
          *)
            fail "未声明的 psql 查询: $SQL"
            ;;
        esac
        ;;
      pg_restore)
        shift
        # 恢复演练走 `pg_restore ... < dump`；这里只消费 stdin，不碰真实库。
        [[ -n "${DRILL_MODE:-}" ]] || fail "非 drill 调用里出现了 pg_restore"
        cat > /dev/null
        exit 0
        ;;
      *)
        fail "db 服务上未声明的命令 ${1:-}"
        ;;
    esac
    ;;
  api)
    # backup.sh 用**一条** `sh -c` 命令探测+读取：退出码 3 表示"文件/目录不存在"，
    # 其它非零表示真失败（容器没起来、权限不对……），两者绝不能混为一谈。
    [[ "${1:-}" == "sh" && "${2:-}" == "-c" ]] \
      || fail "api 上只声明了 sh -c '<脚本>'，收到 ${1:-}"
    # 真 docker 在容器停止后就是这么报的：`exec -T api` 不可用。桩照此实现，
    # 让"api 已停却仍走 exec"这条路径必然失败（而不是被替身悄悄兜住）。
    if [[ "${FAKE_API_STATE:-running}" == "stopped" ]]; then
      echo 'service "api" is not running' >&2
      exit 1
    fi
    container_script "${3:-}"
    ;;
  *)
    fail "未声明的服务 $SERVICE"
    ;;
esac
""".replace("__PYTHON__", sys.executable)

# compose 模式下不应该退化成宿主 `cp`（命名卷在宿主上根本不可直接访问）。
_CP_FAKE = r"""#!/usr/bin/env bash
printf 'cp %s\n' "$*" >> "${CP_CALLS:?}"
echo "fake-cp: compose 模式不应调用宿主 cp（命名卷在宿主不可直接访问）" >&2
exit 92
"""

_PSQL_FAKE = r"""#!/usr/bin/env bash
set -euo pipefail
printf 'psql %s\n' "$*" >> "${PSQL_CALLS:?}"
SQL=""
for arg in "$@"; do SQL="$arg"; done
case "$SQL" in
  *"DROP DATABASE"*|*"CREATE DATABASE"*)
    exit 0
    ;;
  *media_evidence*)
    [[ -z "${PSQL_REFS_FAIL:-}" ]] || exit 93
    cat "${REFS_PAYLOAD:?}"
    ;;
  *"SELECT id FROM memories WHERE retracted = true"*)
    cat "${RESTORED_TOMBSTONES:?}"
    ;;
  *"SELECT count(*) FROM"*)
    [[ "$SQL" != "SELECT count(*) FROM ${PSQL_MISSING_TABLE:-}" ]] || exit 93
    echo "3"
    ;;
  *)
    echo "fake-psql: 未声明的查询: $SQL" >&2
    exit 90
    ;;
esac
"""

_PG_RESTORE_FAKE = r"""#!/usr/bin/env bash
set -euo pipefail
printf 'pg_restore %s\n' "$*" >> "${PG_RESTORE_CALLS:?}"
exit "${PG_RESTORE_EXIT:-0}"
"""

# 直接模式的严格 fake：只认 backup.sh 真正用到的 argv 形状，绝不连真实数据库。
_PG_DUMP_FAKE = r"""#!/usr/bin/env bash
set -euo pipefail
printf 'pg_dump %s\n' "$*" >> "${PG_DUMP_CALLS:?}"
OUT=""
while [[ $# -gt 0 ]]; do
  case "$1" in
    --file)
      [[ $# -ge 2 ]] || { echo "fake-pg_dump: --file 缺参数" >&2; exit 90; }
      OUT="$2"
      shift 2
      ;;
    --no-owner|--no-privileges|--format=custom)
      shift
      ;;
    *)
      shift
      ;;
  esac
done
[[ -n "$OUT" ]] || { echo "fake-pg_dump: 没有 --file，拒绝默认写 stdout" >&2; exit 90; }
printf 'PGDMP-direct-fake-dump\n' > "$OUT"
"""

_PSQL_DIRECT_FAKE = r"""#!/usr/bin/env bash
set -euo pipefail
printf 'psql %s\n' "$*" >> "${PSQL_DIRECT_CALLS:?}"
SQL=""
for arg in "$@"; do SQL="$arg"; done
case "$SQL" in
  *"SELECT id, retracted_at FROM memories"*)
    printf 'mem_yesterday|2026-01-01 00:00:00\n'
    ;;
  *"SELECT version()"*)
    printf 'PostgreSQL 16.3 (fake)\n'
    ;;
  *)
    echo "fake-psql: 未声明的查询: $SQL" >&2
    exit 91
    ;;
esac
"""

# 只声明"创建归档时致命失败"这一种行为：直接模式下 backup.sh 用 `tar -cf` 打媒体
# 目录（不像 compose 模式那样还有 `tar -tf` 完整性校验）。
_TAR_FAIL_FAKE = r"""#!/usr/bin/env bash
set -euo pipefail
printf 'tar %s\n' "$*" >> "${TAR_CALLS:?}"
echo "fake-tar: 致命错误（测试注入）" >&2
exit 2
"""


def _write_executable(path: Path, body: str) -> None:
    path.write_text(body, encoding="utf-8")
    path.chmod(0o755)


def _install_owner_handoff_stubs(backup_env: dict[str, object], tmp_path: Path, *, runner_uid: str) -> Path:
    """模拟目录属主探测和 chown，不修改宿主文件属主。"""
    bin_dir = backup_env["bin"]
    assert isinstance(bin_dir, Path)
    chown_calls = tmp_path / "chown.calls"
    _write_executable(
        bin_dir / "id",
        f'#!/bin/sh\n[ "$1" = "-u" ] && {{ echo "{runner_uid}"; exit 0; }}\nexit 2\n',
    )
    _write_executable(bin_dir / "stat", "#!/bin/sh\nprintf '%s\\n' '12002:12002'\n")
    _write_executable(
        bin_dir / "chown",
        '#!/bin/sh\nprintf \'%s\\0\' "$@" >> "${CHOWN_CALLS:?}"\n'
        'exit "${CHOWN_EXIT:-0}"\n',
    )
    env = backup_env["env"]
    assert isinstance(env, dict)
    env["CHOWN_CALLS"] = str(chown_calls)
    return chown_calls


def _tar_bytes(entries: dict[str, bytes]) -> bytes:
    """在内存里造一份真实 tar：backup.sh 会用本地 ``tar -tf`` 校验完整性。"""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        for name, payload in entries.items():
            info = tarfile.TarInfo(name)
            info.size = len(payload)
            archive.addfile(info, io.BytesIO(payload))
    return buffer.getvalue()


# 备份目录里的**正式产物**名字（`leftovers()` 的白名单）。
# 只看"隐藏与否"会把"多建的空目录/非隐藏杂物"漏掉，所以按名字判断产物：
#   ling-<STAMP>.dump / tombstones-<STAMP>.txt / media-<STAMP>.tar /
#   manifest-<STAMP>.txt / version-<STAMP>.txt
# `keys/` 是产物目录（里面装 root.key），单独放行。
_ARTIFACT_NAME_RE = re.compile(
    r"(?:ling|tombstones|media|manifest|version)-\d{8}-\d{6}(?:\.dump|\.txt|\.tar)"
)


@dataclass
class BackupRun:
    """一次 backup.sh（compose 模式）运行的现场。"""

    repo: Path
    out: Path
    env: dict[str, str]
    proc: subprocess.CompletedProcess[str]

    def manifest(self) -> dict[str, str]:
        manifests = sorted(self.out.glob("manifest-*.txt"))
        assert len(manifests) == 1, [p.name for p in self.out.iterdir()]
        parsed: dict[str, str] = {}
        for line in manifests[0].read_text(encoding="utf-8").splitlines():
            if "=" in line:
                key, value = line.split("=", 1)
                parsed[key] = value
        return parsed

    def calls(self, name: str) -> list[str]:
        path = Path(self.env[name])
        if not path.exists():
            return []
        return [line for line in path.read_text(encoding="utf-8").splitlines() if line]

    def outputs(self) -> str:
        return self.proc.stdout + self.proc.stderr

    def leftovers(self) -> list[str]:
        """备份目录里**不是正式产物**的一切：隐藏半成品（``.xxx.part``）与非隐藏杂物/目录。

        旧口径只看 ``.`` 开头，于是"脚本多建了一个空目录""多留了一个非隐藏文件"这类
        副作用永远看不见（真机盲区：``config -q`` 失败前 `mkdir` 已经建出的空目录）。
        现在改成白名单：凡是名字不在正式产物集合里的条目都算 leftover，不管是否隐藏。
        """
        return sorted(
            p.name
            for p in self.out.iterdir()
            if p.name != "keys" and not _ARTIFACT_NAME_RE.fullmatch(p.name)
        )


@pytest.fixture()
def backup_env(tmp_path: Path) -> dict[str, object]:
    """严格 fake 的 PATH + 一份真实（内存造的）媒体 tar 载荷。"""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _write_executable(bin_dir / "docker", _DOCKER_FAKE)
    _write_executable(bin_dir / "cp", _CP_FAKE)

    media_tar = tmp_path / "media.tar"
    media_tar.write_bytes(
        _tar_bytes({"media/ev_001.jpg": b"jpeg-bytes", "media/ev_002.wav": b"wav-bytes"})
    )
    root_key = tmp_path / "root.key.payload"
    root_key.write_text(ROOT_KEY_BODY, encoding="utf-8")
    tombstones = tmp_path / "tombstones.payload"
    tombstones.write_text("mem_aaa\nmem_bbb\n", encoding="utf-8")
    # backup.sh 的前置校验会 `docker compose … config -q`；严格 fake 按真 docker
    # 的行为把"文件不存在"也算解析失败，所以正常路径必须有一份**真实存在**的
    # compose 文件（内容不影响 fake，它只 stat 路径）。
    compose_file = tmp_path / "compose.yaml"
    compose_file.write_text("services: {}\n", encoding="utf-8")

    env = os.environ.copy()
    env["PATH"] = f"{bin_dir}{os.pathsep}{env.get('PATH', '')}"
    env["DOCKER_CALLS"] = str(tmp_path / "docker.calls")
    env["CP_CALLS"] = str(tmp_path / "cp.calls")
    # 宿主环境里的真实 DSN/密钥/文件组变量不能渗进用例。
    for key in (
        "LING_DATABASE_URL",
        "LING_ROOT_KEY",
        "PGPASSWORD",
        "LING_BACKUP_DIR",
        "LING_COMPOSE_OVERRIDE",
        "LING_COMPOSE_ENV_FILE",
    ):
        env.pop(key, None)
    env.update(
        {
            "LING_BACKUP_VIA_COMPOSE": "1",
            "LING_COMPOSE_PROJECT": "ling-test",
            "LING_COMPOSE_FILE": str(tmp_path / "compose.yaml"),
            "TOMBSTONES_PSQL_PAYLOAD": str(tombstones),
            "ROOT_KEY_PAYLOAD": str(root_key),
            "ROOT_KEY_EXISTS": "0",
            "MEDIA_DIR_EXISTS": "0",
            "MEDIA_TAR_PAYLOAD": str(media_tar),
            "MEDIA_TAR_EXIT": "0",
        }
    )
    return {"bin": bin_dir, "root_key": root_key, "tombs": tombstones, "env": env}


def _run_backup(tmp_path: Path, base_env: dict[str, str], **extra: str) -> BackupRun:
    out = tmp_path / "backup-out"
    out.mkdir()
    return _run_backup_in(out, base_env, **extra)


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


# ---------------------------------------------------------------- 历史备份保护
#
# QA（task62 F1，Medium）：`keys/root.key` **没有日期戳**，而 cron 每天往同一个
# BACKUP_DIR 写。于是"本次归档的 keys"与"前一天那份成功备份的 keys"在共享目录里
# **是同一个文件**。旧实现只要 `KEYS_ARCHIVED=1` 就在失败时 `rm -f keys/root.key`，
# 后果是"今天在媒体阶段失败"会顺手删掉昨天那份备份的唯一密钥副本，昨天的
# `manifest-*.txt` 里的 `keys_root_file=keys/root.key` 立刻悬空。
#
# 下面四个用例把边界钉死：历史密钥**字节不变**、本次新建的才删、absent 时不动、
# 直接模式同一场景同样安全。

# 与"今天"的日期戳必然不同，避免和本次 STAMP 撞名。
PREVIOUS_STAMP = "20200101-043000"
PREVIOUS_KEY_BODY = "YESTERDAY-KEY-BYTES-must-survive\n"


def _seed_previous_backup(out: Path) -> dict[str, bytes]:
    """在备份目录里放一份"昨天那份成功备份"（5 件产物，manifest 自洽）。

    返回相对路径 → 字节的快照，供事后逐字节比对（"完好且字节不变"）。
    """
    out.mkdir(parents=True, exist_ok=True)
    dump = out / f"ling-{PREVIOUS_STAMP}.dump"
    dump.write_bytes(b"PGDMP-previous-dump\n")
    tombstones = out / f"tombstones-{PREVIOUS_STAMP}.txt"
    tombstones.write_text("mem_yesterday\n", encoding="utf-8")
    media = out / f"media-{PREVIOUS_STAMP}.tar"
    media.write_bytes(_tar_bytes({"media/ev_old.jpg": b"old-jpeg-bytes"}))
    keys = out / "keys"
    keys.mkdir()
    key = keys / "root.key"
    key.write_bytes(PREVIOUS_KEY_BODY.encode("utf-8"))
    key.chmod(0o600)
    manifest = out / f"manifest-{PREVIOUS_STAMP}.txt"
    manifest.write_text(
        "\n".join(
            [
                "created_at=2020-01-01T04:30:00Z",
                "mode=compose",
                f"dump=ling-{PREVIOUS_STAMP}.dump",
                f"dump_sha256={_sha256(dump)}",
                f"tombstones=tombstones-{PREVIOUS_STAMP}.txt",
                "tombstones_state=ok",
                f"tombstones_sha256={_sha256(tombstones)}",
                "keys_root=present",
                "keys_root_file=keys/root.key",
                "keys_root_source=file",
                f"keys_root_sha256={_sha256(key)}",
                "keys_env_set=false",
                f"media=media-{PREVIOUS_STAMP}.tar",
                "media_state=present",
                f"media_sha256={_sha256(media)}",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    return {
        path.relative_to(out).as_posix(): path.read_bytes()
        for path in sorted(out.rglob("*"))
        if path.is_file()
    }


def _assert_previous_backup_intact(out: Path, snapshot: dict[str, bytes]) -> None:
    """历史备份的每一件产物都还在、且字节完全没变（含 keys/root.key）。"""
    for name, payload in snapshot.items():
        path = out / name
        assert path.is_file(), f"历史产物被删了: {name}（现存: {sorted(p.name for p in out.rglob('*'))}）"
        assert path.read_bytes() == payload, f"历史产物字节被改写: {name}"
    # 昨天 manifest 里的 keys_root_file 必须仍指向一个存在的文件（不能悬空）。
    manifest = (out / f"manifest-{PREVIOUS_STAMP}.txt").read_text(encoding="utf-8")
    parsed = dict(line.split("=", 1) for line in manifest.splitlines() if "=" in line)
    assert parsed["keys_root"] == "present"
    referenced = out / parsed["keys_root_file"]
    assert referenced.is_file(), "昨天 manifest 的 keys_root_file 悬空了"
    assert _sha256(referenced) == parsed["keys_root_sha256"]


def _run_backup_in(
    out: Path,
    base_env: dict[str, str],
    *,
    umask_bits: str | None = None,
    **extra: str,
) -> BackupRun:
    """在**已有内容**的备份目录上跑一次 backup.sh（注入"昨天那份备份"时用）。"""
    env = dict(base_env)
    env.update(extra)
    proc = subprocess.run(
        _backup_argv(out, umask_bits),
        cwd=out.parent,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    return BackupRun(repo=out.parent, out=out, env=env, proc=proc)


def _run_backup_observed(
    out: Path,
    base_env: dict[str, str],
    *,
    umask_bits: str,
    **extra: str,
) -> tuple[BackupRun, list[int]]:
    """跑一次 backup.sh，同时轮询 ``keys/.root.key.prev.*`` 的权限位。

    返回 ``(运行现场, 轮询到的权限位列表)``。轮询是替身之外的**第二路独立观察**：
    暂存副本只存在很短一段时间，替身报的是"创建瞬间"，轮询报的是"存续期间的每一眼"。
    """
    env = dict(base_env)
    env.update(extra)
    keys_dir = out / "keys"
    proc = subprocess.Popen(
        _backup_argv(out, umask_bits),
        cwd=out.parent,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    observed: list[int] = []
    try:
        while proc.poll() is None:
            for path in keys_dir.glob(".root.key.prev.*"):
                try:
                    observed.append(path.stat().st_mode & 0o777)
                except OSError:  # 刚好被回填/清理掉
                    continue
            time.sleep(0.005)
        stdout, stderr = proc.communicate(timeout=120)
    finally:
        if proc.poll() is None:  # pragma: no cover - 只在卡死时触发
            proc.kill()
            proc.communicate()
    return (
        BackupRun(
            repo=out.parent,
            out=out,
            env=env,
            proc=subprocess.CompletedProcess(
                args=[str(BACKUP_SH), str(out)],
                returncode=proc.returncode,
                stdout=stdout,
                stderr=stderr,
            ),
        ),
        observed,
    )


def test_compose_backup_includes_root_key_and_media(
    tmp_path: Path, backup_env: dict[str, object]
) -> None:
    """Medium-1 的核心断言：默认 compose 模式必须备份 root.key 与 media 字节。"""
    env = backup_env["env"]
    assert isinstance(env, dict)
    run = _run_backup(tmp_path, env)
    assert run.proc.returncode == 0, run.outputs()

    manifest = run.manifest()
    assert manifest["mode"] == "compose"
    assert manifest["tombstones_state"] == "ok"

    # 根密钥：文件真的被取回来了，权限 0600，内容与容器里一致。
    key_path = run.out / "keys" / "root.key"
    assert key_path.is_file(), run.leftovers()
    assert key_path.read_text(encoding="utf-8") == ROOT_KEY_BODY
    assert (key_path.stat().st_mode & 0o777) == 0o600
    assert manifest["keys_root"] == "present"
    assert manifest["keys_root_file"] == "keys/root.key"
    assert manifest["keys_root_source"] == "file"
    assert manifest["keys_root_sha256"] == _sha256(key_path)

    # 媒体：真的归档了字节，且 manifest 记了产物名与哈希。
    media_name = manifest["media"]
    assert re.fullmatch(r"media-\d{8}-\d{6}\.tar", media_name), media_name
    media_path = run.out / media_name
    assert media_path.is_file()
    assert manifest["media_state"] == "present"
    assert manifest["media_sha256"] == _sha256(media_path)
    with tarfile.open(media_path) as archive:
        assert archive.getnames() == ["media/ev_001.jpg", "media/ev_002.wav"]

    # 既有产物与哈希。
    dump = run.out / manifest["dump"]
    assert dump.is_file() and dump.stat().st_size > 0
    assert manifest["dump_sha256"] == _sha256(dump)
    tombs = run.out / manifest["tombstones"]
    assert manifest["tombstones_sha256"] == _sha256(tombs)

    # 日志里不能出现 root.key 内容，也不能退化成宿主 cp。
    assert ROOT_KEY_BODY not in run.outputs()
    assert run.calls("CP_CALLS") == []
    # 半成品全部清理。
    assert run.leftovers() == []


def test_compose_backup_hands_private_artifacts_to_backup_directory_owner(
    tmp_path: Path, backup_env: dict[str, object]
) -> None:
    """root cron/CLI 的产物要交给拥有隔离备份目录的非 root updater。"""
    chown_calls = _install_owner_handoff_stubs(backup_env, tmp_path, runner_uid="0")
    env = dict(backup_env["env"])
    env["LING_ROOT_KEY"] = ROOT_KEY_BODY
    run = _run_backup(tmp_path, env)
    assert run.proc.returncode == 0, run.outputs()

    args = chown_calls.read_bytes().split(b"\0")
    assert args[-1] == b""
    handed_paths = {Path(value.decode()) for value in args[2:-1]}
    manifest = next(run.out.glob("manifest-*.txt"))
    fields = run.manifest()
    assert args[:2] == [b"-h", b"12002:12002"]
    assert {
        run.out / fields["dump"],
        run.out / fields["tombstones"],
        manifest,
        run.out / fields["media"],
        run.out / "keys",
        run.out / "keys" / "root.key",
    } <= handed_paths
    assert (run.out / fields["media"]).stat().st_mode & 0o777 == 0o600
    assert (run.out / "keys" / "root.key").stat().st_mode & 0o777 == 0o600


def test_compose_backup_handoff_failure_does_not_claim_success(
    tmp_path: Path, backup_env: dict[str, object]
) -> None:
    chown_calls = _install_owner_handoff_stubs(backup_env, tmp_path, runner_uid="0")
    env = dict(backup_env["env"])
    env["LING_ROOT_KEY"] = ROOT_KEY_BODY
    env["CHOWN_EXIT"] = "1"
    run = _run_backup(tmp_path, env)

    assert run.proc.returncode == 8, run.outputs()
    assert "无法把恢复点交给目录属主" in run.proc.stderr, run.proc.stderr
    assert next(run.out.glob("manifest-*.txt")).is_file()
    assert chown_calls.is_file()


def test_absent_key_and_media_are_recorded_explicitly(
    tmp_path: Path, backup_env: dict[str, object]
) -> None:
    """未生成时必须显式写 absent，而不是静默跳过（静默 = 以为备了）。"""
    env = backup_env["env"]
    assert isinstance(env, dict)
    run = _run_backup(tmp_path, env, ROOT_KEY_EXISTS="1", MEDIA_DIR_EXISTS="1")
    assert run.proc.returncode == 0, run.outputs()

    manifest = run.manifest()
    assert manifest["keys_root"] == "absent"
    assert manifest["keys_root_file"] == "-"
    assert manifest["keys_root_source"] == "none"
    assert manifest["keys_root_sha256"] == "-"
    assert manifest["media"] == "absent"
    assert manifest["media_state"] == "absent"
    assert manifest["media_sha256"] == "-"
    assert not (run.out / "keys").exists()
    assert list(run.out.glob("media-*.tar")) == []
    # 必须明确警告"恢复后凭据解不开"，而不是让运维以为一切正常。
    assert "解密" in run.proc.stderr


def test_env_provided_root_key_is_not_claimed_as_archived(
    tmp_path: Path, backup_env: dict[str, object]
) -> None:
    """LING_ROOT_KEY 非空时应用不读 /data/root.key：manifest 要写 absent+source=env。"""
    env = backup_env["env"]
    assert isinstance(env, dict)
    run = _run_backup(
        tmp_path,
        env,
        ROOT_KEY_EXISTS="1",
        MEDIA_DIR_EXISTS="1",
        LING_ROOT_KEY="env-provided-root-key-value",
    )
    assert run.proc.returncode == 0, run.outputs()

    manifest = run.manifest()
    assert manifest["keys_root"] == "absent"
    assert manifest["keys_root_source"] == "env"
    assert not (run.out / "keys").exists()
    # 环境变量里的密钥值本身不能被写进日志。
    assert "env-provided-root-key-value" not in run.outputs()


def test_media_archive_failure_exits_nonzero_and_cleans_up(
    tmp_path: Path, backup_env: dict[str, object]
) -> None:
    """媒体归档失败（tar 致命错误）必须非零退出，且不留半截 tar/manifest。"""
    env = backup_env["env"]
    assert isinstance(env, dict)
    run = _run_backup(tmp_path, env, MEDIA_TAR_EXIT="2")
    assert run.proc.returncode != 0, run.outputs()
    assert list(run.out.glob("media-*.tar")) == []
    assert list(run.out.glob("manifest-*.txt")) == []
    assert run.leftovers() == []
    assert "媒体归档失败" in run.proc.stderr


def test_truncated_media_archive_is_rejected(
    tmp_path: Path, backup_env: dict[str, object]
) -> None:
    """tar 返回 0 但归档不可读（截断）时也必须失败，不能写进 manifest。"""
    env = backup_env["env"]
    assert isinstance(env, dict)
    broken = tmp_path / "broken.tar"
    broken.write_bytes(b"not-a-tar-at-all")
    run = _run_backup(tmp_path, env, MEDIA_TAR_PAYLOAD=str(broken))
    assert run.proc.returncode != 0, run.outputs()
    assert list(run.out.glob("media-*.tar")) == []
    assert list(run.out.glob("manifest-*.txt")) == []
    assert run.leftovers() == []


def test_root_key_read_failure_is_fatal(
    tmp_path: Path, backup_env: dict[str, object]
) -> None:
    """容器里 root.key 存在但读不出来 → 非零退出（不能静默产出一份"没有密钥"的备份）。"""
    env = backup_env["env"]
    assert isinstance(env, dict)
    run = _run_backup(tmp_path, env, ROOT_KEY_CAT_FAIL="1")
    assert run.proc.returncode != 0, run.outputs()
    assert not (run.out / "keys" / "root.key").exists()
    assert list(run.out.glob("manifest-*.txt")) == []
    assert run.leftovers() == []


# ------------------------------------------------------- 根密钥完整性自校验（P3-4）
#
# 真 Docker 实测（`shots/docker-real/DOCKER-REAL.md` §3.6）：`docker compose exec`
# 少了 `-T` 且宿主有 TTY 时 docker 会分配 pty，TTY 层**可能**给流加前导 `\0`、把行尾
# 变成 CRLF，而**退出码仍是 0**。旧实现只对**归档后**的文件算 sha256 写进
# manifest，从不与容器里的原值比对 → **静默归档一把坏密钥**，恢复时 provider
# 凭据全部解不开，而 manifest 看起来毫无异常。
#
# 注意"44 B → 46 B"那个具体字节数**不是契约**：它在 Docker 29.6.2 + Compose
# v5.3.1 上复现不出来（pty 确实分配，但字节流干净、sha 相同，见
# shots/docker-real/P3-REAL-REVERIFY.md §5）。桩里构造的是"最坏形态"，要验的是
# **一旦被污染能否抓到**，不是"一定会多 2 字节"。
# 现在归档前后各比一次"容器侧哈希 vs 归档字节哈希"，下面四条把它钉死：
#   1) 正常（带 `-T`）：两份证据一致 → 绿；
#   2) 内容被 pty 污染（确定性注入）：哈希对不上 → exit 4、不留坏密钥；
#   3) 容器没回传哈希（流被合并 / 没有哈希工具）：fail closed → exit 4；
#   4) `-T` 缺失的**变异哨兵**：桩只在没 `-T` 时才污染，所以只要脚本带着 `-T`
#      就绿；谁把 `-T` 删掉，这条立刻红（变异记录见 `shots/docker-real/P3-4-KEYS.md`）。


def test_keys_archive_hash_matches_container_side(
    tmp_path: Path, backup_env: dict[str, object]
) -> None:
    """带 `-T`：容器侧哈希与归档字节一致，manifest 记的就是这份哈希（绿）。"""
    env = backup_env["env"]
    assert isinstance(env, dict)
    run = _run_backup(tmp_path, env)
    assert run.proc.returncode == 0, run.outputs()
    key = run.out / "keys" / "root.key"
    assert key.read_bytes() == ROOT_KEY_BODY.encode("utf-8")
    assert run.manifest()["keys_root_sha256"] == _sha256(key)
    # 成功日志里要能看到"校验通过"（运维能据此确认这次真的验过）。
    assert "sha256 一致" in run.proc.stdout, run.outputs()
    # 密钥内容绝不落日志（只允许哈希）。
    assert ROOT_KEY_BODY not in run.outputs()
    assert run.leftovers() == []


def test_keys_hash_mismatch_is_fatal_and_keeps_previous_key(
    tmp_path: Path, backup_env: dict[str, object]
) -> None:
    """内容被 pty 污染（确定性注入）→ exit 4；历史密钥一根汗毛都不动、不留坏密钥。"""
    env = backup_env["env"]
    assert isinstance(env, dict)
    out = tmp_path / "backup-out"
    snapshot = _seed_previous_backup(out)
    run = _run_backup_in(out, env, FAKE_ROOT_KEY_TTY_POLLUTION="1")

    assert run.proc.returncode == 4, run.outputs()
    assert "根密钥完整性校验失败" in run.proc.stderr, run.proc.stderr
    # 容器侧哈希与宿主侧哈希都在告警里（可诊断），但**没有密钥字节**。
    assert _sha256(backup_env["root_key"]) in run.proc.stderr, run.proc.stderr
    assert ROOT_KEY_BODY not in run.outputs()
    # 失败发生在 stash/mv **之前**：历史那份逐字节不变，也没有 .prev 残留。
    _assert_previous_backup_intact(out, snapshot)
    assert (out / "keys" / "root.key").read_bytes() == PREVIOUS_KEY_BODY.encode("utf-8")
    assert [p.name for p in (out / "keys").iterdir()] == ["root.key"]
    # 本次的 dump/墓碑/媒体/manifest 全部清掉，临时文件零残留。
    assert list(out.glob("manifest-*.txt")) == [out / f"manifest-{PREVIOUS_STAMP}.txt"]
    assert run.leftovers() == []


@pytest.mark.parametrize(
    ("extra_env", "hint", "why"),
    [
        # 真 pty：容器 stdout/stderr 合并，哈希落进 stdout（与密钥字节混在一起）。
        # 容器命令本身 rc=0、字节也在，**只有哈希不见** → 走"没回传"那条分支。
        ({"FAKE_ROOT_KEY_MERGE_STREAMS": "1"}, "exec 少了 -T", "没有回传"),
        # 容器里没有 sha256sum/shasum/openssl：容器内脚本 exit 6（算不出哈希），
        # 宿主把它当"读取失败"处理 → 走 exit!=3 那条分支。
        ({"ROOT_KEY_NO_HASH_TOOL": "1"}, "没有 sha256sum", "读取容器内"),
    ],
)
def test_keys_hash_unavailable_from_container_fails_closed(
    tmp_path: Path,
    backup_env: dict[str, object],
    extra_env: dict[str, str],
    hint: str,
    why: str,
) -> None:
    """拿不到容器侧哈希 → 不归档、exit 4（绝不"没验过就当过了"）。"""
    env = backup_env["env"]
    assert isinstance(env, dict)
    run = _run_backup(tmp_path, env, **extra_env)
    assert run.proc.returncode == 4, run.outputs()
    assert why in run.proc.stderr, run.proc.stderr
    assert hint in run.proc.stderr, run.proc.stderr
    assert not (run.out / "keys" / "root.key").exists()
    assert list(run.out.glob("manifest-*.txt")) == []
    assert run.leftovers() == []


@pytest.mark.parametrize("mode", ["pollute", "pty"])
def test_missing_tty_flag_is_caught_by_key_hash_check(
    tmp_path: Path, backup_env: dict[str, object], mode: str
) -> None:
    """变异哨兵：桩开着"没 `-T` 就按 pty 处理"的模式，脚本带 `-T` 时必须**绿**。

    这条用例本身不删 `-T`（不能改产品脚本）；它的作用是：**一旦有人把
    `deploy/backup/backup.sh` 里根密钥那条 `exec -T` 的 `-T` 删掉**，桩会立刻
    按 pty 污染/合并输出 → 哈希对不上或拿不到 → 脚本 exit 4 → 本用例变红。
    这正是"新校验真的能抓住坏密钥"的回归证据（见 P3-4-KEYS.md 的变异记录）。
    """
    env = backup_env["env"]
    assert isinstance(env, dict)
    run = _run_backup(tmp_path, env, FAKE_NO_T_MODE=mode)
    assert run.proc.returncode == 0, run.outputs()
    key = run.out / "keys" / "root.key"
    assert key.read_bytes() == ROOT_KEY_BODY.encode("utf-8")
    assert run.manifest()["keys_root_sha256"] == _sha256(key)


def test_undeclared_docker_argv_fails(
    tmp_path: Path, backup_env: dict[str, object]
) -> None:
    """严格 fake 自证：未声明的 compose 参数会让 backup.sh 失败（fake 不兜底成功）。

    这条 fake 连 `config` 都拒绝，所以现在**更早**就失败了：前置静态校验是脚本
    里第一条 compose 调用，坏/拒答的 compose 环境在这里就会 exit 2，而不是走到
    exec/pg_dump。断言随之改到这条路径上（同时确认没有 manifest、没碰容器）。
    """
    fake = (tmp_path / "bin" / "docker")
    fake.write_text(
        "#!/usr/bin/env bash\nprintf 'docker %s\\n' \"$*\" >> \"${DOCKER_CALLS:?}\"\n"
        'echo "fake-docker: 一律拒绝" >&2\nexit 90\n',
        encoding="utf-8",
    )
    fake.chmod(0o755)

    env = backup_env["env"]
    assert isinstance(env, dict)
    run = _run_backup(tmp_path, env)
    assert run.proc.returncode == 2, run.outputs()
    assert "compose 配置校验失败" in run.proc.stderr
    # 前置校验在任何容器动作之前：既没有 exec，也没有 dump。
    assert not any("exec" in line for line in run.calls("DOCKER_CALLS")), run.calls(
        "DOCKER_CALLS"
    )
    assert list(run.out.glob("manifest-*.txt")) == []
    assert list(run.out.glob("*.dump")) == []


# ---------------------------------------------------------------- 前置 compose 校验
#
# 真机实测（Compose v5.3.1）：`docker compose exec` **不看 `-f`**，只按
# project + service 的 label 找容器——`-f /nonexistent.yaml` 仍 rc=0 且命令照常
# 执行。所以一份坏掉的 compose 文件在备份流程里**永远不会暴露**，直到某天
# `up`/`config` 才炸。下面两条把"前置静态校验"钉死：坏文件 exit 2（不是 3），
# 正常文件照旧跑完。


def test_broken_compose_file_fails_fast_with_exit_two(
    tmp_path: Path, backup_env: dict[str, object]
) -> None:
    """compose 文件解析失败 → **exit 2**（配置错误），且在任何容器动作之前。"""
    env = backup_env["env"]
    assert isinstance(env, dict)
    run = _run_backup(
        tmp_path,
        env,
        COMPOSE_CONFIG_EXIT="1",
        COMPOSE_CONFIG_ERR="yaml: line 3: could not find expected ':'",
    )
    assert run.proc.returncode == 2, run.outputs()
    assert "compose 配置校验失败" in run.proc.stderr
    # 退出码不能退化成 3：3 是"pg_dump 失败"的契约语义，配置问题混进去会误导排查。
    assert run.proc.returncode != 3
    # 报错要可诊断：说清是 compose 文件还是项目名的问题，并带上 docker 的原文。
    assert "ling-test" in run.proc.stderr, run.proc.stderr
    assert "could not find expected" in run.proc.stderr
    # 校验发生在 exec / dump / 密钥 / 媒体之前：只有那一条 config，没有 exec。
    assert not any("exec" in line for line in run.calls("DOCKER_CALLS")), run.calls(
        "DOCKER_CALLS"
    )
    assert list(run.out.glob("*.dump")) == []
    assert list(run.out.glob("manifest-*.txt")) == []
    assert list(run.out.glob("media-*.tar")) == []
    assert run.leftovers() == []


def test_compose_config_precheck_runs_after_outdir_creation(
    tmp_path: Path, backup_env: dict[str, object]
) -> None:
    """**记录真机事实**：compose 前置校验发生在 `mkdir`/拿锁**之后**，不是之前。

    backup.sh 的真实顺序是 `mkdir -p "$OUT_DIR"`(L725) → `acquire_lock`(L726) →
    `config -q`(L767)。所以坏 compose 文件虽然**正确 exit 2**、也确实没导出任何产物，
    但**目标目录已经被建出来了**（真机实测：`OUT_DIR=/tmp/never-used-dir` 跑完确实出现）。

    这条用例**不是**在要求改代码：空目录的后果很轻，而把校验提到 `mkdir` 之前会牵动
    锁语义（"先建目录再拿锁"是为了让 `.backup.lock` 有落点）。这里只是把现状**显式
    锁住**——以后谁调了这三步的顺序（无论往前挪还是往后挪），这条都会红，改的人必须
    解释清楚，而不是在无人察觉时改变磁盘副作用。

    旧用例抓不到这个盲区的三处原因，这条逐条补上：
      1. `_run_backup()` 自己先 `out.mkdir()` → 改用不建目录的 `_run_backup_in`；
      2. `leftovers()` 只列**隐藏**文件，非隐藏的空目录不算 leftover → 这里直接断言
         `iterdir()` 为空，而不是只看隐藏项；
      3. `test_broken_compose_file_fails_fast_with_exit_two` 只断言 rc/文案/无产物，
         **没有**断言目录状态 → 这里补上"目录存在"这条真机事实。
    """
    env = backup_env["env"]
    assert isinstance(env, dict)
    out = tmp_path / "never-used-dir"
    # 前置条件：目录必须**一开始不存在**，否则"是脚本建的吗"根本无从判断。
    assert not out.exists()

    # 一份**真的** YAML 语法坏掉的 compose 文件（不是靠 `COMPOSE_CONFIG_EXIT` 注入：
    # 下面这个 docker 替身会真的用 PyYAML 解析它，失败原因就是文件内容本身）。
    broken = tmp_path / "broken-compose.yaml"
    broken.write_text(
        "services:\n  db:\n    image: postgres:16\n   bad: [unclosed\n", encoding="utf-8"
    )
    fake = tmp_path / "bin" / "docker"
    fake.write_text(
        "#!/usr/bin/env bash\n"
        "set -uo pipefail\n"
        'printf \'docker %s\\n\' "$*" >> "${DOCKER_CALLS:?}"\n'
        '[ "${1:-}" = "compose" ] || { echo "fake-docker: 只支持 compose" >&2; exit 90; }\n'
        "shift\n"
        'FILE=""\nPROJ=""\n'
        'while [ $# -gt 0 ]; do\n'
        '  case "$1" in\n'
        '    -f) FILE="$2"; shift 2 ;;\n'
        '    -p) PROJ="$2"; shift 2 ;;\n'
        '    config) shift; break ;;\n'
        '    *) echo "fake-docker: 未声明的 compose 参数 $1" >&2; exit 90 ;;\n'
        "  esac\n"
        "done\n"
        '[ -n "$PROJ" ] || { echo "fake-docker: 必须带 -p" >&2; exit 90; }\n'
        '[ "${1:-}" = "-q" ] || { echo "fake-docker: config 必须带 -q" >&2; exit 90; }\n'
        "exec '__PYTHON__' -c 'import sys\n"
        "try:\n"
        "    import yaml\n"
        "except ImportError:\n"
        "    sys.stderr.write(\"fake-docker: PyYAML 不可用\\\\n\"); sys.exit(87)\n"
        "try:\n"
        "    yaml.safe_load(open(sys.argv[1], encoding=\"utf-8\"))\n"
        "except Exception as exc:\n"
        "    sys.stderr.write(\"yaml: \" + str(exc).splitlines()[0] + \"\\\\n\"); sys.exit(1)\n"
        "sys.exit(0)' \"$FILE\"\n"
        # 替身自己自证：文件内容确实解析不了（否则后面断言 rc==2 就失去意义）。
        .replace("__PYTHON__", sys.executable),
        encoding="utf-8",
    )
    fake.chmod(0o755)

    run = _run_backup_in(out, env, LING_COMPOSE_FILE=str(broken))

    # 退出码契约不变：坏 compose → 2（配置错误），不是 3。
    assert run.proc.returncode == 2, run.outputs()
    assert "compose 配置校验失败" in run.proc.stderr, run.proc.stderr
    # 校验真的读到了坏文件（而不是因为别的原因失败）。
    assert "yaml:" in run.proc.stderr, run.proc.stderr
    # 只调用了那一条 config，没有 exec —— 校验确实拦在导出之前。
    calls = run.calls("DOCKER_CALLS")
    assert len(calls) == 1, calls
    assert "config -q" in calls[0], calls

    # ★ 真机事实：校验发生在 mkdir **之后** → 目录已经被脚本建出来了。
    assert out.is_dir(), "OUT_DIR 没有被创建：backup.sh 的执行顺序变了？"
    # 但校验确实拦住了导出：dump / manifest / media 一个都没有。
    assert list(out.glob("*.dump")) == []
    assert list(out.glob("manifest-*.txt")) == []
    assert list(out.glob("media-*.tar")) == []
    assert list(out.glob("tombstones-*.txt")) == []
    # 锁已被 EXIT trap 释放：目录是**空的**（这里按"非隐藏 + 隐藏"全量断言，
    # 不看 `leftovers()` 的隐藏文件口径——那正是旧用例漏掉空目录的原因）。
    assert not (out / ".backup.lock").exists(), "失败路径留下了备份锁"
    assert sorted(p.name for p in out.iterdir()) == [], sorted(
        p.name for p in out.iterdir()
    )


def test_missing_compose_file_is_named_in_the_error(
    tmp_path: Path, backup_env: dict[str, object]
) -> None:
    """`LING_COMPOSE_FILE` 指错（文件不存在）时，报错要点名"路径不是一个存在的文件"。"""
    env = backup_env["env"]
    assert isinstance(env, dict)
    missing = tmp_path / "nope" / "compose.yaml"
    run = _run_backup(tmp_path, env, LING_COMPOSE_FILE=str(missing))
    assert run.proc.returncode == 2, run.outputs()
    assert "compose 配置校验失败" in run.proc.stderr
    assert "不是一个存在的文件" in run.proc.stderr, run.proc.stderr
    assert str(missing) in run.proc.stderr
    assert not any("exec" in line for line in run.calls("DOCKER_CALLS")), run.calls(
        "DOCKER_CALLS"
    )


def test_valid_compose_file_still_backs_up_normally(
    tmp_path: Path, backup_env: dict[str, object]
) -> None:
    """正常路径不受影响：校验通过后照旧产出一份完整备份（exit 0）。"""
    env = backup_env["env"]
    assert isinstance(env, dict)
    run = _run_backup(tmp_path, env)
    assert run.proc.returncode == 0, run.outputs()
    # 校验只做一次，且用的是 -q（纯静态解析，不打印解析结果）。
    config_calls = [line for line in run.calls("DOCKER_CALLS") if "config" in line]
    assert len(config_calls) == 1, run.calls("DOCKER_CALLS")
    assert config_calls[0].endswith("config -q"), config_calls[0]
    assert "compose 配置校验失败" not in run.outputs()
    assert run.manifest()["mode"] == "compose"


# ---------------------------------------------------------- Compose 文件组（P1）
#
# 镜像模式引入**新的主文件** `compose.image.yaml`（+ 可选 WS override）。设计
# （§4）要求从 `config`/`pull`/`run`/`up` 到备份、恢复演练都用**同一组** `-f`
# 和项目名，并让 compose 通过 `--env-file` 解析出 `LING_APP_IMAGE`。
# 下面几条把三条不变量钉死：
#   1) 只给 `LING_COMPOSE_FILE` → 命令里只有**一个** `-f`，且与旧版本逐字节一致；
#   2) 同时给 `LING_COMPOSE_OVERRIDE` → **两个** `-f`，主文件在前；
#   3) 有 env 文件时每条 compose 调用都带 `--env-file`；显式指错时 fail closed。

def _compose_command_lines(run_env: dict[str, str]) -> list[str]:
    """docker 调用日志里**每条 compose 调用**的首行。

    `exec -T api sh -c '<脚本>'` 的脚本体里带换行，所以整份日志不能按"一行一条
    调用"读；这里只取以 `docker ` 开头的行（脚本体里的行都不以它开头）。
    """
    path = Path(run_env["DOCKER_CALLS"])
    if not path.exists():
        return []
    return [line for line in path.read_text(encoding="utf-8").splitlines() if line.startswith("docker ")]


def _compose_option_values(line: str, option: str) -> list[str]:
    """取出该 compose 调用里某个选项的全部取值（按出现顺序）。"""
    tokens = line.split()
    return [
        tokens[index + 1]
        for index, token in enumerate(tokens)
        if token == option and index + 1 < len(tokens)
    ]


def test_single_compose_file_stays_byte_identical_to_legacy(
    tmp_path: Path, backup_env: dict[str, object]
) -> None:
    """只给 LING_COMPOSE_FILE（同目录没有 .env）→ 只有**一个** `-f`，命令逐字节不变。

    这是向后兼容的硬证据：`-p` 在 `-f` 前、没有 `--env-file`、没有第二个 `-f`，
    与改动前的 `COMPOSE_ARGS=(-p PROJECT -f FILE)` 完全一致。第一条 compose 调用
    （前置 `config -q`）用**完整字符串相等**断言，任何多出来的参数都会红。
    """
    env = backup_env["env"]
    assert isinstance(env, dict)
    run = _run_backup(tmp_path, env)
    assert run.proc.returncode == 0, run.outputs()

    compose_file = tmp_path / "compose.yaml"
    lines = _compose_command_lines(run.env)
    # 一次完整 compose 模式备份固定 6 条 docker compose 调用：
    # config -q / **存活探测 ps -q api** / pg_dump / 墓碑 psql / 根密钥 exec / 媒体 exec。
    # 其中 5 条是旧版本就有的；新增的只有一条**只读**探测（api 在跑时用来确认
    # 可以走 `exec -T api`），它不读 /data、不改变任何状态。
    assert len(lines) == 6, lines
    assert lines[0] == f"docker compose -p ling-test -f {compose_file} config -q"
    assert lines[1] == f"docker compose -p ling-test -f {compose_file} ps -q api"
    legacy = [lines[0], *lines[2:]]
    # 文件组和参数顺序固定。媒体归档脚本按实际存在的目录组装 tar 参数。
    assert legacy[0] == f"docker compose -p ling-test -f {compose_file} config -q"
    assert [line for line in legacy if " exec -T " in line] == [
        f"docker compose -p ling-test -f {compose_file} exec -T db pg_dump "
        "--no-owner --no-privileges --format=custom -U ling -d ling",
        f"docker compose -p ling-test -f {compose_file} exec -T db psql -U ling -d ling "
        "-tAc select id from memories where retracted = true order by id",
        # 根密钥脚本自带换行：这里断言的是 argv 前缀（含 `sh -c ` 前的那一个空格）。
        f"docker compose -p ling-test -f {compose_file} exec -T api sh -c ",
        f"docker compose -p ling-test -f {compose_file} exec -T api sh -c "
        'set --; if [ -d /data/media ]; then set -- media; fi; '
        'if [ -d /data/generated_media ]; then set -- "$@" generated_media; fi; '
        '[ "$#" -gt 0 ] || exit 3; exec tar -cf - -C /data "$@"',
    ], legacy
    for line in lines:
        assert _compose_option_values(line, "-f") == [str(compose_file)], line
        assert _compose_option_values(line, "--env-file") == [], line


def test_compose_override_is_appended_after_main_file(
    tmp_path: Path, backup_env: dict[str, object]
) -> None:
    """主文件 + override → 每条调用两个 `-f`，**主文件在前**、override 在后。"""
    env = backup_env["env"]
    assert isinstance(env, dict)
    override = tmp_path / "compose.ws.png.yaml"
    override.write_text("services:\n  api:\n    ports:\n      - '8080:6520'\n", encoding="utf-8")

    run = _run_backup(tmp_path, env, LING_COMPOSE_OVERRIDE=str(override))
    assert run.proc.returncode == 0, run.outputs()

    compose_file = tmp_path / "compose.yaml"
    lines = _compose_command_lines(run.env)
    # 6 条 = 旧版 5 条 + 一条只读存活探测（`ps -q api`）。
    assert len(lines) == 6, lines
    # 顺序是承重的：反过来会让 override 被"主文件覆盖"（Compose 后者胜）。
    for line in lines:
        assert _compose_option_values(line, "-f") == [str(compose_file), str(override)], line
    # 备份照旧完整（改文件组不改变产物契约）。
    assert run.manifest()["dump_sha256"] == _sha256(run.out / run.manifest()["dump"])


def test_compose_env_file_next_to_main_file_is_passed_to_every_call(
    tmp_path: Path, backup_env: dict[str, object]
) -> None:
    """主文件同目录的 `.env` 会被自动当 `--env-file`：镜像模式靠它解析 LING_APP_IMAGE。"""
    env = backup_env["env"]
    assert isinstance(env, dict)
    app_image = "ghcr.io/qsbb/ling-api@sha256:" + "a" * 64
    env_file = tmp_path / ".env"
    env_file.write_text(f"LING_APP_IMAGE={app_image}\n", encoding="utf-8")

    run = _run_backup(tmp_path, env)
    assert run.proc.returncode == 0, run.outputs()

    lines = _compose_command_lines(run.env)
    # 6 条 = 旧版 5 条 + 一条只读存活探测（`ps -q api`）。
    assert len(lines) == 6, lines
    for line in lines:
        assert _compose_option_values(line, "--env-file") == [str(env_file)], line
        # env 文件不改变文件组：仍然只有一个 -f。
        assert _compose_option_values(line, "-f") == [str(tmp_path / "compose.yaml")], line


def test_explicit_env_file_wins_over_discovered_one(
    tmp_path: Path, backup_env: dict[str, object]
) -> None:
    """`LING_COMPOSE_ENV_FILE`（执行器走这条）优先于"主文件同目录 .env"。"""
    env = backup_env["env"]
    assert isinstance(env, dict)
    # 同目录也放一份，证明"显式值胜出"而不是碰巧只有一个候选。
    (tmp_path / ".env").write_text("LING_APP_IMAGE=sha256:" + "b" * 64 + "\n", encoding="utf-8")
    explicit = tmp_path / "canonical" / "ling.env"
    explicit.parent.mkdir()
    explicit.write_text("LING_APP_IMAGE=ghcr.io/qsbb/ling-api@sha256:" + "c" * 64 + "\n", encoding="utf-8")

    run = _run_backup(tmp_path, env, LING_COMPOSE_ENV_FILE=str(explicit))
    assert run.proc.returncode == 0, run.outputs()

    for line in _compose_command_lines(run.env):
        assert _compose_option_values(line, "--env-file") == [str(explicit)], line


def test_missing_explicit_env_file_fails_closed_before_any_compose_call(
    tmp_path: Path, backup_env: dict[str, object]
) -> None:
    """显式 `LING_COMPOSE_ENV_FILE` 指错 → exit 2（配置错误），一条 compose 调用都不发。

    静默忽略会让镜像模式在"没有 LING_APP_IMAGE"的情况下解析 compose，备份到错误
    的拓扑；宁可 fail closed。
    """
    env = backup_env["env"]
    assert isinstance(env, dict)
    missing = tmp_path / "nope" / "ling.env"
    run = _run_backup(tmp_path, env, LING_COMPOSE_ENV_FILE=str(missing))

    assert run.proc.returncode == 2, run.outputs()
    assert "LING_COMPOSE_ENV_FILE" in run.proc.stderr, run.proc.stderr
    assert "不是一个存在的文件" in run.proc.stderr, run.proc.stderr
    assert run.calls("DOCKER_CALLS") == []
    assert list(run.out.glob("manifest-*.txt")) == []
    assert not (run.out / ".backup.lock").exists(), "失败路径留下了备份锁"


def test_missing_override_fails_closed_before_any_compose_call(
    tmp_path: Path, backup_env: dict[str, object]
) -> None:
    """`LING_COMPOSE_OVERRIDE` 指错 → exit 2，不退化成"只读主文件"。

    "少一个 -f 也照样跑"正是设计要防的：备份/演练会命中另一套拓扑却报告成功。
    """
    env = backup_env["env"]
    assert isinstance(env, dict)
    missing = tmp_path / "nope" / "override.yaml"
    run = _run_backup(tmp_path, env, LING_COMPOSE_OVERRIDE=str(missing))

    assert run.proc.returncode == 2, run.outputs()
    assert "LING_COMPOSE_OVERRIDE" in run.proc.stderr, run.proc.stderr
    assert "不是一个存在的文件" in run.proc.stderr, run.proc.stderr
    assert run.calls("DOCKER_CALLS") == []


# ------------------------------------------- 先停写再备份：一次性只读取数容器
#
# 设计要求（`docs/IMAGE-DEPLOYMENT-DESIGN.md` §5.2）：停 api/worker 之后，用
# 受信任的**一次性只读取数工具**读 `app-data`。api 停了 `exec -T api` 就不可用，
# 所以 backup.sh 必须能走
#   `docker run --rm --network none --read-only -v <卷>:/data:ro <镜像> sh -c '<脚本>'`。
#
# 这一组用例锁住：两条路径怎么选、镜像/卷名从哪来、以及所有 fail closed 条件。
# 替身对 `docker run` 的 argv 是**严格**的：缺 --rm / --network none / --read-only /
# --pull=never / --entrypoint sh / `-v <卷>:/data:ro` 任何一项都以 90 失败；镜像的
# ENTRYPOINT 也会像 `deploy/entrypoint.sh` 那样先往 stdout 打一行（没被
# `--entrypoint sh` 绕过时必然污染密钥/媒体字节流）。


def _run_lines(run: BackupRun) -> list[str]:
    return [line for line in run.calls("DOCKER_CALLS") if line.startswith("docker run ")]


def _state_lines(run: BackupRun, prefix: str) -> list[str]:
    return [line for line in run.calls("DOCKER_CALLS") if line.startswith(prefix)]


def test_stopped_api_reads_app_data_via_oneshot_readonly_container(
    tmp_path: Path, backup_env: dict[str, object]
) -> None:
    """api 未运行 → 走一次性只读容器；`exec -T api` **一条都不能有**。"""
    env = backup_env["env"]
    assert isinstance(env, dict)
    run = _run_backup(
        tmp_path,
        env,
        FAKE_API_STATE="stopped",
        LING_BACKUP_APP_IMAGE="sha256:captured-old-image",
    )
    assert run.proc.returncode == 0, run.outputs()

    manifest = run.manifest()
    assert manifest["app_data_read"] == "oneshot"
    assert manifest["keys_root"] == "present"
    assert manifest["media_state"] == "present"
    # 字节确实来自那个只读卷：密钥内容与替身里的一致，媒体 tar 可读。
    assert (run.out / "keys" / "root.key").read_text(encoding="utf-8") == ROOT_KEY_BODY
    with tarfile.open(run.out / manifest["media"]) as archive:
        assert archive.getnames() == ["media/ev_001.jpg", "media/ev_002.wav"]

    lines = run.calls("DOCKER_CALLS")
    assert not [line for line in lines if "exec -T api" in line], lines
    run_lines = _run_lines(run)
    assert len(run_lines) == 2, run_lines  # 根密钥 + 媒体，各一次
    for line in run_lines:
        assert "--rm" in line, line
        assert "--network none" in line, line
        assert "--read-only" in line, line
        assert "--pull=never" in line, line
        assert "--entrypoint sh" in line, line
        assert "-v ling-test_app-data:/data:ro" in line, line
        assert "sha256:captured-old-image" in line, line
    # db 侧不动：pg_dump/墓碑仍然是 `exec -T db`。
    assert len([line for line in lines if "exec -T db" in line]) == 2, lines
    # 卷名来自 `config --format json`（不是猜 `<project>_app-data`）。
    assert len([line for line in lines if "config --format json" in line]) == 1, lines
    assert _state_lines(run, "run-entrypoint=") == [
        "run-entrypoint=sh",
        "run-entrypoint=sh",
    ], lines


def test_oneshot_prefers_ling_app_image_over_captured_image_id(
    tmp_path: Path, backup_env: dict[str, object]
) -> None:
    """镜像选择：`LING_APP_IMAGE`（镜像模式固定摘要）优先于 `LING_BACKUP_APP_IMAGE`。"""
    env = backup_env["env"]
    assert isinstance(env, dict)
    app_image = "ghcr.io/qsbb/ling-api@sha256:" + "a" * 64
    run = _run_backup(
        tmp_path,
        env,
        FAKE_API_STATE="stopped",
        LING_APP_IMAGE=app_image,
        LING_BACKUP_APP_IMAGE="sha256:captured-old-image",
    )
    assert run.proc.returncode == 0, run.outputs()
    images = _state_lines(run, "run-image=")
    assert images == [f"run-image={app_image}", f"run-image={app_image}"], images


def test_oneshot_uses_volume_name_resolved_from_compose_config(
    tmp_path: Path, backup_env: dict[str, object]
) -> None:
    """卷名必须用 compose 解析出的**实际名字**（`name:` 改过也照样命中）。"""
    env = backup_env["env"]
    assert isinstance(env, dict)
    run = _run_backup(
        tmp_path,
        env,
        FAKE_API_STATE="stopped",
        LING_BACKUP_APP_IMAGE="sha256:captured-old-image",
        COMPOSE_CONFIG_JSON_MODE="renamed",
    )
    assert run.proc.returncode == 0, run.outputs()
    assert _state_lines(run, "run-volume=") == [
        "run-volume=ling-test-renamed_app-data",
        "run-volume=ling-test-renamed_app-data",
    ], run.calls("DOCKER_CALLS")


def test_running_api_path_never_resolves_the_volume(
    tmp_path: Path, backup_env: dict[str, object]
) -> None:
    """api 在跑时**不做**镜像/卷解析：JSON 坏掉也不影响，调用序列仍是旧的两条 exec。"""
    env = backup_env["env"]
    assert isinstance(env, dict)
    run = _run_backup(
        tmp_path,
        env,
        LING_BACKUP_APP_IMAGE="sha256:captured-old-image",
        COMPOSE_CONFIG_JSON_MODE="broken",
    )
    assert run.proc.returncode == 0, run.outputs()
    assert run.manifest()["app_data_read"] == "compose_exec"
    lines = run.calls("DOCKER_CALLS")
    assert not _run_lines(run), lines
    assert not [line for line in lines if "config --format json" in line], lines
    assert not [line for line in lines if line.startswith("docker image inspect")], lines
    assert len([line for line in lines if "exec -T api sh -c" in line]) == 2, lines


@pytest.mark.parametrize(
    ("extra", "needle"),
    [
        ({"FAKE_IMAGE_EXISTS": "0"}, "本地"),
        ({"FAKE_VOLUME_EXISTS": "0"}, "卷"),
        ({"COMPOSE_CONFIG_JSON_MODE": "missing_app_data"}, "app-data"),
        ({"COMPOSE_CONFIG_JSON_MODE": "no_name"}, "app-data"),
        ({"COMPOSE_CONFIG_JSON_MODE": "broken"}, "app-data"),
    ],
)
def test_oneshot_fail_closed_cases(
    tmp_path: Path,
    backup_env: dict[str, object],
    extra: dict[str, str],
    needle: str,
) -> None:
    """镜像不存在 / 卷不存在 / 卷名解析不到 → **exit 2**，且不产出半份备份。

    绝不允许：偷偷 `docker pull`，或让 `docker run -v` 顺手创建一个同名空卷
    （那会"成功"备份一个空卷，比失败更危险）。
    """
    env = backup_env["env"]
    assert isinstance(env, dict)
    run = _run_backup(
        tmp_path,
        env,
        FAKE_API_STATE="stopped",
        LING_BACKUP_APP_IMAGE="sha256:captured-old-image",
        **extra,
    )
    assert run.proc.returncode == 2, run.outputs()
    assert needle in run.proc.stderr, run.proc.stderr
    assert not _run_lines(run), run.calls("DOCKER_CALLS")
    assert list(run.out.glob("*.dump")) == []
    assert list(run.out.glob("manifest-*.txt")) == []
    assert list(run.out.glob("media-*.tar")) == []
    assert not (run.out / ".backup.lock").exists(), "失败路径留下了备份锁"


def test_oneshot_without_any_image_env_fails_closed(
    tmp_path: Path, backup_env: dict[str, object]
) -> None:
    """api 停了又没有任何镜像来源 → exit 2，并点名两个环境变量。"""
    env = backup_env["env"]
    assert isinstance(env, dict)
    run = _run_backup(tmp_path, env, FAKE_API_STATE="stopped")
    assert run.proc.returncode == 2, run.outputs()
    assert "LING_APP_IMAGE" in run.proc.stderr, run.proc.stderr
    assert "LING_BACKUP_APP_IMAGE" in run.proc.stderr, run.proc.stderr
    assert not _run_lines(run)
    assert list(run.out.glob("manifest-*.txt")) == []


def test_pg_dump_failure_message_names_project_hint(
    tmp_path: Path, backup_env: dict[str, object]
) -> None:
    """exec 失败（含**项目名错**）时，提示必须带上"项目名/COMPOSE_PROJECT"线索。

    Compose v5 给"项目名对不上"的文案就是 `service "db" is not running`——和
    "db 容器真挂了"一模一样。旧提示只说"容器是否在运行？"，运维会直奔 db 容器去
    查而忽略项目名。**退出码仍是 3**（契约不变）。
    """
    env = backup_env["env"]
    assert isinstance(env, dict)
    # 只让 exec 失败，前置校验仍通过：把 compose 文件删掉会先被 config 拦住，
    # 所以这里用一个"config 放行、exec 报 not running"的替身。
    fake = tmp_path / "bin" / "docker"
    fake.write_text(
        "#!/usr/bin/env bash\n"
        "printf 'docker %s\\n' \"$*\" >> \"${DOCKER_CALLS:?}\"\n"
        "for a in \"$@\"; do\n"
        "  if [[ \"$a\" == 'config' ]]; then exit 0; fi\n"
        "  if [[ \"$a\" == 'exec' ]]; then\n"
        "    echo 'service \"db\" is not running' >&2\n"
        "    exit 1\n"
        "  fi\n"
        "  # backup.sh 先做一次只读存活探测（`ps -q api`）；这里让它成功，\n"
        "  # 用例才走得到 pg_dump 失败那条路径。\n"
        "  if [[ \"$a\" == 'ps' ]]; then echo c-api; exit 0; fi\n"
        "done\n"
        "echo 'fake-docker: 未声明调用' >&2\n"
        "exit 90\n",
        encoding="utf-8",
    )
    fake.chmod(0o755)

    run = _run_backup(tmp_path, env)
    assert run.proc.returncode == 3, run.outputs()
    # 契约：exit 3 是 pg_dump 失败，不许改成 2。
    assert run.proc.returncode != 2
    assert "pg_dump 失败" in run.proc.stderr
    # 新线索：项目名可能错（而不是"容器没起来"这一种解释）。
    assert "COMPOSE_PROJECT" in run.proc.stderr, run.proc.stderr
    assert "项目名" in run.proc.stderr, run.proc.stderr
    # 具体值也要在，否则无法照着排查。
    assert "ling-test" in run.proc.stderr, run.proc.stderr
    assert list(run.out.glob("*.dump")) == []
    assert list(run.out.glob("manifest-*.txt")) == []


@pytest.fixture()
def direct_env(tmp_path: Path) -> dict[str, object]:
    """直接模式的严格 fake：``pg_dump`` / ``psql`` / ``tar``（失败注入）+ 假数据目录。

    ``tar`` 被换成一个"创建归档就 exit 2"的替身：直接模式的媒体失败路径最容易被
    遗漏（compose 模式另有 ``tar -tf`` 兜底，直接模式没有）。
    """
    bin_dir = tmp_path / "direct-bin"
    bin_dir.mkdir()
    _write_executable(bin_dir / "pg_dump", _PG_DUMP_FAKE)
    _write_executable(bin_dir / "psql", _PSQL_DIRECT_FAKE)
    _write_executable(bin_dir / "tar", _TAR_FAIL_FAKE)

    data = tmp_path / "data"
    (data / "media").mkdir(parents=True)
    (data / "media" / "ev_new.jpg").write_bytes(b"new-jpeg-bytes")
    (data / "root.key").write_bytes(b"TODAY-KEY-BYTES-different-from-yesterday\n")

    env = os.environ.copy()
    env["PATH"] = f"{bin_dir}{os.pathsep}{env.get('PATH', '')}"
    env["PG_DUMP_CALLS"] = str(tmp_path / "pg_dump.calls")
    env["PSQL_DIRECT_CALLS"] = str(tmp_path / "psql.calls")
    env["TAR_CALLS"] = str(tmp_path / "tar.calls")
    # 宿主机/CI 环境里的真实 DSN、密钥、compose 变量都不能渗进用例。
    for key in (
        "LING_BACKUP_VIA_COMPOSE",
        "LING_COMPOSE_PROJECT",
        "LING_COMPOSE_FILE",
        "LING_COMPOSE_OVERRIDE",
        "LING_COMPOSE_ENV_FILE",
        "LING_ROOT_KEY",
        "LING_BACKUP_DIR",
        "PGPASSWORD",
    ):
        env.pop(key, None)
    # 假 DSN：fake pg_dump/psql 不连接任何数据库，只用它校验前缀与脱敏。
    env["LING_DATABASE_URL"] = "postgresql+asyncpg://ling:fake-pw@127.0.0.1:55432/ling"
    env["LING_DATA_DIR"] = str(data)
    return {"env": env, "data": data}


def test_failed_run_after_keys_keeps_previous_backup_intact(
    tmp_path: Path, backup_env: dict[str, object]
) -> None:
    """(a) 本次**已归档**密钥、随后媒体阶段失败：昨天那份备份必须完好、字节不变。

    这是 QA task62 F1 的危险路径：``keys/root.key`` 没有日期戳，共享备份目录里它
    同时是昨天那份成功备份的密钥归档。旧实现在这里会把整个 ``keys/`` 删掉，昨天
    ``manifest-*.txt`` 里的 ``keys_root_file=keys/root.key`` 立刻悬空。
    """
    env = backup_env["env"]
    assert isinstance(env, dict)
    out = tmp_path / "backup-out"
    snapshot = _seed_previous_backup(out)

    # 默认 ROOT_KEY_EXISTS="0" = 容器里有 /data/root.key（本次会归档密钥）。
    run = _run_backup_in(out, env, MEDIA_TAR_EXIT="2")
    assert run.proc.returncode == 5, run.outputs()

    # 本次 STAMP 的产物全清（manifest 只在成功时写，所以这里没有）。
    assert list(out.glob("manifest-*.txt")) == [out / f"manifest-{PREVIOUS_STAMP}.txt"]
    assert list(out.glob("ling-*.dump")) == [out / f"ling-{PREVIOUS_STAMP}.dump"]
    assert list(out.glob("tombstones-*.txt")) == [
        out / f"tombstones-{PREVIOUS_STAMP}.txt"
    ]
    assert list(out.glob("media-*.tar")) == [out / f"media-{PREVIOUS_STAMP}.tar"]
    # 昨天的 5 件产物逐字节不变；昨天 manifest 指向的密钥文件仍在且哈希对得上。
    _assert_previous_backup_intact(out, snapshot)
    # 临时暂存副本不能残留（成功/失败两条路都要收干净）。
    assert [p.name for p in (out / "keys").iterdir()] == ["root.key"]
    assert run.leftovers() == []
    assert "原样恢复" in run.proc.stderr


def test_failed_run_removes_key_created_by_this_run(
    tmp_path: Path, backup_env: dict[str, object]
) -> None:
    """(b) 目录里原本没有密钥、本次新建后又失败：这次新建的必须删掉。"""
    env = backup_env["env"]
    assert isinstance(env, dict)
    run = _run_backup(tmp_path, env, MEDIA_TAR_EXIT="2")
    assert run.proc.returncode == 5, run.outputs()
    assert not (run.out / "keys" / "root.key").exists()
    assert not (run.out / "keys").exists()
    assert list(run.out.glob("manifest-*.txt")) == []
    assert run.leftovers() == []


def test_failed_run_with_absent_key_touches_nothing(
    tmp_path: Path, backup_env: dict[str, object]
) -> None:
    """(c) 本次密钥为 ``absent``（容器里没有）时失败：历史密钥一根汗毛都不动。"""
    env = backup_env["env"]
    assert isinstance(env, dict)
    out = tmp_path / "backup-out"
    snapshot = _seed_previous_backup(out)

    run = _run_backup_in(out, env, ROOT_KEY_EXISTS="1", MEDIA_TAR_EXIT="2")
    assert run.proc.returncode == 5, run.outputs()

    _assert_previous_backup_intact(out, snapshot)
    assert [p.name for p in (out / "keys").iterdir()] == ["root.key"]
    assert list(out.glob("manifest-*.txt")) == [out / f"manifest-{PREVIOUS_STAMP}.txt"]


def test_direct_mode_failure_restores_previous_keys(
    tmp_path: Path, direct_env: dict[str, object]
) -> None:
    """(d) 直接模式同一场景同样安全：覆盖过的历史密钥必须被原样放回。"""
    env = direct_env["env"]
    assert isinstance(env, dict)
    out = tmp_path / "backup-out"
    snapshot = _seed_previous_backup(out)

    run = _run_backup_in(out, env)
    assert run.proc.returncode == 5, run.outputs()
    assert "媒体归档失败" in run.proc.stderr
    # 自证失败来自注入的 tar，而不是脚本在更早的步骤就退出了。
    assert run.calls("TAR_CALLS")

    assert list(out.glob("ling-*.dump")) == [out / f"ling-{PREVIOUS_STAMP}.dump"]
    # 直接模式才产出的 version-*.txt 也必须被清掉。
    assert list(out.glob("version-*.txt")) == []
    assert list(out.glob("manifest-*.txt")) == [out / f"manifest-{PREVIOUS_STAMP}.txt"]
    _assert_previous_backup_intact(out, snapshot)
    assert [p.name for p in (out / "keys").iterdir()] == ["root.key"]
    assert run.leftovers() == []


# ---------------------------------------------------------------- 密钥字节权限窗口
#
# QA（task65 N1，Low）：暂存副本 `keys/.root.key.prev.<pid>` 与临时文件
# `.root.key.part.<pid>`（`KEYS_TMP`）原来是"先重定向创建、再 `chmod 600`"。
# 重定向创建走 `0666 & ~umask`，默认 umask 022 就是 **0644**，于是 `chmod 600`
# 之前存在一个"同机其他用户能读到根密钥字节"的窗口——cron 路径的备份目录本来就是
# 0755，所以这个窗口是真的可被利用；`KEYS_TMP` 那条更宽（要跨一次
# `docker compose exec` 的往返）。
#
# 修法：把重定向挪进 `umask 077` 的子 shell **内**，文件一出生就是 0600。
# `cat` 替身从**创建瞬间**取权限位：文件是 shell 在 exec 之前用
# `O_CREAT|O_TRUNC` 建好的，替身启动时 `fstat(stdout)` 拿到的就是创建时的
# mode（此时脚本的 `chmod 600` 还没跑）。直接模式的 `KEYS_TMP` 也走这条路
# （`cat 源 > 目标`），所以两处密钥临时文件由同一个替身审计。
_PYTHON = sys.executable

_CAT_MODE_SHIM = r"""#!/usr/bin/env bash
# 记录"重定向目标在 cat 被调用这一刻的权限位"= 脚本 chmod 之前的创建时 mode。
# 注意：fd 1 必须先复制到 fd 3——命令替换/重定向会把**子进程**的 fd 1 换掉，
# 只有脚本自己的 fd 1 才是那个重定向目标。
set -u
TARGET=""
for arg in "$@"; do TARGET="${arg}"; done   # cat 可能带 `--`，取最后一个参数
exec 3>&1
'__PYTHON__' -c 'import os, stat, sys
try:
    st = os.fstat(3)
except OSError:
    sys.exit(0)
if not stat.S_ISREG(st.st_mode):
    sys.exit(0)
sys.stdout.write("%s\t%o\n" % (sys.argv[1], st.st_mode & 0o777))' "${TARGET}" \
  >> "${CAT_MODE_LOG:-/dev/null}" || true
if [ -n "${CAT_STALL_SECONDS:-}" ]; then
  sleep "${CAT_STALL_SECONDS}"
fi
exec /bin/cat "$@"
""".replace("__PYTHON__", _PYTHON)



def _backup_argv(out: Path, umask_bits: str | None) -> list[str]:
    """backup.sh 的 argv；给 umask 时用一个外层 shell 显式设好再 exec。

    umask 必须显式给：用例结果不能随宿主/CI 的默认 umask 漂移（本用例断言的正是
    "umask 022 下重定向创建的文件 group/other 位为 0"，见 `_assert_no_group_other`）。
    """
    if umask_bits is None:
        return ["bash", str(BACKUP_SH), str(out)]
    return [
        "/bin/bash",
        "-c",
        'umask "$1"; shift; exec /bin/bash "$@"',
        "runner",
        umask_bits,
        str(BACKUP_SH),
        str(out),
    ]


# ------------------------------------------------ "同机其他用户读不到"的唯一判据
#
# 真 Docker 验证（`shots/docker-real/DOCKER-REAL.md` §5 #3）发现：Synology NAS 的
# `/vol2`（btrfs + `trimacl`）上，**所有新建文件恒为 0700**——`umask 077` 得 700、
# `umask 022` 也得 700，`mkdir` 得 700；而本机 `/tmp`（ext4）上正常 600。
#
# 所以脚本能保证、也**只需要**保证的不变量是：
#
#     mode & 0o077 == 0      # group / other 无任何权限位
#
# 而不是"恰好 0600"。`0600` 只是 ext4/xfs 上 `0666 & ~077` 的结果；btrfs +
# trimacl 上同一段代码给 0700（owner 多了 x 位，group/other 仍是 0），**同样安全**
# ——真正要挡的是"同机其他用户"，不是 owner 自己的 x 位。把断言钉在精确 0600 上，
# 等于把"宿主的文件系统"当成产品契约：这套测试原样跑在 NAS 的 /vol2 上会红。
#
# 检测能力**没有**被放宽：umask 077 → 022 的变异会让文件变成 0644，
# `0o644 & 0o077 == 0o044 != 0`，下面这些断言照样红。
#
# 唯一保留"精确 0600"的是**显式 `chmod 600` 之后的正式产物**
# （`keys/root.key`、`media-<STAMP>.tar`）：那是脚本自己设的，与 umask 和文件系统
# 无关，所以精确断言仍然成立、也必须保留。

GROUP_OTHER_BITS = 0o077


def _assert_no_group_other(mode: int, what: str) -> None:
    """断言 ``mode`` 的 group/other 位全为 0（= 同机其他用户读不到）。

    失败信息同时给出精确 mode 与"哪几位漏了"，方便一眼看出是 0644（umask 没生效）
    还是别的形状。
    """
    leaked = mode & GROUP_OTHER_BITS
    assert leaked == 0, (
        f"{what}创建时权限是 {mode:04o}（应为 group/other 位全 0，即 mode & 0o077 == 0）："
        f"泄漏位 {leaked:04o}，同机其他用户可读"
    )


def _assert_modes_no_group_other(modes: set[str] | set[int], what: str) -> None:
    """对替身/轮询记下的一组权限位做 ``_assert_no_group_other``（空集即"没测到东西"）。"""
    assert modes, f"{what}一次都没观察到，用例没测到东西"
    # 两种来源都要支持：替身日志是八进制字符串（"600"），轮询是 int（0o600）。
    parsed = {int(mode, 8) if isinstance(mode, str) else mode for mode in modes}
    for mode in sorted(parsed):
        _assert_no_group_other(mode, what)


def _mode_records(log: Path) -> list[tuple[str, str]]:
    """替身记下的 (目标路径, 八进制权限位) 列表。"""
    if not log.exists():
        return []
    records: list[tuple[str, str]] = []
    for line in log.read_text(encoding="utf-8").splitlines():
        if "\t" in line:
            target, mode = line.split("\t", 1)
            records.append((target, mode))
    return records


def test_stashed_key_copy_and_keys_tmp_are_created_0600(
    tmp_path: Path, backup_env: dict[str, object]
) -> None:
    """umask 022 下：`.root.key.prev.<pid>` 与 `KEYS_TMP` **创建瞬间 group/other 位为 0**。

    这是 task65 N1 的回归点。判据是 `mode & 0o077 == 0`，**不是**"恰好 0600"：ext4
    上 `0666 & ~077` 就是 0600，而 NAS 的 btrfs + trimacl 上同一段代码给 0700
    （owner 多一个 x 位，group/other 仍是 0），同样安全——见 `GROUP_OTHER_BITS`
    上方的说明。umask 077→022 的变异会让它变成 0644，断言照样红。

    观察方式两路并进：
    1. `cat` 替身在"还没 chmod"的时刻记录重定向目标的权限位（确定性证据）；
    2. 主线程轮询暂存副本，记录运行期间看到的每一个权限位（不依赖替身）。
    """
    env = backup_env["env"]
    assert isinstance(env, dict)
    root_key_payload = str(backup_env["root_key"])
    tombstones_payload = str(backup_env["tombs"])

    shim_dir = tmp_path / "cat-bin"
    shim_dir.mkdir()
    _write_executable(shim_dir / "cat", _CAT_MODE_SHIM)
    mode_log = tmp_path / "cat-modes.log"

    # 预置"昨天那份备份"：暂存副本这条路径只有"目录里已有 keys/root.key"时才走。
    out = tmp_path / "backup-out"
    _seed_previous_backup(out)

    run, observed = _run_backup_observed(
        out,
        env,
        umask_bits="022",
        PATH=f"{shim_dir}{os.pathsep}{env['PATH']}",
        CAT_MODE_LOG=str(mode_log),
        CAT_STALL_SECONDS="0.4",
    )
    assert run.proc.returncode == 0, run.outputs()

    records = _mode_records(mode_log)
    # 前置条件自证：这次真的是 umask 022（墓碑清单按既有口径是 0644）。
    tomb_modes = {mode for target, mode in records if target == tombstones_payload}
    assert tomb_modes == {"644"}, (
        f"用例前置条件不成立：墓碑清单创建时是 {sorted(tomb_modes)}，说明这次不是 umask 022"
    )

    # ① KEYS_TMP：`( umask 077; docker … > "$KEYS_TMP" )` 的目标文件。容器读到的
    #    密钥字节就是写进它的，创建时若是 0644 就等于把根密钥对同机用户公开。
    #    判据是 `mode & 0o077 == 0`（不是精确 0600）：NAS 的 btrfs + trimacl 上这里
    #    是 0700，group/other 位仍是 0，同样安全（见 `GROUP_OTHER_BITS` 上方说明）。
    keys_tmp_modes = {mode for target, mode in records if target == root_key_payload}
    _assert_modes_no_group_other(keys_tmp_modes, "KEYS_TMP")

    # ② 暂存副本 `keys/.root.key.prev.<pid>`：stash 里 `cat <keys/root.key> > $KEYS_PREV`。
    prev_modes = {
        mode
        for target, mode in records
        if target == str(out / "keys" / "root.key")
    }
    _assert_modes_no_group_other(prev_modes, "暂存密钥副本")

    # ③ 轮询到的中间态也必须 group/other 位全 0（防止"替身没被调到"式的空过）。
    assert observed, "运行期间一次都没观察到暂存副本，用例没测到东西"
    _assert_modes_no_group_other(set(observed), "轮询到的暂存副本中间态")

    # 成功路径：暂存副本零残留，正式产物是显式 `chmod 600` 后的**精确 0600**
    # （与 umask / 文件系统无关，所以这里保留精确断言）。
    assert [p.name for p in (out / "keys").iterdir()] == ["root.key"]
    assert ((out / "keys" / "root.key").stat().st_mode & 0o777) == 0o600
    assert run.leftovers() == []
    # 密钥内容不落日志。
    assert ROOT_KEY_BODY not in run.outputs()
    assert PREVIOUS_KEY_BODY.strip() not in run.outputs()


def test_direct_mode_keys_tmp_is_created_0600(
    tmp_path: Path, direct_env: dict[str, object]
) -> None:
    """直接模式的 `KEYS_TMP`（`cat 源 > 目标`）同样创建瞬间 group/other 位为 0。

    源 `root.key` 在这里故意是 **0644**（写文件不 chmod）。若回退成 `cp`，目标
    权限是**源 mode & ~umask**：脚本那个 `umask 077` 子 shell 会挡掉 group/other，
    所以 0644 源只得到 group/other 位为 0（ext4 上是 0600）——看着"对了"，其实是
    umask 兜住的，精确权限并不由代码保证；而**带 owner-x 的源（0700）会原样留下
    0700**，窗口期可执行。只有 `umask 077` 下的重定向创建走 `0666 & ~umask`，对任何
    源权限都恒定满足 `mode & 0o077 == 0`。这正是把直接模式从 `cp` 改成
    `cat > 目标` 的回归点。
    """
    env = direct_env["env"]
    assert isinstance(env, dict)
    source_key = Path(str(direct_env["data"])) / "root.key"
    # 前置条件自证：源本身偏宽（0644）。显式 chmod 是为了不依赖跑测试的宿主
    # umask；若回退到 `cp`，脚本的 `umask 077` 子 shell 也只会把它落成 0600，
    # 所以这里要的只是"源是 0644"这一条前提。
    source_key.chmod(0o644)
    assert source_key.stat().st_mode & 0o777 == 0o644

    shim_dir = tmp_path / "cat-bin"
    shim_dir.mkdir()
    _write_executable(shim_dir / "cat", _CAT_MODE_SHIM)
    mode_log = tmp_path / "cat-modes.log"

    out = tmp_path / "backup-out"
    out.mkdir()
    # 直接模式的 tar 替身必然失败（exit 2），密钥步骤在它之前——正好只有密钥可观察。
    run = _run_backup_in(
        out,
        env,
        umask_bits="022",
        PATH=f"{shim_dir}{os.pathsep}{env['PATH']}",
        CAT_MODE_LOG=str(mode_log),
        CAT_STALL_SECONDS="0.2",
    )
    assert run.proc.returncode == 5, run.outputs()

    # `cat` 替身记录的 mode 是**目标文件**（`.root.key.part.*`）创建瞬间的权限位。
    tmp_modes = {
        mode
        for target, mode in _mode_records(mode_log)
        if target == str(source_key)
    }
    _assert_modes_no_group_other(tmp_modes, "直接模式的 KEYS_TMP")
    assert run.leftovers() == []


def test_failed_restore_keeps_0600_safety_copy_and_exits_nonzero(
    tmp_path: Path, backup_env: dict[str, object]
) -> None:
    """回填失败分支（task64 §3.3 的 fail-safe）：保留 0600 安全网副本、非零退出、绝不删。

    QA task65 场景 A2 的仓库内版本：本次已归档密钥、随后媒体失败，而清理时
    `keys/` 已经写不进去（`chmod 500`）——此时**不能** `rm`，只能把原字节留在
    `keys/.root.key.prev.<pid>`（0600）里等人工处理。
    """
    env = backup_env["env"]
    assert isinstance(env, dict)
    out = tmp_path / "backup-out"
    snapshot = _seed_previous_backup(out)
    keys_dir = out / "keys"

    try:
        run = _run_backup_in(
            out,
            env,
            MEDIA_TAR_EXIT="2",
            # 媒体阶段（密钥归档之后）把 keys/ 变只读：回填 mv 必然失败。
            MEDIA_STEP_HOOK=f'chmod 500 "{keys_dir}"',
        )
        prevs = sorted(keys_dir.glob(".root.key.prev.*"))

        assert run.proc.returncode == 5, run.outputs()
        # 绝不删：当前文件还在（内容是今天那把），历史那份留在 0600 暂存副本里。
        assert (keys_dir / "root.key").is_file()
        assert (keys_dir / "root.key").read_bytes() != PREVIOUS_KEY_BODY.encode("utf-8")
        assert len(prevs) == 1, [p.name for p in keys_dir.iterdir()]
        assert (prevs[0].stat().st_mode & 0o777) == 0o600
        assert prevs[0].read_bytes() == PREVIOUS_KEY_BODY.encode("utf-8")
        # 告警必须指向"人工确认"，而不是假装恢复成功。
        assert "保留当前文件" in run.proc.stderr
        assert "原样恢复" not in run.proc.stderr
        # 历史备份的其它四件产物逐字节不变（密钥文件这一件按设计被覆盖了）。
        for name in (
            f"ling-{PREVIOUS_STAMP}.dump",
            f"tombstones-{PREVIOUS_STAMP}.txt",
            f"media-{PREVIOUS_STAMP}.tar",
            f"manifest-{PREVIOUS_STAMP}.txt",
        ):
            assert (out / name).read_bytes() == snapshot[name], f"{name} 被改写了"
        # 本次的半成品（dump/墓碑/媒体/.part/.err）全部清掉。
        assert list(out.glob("manifest-*.txt")) == [out / f"manifest-{PREVIOUS_STAMP}.txt"]
        assert run.leftovers() == []
    finally:
        # 恢复可写，否则 pytest 清理 tmp_path 会失败。
        keys_dir.chmod(0o700)


# ---------------------------------------------------------------- 恢复演练


@dataclass
class DrillRun:
    proc: subprocess.CompletedProcess[str]
    env: dict[str, str]
    out: Path

    def calls(self, name: str) -> list[str]:
        path = Path(self.env[name])
        if not path.exists():
            return []
        return [line for line in path.read_text(encoding="utf-8").splitlines() if line]

    def outputs(self) -> str:
        return self.proc.stdout + self.proc.stderr


def _make_backup_dir(
    tmp_path: Path,
    *,
    media: str | None,
    refs: str,
    dump_hash: str | None = None,
    with_media_fields: bool = True,
) -> Path:
    """造一份备份目录（不经过 backup.sh，直接写文件），供 drill 校验。"""
    backup = tmp_path / "backup"
    backup.mkdir()
    stamp = "20260101-000000"
    dump = backup / f"ling-{stamp}.dump"
    dump.write_bytes(b"PGDMP-fake-dump-payload\n")
    tombs = backup / f"tombstones-{stamp}.txt"
    tombs.write_text("mem_aaa\nmem_bbb\n", encoding="utf-8")

    lines = [
        "created_at=2026-01-01T00:00:00Z",
        "mode=compose",
        f"dump=ling-{stamp}.dump",
        f"dump_sha256={dump_hash if dump_hash is not None else _sha256(dump)}",
        f"tombstones=tombstones-{stamp}.txt",
        "tombstones_state=ok",
        f"tombstones_sha256={_sha256(tombs)}",
    ]
    if with_media_fields:
        key = backup / "keys" / "root.key"
        key.parent.mkdir()
        key.write_bytes(b"drill fixture")
        lines += [
            "keys_root=present",
            "keys_root_file=keys/root.key",
            "keys_root_source=file",
            f"keys_root_sha256={_sha256(key)}",
            "keys_env_set=false",
        ]
        if media is None:
            lines += ["media=absent", "media_state=absent", "media_sha256=-"]
        else:
            media_path = backup / media
            media_path.write_bytes(
                _tar_bytes({"media/ev_001.jpg": b"jpeg-bytes", "media/ev_002.wav": b"wav-bytes"})
            )
            lines += [
                f"media={media}",
                "media_state=present",
                f"media_sha256={_sha256(media_path)}",
            ]
    (backup / f"manifest-{stamp}.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")

    refs_file = tmp_path / "refs.payload"
    refs_file.write_text(refs, encoding="utf-8")
    return backup


@pytest.fixture()
def drill_env(tmp_path: Path) -> dict[str, str]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _write_executable(bin_dir / "psql", _PSQL_FAKE)
    _write_executable(bin_dir / "pg_restore", _PG_RESTORE_FAKE)
    # compose 模式的演练走 docker compose exec，同样用严格 fake。
    _write_executable(bin_dir / "docker", _DOCKER_FAKE)

    restored = tmp_path / "restored-tombstones.payload"
    restored.write_text("mem_aaa\nmem_bbb\n", encoding="utf-8")

    env = os.environ.copy()
    env["PATH"] = f"{bin_dir}{os.pathsep}{env.get('PATH', '')}"
    env["PSQL_CALLS"] = str(tmp_path / "psql.calls")
    env["PG_RESTORE_CALLS"] = str(tmp_path / "pg_restore.calls")
    env["DOCKER_CALLS"] = str(tmp_path / "docker.calls")
    env["REFS_PAYLOAD"] = str(tmp_path / "refs.payload")
    env["RESTORED_TOMBSTONES"] = str(restored)
    for key in (
        "LING_DRILL_ROOT_KEY_FILE",
        "LING_BACKUP_VIA_COMPOSE",
        "LING_COMPOSE_PROJECT",
        "LING_COMPOSE_FILE",
        "LING_COMPOSE_OVERRIDE",
        "LING_COMPOSE_ENV_FILE",
    ):
        env.pop(key, None)
    return env


def _run_drill(
    tmp_path: Path,
    env: dict[str, str],
    backup: Path,
    *,
    via_compose: bool = False,
    **extra: str,
) -> DrillRun:
    dump = next(backup.glob("ling-*.dump"))
    run_env = dict(env)
    run_env.update(extra)
    target = (
        "ling_drill"
        if via_compose
        else "postgresql://ling:REDACTED@127.0.0.1:55432/ling_drill"
    )
    proc = subprocess.run(
        [
            "bash",
            str(DRILL_SH),
            str(dump),
            target,
        ],
        cwd=tmp_path,
        env=run_env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    return DrillRun(proc=proc, env=run_env, out=backup)


def test_drill_passes_when_media_archive_covers_refs(
    tmp_path: Path, drill_env: dict[str, str]
) -> None:
    backup = _make_backup_dir(
        tmp_path,
        media="media-20260101-000000.tar",
        refs="file:/data/media/ev_001.jpg\nfile:/data/media/ev_002.wav\n",
    )
    run = _run_drill(tmp_path, drill_env, backup)
    assert run.proc.returncode == 0, run.outputs()
    assert "media_ref 可核对 2 条，归档中缺 0 条" in run.proc.stdout


@pytest.mark.parametrize("separator", ["|", ","])
def test_drill_compares_tombstone_ids_not_formatted_dates(tmp_path, drill_env, separator):
    backup = _make_backup_dir(tmp_path, media=None, refs="")
    tombs = next(backup.glob("tombstones-*.txt"))
    manifest = next(backup.glob("manifest-*.txt"))
    digest = _sha256(tombs)
    tombs.write_text(f"mem_bbb{separator}2026-01-01 00:00:00+00\nmem_aaa{separator}\n")
    manifest.write_text(manifest.read_text().replace(digest, _sha256(tombs)))
    same = _run_drill(tmp_path, drill_env, backup)
    assert same.proc.returncode == 0, same.outputs()
    assert "备份记录 2 条，恢复后 2 条" in same.proc.stdout
    Path(drill_env["RESTORED_TOMBSTONES"]).write_text("mem_aaa\nmem_ccc\n")
    different = _run_drill(tmp_path, drill_env, backup)
    assert different.proc.returncode != 0 and "墓碑不一致" in different.proc.stderr


@pytest.mark.parametrize("table", ["users", "actor_events", "idempotency_keys", "media_evidence"])
def test_drill_cannot_skip_a_missing_table(tmp_path, drill_env, table):
    backup = _make_backup_dir(tmp_path, media=None, refs="")
    failure = {"PSQL_REFS_FAIL": "1"} if table == "media_evidence" else {"PSQL_MISSING_TABLE": table}
    run = _run_drill(tmp_path, drill_env, backup, **failure)
    assert run.proc.returncode != 0, run.outputs()
    assert table in run.proc.stderr


@pytest.mark.parametrize("field", ["tombstones_state", "dump_sha256", "media", "media_state", "keys_root"])
def test_drill_refuses_incomplete_current_manifest_before_restoring(tmp_path, drill_env, field):
    backup = _make_backup_dir(tmp_path, media="media-20260101-000000.tar", refs="")
    manifest = next(backup.glob("manifest-*.txt"))
    lines = manifest.read_text().splitlines()
    manifest.write_text("\n".join(line for line in lines if not line.startswith(field + "=")) + "\n")
    run = _run_drill(tmp_path, drill_env, backup)
    assert run.proc.returncode != 0 and "[drill] 失败" in run.proc.stderr, run.outputs()
    assert not (tmp_path / "psql.calls").exists()
    assert not (tmp_path / "pg_restore.calls").exists()


def test_drill_checks_the_original_key_even_when_stored_separately(tmp_path, drill_env):
    backup = _make_backup_dir(tmp_path, media=None, refs="")
    key = backup / "keys" / "root.key"
    original = key.rename(tmp_path / "separate.key")
    missing = _run_drill(tmp_path, drill_env, backup)
    assert missing.proc.returncode != 0 and "keys_root_sha256" in missing.proc.stderr
    key.write_bytes(b"replacement")
    changed = _run_drill(tmp_path, drill_env, backup)
    assert changed.proc.returncode != 0 and "keys_root_sha256" in changed.proc.stderr
    matched = _run_drill(tmp_path, drill_env, backup, LING_DRILL_ROOT_KEY_FILE=str(original))
    assert matched.proc.returncode == 0, matched.outputs()


def test_drill_rejects_partial_media_even_if_all_known_names_are_present(tmp_path, drill_env):
    backup = _make_backup_dir(tmp_path, media="media-20260101-000000.tar", refs="file:/data/media/ev_001.jpg\n")
    manifest = next(backup.glob("manifest-*.txt"))
    manifest.write_text(manifest.read_text().replace("media_state=present", "media_state=partial"))
    run = _run_drill(tmp_path, drill_env, backup)
    assert run.proc.returncode != 0 and "media_state=partial" in run.proc.stderr


def test_drill_checks_generated_media_against_database_digest(tmp_path, drill_env):
    digest = hashlib.sha256(b"voice").hexdigest()
    path = f"generated_media/{digest[:2]}/{digest}"
    backup = _make_backup_dir(
        tmp_path, media="media-20260101-000000.tar", refs=f"generated:{digest}:{path}\n",
    )
    missing = _run_drill(tmp_path, drill_env, backup)
    assert missing.proc.returncode != 0 and path in missing.proc.stderr
    archive = next(backup.glob("media-*.tar"))
    manifest = next(backup.glob("manifest-*.txt"))
    for content in (b"wrong", b"voice"):
        previous = _sha256(archive)
        archive.write_bytes(_tar_bytes({path: content}))
        manifest.write_text(manifest.read_text().replace(previous, _sha256(archive)))
        run = _run_drill(tmp_path, drill_env, backup)
        if content == b"wrong":
            assert run.proc.returncode != 0 and "登记摘要" in run.proc.stderr
        else:
            assert run.proc.returncode == 0, run.outputs()
            assert "生成媒体 1 条" in run.proc.stdout


def test_direct_backup_includes_generated_media_without_uploads(tmp_path, direct_env):
    (tmp_path / "direct-bin" / "tar").unlink()  # 使用系统 tar，数据库命令仍用替身。
    data = direct_env["data"]
    (data / "media").rename(data / "offline")
    (data / "generated_media").mkdir()
    (data / "generated_media" / "audio").write_bytes(b"voice")
    run = _run_backup(tmp_path, direct_env["env"])
    assert run.proc.returncode == 0, run.outputs()
    with tarfile.open(run.out / run.manifest()["media"]) as archive:
        assert archive.extractfile("generated_media/audio").read() == b"voice"
        assert "root.key" not in archive.getnames()
        assert "offline/ev_new.jpg" not in archive.getnames()


def test_drill_fails_when_media_ref_missing_from_archive(
    tmp_path: Path, drill_env: dict[str, str]
) -> None:
    """库里引用了归档里没有的文件 —— 正是"库回来了、图全丢"的形态。"""
    backup = _make_backup_dir(
        tmp_path,
        media="media-20260101-000000.tar",
        refs=(
            "file:/data/media/ev_001.jpg\n"
            "file:/data/media/ev_002.wav\n"
            "file:/data/media/ev_003.png\n"
        ),
    )
    run = _run_drill(tmp_path, drill_env, backup)
    assert run.proc.returncode != 0, run.outputs()
    assert "media/ev_003.png" in run.proc.stderr
    assert "悬空" in run.proc.stderr


def test_drill_fails_when_backup_has_no_media_but_db_has_refs(
    tmp_path: Path, drill_env: dict[str, str]
) -> None:
    backup = _make_backup_dir(
        tmp_path, media=None, refs="file:/data/media/ev_001.jpg\n"
    )
    run = _run_drill(tmp_path, drill_env, backup)
    assert run.proc.returncode != 0, run.outputs()
    assert "media=absent" in run.proc.stderr


def test_drill_degrades_to_manual_check_for_legacy_manifest(
    tmp_path: Path, drill_env: dict[str, str]
) -> None:
    """旧版备份没有 media 字段：不假装通过，给出人工核对步骤。"""
    backup = _make_backup_dir(
        tmp_path,
        media=None,
        refs="file:/data/media/ev_001.jpg\n",
        with_media_fields=False,
    )
    run = _run_drill(tmp_path, drill_env, backup)
    assert run.proc.returncode == 0, run.outputs()
    assert "人工核对" in run.proc.stdout
    assert "/data/media" in run.proc.stdout


def test_drill_rejects_dump_hash_mismatch(
    tmp_path: Path, drill_env: dict[str, str]
) -> None:
    backup = _make_backup_dir(
        tmp_path,
        media="media-20260101-000000.tar",
        refs="",
        dump_hash="0" * 64,
    )
    run = _run_drill(tmp_path, drill_env, backup)
    assert run.proc.returncode != 0, run.outputs()
    assert "dump_sha256" in run.proc.stderr


def test_drill_refuses_non_drill_target(
    tmp_path: Path, drill_env: dict[str, str]
) -> None:
    backup = _make_backup_dir(tmp_path, media=None, refs="")
    dump = next(backup.glob("ling-*.dump"))
    proc = subprocess.run(
        ["bash", str(DRILL_SH), str(dump), "postgresql://ling:x@127.0.0.1:55432/ling"],
        cwd=tmp_path,
        env=drill_env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert proc.returncode != 0
    assert "_drill" in proc.stderr
    assert (tmp_path / "psql.calls").exists() is False


def test_compose_drill_checks_media_coverage(
    tmp_path: Path, drill_env: dict[str, str]
) -> None:
    """compose 模式（默认部署的真实路径）也要做媒体覆盖检查。"""
    backup = _make_backup_dir(
        tmp_path,
        media="media-20260101-000000.tar",
        refs="file:/data/media/ev_001.jpg\nfile:/data/media/ev_002.wav\n",
    )
    restored = tmp_path / "restored-tombstones.payload"
    run = _run_drill(
        tmp_path,
        drill_env,
        backup,
        via_compose=True,
        LING_BACKUP_VIA_COMPOSE="1",
        LING_COMPOSE_PROJECT="ling-test",
        LING_COMPOSE_FILE=str(tmp_path / "compose.yaml"),
        DRILL_MODE="1",
        DRILL_RESTORED_TOMBSTONES=str(restored),
        DRILL_REFS_PAYLOAD=str(tmp_path / "refs.payload"),
    )
    assert run.proc.returncode == 0, run.outputs()
    assert "media_ref 可核对 2 条，归档中缺 0 条" in run.proc.stdout
    assert "隔离库 ling_drill" in run.proc.stdout
    # 全程只通过 compose exec 进容器，不在宿主机直连数据库。
    psql_calls = run.calls("PSQL_CALLS")
    assert psql_calls == []


def test_compose_drill_fails_on_media_gap(
    tmp_path: Path, drill_env: dict[str, str]
) -> None:
    backup = _make_backup_dir(
        tmp_path,
        media="media-20260101-000000.tar",
        refs="file:/data/media/ev_001.jpg\nfile:/data/media/gone.png\n",
    )
    restored = tmp_path / "restored-tombstones.payload"
    run = _run_drill(
        tmp_path,
        drill_env,
        backup,
        via_compose=True,
        LING_BACKUP_VIA_COMPOSE="1",
        LING_COMPOSE_PROJECT="ling-test",
        LING_COMPOSE_FILE=str(tmp_path / "compose.yaml"),
        DRILL_MODE="1",
        DRILL_RESTORED_TOMBSTONES=str(restored),
        DRILL_REFS_PAYLOAD=str(tmp_path / "refs.payload"),
    )
    assert run.proc.returncode != 0, run.outputs()
    assert "media/gone.png" in run.proc.stderr


def test_compose_drill_passes_override_and_env_file(
    tmp_path: Path, drill_env: dict[str, str]
) -> None:
    """恢复演练必须与备份/安装/运行时用**同一组** `-f` + 同一个 `--env-file`。

    演练的全部价值在于"用生产那套拓扑验证恢复"；少一个 `-f` 或读不到 env 的
    演练即使 exit 0，也不能替生产背书。
    """
    backup = _make_backup_dir(
        tmp_path,
        media="media-20260101-000000.tar",
        refs="file:/data/media/ev_001.jpg\nfile:/data/media/ev_002.wav\n",
    )
    compose = tmp_path / "compose.image.yaml"
    compose.write_text("services: {}\n", encoding="utf-8")
    override = tmp_path / "compose.ws.png.yaml"
    override.write_text("services: {}\n", encoding="utf-8")
    env_file = tmp_path / "drill.env"
    env_file.write_text("LING_APP_IMAGE=ghcr.io/qsbb/ling-api@sha256:" + "d" * 64 + "\n", encoding="utf-8")
    restored = tmp_path / "restored-tombstones.payload"

    run = _run_drill(
        tmp_path,
        drill_env,
        backup,
        via_compose=True,
        LING_BACKUP_VIA_COMPOSE="1",
        LING_COMPOSE_PROJECT="ling-test",
        LING_COMPOSE_FILE=str(compose),
        LING_COMPOSE_OVERRIDE=str(override),
        LING_COMPOSE_ENV_FILE=str(env_file),
        DRILL_MODE="1",
        DRILL_RESTORED_TOMBSTONES=str(restored),
        DRILL_REFS_PAYLOAD=str(tmp_path / "refs.payload"),
    )
    assert run.proc.returncode == 0, run.outputs()

    lines = _compose_command_lines(run.env)
    assert len(lines) >= 5, lines
    for line in lines:
        assert _compose_option_values(line, "-f") == [str(compose), str(override)], line
        assert _compose_option_values(line, "--env-file") == [str(env_file)], line


def test_compose_drill_single_file_stays_byte_compatible(
    tmp_path: Path, drill_env: dict[str, str]
) -> None:
    """只给 `LING_COMPOSE_FILE`（同目录没有 .env）→ 一个 `-f`、没有 `--env-file`。"""
    backup = _make_backup_dir(
        tmp_path,
        media="media-20260101-000000.tar",
        refs="file:/data/media/ev_001.jpg\n",
    )
    compose = tmp_path / "compose.yaml"
    compose.write_text("services: {}\n", encoding="utf-8")
    restored = tmp_path / "restored-tombstones.payload"

    run = _run_drill(
        tmp_path,
        drill_env,
        backup,
        via_compose=True,
        LING_BACKUP_VIA_COMPOSE="1",
        LING_COMPOSE_PROJECT="ling-test",
        LING_COMPOSE_FILE=str(compose),
        DRILL_MODE="1",
        DRILL_RESTORED_TOMBSTONES=str(restored),
        DRILL_REFS_PAYLOAD=str(tmp_path / "refs.payload"),
    )
    assert run.proc.returncode == 0, run.outputs()

    lines = _compose_command_lines(run.env)
    assert len(lines) >= 5, lines
    for line in lines:
        assert line.startswith(f"docker compose -p ling-test -f {compose} exec -T db "), line
        assert _compose_option_values(line, "-f") == [str(compose)], line
        assert _compose_option_values(line, "--env-file") == [], line


def test_compose_drill_rejects_missing_override(
    tmp_path: Path, drill_env: dict[str, str]
) -> None:
    """演练同样 fail closed：override 指错 → exit 2，不静默退化成主文件。"""
    backup = _make_backup_dir(
        tmp_path,
        media="media-20260101-000000.tar",
        refs="file:/data/media/ev_001.jpg\n",
    )
    compose = tmp_path / "compose.yaml"
    compose.write_text("services: {}\n", encoding="utf-8")
    restored = tmp_path / "restored-tombstones.payload"

    run = _run_drill(
        tmp_path,
        drill_env,
        backup,
        via_compose=True,
        LING_BACKUP_VIA_COMPOSE="1",
        LING_COMPOSE_PROJECT="ling-test",
        LING_COMPOSE_FILE=str(compose),
        LING_COMPOSE_OVERRIDE=str(tmp_path / "nope" / "override.yaml"),
        DRILL_MODE="1",
        DRILL_RESTORED_TOMBSTONES=str(restored),
        DRILL_REFS_PAYLOAD=str(tmp_path / "refs.payload"),
    )
    assert run.proc.returncode == 2, run.outputs()
    assert "LING_COMPOSE_OVERRIDE" in run.proc.stderr, run.proc.stderr
    # 一条 container 命令都没发：拒绝发生在任何 compose 调用之前。
    assert run.calls("DOCKER_CALLS") == []


def test_media_tar_exit_one_is_recorded_as_partial(
    tmp_path: Path, backup_env: dict[str, object]
) -> None:
    """tar exit 1（归档时有文件正在写入）不是致命错误，但必须留下 partial 痕迹。"""
    env = backup_env["env"]
    assert isinstance(env, dict)
    run = _run_backup(tmp_path, env, MEDIA_TAR_EXIT="1")
    assert run.proc.returncode == 0, run.outputs()

    manifest = run.manifest()
    assert manifest["media_state"] == "partial"
    assert manifest["media"] != "absent"
    assert (run.out / manifest["media"]).is_file()
    assert "核对 media_ref" in run.proc.stderr


# ---------------------------------------------------------------- 媒体临时文件权限窗口
#
# TASK75 #1（高危）：compose 模式的 media 段用**外层重定向**
# `docker … > "$MEDIA_TMP"` 创建 `.part`，直接模式用本机 `tar -cf file` 自建，两者在
# **整个流式传输期间**都是 `0666 & ~umask` = **0644**——而媒体就是用户的原图/原声
# （cron 路径的备份目录本来就是 0755）。task65 只收紧了根密钥那两条，媒体这条没动；
# compose 模式还多一个"`mv` 成正式名之后才 `chmod 600`"的尾部窗口。
#
# 修法：重定向挪进 `umask 077` 的子 shell **内**（文件一出生就是 0600，且子 shell 的
# 退出码仍是那条 docker/tar 的退出码），并改成"先 chmod 再 mv"。
# 下面用三路独立观察把它钉死：替身 fstat 到的"创建瞬间"、主线程紧循环、跑完的终态。

# 直接模式的 `tar` 替身：把归档写进 stdout（= `.part`），并记录 fd 3（脚本自己的
# stdout）在**启动那一刻**的权限位。用来观察 `tar -cf - … > .part` 的创建瞬间。
_TAR_MODE_SHIM = r"""#!/usr/bin/env bash
# 两种形态都支持，为的是让"改回 `tar -cf <文件>`"的回归也能落到**权限**断言上：
#   - `tar -cf - …`（修好之后的写法）→ 归档写进 stdout，记录 fd 3 的创建瞬间 mode；
#   - `tar -cf <文件> …`（旧写法）→ 自己建目标文件，记录它刚建好时的 mode。
set -u
printf 'tar %s\n' "$*" >> "${TAR_CALLS:-/dev/null}"
TARGET="-"
PREV=""
for arg in "$@"; do
  if [ "$PREV" = "-cf" ] || [ "$PREV" = "-f" ]; then
    TARGET="$arg"
  fi
  PREV="$arg"
done
if [ -n "${TAR_STALL_SECONDS:-}" ]; then
  sleep "${TAR_STALL_SECONDS}"
fi
if [ "$TARGET" = "-" ]; then
  # 模拟 NAS 的 btrfs + trimacl（见 `_tar_mode_shim` 的说明）。
  _TAR_CREATE_HOOK
  exec 3>&1
  "__PYTHON__" -c 'import os, stat, sys
try:
    st = os.fstat(3)
except OSError:
    sys.exit(0)
sys.stdout.write("%o\n" % (st.st_mode & 0o777))' >> "${TAR_STDOUT_MODE_LOG:?}" || true
  # 同 compose 的替身：再按**路径**取一次。`fstat(3)` 只在"stdout 就是 `.part`"
  # 时才有意义；写成 `tar -cf - … | cat > .part` 时 fd 3 是管道，fstat 会静默
  # 报 0600 而丢掉检测能力。路径 stat 不会——文件不在就什么都不写，用例变红。
  "__PYTHON__" -c 'import glob, os, sys
try:
    st = os.stat(glob.glob(os.environ["MEDIA_PART_GLOB"])[0])
except Exception:
    sys.exit(0)
sys.stdout.write("%o\n" % (st.st_mode & 0o777))' >> "${TAR_STDOUT_MODE_LOG:?}" || true
  /bin/cat "${DIRECT_MEDIA_PAYLOAD:?}"
else
  /bin/cat "${DIRECT_MEDIA_PAYLOAD:?}" > "$TARGET"
  # 模拟 NAS 的 btrfs + trimacl（见 `_tar_mode_shim` 的说明）。
  _TAR_CREATE_HOOK
  "__PYTHON__" -c 'import os, stat, sys
try:
    st = os.stat(sys.argv[1])
except OSError:
    sys.exit(0)
sys.stdout.write("%o\n" % (st.st_mode & 0o777))' "$TARGET" >> "${TAR_STDOUT_MODE_LOG:?}" || true
fi
exit 0
""".replace("__PYTHON__", _PYTHON)

# 直接模式 `tar` 替身的"创建瞬间"钩子：默认是空操作（下面两个 `.part` 用例按宿主
# 文件系统的真实行为观察）；NAS 用例把它换成"模拟 btrfs + trimacl 建出 0700"。
_TAR_CREATE_HOOK = ":"
_DOCKER_CREATE_HOOK = ":"

def _docker_fake(create_hook: str = _DOCKER_CREATE_HOOK) -> str:
    """按 ``create_hook`` 生成一份 compose 模式的 ``docker`` 替身脚本。"""
    return _DOCKER_FAKE_TEMPLATE.replace("_DOCKER_CREATE_HOOK", create_hook)


# 默认（空操作钩子）的成品替身：模板里的占位符必须在这里被替换掉，否则生成出来的
# 脚本里那一行就是一条不存在的命令（`_DOCKER_CREATE_HOOK: command not found`）。
_DOCKER_FAKE = _docker_fake()


def _tar_mode_shim(create_hook: str = _TAR_CREATE_HOOK) -> str:
    """按 ``create_hook`` 生成一份直接模式的 ``tar`` 替身脚本。"""
    return _TAR_MODE_SHIM.replace("_TAR_CREATE_HOOK", create_hook)


def _run_backup_with(
    out: Path,
    base_env: dict[str, str],
    *args: str,
    umask_bits: str | None = None,
    **extra: str,
) -> BackupRun:
    """带**额外命令行参数**跑一次 backup.sh（``--prune-*`` / ``--dry-run`` / …）。"""
    env = dict(base_env)
    env.update(extra)
    proc = subprocess.run(
        _backup_argv(out, umask_bits) + list(args),
        cwd=out.parent,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    return BackupRun(repo=out.parent, out=out, env=env, proc=proc)


def _run_backup_watch(
    out: Path,
    base_env: dict[str, str],
    *,
    umask_bits: str | None,
    patterns: tuple[str, ...],
    **extra: str,
) -> tuple[BackupRun, list[tuple[str, int]]]:
    """跑一次 backup.sh，同时反复 ``stat`` 命中的文件（记录每一眼看到的权限位）。

    这是替身之外的第二路独立观察：替身报的是"创建瞬间"，这里报的是"存续期间的每一眼"。

    **关于"漏采样"（独立 QA 的 flaky 报告）**：`chmod 600` 之后 `mv` 成正式名，
    从 mv 到进程退出只有 ~25 ms（实测 21–30 ms），而一次循环的实际开销是 ~13 ms
    （`glob` 两次 + 若干 `stat` + `sleep`，不是名义上的 2 ms），所以一个 25 ms 的
    窗口里只落得进 **2–3 个采样点**。进程一旦被调度走（负载下的常态）让某一个
    采样点晚个二十几毫秒，就会整段跳过窗口——正式名一次都没被看到，`observed` 里
    就没有以 `media-` 开头的条目，断言 `final_modes == {0o600}` 拿到的正是空集
    `set()`。**这是观察手段的采样问题，不是文件被写成了 0644**：替身记录的创建
    瞬间仍然是 600，终态 `stat` 也仍然是 0600。

    所以这里做两件事，都不靠"多转几圈碰运气"：
    1. 采样点之间记录**实际间隔**，并把最长的那个间隔交回用例——它能区分
       "没采到"与"不存在可采的坏状态"；
    2. 进程退出后**再补一次**终态采样（这时文件已定稿，不可能再变）。
    真正证明"mv 之后没有 0644 窗口"的是替身在 mv 之前打的那行按路径 stat
    （见 `_DOCKER_FAKE` / `_TAR_MODE_SHIM` 里的 `MEDIA_PART_GLOB`），
    这一路只是补充。
    """
    env = dict(base_env)
    env.update(extra)
    proc = subprocess.Popen(
        _backup_argv(out, umask_bits),
        cwd=out.parent,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    observed: list[tuple[str, int]] = []
    longest_gap = 0.0
    last_sample_at = time.monotonic()

    def _sample() -> None:
        for pattern in patterns:
            for path in out.glob(pattern):
                try:
                    observed.append((path.name, path.stat().st_mode & 0o777))
                except OSError:  # 刚好被 mv / 清理掉
                    continue

    try:
        while proc.poll() is None:
            now = time.monotonic()
            longest_gap = max(longest_gap, now - last_sample_at)
            last_sample_at = now
            _sample()
            time.sleep(0.002)
        stdout, stderr = proc.communicate(timeout=120)
        _sample()  # 终态补采：定稿之后不可能再变，这一次不会再"错过"
    finally:
        if proc.poll() is None:  # pragma: no cover - 只在卡死时触发
            proc.kill()
            proc.communicate()
    return (
        BackupRun(
            repo=out.parent,
            out=out,
            env=env,
            proc=subprocess.CompletedProcess(
                args=[str(BACKUP_SH), str(out)],
                returncode=proc.returncode,
                stdout=stdout,
                stderr=stderr,
            ),
        ),
        observed,
        longest_gap,
    )


def _read_octal_log(path: Path) -> set[str]:
    """替身写下的"权限位"日志（每行一个八进制串）。"""
    if not path.exists():
        return set()
    return {line.strip() for line in path.read_text(encoding="utf-8").splitlines() if line}


def _assert_sampled_no_group_other(
    observed: list[tuple[str, int]],
    *,
    prefix: str,
    what: str,
    longest_gap: float,
    window_hint: str,
) -> None:
    """断言轮询到的、以 ``prefix`` 开头的每一眼都 ``mode & 0o077 == 0``。

    判据与替身那一路一致：**不是**"恰好 0600"（NAS 的 btrfs + trimacl 给 0700，
    同样安全，见 `GROUP_OTHER_BITS` 上方的说明）；umask 077→022 的变异给 0644，
    `0o644 & 0o077 != 0`，照样红。

    漏采样要能被**区分**出来，而不是伪装成"权限坏了"：窗口里一个采样点都没落下时
    给出的是"这一路没采到"的诊断（连同实测最长采样间隔），而不是让权限集合断言
    直接撞上一个空集 ``set()``。
    """
    modes = {mode for name, mode in observed if name.startswith(prefix)}
    assert modes, (
        f"轮询这一路在{what}的存续窗口里一次都没落下采样点（实测最长采样间隔 "
        f"{longest_gap * 1000:.1f} ms；{window_hint}）。这是**观察手段的漏采样**，"
        "不是权限异常——证明权限的是替身记录的那一路，见用例①。"
    )
    _assert_modes_no_group_other(modes, f"轮询到的{what}中间态")


def test_compose_media_part_is_created_0600_and_mv_keeps_it(
    tmp_path: Path, backup_env: dict[str, object]
) -> None:
    """compose 模式：`.part` **创建瞬间 group/other 位为 0**（ext4 上是 0600，
    NAS 的 btrfs + trimacl 上是 0700），mv 后正式名是显式 chmod 过的 0600。

    前置条件是 umask 022（否则 0644 这个回归点根本不会出现）。
    """
    env = backup_env["env"]
    assert isinstance(env, dict)
    mode_log = tmp_path / "media-create-mode.log"
    out = tmp_path / "backup-out"
    out.mkdir()

    run, observed, longest_gap = _run_backup_watch(
        out,
        env,
        umask_bits="022",
        patterns=(".media-*.tar.part", "media-*.tar"),
        DOCKER_STDOUT_MODE_LOG=str(mode_log),
        # 宿主侧 `.part` 的**确切路径**：替身在 mv 之前按路径 stat 它（见 _DOCKER_FAKE）。
        MEDIA_PART_GLOB=str(out / ".media-*.tar.part"),
        MEDIA_STALL_SECONDS="0.3",
    )
    assert run.proc.returncode == 0, run.outputs()
    manifest = run.manifest()
    media_name = manifest["media"]

    # ① 创建瞬间（替身在 docker 启动那一刻 stat 脚本的 stdout / 重定向目标）：
    #    group/other 位必须是 0。**这一路是确定性的**——替身是写 `.part` 的那一方，
    #    它 stat 的时候文件一定已经存在，且此后只会被 chmod 收紧、不会再变宽。
    #    注意断言的是 `mode & 0o077 == 0` 而不是精确 0600：NAS 的 btrfs + trimacl
    #    给 0700（见 GROUP_OTHER_BITS 上方的说明）。umask 077→022 的变异会让它变成
    #    0644，这里照样红。
    created = _read_octal_log(mode_log)
    _assert_modes_no_group_other(created, "compose 模式的媒体 .part")

    # ② 轮询：`.part` 存续期间的每一眼、以及正式名的每一眼，group/other 位都必须为 0。
    #    这一路是**补充**观察：mv→退出只有 ~25 ms，负载下可能整段错过，所以漏采样
    #    单独诊断（见 _assert_sampled_no_group_other），不把"没采到"报成"权限坏了"。
    _assert_sampled_no_group_other(
        observed,
        prefix=".media-",
        what=".part",
        longest_gap=longest_gap,
        window_hint=".part 存续期较长，正常不会漏",
    )
    _assert_sampled_no_group_other(
        observed,
        prefix="media-",
        what="正式名",
        longest_gap=longest_gap,
        window_hint="mv 到进程退出之间只有约 25 ms",
    )

    # ③ 终态：正式名 0600，且**成功路径不留 .part**。
    assert (out / media_name).stat().st_mode & 0o777 == 0o600
    assert run.leftovers() == []

    # ④ umask 077 **没有泄漏**：同一份备份里的 manifest / tombstones 仍按既有口径
    #    是 0644（收紧媒体不该顺手改掉其它产物的权限，否则运维脚本可能突然读不到）。
    manifest_path = out / f"manifest-{media_name[len('media-'):-len('.tar')]}.txt"
    assert manifest_path.is_file(), sorted(p.name for p in out.iterdir())
    assert manifest_path.stat().st_mode & 0o777 == 0o644
    tombs = out / manifest["tombstones"]
    assert tombs.stat().st_mode & 0o777 == 0o644


def test_direct_mode_media_part_is_created_0600(
    tmp_path: Path, direct_env: dict[str, object]
) -> None:
    """直接模式：`( umask 077; tar -cf - … > .part )` 同样创建瞬间 group/other 位为 0。

    直接模式原来用 `tar -cf "$MEDIA_TMP"` 自建文件，权限 `0666 & ~umask` = 0644，
    而且**没有** `tar -tf` 完整性兜底，这里连成功路径一起验。
    """
    env = dict(direct_env["env"])  # type: ignore[arg-type]
    shim_dir = tmp_path / "tar-bin"
    shim_dir.mkdir()
    _write_executable(shim_dir / "tar", _tar_mode_shim())
    payload = tmp_path / "direct-media.tar"
    payload.write_bytes(_tar_bytes({"media/ev_new.jpg": b"new-jpeg-bytes"}))

    mode_log = tmp_path / "tar-create-mode.log"
    out = tmp_path / "backup-out"
    out.mkdir()

    run, observed, longest_gap = _run_backup_watch(
        out,
        env,
        umask_bits="022",
        patterns=(".media-*.tar.part", "media-*.tar"),
        PATH=f"{shim_dir}{os.pathsep}{env['PATH']}",
        TAR_STDOUT_MODE_LOG=str(mode_log),
        # 同 compose：替身在 mv 之前按路径 stat `.part`（见 _TAR_MODE_SHIM）。
        MEDIA_PART_GLOB=str(out / ".media-*.tar.part"),
        DIRECT_MEDIA_PAYLOAD=str(payload),
        TAR_STALL_SECONDS="0.3",
    )
    assert run.proc.returncode == 0, run.outputs()
    assert run.calls("TAR_CALLS"), "tar 替身没被调用，用例没测到东西"

    created = _read_octal_log(mode_log)
    _assert_modes_no_group_other(created, "直接模式媒体 .part")
    _assert_sampled_no_group_other(
        observed,
        prefix=".media-",
        what=".part",
        longest_gap=longest_gap,
        window_hint=".part 存续期较长，正常不会漏",
    )
    _assert_sampled_no_group_other(
        observed,
        prefix="media-",
        what="正式名",
        longest_gap=longest_gap,
        window_hint="mv 到进程退出之间只有约 25 ms",
    )

    media_name = run.manifest()["media"]
    assert media_name != "absent"
    assert (out / media_name).stat().st_mode & 0o777 == 0o600
    # umask 077 没有泄漏：manifest 仍是 0644。
    assert next(out.glob("manifest-*.txt")).stat().st_mode & 0o777 == 0o644
    assert run.leftovers() == []


# 同一个 NAS 模拟，但按**文件描述符**改：`cat` 替身不知道重定向目标叫什么，只知道
# 它是 fd 3（`exec 3>&1` 复制到的那个 fd）。`os.fchmod(3, 0o700)` 改的正是它。
_NAS_TRIMACL_FD_HOOK = (
    '"__PYTHON__" -c \'import os; os.fchmod(3, 0o700)\' 2>/dev/null || true'
).replace("__PYTHON__", _PYTHON)


def _nas_trimacl_create_hook(*paths: str) -> str:
    """模拟 NAS（btrfs + Synology ``trimacl``）的文件创建语义：**恒为 0700**。

    真 Docker 验证（`shots/docker-real/DOCKER-REAL.md` §5 #3）实测：在 NAS 的
    `/vol2` 上，`umask 077` 得 700、`umask 022` 也得 700、`mkdir` 得 700——也就是说
    **创建权限与 umask 无关**，`0666 & ~umask` 这条公式在那儿不成立。

    这里用桩把这套语义搬进测试：把 ``paths`` 里已存在的文件 chmod 成 0700（替换
    "创建"这一步的效果）。替身随后记录的"创建瞬间 mode"因此就是 0700，与 ext4
    上的 0600 只差 owner 的 x 位——group/other 位仍是 0，安全性质完全相同。
    """
    # 调用方传进来的就是 shell 片段本身（含 `$VAR` / `${VAR:?}` 之类的展开），
    # 所以这里**不能**再加引号——再加就成了字面量 `""${MEDIA_PART_GLOB}""`。
    hook = f"chmod 700 {' '.join(paths)} 2>/dev/null || true"
    return hook


def test_compose_media_part_nas_btrfs_0700_is_also_safe(
    tmp_path: Path, backup_env: dict[str, object]
) -> None:
    """NAS 行为也被接受：`.part` 创建瞬间是 **0700**（btrfs + trimacl）时用例必须**绿**。

    这条是给"将来真在 NAS 上跑这套测试"的保险。NAS 上 `umask 077` 建文件得 0700
    （不是 ext4 的 0600），旧断言 `created == {"600"}` 会红成假失败。安全要保证的
    从来不是"恰好 0600"，而是 `mode & 0o077 == 0`——0700 满足它，所以这里必须过。

    做法：docker 替身在 `.part` 建好之后、记录权限之前，把它 chmod 成 0700（模拟
    NAS 的创建语义）。断言仍走与真实用例**同一套** `_assert_modes_no_group_other`
    / `_assert_sampled_no_group_other`，所以它同时证明了"放宽后的断言确实接受 0700"。
    """
    env = backup_env["env"]
    assert isinstance(env, dict)
    shim_dir = tmp_path / "bin-nas"
    shim_dir.mkdir()
    _write_executable(
        shim_dir / "docker",
        _docker_fake(_nas_trimacl_create_hook("$MEDIA_PART_GLOB")),
    )
    mode_log = tmp_path / "media-create-mode-nas.log"
    out = tmp_path / "backup-out"
    out.mkdir()

    run, observed, longest_gap = _run_backup_watch(
        out,
        env,
        umask_bits="022",
        patterns=(".media-*.tar.part", "media-*.tar"),
        PATH=f"{shim_dir}{os.pathsep}{env['PATH']}",
        DOCKER_STDOUT_MODE_LOG=str(mode_log),
        MEDIA_PART_GLOB=str(out / ".media-*.tar.part"),
        MEDIA_STALL_SECONDS="0.3",
    )
    assert run.proc.returncode == 0, run.outputs()

    # 自证"这次真的模拟到了 NAS 语义"：替身记录到的创建瞬间必须是 700。
    # 若桩没生效（还是宿主真实的 600），下面的断言就变成了在测 ext4，用例没意义。
    created = _read_octal_log(mode_log)
    assert created == {"700"}, (
        f"NAS 模拟没生效：替身记录到的创建瞬间是 {sorted(created) or ['<未观察到>']}，"
        "应为 700（btrfs + trimacl）。这条自证不成立时用例没有测到 NAS 行为。"
    )
    _assert_modes_no_group_other(created, "NAS 上的媒体 .part")

    # 轮询这一路同理：`.part` 存续期间（桩在 docker 启动时就把它改成 0700 了）与
    # 正式名（显式 `chmod 600` 之后）都必须 group/other 位为 0。
    _assert_sampled_no_group_other(
        observed,
        prefix=".media-",
        what=".part",
        longest_gap=longest_gap,
        window_hint=".part 存续期较长，正常不会漏",
    )
    _assert_sampled_no_group_other(
        observed,
        prefix="media-",
        what="正式名",
        longest_gap=longest_gap,
        window_hint="mv 到进程退出之间只有约 25 ms",
    )

    # 正式产物不受影响：脚本显式 `chmod 600`，与 umask / 文件系统无关，所以这条
    # 仍然精确断言 0600——NAS 上也必须成立。
    media_name = run.manifest()["media"]
    assert (out / media_name).stat().st_mode & 0o777 == 0o600
    assert run.leftovers() == []


def test_direct_mode_media_part_nas_btrfs_0700_is_also_safe(
    tmp_path: Path, direct_env: dict[str, object]
) -> None:
    """直接模式同上：`tar` 替身模拟 btrfs + trimacl 建出 **0700** 的 `.part`，用例必须绿。

    与 compose 那条对称：证明直接模式的 `.part` 断言在 NAS 的 0700 下也成立，而
    `mv` + `chmod 600` 之后的正式名仍是精确 0600。
    """
    env = dict(direct_env["env"])  # type: ignore[arg-type]
    shim_dir = tmp_path / "tar-bin-nas"
    shim_dir.mkdir()
    _write_executable(
        shim_dir / "tar",
        _tar_mode_shim(_nas_trimacl_create_hook("${MEDIA_PART_GLOB:?}")),
    )
    payload = tmp_path / "direct-media.tar"
    payload.write_bytes(_tar_bytes({"media/ev_new.jpg": b"new-jpeg-bytes"}))

    mode_log = tmp_path / "tar-create-mode-nas.log"
    out = tmp_path / "backup-out"
    out.mkdir()

    run, observed, longest_gap = _run_backup_watch(
        out,
        env,
        umask_bits="022",
        patterns=(".media-*.tar.part", "media-*.tar"),
        PATH=f"{shim_dir}{os.pathsep}{env['PATH']}",
        TAR_STDOUT_MODE_LOG=str(mode_log),
        MEDIA_PART_GLOB=str(out / ".media-*.tar.part"),
        DIRECT_MEDIA_PAYLOAD=str(payload),
        TAR_STALL_SECONDS="0.3",
    )
    assert run.proc.returncode == 0, run.outputs()
    assert run.calls("TAR_CALLS"), "tar 替身没被调用，用例没测到东西"

    created = _read_octal_log(mode_log)
    assert created == {"700"}, (
        f"NAS 模拟没生效：直接模式替身记录到的创建瞬间是 "
        f"{sorted(created) or ['<未观察到>']}，应为 700（btrfs + trimacl）"
    )
    _assert_modes_no_group_other(created, "NAS 上的直接模式媒体 .part")

    _assert_sampled_no_group_other(
        observed,
        prefix=".media-",
        what=".part",
        longest_gap=longest_gap,
        window_hint=".part 存续期较长，正常不会漏",
    )
    _assert_sampled_no_group_other(
        observed,
        prefix="media-",
        what="正式名",
        longest_gap=longest_gap,
        window_hint="mv 到进程退出之间只有约 25 ms",
    )

    media_name = run.manifest()["media"]
    assert (out / media_name).stat().st_mode & 0o777 == 0o600
    assert run.leftovers() == []


def test_keys_tmp_nas_btrfs_0700_is_also_safe(
    tmp_path: Path, direct_env: dict[str, object]
) -> None:
    """根密钥临时文件同理：直接模式 `KEYS_TMP` 创建瞬间是 **0700** 时必须**绿**。

    `cat` 替身在被调用时把目标文件 chmod 成 0700（模拟 NAS 的 btrfs + trimacl），
    随后记录的"创建瞬间 mode"就是 700；`_assert_modes_no_group_other` 必须接受它。
    正式产物 `keys/root.key` 走显式 `chmod 600`，仍精确断言 0600。
    """
    env = direct_env["env"]
    assert isinstance(env, dict)
    source_key = Path(str(direct_env["data"])) / "root.key"

    shim_dir = tmp_path / "cat-bin-nas"
    shim_dir.mkdir()
    _write_executable(
        shim_dir / "cat",
        _CAT_MODE_SHIM.replace(
            "exec 3>&1\n",
            "exec 3>&1\n" + _NAS_TRIMACL_FD_HOOK + "\n",
        ),
    )
    mode_log = tmp_path / "cat-modes-nas.log"

    out = tmp_path / "backup-out"
    out.mkdir()
    # 直接模式的 tar 替身必然失败（exit 2），密钥步骤在它之前——正好只有密钥可观察。
    run = _run_backup_in(
        out,
        env,
        umask_bits="022",
        PATH=f"{shim_dir}{os.pathsep}{env['PATH']}",
        CAT_MODE_LOG=str(mode_log),
        CAT_STALL_SECONDS="0.2",
    )
    assert run.proc.returncode == 5, run.outputs()

    tmp_modes = {
        mode for target, mode in _mode_records(mode_log) if target == str(source_key)
    }
    # 自证：桩确实把创建瞬间改成了 700（否则这里测的还是宿主文件系统）。
    assert tmp_modes == {"700"}, (
        f"NAS 模拟没生效：KEYS_TMP 创建瞬间是 {sorted(tmp_modes) or ['<未观察到>']}，"
        "应为 700（btrfs + trimacl）"
    )
    _assert_modes_no_group_other(tmp_modes, "NAS 上的 KEYS_TMP")
    assert run.leftovers() == []


# ---------------------------------------------------------------- 保留/轮转策略
#
# TASK75 #2：媒体是**全量**副本，每天一份线性累积，默认"永不删除"最终会撑满磁盘。
# 但"自动删备份"是唯一会毁数据的操作，所以：
#   - 不给 `--prune-keep` 时**一行都不删**（默认行为与历史版本逐字节一致）；
#   - 只删「dump + manifest + tombstones + media 齐全且 manifest 可解析」的组合；
#   - 孤儿文件、缺 manifest/缺产物/旧格式 manifest 一律不动并告警；
#   - `keys/root.key` **永不**在删除范围内（F1 的红线：宁可留垃圾，绝不删历史密钥）；
#   - 幂等：重复跑不重复删、不报错；`--dry-run` 只打印计划不动盘。

SEED_STAMPS = ["20200101-043000", "20200102-043000", "20200103-043000", "20200104-043000"]


def _seed_group(
    out: Path,
    stamp: str,
    *,
    with_media: bool = True,
    key_body: bytes = PREVIOUS_KEY_BODY.encode("utf-8"),
    tombstones_body: str | None = None,
    tombstones_state: str = "ok",
    write_tombstones: bool = True,
) -> None:
    """在备份目录里造一份"完整组合"（dump + manifest + tombstones + media + keys）。

    ``tombstones_body=None``（默认）造非空墓碑；``""`` 造**零撤回**的 0 字节墓碑
    （合法产物）；``write_tombstones=False`` 造"manifest 声称有墓碑、文件却不在"
    的不完整组；``tombstones_state`` 用来造墓碑导出失败（FAILED）的组。
    """
    out.mkdir(parents=True, exist_ok=True)
    dump = out / f"ling-{stamp}.dump"
    dump.write_bytes(f"PGDMP-seed-{stamp}\n".encode())
    tombs = out / f"tombstones-{stamp}.txt"
    body = f"mem_{stamp}\n" if tombstones_body is None else tombstones_body
    if write_tombstones:
        tombs.write_text(body, encoding="utf-8")
    keys = out / "keys"
    keys.mkdir(exist_ok=True)
    key = keys / "root.key"
    key.write_bytes(key_body)
    key.chmod(0o600)

    lines = [
        f"created_at={stamp}",
        "mode=compose",
        f"dump=ling-{stamp}.dump",
        f"dump_sha256={_sha256(dump)}",
        f"tombstones=tombstones-{stamp}.txt",
        f"tombstones_state={tombstones_state}",
        f"tombstones_sha256={_sha256(tombs) if tombs.is_file() else '-'}",
        "keys_root=present",
        "keys_root_file=keys/root.key",
        "keys_root_source=file",
        f"keys_root_sha256={_sha256(key)}",
        "keys_env_set=false",
    ]
    if with_media:
        media = out / f"media-{stamp}.tar"
        media.write_bytes(_tar_bytes({f"media/ev_{stamp}.jpg": b"jpeg-bytes"}))
        lines += [
            f"media=media-{stamp}.tar",
            "media_state=present",
            f"media_sha256={_sha256(media)}",
        ]
    else:
        lines += ["media=absent", "media_state=absent", "media_sha256=-"]
    (out / f"manifest-{stamp}.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")


def _stamps(out: Path) -> list[str]:
    """目录里现有 manifest 的 stamp（升序）。"""
    return sorted(p.name[len("manifest-") : -len(".txt")] for p in out.glob("manifest-*.txt"))


def _manifest_fields(out: Path, stamp: str) -> dict[str, str]:
    """解析指定组的 manifest。

    不能用 ``BackupRun.manifest()``：轮转跑完之后目录里通常不止一份 manifest。
    """
    text = (out / f"manifest-{stamp}.txt").read_text(encoding="utf-8")
    return dict(line.split("=", 1) for line in text.splitlines() if "=" in line)


def _snapshot_tree(root: Path) -> dict[str, bytes]:
    """整个目录的逐字节快照（用来断言"一个字节都没动"）。"""
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def test_prune_keep_three_deletes_only_oldest_two(
    tmp_path: Path, backup_env: dict[str, object]
) -> None:
    """4 份历史 + 本次新备份 = 5 份完整组合；keep 3 → 只删最旧 2 份。"""
    env = backup_env["env"]
    assert isinstance(env, dict)
    out = tmp_path / "backup-out"
    for stamp in SEED_STAMPS:
        _seed_group(out, stamp)
    before = _snapshot_tree(out)

    run = _run_backup_with(out, env, "--prune-keep", "3")
    assert run.proc.returncode == 0, run.outputs()

    stamps = _stamps(out)
    assert len(stamps) == 3, stamps
    assert stamps[:2] == SEED_STAMPS[2:], stamps  # 剩下最新两份历史
    assert stamps[2] > SEED_STAMPS[3], stamps  # 加上本次这份
    assert "轮转：已删除组" in run.proc.stdout

    # 删掉的那两份：四件产物（dump/tombstones/media/manifest）全部消失。
    for gone in SEED_STAMPS[:2]:
        for name in (
            f"ling-{gone}.dump",
            f"tombstones-{gone}.txt",
            f"media-{gone}.tar",
            f"manifest-{gone}.txt",
        ):
            assert not (out / name).exists(), f"{name} 应该被删掉"
    # 保留的那组逐字节不变。
    for kept in SEED_STAMPS[2:]:
        for name in (
            f"ling-{kept}.dump",
            f"tombstones-{kept}.txt",
            f"media-{kept}.tar",
            f"manifest-{kept}.txt",
        ):
            assert (out / name).read_bytes() == before[name], f"{name} 被改写了"
    # keys/root.key 不动（内容已被本次归档替换成"今天这把"，但文件必须在、必须 0600）。
    key = out / "keys" / "root.key"
    assert key.is_file()
    assert key.stat().st_mode & 0o777 == 0o600
    assert key.read_text(encoding="utf-8") == ROOT_KEY_BODY
    assert [p.name for p in (out / "keys").iterdir()] == ["root.key"]
    assert run.leftovers() == []


def test_prune_counts_zero_retraction_empty_tombstones_as_complete(
    tmp_path: Path, backup_env: dict[str, object]
) -> None:
    """零撤回（tombstones 0 字节 + state=ok）是合法产物，`keep N` 收敛到 N 份。

    回归点：旧实现 `group_problem()` 用 `[[ ! -s ... ]]` 判墓碑，把"查询成功但
    没有撤回记录"的 0 字节清单当成"缺产物"，于是零撤回部署上所有组都被跳过，
    `--prune-keep` 完全空转。这里让 3 份历史 + 本次都是 0 字节墓碑，keep 2
    必须真的删到只剩 2 份。
    """
    env = backup_env["env"]
    assert isinstance(env, dict)
    out = tmp_path / "backup-out"
    empty_tombstones = tmp_path / "empty-tombstones.payload"
    empty_tombstones.write_bytes(b"")
    for stamp in SEED_STAMPS[:3]:
        _seed_group(out, stamp, tombstones_body="")

    run = _run_backup_with(
        out,
        env,
        "--prune-keep",
        "2",
        TOMBSTONES_PSQL_PAYLOAD=str(empty_tombstones),
    )
    assert run.proc.returncode == 0, run.outputs()

    # 完整组合 = 3 份历史 + 本次；keep 2 → 删最旧两份，剩最新历史 + 本次。
    stamps = _stamps(out)
    assert len(stamps) == 2, stamps
    assert stamps[0] == SEED_STAMPS[2], stamps
    assert stamps[1] > SEED_STAMPS[2], stamps

    # 本次备份本身确实是"零撤回组"（0 字节墓碑 + state=ok），不是靠非空清单过的。
    manifest = _manifest_fields(out, stamps[1])
    assert manifest["tombstones_state"] == "ok"
    new_tombstones = out / manifest["tombstones"]
    assert new_tombstones.is_file()
    assert new_tombstones.stat().st_size == 0
    # 历史种子组也是 0 字节墓碑。
    assert (out / f"tombstones-{SEED_STAMPS[2]}.txt").stat().st_size == 0

    # 被删的两组：四件产物全部消失；保留的那组没被动。
    for gone in SEED_STAMPS[:2]:
        for name in (
            f"ling-{gone}.dump",
            f"tombstones-{gone}.txt",
            f"media-{gone}.tar",
            f"manifest-{gone}.txt",
        ):
            assert not (out / name).exists(), f"{name} 应该被删掉"
    assert f"轮转：已删除组 {SEED_STAMPS[0]}" in run.proc.stdout
    assert "跳过组" not in run.proc.stderr
    assert (out / "keys" / "root.key").is_file()
    assert run.leftovers() == []


def test_prune_skips_group_when_tombstone_file_is_missing(
    tmp_path: Path, backup_env: dict[str, object]
) -> None:
    """0 字节墓碑合法，但**文件缺失**仍是不完整组：整组不动 + 告警。"""
    env = backup_env["env"]
    assert isinstance(env, dict)
    out = tmp_path / "backup-out"
    missing_stamp = SEED_STAMPS[0]
    _seed_group(out, missing_stamp, tombstones_body="")
    (out / f"tombstones-{missing_stamp}.txt").unlink()

    _seed_group(out, SEED_STAMPS[1])
    untouched = {
        name: (out / name).read_bytes()
        for name in (
            f"ling-{missing_stamp}.dump",
            f"media-{missing_stamp}.tar",
            f"manifest-{missing_stamp}.txt",
        )
    }

    run = _run_backup_with(out, env, "--prune-keep", "1")
    assert run.proc.returncode == 0, run.outputs()

    # 缺墓碑文件的组：告警点名 + 一个文件都没动（连 manifest 都还在）。
    assert f"跳过组 {missing_stamp}" in run.proc.stderr
    assert "不存在" in run.proc.stderr
    for name, payload in untouched.items():
        assert (out / name).read_bytes() == payload, f"{name} 被动过"
    assert not (out / f"tombstones-{missing_stamp}.txt").exists()
    # 合格组（seed2）被 keep=1 删掉，本次 + 不完整组留下。
    assert not (out / f"manifest-{SEED_STAMPS[1]}.txt").exists()
    assert len(_stamps(out)) == 2, _stamps(out)
    assert "轮转：已删除组" in run.proc.stdout


def test_prune_skips_group_with_failed_tombstone_state(
    tmp_path: Path, backup_env: dict[str, object]
) -> None:
    """`tombstones_state=FAILED` 的组即使墓碑文件缺失也**不参与轮转**（不删+告警）。"""
    env = backup_env["env"]
    assert isinstance(env, dict)
    out = tmp_path / "backup-out"
    failed_stamp = SEED_STAMPS[0]
    # 真实失败路径会删掉墓碑文件，这里按同样形态造：manifest 记 FAILED、文件不在。
    _seed_group(
        out,
        failed_stamp,
        tombstones_state="FAILED",
        write_tombstones=False,
    )
    _seed_group(out, SEED_STAMPS[1])
    untouched = {
        name: (out / name).read_bytes()
        for name in (
            f"ling-{failed_stamp}.dump",
            f"media-{failed_stamp}.tar",
            f"manifest-{failed_stamp}.txt",
        )
    }

    run = _run_backup_with(out, env, "--prune-keep", "1")
    assert run.proc.returncode == 0, run.outputs()

    assert f"跳过组 {failed_stamp}" in run.proc.stderr
    assert "墓碑导出状态是 FAILED" in run.proc.stderr
    for name, payload in untouched.items():
        assert (out / name).read_bytes() == payload, f"{name} 被动过"
    assert not (out / f"manifest-{SEED_STAMPS[1]}.txt").exists()
    assert len(_stamps(out)) == 2, _stamps(out)


def test_prune_still_rejects_zero_byte_dump(
    tmp_path: Path, backup_env: dict[str, object]
) -> None:
    """放宽空墓碑不能顺手放宽 dump：0 字节 dump 仍是坏组，必须跳过且不删。"""
    env = backup_env["env"]
    assert isinstance(env, dict)
    out = tmp_path / "backup-out"
    broken_stamp = SEED_STAMPS[0]
    _seed_group(out, broken_stamp, tombstones_body="")
    (out / f"ling-{broken_stamp}.dump").write_bytes(b"")

    _seed_group(out, SEED_STAMPS[1])
    run = _run_backup_with(out, env, "--prune-keep", "1")
    assert run.proc.returncode == 0, run.outputs()

    assert f"跳过组 {broken_stamp}" in run.proc.stderr
    assert "dump" in run.proc.stderr and "不存在或为空" in run.proc.stderr
    # 坏组的文件一律不动（空 dump 也保留，等人工判断）。
    assert (out / f"ling-{broken_stamp}.dump").exists()
    assert (out / f"manifest-{broken_stamp}.txt").exists()
    assert (out / f"media-{broken_stamp}.tar").exists()
    # 合格组 seed2 被删，剩坏组 + 本次。
    assert not (out / f"manifest-{SEED_STAMPS[1]}.txt").exists()
    assert len(_stamps(out)) == 2, _stamps(out)


def test_prune_never_enabled_by_default_deletes_nothing(
    tmp_path: Path, backup_env: dict[str, object]
) -> None:
    """不给 `--prune-keep` 时**一份都不删**（默认行为必须与历史版本一致）。"""
    env = backup_env["env"]
    assert isinstance(env, dict)
    out = tmp_path / "backup-out"
    for stamp in SEED_STAMPS:
        _seed_group(out, stamp)
    before = _snapshot_tree(out)

    run = _run_backup_in(out, env)
    assert run.proc.returncode == 0, run.outputs()
    assert len(_stamps(out)) == len(SEED_STAMPS) + 1, _stamps(out)
    for name, payload in before.items():
        if name.startswith("keys/"):
            # `keys/root.key` 是**备份本身**每次都会覆盖的（没有日期戳，见文件头），
            # 与轮转无关；这里只断言"轮转没有动历史产物"。
            continue
        assert (out / name).read_bytes() == payload, f"默认路径动了历史产物: {name}"
    assert "轮转" not in run.proc.stdout
    assert "轮转" not in run.proc.stderr


def test_prune_dry_run_prints_plan_and_touches_nothing(
    tmp_path: Path, backup_env: dict[str, object]
) -> None:
    """`--dry-run`：只打印计划，不备份、不建锁、不删任何东西。"""
    env = backup_env["env"]
    assert isinstance(env, dict)
    out = tmp_path / "backup-out"
    for stamp in SEED_STAMPS:
        _seed_group(out, stamp)
    before = _snapshot_tree(out)

    run = _run_backup_with(out, env, "--prune-keep", "2", "--dry-run")
    assert run.proc.returncode == 0, run.outputs()

    # 一个字节都没动（也没有多出本次的 dump/manifest/media）。
    assert _snapshot_tree(out) == before
    # 计划里点名了会被删的两份最旧组合，但明确声明没删。
    assert SEED_STAMPS[0] in run.proc.stdout and SEED_STAMPS[1] in run.proc.stdout
    assert "dry-run" in run.proc.stdout
    assert "未删除任何文件" in run.proc.stdout
    # dry-run 连容器都不碰。
    assert run.calls("DOCKER_CALLS") == []


def test_prune_leaves_orphans_and_incomplete_groups_alone(
    tmp_path: Path, backup_env: dict[str, object]
) -> None:
    """孤儿产物、缺产物的组、旧格式 manifest 一律不动并告警。"""
    env = backup_env["env"]
    assert isinstance(env, dict)
    out = tmp_path / "backup-out"
    for stamp in SEED_STAMPS[:3]:
        _seed_group(out, stamp)

    # (a) 孤儿 dump：没有 manifest。
    orphan_dump = out / "ling-20190101-043000.dump"
    orphan_dump.write_bytes(b"PGDMP-orphan\n")
    # (b) manifest 在、但媒体文件被删了（不完整）。
    broken_stamp = "20200105-043000"
    _seed_group(out, broken_stamp)
    (out / f"media-{broken_stamp}.tar").unlink()
    # (c) 旧格式 manifest（没有 media 字段）：无法证明媒体齐全。
    legacy_stamp = "20200106-043000"
    _seed_group(out, legacy_stamp)
    legacy_manifest = out / f"manifest-{legacy_stamp}.txt"
    legacy_manifest.write_text(
        "\n".join(
            line
            for line in legacy_manifest.read_text(encoding="utf-8").splitlines()
            if not line.startswith("media")
        )
        + "\n",
        encoding="utf-8",
    )

    run = _run_backup_with(out, env, "--prune-keep", "1")
    assert run.proc.returncode == 0, run.outputs()

    # 孤儿与两个"看不懂"的组必须原样还在。
    assert orphan_dump.read_bytes() == b"PGDMP-orphan\n"
    assert (out / f"manifest-{broken_stamp}.txt").is_file()
    assert (out / f"ling-{broken_stamp}.dump").is_file()
    assert legacy_manifest.is_file()
    assert (out / f"ling-{legacy_stamp}.dump").is_file()
    # 3 份完整种子按 keep=1 全部被删（只留本次那份），两个"看不懂"的组各留一个
    # manifest，所以总共还剩 3 个 manifest：本次 + broken + legacy。
    assert _stamps(out)[-1] > SEED_STAMPS[3], _stamps(out)
    assert len(_stamps(out)) == 3, _stamps(out)
    for gone in SEED_STAMPS[:3]:
        assert not (out / f"manifest-{gone}.txt").exists(), gone
    # 告警要能让人一眼看出"为什么没删"。
    assert "孤儿产物" in run.proc.stderr
    assert f"跳过组 {broken_stamp}" in run.proc.stderr
    assert f"跳过组 {legacy_stamp}" in run.proc.stderr
    assert run.leftovers() == []


def test_prune_is_idempotent_and_idempotent_on_rerun(
    tmp_path: Path, backup_env: dict[str, object]
) -> None:
    """幂等：重复跑不重复删、不报错，每跑一次都收敛到 keep 份。"""
    env = backup_env["env"]
    assert isinstance(env, dict)
    out = tmp_path / "backup-out"
    for stamp in SEED_STAMPS:
        _seed_group(out, stamp)

    first = _run_backup_with(out, env, "--prune-keep", "2")
    assert first.proc.returncode == 0, first.outputs()
    after_first = set(_stamps(out))
    assert len(after_first) == 2, sorted(after_first)
    assert SEED_STAMPS[0] not in after_first and SEED_STAMPS[1] not in after_first

    # 第二次必须在**另一个**秒数上跑（STAMP 精度是秒；同秒会和上一次同名）。
    time.sleep(1.05)
    second = _run_backup_with(out, env, "--prune-keep", "2")
    assert second.proc.returncode == 0, second.outputs()
    after_second = set(_stamps(out))
    assert len(after_second) == 2, sorted(after_second)
    # 上一次保留下来的那份：没被"重复删"。
    assert len(after_second & after_first) == 1, (sorted(after_first), sorted(after_second))
    # 已经删掉的不会复活，也不会报错。
    for gone in (SEED_STAMPS[0], SEED_STAMPS[1]):
        assert not (out / f"ling-{gone}.dump").exists()
    for run in (first, second):
        assert "失败" not in run.proc.stderr
        assert "错误" not in run.proc.stderr
    assert (out / "keys" / "root.key").is_file()


def test_prune_days_adds_an_age_floor(
    tmp_path: Path, backup_env: dict[str, object]
) -> None:
    """`--prune-days D`：份数超限的组里，只有 manifest 早于 D 天的才删。

    年龄按 manifest 的 **mtime** 判（`find -mtime +D`，可移植；不依赖
    `date -d` / `date -v` / `gdate`），所以这里用 `os.utime` 造两份"很老"的组。
    """
    env = backup_env["env"]
    assert isinstance(env, dict)
    out = tmp_path / "backup-out"
    for stamp in SEED_STAMPS[:3]:
        _seed_group(out, stamp)

    very_old = time.time() - 100 * 24 * 3600
    for name in (
        f"manifest-{SEED_STAMPS[0]}.txt",
        f"ling-{SEED_STAMPS[0]}.dump",
        f"manifest-{SEED_STAMPS[1]}.txt",
        f"ling-{SEED_STAMPS[1]}.dump",
    ):
        os.utime(out / name, (very_old, very_old))

    run = _run_backup_with(out, env, "--prune-keep", "1", "--prune-days", "30")
    assert run.proc.returncode == 0, run.outputs()

    stamps = _stamps(out)
    # keep=1 把 3 份种子都划进候选，但只有"100 天前"的那两份过了年龄下限；
    # 最新那份种子（mtime 是刚才）虽然超出 keep 也**不能**删。
    assert SEED_STAMPS[0] not in stamps and SEED_STAMPS[1] not in stamps, stamps
    assert SEED_STAMPS[2] in stamps, stamps
    assert len(stamps) == 2, stamps  # 本次 + 20200103
    assert not (out / f"ling-{SEED_STAMPS[0]}.dump").exists()
    assert not (out / f"manifest-{SEED_STAMPS[0]}.txt").exists()
    assert (out / "keys" / "root.key").is_file()


@pytest.mark.parametrize(
    "args",
    [
        ("--prune-keep", "0"),
        ("--prune-keep", "-3"),
        ("--prune-keep", "abc"),
        ("--prune-keep", "1.5"),
        ("--prune-keep", ""),
        ("--prune-keep=0",),
        ("--prune-keep",),
        ("--prune-days", "0"),
        ("--prune-days", "7"),  # 单独给没有意义 → 同样 fail closed
        ("--prune-days",),
        ("--bogus-flag",),
    ],
)
def test_prune_invalid_input_fails_closed(
    tmp_path: Path, backup_env: dict[str, object], args: tuple[str, ...]
) -> None:
    """非法输入：**退出码稳定为 2**，且在任何磁盘/容器动作之前就退出。"""
    env = backup_env["env"]
    assert isinstance(env, dict)
    out = tmp_path / "backup-out"
    out.mkdir()

    run = _run_backup_with(out, env, *args)
    assert run.proc.returncode == 2, (args, run.proc.returncode, run.outputs())
    assert "用法" in run.proc.stderr
    # 没有 docker 调用、没有产物、没有锁目录残留。
    assert run.calls("DOCKER_CALLS") == []
    assert list(out.iterdir()) == []


# ---------------------------------------------------------------- 并发锁
#
# TASK75 #3：同目录并发跑两份备份会互相覆盖固定名字的产物。用可移植的 mkdir 锁
# （macOS 没有 flock(1)，脚本必须 bash 3.2 兼容）：
#   - `mkdir .backup.lock` 成功才继续；失败则打印持锁 PID + 启动时间并 exit 6；
#   - trap 里清理锁目录，**成功路径不留锁**；
#   - 锁目录里写 PID + 启动时间；PID 已不存在时告警并接管；另有 --force-unlock。


def _seed_lock(out: Path, pid: int | None, started: str = "2026-01-01 00:00:00") -> Path:
    lock = out / ".backup.lock"
    lock.mkdir(parents=True, exist_ok=True)
    if pid is not None:
        (lock / "pid").write_text(f"{pid}\n", encoding="utf-8")
    (lock / "started_at").write_text(f"{started}\n", encoding="utf-8")
    return lock


def _dead_pid() -> int:
    """一个**已经退出并被回收**的 PID（比猜一个随机大数字可靠）。"""
    proc = subprocess.Popen(["/bin/sh", "-c", "exit 0"])
    proc.wait(timeout=30)
    return proc.pid


def test_second_instance_is_rejected_while_lock_is_held(
    tmp_path: Path, backup_env: dict[str, object]
) -> None:
    """并发第二个实例被拒：exit 6，打印持锁 PID 与启动时间，且不产生任何产物。"""
    env = backup_env["env"]
    assert isinstance(env, dict)
    out = tmp_path / "backup-out"
    out.mkdir()
    _seed_lock(out, os.getpid())  # pytest 进程还活着，等价于"另一个实例在跑"

    run = _run_backup_in(out, env)
    assert run.proc.returncode == 6, (run.proc.returncode, run.outputs())
    assert f"pid={os.getpid()}" in run.proc.stderr
    assert "启动时间=2026-01-01 00:00:00" in run.proc.stderr
    assert "exit 6" in run.proc.stderr or "--force-unlock" in run.proc.stderr
    # 一步都没开始：没有 docker 调用、没有产物。
    assert run.calls("DOCKER_CALLS") == []
    assert list(out.glob("manifest-*.txt")) == []
    assert list(out.glob("ling-*.dump")) == []
    # 别人的锁不能由我们删掉（我们自己没拿到，就不该释放）。
    assert (out / ".backup.lock" / "pid").read_text(encoding="utf-8").strip() == str(
        os.getpid()
    )


def test_successful_run_leaves_no_lock_and_can_run_again(
    tmp_path: Path, backup_env: dict[str, object]
) -> None:
    """成功路径不留锁：跑完锁目录消失，紧接着再跑一次仍然成功。"""
    env = backup_env["env"]
    assert isinstance(env, dict)
    out = tmp_path / "backup-out"
    out.mkdir()

    first = _run_backup_in(out, env)
    assert first.proc.returncode == 0, first.outputs()
    assert not (out / ".backup.lock").exists(), "成功路径留下了备份锁"
    assert first.leftovers() == []

    second = _run_backup_in(out, env)
    assert second.proc.returncode == 0, second.outputs()
    assert not (out / ".backup.lock").exists()


def test_stale_lock_with_dead_pid_is_taken_over(
    tmp_path: Path, backup_env: dict[str, object]
) -> None:
    """崩溃残留锁（PID 已不存在）：告警 + 接管并继续。"""
    env = backup_env["env"]
    assert isinstance(env, dict)
    out = tmp_path / "backup-out"
    out.mkdir()
    _seed_lock(out, _dead_pid())

    run = _run_backup_in(out, env)
    assert run.proc.returncode == 0, run.outputs()
    assert "残留备份锁" in run.proc.stderr
    assert "接管" in run.proc.stderr
    assert len(list(out.glob("manifest-*.txt"))) == 1
    assert not (out / ".backup.lock").exists()


@pytest.mark.parametrize("pid_text", [None, "", "invalid", "0"])
def test_lock_without_published_pid_is_not_taken_over(
    tmp_path: Path, backup_env: dict[str, object], pid_text: str | None
) -> None:
    """A contender must not remove a lock whose owner might still be initializing."""
    env = backup_env["env"]
    assert isinstance(env, dict)
    out = tmp_path / "backup-out"
    out.mkdir()
    lock = _seed_lock(out, None)
    if pid_text is not None:
        (lock / "pid").write_text(pid_text, encoding="utf-8")

    run = _run_backup_in(out, env)
    assert run.proc.returncode == 6, run.outputs()
    assert "尚未发布" in run.proc.stderr
    assert run.calls("DOCKER_CALLS") == []
    assert not list(out.glob("manifest-*.txt"))
    assert lock.is_dir()
    if pid_text is None:
        assert not (lock / "pid").exists()
    else:
        assert (lock / "pid").read_text(encoding="utf-8") == pid_text
    recovered = _run_backup_with(out, env, "--force-unlock")
    assert recovered.proc.returncode == 0, recovered.outputs()
    assert not lock.exists()


def test_second_backup_cannot_take_over_between_mkdir_and_pid(
    tmp_path: Path, backup_env: dict[str, object]
) -> None:
    env, bin_dir = backup_env["env"], backup_env["bin"]
    assert isinstance(env, dict) and isinstance(bin_dir, Path)
    out = tmp_path / "backup-out"
    out.mkdir()
    held, resume = tmp_path / "holder-created-lock", tmp_path / "resume-holder"
    _write_executable(bin_dir / "mkdir", """#!/bin/bash
/bin/mkdir "$@" || exit "$?"
if [[ "$1" == */.backup.lock && -n "${BACKUP_TEST_HELD:-}" ]]; then
  : > "$BACKUP_TEST_HELD"
  while [[ ! -e "$BACKUP_TEST_RESUME" ]]; do sleep 0.01; done
fi
""")
    first = subprocess.Popen(
        _backup_argv(out, None), cwd=out.parent,
        env=dict(env, BACKUP_TEST_HELD=os.fspath(held), BACKUP_TEST_RESUME=os.fspath(resume)),
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    try:
        until = time.monotonic() + 10
        while not held.is_file() and first.poll() is None and time.monotonic() < until:
            time.sleep(0.01)
        assert held.is_file(), "first backup never reached the lock initialization window"
        assert not (out / ".backup.lock" / "pid").exists()
        contender = _run_backup_in(out, env)
        assert contender.proc.returncode == 6, contender.outputs()
        assert contender.calls("DOCKER_CALLS") == []
        assert (out / ".backup.lock").is_dir()
    finally:
        resume.touch()
        _, stderr = first.communicate(timeout=30)
    assert first.returncode == 0, stderr
    assert len(list(out.glob("manifest-*.txt"))) == 1
    assert not (out / ".backup.lock").exists()


def test_stale_lock_is_not_reclaimed_while_another_contender_is_checking(
    tmp_path: Path, backup_env: dict[str, object]
) -> None:
    env = backup_env["env"]
    assert isinstance(env, dict)
    out = tmp_path / "backup-out"
    out.mkdir()
    lock = _seed_lock(out, _dead_pid())
    mark = lock / ".reclaim"
    mark.mkdir()

    run = _run_backup_in(out, env)
    assert run.proc.returncode == 6, run.outputs()
    assert "正在检查备份锁" in run.proc.stderr
    assert run.calls("DOCKER_CALLS") == []
    assert mark.is_dir()


def test_force_unlock_clears_a_live_lock(
    tmp_path: Path, backup_env: dict[str, object]
) -> None:
    """`--force-unlock` 能清掉"持锁 PID 还活着"的锁（人工确认后的逃生门）。"""
    env = backup_env["env"]
    assert isinstance(env, dict)
    out = tmp_path / "backup-out"
    out.mkdir()
    _seed_lock(out, os.getpid())

    # 先自证：不加 --force-unlock 时确实被拒（否则这个用例什么都没证明）。
    blocked = _run_backup_in(out, env)
    assert blocked.proc.returncode == 6, blocked.outputs()

    run = _run_backup_with(out, env, "--force-unlock")
    assert run.proc.returncode == 0, run.outputs()
    assert "force-unlock" in run.proc.stderr
    assert os.fspath(out) in run.proc.stderr
    assert len(list(out.glob("manifest-*.txt"))) == 1
    assert not (out / ".backup.lock").exists()


def test_lock_holds_holder_pid_during_the_run(
    tmp_path: Path, backup_env: dict[str, object]
) -> None:
    """运行期间锁目录里的 PID 就是备份进程自己；跑完即消失。"""
    env = backup_env["env"]
    assert isinstance(env, dict)
    out = tmp_path / "backup-out"
    out.mkdir()
    run_env = dict(env)
    run_env["MEDIA_STALL_SECONDS"] = "0.4"  # 让放锁的那段时间足够被观察到

    proc = subprocess.Popen(
        _backup_argv(out, None),
        cwd=out.parent,
        env=run_env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    seen: list[str] = []
    try:
        while proc.poll() is None:
            pid_file = out / ".backup.lock" / "pid"
            with contextlib.suppress(OSError):  # 锁目录还没建好 / 刚被释放
                seen.append(pid_file.read_text(encoding="utf-8").strip())
            time.sleep(0.01)
        stdout, stderr = proc.communicate(timeout=120)
    finally:
        if proc.poll() is None:  # pragma: no cover
            proc.kill()
            proc.communicate()
    assert proc.returncode == 0, stderr
    assert seen, "整个运行期间一次都没观察到锁目录，用例没测到东西"
    assert set(seen) == {str(proc.pid)}, (sorted(set(seen)), proc.pid)
    assert not (out / ".backup.lock").exists()


def test_dry_run_does_not_create_a_lock(
    tmp_path: Path, backup_env: dict[str, object]
) -> None:
    env = backup_env["env"]
    assert isinstance(env, dict)
    out = tmp_path / "backup-out"
    out.mkdir()

    run = _run_backup_with(out, env, "--dry-run")
    assert run.proc.returncode == 0, run.outputs()
    assert not (out / ".backup.lock").exists()
    assert list(out.iterdir()) == []
