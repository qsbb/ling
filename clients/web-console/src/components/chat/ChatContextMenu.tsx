import { useEffect, useLayoutEffect, useRef, useState, type KeyboardEvent as ReactKeyboardEvent, type ReactElement } from 'react';
import { createPortal } from 'react-dom';
import './chat-context-menu.css';

export interface ContextMenuItem {
  id: string;
  label: string;
  danger?: boolean;
  disabled?: boolean;
  dividerBefore?: boolean;
  onSelect: () => void;
}

export interface ChatContextMenuProps {
  open: boolean;
  x: number;
  y: number;
  items: ContextMenuItem[];
  onClose: () => void;
  ariaLabel?: string;
  scrollOrigin?: { element: Element; top: number; left: number };
}

const VIEWPORT_MARGIN = 8;

function findNextEnabledIndex(items: ContextMenuItem[], start: number, step: 1 | -1): number {
  const total = items.length;
  if (total === 0) return -1;
  for (let offset = 0; offset < total; offset += 1) {
    const index = (start + step * offset + total) % total;
    if (!items[index]?.disabled) return index;
  }
  return -1;
}

export function ChatContextMenu({
  open,
  x,
  y,
  items,
  onClose,
  ariaLabel = '上下文菜单',
  scrollOrigin,
}: ChatContextMenuProps): ReactElement | null {
  const menuRef = useRef<HTMLDivElement | null>(null);
  const itemRefs = useRef<Array<HTMLButtonElement | null>>([]);
  const [coords, setCoords] = useState<{ left: number; top: number }>({ left: x, top: y });
  const [activeIndex, setActiveIndex] = useState<number>(-1);

  const useIsomorphicLayoutEffect =
    typeof window !== 'undefined' ? useLayoutEffect : useEffect;

  useEffect(() => {
    if (!open) return;
    setActiveIndex(findNextEnabledIndex(items, 0, 1));
  }, [open, x, y, items]);

  useIsomorphicLayoutEffect(() => {
    if (!open) return;
    const el = menuRef.current;
    if (!el) return;
    const vw = window.innerWidth || 1024;
    const vh = window.innerHeight || 768;
    // 用展开后的布局尺寸，避免进场动画的缩放令底端选项落到视口外。
    const width = el.offsetWidth;
    const height = el.offsetHeight;
    const clampedLeft = Math.max(VIEWPORT_MARGIN, Math.min(x, vw - width - VIEWPORT_MARGIN));
    const clampedTop = Math.max(VIEWPORT_MARGIN, Math.min(y, vh - height - VIEWPORT_MARGIN));
    setCoords((prev) =>
      prev.left === clampedLeft && prev.top === clampedTop
        ? prev
        : { left: clampedLeft, top: clampedTop },
    );
  }, [open, x, y, items]);

  useEffect(() => {
    if (!open) return;
    if (activeIndex >= 0) {
      itemRefs.current[activeIndex]?.focus({ preventScroll: true });
    } else {
      menuRef.current?.focus({ preventScroll: true });
    }
  }, [open, activeIndex]);

  useEffect(() => {
    if (!open) return;
    const handlePointerDown = (event: PointerEvent) => {
      const target = event.target;
      if (target instanceof Node && menuRef.current?.contains(target)) return;
      onClose();
    };
    const handleKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape') {
        event.preventDefault();
        onClose();
      }
    };
    const handleScroll = (event: Event) => {
      const target = event.target;
      if (target instanceof Node && menuRef.current?.contains(target)) return;
      // 列表在点击前已经滚到按钮处，浏览器可能在菜单打开后才派发这次滚动。
      if (scrollOrigin && target === scrollOrigin.element) {
        const { element, top, left } = scrollOrigin;
        if (element.scrollTop === top && element.scrollLeft === left) return;
      }
      onClose();
    };
    const handleResize = () => {
      onClose();
    };

    // A long press opens this menu before touchend. Its compatibility mousedown
    // belongs to that same gesture, not to an outside click.
    document.addEventListener('pointerdown', handlePointerDown, true);
    document.addEventListener('keydown', handleKeyDown);
    window.addEventListener('scroll', handleScroll, { capture: true, passive: true });
    window.addEventListener('resize', handleResize);
    return () => {
      document.removeEventListener('pointerdown', handlePointerDown, true);
      document.removeEventListener('keydown', handleKeyDown);
      window.removeEventListener('scroll', handleScroll, true);
      window.removeEventListener('resize', handleResize);
    };
  }, [open, onClose, scrollOrigin]);

  if (!open || items.length === 0) return null;

  const handleMenuKeyDown = (event: ReactKeyboardEvent<HTMLDivElement>) => {
    if (event.key === 'ArrowDown') {
      event.preventDefault();
      const start = activeIndex < 0 ? 0 : (activeIndex + 1) % items.length;
      setActiveIndex(findNextEnabledIndex(items, start, 1));
      return;
    }
    if (event.key === 'ArrowUp') {
      event.preventDefault();
      const start = activeIndex < 0 ? items.length - 1 : (activeIndex - 1 + items.length) % items.length;
      setActiveIndex(findNextEnabledIndex(items, start, -1));
      return;
    }
    if (event.key === 'Home') {
      event.preventDefault();
      setActiveIndex(findNextEnabledIndex(items, 0, 1));
      return;
    }
    if (event.key === 'End') {
      event.preventDefault();
      setActiveIndex(findNextEnabledIndex(items, items.length - 1, -1));
      return;
    }
    if (event.key === 'Enter' || event.key === ' ') {
      if (activeIndex >= 0) {
        const current = items[activeIndex];
        if (current && !current.disabled) {
          event.preventDefault();
          onClose();
          current.onSelect();
        }
      }
      return;
    }
    if (event.key === 'Tab') {
      onClose();
    }
  };

  const menu = (
    <div
      ref={menuRef}
      role="menu"
      aria-label={ariaLabel}
      tabIndex={-1}
      className="chat-context-menu"
      data-testid="chat-context-menu"
      style={{ left: `${coords.left}px`, top: `${coords.top}px` }}
      onKeyDown={handleMenuKeyDown}
      onContextMenu={(event) => event.preventDefault()}
    >
      {items.map((item, index) => (
        <div key={item.id} className="chat-context-menu__group">
          {item.dividerBefore && index > 0 ? (
            <div className="chat-context-menu__divider" role="separator" />
          ) : null}
          <button
            ref={(node) => {
              itemRefs.current[index] = node;
            }}
            type="button"
            role="menuitem"
            disabled={item.disabled}
            data-item-id={item.id}
            tabIndex={activeIndex === index ? 0 : -1}
            className={`chat-context-menu__item${item.danger ? ' chat-context-menu__item--danger' : ''}${
              activeIndex === index ? ' is-active' : ''
            }`}
            onMouseEnter={() => {
              if (!item.disabled) setActiveIndex(index);
            }}
            onClick={() => {
              if (item.disabled) return;
              onClose();
              item.onSelect();
            }}
          >
            {item.label}
          </button>
        </div>
      ))}
    </div>
  );

  if (typeof document !== 'undefined' && document.body) {
    return createPortal(menu, document.body);
  }
  return menu;
}
