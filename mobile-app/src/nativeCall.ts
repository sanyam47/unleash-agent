import { NativeEventEmitter, NativeModules, Platform } from 'react-native';

export interface NativeCallActionEvent {
  action: 'answer' | 'decline' | 'hangup';
  eventId: string;
}

export interface NativeCallStateEvent {
  phase: 'idle' | 'listening' | 'thinking' | 'speaking' | 'error';
  transcript: string;
  reply: string;
}

const nativeMod = Platform.OS === 'android' ? NativeModules.UnleashCall : null;
const emitter = nativeMod ? new NativeEventEmitter(nativeMod) : null;

export const nativeCall = {
  available: !!nativeMod,
  hasBackgroundLoop: !!nativeMod?.startLiveCall,
  requestNotificationPermission: async (): Promise<boolean> => {
    if (!nativeMod?.requestNotificationPermission) return false;
    try {
      return await nativeMod.requestNotificationPermission();
    } catch {
      return false;
    }
  },
  showIncomingCall: (eventId: string, title: string, body: string): void => {
    try {
      nativeMod?.showIncomingCall?.(eventId, title, body);
    } catch {
      // ignore
    }
  },
  startOngoingCall: (title = 'Unleash'): void => {
    try {
      nativeMod?.startOngoingCall?.(title);
    } catch {
      // ignore
    }
  },
  startLiveCall: (
    title: string,
    serverUrl: string,
    token: string,
    deviceId: string,
    deviceName: string,
    speakerOn: boolean,
  ): void => {
    try {
      nativeMod?.startLiveCall?.(title, serverUrl, token, deviceId, deviceName, speakerOn);
    } catch {
      // ignore
    }
  },
  setMicMuted: (muted: boolean): void => {
    try { nativeMod?.setMicMuted?.(muted); } catch { /* ignore */ }
  },
  setSpeaker: (enabled: boolean): void => {
    try { nativeMod?.setSpeaker?.(enabled); } catch { /* ignore */ }
  },
  interruptCall: (): void => {
    try { nativeMod?.interruptCall?.(); } catch { /* ignore */ }
  },
  sendNow: (): void => {
    try { nativeMod?.sendNow?.(); } catch { /* ignore */ }
  },
  endCall: (): void => {
    try {
      nativeMod?.endCall?.();
    } catch {
      // ignore
    }
  },
  consumePendingAction: async (): Promise<NativeCallActionEvent | null> => {
    if (!nativeMod?.consumePendingAction) return null;
    try {
      return (await nativeMod.consumePendingAction()) || null;
    } catch {
      return null;
    }
  },
  subscribe: (handler: (ev: NativeCallActionEvent) => void): (() => void) => {
    if (!emitter) return () => {};
    const sub = emitter.addListener('UnleashCallAction', handler);
    return () => sub.remove();
  },
  subscribeState: (handler: (ev: NativeCallStateEvent) => void): (() => void) => {
    if (!emitter) return () => {};
    const sub = emitter.addListener('UnleashCallState', handler);
    return () => sub.remove();
  },
  getFcmToken: async (): Promise<string | null> => {
    if (!nativeMod?.getFcmToken) return null;
    try {
      const tok = await nativeMod.getFcmToken();
      return typeof tok === 'string' && tok.length >= 16 ? tok : null;
    } catch {
      return null;
    }
  },
  subscribeFcmToken: (handler: (token: string) => void): (() => void) => {
    if (!emitter) return () => {};
    const sub = emitter.addListener('UnleashFcmToken', (ev: { token?: string }) => {
      if (ev?.token) handler(ev.token);
    });
    return () => sub.remove();
  },
  consumePendingCrash: async (): Promise<{ message: string; stack: string; device_model: string; android_sdk: number } | null> => {
    if (!nativeMod?.consumePendingCrash) return null;
    try {
      return (await nativeMod.consumePendingCrash()) || null;
    } catch {
      return null;
    }
  },
  isIgnoringBatteryOptimizations: async (): Promise<boolean> => {
    if (!nativeMod?.isIgnoringBatteryOptimizations) return true;
    try {
      return !!(await nativeMod.isIgnoringBatteryOptimizations());
    } catch {
      return false;
    }
  },
  requestIgnoreBatteryOptimizations: (): void => {
    try { nativeMod?.requestIgnoreBatteryOptimizations?.(); } catch { /* ignore */ }
  },
};
