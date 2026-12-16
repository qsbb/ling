import { useEffect, useRef, useState } from 'react';
import { api, personaId } from '../../api';
import { explainError } from '../../errors';
import type { PersonaAppearance, PersonaSummary } from '../../types';
import { personaTitle } from './helpers';
import { Wardrobe } from './Wardrobe';

function Portrait({ id, changed }: { id: string; changed: (dirty: boolean) => void }) {
  const [saved, setSaved] = useState<PersonaAppearance | null>(null);
  const [prompt, setPrompt] = useState('');
  const [image, setImage] = useState<string | null>(null);
  const [error, setError] = useState('');
  const [notice, setNotice] = useState('');
  const [busy, setBusy] = useState(false);
  const [reload, setReload] = useState(0);
  const input = useRef<HTMLInputElement>(null);
  const dirty = !!saved && (prompt !== saved.character_prompt || image !== saved.reference_image);
  useEffect(() => { changed(dirty || busy); }, [dirty, busy, changed]);

  function restore(data: PersonaAppearance) {
    setSaved(data);
    setPrompt(data.character_prompt);
    setImage(data.reference_image);
    setError('');
    setNotice('');
  }
  useEffect(() => {
    const controller = new AbortController();
    api.getAppearance(id, controller.signal).then(data => {
      if (!controller.signal.aborted) restore(data);
    }, e => { if (!controller.signal.aborted) setError(explainError(e).reason); });
    return () => controller.abort();
  }, [id, reload]);

  function choose(file?: File) {
    if (!file) return;
    setNotice('');
    if (file.size > 5 * 1024 * 1024 || !['image/png', 'image/jpeg', 'image/webp'].includes(file.type)) {
      setError('请选择 5 MB 以内的 PNG、JPEG 或 WebP 图片。');
      return;
    }
    const reader = new FileReader();
    setBusy(true);
    reader.onloadend = () => {
      if (typeof reader.result === 'string') {
        setImage(reader.result);
        setError('');
      } else setError('图片读取失败，请重新选择。');
      setBusy(false);
    };
    reader.readAsDataURL(file);
  }

  async function save() {
    if (!saved || busy || !dirty) return;
    setBusy(true);
    setNotice('');
    try {
      restore(await api.saveAppearance(id, {
        revision: saved.revision,
        character_prompt: prompt,
        ...(image === saved.reference_image ? {} : { reference_image: image }),
      }));
      setNotice('外观已保存');
    } catch (e) {
      setError(explainError(e).reason);
    } finally {
      setBusy(false);
    }
  }

  return <section className="panel look-portrait">
    {error && <p role="alert">{error} <button type="button" className="button button--small"
      onClick={() => setReload(n => n + 1)}>重新读取</button></p>}
    {!saved && !error && <p role="status">正在读取角色外观…</p>}
    {saved && <div className="look-grid">
      <div>
        <input ref={input} type="file" hidden aria-label="选择角色参考图" accept="image/png,image/jpeg,image/webp"
          onChange={e => { choose(e.target.files?.[0]); e.target.value = ''; }} />
        <button className="look-image" type="button" disabled={busy} onClick={() => input.current?.click()}>
          {image ? <img src={image} alt="角色参考图" /> : <><span aria-hidden="true">＋</span>添加参考图</>}
        </button>
        {image && <div className="look-image-actions">
          <button className="button button--small" disabled={busy} onClick={() => input.current?.click()}>更换图片</button>
          <button className="button button--small" disabled={busy} onClick={() => { setImage(null); setNotice(''); }}>移除</button>
        </div>}
      </div>
      <div className="look-text">
        <label className="mem-field">
          <span>角色提示词</span>
          <textarea value={prompt} disabled={busy} maxLength={2000} rows={5}
            placeholder="描述发色、眼睛、标志性配饰等稳定的外观特征"
            onChange={e => { setPrompt(e.target.value); setNotice(''); }} />
        </label>
        <small>参考图与提示词可单独使用。只有生图时勾选的资料才会发给所选模型。</small>
        <div className="look-image-actions">
          <button type="button" className="button button--primary" disabled={!dirty || busy} onClick={() => void save()}>保存外观</button>
          {dirty && <button className="button" disabled={busy} onClick={() => restore(saved)}>撤销修改</button>}
          {notice && <span role="status">{notice}</span>}
        </div>
      </div>
    </div>}
  </section>;
}

export function Appearance() {
  const [personas, setPersonas] = useState<PersonaSummary[] | null>(null);
  const [selected, setSelected] = useState('');
  const [current, setCurrent] = useState('');
  const [error, setError] = useState('');
  const [dirty, setDirty] = useState(false);
  useEffect(() => {
    const controller = new AbortController();
    api.listPersonas(controller.signal).then(({ items, activePersonaId }) => {
      if (controller.signal.aborted) return;
      setPersonas(items);
      setCurrent(activePersonaId ?? '');
      if (activePersonaId && items.some(item => personaId(item) === activePersonaId)) setSelected(activePersonaId);
    }, e => { if (!controller.signal.aborted) setError(explainError(e).reason); });
    return () => controller.abort();
  }, []);
  if (error) return <p role="alert">{error}</p>;
  if (!personas) return <p role="status">正在读取人设…</p>;
  if (!personas.length) return <p>请先在人设列表中创建角色。</p>;
  return <div className="persona-looks">
    <label className="look-choice">人设
      <select value={selected} disabled={dirty} onChange={e => setSelected(e.target.value)}>
        {!selected && <option value="">选择人设</option>}
        {personas.map(item => <option key={personaId(item)} value={personaId(item)}>
          {personaTitle(item)}{personaId(item) === current ? ' · 当前生效' : ''}
        </option>)}
      </select>
    </label>
    {selected && <>
      <Portrait key={selected} id={selected} changed={setDirty} />
      <Wardrobe key={'clothes-' + selected} persona={selected} />
    </>}
  </div>;
}
