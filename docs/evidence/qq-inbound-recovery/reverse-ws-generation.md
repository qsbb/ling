# OneBot 反向 WebSocket：已连接与群消息受理分开

## 可复现的 Ling 问题

反向连接会冻结已校验的接收账号代次。连接先建立、所有者后绑定，或它在线时切换代次，协议 Ping/Pong 和应用心跳仍可工作；但旧连接上的群消息仍必须拒绝，不能换成当前账号接收。原实现不会主动结束这样的旧连接，因此可以一直显示已连接却不保存群消息。

现在每个启用了恢复、配置 Token 的反向监听器，只在至少存在一个 Token 和 X-Self-ID 均通过的连接时，每 3 秒核对一次数据库接收代次。不认可事件正文中的账号，不给现有连接升级权限。只在查询确认存在当前绑定且代次与现有连接不同时，以固定 WebSocket 1012 原因结束该连接；NapCat 仍负责发起新连接。未绑定、数据库不可用、消息无权限、错误事件、安静群聊均不是自动断开条件。现有服务器 Ping/Pong 策略不变。该修复不承诺接入方会重投断开前拒收的帧，不开放群回复或历史重放。

## 无正文诊断

所有者的 OneBot 恢复状态接口返回同接收实例、同 API 进程的 `reverse_ws`（没有反向监听器则为 null）：

- `clients`：传输处理协程尚未退出的总数，不代表账号在线或消息受理；`unproven_clients` 指握手账号匹配但未能读取代次的开放连接。
- `current_binding` 只聚合与数据库当前绑定的角色、实例、账号、代次一致且为 OPEN 的连接。指标不继承旧连接，不被其他账号的连接或帧刷新。多个同代连接的最新心跳时间和在线字段来自同一个连接；拒绝时间和原因也如此。
- `listener_history` 是本监听器全寿命范围的历史及处理中诊断，可能包括非恢复、旧代、不匹配连接，不能当成当前绑定的状态。
- `last_heartbeat_at`、`last_heartbeat_reported_online`：应用 JSON 心跳和其中的严格布尔 `status.online`；缺字段或类型错误为 null。此值仅为接入端报告，不能替代接收来源验证，也不触发账号重启或重连。
- `last_message_frame_at`、`processing_frames`、`last_processing_completed_at`：Ling 顺序处理循环已经读取的消息帧及处理进度，不是 TCP 抓包。如果循环卡在一条消息上，传输层仍可能发送 Pong，后续 JSON 可以排队。
- `last_recovery_accepted_at`、`last_recovery_rejection_at`、`last_recovery_reason`：入站恢复结果，不是已回复；保存与投影分别看事件状态，拒绝原因使用固定代码。
- `generation_lookup_failed`、`generation_reconnects`：最近一次探测错误状态和本进程已请求旧代次连接重连的次数。握手查询失败与确认未绑定不同；前者保持无代次、禁止恢复收信，不能因后续一次探测成功就误判为身份变化或循环重连。

没有业务消息不等于故障。NapCat 项目有[账号离线但 WebSocket 仍连着的报告](https://github.com/NapNeko/NapCatQQ/issues/2071)，这是与已复现 Ling 代次问题不同的排查方向，不能由此断定当前部署也遇到它。原生验证仅在隔离的 PostgreSQL、假 OneBot 接口、真实本机 TCP 反向连接上进行，未连接真实 QQ、未修改生产。
