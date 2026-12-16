import { useRef, type MouseEvent } from 'react';

// A canvas pointerup can open a panel under the finger before the browser
// synthesizes click. Only accept pointer clicks that started in this panel.
export function usePanelPress() {
  const pressed = useRef(false);
  return {
    onPointerDownCapture() { pressed.current = true; },
    onPointerCancelCapture() { pressed.current = false; },
    onClickCapture(event: MouseEvent) {
      if (event.detail && !pressed.current) {
        event.preventDefault();
        event.stopPropagation();
      }
      pressed.current = false;
    },
  };
}
