# Web 控制台的分区编辑与控件

从[对话设置](src/components/DialoguePage.tsx)进入「群聊 → 群互动」可以看到完整示例。桌面左侧列出分区，右侧只显示当前任务。手机把同一组导航移到编辑区上方。单一任务直接显示表单。

## 怎样组织页面

- 页头用 [SectionHeader](src/components/PageTabs.tsx) 提供标题和返回入口。多个领域用 `PageTabs` 与 `PageTabPanel` 成对呈现。方向键、Home 和 End 移动焦点，回车或空格打开页签。
- 同一领域有多个独立任务时用 [SectionEditor](src/components/EditorControls.tsx)。分区名写对象或动作，`detail` 说明影响范围。用 `pending` 提示未保存，用 `error` 标出需要纠正的分区。错误信息要在页面上可见。
- 当前群、账号等作用对象放在面板标题旁。内容区使用 `.editor-panel`，容器变窄时字段自动换行。按一次提交会改动的内容组织操作栏，每个范围只留一组保存和撤销。
- 在同一对象的分区间切换时，`EditorPane` 首次打开才挂载，再次打开保留输入。跨页签保留草稿时把脏状态传给 `PageTabPanel` 的 `keepMounted`。隐藏并不会停止轮询，读取数据前仍需判断当前分区。
- 切换账号、群或身份时按实际对象标识隔离表单与异步回执。若切换会丢弃草稿，在有改动时提示用户。选中对象变了，旧请求的结果只能回填原对象的相关字段。需要分享或搜索直达的分区沿用页面的 URL 与历史规则。

## 按生效方式选控件

| 用户要做的事 | 使用的控件 | 页面示例 |
| --- | --- | --- |
| 选好后另行保存、预览或发布 | `ChoiceRow` 展示字段和两个结果。布局紧凑时用 `BinaryChoice`，通过 `labelledBy` 或 `label` 命名 | [跟读、回应戳一戳](src/components/GroupCulturePanel.tsx) |
| 点击立即生效 | `SwitchRow` 整行可点。提交时禁用，失败恢复已确认值并提示原因 | [允许晚点回](src/components/OneBotDeferred.tsx) |
| 批量选择或同意授权 | 带标签的原生复选框。全选要写清范围，部分选中用 `indeterminate` | [表情包待审核](src/components/StickerExpressionPanel.tsx) |
| 选择一个对象 | 短列表用同名单选，长列表用带标签的 `select` | [语音设置](src/components/VoiceSettings.tsx) |
| 输入数字或时间 | 标明单位和范围，保留合法的零值，错误与字段关联 | [记忆和生活策略](src/components/NumericPolicy.tsx) |
| 选择单个文件 | [FilePicker](src/components/FilePicker.tsx) 交给页面处理校验、上传、重试和结果 | [角色资料](src/components/persona/PersonaProfileEditor.tsx) |
| 跳转或执行操作 | 独立链接负责跳转，按钮负责执行。主按钮用 `.button.button--primary`，非提交按钮写明 `type="button"` | [群聊设置](src/components/GroupCulturePanel.tsx) |

`options` 的顺序是 `[false 时的文字, true 时的文字]`。让用户看得出两种结果。只改草稿的控件用下面的写法。

```tsx
<ChoiceRow
  label="跟读群消息"
  options={['不允许', '允许']}
  value={draft.allowRepeat}
  disabled={saving}
  onChange={allowRepeat => setDraft(previous => ({ ...previous, allowRepeat }))}
/>
```

只提交该范围内已变更的设置。免打扰的开始和结束共同表示一个时段，编辑任一端时一起提交，未编辑时两端都不提交。保存草稿、发布成功、状态待确认分别显示。校验失败保留输入，把说明放回对应字段，成功以接口回执为准。只读、未授权和加载失败需要各自的提示。

设置页连续保存草稿和发布时，将保存响应中的 `base_revision` 作为 `expected_revision` 传给发布接口。首次发布时的基准值为零。若期间生效配置发生变化，发布会返回 409。保留输入并提示核对，用户重试时按改动字段重新生成草稿。主动选用历史版本仍走原有的发布或回滚操作。

带版本的表单可以参考[群背景](src/components/GroupAdvice.tsx)。遇到保存冲突先保留输入，核对接收账号后展示最新内容。采用已有内容只更新表单，用户主动保存才按新版本提交。

## 配色和样式

侧栏底部的「外观」提供雾蓝、暖纸、青竹、藤紫四套配色，可独立选浅色、夜间或跟随系统。浏览器分别保存 `ling.palette` 和 `ling.theme`。其他同源标签页同步变化。

- [palettes.css](src/palettes.css) 定义页面背景 `--paper`、面板 `--paper-elevated`、输入背景 `--control-bg`、正文 `--ink` 和辅助文字 `--ink-soft`。选中状态用 `--accent` 搭配 `--accent-soft`，实色按钮用 `--accent-ink` 搭配 `--accent`。
- [form-controls.css](src/form-controls.css) 统一原生输入、下拉、复选、单选和焦点样式。保留真实表单元素、可见标签、键盘行为和系统强制颜色。修改下拉框底色时用 `background-color`，以保留下拉箭头。
- [editor-controls.css](src/components/editor-controls.css) 负责分区布局和选项状态。页面样式只描述所在区域的排列和间距，跨页规则留在共享样式中。

## 验证

用 `pnpm test` 和 `pnpm build` 检查交互与构建。新增控件可参考[共用控件测试](src/editor-controls.test.tsx)和[浏览器布局测试](src/settings-layout.browser.test.tsx)。检查桌面、320 和 375 像素窄屏，切换配色和夜间模式，验证键盘焦点、长文本、未保存标记、实际请求字段、失败重试和只读视图。
