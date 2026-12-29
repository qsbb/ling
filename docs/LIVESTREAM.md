# 自定义接入与直播

所有者从「日常 → 应用 → 创作 → 直播」或宿舍电脑的「直播」打开工作台（`/live`）。点「添加直播间」，在「类型」中选择「B 站直播」或「自定义 HTTP」，填写接入器 ID、显示名、房间 ID 和对应的连接参数。使用直播舞台时还需填写舞台令牌。

在工作台的「直播间设置」或「系统 → 渠道与设备」中可以修改连接参数。同一 ID 再次启用时沿用原入口和观众账号前缀。

在工作台可以保存本场计划、试音、开播或加入陪伴。场次运行时，页头会显示当前状态，可以从任意页面返回工作台、停止直播或退出陪伴。

## 在直播电脑上运行舞台

准备 OBS 28 或更新版，开启 WebSocket v5。在节目场景加入一个独立的媒体源和一个文本源。媒体源应开启直播音轨，字幕源使用直接文本。需要皮套时，在 VTube Studio 加载模型并打开插件 API，于 OBS 场景加入皮套采集源。Windows 可用 Spout2，macOS 可用窗口采集。 [VTS 采集说明](https://github.com/DenchiSoft/VTubeStudio/wiki/Recording-Streaming-with-OBS)

在本项目检出目录安装舞台依赖。仅处理本机音频和字幕时可以先省略 VTS 参数。

```bash
uv pip install -e '.[stage]'
ling-stage --scene 'Ling 直播' --audio-source 'Ling 语音' --caption-source 'Ling 字幕' \
  ./sample.wav '试听字幕'
```

为接入器设置独立的舞台令牌。将同一个值设为舞台进程的 `LING_STAGE_TOKEN`。OBS 密码通过 `LING_STAGE_OBS_PASSWORD` 传递。启动常驻舞台后在 Web 控制台开预览场次。

```bash
ling-stage --server http://127.0.0.1:8080 --instance bili-live \
  --scene 'Ling 直播' --audio-source 'Ling 语音' --caption-source 'Ling 字幕' \
  --avatar-source 'Ling 皮套' --vts-model '实际模型 ID' --mouth-parameter MouthOpen
```

首次连接 VTS 时批准 Ling Stage 插件。默认令牌保存在 `~/.ling-stage/vts-token`。常驻端下载本场语音，字幕随 OBS 播放显示，播放完成或取消时清除。VTS 口型只取指定语音源音量。Ling 的模型和语音供应商沿用已发布的对话与 TTS 配置。浏览器可以递交试音话题与查看状态，画面、声音和字幕在直播电脑的 OBS 中预览。

## B 站采集

使用单独的 Python 环境运行采集程序，配置开放平台应用的 `BILIBILI_ACCESS_KEY_ID`、`BILIBILI_ACCESS_KEY_SECRET`、`BILIBILI_APP_ID` 和主播的 `BILIBILI_ANCHOR_CODE`。接入器应填写平台返回的规范房间 ID。

安装以下版本的 blivedm。固定版本包含弹幕、礼物和房间开停播事件。以下命令在项目检出根目录执行，采集端直接读取仓库中的轮询和连接诊断代码，无需安装服务端的数据库依赖。

```bash
uv pip install 'httpx>=0.27,<1' 'aiohttp>=3.9,<4' 'Brotli>=1.1,<2' 'pure-protobuf>=3.1.2,<4'
uv pip install --no-deps 'https://github.com/xfgryujk/blivedm/archive/3bf17fe862b8c2fc6bc04c81c3f0c5db95de93d6.tar.gz'
python -m connectors.bilibili --help
python -m connectors.bilibili --server http://127.0.0.1:8080 --instance bili-live
```

如配置了上报令牌或签名密钥，采集端分别读取 `LING_INGRESS_TOKEN` 和 `LING_INGRESS_SIGNING_SECRET`。从本场已播出的互动中选择观众并保存公开备注，再到「关系」合并账号。账号归属使用接入器前缀和平台稳定 ID，昵称用于显示，场内候选队列与互动记录有数量上限。

短时断线时，采集程序在内存中保留至多 64 条互动。重新读到相同房间和场次后，仍在 30 秒接收期内的互动沿用原事件号上报，服务端会识别近期重复事件。切换场次、接入被拒、队列溢出或采集进程退出都可能丢失互动。连接异常和恢复日志中的未确认次数包含重复尝试，不能直接当作漏计人数。

## 其他服务上报

读 `GET /v1/custom/{id}/session` 获得当前 `session_id` 与 `room_id`。向接入器显示的 `POST /v1/custom/{id}/events` 上报 JSON，事件时间使用带时区的 ISO 8601 时间。

```json
{
  "event_id": "message-123",
  "kind": "comment",
  "room_id": "100200300",
  "session_id": "live_当前场次",
  "occurred_at": "2026-11-22T10:00:00+08:00",
  "sender": {"id": "viewer-42", "name": "阿溪"},
  "text": "今天的配乐是什么？"
}
```

`sender.id` 使用来源提供的稳定账号 ID，缺失时按匿名处理。其他事件类型为 `entrance`、`like`、`gift`、`live_start`、`live_end`。配置令牌时发送 `Authorization: Bearer <token>`。配置签名时发送 `X-Ling-Signature: sha256=<hex>`，摘要用配置密钥对请求原始字节计算 HMAC-SHA256，读取场次时签空正文。

## 主播与陪伴助手

每场在 `/live` 选择角色、公开主题和时长。主播可以主动开场与回应弹幕。陪伴助手可以按配置的称呼与主播互动，默认等所有者在网页递话，开启「允许她挑选弹幕回应」后才会自行挑选。角色分工、轻量弹幕筛选和字幕随发言清理参考了 AstrBot 的直播陪伴插件。 [AstrBot Live Stream Companion](https://github.com/menglimi/astrbot_plugin_live_stream_companion#readme)

**主播**在接入设置允许启停 OBS，舞台命令配置与 OBS 一致的 `--stream-server`。在本场选择手动开播，或授权她在指定时间范围内决定是否开场。授权绑定已连接的舞台设备、OBS 场景和房间。保存授权后结束预览，让单次开播决定在授权窗口内执行。实际时长受单场上限和授权结束时间约束。

**陪伴助手**使用主播已在播的节目场景，在 OBS 将 Ling 的专用媒体源和字幕源加入该场景。舞台绑定所加入的 OBS 输出，场景由主播控制。退出只清理她的语音、字幕和口型，主播的节目继续。外部 OBS 推流换代时，本段发言会中断。

B 站采集用开放平台的开停播通知与房间状态补查。网页分别显示 OBS 推流、平台房间与下播回执。平台要求主播在直播中心开房或结束时，在官方页面完成。启用自主模式前，先用该账号验证配置的推流方式能否一并开关房间。 [B 站开放平台接口](https://open-live.bilibili.com/document/eba8e2e1-847d-e908-2e5c-7a1ec7d9266f)

### 注意与回执

新场次使用当前生效的人设，场次中切换角色会在下一场生效。决定是否开播和直播发言都能参考公开称呼与「公开直播」设定，留空时由角色自行判断。

同一场次内，开场是一次机会；不因为舞台心跳到了就再问模型。新的弹幕或主持人给的公开话题可以形成下一次机会。同一批弹幕只触发一次选择，她可以按本场可见序号回其中任意一条，也可以整批不说话；同名同文不混淆观众。舞台接入和平台开播分别核实后，才在 Ling 的当前活动里看到直播；弹幕统计不等于她读过，也不意味着她一定回答。公开决策包含当前场次主题、公开弹幕、公开名字和本房间备注，不读取私人会话。已签发音频、OBS 播放结束和观众实际听到是不同的事。`last_playback` 仅记本场匹配的舞台回执，标明 `preview`／`broadcast`；旧舞台不提供时长则为 null，不补算。
