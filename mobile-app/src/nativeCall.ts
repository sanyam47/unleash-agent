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
  getStableDeviceId: async (): Promise<string | null> => {
    if (!nativeMod?.getStableDeviceId) return null;
    try {
      const id = await nativeMod.getStableDeviceId();
      return typeof id === 'string' && id.length >= 8 ? id : null;
    } catch {
      return null;
    }
  },
  copyToClipboard: (text: string): void => {
    try { nativeMod?.copyToClipboard?.(text); } catch { /* ignore */ }
  },
  hasLiveIntercom: !!nativeMod?.startLiveIntercom && !!nativeMod?.stopLiveIntercom,
  startLiveIntercom: async (
    baseUrl: string,
    token: string,
    deviceId: string,
    deviceName: string,
  ): Promise<boolean> => {
    if (!nativeMod?.startLiveIntercom) throw new Error('Live intercom unavailable');
    return await nativeMod.startLiveIntercom(baseUrl, token, deviceId, deviceName);
  },
  stopLiveIntercom: async (): Promise<void> => {
    try { await nativeMod?.stopLiveIntercom?.(); } catch { /* ignore */ }
  },
  hasLaptopMicListen: !!nativeMod?.startListenLaptopMic && !!nativeMod?.stopListenLaptopMic,
  startListenLaptopMic: async (
    baseUrl: string,
    token: string,
    deviceId: string,
    deviceName: string,
  ): Promise<boolean> => {
    if (!nativeMod?.startListenLaptopMic) throw new Error('Laptop mic listen unavailable');
    return await nativeMod.startListenLaptopMic(baseUrl, token, deviceId, deviceName);
  },
  stopListenLaptopMic: async (): Promise<void> => {
    try { await nativeMod?.stopListenLaptopMic?.(); } catch { /* ignore */ }
  },
  setLaptopMicSpeaker: (enabled: boolean): void => {
    try {
      if (nativeMod?.setLaptopMicSpeaker) {
        nativeMod.setLaptopMicSpeaker(enabled);
      } else {
        nativeMod?.setSpeaker?.(enabled);
      }
    } catch { /* ignore */ }
  },
  hasVoiceUpload: !!nativeMod?.pickDocumentFile && !!nativeMod?.uploadVoicePair,
  pickDocumentFile: async (): Promise<{ uri: string; name: string } | null> => {
    if (!nativeMod?.pickDocumentFile) throw new Error('File picker unavailable');
    return (await nativeMod.pickDocumentFile()) || null;
  },
  uploadVoicePair: async (
    baseUrl: string,
    token: string,
    deviceId: string,
    deviceName: string,
    displayName: string,
    onnxUri: string,
    jsonUri: string,
  ): Promise<any> => {
    if (!nativeMod?.uploadVoicePair) throw new Error('Voice upload unavailable');
    const raw = await nativeMod.uploadVoicePair(baseUrl, token, deviceId, deviceName, displayName, onnxUri, jsonUri);
    return typeof raw === 'string' ? JSON.parse(raw) : raw;
  },
  hasNativeIntercom: !!nativeMod?.startIntercomRecord && !!nativeMod?.stopAndSendIntercom,
  startIntercomRecord: async (): Promise<boolean> => {
    if (!nativeMod?.startIntercomRecord) throw new Error('Native intercom unavailable');
    return await nativeMod.startIntercomRecord();
  },
  stopAndSendIntercom: async (
    baseUrl: string,
    token: string,
    deviceId: string,
    deviceName: string,
  ): Promise<{ status: string; spoken: boolean; transcript: string }> => {
    if (!nativeMod?.stopAndSendIntercom) throw new Error('Native intercom unavailable');
    return await nativeMod.stopAndSendIntercom(baseUrl, token, deviceId, deviceName);
  },
};
