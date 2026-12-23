# Ling

**一个可以自托管的 AI 角色系统。** 你可以为角色写下性格和兴趣，安排作息，决定她能记住什么、在哪些渠道联系你。除了和你聊天，她也能在日程允许时自己选择活动。

比如，给她一个喜欢写短篇小说的人设。下午她可能在作品区存下一段草稿，晚上你聊起答辩，她可以先听你说。下次继续写时，她能读取上次保存的内容。你可以从活动记录核对她做了什么，从记忆库查看她记住了什么。

[快速开始](#快速开始) · [升级与运维](#升级与运维) · [功能说明](docs/FEATURES.md) · [部署手册](docs/DEPLOYMENT.md) · [更新记录](CHANGELOG.md)

## 快速开始

Web 控制台可以独立使用，无需接入聊天平台或安装机器人框架。准备一台 Linux 主机，安装 Git、Bash、Python 3、curl、Docker Engine 和 Docker Compose v2。要和真实模型对话，还需准备可用的模型服务。

### 一行安装

在准备存放源码的目录运行以下命令。它会新建 `ling` 目录，生成配置，构建并启动 Web 控制台、API、后台任务和 PostgreSQL。宿主机没有 pnpm 时，安装器会在 Docker 中构建前端。

```bash
git clone --depth 1 https://github.com/qsbb/ling.git ling && cd ling && bash deploy/install.sh
```

已有预构建镜像的用户请按[镜像模式部署](docs/DEPLOYMENT.md#11-镜像模式部署推荐)。同一实例只能选择一种部署方式。

### 第一次对话

1. 打开安装结束时显示的控制台地址。全新源码安装默认使用宿主端口 `18080`。服务默认提供 HTTP，面向公网访问前请先配置 [HTTPS 反向代理](docs/DEPLOYMENT.md#91-启用-tls自己前置反代)。
2. 在安装目录执行 `bash deploy/install.sh --logs api`，用默认账号 `ling` 和日志中的随机初始密码登录，按提示改密。请勿分享含口令的日志。
3. 在「系统 → 模型与生成」添加[供应商和模型](docs/DEPLOYMENT.md#3-设置模型唯一入口)，单独保存密钥。点「分配职责」，给「日常对话」选模型，再点「核对改动 → 保存并生效」。
4. 在 Web 新建会话，发一条消息确认模型可以回复。再按需配置[人设、记忆与工具](docs/FEATURES.md)，或接入 [QQ 官方机器人](docs/DEPLOYMENT.md#64-qq-官方机器人qq-开放平台--qq-bot) 和 [OneBot V11](docs/DEPLOYMENT.md#6-接入-qqonebot-v11)。OneBot 需要另行运行 NapCat 等兼容端。自定义形象、音箱或消息客户端可使用[通用接入器与示例](docs/UNIVERSAL-CONNECTOR.md)。

从一个对话模型开始就能体验日程、行动和记忆。要分开用模型，在「系统 → 模型与生成 → 职责与生成」为生活规划、自主行为、语言与互动、反思记忆、感知与语音选择首选模型和可选的回退模型。发布前可核对跟随变化。查看[选型、回退边界与今日用量](docs/DEPLOYMENT.md#3-设置模型唯一入口)。

## 日常使用

| 场景 | Ling 怎样处理 |
| --- | --- |
| 设定角色 | 可以直接写人设，也可以从文档提取草稿，核对原文后按用途和可见范围发布。 |
| 安排生活 | 在作息和已确认约定之间安排活动。到了活动节点，角色可以选择行动、休息或继续上次的事。工具执行结果会影响下一步选择。 |
| [持续事项与助手](docs/WORK.md) | 在本人私聊里交办，或从「世界 → 此刻与日程」登记。可跨日接着做、核对作品、改变约定和查看交付结果。助手默认关闭。 |
| 收到消息 | 符合条件的普通私聊可以在一次模型请求中决定是否开口并写出回复。引用、工具调用和需要单独判断的场景可能增加请求。 |
| 回顾经历 | 后台区分本人陈述、外部观察和模型推断。Ling 可以根据相处经历修订自己的看法。你可以核对来源、更正或撤回自己的记忆。 |
| 跨渠道相处 | 先确认账号归属和可见范围。私聊内容不会自动带进群聊。主动联系还要经过授权、勿扰时段、频率和渠道能力检查。 |

图片、视频、语音和工具需要相应的服务与授权。各渠道支持的收发方式见[功能与使用边界](docs/FEATURES.md#渠道多模态与工具)。

## 升级与运维

### 一行升级

源码安装请先[备份数据和配置](docs/DEPLOYMENT.md#4-备份与恢复)，再从原安装目录执行。

```bash
bash deploy/upgrade.sh
```

脚本要求 Git 工作区干净，当前分支能快进到上游版本。沿用原 Compose 项目名、部署参数和挂载路径，安装器会保留已有的 `deploy/.env` 和数据卷。请妥善保管根密钥，否则可能无法解密已保存的供应商凭据。旧版 `v0.0.8` 缺少升级脚本，见[旧检出升级步骤](docs/UPDATES.md#从-v008-源码检出升级)。

| 源码模式常用操作 | 命令 |
| --- | --- |
| 查看状态和实际端口 | `bash deploy/install.sh --status` |
| 查看 API 日志 | `bash deploy/install.sh --logs api` |
| 按当前源码重新构建，不拉取更新 | `bash deploy/install.sh` |
| 停止服务并保留数据 | `bash deploy/install.sh --down` |

镜像安装请[按镜像摘要升级](docs/DEPLOYMENT.md#113-镜像模式的升级)。网页自动更新默认关闭，启用前需另行部署执行器。中断恢复、加速线路和故障场景的验证范围见[更新指南](docs/UPDATES.md)和[历史发布验收记录](docs/evidence/release-0.0.9-acceptance.md)。

## 开发与验证

先看[架构说明](docs/ARCHITECTURE.md)，跟踪一次对话从接收、选择材料到确认送达的过程。准备增加工具、模型、渠道或后台任务时，可按[开发与接入规范](docs/DEVELOPMENT.md)查找注册位置和验收用例。

后端代码位于 [src/ling](src/ling)，其中 `kernel/` 编排对话，`domains/` 管理角色状态，`api/` 提供 HTTP 接口。[connectors](connectors) 负责渠道接入，[clients](clients) 包含 React Web 控制台与 Flutter 客户端。

按[贡献指南](CONTRIBUTING.md#本地检查)准备隔离的 PostgreSQL 测试库后，可以用受控模型回放一天，检查日程、保存草稿、插入私聊、重新读取草稿和后台提炼。以下用例只使用本地测试数据，不调用付费模型。

```bash
python -m pytest tests/integration/test_live_life_week.py::test_replay_actual_boundaries_and_workshop
```

[一周模拟](tests/integration/test_live_life_week.py)需要显式启用并配置兼容模型、凭据和报告路径，会产生真实模型请求和费用。测试按天抽取活动节点，使用虚构消息，不向 QQ 发信。具体事件和记录字段见[模拟脚本](tests/simulation/week.py)。

更多资料见[文档索引](docs/README.md)、[安装与升级验证记录](docs/evidence/single-command-install-upgrade.md)和[贡献指南](CONTRIBUTING.md)。

## 隐私与许可

业务数据保存在自管部署中。使用外部模型、语音服务或聊天渠道时，相应的请求内容会发给你配置的服务。请勿公开初始口令、`.env`、根密钥或原始备份。安全问题请按 [SECURITY.md](SECURITY.md) 私下报告。

项目采用 [AGPL-3.0-or-later](LICENSE)。其他授权选项见[许可说明](docs/LICENSING.md)。
