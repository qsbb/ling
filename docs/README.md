# 文档索引

## 安装与运营

| 目标 | 文档 |
| --- | --- |
| 从安装到第一次对话 | [项目 README](../README.md#快速开始) |
| 了解能做什么、需要哪些外部服务 | [功能与使用边界](FEATURES.md) |
| 从 AstrBot 导入旧事、整理已有摘要、查看关联 | [我会牢牢记住你与 LivingMemory 迁移指南](ASTRBOT-MEMORY-IMPORT.md) |
| 配置克隆或指定声线，从 Web 或伴夏打电话 | [角色实时通话](VOICE-CALLS.md) · [通话协议](../contracts/voice-calls/README.md) |
| 源码与镜像部署、接入 QQ、备份、恢复或排障 | [部署手册](DEPLOYMENT.md) |
| 单机三容器、单独重启后台、续接升级和整包恢复 | [统一维护命令](../deploy/maintenance/README.md) |
| 手动升级、旧检出迁移和网页更新 | [升级与自动更新](UPDATES.md) |
| 查环境变量、界面设置或安全报告方式 | [环境变量示例](../deploy/env.example) · [设置分类](SETTINGS-TAXONOMY.md) · [安全报告](../SECURITY.md) |
| 推荐视频、预览 B 站和抖音作品、回顾她看过的片段 | [视频应用与片库](VIDEO-APPS.md) |

## 开发与接口

| 目标 | 文档 |
| --- | --- |
| 理解模块边界、数据流、授权和恢复 | [架构说明](ARCHITECTURE.md) |
| 登记工具、模型、平台、任务或新材料并验收 | [开发与接入规范](DEVELOPMENT.md) |
| 搭建开发环境、跑测试、提交变更 | [贡献指南](../CONTRIBUTING.md) |
| 为新平台接入回复、引用、分段和互动 | [模型输出标签接入规范](OUTPUT-TAGS.md) |
| 接入 HTTP API、核对数据结构 | [Web API](API-WEB-V1.md) · [v1 契约及示例](../contracts/examples/README.md) |
| 修改 Web 或移动端 | [Web 控制台](../clients/web-console/README.md) · [Flutter 客户端](../clients/mobile/README.md) |
| 配对 Windows 电脑、授权窗口操作、使用固定编辑区或测试记事本 | [Windows 桌面任务](WINDOWS-DESKTOP.md) · [窗口演练](WINDOWS-DESKTOP.md#本地演练) |
| 理解架构取舍与运行规则 | [架构决策](adr/README.md) · [身份与多用户](IDENTITY-MULTIUSER-DESIGN.md) · [主动性](AUTONOMY-DESIGN.md) · [群聊轮询](GROUP-POLLING-DESIGN.md) |
| 跑浏览器验收 | [浏览器 E2E](../tests/e2e/README.md) |

## 验收记录

- [发布验收](evidence/release-0.0.9-acceptance.md)：按时间和提交记录构建、运行及未通过项。
- [一行首装与升级](evidence/single-command-install-upgrade.md)：隔离环境的安装、数据保留和回退边界。

操作步骤以部署和升级指南为入口；设计、调研与验收文件保留各自写作或测试时的上下文，不作为当前生产状态说明。
