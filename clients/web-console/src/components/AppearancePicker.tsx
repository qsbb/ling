import { useId, useSyncExternalStore } from 'react';
import { appearanceStore, applyPalette, applyTheme, modes, palettes, type Palette, type ThemeMode } from '../theme';
import { CheckIcon, CloseIcon, ThemeIcon } from './Icons';
import './appearance-picker.css';

export function AppearancePicker() {
  const id = useId();
  const { subscribe, getSnapshot, getServerSnapshot } = appearanceStore;
  const { mode, palette } = useSyncExternalStore(subscribe, getSnapshot, getServerSnapshot);
  const current = palettes[palette] + ' · ' + modes[mode];

  return (
    <div className="sidenav__theme">
      <button type="button" className="btn sidenav__theme-btn" popoverTarget={id} aria-haspopup="dialog"
        data-testid="theme-toggle" data-theme-mode={mode} aria-label={'外观，当前' + current} title={'外观 · ' + current}>
        <span className="sidenav__theme-icon" aria-hidden="true"><ThemeIcon mode={mode} size={17} /></span>
        <span className="sidenav__theme-label">{current}</span>
        <span className="sidenav__sample" aria-hidden="true" />
      </button>

      <div id={id} className="appearance" popover="auto" role="dialog" aria-labelledby={id + '-title'}>
        <div className="appearance__head">
          <h2 id={id + '-title'}>外观</h2>
          <button className="icon-button" type="button" aria-label="关闭外观" popoverTarget={id} popoverTargetAction="hide">
            <CloseIcon size={17} />
          </button>
        </div>

        <div className="appearance__modes" role="radiogroup" aria-label="明暗模式">
          {(Object.keys(modes) as ThemeMode[]).map(option => (
            <label className="appearance__option" key={option}>
              <input type="radio" name={id + '-mode'} value={option}
                checked={option === mode} onChange={() => applyTheme(option)} />
              <ThemeIcon mode={option} size={16} />
              {modes[option]}
            </label>
          ))}
        </div>
        <div className="appearance__title" id={id + '-palette'}>配色</div>
        <div className="appearance__palettes" role="radiogroup" aria-labelledby={id + '-palette'}>
          {(Object.keys(palettes) as Palette[]).map(option => (
            <label className="appearance__option" key={option}>
              <input type="radio" name={id + '-palette'} value={option}
                checked={option === palette} onChange={() => applyPalette(option)} />
              <span className="appearance__sample" data-palette={option} aria-hidden="true">
                <span /><span /><span />
              </span>
              {palettes[option]}
              {option === palette && <CheckIcon size={15} />}
            </label>
          ))}
        </div>
      </div>
    </div>
  );
}
