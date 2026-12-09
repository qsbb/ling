# 本地通话和具身回执

Web「聊天」中的原有通话入口可在**所有者的一对一会话**中使用本地中文识别。浏览器必须明确支持 on-device SpeechRecognition，且中文语言包已可用；没有则保留手输，不安装语言包，不切云端识别。播音也只用设备提供的本地中文音色。不把手输包装成麦克风输入，不把识别文字当命令，不把生成语句当已播放。此入口不表示 QQ、微信、任意 App 有同样能力。

独立的具身客户端使用 `connectors.sdk.embodiment.NativeCall`。驱动只声明自己真的支持的动作；ASR 接收已获本机授权的转写，动作完成和扬声器播完由真实驱动回报。正在播音时插话，驱动须同步停下设备队列；晚到的生成和旧轮片段不会重播。没有部署实际驱动时，只能验证协议，不能声称操作过设备。

- 会话：`POST /v1/embodiment/sessions`，所有者凭证，传 `device_id, presence, actions`。返回短期 `session_id, device_key`；后续同所有者凭证另加 `X-Ling-Device-Key`。会话 ID 本身不授予访问。
- 授权：`POST /{sid}/grant`，`{"microphone": true}`（false 撤销并中断）。其余感知默认关闭，此通话端点不接收原始相机、位置等数据。
- 开轮：`POST /{sid}/turns` → `turn_id`。一次设备会话只有一个当前轮。`POST /{sid}/turns/{tid}/input` 包含递增的 `sequence`、`is_final`、`text`。临时字幕不发模型，定稿才允许同一角色选择设备支持的手势、说话或停顿。
- 设备确认：`POST /{sid}/turns/{tid}/receipt`。语音传 `action=speak, executed, played_ms`；手势传 `action=gesture, executed, intent_id`。仅匹配实际签发的动作/轮次才记录；动作和语音互不冒充。持久操作记录不存转写和播音文本。
- 新轮开始或 `POST /{sid}/turns/{tid}/interrupt` 会打断旧轮。挂断用 `POST /{sid}/end`。重启会作废授权和未确认的发言，不补播。原生设备路径不代表已接入全双工云语音供应商。
