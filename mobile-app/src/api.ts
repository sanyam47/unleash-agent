import { Platform } from 'react-native';
import * as SecureStore from 'expo-secure-store';
import { nativeCall } from './nativeCall';

const KEY_URL = 'unleash_server_url';
const KEY_TOKEN = 'unleash_pairing_token';
const KEY_DEVICE_ID = 'unleash_device_id';

export interface MobileCreds {
  serverUrl: string;
  token: string;
}

export interface MobileEventItem {
  id: string;
  kind: 'message' | 'call';
  title: string;
  body: string;
  priority: string;
  created_at: string;
  acked: boolean;
  ack_action?: string | null;
  tts_clip_id?: string | null;
}

export interface OverviewResponse {
  status: string;
  active_model: string;
  pending_suggestions: number;
  active_tasks_count: number;
  device_locked?: boolean;
  bound_device_name?: string | null;
  tailscale_only?: boolean;
  pending_events_count?: number;
  pending_call?: MobileEventItem | null;
  ram: { used_percent?: number; used_gb?: number; total_gb?: number };
  battery: { percent?: number; ac?: boolean };
  gpu: { utilization_percent?: number; temperature_c?: number; name?: string };
  active_window: { title?: string; process?: string };
}

export interface ChatResponse {
  status: string;
  action: string;
  reply: string;
  model: string;
  call_mode?: boolean;
  tts_clip_id?: string | null;
  tts_audio_b64?: string | null;
}

export interface ChatHistoryItem {
  id: string;
  role: 'user' | 'bot';
  text: string;
  model?: string;
  created_at?: string;
}

export interface CallLogEntry {
  id: string;
  started_at: string;
  ended_at: string;
  duration_sec: number;
  model: string;
  msg_count: number;
  preview: string;
  messages: Array<{ role: 'user' | 'bot'; text: string; created_at?: string }>;
}

export interface ProposalItem {
  proposal_id: string;
  title: string;
  message: string;
  action_kind: string;
  status: string;
}

export interface SimRunItem {
  sim_id: string;
  goal: string;
  status: string;
  best_score?: number;
}

export interface PatchItem {
  patch_id: string;
  target_rel_path: string;
  status: string;
  summary?: string;
}

export interface LabResponse {
  status: string;
  proposals: ProposalItem[];
  sim_runs: SimRunItem[];
  patches: PatchItem[];
}

export interface TaskItem {
  task_id: string;
  title: string;
  status: string;
  progress?: number;
}

export interface EventsResponse {
  status: string;
  events: MobileEventItem[];
  pending_count: number;
  pending_call: MobileEventItem | null;
}

export interface AppUpdateInfo {
  status: string;
  current_version: string;
  latest_version: string;
  apk_available: boolean;
  update_available: boolean;
  size_bytes: number;
  download_path: string | null;
}

export interface ModelItem {
  name: string;
  size_gb: number;
}

export interface ModelsResponse {
  status: string;
  active_model: string;
  models: ModelItem[];
}

export interface VoiceAudioResponse {
  status: string;
  transcript: string;
  reply: string;
  action?: string;
  model?: string;
  call_mode?: boolean;
  tts_clip_id?: string | null;
  tts_audio_b64?: string | null;
}

export const APP_VERSION = '3.1.0';

export interface MobileVoiceItem {
  id: string;
  name: string;
  filename: string;
  size_mb: number;
  has_json: boolean;
}

export interface MobileVoicesResponse {
  status: string;
  laptop_voice: string;
  use_custom: boolean;
  selected_voice_id: string;
  voices: MobileVoiceItem[];
}

let cachedDeviceId: string | null = null;

function generateDeviceId(): string {
  const rand = Math.random().toString(36).slice(2) + Math.random().toString(36).slice(2);
  return `unleash_${Platform.OS}_${Date.now().toString(36)}_${rand.slice(0, 12)}`;
}

export async function getOrCreateDeviceId(): Promise<string> {
  if (cachedDeviceId) return cachedDeviceId;
  // Prefer hardware+signing-key scoped ANDROID_ID so reinstalls/data clears keep the same lock
  const stableId = await nativeCall.getStableDeviceId();
  if (stableId && stableId.length >= 8) {
    try { await SecureStore.setItemAsync(KEY_DEVICE_ID, stableId); } catch { /* ignore */ }
    cachedDeviceId = stableId;
    return stableId;
  }
  const existing = (await SecureStore.getItemAsync(KEY_DEVICE_ID)) || '';
  if (existing.length >= 8) {
    cachedDeviceId = existing;
    return existing;
  }
  const created = generateDeviceId();
  await SecureStore.setItemAsync(KEY_DEVICE_ID, created);
  cachedDeviceId = created;
  return created;
}

export function getDeviceName(): string {
  const constants = Platform.constants as { Model?: string; Brand?: string } | undefined;
  const brand = (constants?.Brand || '').trim();
  const model = (constants?.Model || '').trim();
  const combined = `${brand} ${model}`.trim();
  return combined || (Platform.OS === 'android' ? 'Android Phone' : 'Mobile Phone');
}

export function parseQrPairPayload(raw: string): MobileCreds | null {
  try {
    const obj = JSON.parse(raw.trim());
    if (obj && typeof obj.url === 'string' && typeof obj.token === 'string') {
      const cleanUrl = obj.url.trim().replace(/\/+$/, '');
      const cleanTok = obj.token.trim();
      if (cleanUrl.startsWith('http') && cleanTok.length >= 8) {
        return { serverUrl: cleanUrl, token: cleanTok };
      }
    }
  } catch {
    // not a valid Unleash QR payload
  }
  return null;
}

export async function loadCreds(): Promise<MobileCreds | null> {
  const serverUrl = (await SecureStore.getItemAsync(KEY_URL)) || '';
  const token = (await SecureStore.getItemAsync(KEY_TOKEN)) || '';
  if (!serverUrl || !token) return null;
  return { serverUrl, token };
}

export async function saveCreds(creds: MobileCreds): Promise<void> {
  const cleanUrl = creds.serverUrl.trim().replace(/\/+$/, '');
  await SecureStore.setItemAsync(KEY_URL, cleanUrl);
  await SecureStore.setItemAsync(KEY_TOKEN, creds.token.trim());
}

export async function clearCreds(): Promise<void> {
  await SecureStore.deleteItemAsync(KEY_URL);
  await SecureStore.deleteItemAsync(KEY_TOKEN);
}

async function req<T>(creds: MobileCreds, path: string, init?: RequestInit): Promise<T> {
  const base = creds.serverUrl.trim().replace(/\/+$/, '');
  const deviceId = await getOrCreateDeviceId();
  const resp = await fetch(`${base}${path}`, {
    ...init,
    headers: {
      'Content-Type': 'application/json',
      'X-Unleash-Token': creds.token,
      'X-Unleash-Device-Id': deviceId,
      'X-Unleash-Device-Name': getDeviceName(),
      ...(init?.headers || {}),
    },
  });
  if (resp.status === 401) {
    throw new Error('UNAUTHORIZED');
  }
  if (resp.status === 403) {
    const body = await resp.json().catch(() => ({} as { detail?: string }));
    const rawDetail = String(body?.detail || '').trim();
    if (rawDetail.toLowerCase().includes('another phone') || rawDetail.toLowerCase().includes('device locked')) {
      throw new Error('This laptop is locked to another phone. Open Unleash Settings on your laptop and click Revoke & Rotate to pair this phone.');
    }
    throw new Error(rawDetail || 'DEVICE_LOCKED');
  }
  if (resp.status === 429) {
    throw new Error('RATE_LIMITED');
  }
  if (!resp.ok) {
    throw new Error(`HTTP ${resp.status}`);
  }
  return (await resp.json()) as T;
}

export const mobileApi = {
  overview: (c: MobileCreds) => req<OverviewResponse>(c, '/api/mobile/overview'),
  events: (c: MobileCreds, pendingOnly = false) =>
    req<EventsResponse>(c, `/api/mobile/events?pending_only=${pendingOnly ? 'true' : 'false'}`),
  ackEvent: (c: MobileCreds, eventId: string, action: 'read' | 'answer' | 'decline' | 'dismiss') =>
    req<{ status: string }>(c, `/api/mobile/events/${encodeURIComponent(eventId)}/ack`, {
      method: 'POST',
      body: JSON.stringify({ action }),
    }),
  registerPushToken: (c: MobileCreds, token: string, provider: 'fcm' | 'expo' = 'fcm') =>
    req<{ status: string }>(c, '/api/mobile/push-token', {
      method: 'POST',
      body: JSON.stringify(provider === 'fcm' ? { fcm_token: token } : { expo_push_token: token }),
    }),
  reportCrash: (c: MobileCreds, payload: { message: string; stack: string; device_model?: string; android_sdk?: number }) =>
    req<{ status: string }>(c, '/api/mobile/crash-report', {
      method: 'POST',
      body: JSON.stringify({ ...payload, app_version: APP_VERSION }),
    }),
  chat: (c: MobileCreds, message: string) =>
    req<ChatResponse>(c, '/api/mobile/chat', {
      method: 'POST',
      body: JSON.stringify({ message }),
    }),
  chatHistory: (c: MobileCreds) =>
    req<{ status: string; messages: ChatHistoryItem[] }>(c, '/api/mobile/chat/history?limit=100'),
  clearChatHistory: (c: MobileCreds) =>
    req<{ status: string; cleared: boolean }>(c, '/api/mobile/chat/history', {
      method: 'DELETE',
    }),
  callLogs: (c: MobileCreds) =>
    req<{ status: string; logs: CallLogEntry[] }>(c, '/api/mobile/call-logs?limit=50'),
  deleteCallLog: (c: MobileCreds, logId: string) =>
    req<{ status: string; deleted: string }>(c, `/api/mobile/call-logs/${encodeURIComponent(logId)}`, {
      method: 'DELETE',
    }),
  clearCallLogs: (c: MobileCreds) =>
    req<{ status: string; cleared: boolean }>(c, '/api/mobile/call-logs', {
      method: 'DELETE',
    }),
  webcamStop: (c: MobileCreds) =>
    req<{ status: string; released: boolean }>(c, '/api/mobile/webcam/stop', { method: 'POST' }),
  webcamFrame: async (c: MobileCreds): Promise<string> => {
    const base = c.serverUrl.trim().replace(/\/+$/, '');
    const deviceId = await getOrCreateDeviceId();
    const resp = await fetch(`${base}/api/mobile/webcam?quality=72&t=${Date.now()}`, {
      headers: {
        'X-Unleash-Token': c.token,
        'X-Unleash-Device-Id': deviceId,
        'X-Unleash-Device-Name': getDeviceName(),
      },
    });
    if (!resp.ok) throw new Error(`HTTP_${resp.status}`);
    const blob = await resp.blob();
    return await new Promise<string>((resolve, reject) => {
      const reader = new FileReader();
      reader.onloadend = () => resolve(String(reader.result || ''));
      reader.onerror = () => reject(new Error('BLOB_READ_FAILED'));
      reader.readAsDataURL(blob);
    });
  },
  sendIntercomText: (c: MobileCreds, text: string) =>
    req<{ status: string; spoken: boolean; text: string }>(c, '/api/mobile/intercom', {
      method: 'POST',
      body: JSON.stringify({ text }),
    }),
  sendIntercomAudio: async (c: MobileCreds, fileUri: string): Promise<{ status: string; spoken: boolean; transcript: string }> => {
    const base = c.serverUrl.trim().replace(/\/+$/, '');
    const deviceId = await getOrCreateDeviceId();
    const form = new FormData();
    form.append('audio', { uri: fileUri, name: 'intercom.m4a', type: 'audio/m4a' } as any);
    const resp = await fetch(`${base}/api/mobile/intercom-audio`, {
      method: 'POST',
      headers: {
        'X-Unleash-Token': c.token,
        'X-Unleash-Device-Id': deviceId,
        'X-Unleash-Device-Name': getDeviceName(),
      },
      body: form,
    });
    if (!resp.ok) throw new Error(`HTTP_${resp.status}`);
    return resp.json();
  },
  ttsClipUrl: (c: MobileCreds, clipId: string, deviceId: string) =>
    `${c.serverUrl.trim().replace(/\/+$/, '')}/api/mobile/tts/${encodeURIComponent(clipId)}?token=${encodeURIComponent(c.token)}&device_id=${encodeURIComponent(deviceId)}`,
  voiceTurn: (c: MobileCreds, message: string) =>
    req<ChatResponse>(c, '/api/mobile/voice-turn', {
      method: 'POST',
      body: JSON.stringify({ message, speak: true }),
    }),
  voiceAudio: async (c: MobileCreds, fileUri: string): Promise<VoiceAudioResponse> => {
    const base = c.serverUrl.trim().replace(/\/+$/, '');
    const deviceId = await getOrCreateDeviceId();
    const form = new FormData();
    form.append('audio', {
      uri: fileUri,
      name: 'turn.m4a',
      type: 'audio/m4a',
    } as any);
    const resp = await fetch(`${base}/api/mobile/voice-audio`, {
      method: 'POST',
      headers: {
        'X-Unleash-Token': c.token,
        'X-Unleash-Device-Id': deviceId,
        'X-Unleash-Device-Name': getDeviceName(),
      },
      body: form,
    });
    if (resp.status === 401) throw new Error('UNAUTHORIZED');
    if (resp.status === 403) throw new Error('DEVICE_LOCKED');
    if (resp.status === 429) throw new Error('RATE_LIMITED');
    if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
    return (await resp.json()) as VoiceAudioResponse;
  },
  lab: (c: MobileCreds) => req<LabResponse>(c, '/api/mobile/lab'),
  resolveProposal: (c: MobileCreds, proposalId: string, action: 'approve' | 'dismiss') =>
    req<{ status: string }>(c, `/api/mobile/lab/proposals/${encodeURIComponent(proposalId)}/resolve`, {
      method: 'POST',
      body: JSON.stringify({ action }),
    }),
  patchAction: (c: MobileCreds, patchId: string, verb: 'apply' | 'rollback') =>
    req<{ status: string }>(c, `/api/mobile/lab/patches/${encodeURIComponent(patchId)}/${verb}`, {
      method: 'POST',
    }),
  tasks: (c: MobileCreds) => req<{ count: number; tasks: TaskItem[] }>(c, '/api/mobile/tasks'),
  controlTask: (c: MobileCreds, taskId: string, action: 'pause' | 'resume' | 'cancel') =>
    req<{ status: string }>(c, `/api/mobile/tasks/${encodeURIComponent(taskId)}/control`, {
      method: 'POST',
      body: JSON.stringify({ action }),
    }),
  quickAction: (c: MobileCreds, action: string, target?: string) =>
    req<{ status: string; result?: { message?: string; volume_percent?: number; muted?: boolean } }>(c, '/api/mobile/quick-action', {
      method: 'POST',
      body: JSON.stringify({ action, target: target || null }),
    }),
  screenUrl: (c: MobileCreds, deviceId: string, sinceSeq?: number, skipUnchanged = false) => {
    const base = `${c.serverUrl.trim().replace(/\/+$/, '')}/api/mobile/screen?token=${encodeURIComponent(c.token)}&device_id=${encodeURIComponent(deviceId)}&t=${Date.now()}`;
    if (skipUnchanged && typeof sinceSeq === 'number' && sinceSeq > 0) {
      return `${base}&since_seq=${sinceSeq}&skip_unchanged=true`;
    }
    return base;
  },
  appUpdateInfo: (c: MobileCreds) =>
    req<AppUpdateInfo>(c, `/api/mobile/app-update?current_version=${encodeURIComponent(APP_VERSION)}`),
  appUpdateDownloadUrl: (c: MobileCreds, deviceId: string) =>
    `${c.serverUrl.trim().replace(/\/+$/, '')}/api/mobile/app-update/download?token=${encodeURIComponent(c.token)}&device_id=${encodeURIComponent(deviceId)}`,
  models: (c: MobileCreds) => req<ModelsResponse>(c, '/api/mobile/models'),
  setModel: (c: MobileCreds, model: string) =>
    req<{ status: string; active_model: string }>(c, '/api/mobile/model', {
      method: 'POST',
      body: JSON.stringify({ model }),
    }),
  voices: (c: MobileCreds) => req<MobileVoicesResponse>(c, '/api/mobile/voices'),
  selectVoice: (c: MobileCreds, useCustom: boolean, voiceId?: string) =>
    req<MobileVoicesResponse>(c, '/api/mobile/voices/select', {
      method: 'POST',
      body: JSON.stringify({ use_custom: useCustom, voice_id: voiceId || null }),
    }),
  deleteVoice: (c: MobileCreds, voiceId: string) =>
    req<MobileVoicesResponse>(c, `/api/mobile/voices/${encodeURIComponent(voiceId)}`, {
      method: 'DELETE',
    }),
};
