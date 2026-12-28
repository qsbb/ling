# Ling

**Ling 是一个可自托管的 AI 角色系统。** 你可以用自然语言写下她的性格和兴趣，在 Web 或 QQ 上和她聊天。你决定她能记住什么、可以在哪些场合提起。

关掉聊天窗口后，她的一天还在继续。只要服务仍在运行，她就能按日程选择活动，接着写昨天的故事，或先休息一会儿。

[快速开始](#快速开始) · [日常使用](#日常使用) · [升级运维](#升级与运维) · [文档索引](docs/README.md)

![Web 控制台总览示例。她早上给薄荷浇了水，现在正在读小说，晚上约好一起看电影。](docs/assets/dashboard.png)

## 快速开始

Web 控制台可以独立使用，无需安装机器人框架或接入 QQ。对话需要一个可用的文本模型服务。

### 一行安装

在 Linux 主机上安装 Git、Bash、Python 3、curl、Docker Engine 和 Docker Compose v2。进入准备存放源码的目录，运行以下命令。

```bash
git clone --depth 1 https://github.com/qsbb/ling.git ling && cd ling && bash deploy/install.sh
```

安装器会生成 `deploy/.env`，构建 Web 控制台，启动 API、后台任务和 PostgreSQL。主机没有 pnpm 时，前端会在 Docker 中构建。

使用预构建镜像请按[部署手册的镜像安装步骤](docs/DEPLOYMENT.md#11-镜像模式部署推荐)操作。同一实例只选一种部署方式。

### 首次登录

在刚才的 `ling` 目录查看 API 日志，找到「首次安装」下的随机密码。按 `Ctrl+C` 退出日志跟踪。

```bash
bash deploy/install.sh --logs api
```

在服务器本机打开安装器显示的地址，默认是 `http://127.0.0.1:18080`。从同一局域网的其他设备访问时，把 `127.0.0.1` 换成服务器的局域网地址。公网访问前请配置 [HTTPS 反向代理](docs/DEPLOYMENT.md#91-启用-tls自己前置反代)。

用默认账号 `ling` 和随机密码登录，按提示改密。请勿分享含密码的日志。

### 第一次对话

打开 **系统 → 模型与生成 → 模型分配**。源码安装默认关闭测试模式，第一次要把连接和说话模型一起保存。

1. 点 **设置默认模型**，在「文本模型」下选「接入模型 → 新建连接」。填写名称、接口协议和 API Base URL，点「新增供应商」。
2. 填入 API Key，点 **保存密钥**。密钥会立即生效。点「返回选用」，填入模型 ID，点「选用此模型」。
3. 确认「一起使用默认模型」中已勾选 **说话模型**，点「保存」。日程安排、行动判断和记忆提炼可以先共用这一个模型。
4. 新装时人设为空。打开 **日常 → 人设 → 新建人设**，填入名称和人格设定，例如「你喜欢修旧书，遇到夹在书里的东西会猜它的来历」。点「创建」，再从卡片的「⋮」菜单选「设为当前」。
5. 打开 **日常 → 和 Ling 聊天**，试着问「我在书页里发现了一片银杏叶，你猜是谁放的？」

> 在「平台会话」里点发送，会以 Ling 的身份向对应平台发消息。测试对话请用「和 Ling 聊天」。

没收到回复时，到「系统 → 调用记录」查看实际调用的模型和错误信息。后续可在「供应商管理」维护连接和模型清单，或按用途[单独指定模型和备用模型](docs/DEPLOYMENT.md#3-设置模型唯一入口)。

## 日常使用

- 在 **总览** 点「查看今天」，看她正在做什么、接下来有什么安排。到「世界 → 此刻与日程」调整计划。
- 将文档导入[人设档案](docs/FEATURES.md#对话与角色)，对照原文修改草稿，选择哪些设定用于对话、哪些可以告诉别人。
- 在「日常 → 应用 → 娱乐」[给她推荐视频](docs/VIDEO-APPS.md)，或邀请她逛一页 B 站公开热门。看过哪些画面和字幕，可以从片库回看。
- 在[记忆库](docs/FEATURES.md#记忆与可见性)核对来源，纠正或撤回从自己对话中提炼的记忆。原始经历只读。
- [从 AstrBot 导入旧记忆](docs/ASTRBOT-MEMORY-IMPORT.md)，把「我会牢牢记住你」和 LivingMemory 里的旧摘要接到当前私聊。已导入的记录可直接补整理。
- 打开[关系 → Ling 的看法](docs/NATURAL-PERSON-PROFILE.md)，查看她怎样理解一段交流，展开依据回到原话。你填写的关系和印象单独保存。

### 试试让她写完一个故事

确认「模型分配 → 自主行为 → 行动判断」已选好模型。在「世界 → 此刻与日程 → 持续事项」点「新建事项」，填入下面这句话。

> 以旧书里的一片银杏叶为线索写个短篇，结尾揭晓是谁放的。

选择「只保存作品」，点「登记事项」。只要后台任务仍在运行，关掉网页后她也能继续写。回来时展开事项，点「查看作品」读稿，或在「等待补充」时答复她的问题。交稿需要单独授权，助手默认关闭。详见[持续事项与助手](docs/WORK.md)。

## 接入 QQ 和设备

- [QQ 官方机器人](docs/DEPLOYMENT.md#64-qq-官方机器人qq-开放平台--qq-bot)使用 QQ 开放平台的应用凭据和网关。
- [OneBot V11](docs/DEPLOYMENT.md#6-接入-qqonebot-v11) 需要另行运行 NapCat 等兼容端，并完成账号绑定。
- [通用接入器](docs/UNIVERSAL-CONNECTOR.md)可通过 WebSocket 或 HTTP 连接自定义形象、音箱和消息客户端。
- [图片、视频、语音和工具](docs/FEATURES.md#渠道多模态与工具)需要相应的模型、服务与授权。

跨端接续要先确认账号归属和授权。私聊内容不会自动带进群聊。角色想主动联系你时，系统还会检查勿扰时段、频率限制和渠道权限。

## 升级与运维

### 三容器与统一维护

单机部署可把 API 和 Worker 放在同一个应用容器内分别运行，另保留 PostgreSQL 和一个维护容器。只有维护容器需要本机 Docker 权限。仓库根目录的 `./ling status` 可检查实例，`./ling upgrade` 先列出更新计划。

已有站点升级时保留原布局。需要合并时，按[三容器安装与同版本切换](deploy/maintenance/README.md)单独接管。旧版 Git 网页提示「接口契约有变化」时，见[旧版网页升级步骤](deploy/update/GIT.md#旧版网页怎样升级至-060)。

### 一行升级

源码升级前，先查阅[更新记录](CHANGELOG.md)中的迁移要求，[备份数据库、媒体和配置](docs/DEPLOYMENT.md#4-备份与恢复)。在原安装目录确认 Git 工作区干净、当前分支可以快进到上游版本，然后执行升级命令。

```bash
bash deploy/upgrade.sh
```

沿用原 Compose 项目名、部署参数和挂载路径，升级会保留 `deploy/.env` 和数据卷。请保管好根密钥 `LING_ROOT_KEY`，丢失后可能无法解密已保存的凭据。

### 源码部署常用命令

- `bash deploy/install.sh --status` 查看服务状态、实际端口和就绪检查结果。
- `bash deploy/install.sh --logs api` 跟踪 API 日志。
- `bash deploy/install.sh` 用当前源码重新构建，不拉取更新。
- `bash deploy/install.sh --down` 停止服务并保留数据卷。

### 其他升级方式与排障

- 旧版 `v0.0.8` 缺少升级脚本，请按[旧版源码升级步骤](docs/UPDATES.md#从-v008-源码检出升级)操作。镜像部署请[按镜像摘要升级](docs/DEPLOYMENT.md#113-镜像模式的升级)。
- [网页更新](docs/UPDATES.md)默认关闭，可选择维护容器或对应的独立执行器。采用固定运行镜像和只读源码快照的实例，另见 [Git 快照更新](deploy/update/GIT.md)。
- 遇到问题可查[故障排查](docs/DEPLOYMENT.md#5-故障排查)、[安装与升级演练](docs/evidence/single-command-install-upgrade.md)和[历史发布验收记录](docs/evidence/release-0.0.9-acceptance.md)。

## 开发与验证

[架构说明](docs/ARCHITECTURE.md)介绍了从收到消息到确认送达的完整流程。[后端](src/ling)负责对话编排、角色状态和 API，[接入器](connectors)处理平台消息，[客户端](clients)包含 React Web 控制台和 Flutter 应用。添加工具、模型或渠道见[开发与接入规范](docs/DEVELOPMENT.md)。

按[贡献指南](CONTRIBUTING.md#本地检查)准备隔离的 PostgreSQL 测试库后，运行下面的用例回放一天。角色写下草稿，中途收到私聊，再读回原稿。测试使用预设回复，不调用付费服务。

```bash
python -m pytest tests/integration/test_live_life_week.py::test_replay_actual_boundaries_and_workshop
```

[一周模拟](tests/integration/test_live_life_week.py)需要显式启用并配置模型、凭据和报告路径。它会调用真实模型，可能产生费用。模拟消息不会发往 QQ，详见[模拟脚本](tests/simulation/week.py)。

## 隐私与许可

业务数据保存在你的部署中。使用外部模型、语音服务或聊天渠道时，相应的请求内容会发给你配置的服务。请勿公开初始口令、`.env`、根密钥或原始备份。安全问题请按 [SECURITY.md](SECURITY.md) 私下报告。

项目采用 [AGPL-3.0-or-later](LICENSE)。其他授权选项见[许可说明](docs/LICENSING.md)。
