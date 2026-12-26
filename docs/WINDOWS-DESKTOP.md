# Windows 桌面任务

所有者可以配对一台 Windows 电脑，选择让 Ling 在临时记事本里写字，或在本机选定的范围内使用电脑。两种模式共用配对和暂停控制，分别启动、分别授权。Windows 伴生端主动连接 Ling。

## 从控制台开始

1. 所有者进入「桌面 → 电脑操作」。第一次使用时填电脑名称，点「生成配对令牌」。也能从「渠道与设备 → 电脑配对」办理，使用同一台设备。已有配对且仍保留令牌时可以直接启动伴生端。重新配对会替换令牌、停止原任务并收回电脑授权。
2. 在配对区的「启动方式」里选择固定编辑区、窗口或专用桌面。已配对且隐藏令牌时，用「本机共享」下的「共享范围」生成命令。只想填入一稿就选固定编辑区。需要看画布时再勾选「支持画面操作」。
3. 在已登录且未锁屏的 Windows 上，用普通用户打开终端，在与服务版本一致的 Ling 源码目录执行页面给出的命令。令牌只显示一次，在终端提示时单独粘贴。选定本机目标，确认后切回目标窗口。共享期间保持终端运行。
4. 回到「桌面 → 电脑操作」，设备就绪后如仍暂停，点「恢复接收」。点「设置授权」，核对范围、用途、模型去向和有效期。初次尝试建议只选手动任务并逐步确认。要使用图像，还需在这里允许按需查看窗口图像。
5. 选「如何核实」并填目标。试写时选「逐字回读稿件」，填写一段虚构文字，点「开始任务」。确认目标无误后允许这一步，在本机对照结果。窗口操作可以使用[路线图演练](#本地演练)。用完可在原页收回授权。

## 配对与试运行

下面演示使用接口配对并测试临时记事本。已按上节完成配对时复用原令牌，电脑操作的安装和启动见[窗口共享说明](#让-ling-使用已选的窗口)。

1. 在 Ling 的所有者会话调用 `PUT /v1/desktop/pair`，提交 `{"name":"Windows 测试机"}`。把返回的 `token` 复制给 Windows 终端。
2. 在已登录的 Windows 桌面，用普通用户身份打开终端。安装 Python 3.12 或以上版本，在同一版本的 Ling 源码目录运行以下命令。终端提示配对令牌时粘贴，也可提前设置环境变量 `LING_DESKTOP_TOKEN`。

   ```powershell
   py -m pip install .
   py -m connectors.desktop --url https://ling.example
   ```

3. 确认 `GET /v1/desktop` 返回 `device.state: "ready"`，调用 `PUT /v1/desktop/control` 提交 `{"paused":false}`。之后用 `POST /v1/desktop/tasks` 提交一段有内容的测试文字。
4. 从 `GET /v1/desktop` 查看结果。`step: "verified"` 表示伴生端从本次记事本编辑区读回文本，并与提交内容逐字对照。Windows 换行符统一为 LF。任务在编辑区留下待保存的文本，暂停、取消或退出时也不会关闭操作员正在看的窗口。

终端按 **Ctrl+C** 可退出。Windows 可以在后台打开记事本。操作期间可切到本次记事本查看，切到其他窗口、切换记事本标签、锁屏或断线会停止推进。重新连接且状态为就绪后，所有者可恢复接收并提交新任务。

## 让 Ling 使用已选的窗口

电脑使用需要新版 API、已应用 `0174_computer_use` 迁移的数据库、启用工具的动作模型和运行在同一 Windows 会话中的新版伴生端。远程连接用 HTTPS，仅在同一台机器的回环地址可用 HTTP。

使用反向代理时，允许 `/v1/desktop/companion/computer` 升级 WebSocket，并保留 `Authorization` 请求头。TLS 在代理处终止时，代理应传递原始协议，API 的 `LING_FORWARDED_ALLOW_IPS` 应只信任实际代理地址。已部署旧版 Nginx 示例的实例需要同步更新升级规则，参见 [TLS 示例](../deploy/nginx-tls.conf)。

```powershell
py -m pip install ".[computer-use]"
py -m connectors.desktop --url https://ling.example --computer field
```

在终端选择窗口，按提示选定范围并为它起一个可在 Ling 中显示的名称。确认后将共享窗口切到前台。配对令牌仅用于连接，控制台里的授权决定用途、操作能力、接收观察的模型、是否逐步确认和截止时间。未启动记事本模式时，单独共享电脑不能领取记事本任务。

| 启动选项 | Ling 能做什么 |
| --- | --- |
| `--computer field` | 选定一个支持 UI Automation 读写的编辑区。模型只能得到共享名称、可用动作和比对结果。已有正文留在本机。核对稿件时由设备原样填入并逐字回读 |
| `--computer window` | 读取前台所选窗口的控件文字与状态。操作授权可激活控件、替换或输入文字、使用限定的按键，并进入该应用同进程的所属对话框 |
| `--computer desktop` | 在隔离的专用会话里切换本机逐一选定的窗口。可重复用 `--application` 指定允许启动的本机应用绝对路径。服务端无法指定程序路径或启动参数 |
| `--pixels` | 为窗口或专用桌面开启申请图像的能力。还需在授权中选择视觉模型。先看控件，按需读取当前窗口或局部画面，再进行点按、拖动、滚动。获取窗口图失败时停下 |
| `--guided-export png` | 从本机引导准备独立工作副本，在共享期间限制原件写入，验收导出的 PNG。也可选 `json` 或 `text` |
| `--copy-target "C:\Demo\ferry-copy.json"` | 在本机指定一个尚不存在的输出文件。只核对该位置是否新出现非空常规文件。不能据此确认内容、作者、送达或已读。副本路径留在设备上 |

窗口内可能有其他文档、账号、链接和可产生外部影响的控件。使用虚构材料或专用会话，移走无关窗口和账号。只需填一稿时优先选固定编辑区。密码控件、部分系统界面、即时通讯和终端应用会阻止共享。自绘界面可能没有可识别的保密标记，窗口授权也无法限制应用自身访问文件或联网。逐步确认时先在本机看清目标和可能的结果。

- **连续操作**时，动作模型使用本次观察中的控件编号。对话框若向 UI Automation 报告为模态窗口，就只提供其中的控件。模型有可能选错目标或重复点击，涉及真实修改时建议开启逐步确认。
- **进度核对**只在同一任务、同一连接和获准的动作模型中进行。激活控件、切换或启动应用后，模型可用上一步的控件标签和已执行动作对照当前界面。旧编号不能用于输入，上一轮的编辑区值和图像不会重送。这段临时记录不写入任务历史，接管或更改目标后不再使用。
- **逐步确认**时，先在本机核对目标，再允许卡片中标明的那一步。点击、滚动和拖动会显示窗口内的位置示意。坐标从所选窗口左上角起算，拖动时空心点表示起点。示意图不含截图。设备没有提供完整窗口范围时只显示图像坐标，无法核实落点时请先接管。
- **更正目标**先暂停这项手动任务。修改后可以沿用原稿，或为固定编辑区换一份稿件。接管时也可以保存更正。保存后任务仍暂停，交还控制后再点「继续任务」。更正不扩大授权，原来的决定和回答不再生效。已派发步骤的迟到结果仍归旧目标，等查清后才开始新操作。
- **回答追问**会把回答交给本任务获准的模型。手动任务开始或更正后，若有多个可操作控件，系统会把可选名称与目标放在一起，提示模型在找不到指定对象或无法分辨时先问清楚。模型仍可能选错。逐步确认时请核对控件名称和已有内容。回答本身不许可输入，不改变核对方式。请勿提供账号、口令或验证码。
- **接管**时按 F8。正在操作期间检测到本机其他输入也会让出控制。已经进入应用的调用可能完成。处理完按 F9 交还，再在控制台恢复该任务。接管、手动暂停、断线或输入后更正目标时，之后的撤销与重做快捷键（Ctrl+Z、Ctrl+Y）需逐次确认，以免撤掉人的改动。应用菜单、按钮和手势仍按原授权处理。F8、F9 需要在本机会话内使用，应用本身也可能响应这些键。
- 控制台显示「等电脑退出本次操作」时，服务已停止派发这次操作，仍在等电脑结束本机调用和传输。断线前没等到确认，会显示「本机退出情况未确认」。请在原电脑核对实际输入和保存结果。只有双方协商了分块协议才能报告这一状态，旧连接请直接在本机核对。
- **输入法组字**时，支持 [UI Automation 组字检测](https://learn.microsoft.com/en-us/windows/win32/api/uiautomationclient/nf-uiautomationclient-iuiautomationtexteditpattern-getactivecomposition) 的编辑区会暂停操作。请在本机完成选词或取消组字后再继续。部分应用不提供这个状态。
- **连续键入**时，每个字符提交前都会复查键盘焦点、编辑区身份和应用能报告的组字状态。表情等字符所需的多个 UTF-16 单元一起交给 [SendInput](https://learn.microsoft.com/en-us/windows/win32/api/winuser/nf-winuser-sendinput)。应用可能只收到部分输入，中途停止请先核对已有文字。
- **恢复编辑**前会重新查看选定编辑区。若内容已与指定稿件一致，不会再写。若与上次查看时不同且仍需替换，即使之前已批准稿件，也要在本机核对后再允许这一步。拒绝会保留现有内容并结束任务。
- **暂停**保留任务并放弃旧操作许可。**停止**结束这一项。**收回授权**阻止原授权下的后续操作。更换配对、重新启动并选定共享范围后要重新授权。终端按 Ctrl+C 退出共享。
- **断线**后先查询原操作号。设备在当前 Windows 用户的应用数据目录保存配对隔离的操作编号和待确认的最小回执，服务确认后删除。未取得回执时可能需要本机查证。先检查文件或编辑区，再决定是否允许继续，避免重复提交。

使用完整备份恢复服务时，旧的电脑授权会失效。备份时间之后可能已经发生写入，恢复出来的未完成任务只保留查证信息。先检查本机目标和回执，再重新选择范围、授权并发起仍有必要的操作。正常重启会按照原操作号查证，不需要恢复备份。

### 谁可以使用

- **手动任务**由所有者在「桌面 → 电脑操作」发起。先选范围和核对方式，再填目标。需要逐字核对时，稿件交给选定编辑区，本机负责比对。
- **角色自主使用**让角色在自己的真实活动中得到一项可选能力。她可以选择使用、改期或者休息。选择后才开始观察。结果回到原活动，遇到接管、休息或改期会让出输入。换天续做前重新核对来源与授权。
- **持续事项**可[逐字替换一个固定编辑区](WORK.md#把稿件交给固定编辑区)，也可[单独批准一项查看或操作委托](WORK.md#直接委托查看操作或导出)。原稿在事项页审核。多步委托只有在对应任务中等待确认时才显示获准的目标与拟输入文字。

从「通用能力 → 最近活动」可以按任务进入电脑页。暂停某一项不影响其他任务。全局急停阻止新操作，也会使旧许可失效。已经发到本机的操作可能先完成，恢复前请检查应用和实际结果。

### 让角色次日接着看

创建窗口或桌面授权时，勾选「角色自主使用」并填写「自用观察保留至」。留空只返回进度。期限同时受授权截止时间、活动期限与记忆设置约束。关闭自动召回或设置为仅应请求使用记录时，无法启用。固定编辑区不提供这项功能。

探索时，角色可以选择当前界面一个控件的名称或值，附上当时的想法，结束这次观察。系统加密保留所选片段，讨论时把界面原话和她的想法分开。控件文字可能是别人的说法，也可能已经过时。下次决定是否继续时，只交给原活动获准的行动模型。角色可以放下、改期或重新观察原范围。旧画面和输入许可都不能沿用。

看图时可以回到控件重新读取，再由行动模型选留文字。视觉模型不能写入观察或想法。若下一步使用了选留的内容，即使此窗口允许看图，这一步也只读取控件。续做目标和选留的内容都不会转给视觉模型。再次选留不能延长原期限。

这些文字不会写进对话、通用记忆、任务摘要或通知。换人设、换来源或模型发生变化时会重新核权。收回或更换授权、重新配对及恢复备份都会清掉相应记录。到期后立即停止使用，后台清理密文。已经发给获准模型的请求无法撤回。

希望只忘掉一次观察时，在原授权下打开「管理自用观察」，按记录和到期时间选「清除这条」。页面只列时间，电脑离线时也可操作。确认后清除这条记录和依赖它的后续观察，停止相关任务。已经发出的操作仍要等本机回执。其他独立观察、本机文件和授权保留。想停止后续选留时，可修改授权并清空保留日期。

### 核对一份导出文件

#### 使用副本引导

在「启动方式」或「共享范围」选择窗口或专用桌面，再在「副本引导」选择导出格式。文件都在 Windows 终端中指定，控制台只生成带选项的命令。例如给一张图加标记时，可以这样启动。

```powershell
py -m connectors.desktop --url https://ling.example --computer window --pixels --guided-export png
```

1. 在本机输入原件、新工作副本、导出文件的三个绝对路径。例如 `map.png`、`work.png`、`marked.png` 分别对应三个不同文件。副本和导出位置须为空。版本库可留空。填入目录会在本机明文留存原件与验收版。
2. 输入 `YES` 后，伴生端尝试用 [Windows 文件共享模式](https://learn.microsoft.com/zh-cn/windows/win32/api/fileapi/nf-fileapi-createfilew) 打开原件，只允许兼容的读取。若有冲突的写入者，准备失败。成功后新建独立副本，核对内容与文件身份。即使随后取消共享，也保留已经创建的文件。
3. 在应用中只打开工作副本，核对保存位置，回到终端按回车，选择窗口，确认共享。到「电脑操作」检查原件保护提示，再给任务授权。验收时核对原件、新文件格式和实际内容。
4. 共享期间，Windows 会拒绝对该原件的普通写入、删除与替换请求。暂停、接管和网络重连期间保留原件句柄。需要自己编辑原件时，先核对应用是否还有待处理的保存，退出伴生端后再编辑。

保护只作用于选定的原件。伴生端无法从任意应用的标题确认当前文档，也无法限定应用对其他文件或网络的操作。窗口里出现的路径仍可能随控件或画面进入获准模型。引导需要支持 `ling.computer.v2.frames` 的服务和伴生端。

#### 手动准备文件

也可单独在本机生成工作副本。目标必须尚不存在。此命令只复制和核对本机文件，不使用配对令牌。

```powershell
py -m connectors.desktop --original "C:\Demo\map.png" --prepare-copy "C:\Demo\work.png"
```

让绘图应用只打开 `work.png`。选择独立的导出位置，例如让应用导出到 `marked.png`。文件路径只交给本机检查器，无法替应用设置保存位置。请在本机核对导出对话框和默认位置，必要时接管。观察窗口时，可见的路径或文字也可能随控件或图像送入获准模型。

```powershell
py -m connectors.desktop --url https://ling.example --computer window --pixels --original "C:\Demo\map.png" --copy-target "C:\Demo\marked.png" --verify-format png
```

1. 在「电脑操作」授权读取并操作。选「核对原件、导出格式并验收内容」。手动模式在核对时才读取原件，两次核对之间应用仍能写入。需要持续保护时使用上面的引导，或在应用运行账户下限制对原件的写入。
2. 本机比较原件身份、内容与修改时间。新输出须在任务中先被观察为不存在，之后出现独立普通文件。支持非动画 PNG、UTF-8 JSON 和非空 UTF-8 文本，对应 `png`、`json`、`text`。输出核对上限为 8 MiB，PNG 最多 9,437,184 像素。链接、云占位符和网络盘不适用。文件被占用或尚未写完时，待应用保存后再继续核对。
3. 等「内容」显示待验收，打开本机文件检查内容。点「验收这一版」后设备重新读取。原件发生变化时暂停。导出文件变更时要求重新验收。版本号只标记这次任务观察到的可读版本，不保存可还原的历史文件，也不能推断谁做了修改。

**已开始操作才改变目标。** 如果希望沿用已经画好的部分，先在本机核对，点「更正目标」写清哪些内容要保留。保存更正后再继续。若旧目标的导出已经出现，之前的批准失效。请对照新要求重新验收。需要另做一份时，点「拒绝并结束」，保留旧文件，退出共享，用副本引导从同一原件选择新的工作副本和导出位置，单独授权并创建新任务。

每个指定的导出位置供一项实际动手的任务使用。只查看或在第一次输入前取消，可以把空位置交给另一项任务。操作一旦发给应用，即使超时、暂停或文件还没出现，也会为原任务保留位置，避免把迟到的保存认作另一项成果。做另一份时，先核对之前的保存结果，退出本次共享，再选一个新的空位置。普通的「核对副本」也遵循同一规则。

### 隔天继续一份作品

希望下次还能找回今天的原件和验收版时，给上面两条命令都加 `--project`，指向本机专用的空目录或已有版本库。第一次使用时会**立即明文保存原件**，即使后来没有配对或完成任务。请放在只有本人可读写的本地目录，避免同步到云端。每份文件最多 8 MiB，每个版本占用独立空间。工作文件、原件和导出文件放在版本库之外。

```powershell
py -m connectors.desktop --project "C:\Demo\history" --original "C:\Demo\map.png" --prepare-copy "C:\Demo\work.png"
py -m connectors.desktop --url https://ling.example --computer window --pixels --project "C:\Demo\history" --original "C:\Demo\map.png" --copy-target "C:\Demo\marked.png" --verify-format png
```

文件经你验收并由设备复核后，才把这一版导出存进版本库。页面上的「第 1 版」从本次任务算起，「版本库 v2」从整个项目算起。若期间项目已有新进度，验收版会单独保存，当前版本不变。电脑操作页会列出两个编号和本次起点，关联事项的回执也保留版本号。遇到断线，可以用下面的查询命令核对是否已保存。

```powershell
py -m connectors.desktop --project "C:\Demo\history" --list-versions
py -m connectors.desktop --project "C:\Demo\history" --compare-version 2 --original "C:\Demo\marked.png"
py -m connectors.desktop --project "C:\Demo\history" --restore-version 2 --prepare-copy "C:\Demo\recovered.png"
```

- 继续当前版本时，以相符的原文件为新原件，另选空闲的工作与导出文件名。继续旧版本、另存版本或恢复出的同内容副本时，在准备和配对命令中都加 `--base-version 2`，并指定实际使用的 `--original`。每次都会重新核对内容。
- 如果文件在任务外被改过，先检查变化。希望保留时，运行 `py -m connectors.desktop --project "C:\Demo\history" --record-change --base-version 2 --original "C:\Demo\marked.png"`。这里的 `2` 是你选择的比较起点，无法据此认定修改者。恢复只创建新文件，不会改写原文件或切换当前版本。
- 设备只回报核对事实、项目代号和版本号。版本库不随 Ling 服务备份，撤回授权或解除配对也不会删除本机文件。请在停止使用后自行备份或删除整个目录。它可用于找回副本，无法防止有本机写权限的人篡改或删除数据。

### 本地演练

用临时浏览器配置打开仓库的 [渡口路线图](../tests/fixtures/computer_use/ferry.html)。默认是控件版，文件地址末尾加 `?canvas` 切换为自绘版，加 `&reverse` 可以改变布局。将浏览器设为下载到空的测试目录，关闭同窗口的其他标签，选择该窗口并设置副本路径。自绘版额外加 `--pixels`。

```powershell
py -m connectors.desktop --url https://ling.example --computer window --pixels --copy-target "C:\Demo\ferry-copy.json"
```

授权后用「只给东岸渡口加一个标记，再另存副本」试运行。单独打开下载目录，确认只有一份 `ferry-copy.json`，西岸渡口、东岸渡口、东岸旧桥的标记数依次为 0、1、1。也可以在保存前接管，在「补充地名」填入柳树湾，点「加到西岸」后交还。副本应多出西岸的柳树湾，标记数为 0。控件树或窗口采集是否可用取决于 Windows、浏览器和页面的实际支持。

退出共享后可在终端运行独立检查。普通演练用第一条，补了柳树湾的演练用第二条。两次演练分别使用空目录。检查器只读下载目录中的 JSON，不能据此认定操作者或原文件状态。

```powershell
py tests\fixtures\computer_use\verify.py C:\Demo
py tests\fixtures\computer_use\verify.py C:\Handover --handover
```

核对中途改口时，给检查命令加 `--mark west` 表示新副本只标西岸渡口，`--mark both` 表示在已有东岸标记的基础上补西岸。两种情况都检查旧桥、重复标记和额外文件。

### 电脑使用接口

以下端点均需所有者身份。配对令牌连接 `/v1/desktop/companion/computer` 时使用 `Authorization: Bearer`，不放在 URL 中。观察不进入聊天消息，图片和控件列表不存入任务历史。

新版伴生端在握手中依次提供 `ling.computer.v2.frames` 和 `ling.computer.v2`。两者都使用 `computer.v2` 和版本核对。若服务未协商子协议，沿用 `computer.v1` 的原有功能。启用了成果核对的共享不能降到 v1。控制台请求用 `Accept: application/vnd.ling.computer.v2+json` 选择新版视图，写入沿用 `Content-Type: application/json` 与所有者校验。旧页面仍能暂停、停止新版任务。

选中 `ling.computer.v2.frames` 时，PNG 按顺序分块，每块最多 64 KiB 内容。每条二进制消息依次包含观察许可编号、换行、画面编号、换行、总字节数、起始偏移和内容。两个数字均为 4 字节无符号大端整数。服务每次只接收一张图，校验通过后回 `frame_ready`。电脑再次检查本机接管状态和许可有效期，才发出对应的 `observation`。服务会再次核对任务、权限和图像，之后才能交给已选模型。旧版整图传输仍按原顺序发送。

分块协议还用于没有图像的任务。收到 `unwatch` 后，伴生端等待本次操作、采集和发送退出，在下一次心跳的 `released_watch` 中带回本次观察许可编号。服务只按原连接与原编号确认退出，随后才能下发下一次观察。任务的 `release` 为 `pending` 时仍在等确认，`unconfirmed` 表示已经失去确认途径。输入结果仍按原操作回执查证。

分块期间可处理接管和停止。尚未提交的图像随观察结束丢弃。发往网络的部分无法收回，已被模型接收的数据也无法撤回。网络完全堵塞时，以电脑本机的接管为先，页面更新可能延迟。

| 方法与路径 | 用途 |
| --- | --- |
| `GET /v1/desktop/computer` | 查看当前共享、可用模型、授权、最近的任务和等待决定。可用 `?focus={id}` 定位有权查看的旧任务。设备配对页仅查询 `GET /v1/desktop?device_only=true` |
| `PUT /v1/desktop/computer/grants/{id}` | 以 `expected_revision` 新建或修改授权。新建传 0，更新传当前版本。`purposes` 区分手动、自用和事项 |
| `DELETE /v1/desktop/computer/grants/{id}` | 收回一份授权 |
| `GET /v1/desktop/computer/grants/{id}/readings` | 按记录时间倒序返回原授权下仍在保留期内的观察编号、记录和到期时间 |
| `DELETE /v1/desktop/computer/grants/{id}/readings/{item}` | 清除所选观察及依赖项。返回本次清除条数、停止派发的任务数和是否仍需等本机回执。重试不会重复计数 |
| `POST /v1/desktop/computer/runs` | 同一 `request_id` 和内容可安全重试。核对条件 `value` 用指定稿件，`copy` 核对副本出现，`artifact` 同时核对原件、新输出、格式和指定版本的人工验收，`review` 由所有者验收，`explore` 仅记录探索 |
| `GET /v1/desktop/computer/runs/{id}` | 查看该任务的进度、证据和未完成原因 |
| `POST /v1/desktop/computer/runs/{id}/commands` | 用 `command_id`、`expected_revision` 和 `kind` 暂停、恢复、停止、同意或拒绝。确认操作须带本次 `decision_id` |
| `POST /v1/desktop/computer/runs/{id}/revisions` | 手动更正传 `command_id`、`expected_revision`、`expected_goal_rev`、`goal` 和可选的 `value`，省略时沿用原稿 |
| `POST /v1/desktop/computer/runs/{id}/answers` | 回答传同样的命令号与两个版本号，再传 `decision_id` 和 `answer`。相同请求重试沿用原命令号，改内容须用新号 |

## 记事本与配对接口

沿用 Web 登录会话和所有者校验。写请求使用同源 Cookie，带 JSON 的请求使用 `Content-Type: application/json`。开发环境的 OpenAPI 位于 `/api/openapi.json`。

| 方法与路径 | 请求与响应 |
| --- | --- |
| `GET /v1/desktop` | `{device, paused, tasks}`。尚未配对时 `device` 为 `null`。已配对时含 `name`、`state`、`last_seen_at`。返回最近 20 条任务，新建的在前。 |
| `PUT /v1/desktop/pair` | `{name}`，最长 64 字符。返回 `{token}`，只在这次响应中可读。重新配对立即替换旧令牌、终止在途任务，并暂停接收。 |
| `DELETE /v1/desktop/pair` | 无请求体。撤销配对并保留历史，返回 204。 |
| `PUT /v1/desktop/control` | `{paused:boolean}`。返回最新状态。暂停会终止在途任务，恢复需伴生端已就绪。 |
| `POST /v1/desktop/tasks` | `{request_id,text}`。编号用 UUID v4，文本 1–2000 字符且至少包含一个非空白字符，成功返回 201 和任务。同编号同文可重试，同编号异文返回 409。 |
| `POST /v1/desktop/tasks/{id}/cancel` | 无请求体。取消单项任务并返回任务。已结束任务返回原结果。 |

设备状态有 `offline`、`unavailable`（伴生端在线，交互桌面不可用）、`ready`。超过 10 秒未收到有效心跳即视为离线。普通成员调用 Web 接口返回 403。请求冲突使用 `error.detail`，取值为 `not_paired`、`paused`、`desktop_not_ready`、`task_in_progress` 或 `request_id_conflict`。

每条任务含 `id`、`kind`（`notepad_write`）、`text`、`state`、`step`、`reason`、`created_at`、`started_at`、`finished_at`。时间字段使用带时区的 ISO 8601 格式。`step` 为 `null`、`opened`、`written` 或 `verified`，记录服务端已经收到的最后一步回执。

| 状态 | 含义 |
| --- | --- |
| `queued` / `running` | 等待领取 / 伴生端已领取。一次只运行一项。 |
| `succeeded` | 文本回读一致。 |
| `failed` | 打开失败、编辑区不可用、读写失败或回读不一致。 |
| `interrupted` | 暂停、窗口变化、桌面不可用、连接中断、执行超时或重新配对后终止。 |
| `cancelled` | 所有者取消、暂停时任务还在等待，或等待领取超时。 |

原因为 `null` 或以下机器可读值。

- `owner_paused`、`owner_cancelled`、`pairing_changed`
- `queue_expired`、`lease_expired`、`connection_lost`
- `desktop_unavailable`、`window_changed`
- `open_failed`、`editor_unavailable`、`editor_error`、`readback_mismatch`
- `authorization_expired`、`authorization_revoked`

## 授权时段内的活动

所有者可授权一次记事本活动，指定时间段和可写入的文字。在授权时段内，系统把当前安排和人设交给「行动判断」模型。即使日程写着休息，角色也可以选择写作或继续休息。授权文本留在本地。执行前再次核对授权、时段和设备状态，任务完成后核对回读结果。

| 方法与路径 | 请求与响应 |
| --- | --- |
| `GET /v1/desktop/autonomy` | 返回 `{grant}`，初始为 `null`。 |
| `PUT /v1/desktop/autonomy` | 提交 `{request_id,start_at,end_at,text}`。使用 UUID v4 和带时区的时间。返回 `{grant}`。同编号、相同内容可重试。新授权替换上一份。 |
| `DELETE /v1/desktop/autonomy` | 撤销授权，返回 `{grant}`。当次已入队或执行的活动会随授权结束。 |

`grant.decision` 取 `pending`、`deciding`、`rest`、`queued`、`expired`、`revoked` 或 `unavailable`。模型不可用、给出的决定无法执行或条件已变时显示 `unavailable`。已排队时 `task_id` 对应任务列表中的记录。任务的 `source` 为 `life` 或 `manual`，自主活动带 `source_segment_id`。每份授权最多执行一次，日程片段结束后租期也会到期。更换配对会清除原授权。

记事本回读一致后，会在生活时间线上留下实际写作记录。界面可用回读证据区分已完成的记录和当前日程。

## 伴生端协议

领取和回执都使用专用配对令牌。伴生端每约 2 秒向 `POST /v1/desktop/companion/poll` 提交 `{ready:boolean}`。界面只访问上一节的 Web 接口。

等待领取限时 15 秒，领取后有 20 秒租期。领取返回 `task: {id,text,lease_token,lease_seconds}`，无任务时 `task` 为 `null`。回执发往 `POST /v1/desktop/companion/tasks/{id}/report`，包含 `lease_token`、`step`，验证步骤附 `readback`，中止步骤 `aborted` 附 `reason`。服务端收到 `opened` 并返回 `accepted:true` 才允许写入，收到 `written` 并返回同样的响应才开始回读。

暂停、取消或撤销配对后，旧租期不再接受回执。Windows 已开始的单次编辑动作可能先完成，界面保留最后收到的步骤。断线期间的尝试也不重放。

Windows 端固定启动系统记事本，用临时文档名找到唯一的窗口和编辑控件。每步重新核对交互会话、窗口、活动标签和前台切换情况。首版操作经典 `Edit` 或 `RichEditD2DPT` 编辑控件，文本发送到该控件并从同一控件回读。参见 [Windows 11 记事本实现](https://devblogs.microsoft.com/math-in-office/windows-11-notepad/) 和 [Windows 文本读取接口](https://learn.microsoft.com/en-us/windows/win32/winmsg/wm-gettext)。

### 服务器私有作品区（与 Windows 配对无关）

如果希望让该角色在自己的活动里写作品，由部署者在 Ling 的数据目录里建
`actor-workspaces/<actor_id>/`（例如 `actor-workspaces/actor_ling/`），只授予
Ling 服务账户访问这个空目录。不要把现有项目目录、网盘或用户家目录挂到这里。
没有这个目录时不开放作品工具。撤销目录的访问后，新动作和断点复核都无法再读取。
这些动作只出现在无收件人、无窗口的角色私有活动，不会把作品发给别人。

角色可读现有稿、另存一个 Markdown 或 Python 新版本，或检查自己已存版本的
Python 语法。每版最多 8 KiB；版本不覆盖，回执来自实际文件读回，有文件名和
SHA-256。语法检查只解析，不执行脚本、运行项目测试、提交或推送。它不使用
Windows 身份，也不表示 Windows 上已打开或保存了文件。

### 换设备：核对已带过去的作品

这不会复制文件、自动同步目录或授予新电脑写权限。角色的私有作品已有真实保存回执后，把要继续核对的同一版本带到另一台已配对、已解除暂停的设备上，保留版本文件名。操作人选定准确的本机文件：

```sh
python -m connectors.desktop --url https://ling.example --verify-copy ACTIVITY_ID /path/to/work-xxxxxxxxxxxxxxxxxxxxxxxx.md
```

伴生端向自己的 Ling 领取一次性挑战，再读所选文件，只回传文件名、摘要与挑战，不上传正文。配对变化、文件不同或缺失时不能据此续做。匹配时唤回原活动的下一步；后续仍只能用当时实际可用的工具。验证副本不是“新电脑已编辑或保存”。若已安排未来再做，在约定时刻后核对。原来的 Windows 记事本租约不会跨设备重放。
