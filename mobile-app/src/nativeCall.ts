import { NativeEventEmitter, NativeModules, Platform } from 'react-native';

export interface NativeCallActionEvent {
  action: 'answer' | 'decline' | 'hangup';
  eventId: string;
}

const nativeMod = Platform.OS === 'android' ? NativeModules.UnleashCall : null;
const emitter = nativeMod ? new NativeEventEmitter(nativeMod) : null;

export const nativeCall = {
  available: !!nativeMod,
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
};
