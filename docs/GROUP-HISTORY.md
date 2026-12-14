# 本群共同约定与可见性证明

OneBot 与 QQ 官方群聊均可通过本地服务取得全群可读的原消息 ID。普通历史列表、入站事件、群成员列表以及本地归档都不足以证明当前所有成员有权查看原消息。未部署证明服务时，Ling 会照常处理新消息，跳过共同约定回查。可从消息的提示词快照查看当轮状态。

只有在平台能提供这种权限证据时才接入。将 API 和 Worker 的 `LING_GROUP_HISTORY_SOCKET` 指向受信服务的同一 Unix 套接字，例如共享数据卷里的 `/data/platform/visibility.sock`。父目录不得允许组或其他用户写入，目录和套接字都应由运行用户或 root 拥有。服务属于部署方的信任边界。公开网络、聊天指令和用户上传均不得作为证明来源。

每次一条 UTF-8 JSON 请求和一条响应，均以换行结束。请求只包含路由身份和随机挑战，示例如下。

```json
{"version":"ling.group-visibility.v1","nonce":"随机挑战","channel":"onebot","instance":"default","account":"100200300","group":"100200301"}
```

服务须从独立的平台权限源核对当前登录账号、当前全体成员、群历史权限及撤回状态。逐条确认当前可见的消息，仅在当次请求返回。QQ 官方使用应用 ID 与对应的群 openid。无法证明时返回空对象。

```json
{"request":{"version":"ling.group-visibility.v1","nonce":"随机挑战","channel":"onebot","instance":"default","account":"100200300","group":"100200301"},"audience":"all_current_members","visible_message_ids":["801","802"]}
```

请求必须原样回显。最多 2,000 个非空字符串 ID，响应上限 256 KiB，服务须在 450 毫秒内返回。Ling 不缓存证明。来源还需匹配当前群窗口中的唯一有效记录。明确引用的提议、确认、改期、取消和完成报告可形成约定。整条约定的任一来源缺失、隐藏或撤回，均不允许复用。

`memory.shared_events` 为 `off` 时停止记录与补查，`shadow` 时只记录。默认 `enabled` 仍逐轮核验。测试中的本地服务只提供合成证据，未验证在线平台具备该权限接口。
