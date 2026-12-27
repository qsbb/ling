import { useLayoutEffect, useRef, useState } from 'react';
import { PageTabPanel, PageTabs } from '../../components/PageTabs';
import { PlusIcon, RefreshIcon, SlidersIcon } from '../../components/Icons';
import { createUuid } from '../../format';
import { navigate, useLocationHref } from '../../route';
import { ApiError } from '../../api';
import { AddVideos } from './AddVideos';
import { SearchVideos, ShortFeed } from './Discover';
import { Library, WorkDetail } from './Library';
import { failure, videoApi, type Control, type Discovery, type Item, type Overview, type Platform, type Tab } from './api';
import { Dialog, ErrorNote, ItemButton, Progress, backVideo, dateLabel, earlierOnly, goVideo, metadata, platformName, tabs, useOverview } from './shared';
import './video.css';

const stages = { queued: '等待她选择', choosing: '她在挑选', reading: '正在读取', paused: '已暂停', ended: '本轮已结束' };

function Access({ data, close }: {data: Overview; close: () => void}) {
  const c = data.capabilities;
  return <Dialog label="来源与权限" close={close}>
    <div className="vid-stack">
      {data.platform === 'bilibili' ? <>
        <h3>哔哩哔哩 · 公开来源</h3>
        <p>搜索与热门{c.search ? '已开启' : '已关闭'}，视频读取{c.read ? '已开启' : '已关闭'}。公开内容能否获取取决于原站和作品。</p>
        {!c.read && <p>服务端已停用 B 站视频读取。恢复前仍可管理已有作品。</p>}
        <a href="/extensions?tab=capabilities">查看工具活动与搜索权限 →</a>
      </> : <>
        <h3>抖音 · 官方预览</h3>
        <p>保存分享链接不会访问抖音。点击预览后才向抖音核对视频编号、加载官方播放器，可能产生站内记录。
          只有你能看预览，她不会接收播放内容。图文、推荐流、搜索和互动在原站进行。</p>
        <h3>自有短片与图集</h3>
        <p>{c.local_clips ? '可提取视频画面。' : '未找到视频解码工具，可先添加静态图片。'}
          {c.can_analyze_uploads ? '允许媒体分析。' : '媒体分析还需要授权。'}只保存采样画面或缩略图。</p>
        <a href="/settings/privacy">管理媒体描述与外部上传授权 →</a>
      </>}
      <p>未连接平台账号。去原站会使用你浏览器中的登录状态，可能产生站内历史。片库里的收藏、稍后看和隐藏只在 Ling 生效。</p>
      <p>邀请后，她可以略过、稍后再看或分批理解。每次选择和理解都可能调用模型。关闭页面不会停止已经开始的活动。</p>
      <a href="/settings/model?tab=profiles">查看模型配置 →</a>
    </div>
  </Dialog>;
}

type Controls = {
  data: Overview; busy: boolean; command: (action: Control) => void; invite: (id?: string) => void;
  browse: (page: number) => void;
  add: () => void; open: (id: string) => void;
};

function SessionButtons({ data, busy, command, compact }: Pick<Controls, 'data' | 'busy' | 'command'> & {compact?: boolean}) {
  const s = data.session;
  if (!s) return null;
  return <div className="vid-actions">
    {s.stage === 'paused' ? <button className="button button--primary" disabled={busy} onClick={() => command('resume')}>
      {s.manual ? '允许继续' : '邀她继续'}
    </button> : <button className="button button--primary" disabled={busy} onClick={() => command('pause')}>暂停</button>}
    {!compact && s.stage === 'paused' && !s.manual && s.not_before &&
      <button className="button" disabled={busy} onClick={() => command('pause')}>保持暂停</button>}
    {!compact && <button className="button" disabled={busy} onClick={() => command('end')}>结束这次</button>}
  </div>;
}

function Now(props: Controls & {compact?: boolean}) {
  const { data, busy, invite, open, compact, add } = props;
  const { session: s, pending, recent, last_session: last, capabilities, other_platform: other } = data;
  const current = s ? s.items.find(i => i.id === s.current) : undefined;
  const resume = recent.find(i => Object.values(i.progress).some(p => p.more));
  const front = s ? current : pending[0] ?? resume ?? recent[0];
  const canRead = data.platform === 'bilibili' ? capabilities.read : capabilities.can_analyze_uploads;
  const canInvite = !s && !other && canRead && (!!pending.length || !!resume);
  const canBrowse = !s && !other && !compact && data.platform === 'bilibili' && capabilities.search && canRead;
  const nextPage = last?.popular?.more ? last.popular.page + 1 : 1;
  const status = s ? stages[s.stage] : other ? '她在' + platformName[other] + '有一轮浏览' :
    pending.length ? '等她挑选' : resume ? '上次看到这里' : front ? '最近看过' : '还没有观看记录';
  const entries = s ? s.items.filter(i => i.id !== current?.id) : pending.filter(i => i.id !== front?.id);
  const extra = recent.filter(i => i.id !== front?.id && !entries.some(entry => entry.id === i.id));
  const note = front?.latest?.evidence.note;
  const quickAdd = data.platform === 'bilibili' ? '推荐给她' : '添加到片库';
  return <div className={compact ? 'vid-stack' : 'vid-grid'}>
    <div className="vid-stack">
      <section className="vid-hero">
        <div className="vid-between">
          <strong className="vid-status" data-running={s?.state === 'running'} aria-live="polite">{status}</strong>
          {s && <small>本次已确认 {s.count} 批</small>}
        </div>
        {s?.popular && <div>
          <strong>公开热门 · 第 {s.popular.page} 页</strong>
          <p>{s.popular.remaining == null ? '由她决定要不要打开这一页。' :
            s.popular.remaining ? '还有 ' + s.popular.remaining + ' 条可以选择。' : '这页没有更多候选。'}</p>
        </div>}
        {front ? <div className="vid-stack">
          <div><h2>{front.title}</h2><p>{metadata(front)}</p></div>
          <Progress item={front} />
          {note && !compact && <p className="vid-note">{note}</p>}
        </div> : !s && !other && <div>
          <h2>{data.platform === 'bilibili' ? '今天想给她看点什么？' : '从一段短片开始'}</h2>
          <p>{data.platform === 'bilibili' ?
            (canRead ? '递一条链接，或挑好分集和起点。她会按自己的兴趣决定看什么。' : 'B 站视频读取已关闭，已有片库仍可查看。') :
            '存一条抖音分享供自己预览，或递给她有权提供的短片和图集。'}</p>
        </div>}
        {s?.reason && <p role="status">{s.reason}</p>}
        {s?.not_before && <p>最早在 {dateLabel(s.not_before)} 重新考虑。</p>}
        <div className="vid-actions">
          {s && <SessionButtons {...props} />}
          {compact && !s && <button className="button button--primary" onClick={add}>{quickAdd}</button>}
          {!compact && canInvite && <button className="button button--primary" disabled={busy} onClick={() => invite(pending.length ? undefined : resume?.id)}>
            {pending.length ? '请她现在看' : resume && earlierOnly(resume) ? '邀她补看' : '邀她继续'}
          </button>}
          {!compact && !s && !other && !front && <button className="button" onClick={() => goVideo('discover')}>去发现</button>}
          {canBrowse && <button className={canInvite ? 'button' : 'button button--primary'}
            disabled={busy} onClick={() => props.browse(nextPage)}>
            {nextPage === 1 ? '请她逛热门' : '邀她逛热门第 ' + nextPage + ' 页'}
          </button>}
          {!compact && front && <button className="button" onClick={() => open(front.id)}>查看详情</button>}
          {other && <button className="button" onClick={() => navigate('/dashboard?view=apps&app=' + other)}>查看{platformName[other]}</button>}
        </div>
        {canBrowse ? <p>每次只邀请她浏览一页公开热门。她可以跳过或结束，选片与理解可能产生模型费用。</p> :
          canInvite && !compact && <p>由她决定是否看，可能产生模型费用。</p>}
      </section>
      {!s && last && <div className="vid-footnote">
        <strong>上一轮</strong><p>{last.reason} · 确认 {last.count} 批</p>
      </div>}
      {s && !compact && <p>返回或关闭页面会保留当前活动。</p>}
      {!canRead && pending.length > 0 && <p>{data.platform === 'douyin' ?
        '请在来源与权限中核对媒体分析授权。' : '视频读取已停用。'}</p>}
    </div>
    {!compact && <div className="vid-stack">
      {!!entries.length && <section>
        <h3>{s ? '本轮片单' : '其他待选'}</h3>
        {entries.map(i => <ItemButton key={i.id} item={i} open={open} />)}
      </section>}
      {s && pending.some(i => !s.items.some(x => x.id === i.id)) && <section>
        <h3>新收到的建议</h3>
        {pending.filter(i => !s.items.some(x => x.id === i.id)).map(i => <ItemButton key={i.id} item={i} open={open} />)}
      </section>}
      {!!extra.length && <section><h3>最近看过</h3>
        {extra.map(i => <ItemButton key={i.id} item={i} open={open} />)}
      </section>}
      {!entries.length && !extra.length && !s && !front && <section className="vid-intro">
        <h3>{data.platform === 'bilibili' ? '可以从这里开始' : '可用来源'}</h3>
        {data.platform === 'bilibili' ? <>
          <p>发现　{capabilities.search ? '搜索作品、浏览热门' : '公开搜索暂未开启'}</p>
          <p>片库　找回发过的建议、收藏和进度</p>
        </> : <>
          <p>抖音分享　你可以预览公开作品</p>
          <p>本地片单　逐张看图，按采样点看短片</p>
        </>}
      </section>}
    </div>}
  </div>;
}

function revisionKey(items: Item[]) {
  return items.map(item => item.id + '.' + item.revision).join(',');
}

export function VideoApp({ platform, expanded, expand }: {platform: Platform; expanded: boolean; expand: () => void}) {
  const query = new URLSearchParams(useLocationHref().split('?')[1]);
  const tab: Tab = tabs.find(t => t.key === query.get('tab'))?.key ?? 'now';
  const item = expanded ? query.get('item') : null;
  // Keep an existing list for back navigation. A direct activity link needs only the detail.
  const [openedTabs, setOpenedTabs] = useState(expanded && !item);
  const [revision, refresh] = useState(0);
  const { data, error } = useOverview(platform, revision);
  const [editor, setEditor] = useState<string>();
  const [shown, setShown] = useState(false);
  const [access, setAccess] = useState(false);
  const [search, setSearch] = useState<Discovery>();
  const [busy, setBusy] = useState(false);
  const [updateError, setUpdateError] = useState('');
  const root = useRef<HTMLDivElement>(null);
  const invitation = useRef<{key: string; token: string} | undefined>(undefined);
  const returnScroll = useRef(0);
  const previous = useRef<string | null>(null);
  const changed = () => refresh(r => r + 1);
  const open = (id: string) => {
    if (!expanded) { expand(); return; }
    if (item === id) return;
    goVideo(tab, id);
  };
  useLayoutEffect(() => {
    if (expanded && !item) setOpenedTabs(true);
    const el = root.current?.closest('.dorm-content');
    if (!el) return;
    if (item && !previous.current) returnScroll.current = el.scrollTop;
    el.scrollTop = !item && previous.current ? returnScroll.current : 0;
    if (item || previous.current) root.current?.focus({ preventScroll: true });
    previous.current = item;
    setUpdateError('');
  }, [tab, item, expanded]);

  async function run(job: () => Promise<unknown>, toNow = false) {
    if (busy) return;
    setBusy(true);
    setUpdateError('');
    try {
      await job();
      if (toNow && expanded && root.current?.isConnected) goVideo('now');
    } catch (cause) {
      setUpdateError(failure(cause));
      if (cause instanceof ApiError && cause.status > 0 && cause.status < 500) invitation.current = undefined;
    } finally { setBusy(false); changed(); }
  }
  function invite(id?: string, replay = false, start?: number, popularPage?: number) {
    const key = JSON.stringify([platform, id, replay, start, popularPage]);
    if (invitation.current?.key !== key) invitation.current = { key, token: createUuid() };
    const { token } = invitation.current;
    void run(async () => {
      await videoApi.invite(platform, token, id, replay, start, popularPage);
      invitation.current = undefined;
    }, true);
  }

  const command = (action: Control) => {
    const session = data?.session;
    if (session) void run(() => videoApi.control(platform, session, action));
  };
  const bili = platform === 'bilibili';
  const edit = (source: string) => { setEditor(source); setShown(true); };
  const add = () => edit('');
  const title = bili ? '推荐给她' : '添加到片库';
  const badge = bili ? (data?.capabilities.search ? '公开搜索' : '搜索已关') +
    (data?.capabilities.read ? ' · 公开读取' : ' · 读取已关') : '官方预览 · 自有素材';
  const version = data ? revision + '/' + revisionKey([...data.pending, ...data.recent, ...(data.session?.items ?? [])]) : '';
  const browse = (page: number) => invite(undefined, false, undefined, page);
  const controls = { data: data!, busy, command, invite, open, add, browse };

  return <div ref={root} tabIndex={-1} className="video-app vid-stack" data-platform={platform} data-compact={!expanded}>
    <ErrorNote error={error} retry={changed} />
    <ErrorNote error={updateError} />
    {!data && !error && <p role="status">正在读取片库…</p>}
    {data && <>
      {expanded ? <>
        {!item && <div className="vid-between vid-nav">
          <PageTabs label={platformName[platform] + '页面'} tabs={tabs} current={tab} onSelect={next => goVideo(next)} />
          <div className="vid-actions">
            <button className="button button--ghost" aria-label="刷新片库" title="刷新片库" disabled={busy} onClick={changed}><RefreshIcon /></button>
            <button className="button button--primary" onClick={add}><PlusIcon />{title}</button>
          </div>
        </div>}
        <div className="vid-between">
          {item && <strong>作品详情</strong>}
          <button className="vid-access" onClick={() => setAccess(true)} aria-label="来源与权限">
            <SlidersIcon />{badge} · 未连接账号
          </button>
          {data.session && (item || tab !== 'now') && <SessionButtons {...controls} />}
        </div>
        {(openedTabs || !item) && <div hidden={!!item}>
          <PageTabPanel tab="now" current={tab}><Now {...controls} /></PageTabPanel>
          <PageTabPanel tab="discover" current={tab} keepMounted={bili}>
            {bili ? <SearchVideos enabled={data.capabilities.search} read={data.capabilities.read} add={edit} related={search} /> :
              <ShortFeed revision={version} open={open} data={data} active={!item} />}
          </PageTabPanel>
          <PageTabPanel tab="library" current={tab}>
            <Library data={data} open={open} revision={version} />
          </PageTabPanel>
        </div>}
        {item && <WorkDetail key={item} data={data} id={item} activity={query.get('activity')}
          revision={version} add={edit} busy={busy} invite={invite}
          changed={changed} back={backVideo} search={request => { setSearch(request); goVideo('discover'); }} />}
      </> : <>
        <Now {...controls} compact />
        <button className="vid-access" onClick={() => setAccess(true)}><SlidersIcon />{badge}</button>
      </>}
      {editor != null && <AddVideos key={editor} data={data} initial={editor} close={() => setEditor(undefined)}
        shown={shown} suspend={() => setShown(false)}
        changed={changed} busy={busy} open={open} invite={invite} />}
      {access && <Access data={data} close={() => setAccess(false)} />}
    </>}
  </div>;
}
