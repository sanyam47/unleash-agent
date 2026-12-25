import * as SecureStore from 'expo-secure-store';

const KEY_URL = 'unleash_server_url';
const KEY_TOKEN = 'unleash_pairing_token';

export interface MobileCreds {
  serverUrl: string;
  token: string;
}

export interface OverviewResponse {
  status: string;
  active_model: string;
  pending_suggestions: number;
  active_tasks_count: number;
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
  const resp = await fetch(`${base}${path}`, {
    ...init,
    headers: {
      'Content-Type': 'application/json',
      'X-Unleash-Token': creds.token,
      ...(init?.headers || {}),
    },
  });
  if (resp.status === 401) {
    throw new Error('UNAUTHORIZED');
  }
  if (!resp.ok) {
    throw new Error(`HTTP ${resp.status}`);
  }
  return (await resp.json()) as T;
}

export const mobileApi = {
  overview: (c: MobileCreds) => req<OverviewResponse>(c, '/api/mobile/overview'),
  chat: (c: MobileCreds, message: string) =>
    req<ChatResponse>(c, '/api/mobile/chat', {
      method: 'POST',
      body: JSON.stringify({ message }),
    }),
  voiceTurn: (c: MobileCreds, message: string) =>
    req<ChatResponse>(c, '/api/mobile/voice-turn', {
      method: 'POST',
      body: JSON.stringify({ message, speak: true }),
    }),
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
    req<{ status: string }>(c, '/api/mobile/quick-action', {
      method: 'POST',
      body: JSON.stringify({ action, target: target || null }),
    }),
  screenUrl: (c: MobileCreds) =>
    `${c.serverUrl.trim().replace(/\/+$/, '')}/api/mobile/screen?token=${encodeURIComponent(c.token)}&t=${Date.now()}`,
};
