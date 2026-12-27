import { useContext } from 'react';
import { navigate } from '../route';
import { AppStatusContext, available, devices, groups, names, visibleApps, type App, type Device } from './apps';

const symbols: Record<App, [string, string]> = {
  desk: ['#a66840','M4 5h16l2 7v8H2v-8l2-7Z M2 12h20 M10 12v3h4v-3 M8 8h8'],
  wardrobe: ['#946477','M8 4l-6 4 3 5 2-1v9h10v-9l2 1 3-5-6-4a4 4 0 0 1-8 0z'],
  phone: ['#418476','M7 2h10v20H7z M10 18h4'], computer: ['#526a8c','M2 4h20v13H2z M12 17v4 M7 21h10'],
  bilibili: ['#ed7196','M8 6 5 3m11 3 3-3M5 6h14a3 3 0 0 1 3 3v8a3 3 0 0 1-3 3H5a3 3 0 0 1-3-3V9a3 3 0 0 1 3-3ZM8 11v3m8-3v3'],
  douyin: ['#222436','M14 3v13a4.6 4.6 0 1 1-4.6-4.6M14 3c.2 3.5 2.6 6 6 6'],
  music: ['#9073be','M9 17V6l11-3v12M9 10l11-3M9 17a3.5 3 0 1 1-7 1 3.5 3 0 0 1 7-1Zm11-2a3.5 3 0 1 1-7 1 3.5 3 0 0 1 7-1Z'],
  novel: ['#b18a55','M12 6Q7 3 2 5v14q5-2 10 1 5-3 10-1V5Q17 3 12 6v14'],
  game: ['#617fbd','M8 6h8q4 0 5 5l1 6c.2 3.2-2.1 4-4 2l-3-3H9l-3 3c-2 2-4.2 1.2-4-2l1-6q1-5 5-5ZM6 11h4m-2-2v4m7-1h.2m2.6-2h.2'],
  qq: ['#5088ba','M7 9a5 6 0 0 1 10 0l1 2c3 4 1.4 5.7-.5 4-.6 3.4-2.5 5-5.5 5s-5-1.6-5.5-5c-2 1.7-3.4 0-.5-4ZM8 18l-2 2h4m6-2 2 2h-4M6.5 11q5.5 2 11 0M10 8v.4m4-.4v.4'],
  wx: ['#4b9c78','M9 16H7l-3 2 .6-3C-.6 11 2 4 9 4c4 0 7 2 7 5M8 9h.1M12 9h.1M16 10a6 5 0 0 0 0 10h2l3 1-.6-2.6A6 5 0 0 0 16 10ZM14 14h.1M18 14h.1'],
  sessions: ['#7281aa','M3 5h18v14H3z M7 10h10 M7 14h6'],
  art: ['#c77946','M5 14L16 3l5 5-11 11-7 2z M5 14l5 5 M14 5l5 5'],
  cam: ['#516377','M2 7h5l2-3h6l2 3h5v13H2z M16 13a4 4 0 1 1-8 0 4 4 0 1 1 8 0'],
  album: ['#8872a3','M3 4h18v16H3z M4 17l6-7 4 5 3-3 4 5 M16 8h1'],
  live: ['#c66772','M3 6h13v12H3z M16 11l5-3v8l-5-3z'],
  desktop: ['#566e87','M2 4h20v13H2z M12 17v4 M7 21h10'],
  web: ['#358d9f','M21 12a9 9 0 1 1-18 0 9 9 0 1 1 18 0 M3 12h18 M12 3q-8 9 0 18 8-9 0-18'],
  calendar: ['#b65743','M3 6h18v15H3z M3 10h18 M8 3v5 M16 3v5 M8 14h2 M14 14h2 M8 17h2'],
  books: ['#8f794d','M3 4h5v16H3z M8 4h5v16H8z M14 5l4-1 3 15-4 1z'],
};

export function Glyph({ id }: { id: App }) {
  const [color, path] = symbols[id];
  return <span className="dorm-glyph" style={{ backgroundColor: color }} aria-hidden="true">
    <svg viewBox="0 0 24 24" width="23" height="23" fill="none" stroke="currentColor"
         strokeWidth="1.7" strokeLinecap="round" strokeLinejoin="round"><path d={path} /></svg>
  </span>;
}

type Open = (id: App, x?: number, y?: number) => void;

function Tiles({ ids, owner, open, selected, preview }: {
  ids: App[]; owner: boolean; open: Open; selected?: App; preview?: (id: App) => void;
}) {
  const { desktopPending, liveLabel } = useContext(AppStatusContext);
  return <div className="app-tiles">{ids.map(id => {
    const enabled = available(id, owner);
    const pending = id === 'desktop' && desktopPending;
    const path = id === 'live' ? '/live' : id === 'desktop' ? desktopPath(desktopPending) : null;
    const status = !enabled ? '未接入' : pending ? '待确认' : id === 'live' ? liveLabel : null;
    return (
      <button type="button" key={id} disabled={!enabled} data-app={id}
        aria-pressed={preview && enabled && !path ? id === selected : undefined}
        onClick={event => {
          if (path) navigate(path);
          else if (preview && event.detail) preview(id);
          else open(id);
        }}
        onDoubleClick={preview && !path ? event => open(id, event.clientX, event.clientY) : undefined}>
        <Glyph id={id} />
        <span>{names[id]}</span>
        {status && <small data-pending={pending} title={status}>{status}</small>}
      </button>
    );
  })}</div>;
}

export function desktopPath(pending?: boolean) {
  return pending ? '/desktop?tab=computer' : '/desktop';
}

export function AppDrawer({ owner, selected, preview, open }: {
  owner: boolean; selected: App; preview?: (id: App) => void; open: Open;
}) {
  return <div className="dorm-drawer">
    {groups.map(([label, entries]) => {
      const ids = visibleApps(entries, owner);
      return ids.length > 0 && (
        <section key={label} aria-label={label}>
          <h2>{label}</h2>
          <Tiles ids={ids} owner={owner} selected={selected} preview={preview} open={open} />
        </section>
      );
    })}
  </div>;
}

// Only go back when this visit actually pushed the child over its parent.
// A pasted bookmark or a link from the overview has no such history entry.
export function openPanel(path: string, parent: string) {
  const direct = window.location.pathname + window.location.search === parent;
  navigate(path, { state: direct ? { dormParent: parent } : undefined });
}

export function DeviceApps({ device, owner }: { device: Device; owner: boolean }) {
  const room = '/dashboard?view=room';
  const open = (app: App) => {
    const parent = window.location.search === '?view=room' ? room : room + '&app=' + device;
    openPanel(room + '&app=' + app + '&from=' + device, parent);
  };
  return <Tiles ids={visibleApps(devices[device], owner)} owner={owner} open={open} />;
}
