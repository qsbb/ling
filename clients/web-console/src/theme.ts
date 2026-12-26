export const THEME_STORAGE_KEY = 'ling.theme';
export const PALETTE_STORAGE_KEY = 'ling.palette';

export const modes = { light: '浅色', dark: '夜间', system: '跟随系统' } as const;
export const palettes = { mist: '雾蓝', paper: '暖纸', bamboo: '青竹', iris: '藤紫' } as const;
export type ThemeMode = keyof typeof modes;
export type Palette = keyof typeof palettes;
interface Appearance { mode: ThemeMode; palette: Palette }

const initial: Appearance = { mode: 'light', palette: 'mist' };
let current = initial;
const listeners = new Set<() => void>();
const DARK_MEDIA_QUERY = '(prefers-color-scheme: dark)';

function read<T extends Record<string, string>>(name: string, options: T, fallback: keyof T): keyof T {
  try {
    const value = window.localStorage.getItem(name);
    if (value && Object.hasOwn(options, value)) return value;
  } catch {
    // 存储受限时仍能在本页切换。
  }
  return fallback;
}

export function getStoredTheme(): ThemeMode {
  return read(THEME_STORAGE_KEY, modes, initial.mode);
}

function storedAppearance(): Appearance {
  return { mode: getStoredTheme(), palette: read(PALETTE_STORAGE_KEY, palettes, initial.palette) };
}

export function resolveTheme(mode: ThemeMode): 'light' | 'dark' {
  if (mode !== 'system') return mode;
  return typeof window !== 'undefined' && window.matchMedia?.(DARK_MEDIA_QUERY).matches ? 'dark' : 'light';
}

function renderTheme({ mode, palette }: Appearance) {
  const resolved = resolveTheme(mode);
  if (typeof document !== 'undefined') {
    const root = document.documentElement;
    root.dataset.theme = resolved;
    root.dataset.palette = palette;
    root.style.colorScheme = resolved;
    const meta = document.querySelector<HTMLMetaElement>('meta[name="theme-color"]');
    // 浏览器栏与页面使用同一份色值。
    if (meta) meta.content = getComputedStyle(root).getPropertyValue('--paper').trim();
  }
  return resolved;
}

function update(next: Appearance) {
  current = next;
  const resolved = renderTheme(next);
  listeners.forEach(notify => notify());
  return resolved;
}

export const appearanceStore = {
  getSnapshot: () => current,
  getServerSnapshot: () => initial,
  subscribe(notify: () => void) {
    listeners.add(notify);
    return () => { listeners.delete(notify); };
  },
};

function store(key: string, value: string) {
  try {
    window.localStorage.setItem(key, value);
  } catch {
    // 本次会话继续使用选中的样式。
  }
}

export function applyTheme(mode: ThemeMode) {
  store(THEME_STORAGE_KEY, mode);
  return update({ ...current, mode });
}

export function applyPalette(palette: Palette) {
  store(PALETTE_STORAGE_KEY, palette);
  update({ ...current, palette });
}

export function initTheme(): () => void {
  update(storedAppearance());
  if (typeof window === 'undefined') return () => {};
  const media = window.matchMedia?.(DARK_MEDIA_QUERY);
  const handleSystem = () => {
    if (current.mode === 'system') renderTheme(current);
  };
  const handleStorage = (event: StorageEvent) => {
    if (event.key === null || event.key === THEME_STORAGE_KEY || event.key === PALETTE_STORAGE_KEY) {
      update(storedAppearance());
    }
  };
  window.addEventListener('storage', handleStorage);
  media?.addEventListener('change', handleSystem);
  return () => {
    window.removeEventListener('storage', handleStorage);
    media?.removeEventListener('change', handleSystem);
  };
}
