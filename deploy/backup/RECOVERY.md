# 整包备份和新卷恢复

“备份与恢复”页面和 `restore_full.py` 使用相同的整包。升级前的数据库与媒体恢复点另由 `backup.sh` 管理。整包中有密钥、私有数据、程序和镜像，请放在受限目录并保留异机副本。只导入自己信任的整包。文件校验能发现损坏，无法证明发布者身份。

## 生成与核对

使用与部署相同的项目名、环境文件和有序 Compose 文件。每个额外的覆盖文件再加一个 `--compose-file`。以下示例在安装目录运行，工具目录可单独保存。

```bash
python3 deploy/backup/restore_full.py --project ling --env-file .env \
  --compose-file deploy/compose.image.yaml create /backup/ling.ling-backup
python3 deploy/backup/restore_full.py inspect /backup/ling.ling-backup
```

- `ling-backup/2` 记录安装方式、布局、实际镜像、网页或 Git 快照、数据卷、数据库和恢复工具。停写后记录数据截止时间，取完数据就启动原来运行的进程，随后打包镜像。页面仅将本机完成过恢复和启动检查的同一份清单标为已验证。
- 旧版 `ling-backup/1` 保留原有校验规则。没有精确截止时间。缺少外置 Git 快照时，可用 `extract 包文件 新目录` 离线取回数据库、数据卷和配置，不能据此启动匹配的应用。
- 备份前请确认当前使用的 Compose、卷和实际运行的程序一致。只读检查不会停止服务。执行任务期间，查看 `status` 可以得到任务编号、阶段及最后观察时间。

## 原机恢复

```bash
python3 deploy/backup/restore_full.py --project ling --env-file .env \
  --compose-file deploy/compose.image.yaml restore /backup/ling.ling-backup
```

先还原到新卷，再暂停原写入者，核对遗忘标记、授权、登录会话和投递回执。备份后的普通消息与设置变更可能丢失。涉及平台收发时还需在相应渠道核对实际连接及未确认的投递，启动检查不能代替平台回执。

原配置保留在环境文件旁的 `.ling-restores/<任务编号>/`，原卷保留。生效配置见 `.ling-runtime.json`。恢复后按该记录使用新的 Compose 文件组。禁止用恢复前的 Compose 命令重新创建旧应用，或自动删除任何可能已接收新写入的卷。

## 新机与中断

准备独立保存的受信任恢复工具、Docker Compose、Python 3.12 或 3.13 和备份文件。新机无需原 Git 仓库或在线拉取应用镜像。没有完整源码时，可在核实整包来源后单独取出其中的 `recovery.tar` 并解开，使用内附的同名工具。选择一个新的安装目录。

```bash
python3 deploy/backup/restore_full.py --project ling --env-file /srv/ling/.env \
  restore /backup/ling.ling-backup --port 127.0.0.1:6520
python3 deploy/backup/restore_full.py --project ling --env-file /srv/ling/.env status
```

缺失配置但仍有原业务容器、卷或部署记录时，先找回原配置。新机恢复停在 `review_data`，此时没有开放收发。核实备份截止时间之后有无新的遗忘、撤销、密码变更或投递。能取得原实例时优先在原机完成核对。有无法确认的缺口时保持隔离。确认新卷可用并允许其开放时，再执行以下命令，把 `ID` 替换为原任务编号。

```bash
python3 deploy/backup/restore_full.py --project ling --env-file /srv/ling/.env resume ID --reviewed-gap
```

中断后先查 `status`。原机继续使用 `resume ID`，并保持原项目和配置。取数据时中断可恢复原来运行的服务。已经开始开放时仅续接已核对的卷，不重新导入数据库。索引、卷或程序身份不一致时保留现场，先核对冲突。


### 恢复 QQ 群与私聊时保留后续限制

在原库停止写入后，完整恢复流程会读取不含消息正文的撤权、撤回和遗忘记录。还原库只保留两边仍一致的证明和方向授权。恢复时会取消尚未完成的验证，结束过期的复核，保留已撤回消息的限制，按原群和窗口区间重放群遗忘。新账号不能通过恢复旧备份继承访问权。已改变发言入口的群暂停参与，原号继续受交接限制。

需要同时保留原库和备份。如果备份版本缺少这些表，或备份中的区间无法与后来更正过的来源安全对应，完整恢复会停止。请在隔离副本升级或逐条核对来源，避免覆盖仍在使用的数据库。只有备份、没有原库时无法自动推断备份之后发生的撤权或遗忘。恢复演练用来检查备份是否可读，不能代替完整恢复时的权限核对。重新接入前还需核对备份点后的未决操作及原账号回执，避免重复发送。
