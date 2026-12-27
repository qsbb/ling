import { createContext } from 'react';

// The drawer and the two room devices open the same apps and share access rules.
export const names = {
  phone: '手机', computer: '电脑', qq: 'QQ', wx: '微信', sessions: '全部会话',
  bilibili: '哔哩哔哩', douyin: '抖音', music: '音乐', novel: '小说', game: '游戏',
  art: '画画', cam: '相机', album: '相册', live: '直播', desktop: '桌面',
  wardrobe: '衣柜', web: '浏览器', calendar: '日历', books: '知识库', desk: '手稿匣',
};
export type App = keyof typeof names;
export type Device = 'phone' | 'computer';

export const groups: [string, App[]][] = [
  ['通讯', ['qq', 'wx', 'sessions']],
  ['娱乐', ['bilibili', 'douyin', 'music', 'novel', 'game']],
  ['创作', ['art', 'cam', 'album', 'live']],
  ['工具与资料', ['desktop', 'web', 'calendar', 'books', 'wardrobe']],
];

export const devices: Record<Device, App[]> = {
  phone: ['qq', 'wx', 'sessions', 'bilibili', 'douyin', 'music', 'novel', 'cam', 'album'],
  computer: ['desktop', 'live', 'web', 'art', 'bilibili', 'douyin', 'music', 'game', 'qq', 'wx'],
};

export function deviceSource(app: App, from: string | null): Device | undefined {
  if ((from === 'phone' || from === 'computer') && devices[from].includes(app)) return from;
}

export function deviceLabel(app: App) {
  return (['phone', 'computer'] as const).filter(key => devices[key].includes(app))
    .map(key => names[key]).join(' · ');
}

const ownerOnly = new Set<App>(['live', 'desktop', 'wardrobe', 'desk', 'bilibili', 'douyin']);
const planned = ['music', 'novel', 'game'] as const;
export type OpenApp = Exclude<App, typeof planned[number]>;
const pendingApps = new Set<App>(planned);

export function available(id: string | null, owner: boolean): id is OpenApp {
  if (!id || !Object.hasOwn(names, id)) return false;
  const app = id as App;
  return !pendingApps.has(app) && (owner || !ownerOnly.has(app));
}

export function visibleApps(ids: App[], owner: boolean) {
  return ids.filter(id => available(id, owner) || (owner && pendingApps.has(id)));
}

export type AppStatus = { desktopPending?: boolean; liveLabel?: string };
export const AppStatusContext = createContext<AppStatus>({});
