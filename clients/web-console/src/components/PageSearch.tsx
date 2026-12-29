import { useEffect, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { useFocusTrap } from '../shell';
import { allowedPages, type NavSectionId } from './Navigation';
import './page-search.css';

interface Page {
  label: string;
  path: string;
  aliases: string;
}

const aliases: Partial<Record<NavSectionId, string>> = {
  chat: '平台对话 会话管理',
  apps: '应用中心 通讯 娱乐 创作 工具与资料',
  logs: '管理 系统 维护 待处理 异常 问题',
  messages: '入站 没回复 回复慢 第二条才回 发送不确定 回执',
  performance: '回复性能 耗时 延迟 阶段 首字 趋势',
  calls: '模型调用 LLM 超时 HTTP 外部调用 请求失败 备用接管',
  jobs: '后台任务 Worker 周期任务 队列 媒体下载 向量补算 重试',
  events: '故障聚合 运行日志 处理日志 行为 审计 安全 日志与维护',
  maintenance: '装配清单 常规检查 组件与服务 窗口诊断 运维 健康 补建 调度',
  tests: '测试区 主动联系 网页搜索 创作 语音合成 TTS 语音识别 读取网页 图片理解 视频理解',
  tasks: '维护任务 已解决 已核验 任务历史 预检 核验',
  backup: '恢复 还原 归档',
  about: '关于与维护 更新器 升级 回滚 镜像 版本',
  settings: '时区 偏好 账号 我的提醒 约定 改期',
  extensions: '扩展与接入 消息渠道 连接器 QQ OneBot 群消息恢复 群消息接收',
  access: '出入许可 谁能使用 Ling 黑名单 白名单 群范围 群友互戳 围观互戳',
  model: '模型分配 生成 主备 角色职责 视频',
  tools: '工具活动 扩展 通用能力 工具调用 搜索 联网 浏览器 浏览网页 必应 Brave 读取字幕',
  dialogue: '对话与主动性 回复规则 连发合并 休息 私聊 有空才回',
  world: '生活节奏 作息',
  persona: '角色设定 人格 身份 性格 说话风格',
  relationships: '人物 群聊 好感',
};

export function searchPages(owner: boolean, admin: boolean, term: string): Page[] {
  const query = term.trim().toLowerCase();
  const pages: Page[] = allowedPages(owner, admin).map(({label, path, id}) =>
    ({label, path, aliases: aliases[id] ?? ''}));
  if (pages.some(page => page.path === '/settings/model')) pages.push({
    label: '供应商管理', path: '/settings/model?tab=providers', aliases: '模型库 管理连接 API 密钥 上下文窗口 输出上限',
  }, {
    label: '请求设置', path: '/settings/model?tab=requests', aliases: '模型 超时 首次响应 整体请求 token 额度 单次输出上限',
  });
  pages.push(
    {label: '权限与隐私', path: '/settings/privacy', aliases: '同意 撤回'},
    {label: '登录名与密码', path: '/settings/account', aliases: '账号 凭据'},
    {label: '记忆星图', path: '/memory/graph', aliases: '图谱'},
    {label: '记忆与学习', path: '/memory?tab=settings', aliases: '记忆设置'},
    {label: '生活节奏', path: '/world?tab=rhythm', aliases: '生活设置'},
  );
  if (owner || admin) pages.push(
    {label: '历史查询', path: '/logs?view=events&mode=history', aliases:'历史日志 操作编号'},
    {label: '异常汇总', path: '/logs?view=events&mode=incidents', aliases:'24 小时异常'},
    {label: '模型选择记录', path: '/logs?view=messages&models=1', aliases:'模型调用 备用接管'},
  );
  if (owner || admin) {
    const symptoms: Record<string, string> = { 没回复:'missed', 回复慢:'slow', 第二条才回:'next', 工具异常:'tools', 发送不确定:'uncertain', 回执:'uncertain' };
    if (Object.hasOwn(symptoms,query)) return [{label: '排查 · ' + query, path:'/logs?view=messages&symptom=' + symptoms[query],aliases:query}];
  }
  if (owner) pages.push({label:'近期性能',path:'/logs?metrics=full',aliases:'性能表 回复速度 发送耗时 数据库 PostgreSQL 连通性 系统性能'});
  if (owner) pages.push(
    {label: '语音设置', path: '/settings/dialogue?tab=voice', aliases: '音色 语音意愿 参考音频'},
    {label: '主动联系与免打扰', path: '/settings/dialogue?section=contact', aliases: '每日上限 免打扰时段'},
    {label: '对话调试模式', path: '/settings/dialogue?section=debug', aliases: '直入处理'},
    {label: '群互动', path: '/settings/dialogue?tab=groups&section=interaction', aliases: '群聊设置 群背景 群聊性格 跟读 戳一戳'},
    {label: '群聊默认规则', path: '/settings/dialogue?tab=groups&section=defaults', aliases: '群聊回复 群聊发言 普通消息 接话上限'},
    {label: '群聊账号设置', path: '/settings/dialogue?tab=groups&section=accounts', aliases: '接收账号'},
    {label: '群黑话与梗', path: '/settings/dialogue?tab=groups&section=terms', aliases: '黑话 跨群使用'},
    {label: '表情包', path: '/settings/dialogue?tab=expressions', aliases: '表情与形象 贴图 图库'},
    {label: '表情包待审池', path: '/settings/dialogue?tab=expressions&section=review', aliases: '审核 偷图'},
    {label: '表情包自动采集', path: '/settings/dialogue?tab=expressions&section=collect', aliases: '采集模式'},
    {label: '消息工具', path: '/extensions?tab=message-tools', aliases: '合并转发 主动贴表情 解析 发送权限'},
    {label: 'QQ 授权与回执', path: '/extensions?tab=qq', aliases: 'QQ 能力 窗口授权 撤回 消息回执'},
    {label: 'MCP 服务', path: '/extensions?tab=mcp', aliases: '标准 MCP 服务器'},
    {label: '哔哩哔哩', path: '/dashboard?view=apps&app=bilibili', aliases: 'B站 B 站 bilibili 视频筛选 选视频 片库 推荐给她'},
    {label: '抖音', path: '/dashboard?view=apps&app=douyin', aliases: 'douyin 短视频 短片 图集'},
    {label: '直播', path: '/live', aliases: '开播 直播工作台'},
    {label: '桌面', path: '/desktop', aliases: '电脑操作 桌面待确认'},
    {label: '直播间设置', path: '/extensions?tab=rooms', aliases: '房间 接入 舞台'},
    {label: '电脑配对', path: '/extensions?tab=devices', aliases: '设备 桌面 伴生'},
    {label: 'HTTP 插件', path: '/extensions?tab=plugins', aliases: '扩展 外部插件'},
  );
  if ((owner || admin) && /^in_[a-f0-9]{40}$/.test(query)) {
    return [{label: '排查这条消息', path: '/logs?view=messages&entry=' + query, aliases: query}];
  }
  if (owner || admin) {
    // Accept identifiers copied from the API as well as older, prefixed links.
    const field = /^[0-9a-f]{8,64}$/.test(query) ? 'trace_id'
      : /^(win|sess)_[0-9a-f]{24}$/.test(query) ? 'session_id'
      : /^turn_[0-9a-f]{24}$/.test(query) ? 'turn_id'
      : null;
    const legacy = /^(trace|turn|session)_[\w-]{2,80}$/.exec(query);
    const key = field ?? (legacy && legacy[1] + '_id');
    if (key) {
      const id = field ? query : term.trim();
      return [{label: '查关联事件', path: '/logs?view=events&' + key + '=' + encodeURIComponent(id), aliases: query}];
    }
  }
  if (!query) return pages;
  return pages.filter(p => [p.label, p.aliases, p.path].some(v => v.toLowerCase().includes(query)))
    .sort((a,b) => Number(b.label.includes(query)) - Number(a.label.includes(query)));
}

export function PageSearch({owner, admin, onGo}: {
  owner: boolean; admin: boolean; onGo: (path: string) => void;
}) {
  const [open, setOpen] = useState(false);
  const [query, setQuery] = useState('');
  const [index, setIndex] = useState(0);
  const ref = useRef<HTMLDivElement>(null);
  useFocusTrap(ref, open);
  const pages = searchPages(owner, admin, query);
  const show = () => { setQuery(''); setIndex(0); setOpen(true); };
  useEffect(() => {
    const key = (event: KeyboardEvent) => {
      if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === 'k' && !event.isComposing) {
        if (!open && document.querySelector('[aria-modal="true"], dialog[open]')) return;
        event.preventDefault();
        if (open) setOpen(false); else show();
      }
    };
    const close = () => setOpen(false);
    window.addEventListener('keydown', key);
    window.addEventListener('popstate', close);
    return () => {
      window.removeEventListener('keydown', key);
      window.removeEventListener('popstate', close);
    };
  }, [open]);
  useEffect(() => {
    ref.current?.querySelector('[aria-selected=true]')?.scrollIntoView?.({block: 'nearest'});
  }, [index, open]);
  const go = (page?: Page) => { if (page) { setOpen(false); onGo(page.path); } };
  return <>
    <button className="page-find" type="button" onClick={show} title="搜索功能 · ⌘ K / Ctrl K" aria-label="搜索功能">
      <svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8" aria-hidden="true">
        <circle cx="10" cy="10" r="7"/><path d="m15 15 6 6"/>
      </svg><span>搜索功能</span><kbd>⌘ K</kbd>
    </button>
    {open && createPortal(
      <div className="page-find-mask" onMouseDown={e => { if (e.target === e.currentTarget) setOpen(false); }}>
        <div className="page-find-dialog" ref={ref} role="dialog" aria-modal="true" aria-label="功能搜索"
          onKeyDown={e => {
            if (e.nativeEvent.isComposing) return;
            if (e.key === 'Escape') { e.preventDefault(); setOpen(false); }
            if ((e.key === 'ArrowDown' || e.key === 'ArrowUp') && pages.length) {
              e.preventDefault();
              setIndex((index + (e.key === 'ArrowDown' ? 1 : -1) + pages.length) % pages.length);
            }
          }}>
          <div className="page-find-line">
            <input type="text" value={query} aria-label="搜索内容" role="combobox" aria-expanded="true"
              aria-controls="page-find-list" aria-activedescendant={pages[index] ? 'pf-' + index : undefined}
              placeholder={owner || admin ? '输入功能、旧名称或消息编号' : '输入功能或旧名称'}
              onChange={e => { setQuery(e.target.value); setIndex(0); }}
              onKeyDown={e => { if (e.key === 'Enter' && !e.nativeEvent.isComposing) go(pages[index]); }} />
            <button type="button" className="ghost-button" onClick={() => setOpen(false)}>关闭</button>
          </div>
          <div id="page-find-list" role="listbox" aria-label="匹配的功能">
            {pages.map((page, i) => <button type="button" key={page.path} role="option" tabIndex={-1}
              id={'pf-' + i} aria-selected={index === i} onClick={() => go(page)}>{page.label}</button>)}
            {!pages.length && <p role="status">找不到匹配的功能</p>}
          </div>
        </div>
      </div>, document.body)}
  </>;
}
