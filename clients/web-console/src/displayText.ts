/**
 * 回复正文的**最后一道**净化：`<speech>` 朗读稿与 `<SILENCE/>` 标记不进气泡。
 *
 * 为什么还要在前端做一遍（后端 `extract_dual_reply_and_speech` /
 * `strip_silence_marker` 已经剥过一次）：
 *
 * 1. 后端只在**确定的出口**剥：`turn.completed.message`、落库的历史、续传快照。
 *    而 SSE 的 `delta` 是流式出口，`stream_safe_voice_and_silence` 保证的是
 *    "暂扣半截标记"，不是"一定能剥干净"——最后一段如果恰好停在 `</spee`
 *    这种位置，`finalize_reply_text` 才会补刀，而任何**走不到收尾**的路径
 *    （网关提前关闭、进程重启后重新读流）都可能把半截露出到屏上。
 * 2. 旧服务端与测试夹具不保证有新的净化：在渲染层再剥一次，代价是几行正则，
 *    收益是"朗读稿永远不会出现在气泡里"这条不依赖后端版本的承诺。
 *
 * 剥的规则与后端一一对应：`<speech>…</speech>` 整块删除（含跨行与多个块），
 * 孤立/半截的 `<speech`/`</speech>` 标签删除但**保留标签内的正文**——
 * 把正文也删掉等于替用户删字，而正文多半正是他该看到的那一句。
 */
const SPEECH_BLOCK = /<\s*speech\s*>[\s\S]*?<\s*\/\s*speech\s*>/gi;
const SPEECH_TAG = /<\s*\/?\s*speech\s*>/gi;
/** 半截标签：流被截断时留下的 `<speech` / `</spee` / `<SILENC`。只删前缀。 */
const SPEECH_OPEN_FRAGMENT = /<\s*\/?\s*speec?h?$/i;
const SILENCE_TAG = /<\s*SILENCE\s*\/?\s*>/gi;
const SILENCE_FRAGMENT = /<\s*\/?\s*SILENC?E?\s*\/?\s*$/i;

/**
 * 剥完之后收拾空白。
 *
 * **只处理标记留下的痕迹**：行尾空格与它带来的多余空行。不压缩正文里原本
 * 就有的一行空行——那是作者写的排版，替人改掉等于改动内容。
 */
function tidy(text: string): string {
  return text
    .split('\n')
    .map((line) => line.replace(/[ \t]+$/, ''))
    .join('\n')
    .replace(/^\n+/, '')
    .replace(/\n+$/, '');
}

/**
 * 展示用正文：朗读稿与退场标记都不出现。
 *
 * 注意 `trim()` 之外的空白**不动**——多段正文里的换行是作者写的排版。
 */
export function stripSpeechArtifacts(text: string | null | undefined): string {
  if (!text) return '';
  let output = text;
  // 完整块先删（否则标签删除会把朗读稿正文留下来）。
  output = output.replace(SPEECH_BLOCK, '');
  output = output.replace(SPEECH_TAG, '');
  output = output.replace(SILENCE_TAG, '');
  // 半截标记只可能是**行尾/结尾**残片：从最后一次 `<` 往后看是不是标记前缀。
  const lastOpen = output.lastIndexOf('<');
  if (lastOpen >= 0) {
    const tail = output.slice(lastOpen);
    if (SPEECH_OPEN_FRAGMENT.test(tail) || SILENCE_FRAGMENT.test(tail)) {
      output = output.slice(0, lastOpen);
    }
  }
  return tidy(output);
}

/** 这条消息的正文里是否**声称**了朗读稿（用于语音轮的验收断言与调试）。 */
export function hasSpeechArtifact(text: string | null | undefined): boolean {
  if (!text) return false;
  return /<\s*speech\s*>/i.test(text) || /<\s*SILENCE\s*\/?\s*>/i.test(text);
}

/** 语音轮的正文展示：去掉朗读稿后可能为空——空串就交给"语音 · 已生成"那条分支。 */
export function bubbleText(text: string | null | undefined): string {
  return stripSpeechArtifacts(text);
}
