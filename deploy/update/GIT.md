# 通过 Web 更新 Git 源码快照

启用一次后，所有者在「设置 → 版本与更新」检查固定分支，核对提交号、摘要和网页构建范围，再确认更新。版本号可以保持不变。切换期间服务短暂停用，页面会自动重连。核对成功后刷新页面即可加载新版网页。日常操作只依赖部署宿主和 Git 服务，关闭浏览器不会取消已经入队的操作。

## 适用范围

- 已部署单个 API 和单个 worker，使用同一份已固定的运行镜像。两个进程均在容器内从只读的 `/app` 导入 `/app/src/ling`，启动器位于快照以外，启动时不迁移数据库。需保留原有健康检查、明确的入口与角色命令、API 端口映射和 `/data` 命名卷。
- 初始快照含完整提交号文件 `.revision`、`web/.ling-web-manifest.json` 和对应产物。两个服务均注入同一 `LING_COMMIT`。直接从镜像运行、可写源码目录、多副本等部署需先单独转换。
- 在同一 Linux 宿主准备 Python 3.12+、Git、Docker 和 Compose v2。执行器只用标准库。部署账号需要管理该 Compose 项目的权限。Git 使用只读部署凭据，预先核实 SSH 主机指纹，凭据和环境文件只留在宿主。
- 只指向受信任的仓库和受保护分支。允许合入分支的人能改变业务代码。浏览器不能传入仓库、分支、命令、路径或任意提交。API 只接触请求和状态目录，无须 Docker socket。
- 切换前另行做好并验证数据库、配置和数据卷的备份。快速更新不会创建备份、执行迁移或恢复业务数据。

## 首次启用

1. 暂停原有更新器，不要同时运行其他部署脚本。记录完整的现行 Compose 命令和环境文件，保留原快照、基础镜像和全部叠加文件。确认分支包含此功能，当前运行提交是分支头的祖先。
2. 将**审核过的固定提交**放入 `/opt/ling-git`，保留 `deploy` 和 `src`。这个目录独立于在线快照，执行器本身始终从这里启动。用同一份锁文件预装网页构建依赖，在仓库根目录运行以下命令。

   ```sh
   docker build -t ling-git-web:1 -f deploy/update/Dockerfile.git-web .
   ```

   构建镜像只需准备一次，也可离线导入并在配置里固定镜像 ID。日常任务用断网、只读根文件系统的临时容器执行类型检查和构建，只挂载网页源码和输出目录。

3. 参考 [git.example.toml](git.example.toml) 创建 `/etc/ling-git.toml`，仅允许部署账号读取。填写原部署的项目名、环境文件、按顺序排列的全部 Compose 文件、API 宿主端口、初始完整提交号和初始快照路径。确保安装锁与其他宿主部署工具一致。用独立的空目录传递请求和状态。示例中 `ling-update` 的 GID 要与 API 的附加组相同。

   ```sh
   sudo install -d -o deploy -m 0700 /srv/ling-git/private
   sudo install -d -o deploy -g ling-update -m 2770 /srv/ling-git/requests
   sudo install -d -o deploy -g ling-update -m 2750 /srv/ling-git/status
   ```

   文件系统需支持组继承、原子替换、硬链接与文件锁。若原启动器会向标准输出打印 `LING_SOURCE_READY <角色> <提交> /app/src/ling/__init__.py <turn.py 文件 SHA-256>`，建议设 `require_boot_marker = true`，在切换后核验两个新容器的启动记录。

4. 以部署账号运行一次初始化。将 `TARGET` 设为已审核的分支头完整提交号，确认本地固定工具与它一致。该步骤会重建 API 和 worker 容器，安排在可以短暂停机时执行。

   ```sh
   cd /opt/ling-git
   export PYTHONPATH=/opt/ling-git/src
   TARGET=$(git rev-parse HEAD)
   python3 -m deploy.update.git_executor /etc/ling-git.toml --bootstrap "$TARGET"
   ```

   首次切换允许引入 `deploy/update/` 下的工具，并允许更新视图契约仅新增默认关闭的可选字段 `git_mode`。执行器追加独立 Compose 文件，设置 `LING_GIT_UPDATE_ENABLED=1`、`LING_UPDATE_ENABLED=0`，清空镜像通道信号，并只给 API 挂载可写 requests、只读 status。切换仅重建 API 和 worker，不拉取新运行镜像。首次切换失败会尝试恢复初始快照。

5. 初始化成功后按实际路径核对 [服务单元](ling-git-update.service)。使用 systemd 时按下列方式启动，其他服务管理器使用相同的账号、工作目录、环境和启动命令。

   ```sh
   sudo install -m 0644 deploy/update/ling-git-update.service /etc/systemd/system/
   sudo systemctl daemon-reload
   sudo systemctl enable --now ling-git-update.service
   ```

   用所有者账号打开更新页，检查一次分支，核对当前提交与网页。旧客户端需要刷新。普通成员只能看当前版本。

## 更新和恢复

- 每次手动检查会取固定分支。网页只展示最近 8 条摘要。选择安装后，执行器会在准备前和切换前比对分支头。分支移动需要重新确认。分叉、迁移、依赖、版本入口、部署文件或外部契约目录变化时需另做完整部署。
- 后端单独变化时复用并核对已有网页。网页有改动时重新构建。准备失败不会停止现有进程。切换后会检查两端的容器健康、挂载、模块来源和提交号，核对 API 就绪状态、更新目录可用性和每个网页产物的 HTTP 响应摘要。
- 切换失败自动尝试恢复原快照并重新核验。首次启用前的版本没有 Git 管理页，首次启用成功后只保留宿主恢复路径。从第一次常规更新成功开始，网页可回退到上次运行的快照。回退无需访问远端，不撤销更新期间写入的数据。
- 宿主中断后不会重放旧请求。若显示未核实或恢复失败，先停执行器，检查两个服务和原部署配置。以私有目录的 `deployment.json` 为上次核验成功的记录，使用原 Compose 参数，在最后追加 `-f <root>/<current>.compose.json`，再执行 `up -d --no-deps --no-build --pull never --force-recreate api worker`。核对运行提交和健康状态后再启用执行器。若初始化从未完成，使用原 Compose 参数恢复初始快照。
- 后续手动管理 Compose 也要保留当前叠加文件。不要单独用旧命令重建容器。宿主不会自动清理历史快照，按需在停用执行器时清理，保留初始、当前、上一份快照及其校验与叠加文件。
