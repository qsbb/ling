# 数据库迁移

[版本目录](versions)保存从 [0001 基线](versions/0001_baseline.py)开始的 Alembic 修订。空库和已有安装都通过 `python -m ling.migrate upgrade` 前进到当前唯一的 `head`。[迁移入口](../src/ling/migrate.py)在 PostgreSQL 上使用数据库锁协调升级。[容器入口](../deploy/entrypoint.sh)根据运行模式和 `LING_RUN_MIGRATIONS` 决定是否执行迁移。

## 修改结构

1. 确认可用的备份与回退边界。对照现有表与 [ORM 注册入口](../src/ling/infra/orm_registry.py)，确保[迁移环境](env.py)能加载新模型。
2. 在隔离的 PostgreSQL 中应用现有修订，再修改模型。检查 `alembic heads` 和 `alembic history`，新修订的 `down_revision` 指向当前链尾。修订号以文件中的声明为准。
3. 可用 `alembic revision --autogenerate` 生成草稿。逐项复核表名、字段、索引、约束、已有记录和默认值的处理。重命名、数据修复和不可逆变化需要明确编写与说明。
4. 运行[迁移测试](../tests/integration/test_migrations.py)与涉及的业务测试。核对空库初始化、旧版本升级、重复升级、实际行集和约束。支持降级的变更还要验证降级及再升级。新增的关键数据需验证备份恢复。

## 上线和回退

按[部署手册](../docs/DEPLOYMENT.md)备份数据库、配置和媒体。涉及不兼容结构时先暂停相关写入与后台派发，同步升级 API 与工作进程。先确认旧程序能否读取当前结构，再决定能否只回退程序。降级会删除或改变数据时，应先在隔离环境验证恢复路径并在版本说明里标明影响。

## 0.6.0 的合并迁移

0.5.3 的数据库修订为 `0171_relationship_settings`。使用新版程序的 `python -m ling.migrate upgrade` 升级到 `0186_merge_voice_video`。已在 `0175_voice_calls` 或 `0185_video_review` 的数据库会补齐另一条分支。合并修订本身只汇合版本记录，不重建已存在的表。不要手动改写 `alembic_version`。

[Git 更新器](../deploy/update/GIT.md)仅接收单线迁移，跨过这个合并点需要完整部署。升级前备份并验证恢复。新版声线、授权和片库数据可能阻止降级，不能靠切换程序版本恢复旧库。需要回退时先保留升级后的数据，再用升级前备份恢复配套的程序、数据库、配置和媒体。
