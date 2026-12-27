import { useState } from 'react';
import type { Item } from './api';
import { Dialog, Original, precise } from './shared';

export function biliTarget(item: Item) {
  const { bvid, cid, page } = item.details;
  if (item.hidden || item.platform !== 'bilibili' || item.details.kind !== 'bilibili' ||
      !bvid || !/^BV1[1-9A-HJ-NP-Za-km-z]{9}$/.test(bvid) || !cid || !Number.isSafeInteger(cid) || cid < 1 ||
      !page || !Number.isSafeInteger(page) || page < 1) return null;
  return { bvid, cid, page };
}

/** The owner's preview never calls the activity or progress APIs. Use cid, not a mutable part index. */
export function BiliPlayer({ item, at }: {item: Item; at?: number}) {
  const [open, setOpen] = useState(false);
  const target = biliTarget(item);
  const duration = item.details.duration_sec;
  const start = at ?? 0;
  if (!target || !Number.isFinite(start) || start < 0 || (duration && start >= duration)) return null;

  const { bvid, cid, page } = target;
  const label = at == null ? 'B 站预览' : '预览 ' + precise(at);
  const params = new URLSearchParams({ bvid, cid: String(cid), t: String(start), autoplay: '0', refer: '0' });
  const original = new URL('https://www.bilibili.com/video/' + bvid);
  original.searchParams.set('p', String(page));
  if (start) original.searchParams.set('t', String(Math.floor(start)));
  return <>
    <button type="button" className="button button--small vid-bili-preview" aria-haspopup="dialog"
      title="使用 B 站官方播放器，可能产生站内记录" onClick={() => setOpen(true)}>{label}</button>
    {open && <Dialog label="哔哩哔哩 · 我的预览" close={() => setOpen(false)}>
      <div className="vid-stack">
        <h3>{item.title} · P{page} · {precise(start)}</h3>
        <iframe className="vid-bili-player" title="哔哩哔哩官方播放器"
          src={'https://player.bilibili.com/player.html?' + params}
          sandbox="allow-scripts allow-same-origin allow-presentation" referrerPolicy="no-referrer" allowFullScreen />
        <p>播放和定位由 B 站提供。你的操作不会改变她的进度。如果画面未显示，请去原站查看。</p>
        <div><Original url={original.href} /></div>
      </div>
    </Dialog>}
  </>;
}
