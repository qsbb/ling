import { useCallback, useEffect, useState } from 'react';
import { api } from '../../api';
import { explainError, type ExplainedError } from '../../errors';
import type { UserPreferencesResponse, VideoMode } from '../../types';
import { AlertIcon, RefreshIcon } from '../Icons';

/** 视频读取方式偏好（抽帧 / 原生视频输入），保存至 user_preferences，即时生效。 */
export function VideoModeSection() {
  const [prefs, setPrefs] = useState<UserPreferencesResponse | null>(null);
  const [error, setError] = useState<ExplainedError | null>(null);
  const [saving, setSaving] = useState(false);
  const [message, setMessage] = useState<string | null>(null);

  const load = useCallback(async () => {
    try {
      setPrefs(await api.userPreferences());
      setError(null);
    } catch (err) {
      setError(explainError(err));
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  const choose = async (mode: VideoMode) => {
    if (!prefs || prefs.video_mode === mode) return;
    setSaving(true);
    setMessage(null);
    try {
      const next = await api.setVideoMode(mode);
      setPrefs(next);
      setMessage(
        mode === 'native'
          ? '已保存：直接把视频交给模型（不支持时会自动退回抽帧）'
          : '已保存：按固定间隔抽帧',
      );
    } catch (err) {
      setError(explainError(err));
    } finally {
      setSaving(false);
    }
  };

  if (error && !prefs) {
    return (
      <section className="settings-tile settings-tile--video" data-settings-group="video-mode">
        <div className="banner banner--error" role="status">
          <AlertIcon />
          <div>
            <strong>没能读取视频读取方式</strong>
            <div className="banner__detail">{error.reason}</div>
          </div>
          <button type="button" className="button button--small" onClick={() => void load()}>
            <RefreshIcon /> 重试
          </button>
        </div>
      </section>
    );
  }

  const current = prefs?.video_mode ?? 'frames';
  return (
    <section className="settings-tile settings-tile--video" data-settings-group="video-mode">
      <fieldset className="settings-tile__body" disabled={saving}>
        <legend className="settings-tile__legend">交给模型的方式</legend>
        <label>
          <input
            type="radio"
            name="video-mode"
            value="frames"
            checked={current === 'frames'}
            onChange={() => void choose('frames')}
            data-testid="settings-video-mode-frames"
          />
          抽帧（默认）：任何供应商都能用；按固定间隔抽几帧交给视频模型看。
        </label>
        <label>
          <input
            type="radio"
            name="video-mode"
            value="native"
            checked={current === 'native'}
            onChange={() => void choose('native')}
            data-testid="settings-video-mode-native"
          />
          原生视频输入：直接把视频交给模型；只有部分供应商支持
          （Gemini / Qwen-VL / 豆包 / 智谱 / Kimi），不支持时会自动退回抽帧并记录原因。
        </label>
        <p className="settings-tile__note">
          标记形如 <code>&lt;&lt;看视频 m…&gt;&gt;</code>；不写标记就不读。具体视频模型与供应商可在「模型与生成」中配置。
        </p>
        {message ? (
          <p className="settings-tile__note" role="status">
            {message}
          </p>
        ) : null}
      </fieldset>
    </section>
  );
}
