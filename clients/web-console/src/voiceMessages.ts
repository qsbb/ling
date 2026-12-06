import { notifyUnauthorized } from './api';
import type { VoiceMessageView } from './components/VoicePlayer';

export interface VoiceMessagesResult {
  voices: VoiceMessageView[];
  failed: boolean;
  reason: string | null;
}

export async function fetchOperatorSpeechText(
  messageId: string,
  fetchImpl: typeof fetch = fetch,
): Promise<string | null> {
  try {
    const response = await fetchImpl(
      `/v1/speech/messages/${encodeURIComponent(messageId)}?view=operator`,
      { credentials: 'same-origin' },
    );
    if (response.status === 401) {
      notifyUnauthorized();
      return null;
    }
    if (!response.ok) return null;
    const payload = (await response.json()) as { message?: { text?: unknown } };
    return typeof payload.message?.text === 'string' ? payload.message.text : null;
  } catch {
    return null;
  }
}

export async function fetchVoiceMessages(
  sessionId: string,
  fetchImpl: typeof fetch = fetch,
): Promise<VoiceMessagesResult> {
  try {
    const response = await fetchImpl(`/v1/sessions/${encodeURIComponent(sessionId)}/voice-messages`, {
      credentials: 'same-origin',
      headers: { accept: 'application/json' },
    });
    if (!response.ok) {
      if (response.status === 401) notifyUnauthorized();
      return {
        voices: [],
        failed: true,
        reason:
          response.status === 401
            ? '登录已过期，语音列表没取到。刷新页面重新登录。'
            : `语音列表没取到（HTTP ${response.status}）。这一页可能没有显示全部语音。`,
      };
    }
    const body = (await response.json()) as { voice_messages?: VoiceMessageView[] };
    return { voices: body.voice_messages ?? [], failed: false, reason: null };
  } catch (error) {
    return {
      voices: [],
      failed: true,
      reason: `语音列表没取到（${error instanceof Error ? error.message : '网络错误'}）。`,
    };
  }
}

export async function refetchVoiceUrl(
  messageId: string,
  fetchImpl: typeof fetch = fetch,
): Promise<string | null> {
  try {
    const response = await fetchImpl(`/v1/messages/${encodeURIComponent(messageId)}/voice`, {
      credentials: 'same-origin',
      headers: { accept: 'application/json' },
    });
    if (response.status === 401) {
      notifyUnauthorized();
      return null;
    }
    if (!response.ok) return null;
    const body = (await response.json()) as { url?: string | null };
    return body.url ?? null;
  } catch {
    return null;
  }
}

export async function reportPlayback(
  messageId: string,
  info: { positionMs?: number; completed?: boolean } = {},
  fetchImpl: typeof fetch = fetch,
): Promise<boolean> {
  try {
    const response = await fetchImpl(`/v1/messages/${encodeURIComponent(messageId)}/playback`, {
      method: 'POST',
      credentials: 'same-origin',
      headers: { 'content-type': 'application/json', accept: 'application/json' },
      body: JSON.stringify({
        position_ms: info.positionMs ?? null,
        completed: info.completed ?? false,
      }),
    });
    return response.ok;
  } catch {
    return false;
  }
}

export function indexVoicesByMessage(voices: VoiceMessageView[]): Map<string, VoiceMessageView> {
  return new Map(voices.map((voice) => [voice.message_id, voice]));
}
