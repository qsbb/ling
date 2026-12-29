# 单机维护和三容器部署

已有站点可以先在原布局升级。遇到旧版 Git 网页提示「接口契约有变化，尚未确认现有客户端兼容」，先按[旧版网页升级步骤](../update/GIT.md#旧版网页怎样升级至-060)核对工具和目标提交。应用升级完成后，再单独决定是否合并容器。

## 适用范围

适用于单台 Linux 主机、单个 API、单个 Worker、PostgreSQL 16 和 Docker 命名卷。准备 Docker Engine、Docker Compose 插件、Python 3.11 或更新版本、Bash 和 Git。下文从受信任的完整仓库根目录运行 `./ling`。本机 Python 命令不合适时可用 `LING_PYTHON` 指定解释器。使用宿主 Git 执行器时另见[它的依赖](../update/GIT.md#适用范围)。

| 常驻服务 | 职责 | 维护边界 |
| --- | --- | --- |
| `app` | API 和 Worker 各用一个进程。Worker 可单独重启 | 两者共享业务卷和 OneBot 本地通信，只有 API 可以提交维护请求 |
| `db` | PostgreSQL 保存业务数据、任务和回执 | 普通更新、同版本合并和应用重启保留数据库容器及原卷 |
| `maintainer` | 执行升级、备份、恢复及维护请求 | 只有它挂载本机 Docker socket，无对外管理端口 |

**指定维护镜像会授予它本机 Docker 管理权限。** 请自行审核镜像和构建来源。服务使用本机 `/var/run/docker.sock` 和宿主的真实绝对路径。操作账号需能读写原实例的配置并操作 Docker。已有多副本、Worker 专用挂载或远程 Docker 的站点请保留现有布局。构建、校验、迁移和恢复演练会短时创建额外容器。

## 新装

先在受信任的检出中构建维护镜像，或事先导入已核对的本地镜像。运行时按实际镜像 ID 固定。以下命令使用本地构建的标签。

```sh
docker build -f deploy/maintenance/Dockerfile -t ling-maintainer:local .
```

**源码安装**在当前检出中构建应用。省略 `--enable-updates` 时，网页更新保持关闭，命令行可按原跟踪分支升级。加上这个选项表示使用官方源码稳定发布，网页和命令行共享发布任务。网络、Web 构建和依赖要求见[源码安装](../../README.md#一行安装)。

```sh
./ling install --source --project ling --port 6520 --maintainer-image ling-maintainer:local
./ling status
```

**镜像安装**使用[发布记录](../../docs/DEPLOYMENT.md#11-镜像模式部署推荐)确认的完整镜像引用。先把 `IMAGE` 设为 `ghcr.io/qsbb/ling-api@sha256:` 加 64 位摘要。以下示例启用网页更新，按需去掉 `--enable-updates`。不要同时传入旧独立更新器的 `--with-updater`。

```sh
./ling install --dir /srv/ling --project ling --port 6520 --digest "$IMAGE" \
  --maintainer-image ling-maintainer:local --enable-updates --non-interactive
./ling --dir /srv/ling status
```

首装先拉起并核验应用，再用相同版本合并。若第二步中断，先查 `status`。已有任务按原编号继续，已返回分离布局时可以单独重试切换。请保留初始安装目录。

首次登录使用安装器生成的管理员口令。源码方式在 `deploy/.env`，镜像方式在安装目录的 `.env`，字段为 `LING_BOOTSTRAP_ADMIN_PASSWORD`。仅在受保护的本地终端或编辑器里读取。文件权限为 `0600`，请保管好根密钥和所有备份。新版应用要求登录后改密，旧镜像可能不会弹出改密页，请主动修改。已有管理员不会因重启重新设置密码。

## 已有实例切换布局

先等原任务结束。停止原宿主 Git 或源码执行器、独立整包备份执行器，并取消它们的自动拉起。旧源码执行器的心跳过期后再切换。原镜像更新器按项目与挂载识别，交接时停止，成功后移除对应的旧更新器容器。保留安装记录和数据目录。

下例的 `SITE` 指向原安装目录。普通源码站点可用检出根目录，镜像站点用 `.env` 所在目录。没有登记的旧站点需明确给出原 `--project`、`--env-file` 和按原顺序重复的 `-f` 文件。**切换会短暂停止收发，部分平台可能漏收。**

```sh
./ling --dir "$SITE" status
./ling --dir "$SITE" layout combined --maintainer-image ling-maintainer:local
./ling --dir "$SITE" doctor
```

已启用 Git 快照的站点首次交接用以下命令替代上面的切换命令。先确认已按[接入说明](../update/GIT.md#现有-git-站点接入)启用受控启动，并保留原私有目录、备份目录和本机网页构建镜像。后续 `SITE` 取配置中 `env_file` 的父目录。

```sh
./ling --git-config /etc/ling-git.toml layout combined --maintainer-image ling-maintainer:local
```

合并只换进程布局，保留项目、版本、端口、数据卷和已配置的更新来源。切回分离布局用 `./ling --dir "$SITE" layout split`，API 与 Worker 各自运行，数据库和维护容器继续保留。再次合并可直接用 `layout combined`。不要在另一套原始 Compose 配置上运行 `up` 或重启旧执行器。

## 日常操作

以下命令均可加 `--dir "$SITE"` 选择实例。源码站点在原检出根目录运行时可省略。先看 `./ling status`，需要核对部署与实际运行是否一致时再用 `./ling doctor`。两者都支持 `--json`。

| 命令 | 可观察的结果 |
| --- | --- |
| `./ling status` | 实际版本和提交、数据库修订、服务、当前进程、队列、维护心跳和任务编号。Docker 不可用时只显示本机记录 |
| `./ling logs -f` | 跟踪 API 与 Worker 的结构化事件。用 `--service worker` 或 `--service api` 过滤。显式指定 `--service db` 查看原始数据库日志 |
| `./ling restart worker` | 只重启后台，核对新进程的启动或轮询事件 |
| `./ling restart` | 停止并重启应用，核对 API 和后台。保持数据库和维护容器运行。数据库已停止时用 `./ling start`，旧版停在等待数据库的启动任务也可由它接续 |
| `./ling stop`、`./ling start` | 按顺序停止或恢复应用与数据库，保留数据和维护入口 |
| `./ling repair` | 按本机记录重建维护容器，可在应用和数据库停止时运行。换维护镜像时加 `--maintainer-image` 并指定已准备好的镜像 |


## 检查、确认和续接升级

```sh
./ling --dir "$SITE" upgrade
./ling --dir "$SITE" upgrade --confirm "$PLAN"
./ling --dir "$SITE" status
```

先看第一条命令的结果。若有 `confirm`，核对当前版本、目标提交或摘要和影响，把该字段的完整值设为 `PLAN` 再确认。已排队时记下任务编号。网页端从「设置 → 版本与更新」操作，页面断线或关闭不会取消已入队的任务。来源、当前部署或计划实际变化时重新核对，避免重复提交。

- **源码跟踪分支**使用原检出和上游。确认时只快进到选定提交，保留本地改动的站点需先自行处理工作树。构建在宿主执行，请保持终端连接。已登记稳定版网页更新的源码站点使用官方稳定发布，网页更新不会替你改写本地分支。
- **镜像**按固定摘要检查发布，确认后由维护容器复核并拉取目标。关闭网页更新也可由宿主操作员明确提交升级。
- **Git 快照**按配置中的仓库与分支检查，也可在网页查看「其他发布」。只改变文档、未启用的部署材料或经核验产物完全相同的网页时，可以保留现有提交和进程。固定目标不会被后来前移的分支头替换。旧网页无法显示完整迁移路径时，见[宿主确认](../update/GIT.md#旧版网页怎样升级至-060)。

有迁移时，程序先在线准备，再暂停收发，创建恢复点并在隔离数据库预演，通过后才迁移和启动。停机时间包含备份和预演，受数据量与磁盘性能影响。普通同结构更新无需事先制作整包。迁移历史、运行环境或数据结构确实不兼容时，请根据具体原因先更新维护工具或核实目标，不要手改修订号。

### 中断后如何处理

1. 运行 `./ling --dir "$SITE" status`。仍在执行时等待原任务。维护容器缺失时先用 `repair` 恢复本地维护镜像，保留原任务和业务数据。
2. 状态提示暂停时，核对任务编号、当前数据卷与目标版本，运行 `./ling --dir "$SITE" resume "$TASK"`。未改库且未开放时可以回到原应用。迁移已经提交或新卷可能有写入时，续接当前数据和原任务，不自动回滚数据库。
3. 若暂停的是已迁移的 Git 程序，原目标无法启动，可用 `./ling --dir "$SITE" upgrade --find-repair` 查询同来源的修复提交。确认与现有数据库兼容后运行 `./ling --dir "$SITE" resume "$TASK" --retarget "$FIX_COMMIT"`。其他来源需先修复原目标的启动条件。
4. 重新查看 `status` 和 `doctor`。分别确认当前版本、Worker 最近轮询和渠道回执。投递结果不明时先查平台记录，避免手动重复发送。

## 备份与恢复

| 需要 | 使用方式 |
| --- | --- |
| 日常数据库、媒体与撤回记录 | `./ling backup --install-dir "$SITE" --dir "$BACKUPS"`，再用 `./ling restore-drill --install-dir "$SITE" --dir "$BACKUPS"` 核对隔离恢复。这里的 `--dir` 指备份目录 |
| 迁移前恢复点 | 迁移任务按需创建和预演。Git 站点保留原 `backup_dir` 与私有恢复材料。受管源码和镜像站点保留环境文件旁的 `.ling-packages/<任务号>/` |
| 可移机整包 | 在网页「备份与恢复」创建，或用 `./ling --dir "$SITE" snapshot "$FILE"`。文件名以 `.ling-backup` 结尾，包含业务数据、程序、镜像、配置和恢复工具。Git 站点同时保存实际运行快照 |

请将整包存放在受保护的位置，另存一份到其他设备。**数据截止时间**是暂停写入取得一致副本的时刻。打包完成之前应用可恢复工作，期间的新消息不在包内。仅使用可信备份，先运行 `python3 -IB deploy/backup/restore_full.py inspect "$FILE"` 检查清单。旧包无法确认精确截止时间时需扩大人工核对范围。缺少真实 Git 快照的旧包可以用 `python3 -IB deploy/backup/restore_full.py extract "$FILE" "$OUTPUT"` 离线提取数据。

**原机恢复**先核实实例、原库和根密钥，再运行 `./ling --dir "$SITE" restore "$FILE"`。工具在新卷恢复副本，停写后从原库核对备份以后的遗忘、权限变化、会话与回执，然后切换。恢复会把普通业务数据带回备份时刻，之后的聊天和文件不会自动合并。请在操作前另存现状。原库暂时离线时先找回原库，不要删除安装记录冒充空机。

**空机恢复**使用独立的空目录、未占用的项目名和端口。准备与备份兼容的 Docker 平台及本工具。以下示例只绑定本机回环地址。

```sh
mkdir -m 700 /srv/ling-recovered
./ling --dir /srv/ling-recovered --project ling-recovered restore "$FILE" --port 127.0.0.1:6520
```

出现 `review_data` 后业务仍未开放。核对数据截止后发生的遗忘、授权撤销、登录会话和发送回执。原库之外的增量记录需要人工核对，无法确认时保留隔离状态。完成核对且确认可以开放后，使用刚返回的任务编号。

```sh
./ling --dir /srv/ling-recovered --project ling-recovered resume "$TASK" --reviewed-gap
./ling --dir /srv/ling-recovered doctor
```

空机默认恢复为分离布局，不会从备份自动授予 Docker 权限。按需重新接入原更新来源和维护容器。保留原卷、恢复卷、受限配置、`.ling-*` 目录和仍需使用的本地镜像。确认恢复结果和独立备份可用后再安排清理。
