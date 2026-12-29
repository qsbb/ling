/** 由 Playwright 在每个渲染帧检查。等 Vite 注入样式和初次过渡结束，跳过循环动效。 */
export function layoutReady(selector: string): boolean {
  if (document.styleSheets.length <= 3 || !document.querySelector(selector)) return false;
  return document.fonts.status === 'loaded' && document.getAnimations().every(animation =>
    animation.playState !== 'running' || animation.effect?.getComputedTiming().endTime === Infinity,
  );
}
