import { useEffect, useRef, useState } from 'react';
import { failure, videoApi, type Item, type Player } from './api';
import { Dialog, ErrorNote, Original } from './shared';

function eligible(item?: Item) {
  return item && item.details.kind === 'link' && item.details.type !== 'note' && !item.hidden;
}

export function DouyinPlayer({ item, next, advance }: {item: Item; next?: Item; advance?: (id: string) => void}) {
  const [openId, setOpenId] = useState<string>();
  const [player, setPlayer] = useState<Player>();
  const [error, setError] = useState('');
  const controller = useRef<AbortController | null>(null);
  function close() {
    controller.current?.abort();
    setOpenId(undefined);
    setPlayer(undefined);
    setError('');
  }
  useEffect(() => () => controller.current?.abort(), []);
  useEffect(() => {
    if (openId && (openId !== item.id || !eligible(item))) close();
  }, [item, openId]);
  if (!eligible(item)) return null;
  async function load(target: Item) {
    controller.current?.abort();
    const task = controller.current = new AbortController();
    setPlayer(undefined);
    setError('');
    setOpenId(target.id);
    if (target.id !== item.id) advance?.(target.id);
    try {
      const data = await videoApi.player(target.id, task.signal);
      if (task.signal.aborted) return;
      if (!/^[1-9][0-9]{0,23}$/.test(data.video_id) ||
          (target.details.id && target.details.id !== data.video_id)) {
        setError('无法核对作品编号，请到原站查看。');
        return;
      }
      setPlayer(data);
    } catch (e) {
      if (!task.signal.aborted) setError(failure(e));
    }
  }
  return <div className="vid-stack">
    <p>点击后才会向抖音核对链接并加载官方播放器，可能留下站内记录。仅供你预览。</p>
    <div><button className="button button--primary" onClick={() => void load(item)}>加载官方预览</button></div>
    {openId === item.id && <Dialog label="抖音 · 我的预览" close={close}>
      <div className="vid-stack">
        {!player && !error && <p role="status">正在核对公开播放器…</p>}
        {player && <>
          <h3>{player.title || item.title}</h3>
          <iframe className="vid-douyin-player" title="抖音官方播放器"
            data-wide={!!(player.width && player.height && player.width > player.height)}
            src={'https://open.douyin.com/player/video?vid=' + player.video_id + '&autoplay=0'}
            sandbox="allow-scripts allow-same-origin allow-presentation" referrerPolicy="no-referrer" allowFullScreen />
          <p>播放由抖音提供。如果画面未显示，请去原站。她不会收到播放内容。</p>
        </>}
        <ErrorNote error={error} retry={() => void load(item)} />
        <div className="vid-actions">
          <Original url={item.details.url} />
          {advance && next && eligible(next) && <button className="button" onClick={() => void load(next)}>
            预览下一条
          </button>}
        </div>
      </div>
    </Dialog>}
  </div>;
}
