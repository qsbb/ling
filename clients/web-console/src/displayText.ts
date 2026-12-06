const SPEECH_BLOCK = /<\s*speech\s*>[\s\S]*?<\s*\/\s*speech\s*>/gi;
const SPEECH_TAG = /<\s*\/?\s*speech\s*>/gi;
const SPEECH_OPEN_FRAGMENT = /<\s*\/?\s*speec?h?$/i;
const SILENCE_TAG = /<\s*SILENCE\s*\/?\s*>/gi;
const SILENCE_FRAGMENT = /<\s*\/?\s*SILENC?E?\s*\/?\s*$/i;

function tidy(text: string): string {
  return text
    .split('\n')
    .map((line) => line.replace(/[ \t]+$/, ''))
    .join('\n')
    .replace(/^\n+/, '')
    .replace(/\n+$/, '');
}

/** Remove `<speech>` blocks and `<SILENCE/>` markers while preserving author line breaks. */
export function stripSpeechArtifacts(text: string | null | undefined): string {
  if (!text) return '';
  let output = text;
  output = output.replace(SPEECH_BLOCK, '');
  output = output.replace(SPEECH_TAG, '');
  output = output.replace(SILENCE_TAG, '');
  const lastOpen = output.lastIndexOf('<');
  if (lastOpen >= 0) {
    const tail = output.slice(lastOpen);
    if (SPEECH_OPEN_FRAGMENT.test(tail) || SILENCE_FRAGMENT.test(tail)) {
      output = output.slice(0, lastOpen);
    }
  }
  return tidy(output);
}

export function bubbleText(text: string | null | undefined): string {
  return stripSpeechArtifacts(text);
}
