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


## 同一群更换接收账号

群来源、普通消息入口、暂停、交接和缺口核对的操作见[换接指南](QQ-ACCOUNT-SWITCH.md#核对群来源和参与账号)。

当前全体成员对其他接收号的原件也有可独立核准的读取权时，服务可在上述响应中另给 `visible_originals`。原有的 `visible_message_ids` 仍仅指向当前接入。两个数组合计不超过 2,000 项。例如下面的附加字段只证明两份原件在当前群可读。

```json
{
  "visible_originals": [
    {"group":"100200301","instance":"orchard","account":"100200302","message_id":"91"},
    {"group":"100200301","instance":"orchard","account":"100200302","message_id":"92"}
  ]
}
```

旧端可停用。每项必须唯一对应原窗口、原接收号和原消息。Ling 重查当前群、来源区间、角色、有效人设及隔离策略。按窗隔离时不跨号取用。撤回、遗忘、排除、原件不完整、仅补录查档、未核准的摘要都会限制使用。只证明一条提议，不能据此恢复缺少确认或改期依据的完整约定。处理本轮及实际发出前都需要有效证明。

## 独立核对两份实时收件

只有平台能为同群多接收号提供稳定且唯一的共同事件标识时，才为 OneBot 设置 `LING_GROUP_EVENT_SOCKET`。套接字的本地权限、回显、时限和响应大小同上。可与历史证明服务共用套接字，由协议版本区分。未配置时不会发出此查询。这里只核对对应关系，不能据此开放任何一条历史的读取权限。

```json
{"version":"ling.group-event.v1","nonce":"随机挑战","channel":"onebot","instance":"orchard","account":"100200302","group":"100200301","message_id":"91"}
```

服务从独立平台证据核对请求中的群、接收账号、消息和实例。原件不唯一或无法核对时返回空对象。成功时回显完整请求并返回本群中稳定的 1 至 128 字符事件标识。

```json
{"request":{"version":"ling.group-event.v1","nonce":"随机挑战","channel":"onebot","instance":"orchard","account":"100200302","group":"100200301","message_id":"91"},"scope":"same_group_all_receivers","event":"event-041"}
```

核实的同一事件只允许一次自动参与。在各自原窗口仍能查看获准的收件，群汇总只计一次。平台撤回时相应副本一同停止使用。响应无效或缺少服务时保留各自的本地事件键，按普通入口、点名和已核准的引用分派。相同文字、相近时间或碰巧相同的平台编号均不足以折叠。
