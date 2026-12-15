import { useEffect, useLayoutEffect, useRef, useState } from 'react';

const graphemes = typeof Intl.Segmenter === 'function'
  ? new Intl.Segmenter(undefined, { granularity: 'grapheme' })
  : null;

function pauseAfter(glyph: string, next: string): number {
  // 连续标点只在末尾停一次。小数点、网址中间的点不当作句号。
  if (/[，、,；;：:。？！?!…\n]/u.test(next)) return 0;
  if (glyph.includes('\n')) return 420;
  if (/[。？！?!…]/u.test(glyph) || (glyph === '.' && /\s/.test(next))) return 300;
  if (/[，、,；;：:]/u.test(glyph)) return 140;
  return 0;
}

/** 只对已经过滤好的气泡正文计时。网络、消息历史和停止操作不等显示进度。 */
export function useTypingText(text: string, speed: number, onProgress?: () => void) {
  const [instant, setInstant] = useState(() =>
    !graphemes || typeof window === 'undefined' || window.matchMedia?.('(prefers-reduced-motion: reduce)').matches === true,
  );
  const [visible, setVisible] = useState('');
  const cursor = useRef({ end: 0, due: 0 });
  // 服务端可在终帧修订正文。已显示的部分被改写时立即用新正文替换。
  const corrected = !text.startsWith(visible);
  useLayoutEffect(() => {
    if (instant || !graphemes) return;
    if (corrected) {
      setInstant(true);
      return;
    }
    const segments = graphemes.segment(text);
    const state = cursor.current;
    let timer: number | undefined;
    const tick = () => {
      if (state.end >= text.length) return;
      const now = performance.now();
      if (now >= state.due) {
        const glyph = segments.containing(state.end);
        if (!glyph) return;
        state.end = glyph.index + glyph.segment.length;
        state.due = now + 1000 / speed + pauseAfter(glyph.segment, text[state.end] ?? '');
        setVisible(text.slice(0, state.end));
      }
      if (state.end < text.length) {
        timer = window.setTimeout(tick, Math.ceil(state.due - now));
      }
    };
    tick();
    return () => window.clearTimeout(timer);
  }, [text, speed, instant, corrected]);

  const shown = instant || corrected ? text : visible;
  useEffect(() => { onProgress?.(); }, [shown, onProgress]);
  return { shown, skip: () => setInstant(true) };
}
