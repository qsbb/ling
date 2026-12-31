import { request } from '../api';

export const protocol = 'ling.call.v1';
export const mediaPath = '/v1/voice-calls/media';

export type VoiceSource = 'clone' | 'design' | 'system';
export type Sample = 'warm' | 'quiet' | 'long';
export interface CallVoice {
  id: string;
  alias: string;
  provider_id: string;
  source_kind: VoiceSource;
  previewed: boolean;
  revoked: boolean;
  created_at: string;
  problem?: string;
}
export interface CallVoices {
  voices: CallVoice[];
  system_voices: { id: string; name: string }[];
  asr_model: string;
  tts_model: string;
}
export interface CallProfile {
  available: boolean;
  reason: string;
  profile_ref: string;
  recipient_label: string;
  voice_alias: string;
  mic_allowed: boolean;
  captions_allowed: boolean;
  destinations: string[];
  retention: string;
}
export interface Invite {
  call_id: string;
  media_path: string;
  ticket: string;
  purpose: 'preview' | 'call';
  expires_at: string;
}
export interface Grant {
  revision: number;
  enabled: boolean;
  captions: boolean;
  source: string | null;
  resource: string | null;
  snapshot: string;
  valid: boolean;
  profile: CallProfile | null;
}

export function eventId(): string {
  return Array.from(crypto.getRandomValues(new Uint8Array(16)), x => x.toString(16).padStart(2, '0')).join('');
}

const json = (body: object, method = 'POST'): RequestInit => ({
  method, headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
});
const voices = '/v1/settings/speech/call-voices';
const calls = (session: string) => `/v1/sessions/` + encodeURIComponent(session) + '/voice-calls';
const grant = (endpoint: string) => '/v1/universal/instances/' + encodeURIComponent(endpoint) + '/call-grant';

export const callApi = {
  voices: (signal?: AbortSignal) => request<CallVoices>(voices, { signal, cache: 'no-store' }),
  add: (body: { alias: string; provider_id: string; source_kind: VoiceSource; voice_id: string; authorized: boolean }) =>
    request<CallVoice>(voices, json(body)),
  revoke: (id: string) => request<CallVoice>(voices + '/' + encodeURIComponent(id), { method: 'DELETE' }),
  preview: (id: string, sample: Sample, signal: AbortSignal) => request<Invite>(
    voices + '/' + encodeURIComponent(id) + '/preview', { ...json({ request_id: eventId(), sample }), signal },
  ),
  profile: (session: string, signal?: AbortSignal) =>
    request<CallProfile>(calls(session), { signal, cache: 'no-store' }),
  dial: (session: string, profile: CallProfile, mic: boolean, captions: boolean, signal: AbortSignal) =>
    request<Invite>(calls(session), {
      ...json({
        protocol, request_id: eventId(), profile_ref: profile.profile_ref, input: mic ? 'pcm' : 'text', captions,
      }), signal,
    }),
  grant: (endpoint: string, source: string, signal?: AbortSignal) =>
    request<Grant>(grant(endpoint) + (source ? '?' + new URLSearchParams({ source }) : ''), { signal, cache: 'no-store' }),
  setGrant: (endpoint: string, view: Grant, change?: { source: string; resource: string; captions: boolean }) =>
    request<Partial<Grant>>(grant(endpoint), json({
      enabled: !!change, revision: view.revision, snapshot: view.snapshot, ...change,
    }, 'PUT')),
};

export function reason(code: string): string {
  const labels: Record<string,string> = {
    declined: '这次没有接听。',
    missed: '无人接听。',
    decision_unavailable: '没能得到接听结果，请检查对话模型。',
    invalid_ticket: '拨号凭据已失效，请重新拨号。',
    revoked: '通话许可或配置有变，本次通话已结束。',
    voice_changed: '上游声线已变更，请重新添加并试听。',
    asr_unavailable: '识别服务暂不可用，已关麦。可以打字或重新打开麦克风。',
    voice_unavailable: '声线暂不可用，请检查服务状态和用量。',
    audio_gap: '上行音频不连续，已关麦。可以重新打开麦克风。',
    private_chat_required: '这条指令未执行。请在网页私聊中操作，通话可以继续。',
    output_failed: '这次回复没能播出。',
    playback_timeout: '播放超时，这段语音已停止。',
    timeout: '等待通话服务超时。',
    grant_expired: '未收到通话授权续期，已停止收音和播放。',
    invalid_cursor: '播放进度不一致，请重新拨号。',
    device_unavailable: '音频设备不可用，请检查设备和权限。',
    disconnected: '连接已断开。为防止重复说话，请重新拨号。',
    hangup: '通话已结束。',
    interrupted: '已停止播放。',
    completed: '播放完成。',
    failed: '音频生成或播放失败。',
    unknown: '没有收到完整的播放回执。',
    rate_limited: '语音服务已限流，请稍后再试。',
  };
  return labels[code] ?? '语音服务暂不可用，请检查通话设置。';
}
