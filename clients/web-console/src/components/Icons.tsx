/** 内联图标：只保留界面需要的几个，避免引入图标库。 */
interface IconProps {
  size?: number;
  className?: string;
}

function base(size: number, className?: string) {
  return {
    width: size,
    height: size,
    viewBox: '0 0 24 24',
    fill: 'none',
    stroke: 'currentColor',
    strokeWidth: 1.7,
    strokeLinecap: 'round' as const,
    strokeLinejoin: 'round' as const,
    className,
    'aria-hidden': true,
    focusable: false,
  };
}

export function SearchIcon({ size = 20, className }: IconProps) {
  return (
    <svg {...base(size, className)}>
      <circle cx="10.5" cy="10.5" r="7.25" />
      <path d="m16 16 5 5" />
    </svg>
  );
}

export function EyeIcon({ size = 20, className }: IconProps) {
  return (
    <svg {...base(size, className)}>
      <path d="M2 12s3.5-7 10-7 10 7 10 7-3.5 7-10 7S2 12 2 12Z" />
      <circle cx="12" cy="12" r="3" />
    </svg>
  );
}

export function PhoneIcon({ size = 20, className }: IconProps) {
  return (
    <svg {...base(size, className)}>
      <path d="M5 3h2a1.5 1.5 0 0 1 1.4 1l1 3a1.5 1.5 0 0 1-.4 1.6L7.6 10a15 15 0 0 0 6.4 6.4L15.4 15a1.5 1.5 0 0 1 1.6-.4l3 1a1.5 1.5 0 0 1 1 1.4v2a2 2 0 0 1-2.2 2A18 18 0 0 1 3 5.2 2 2 0 0 1 5 3Z" />
    </svg>
  );
}

export function MoreIcon({ size = 20, className }: IconProps) {
  return (
    <svg {...base(size, className)} fill="currentColor" stroke="none">
      <circle cx="4" cy="12" r="1.65" />
      <circle cx="12" cy="12" r="1.65" />
      <circle cx="20" cy="12" r="1.65" />
    </svg>
  );
}

export function MenuIcon({ size = 20, className }: IconProps) {
  return (
    <svg {...base(size, className)}>
      <path d="M4 7h16M4 12h16M4 17h10" />
    </svg>
  );
}

/**
 * 「打开导航」不是「打开会话列表」。
 *
 * 两个按钮在窄屏并排出现（导航是所有页面的，会话列表只有聊天页有），
 * 图标如果都是三横线，只能靠 aria-label 区分，看一眼是分不出来的。
 * 这里用「左侧一栏」的形状：一眼就知道是抽屉。
 */
export function NavIcon({ size = 20, className }: IconProps) {
  return (
    <svg {...base(size, className)}>
      <rect x="3" y="4.5" width="18" height="15" rx="3" />
      <path d="M9.5 4.5v15" />
    </svg>
  );
}

export function SlidersIcon({ size = 17, className }: IconProps) {
  return (
    <svg {...base(size, className)}>
      <path d="M4 7h6m4 0h6M4 17h10m4 0h2" />
      <circle cx="12" cy="7" r="2" />
      <circle cx="16" cy="17" r="2" />
    </svg>
  );
}

/** 总览：四宫格（一屏看全）。 */
export function DashboardIcon({ size = 17, className }: IconProps) {
  return (
    <svg {...base(size, className)}>
      <rect x="3.5" y="3.5" width="7" height="7" rx="1.6" />
      <rect x="13.5" y="3.5" width="7" height="7" rx="1.6" />
      <rect x="3.5" y="13.5" width="7" height="7" rx="1.6" />
      <rect x="13.5" y="13.5" width="7" height="7" rx="1.6" />
    </svg>
  );
}

/** 对话：气泡 + 两行字。 */
export function ChatIcon({ size = 17, className }: IconProps) {
  return (
    <svg {...base(size, className)}>
      <path d="M20 11.5a7.5 7.5 0 0 1-7.5 7.5H8l-4 3v-4.3A7.5 7.5 0 0 1 8.5 4h4A7.5 7.5 0 0 1 20 11.5Z" />
      <path d="M8.5 10.5h7M8.5 14h4.5" />
    </svg>
  );
}

/** 记忆：两半脑子（她记得什么，不是「存储」）。 */
export function MemoryIcon({ size = 17, className }: IconProps) {
  return (
    <svg {...base(size, className)}>
      <path d="M9.5 4.5A3.5 3.5 0 0 0 6 8v1.2A3.4 3.4 0 0 0 4.5 12c0 1.2.6 2.2 1.5 2.8V16a3.5 3.5 0 0 0 3.5 3.5H10v-15h-.5Z" />
      <path d="M14.5 4.5A3.5 3.5 0 0 1 18 8v1.2A3.4 3.4 0 0 1 19.5 12c0 1.2-.6 2.2-1.5 2.8V16a3.5 3.5 0 0 1-3.5 3.5H14v-15h.5Z" />
      <path d="M12 4v16" />
    </svg>
  );
}

/** 侧栏折叠/展开：一个会转向的尖角。 */
export function ChevronIcon({ size = 16, className }: IconProps) {
  return (
    <svg {...base(size, className)}>
      <path d="m9 6 6 6-6 6" />
    </svg>
  );
}

export function PlusIcon({ size = 18, className }: IconProps) {
  return (
    <svg {...base(size, className)}>
      <path d="M12 5v14M5 12h14" />
    </svg>
  );
}

export function PencilIcon({ size = 15, className }: IconProps) {
  return (
    <svg {...base(size, className)}>
      <path d="M4 20h4l10-10a2.5 2.5 0 0 0-3.5-3.5L4.5 16.5 4 20Z" />
    </svg>
  );
}

/**
 * 图钉。置顶用。
 *
 * 两种状态画同一个形状、只换填充：`filled` 时实心（已置顶），否则空心。
 * 用同一个 path 而不是两套图标，是为了让"置顶/取消置顶"的视觉差异只有
 * 填充这一处——用户点它时知道自己点的还是同一个东西。
 */
export function PinIcon({ size = 15, className, filled = false }: IconProps & { filled?: boolean }) {
  return (
    <svg {...base(size, className)} fill={filled ? 'currentColor' : 'none'} strokeWidth={filled ? 1 : 1.7}>
      <path d="M9 3h6l-1 6 3 3v2h-4v7l-1 1-1-1v-7H7v-2l3-3-1-6Z" />
    </svg>
  );
}

export function CloseIcon({ size = 18, className }: IconProps) {
  return (
    <svg {...base(size, className)}>
      <path d="M6 6l12 12M18 6L6 18" />
    </svg>
  );
}

export function SendIcon({ size = 18, className }: IconProps) {
  return (
    <svg {...base(size, className)}>
      <path d="M12 19V5M12 5l-6 6M12 5l6 6" />
    </svg>
  );
}

export function StopIcon({ size = 16, className }: IconProps) {
  return (
    <svg {...base(size, className)}>
      <rect x="7" y="7" width="10" height="10" rx="2" fill="currentColor" stroke="none" />
    </svg>
  );
}

export function RefreshIcon({ size = 15, className }: IconProps) {
  return (
    <svg {...base(size, className)}>
      <path d="M20 12a8 8 0 1 1-2.34-5.66M20 4v4h-4" />
    </svg>
  );
}

export function LifeIcon({ size = 17, className }: IconProps) {
  return (
    <svg {...base(size, className)}>
      {/* 日出：一条地平线 + 半个太阳。"生活"是它在过日子，不是设置齿轮 */}
      <path d="M3 18h18" />
      <path d="M7 18a5 5 0 0 1 10 0" />
      <path d="M12 6v2M5.6 8.6l1.4 1.4M18.4 8.6L17 10" />
    </svg>
  );
}

export function SettingsIcon({ size = 17, className }: IconProps) {
  return (
    <svg {...base(size, className)}>
      <circle cx="12" cy="12" r="3" />
      <path d="M19.4 15a1.7 1.7 0 0 0 .34 1.87l.06.06a2 2 0 1 1-2.83 2.83l-.06-.06a1.7 1.7 0 0 0-1.87-.34 1.7 1.7 0 0 0-1.03 1.56V21a2 2 0 1 1-4 0v-.09a1.7 1.7 0 0 0-1.1-1.56 1.7 1.7 0 0 0-1.87.34l-.06.06a2 2 0 1 1-2.83-2.83l.06-.06A1.7 1.7 0 0 0 4.6 15a1.7 1.7 0 0 0-1.56-1.03H3a2 2 0 1 1 0-4h.09A1.7 1.7 0 0 0 4.6 8.87a1.7 1.7 0 0 0-.34-1.87l-.06-.06a2 2 0 1 1 2.83-2.83l.06.06a1.7 1.7 0 0 0 1.87.34H9a1.7 1.7 0 0 0 1.03-1.56V3a2 2 0 1 1 4 0v.09c0 .66.39 1.25 1.03 1.56a1.7 1.7 0 0 0 1.87-.34l.06-.06a2 2 0 1 1 2.83 2.83l-.06.06a1.7 1.7 0 0 0-.34 1.87v.02c.3.63.9 1.03 1.56 1.03H21a2 2 0 1 1 0 4h-.09a1.7 1.7 0 0 0-1.56 1.03Z" />
    </svg>
  );
}

export function PersonaIcon({ size = 17, className }: IconProps) {
  return (
    <svg {...base(size, className)}>
      <circle cx="12" cy="8.5" r="3.5" />
      <path d="M5 20c1.2-3.4 3.8-5 7-5s5.8 1.6 7 5" />
    </svg>
  );
}

/**
 * 关系：两个并排的人——前面那个画全，后面那个只露半边。
 *
 * 不能复用 `PersonaIcon`：人设是「她是谁」（一个人），关系是「谁和谁是一伙的」
 * （至少两个人）。同一个图标出现在两个导航项上，只能靠文字区分，扫一眼分不出来。
 */
export function RelationshipsIcon({ size = 17, className }: IconProps) {
  return (
    <svg {...base(size, className)}>
      <circle cx="9" cy="8" r="3.2" />
      <path d="M3.2 19.4c.8-3 3.1-4.7 5.8-4.7s5 1.7 5.8 4.7" />
      <path d="M15.6 5.4a3 3 0 0 1 0 5.6" />
      <path d="M16.9 14.9c2.4.3 4 1.8 4.7 4.3" />
    </svg>
  );
}

/**
 * 日志：一叠带横线的纸。
 *
 * 不画「终端窗口里的 `>_`」：那个形状在这套图标里会被读成"命令行工具"，
 * 而这一页看的是**已经发生过的记录**，不是可以敲命令的地方。
 */
export function LogsIcon({ size = 17, className }: IconProps) {
  return (
    <svg {...base(size, className)}>
      <path d="M6 3.5h8.5L19 8v12.5H6z" />
      <path d="M14 3.5V8h5" />
      <path d="M9 12h7M9 15.5h7M9 8.5h2.5" />
    </svg>
  );
}

/**
 * 桌面任务（`/desktop`）：一台显示器 + 里面写字的行。
 * 用意是"这台电脑替她写字"，而不是再画一个齿轮——齿轮已经是「设置」了。
 */
export function DesktopIcon({ size = 17, className }: IconProps) {
  return (
    <svg {...base(size, className)}>
      <rect x="3.2" y="4.2" width="17.6" height="12" rx="1.8" />
      <path d="M9.5 20h5M12 16.2V20" />
      <path d="M6.6 8.2h5.2M6.6 11.4h8.8M6.6 14.6h3.6" />
    </svg>
  );
}

export function LogoutIcon({ size = 17, className }: IconProps) {
  return (
    <svg {...base(size, className)}>
      <path d="M15 4h3a2 2 0 0 1 2 2v12a2 2 0 0 1-2 2h-3M10 8l-4 4 4 4M6 12h10" />
    </svg>
  );
}

export function ArrowLeftIcon({ size = 17, className }: IconProps) {
  return (
    <svg {...base(size, className)}>
      <path d="M19 12H5M11 6l-6 6 6 6" />
    </svg>
  );
}

export function CheckIcon({ size = 15, className }: IconProps) {
  return (
    <svg {...base(size, className)}>
      <path d="M5 13l4 4L19 7" />
    </svg>
  );
}

export function AlertIcon({ size = 15, className }: IconProps) {
  return (
    <svg {...base(size, className)}>
      <path d="M12 8v5M12 16.5v.5" />
      <circle cx="12" cy="12" r="9" />
    </svg>
  );
}


/** 回形针：发送图片。 */
export function AttachIcon({ size = 18, className }: IconProps) {
  return (
    <svg {...base(size, className)}>
      <path d="M20 11.5 12.3 19a4.5 4.5 0 0 1-6.4-6.4l7.4-7.4a3 3 0 0 1 4.3 4.3l-7.4 7.4a1.5 1.5 0 0 1-2.1-2.1l6.8-6.8" />
    </svg>
  );
}

/** 麦克风：语音输入入口。 */
export function MicIcon({ size = 18, className }: IconProps) {
  return (
    <svg {...base(size, className)}>
      <rect x="9" y="3" width="6" height="11" rx="3" />
      <path d="M5.5 11.5a6.5 6.5 0 0 0 13 0M12 18v3" />
    </svg>
  );
}

/** 扩展与插件：四宫格拼图。 */
export function ExtensionsIcon({ size = 17, className }: IconProps) {
  return (
    <svg {...base(size, className)}>
      <rect x="3.5" y="3.5" width="7" height="7" rx="1.5" />
      <rect x="13.5" y="3.5" width="7" height="7" rx="1.5" />
      <rect x="3.5" y="13.5" width="7" height="7" rx="1.5" />
      <rect x="13.5" y="13.5" width="7" height="7" rx="1.5" />
    </svg>
  );
}

/** 直播控制台：广播信号。 */
export function LiveIcon({ size = 17, className }: IconProps) {
  return (
    <svg {...base(size, className)}>
      <circle cx="12" cy="12" r="2.2" fill="currentColor" stroke="none" />
      <path d="M7.8 16.2a6 6 0 0 1 0-8.4M16.2 7.8a6 6 0 0 1 0 8.4" />
      <path d="M4.9 19.1a10 10 0 0 1 0-14.2M19.1 4.9a10 10 0 0 1 0 14.2" />
    </svg>
  );
}

export function ThemeIcon({ mode, size = 15, className }: IconProps & { mode: 'light' | 'dark' | 'system' }) {
  if (mode === 'dark') {
    return (
      <svg {...base(size, className)}>
        <path d="M21 12.79A9 9 0 1 1 11.21 3 7 7 0 0 0 21 12.79z" />
      </svg>
    );
  }
  if (mode === 'system') {
    return (
      <svg {...base(size, className)}>
        <circle cx="12" cy="12" r="9" />
        <path d="M12 3v18" />
        <path d="M12 3a9 9 0 0 1 0 18z" fill="currentColor" stroke="none" opacity="0.35" />
      </svg>
    );
  }
  return (
    <svg {...base(size, className)}>
      <circle cx="12" cy="12" r="4" />
      <path d="M12 2v2M12 20v2M4.93 4.93l1.41 1.41M17.66 17.66l1.41 1.41M2 12h2M20 12h2M4.93 19.07l1.41-1.41M17.66 6.34l1.41-1.41" />
    </svg>
  );
}
