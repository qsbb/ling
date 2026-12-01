export type ThemeMode = 'light' | 'dark' | 'system';

export const THEME_STORAGE_KEY = 'ling.theme';

const DARK_MEDIA_QUERY = '(prefers-color-scheme: dark)';
const THEME_COLORS: Record<'light' | 'dark', string> = {
  light: '#f5f2ec',
  dark: '#141413',
};

function isThemeMode(value: string | null): value is ThemeMode {
  return value === 'light' || value === 'dark' || value === 'system';
}

export function getStoredTheme(): ThemeMode {
  try {
    if (typeof window === 'undefined' || !window.localStorage) {
      return 'light';
    }
    const raw = window.localStorage.getItem(THEME_STORAGE_KEY);
    return isThemeMode(raw) ? raw : 'light';
  } catch {
    return 'light';
  }
}

export function resolveTheme(mode: ThemeMode): 'light' | 'dark' {
  if (mode === 'dark') {
    return 'dark';
  }
  if (mode === 'light') {
    return 'light';
  }
  try {
    if (typeof window !== 'undefined' && typeof window.matchMedia === 'function') {
      return window.matchMedia(DARK_MEDIA_QUERY).matches ? 'dark' : 'light';
    }
  } catch {
    // 忽略 matchMedia 不可用时的异常，回退浅色
  }
  return 'light';
}

function applyResolvedTheme(resolved: 'light' | 'dark'): void {
  if (typeof document === 'undefined') {
    return;
  }
  const root = document.documentElement;
  root.dataset.theme = resolved;
  root.style.colorScheme = resolved;

  const meta = document.querySelector<HTMLMetaElement>('meta[name="theme-color"]');
  if (meta) {
    meta.content = THEME_COLORS[resolved];
  }
}

export function applyTheme(mode: ThemeMode): 'light' | 'dark' {
  try {
    if (typeof window !== 'undefined' && window.localStorage) {
      window.localStorage.setItem(THEME_STORAGE_KEY, mode);
    }
  } catch {
    // 隐私模式或存储受限时仍继续更新当前会话主题
  }
  const resolved = resolveTheme(mode);
  applyResolvedTheme(resolved);
  return resolved;
}

export function initTheme(): () => void {
  applyResolvedTheme(resolveTheme(getStoredTheme()));

  if (typeof window === 'undefined' || typeof window.matchMedia !== 'function') {
    return () => undefined;
  }

  const mql = window.matchMedia(DARK_MEDIA_QUERY);
  const handleChange = () => {
    if (getStoredTheme() === 'system') {
      applyResolvedTheme(mql.matches ? 'dark' : 'light');
    }
  };

  if (typeof mql.addEventListener === 'function') {
    mql.addEventListener('change', handleChange);
    return () => {
      mql.removeEventListener('change', handleChange);
    };
  }

  if (typeof mql.addListener === 'function') {
    mql.addListener(handleChange);
    return () => {
      mql.removeListener(handleChange);
    };
  }

  return () => undefined;
}
