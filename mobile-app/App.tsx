import React, { useEffect, useRef, useState } from 'react';
import {
  ActivityIndicator,
  Alert,
  Animated,
  FlatList,
  Image,
  KeyboardAvoidingView,
  Linking,
  Modal,
  Platform,
  Pressable,
  ScrollView,
  StyleSheet,
  Text,
  TextInput,
  Vibration,
  View,
} from 'react-native';
import { Audio } from 'expo-av';
import { CameraView, useCameraPermissions } from 'expo-camera';
import { StatusBar } from 'expo-status-bar';
import * as Speech from 'expo-speech';
import * as Updates from 'expo-updates';
import { SafeAreaProvider, SafeAreaView } from 'react-native-safe-area-context';
import {
  APP_VERSION,
  AppUpdateInfo,
  CallLogEntry,
  clearCreds,
  getDeviceName,
  getOrCreateDeviceId,
  LabResponse,
  loadCreds,
  mobileApi,
  MobileCreds,
  MobileEventItem,
  MobileVoicesResponse,
  ModelItem,
  OverviewResponse,
  parseQrPairPayload,
  saveCreds,
  TaskItem,
} from './src/api';
import { theme } from './src/theme';
import { nativeCall } from './src/nativeCall';

type Tab = 'chat' | 'call' | 'lab' | 'laptop';

interface ChatMsg {
  id: string;
  role: 'user' | 'bot';
  text: string;
  created_at?: string;
}

function formatMsgTime(iso?: string): string {
  if (!iso) return '';
  try {
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return '';
    return d.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
  } catch {
    return '';
  }
}

function formatCallDuration(sec: number): string {
  const m = Math.floor(sec / 60);
  const s = sec % 60;
  return `${String(m).padStart(2, '0')}:${String(s).padStart(2, '0')}`;
}

function ThinkingDots() {
  const a1 = useRef(new Animated.Value(0.3)).current;
  const a2 = useRef(new Animated.Value(0.3)).current;
  const a3 = useRef(new Animated.Value(0.3)).current;
  useEffect(() => {
    const makePulse = (v: Animated.Value, delay: number) =>
      Animated.loop(
        Animated.sequence([
          Animated.delay(delay),
          Animated.timing(v, { toValue: 1, duration: 320, useNativeDriver: true }),
          Animated.timing(v, { toValue: 0.3, duration: 320, useNativeDriver: true }),
        ]),
      );
    const l1 = makePulse(a1, 0);
    const l2 = makePulse(a2, 160);
    const l3 = makePulse(a3, 320);
    l1.start();
    l2.start();
    l3.start();
    return () => {
      l1.stop();
      l2.stop();
      l3.stop();
    };
  }, [a1, a2, a3]);
  return (
    <View style={[styles.msg, styles.msgBot, styles.rowCenter, { gap: 5, paddingVertical: 12 }]}>
      {[a1, a2, a3].map((anim, i) => (
        <Animated.View
          key={i}
          style={{ width: 7, height: 7, borderRadius: 4, backgroundColor: theme.muted, opacity: anim }}
        />
      ))}
    </View>
  );
}

function RootApp() {
  const [booting, setBooting] = useState(true);
  const [creds, setCreds] = useState<MobileCreds | null>(null);
  const [deviceId, setDeviceId] = useState('');
  const [urlInput, setUrlInput] = useState('http://');
  const [tokenInput, setTokenInput] = useState('');
  const [pairErr, setPairErr] = useState('');
  const [qrOpen, setQrOpen] = useState(false);
  const [qrScannedLock, setQrScannedLock] = useState(false);
  const [camPerm, requestCamPerm] = useCameraPermissions();

  const [tab, setTab] = useState<Tab>('chat');
  const [overview, setOverview] = useState<OverviewResponse | null>(null);
  const [messages, setMessages] = useState<ChatMsg[]>([]);
  const [chatText, setChatText] = useState('');
  const [sending, setSending] = useState(false);

  const [callInput, setCallInput] = useState('');
  const [callReply, setCallReply] = useState('Tap Call to start a real 1-on-1 voice call.');
  const [callTranscript, setCallTranscript] = useState('');
  const [callMuted, setCallMuted] = useState(false);
  const [micMuted, setMicMuted] = useState(false);
  const [speakerOn, setSpeakerOn] = useState(true);
  const [callShowType, setCallShowType] = useState(false);
  const [callSeconds, setCallSeconds] = useState(0);
  const [callActive, setCallActive] = useState(false);
  const [callPhase, setCallPhase] = useState<'idle' | 'listening' | 'thinking' | 'speaking'>('idle');
  const [callBusy, setCallBusy] = useState(false);
  const recordingRef = useRef<Audio.Recording | null>(null);
  const soundRef = useRef<Audio.Sound | null>(null);
  const vadTimerRef = useRef<ReturnType<typeof setInterval> | null>(null);
  const callTimerRef = useRef<ReturnType<typeof setInterval> | null>(null);
  const callActiveRef = useRef(false);
  const micMutedRef = useRef(false);
  const callMutedRef = useRef(false);
  const speakerOnRef = useRef(true);
  const credsRef = useRef<MobileCreds | null>(null);
  const orbPulse = useRef(new Animated.Value(1)).current;
  callActiveRef.current = callActive;
  micMutedRef.current = micMuted;
  callMutedRef.current = callMuted;
  speakerOnRef.current = speakerOn;
  credsRef.current = creds;

  const [lab, setLab] = useState<LabResponse>({ status: 'ok', proposals: [], sim_runs: [], patches: [] });
  const [tasks, setTasks] = useState<TaskItem[]>([]);
  const [volToast, setVolToast] = useState('');
  const [screenUri, setScreenUri] = useState<string | null>(null);
  const [screenErr, setScreenErr] = useState('');
  const [screenLoading, setScreenLoading] = useState(false);
  const [screenLive, setScreenLive] = useState(false);
  const screenSeqRef = useRef<number>(0);
  const screenBusyRef = useRef<boolean>(false);

  const [pendingAlerts, setPendingAlerts] = useState<MobileEventItem[]>([]);
  const [incomingCall, setIncomingCall] = useState<MobileEventItem | null>(null);
  const [updateInfo, setUpdateInfo] = useState<AppUpdateInfo | null>(null);
  const [checkingUpdate, setCheckingUpdate] = useState(false);
  const [modelPickerOpen, setModelPickerOpen] = useState(false);
  const [modelsList, setModelsList] = useState<ModelItem[]>([]);
  const [switchingModel, setSwitchingModel] = useState(false);
  const [callLogs, setCallLogs] = useState<CallLogEntry[]>([]);
  const [selectedCallLog, setSelectedCallLog] = useState<CallLogEntry | null>(null);
  const [showJumpLatest, setShowJumpLatest] = useState(false);
  const [copyToast, setCopyToast] = useState('');
  const [intercomText, setIntercomText] = useState('');
  const [intercomBusy, setIntercomBusy] = useState(false);
  const [intercomRec, setIntercomRec] = useState(false);
  const [webcamUri, setWebcamUri] = useState<string | null>(null);
  const [webcamLive, setWebcamLive] = useState(false);
  const [webcamBusy, setWebcamBusy] = useState(false);
  const [webcamErr, setWebcamErr] = useState('');
  const [laptopMicListening, setLaptopMicListening] = useState(false);
  const [laptopMicSpeaker, setLaptopMicSpeaker] = useState(true);
  const [expandedMedia, setExpandedMedia] = useState<'screen' | 'webcam' | null>(null);
  const [voicesData, setVoicesData] = useState<MobileVoicesResponse | null>(null);
  const [voiceNameInput, setVoiceNameInput] = useState('');
  const [pickedOnnx, setPickedOnnx] = useState<{ uri: string; name: string } | null>(null);
  const [pickedJson, setPickedJson] = useState<{ uri: string; name: string } | null>(null);
  const [voiceBusy, setVoiceBusy] = useState(false);
  const [voiceMsg, setVoiceMsg] = useState('');
  const webcamBusyRef = useRef(false);
  const intercomRecRef = useRef<Audio.Recording | null>(null);
  const chatListRef = useRef<FlatList<ChatMsg> | null>(null);
  const lastAnnouncedCallId = useRef<string | null>(null);

  const fetchWebcamOnce = async (c: MobileCreds) => {
    if (webcamBusyRef.current) return;
    webcamBusyRef.current = true;
    setWebcamBusy(true);
    setWebcamErr('');
    try {
      const uri = await mobileApi.webcamFrame(c);
      setWebcamUri(uri);
    } catch (err: any) {
      setWebcamErr(String(err?.message || 'Webcam unavailable'));
      setWebcamLive(false);
    } finally {
      webcamBusyRef.current = false;
      setWebcamBusy(false);
    }
  };

  const handleToggleWebcamLive = async () => {
    if (!creds) return;
    if (webcamLive) {
      setWebcamLive(false);
      mobileApi.webcamStop(creds).catch(() => { /* ignore */ });
      return;
    }
    setWebcamLive(true);
    fetchWebcamOnce(creds);
  };

  const handleToggleLaptopMicListen = async () => {
    if (!creds) return;
    if (laptopMicListening) {
      setLaptopMicListening(false);
      await nativeCall.stopListenLaptopMic();
      setCopyToast('Stopped laptop mic');
      setTimeout(() => setCopyToast(''), 1400);
      return;
    }
    try {
      const id = deviceId || (await getOrCreateDeviceId());
      await nativeCall.startListenLaptopMic(creds.serverUrl, creds.token, id, getDeviceName());
      nativeCall.setLaptopMicSpeaker(laptopMicSpeaker);
      setLaptopMicListening(true);
      setCopyToast('Listening to laptop mic');
      setTimeout(() => setCopyToast(''), 1600);
    } catch (err: any) {
      setLaptopMicListening(false);
      setCopyToast(`Mic error: ${String(err?.message || 'failed').slice(0, 32)}`);
      setTimeout(() => setCopyToast(''), 2200);
    }
  };

  useEffect(() => {
    if (!webcamLive || !creds) return;
    let cancelled = false;
    let timer: ReturnType<typeof setTimeout> | null = null;
    const loop = async () => {
      if (cancelled) return;
      const t0 = Date.now();
      await fetchWebcamOnce(creds);
      if (cancelled) return;
      // Target ~8-10 fps max without piling up requests on slow Tailscale relays.
      const elapsed = Date.now() - t0;
      const wait = Math.max(40, 110 - elapsed);
      timer = setTimeout(loop, wait);
    };
    loop();
    return () => {
      cancelled = true;
      if (timer) clearTimeout(timer);
      mobileApi.webcamStop(creds).catch(() => { /* ignore */ });
    };
  }, [webcamLive, creds]);

  const handleCopyText = (text: string) => {
    if (!text) return;
    nativeCall.copyToClipboard(text);
    setCopyToast('Copied');
    setTimeout(() => setCopyToast(''), 1400);
  };

  const handleIntercomSendText = async () => {
    const txt = intercomText.trim();
    if (!creds || !txt || intercomBusy) return;
    setIntercomBusy(true);
    try {
      await mobileApi.sendIntercomText(creds, txt);
      setIntercomText('');
      setCopyToast('Spoken on laptop');
      setTimeout(() => setCopyToast(''), 1600);
    } catch (err: any) {
      setCopyToast(`Intercom error: ${String(err?.message || 'failed').slice(0, 32)}`);
      setTimeout(() => setCopyToast(''), 2400);
    } finally {
      setIntercomBusy(false);
    }
  };

  const handleIntercomVoiceToggle = async () => {
    if (!creds || intercomBusy) return;
    if (intercomRec) {
      setIntercomRec(false);
      if (nativeCall.hasLiveIntercom) {
        await nativeCall.stopLiveIntercom();
        setCopyToast('Intercom stopped');
        setTimeout(() => setCopyToast(''), 1400);
        return;
      }
      setIntercomBusy(true);
      try {
        if (nativeCall.hasNativeIntercom) {
          const id = deviceId || (await getOrCreateDeviceId());
          const res = await nativeCall.stopAndSendIntercom(
            creds.serverUrl,
            creds.token,
            id,
            getDeviceName(),
          );
          setCopyToast(res.transcript ? `Spoke: "${res.transcript.slice(0, 28)}"` : 'No speech detected');
          setTimeout(() => setCopyToast(''), 2000);
        }
      } catch (err: any) {
        setCopyToast(`Intercom error: ${String(err?.message || 'failed').slice(0, 36)}`);
        setTimeout(() => setCopyToast(''), 2400);
      } finally {
        setIntercomBusy(false);
      }
      return;
    }
    try {
      const perm = await Audio.requestPermissionsAsync();
      if (!perm.granted) {
        setCopyToast('Mic permission required');
        setTimeout(() => setCopyToast(''), 2000);
        return;
      }
      if (nativeCall.hasLiveIntercom) {
        setIntercomBusy(true);
        const id = deviceId || (await getOrCreateDeviceId());
        await nativeCall.startLiveIntercom(creds.serverUrl, creds.token, id, getDeviceName());
        setIntercomRec(true);
        setCopyToast('LIVE on laptop speaker');
        setTimeout(() => setCopyToast(''), 1800);
        setIntercomBusy(false);
      } else if (nativeCall.hasNativeIntercom) {
        await nativeCall.startIntercomRecord();
        setIntercomRec(true);
      }
    } catch (err: any) {
      setIntercomRec(false);
      setIntercomBusy(false);
      setCopyToast(`Mic error: ${String(err?.message || 'failed').slice(0, 36)}`);
      setTimeout(() => setCopyToast(''), 2400);
    }
  };

  useEffect(() => {
    (async () => {
      try {
        if (!__DEV__ && Updates.isEnabled) {
          const upd = await Updates.checkForUpdateAsync();
          if (upd.isAvailable) {
            await Updates.fetchUpdateAsync();
            await Updates.reloadAsync();
            return;
          }
        }
      } catch {
        // Offline or dev mode — continue normally
      }
      const id = await getOrCreateDeviceId();
      setDeviceId(id);
      const saved = await loadCreds();
      if (saved) setCreds(saved);
      setBooting(false);
    })();
  }, []);

  const handleAuthError = async (err: any) => {
    const msg = String(err?.message || '');
    if (msg === 'UNAUTHORIZED') {
      await clearCreds();
      setCreds(null);
      setIncomingCall(null);
      setPairErr('Pairing token expired or rotated. Scan the QR code on your laptop to re-pair.');
    } else if (msg === 'RATE_LIMITED') {
      setPairErr('Too many failed attempts — wait a few minutes and try again.');
    } else if (msg.includes('locked') || msg === 'DEVICE_LOCKED') {
      await clearCreds();
      setCreds(null);
      setIncomingCall(null);
      setPairErr('This laptop is locked to another device. Revoke & Rotate on your laptop first.');
    }
  };

  const refreshOverview = async (c: MobileCreds) => {
    try {
      const ov = await mobileApi.overview(c);
      setOverview(ov);
    } catch (e: any) {
      await handleAuthError(e);
    }
  };

  const refreshCallLogs = async (c: MobileCreds) => {
    try {
      const res = await mobileApi.callLogs(c);
      setCallLogs(res.logs || []);
    } catch {
      // ignore transient error
    }
  };

  const refreshEvents = async (c: MobileCreds) => {
    try {
      const res = await mobileApi.events(c, true);
      const list = res.events || [];
      setPendingAlerts(list.filter((e) => e.kind === 'message'));
      if (res.pending_call) {
        setIncomingCall(res.pending_call);
        if (lastAnnouncedCallId.current !== res.pending_call.id) {
          lastAnnouncedCallId.current = res.pending_call.id;
          nativeCall.showIncomingCall(
            res.pending_call.id,
            res.pending_call.title || 'Unleash',
            res.pending_call.body || 'Incoming voice call from your laptop.',
          );
          Vibration.vibrate([0, 600, 400, 600, 400, 600], true);
          if (!callMuted) {
            Speech.stop();
            Speech.speak(res.pending_call.body || 'Incoming call from Unleash on your laptop.', {
              language: 'en-US',
              rate: 1.0,
            });
          }
        }
      } else {
        setIncomingCall(null);
        Vibration.cancel();
      }
    } catch (e: any) {
      await handleAuthError(e);
    }
  };

  const refreshLab = async (c: MobileCreds) => {
    try {
      setLab(await mobileApi.lab(c));
    } catch {
      // ignore transient error
    }
  };

  const refreshTasks = async (c: MobileCreds) => {
    try {
      const res = await mobileApi.tasks(c);
      setTasks(res.tasks || []);
    } catch {
      // ignore
    }
  };

  const checkAppUpdate = async (c: MobileCreds) => {
    setCheckingUpdate(true);
    try {
      const info = await mobileApi.appUpdateInfo(c);
      setUpdateInfo(info);
    } catch {
      // ignore transient offline error
    } finally {
      setCheckingUpdate(false);
    }
  };

  const openModelPicker = async () => {
    if (!creds) return;
    setModelPickerOpen(true);
    try {
      const res = await mobileApi.models(creds);
      setModelsList(res.models || []);
    } catch {
      // keep existing list if transient error
    }
  };

  const handleSelectModel = async (modelName: string) => {
    if (!creds || switchingModel) return;
    setSwitchingModel(true);
    try {
      await mobileApi.setModel(creds, modelName);
      setOverview((prev) => (prev ? { ...prev, active_model: modelName } : prev));
      setModelPickerOpen(false);
    } catch {
      Alert.alert('Could not switch model', 'Make sure your laptop and Ollama are running.');
    } finally {
      setSwitchingModel(false);
    }
  };

  const loadChatHistory = async (c: MobileCreds) => {
    try {
      const res = await mobileApi.chatHistory(c);
      if (Array.isArray(res.messages)) {
        setMessages(
          res.messages.map((m) => ({
            id: m.id,
            role: m.role === 'user' ? 'user' : 'bot',
            text: m.text,
            created_at: m.created_at,
          })),
        );
      }
    } catch {
      // ignore transient error
    }
  };

  useEffect(() => {
    if (!creds) return;
    nativeCall.requestNotificationPermission();
    refreshOverview(creds);
    mobileApi.voices(creds).then(setVoicesData).catch(() => { /* ignore */ });
    refreshLab(creds);
    refreshEvents(creds);
    checkAppUpdate(creds);
    loadChatHistory(creds);
    const handleNativeAction = async (ev: { action: 'answer' | 'decline' | 'hangup'; eventId: string }) => {
      if (ev.action === 'hangup') {
        await endLiveCall();
      } else if (ev.action === 'decline') {
        Vibration.cancel();
        Speech.stop();
        setIncomingCall(null);
        if (ev.eventId) {
          try { await mobileApi.ackEvent(creds, ev.eventId, 'decline'); } catch { /* ignore */ }
        }
      } else if (ev.action === 'answer') {
        Vibration.cancel();
        Speech.stop();
        setIncomingCall(null);
        setTab('call');
        if (ev.eventId) {
          try { await mobileApi.ackEvent(creds, ev.eventId, 'answer'); } catch { /* ignore */ }
        }
        setCallActive(true);
        callActiveRef.current = true;
        nativeCall.startOngoingCall('Unleash');
        startListeningTurn();
      }
    };
    const unsubNative = nativeCall.subscribe(handleNativeAction);
    const unsubNativeState = nativeCall.subscribeState((st) => {
      if (st.phase === 'error') {
        setCallPhase('idle');
        if (st.reply) setCallReply(st.reply);
        return;
      }
      setCallPhase(st.phase);
      setCallBusy(st.phase === 'thinking');
      if (st.transcript) setCallTranscript(st.transcript);
      if (st.reply) setCallReply(st.reply);
    });
    nativeCall.consumePendingAction().then((pending) => {
      if (pending) handleNativeAction(pending);
    });
    // Register FCM push token so the laptop can wake this phone even when the app is killed
    nativeCall.getFcmToken().then((tok) => {
      if (tok) {
        mobileApi.registerPushToken(creds, tok, 'fcm').catch(() => { /* ignore */ });
      }
    });
    const unsubFcm = nativeCall.subscribeFcmToken((tok) => {
      mobileApi.registerPushToken(creds, tok, 'fcm').catch(() => { /* ignore */ });
    });
    // Upload any local uncaught native crash report privately to the laptop (zero third-party cloud)
    nativeCall.consumePendingCrash().then((crash) => {
      if (crash && crash.message) {
        mobileApi.reportCrash(creds, crash).catch(() => { /* ignore */ });
      }
    });
    // Check Samsung/Android battery exemption so background calls stay alive
    nativeCall.isIgnoringBatteryOptimizations().then((ignoring) => {
      if (!ignoring && Platform.OS === 'android') {
        Alert.alert(
          'Keep Calls Alive in Background',
          'Samsung/Android may pause background calls to save battery. Allow "Unrestricted" battery use for Unleash?',
          [
            { text: 'Later', style: 'cancel' },
            { text: 'Allow', onPress: () => nativeCall.requestIgnoreBatteryOptimizations() },
          ],
        );
      }
    });
    const ovId = setInterval(() => refreshOverview(creds), 20000);
    const evId = setInterval(() => refreshEvents(creds), 5000);
    return () => {
      unsubNative();
      unsubNativeState();
      unsubFcm();
      clearInterval(ovId);
      clearInterval(evId);
      Vibration.cancel();
    };
  }, [creds]);

  useEffect(() => {
    if (callActive) {
      setCallSeconds(0);
      callTimerRef.current = setInterval(() => setCallSeconds((s) => s + 1), 1000);
    } else if (callTimerRef.current) {
      clearInterval(callTimerRef.current);
      callTimerRef.current = null;
    }
    return () => {
      if (callTimerRef.current) clearInterval(callTimerRef.current);
    };
  }, [callActive]);

  useEffect(() => {
    if (callPhase === 'idle') {
      orbPulse.setValue(1);
      return;
    }
    const loop = Animated.loop(
      Animated.sequence([
        Animated.timing(orbPulse, { toValue: callPhase === 'speaking' ? 1.09 : 1.05, duration: callPhase === 'thinking' ? 420 : 650, useNativeDriver: true }),
        Animated.timing(orbPulse, { toValue: 1, duration: callPhase === 'thinking' ? 420 : 650, useNativeDriver: true }),
      ]),
    );
    loop.start();
    return () => loop.stop();
  }, [callPhase, orbPulse]);

  const attemptPair = async (candidate: MobileCreds) => {
    setPairErr('');
    if (!candidate.serverUrl.startsWith('http') || !candidate.token) {
      setPairErr('Enter your laptop URL (http://...) and pairing token.');
      return;
    }
    try {
      const ov = await mobileApi.overview(candidate);
      await saveCreds(candidate);
      setCreds(candidate);
      setOverview(ov);
      setQrOpen(false);
    } catch (e: any) {
      setQrOpen(false);
      const msg = String(e?.message || '');
      if (msg === 'UNAUTHORIZED') {
        setPairErr('Invalid pairing token.');
      } else if (msg === 'RATE_LIMITED') {
        setPairErr('Too many failed attempts. Wait a few minutes.');
      } else if (msg.includes('locked') || msg === 'DEVICE_LOCKED') {
        setPairErr('Laptop is locked to another device. Click Revoke & Rotate on your PC.');
      } else if (msg.includes('Tailscale')) {
        setPairErr('Tailscale-only lock is active on your laptop. Connect via Tailscale.');
      } else {
        setPairErr('Could not reach your laptop. Check Wi-Fi or Tailscale.');
      }
    }
  };

  const openQrScanner = async () => {
    setPairErr('');
    setQrScannedLock(false);
    if (!camPerm?.granted) {
      const res = await requestCamPerm();
      if (!res.granted) {
        setPairErr('Camera permission is required to scan the QR code.');
        return;
      }
    }
    setQrOpen(true);
  };

  const handleBarcodeScanned = async ({ data }: { data: string }) => {
    if (qrScannedLock) return;
    const parsed = parseQrPairPayload(data);
    if (!parsed) return;
    setQrScannedLock(true);
    setUrlInput(parsed.serverUrl);
    setTokenInput(parsed.token);
    await attemptPair(parsed);
    setQrScannedLock(false);
  };

  const handleAnswerCall = async () => {
    if (!creds || !incomingCall) return;
    Vibration.cancel();
    Speech.stop();
    const call = incomingCall;
    setIncomingCall(null);
    setCallReply(call.body || 'Connected to your laptop.');
    setTab('call');
    nativeCall.startOngoingCall(call.title || 'Unleash');
    try {
      await mobileApi.ackEvent(creds, call.id, 'answer');
    } catch {
      // ignore
    }
    if (!callMuted && call.body) {
      setCallActive(true);
      callActiveRef.current = true;
      await playReplyAudio(call.body, call.tts_clip_id, null);
    } else {
      setCallActive(true);
      callActiveRef.current = true;
      startListeningTurn();
    }
  };

  const handleDeclineCall = async () => {
    if (!creds || !incomingCall) return;
    Vibration.cancel();
    Speech.stop();
    nativeCall.endCall();
    const call = incomingCall;
    setIncomingCall(null);
    try {
      await mobileApi.ackEvent(creds, call.id, 'decline');
    } catch {
      // ignore
    }
  };

  const handleDismissAlert = async (alertItem: MobileEventItem) => {
    if (!creds) return;
    setPendingAlerts((prev) => prev.filter((a) => a.id !== alertItem.id));
    try {
      await mobileApi.ackEvent(creds, alertItem.id, 'read');
    } catch {
      // ignore
    }
  };

  const handleSendChat = async () => {
    if (!creds || !chatText.trim() || sending) return;
    const text = chatText.trim();
    setChatText('');
    const nowIso = new Date().toISOString();
    setMessages((prev) => [...prev, { id: String(Date.now()), role: 'user', text, created_at: nowIso }]);
    setSending(true);
    try {
      const res = await mobileApi.chat(creds, text);
      setMessages((prev) => [
        ...prev,
        { id: `${Date.now()}_b`, role: 'bot', text: res.reply || 'Done.' },
      ]);
    } catch {
      setMessages((prev) => [
        ...prev,
        { id: `${Date.now()}_e`, role: 'bot', text: 'Could not reach your laptop.' },
      ]);
    } finally {
      setSending(false);
    }
  };

  const clearVadTimer = () => {
    if (vadTimerRef.current) {
      clearInterval(vadTimerRef.current);
      vadTimerRef.current = null;
    }
  };

  const stopRecordingSafe = async (): Promise<string | null> => {
    clearVadTimer();
    const rec = recordingRef.current;
    recordingRef.current = null;
    if (!rec) return null;
    try {
      await rec.stopAndUnloadAsync();
      return rec.getURI();
    } catch {
      return null;
    }
  };

  const stopPlaybackSafe = async () => {
    Speech.stop();
    const snd = soundRef.current;
    soundRef.current = null;
    if (snd) {
      try {
        await snd.stopAsync();
        await snd.unloadAsync();
      } catch {
        // ignore
      }
    }
  };

  const applyAudioRoute = async (forRecording: boolean) => {
    try {
      await Audio.setAudioModeAsync({
        allowsRecordingIOS: forRecording,
        playsInSilentModeIOS: true,
        playThroughEarpieceAndroid: !speakerOnRef.current,
        shouldDuckAndroid: true,
      });
    } catch {
      // ignore
    }
  };

  const playReplyAudio = async (reply: string, ttsClipId?: string | null, ttsAudioB64?: string | null) => {
    const activeCreds = credsRef.current;
    if (callMutedRef.current || !callActiveRef.current) {
      if (callActiveRef.current && !micMutedRef.current) startListeningTurn();
      else setCallPhase('idle');
      return;
    }
    setCallPhase('speaking');
    await stopPlaybackSafe();

    const finishCallback = () => {
      if (callActiveRef.current && !micMutedRef.current) startListeningTurn();
      else setCallPhase('idle');
    };

    // Fast path: inline Piper WAV base64 (zero extra HTTPS GET round-trip over Tailscale!)
    const inlineUri = ttsAudioB64 ? `data:audio/wav;base64,${ttsAudioB64}` : null;
    const remoteUri = !inlineUri && ttsClipId && activeCreds && deviceId
      ? mobileApi.ttsClipUrl(activeCreds, ttsClipId, deviceId)
      : null;
    const targetUri = inlineUri || remoteUri;

    if (targetUri) {
      try {
        await applyAudioRoute(false);
        const { sound } = await Audio.Sound.createAsync(
          { uri: targetUri },
          { shouldPlay: true, volume: 1.0 },
        );
        soundRef.current = sound;
        sound.setOnPlaybackStatusUpdate((status) => {
          if (status.isLoaded && status.didJustFinish) {
            stopPlaybackSafe();
            finishCallback();
          }
        });
        return;
      } catch {
        // fall through to expo-speech
      }
    }

    Speech.speak(reply, {
      language: 'en-US',
      rate: 1.02,
      onDone: finishCallback,
      onStopped: () => {
        if (!callActiveRef.current) setCallPhase('idle');
      },
      onError: finishCallback,
    });
  };

  const endLiveCall = async () => {
    setCallActive(false);
    callActiveRef.current = false;
    setCallPhase('idle');
    setCallBusy(false);
    setCallShowType(false);
    nativeCall.endCall();
    await stopPlaybackSafe();
    await stopRecordingSafe();
    setTab('chat');
    if (credsRef.current) refreshCallLogs(credsRef.current);
  };

  const startListeningTurn = async () => {
    const activeCreds = credsRef.current;
    if (!activeCreds || !callActiveRef.current || micMutedRef.current) return;
    await stopPlaybackSafe();
    await stopRecordingSafe();

    try {
      const perm = await Audio.requestPermissionsAsync();
      if (!perm.granted) {
        setCallReply('Microphone permission is needed for live calls.');
        await endLiveCall();
        return;
      }
      await applyAudioRoute(true);
      const rec = new Audio.Recording();
      await rec.prepareToRecordAsync({
        ...Audio.RecordingOptionsPresets.HIGH_QUALITY,
        isMeteringEnabled: true,
      });
      await rec.startAsync();
      recordingRef.current = rec;
      setCallPhase('listening');

      let speechStarted = false;
      let silenceMs = 0;
      const startMs = Date.now();
      vadTimerRef.current = setInterval(async () => {
        if (!callActiveRef.current || !recordingRef.current) {
          clearVadTimer();
          return;
        }
        try {
          const st = await rec.getStatusAsync();
          const meter = typeof st.metering === 'number' ? st.metering : -160;
          const elapsed = Date.now() - startMs;
          if (meter > -40) {
            speechStarted = true;
            silenceMs = 0;
          } else if (speechStarted) {
            silenceMs += 150;
          }
          if ((speechStarted && silenceMs >= 900) || elapsed >= 18000) {
            await finishAndSendTurn();
          }
        } catch {
          clearVadTimer();
        }
      }, 150);
    } catch {
      setCallReply('Could not start microphone.');
      await endLiveCall();
    }
  };

  const finishAndSendTurn = async () => {
    const activeCreds = credsRef.current;
    const uri = await stopRecordingSafe();
    if (!uri || !activeCreds || !callActiveRef.current) {
      if (callActiveRef.current && !micMutedRef.current) {
        setTimeout(() => startListeningTurn(), 200);
      }
      return;
    }
    setCallPhase('thinking');
    setCallBusy(true);
    try {
      const res = await mobileApi.voiceAudio(activeCreds, uri);
      if (res.status === 'empty' || !res.transcript) {
        setCallBusy(false);
        if (callActiveRef.current && !micMutedRef.current) {
          startListeningTurn();
        } else {
          setCallPhase('idle');
        }
        return;
      }
      setCallTranscript(res.transcript);
      const reply = res.reply || 'Done.';
      setCallReply(reply);
      setCallBusy(false);
      await playReplyAudio(reply, res.tts_clip_id, res.tts_audio_b64);
    } catch {
      setCallBusy(false);
      setCallReply('Could not reach your laptop. Tap to retry.');
      setCallPhase('idle');
    }
  };

  const handleCallOrbPress = async () => {
    if (!callActive) {
      try {
        const perm = await Audio.requestPermissionsAsync();
        if (!perm.granted) {
          setCallReply('Microphone permission is needed for live calls.');
          return;
        }
      } catch {
        setCallReply('Could not request microphone permission.');
        return;
      }
      setCallActive(true);
      callActiveRef.current = true;
      setMicMuted(false);
      micMutedRef.current = false;
      setCallReply('Listening in background… speak naturally.');
      if (nativeCall.hasBackgroundLoop && creds && deviceId) {
        nativeCall.startLiveCall('Unleash', creds.serverUrl, creds.token, deviceId, getDeviceName(), speakerOnRef.current);
      } else {
        nativeCall.startOngoingCall('Unleash');
        await startListeningTurn();
      }
      return;
    }
    if (callPhase === 'listening') {
      if (nativeCall.hasBackgroundLoop) nativeCall.sendNow();
      else await finishAndSendTurn();
      return;
    }
    if (callPhase === 'speaking') {
      if (nativeCall.hasBackgroundLoop) nativeCall.interruptCall();
      else {
        await stopPlaybackSafe();
        await startListeningTurn();
      }
      return;
    }
    if (callPhase === 'idle' && !micMutedRef.current) {
      if (nativeCall.hasBackgroundLoop && creds && deviceId) {
        nativeCall.startLiveCall('Unleash', creds.serverUrl, creds.token, deviceId, getDeviceName(), speakerOnRef.current);
      } else {
        await startListeningTurn();
      }
    }
  };

  const handleToggleSpeaker = async () => {
    const next = !speakerOn;
    setSpeakerOn(next);
    speakerOnRef.current = next;
    if (nativeCall.hasBackgroundLoop) nativeCall.setSpeaker(next);
    await applyAudioRoute(callPhase === 'listening');
  };

  const handleCaptureScreen = async (isLiveTick = false) => {
    if (!creds || !deviceId || screenBusyRef.current) return;
    screenBusyRef.current = true;
    if (!isLiveTick) {
      setScreenErr('');
      setScreenLoading(true);
    }
    try {
      const url = mobileApi.screenUrl(creds, deviceId, screenSeqRef.current, isLiveTick);
      const resp = await fetch(url);
      if (resp.status === 204) {
        // Unchanged screen frame — skip re-render & save data!
        const nextSeq = parseInt(resp.headers.get('X-Frame-Seq') || '0', 10);
        if (nextSeq > 0) screenSeqRef.current = nextSeq;
        return;
      }
      if (!resp.ok) {
        const errJson = await resp.json().catch(() => ({} as { detail?: string }));
        setScreenUri(null);
        setScreenErr(errJson?.detail || `Screen capture failed (HTTP ${resp.status}).`);
        if (isLiveTick) setScreenLive(false);
        return;
      }
      const nextSeq = parseInt(resp.headers.get('X-Frame-Seq') || '0', 10);
      if (nextSeq > 0) screenSeqRef.current = nextSeq;
      const blob = await resp.blob();
      const reader = new FileReader();
      reader.onloadend = () => {
        if (typeof reader.result === 'string') setScreenUri(reader.result);
      };
      reader.readAsDataURL(blob);
      setScreenErr('');
    } catch {
      if (!isLiveTick) {
        setScreenUri(null);
        setScreenErr('Could not reach your laptop for screen capture.');
      }
    } finally {
      screenBusyRef.current = false;
      if (!isLiveTick) setScreenLoading(false);
    }
  };

  useEffect(() => {
    if (!screenLive || tab !== 'laptop' || !creds) return;
    handleCaptureScreen(false);
    const id = setInterval(() => handleCaptureScreen(true), 700);
    return () => clearInterval(id);
  }, [screenLive, tab, creds]);

  const handleVolumeAction = async (act: 'volume_down' | 'volume_mute' | 'volume_up') => {
    if (!creds) return;
    try {
      const res = await mobileApi.quickAction(creds, act);
      const msg = res?.result?.message || (act === 'volume_mute' ? 'Toggled mute.' : 'Volume updated.');
      setVolToast(msg);
      setTimeout(() => setVolToast(''), 2500);
    } catch {
      setVolToast('Volume control failed.');
    }
  };

  const handleCallTurn = async () => {
    if (!creds || !callInput.trim() || callBusy) return;
    const text = callInput.trim();
    setCallInput('');
    setCallTranscript(text);
    setCallBusy(true);
    setCallPhase('thinking');
    try {
      const res = await mobileApi.voiceTurn(creds, text);
      const reply = res.reply || 'Done.';
      setCallReply(reply);
      setCallBusy(false);
      if (!callMuted) {
        if (callActive) {
          await playReplyAudio(reply, res.tts_clip_id, res.tts_audio_b64);
        } else {
          setCallPhase('speaking');
          Speech.stop();
          Speech.speak(reply, { language: 'en-US', rate: 1.02, onDone: () => setCallPhase('idle') });
        }
      } else {
        setCallPhase('idle');
      }
    } catch {
      setCallReply('Could not reach your laptop.');
      setCallPhase('idle');
      setCallBusy(false);
    }
  };

  if (booting) {
    return (
      <SafeAreaView style={styles.center}>
        <StatusBar style="light" />
        <ActivityIndicator color={theme.text} />
      </SafeAreaView>
    );
  }

  if (!creds) {
    return (
      <SafeAreaView style={styles.pairWrap}>
        <StatusBar style="light" />
        <Text style={styles.pairTitle}>Unleash Mobile</Text>
        <Text style={styles.muted}>
          Scan the QR code in Unleash Studio → Settings → Mobile Remote to lock this phone to your laptop over Tailscale or Wi-Fi.
        </Text>
        <Pressable style={styles.btnPrimary} onPress={openQrScanner}>
          <Text style={styles.btnPrimaryText}>Scan QR Code to Pair</Text>
        </Pressable>
        <Text style={[styles.muted, { textAlign: 'center', marginTop: 4 }]}>or enter manually</Text>
        <TextInput
          style={styles.input}
          value={urlInput}
          onChangeText={setUrlInput}
          placeholder="http://<tailscale-ip>:8001"
          placeholderTextColor={theme.muted}
          autoCapitalize="none"
          autoCorrect={false}
        />
        <TextInput
          style={styles.input}
          value={tokenInput}
          onChangeText={setTokenInput}
          placeholder="Pairing token"
          placeholderTextColor={theme.muted}
          secureTextEntry
          autoCapitalize="none"
          autoCorrect={false}
        />
        <Pressable
          style={styles.btnSmall}
          onPress={() => attemptPair({ serverUrl: urlInput.trim(), token: tokenInput.trim() })}
        >
          <Text style={[styles.btnText, { textAlign: 'center' }]}>Connect Manually</Text>
        </Pressable>
        {pairErr ? <Text style={[styles.muted, { color: theme.err }]}>{pairErr}</Text> : null}

        <Modal visible={qrOpen} animationType="slide" onRequestClose={() => setQrOpen(false)}>
          <View style={{ flex: 1, backgroundColor: '#000' }}>
            <CameraView
              style={{ flex: 1 }}
              facing="back"
              barcodeScannerSettings={{ barcodeTypes: ['qr'] }}
              onBarcodeScanned={handleBarcodeScanned}
            />
            <View style={styles.qrOverlay}>
              <Text style={{ color: '#fff', fontSize: 15, fontWeight: '600', marginBottom: 12 }}>
                Point at the QR code on your laptop
              </Text>
              <Pressable style={styles.btnPrimary} onPress={() => setQrOpen(false)}>
                <Text style={styles.btnPrimaryText}>Cancel</Text>
              </Pressable>
            </View>
          </View>
        </Modal>
      </SafeAreaView>
    );
  }

  const pendingCount = overview?.pending_suggestions ?? lab.proposals.length;

  return (
    <SafeAreaView style={styles.root}>
      <StatusBar style="light" />
      <View style={styles.header}>
        <View style={[styles.rowCenter, { flexShrink: 1 }]}>
          <View style={[styles.dot, { backgroundColor: overview ? theme.ok : theme.err }]} />
          <Text style={styles.headerTitle}>Unleash</Text>
        </View>
        <View style={[styles.rowCenter, { flexShrink: 0 }]}>
          {tab === 'chat' ? (
            <Pressable
              style={[styles.btnPrimarySmall, { marginRight: 6 }]}
              onPress={() => setTab('call')}
            >
              <Text style={styles.btnPrimaryText}>Call</Text>
            </Pressable>
          ) : null}
          <Pressable style={[styles.btnSmall, { maxWidth: 165 }]} onPress={openModelPicker}>
            <Text style={styles.btnText} numberOfLines={1} ellipsizeMode="tail">
              {(overview?.active_model || 'Model').split(':')[0]} ▾
            </Text>
          </Pressable>
        </View>
      </View>

      {callActive && tab !== 'call' ? (
        <Pressable
          style={{
            backgroundColor: '#0f291e',
            borderBottomWidth: 1,
            borderBottomColor: '#1f513b',
            paddingHorizontal: 14,
            paddingVertical: 8,
            flexDirection: 'row',
            alignItems: 'center',
            justifyContent: 'space-between',
          }}
          onPress={() => setTab('call')}
        >
          <Text style={{ color: '#86efac', fontSize: 12, fontWeight: '600' }}>
            ● Live Call · {formatCallDuration(callSeconds)} · Tap to return
          </Text>
          <Text style={{ color: '#86efac', fontSize: 12 }}>›</Text>
        </Pressable>
      ) : null}

      {copyToast ? (
        <View
          pointerEvents="none"
          style={{
            position: 'absolute',
            top: 64,
            alignSelf: 'center',
            zIndex: 50,
            backgroundColor: '#22242a',
            borderWidth: 1,
            borderColor: '#3f4450',
            borderRadius: 16,
            paddingHorizontal: 14,
            paddingVertical: 6,
          }}
        >
          <Text style={{ color: '#f4f4f5', fontSize: 12, fontWeight: '500' }}>{copyToast}</Text>
        </View>
      ) : null}

      <KeyboardAvoidingView
        style={{ flex: 1 }}
        behavior={Platform.OS === 'ios' ? 'padding' : undefined}
      >
        {tab === 'chat' && (
          <View style={styles.pane}>
            {pendingAlerts.length > 0 && (
              <View style={[styles.card, { marginBottom: 10 }]}>
                <Text style={[styles.cardTitle, { marginBottom: 4 }]}>
                  {pendingAlerts[0].title}
                </Text>
                <Text style={styles.muted}>{pendingAlerts[0].body}</Text>
                <View style={[styles.rowCenter, { marginTop: 8, gap: 8 }]}>
                  <Pressable
                    style={styles.btnSmall}
                    onPress={() => handleDismissAlert(pendingAlerts[0])}
                  >
                    <Text style={styles.btnText}>Got it</Text>
                  </Pressable>
                  <Pressable
                    style={styles.btnPrimarySmall}
                    onPress={() => {
                      const a = pendingAlerts[0];
                      setMessages((prev) => [
                        ...prev,
                        { id: a.id, role: 'bot', text: `${a.title}: ${a.body}` },
                      ]);
                      handleDismissAlert(a);
                    }}
                  >
                    <Text style={styles.btnPrimaryText}>Keep in Chat</Text>
                  </Pressable>
                </View>
              </View>
            )}
            <FlatList
              ref={chatListRef}
              data={[...messages].reverse()}
              inverted
              keyExtractor={(m) => m.id}
              onScroll={(e) => {
                const y = e.nativeEvent.contentOffset.y;
                setShowJumpLatest(y > 220);
              }}
              scrollEventThrottle={60}
              contentContainerStyle={{ gap: 8, paddingTop: 12, paddingBottom: 4 }}
              ListEmptyComponent={<Text style={styles.muted}>Send a command or question to your PC from anywhere.</Text>}
              ListHeaderComponent={sending ? <ThinkingDots /> : null}
              renderItem={({ item }) => {
                const ts = formatMsgTime(item.created_at);
                return (
                  <Pressable
                    onLongPress={() => handleCopyText(item.text)}
                    style={[styles.msg, item.role === 'user' ? styles.msgUser : styles.msgBot]}
                  >
                    <Text style={item.role === 'user' ? styles.msgUserText : styles.msgBotText}>
                      {item.text}
                    </Text>
                    {ts ? (
                      <Text
                        style={{
                          fontSize: 10,
                          marginTop: 4,
                          color: item.role === 'user' ? '#52525b' : '#71717a',
                          alignSelf: item.role === 'user' ? 'flex-end' : 'flex-start',
                        }}
                      >
                        {ts}
                      </Text>
                    ) : null}
                  </Pressable>
                );
              }}
            />
            {showJumpLatest ? (
              <Pressable
                style={{
                  position: 'absolute',
                  right: 16,
                  bottom: 68,
                  backgroundColor: '#22242a',
                  borderWidth: 1,
                  borderColor: '#3f4450',
                  borderRadius: 18,
                  paddingHorizontal: 12,
                  paddingVertical: 6,
                }}
                onPress={() => {
                  chatListRef.current?.scrollToOffset({ offset: 0, animated: true });
                  setShowJumpLatest(false);
                }}
              >
                <Text style={{ color: '#f4f4f5', fontSize: 12, fontWeight: '600' }}>↓ Latest</Text>
              </Pressable>
            ) : null}
            <View style={styles.chatRow}>
              {messages.length > 0 && (
                <Pressable
                  style={styles.btnSmall}
                  onPress={() =>
                    Alert.alert('Clear Chat', 'Delete all saved mobile chat history?', [
                      { text: 'Cancel', style: 'cancel' },
                      {
                        text: 'Clear',
                        style: 'destructive',
                        onPress: async () => {
                          setMessages([]);
                          try {
                            await mobileApi.clearChatHistory(creds);
                          } catch {
                            // ignore
                          }
                        },
                      },
                    ])
                  }
                >
                  <Text style={styles.muted}>Clear</Text>
                </Pressable>
              )}
              <TextInput
                style={[styles.input, { flex: 1 }]}
                value={chatText}
                onChangeText={setChatText}
                placeholder="Message Unleash…"
                placeholderTextColor={theme.muted}
                onSubmitEditing={handleSendChat}
              />
              <Pressable style={styles.btnPrimary} onPress={handleSendChat} disabled={sending}>
                <Text style={styles.btnPrimaryText}>{sending ? '…' : 'Send'}</Text>
              </Pressable>
            </View>
          </View>
        )}

        {tab === 'call' && (
          <View style={[styles.pane, { alignItems: 'center', justifyContent: 'space-between', paddingVertical: 18 }]}>
            <View style={[styles.rowBetween, { width: '100%' }]}>
              <Pressable style={styles.btnSmall} onPress={() => setTab('chat')}>
                <Text style={styles.btnText}>← Chat</Text>
              </Pressable>
              <Text style={[styles.muted, { fontSize: 13 }]}>
                {callActive ? `${formatCallDuration(callSeconds)} · ${speakerOn ? 'Speaker' : 'Earpiece'}` : 'Ready to call'}
              </Text>
              <View style={{ width: 62 }} />
            </View>

            <View style={{ alignItems: 'center', gap: 16, width: '100%' }}>
              <Animated.View style={{ transform: [{ scale: orbPulse }] }}>
                <Pressable
                  style={[
                    styles.callOrb,
                    callPhase === 'listening' && { borderColor: theme.ok, borderWidth: 3 },
                    callPhase === 'thinking' && { borderColor: theme.warn, borderWidth: 3 },
                    callPhase === 'speaking' && { borderColor: '#60a5fa', borderWidth: 3 },
                  ]}
                  onPress={handleCallOrbPress}
                >
                  <Text style={{ color: theme.text, fontWeight: '700', fontSize: 15 }}>
                    {callPhase === 'listening'
                      ? 'Listening…'
                      : callPhase === 'thinking'
                      ? 'Thinking…'
                      : callPhase === 'speaking'
                      ? 'Speaking…'
                      : 'Call'}
                  </Text>
                  <Text style={[styles.muted, { marginTop: 4, fontSize: 10 }]}>
                    {callPhase === 'listening'
                      ? 'tap to send now'
                      : callPhase === 'speaking'
                      ? 'tap to interrupt'
                      : callActive
                      ? 'tap to speak'
                      : '1-on-1 live voice'}
                  </Text>
                </Pressable>
              </Animated.View>
              <View style={styles.card}>
                {callTranscript ? (
                  <Text style={[styles.muted, { marginBottom: 6 }]}>You: {callTranscript}</Text>
                ) : null}
                <Text style={styles.bodyText}>{callReply}</Text>
              </View>
            </View>

            <View style={{ width: '100%', gap: 12 }}>
              <View style={styles.callControlsRow}>
                <Pressable
                  style={[styles.callCtrlBtn, micMuted && styles.callCtrlActive]}
                  onPress={async () => {
                    const next = !micMuted;
                    setMicMuted(next);
                    micMutedRef.current = next;
                    if (nativeCall.hasBackgroundLoop) {
                      nativeCall.setMicMuted(next);
                    } else if (next) {
                      await stopRecordingSafe();
                      if (callPhase === 'listening') setCallPhase('idle');
                    } else if (callActive && callPhase === 'idle') {
                      startListeningTurn();
                    }
                  }}
                >
                  <Text style={styles.btnText}>{micMuted ? 'Unmute' : 'Mute'}</Text>
                </Pressable>
                <Pressable
                  style={[styles.callCtrlBtn, speakerOn && styles.callCtrlActive]}
                  onPress={handleToggleSpeaker}
                >
                  <Text style={styles.btnText}>{speakerOn ? 'Speaker' : 'Earpiece'}</Text>
                </Pressable>
                <Pressable
                  style={[styles.callCtrlBtn, callShowType && styles.callCtrlActive]}
                  onPress={() => setCallShowType((v) => !v)}
                >
                  <Text style={styles.btnText}>Type</Text>
                </Pressable>
              </View>

              {callShowType && (
                <View style={styles.chatRow}>
                  <TextInput
                    style={[styles.input, { flex: 1 }]}
                    value={callInput}
                    onChangeText={setCallInput}
                    placeholder="Type a message on call…"
                    placeholderTextColor={theme.muted}
                    onSubmitEditing={handleCallTurn}
                  />
                  <Pressable style={styles.btnPrimary} onPress={handleCallTurn}>
                    <Text style={styles.btnPrimaryText}>Send</Text>
                  </Pressable>
                </View>
              )}

              <View style={{ alignItems: 'center' }}>
                {callActive ? (
                  <Pressable style={styles.hangupBtn} onPress={endLiveCall}>
                    <Text style={{ color: '#fff', fontSize: 15, fontWeight: '700' }}>End Call</Text>
                  </Pressable>
                ) : (
                  <Pressable style={styles.answerBtn} onPress={handleCallOrbPress}>
                    <Text style={{ color: '#052e16', fontSize: 15, fontWeight: '700' }}>Start Call</Text>
                  </Pressable>
                )}
              </View>
            </View>
          </View>
        )}

        {tab === 'lab' && (
          <ScrollView style={styles.pane} contentContainerStyle={{ gap: 12, paddingBottom: 24 }}>
            <View style={styles.card}>
              <Text style={styles.cardTitle}>Suggestions</Text>
              {lab.proposals.length === 0 ? (
                <Text style={[styles.muted, { marginTop: 6 }]}>All quiet — nothing waiting.</Text>
              ) : (
                lab.proposals.map((p) => {
                  const actionable = p.action_kind === 'self_patch_proposal' || p.action_kind === 'sim_lab_prep';
                  return (
                    <View key={p.proposal_id} style={styles.listItem}>
                      <Text style={styles.itemTitle}>{p.title}</Text>
                      <Text style={styles.muted}>{p.message}</Text>
                      <View style={[styles.rowCenter, { marginTop: 8, gap: 8 }]}>
                        {actionable ? (
                          <>
                            <Pressable
                              style={styles.btnPrimarySmall}
                              onPress={async () => {
                                await mobileApi.resolveProposal(creds, p.proposal_id, 'approve');
                                refreshLab(creds);
                                refreshOverview(creds);
    mobileApi.voices(creds).then(setVoicesData).catch(() => { /* ignore */ });
                              }}
                            >
                              <Text style={styles.btnPrimaryText}>Approve</Text>
                            </Pressable>
                            <Pressable
                              style={styles.btnSmall}
                              onPress={async () => {
                                await mobileApi.resolveProposal(creds, p.proposal_id, 'dismiss');
                                refreshLab(creds);
                                refreshOverview(creds);
    mobileApi.voices(creds).then(setVoicesData).catch(() => { /* ignore */ });
                              }}
                            >
                              <Text style={styles.btnText}>Dismiss</Text>
                            </Pressable>
                          </>
                        ) : (
                          <Pressable
                            style={styles.btnSmall}
                            onPress={async () => {
                              await mobileApi.resolveProposal(creds, p.proposal_id, 'dismiss');
                              refreshLab(creds);
                              refreshOverview(creds);
    mobileApi.voices(creds).then(setVoicesData).catch(() => { /* ignore */ });
                            }}
                          >
                            <Text style={styles.btnText}>Got it</Text>
                          </Pressable>
                        )}
                      </View>
                    </View>
                  );
                })
              )}
            </View>

            <View style={styles.card}>
              <Text style={styles.cardTitle}>Sim Lab Runs</Text>
              {lab.sim_runs.length === 0 ? (
                <Text style={[styles.muted, { marginTop: 6 }]}>No runs yet.</Text>
              ) : (
                lab.sim_runs.slice(0, 5).map((r) => (
                  <View key={r.sim_id} style={styles.listItem}>
                    <Text style={styles.bodyText}>{r.goal}</Text>
                    <Text style={styles.muted}>
                      {r.status} · {Math.round((r.best_score || 0) * 100)}%
                    </Text>
                  </View>
                ))
              )}
            </View>

            <View style={styles.card}>
              <Text style={styles.cardTitle}>Self-Patches</Text>
              {lab.patches.length === 0 ? (
                <Text style={[styles.muted, { marginTop: 6 }]}>No patches yet.</Text>
              ) : (
                lab.patches.slice(0, 5).map((p) => (
                  <View key={p.patch_id} style={[styles.listItem, styles.rowBetween]}>
                    <View style={{ flex: 1 }}>
                      <Text style={styles.bodyText}>{p.target_rel_path}</Text>
                      <Text style={styles.muted}>{p.status}</Text>
                    </View>
                    {p.status === 'verified' && (
                      <Pressable
                        style={styles.btnPrimarySmall}
                        onPress={async () => {
                          await mobileApi.patchAction(creds, p.patch_id, 'apply');
                          refreshLab(creds);
                        }}
                      >
                        <Text style={styles.btnPrimaryText}>Apply</Text>
                      </Pressable>
                    )}
                    {p.status === 'applied' && (
                      <Pressable
                        style={styles.btnSmall}
                        onPress={async () => {
                          await mobileApi.patchAction(creds, p.patch_id, 'rollback');
                          refreshLab(creds);
                        }}
                      >
                        <Text style={styles.btnText}>Rollback</Text>
                      </Pressable>
                    )}
                  </View>
                ))
              )}
            </View>
          </ScrollView>
        )}

        {tab === 'laptop' && (
          <ScrollView style={styles.pane} contentContainerStyle={{ gap: 12, paddingBottom: 24 }}>
            <View style={styles.card}>
              <Text style={styles.cardTitle}>Status</Text>
              <View style={[styles.rowBetween, { marginTop: 10 }]}>
                <View>
                  <Text style={styles.muted}>Battery</Text>
                  <Text style={styles.stat}>{overview?.battery?.percent ?? '—'}%</Text>
                </View>
                <View>
                  <Text style={styles.muted}>RAM</Text>
                  <Text style={styles.stat}>{overview?.ram?.used_percent ?? '—'}%</Text>
                </View>
                <View>
                  <Text style={styles.muted}>GPU</Text>
                  <Text style={styles.stat}>{overview?.gpu?.utilization_percent ?? '—'}%</Text>
                </View>
              </View>
              <Text style={[styles.muted, { marginTop: 8 }]}>
                {overview?.device_locked
                  ? 'Security: Locked strictly to this phone'
                  : 'Security: Waiting for device lock'}
                {overview?.tailscale_only ? ' · Tailscale only' : ''}
              </Text>
            </View>

            <View style={styles.card}>
              <Text style={styles.cardTitle}>Quick Controls</Text>
              <View style={[styles.rowBetween, { marginTop: 10, gap: 8 }]}>
                {(['volume_down', 'volume_mute', 'volume_up'] as const).map((act) => (
                  <Pressable
                    key={act}
                    style={[styles.btnSmall, { flex: 1, alignItems: 'center' }]}
                    onPress={() => handleVolumeAction(act)}
                  >
                    <Text style={styles.btnText}>
                      {act === 'volume_down' ? 'Vol −' : act === 'volume_up' ? 'Vol +' : 'Mute'}
                    </Text>
                  </Pressable>
                ))}
              </View>
              {volToast ? (
                <Text style={[styles.muted, { marginTop: 8, color: theme.ok }]}>{volToast}</Text>
              ) : null}
              <Pressable
                style={[styles.btnSmall, styles.btnDanger, { marginTop: 10, alignItems: 'center' }]}
                onPress={() =>
                  Alert.alert('Lock Laptop', 'Lock your Windows workstation now?', [
                    { text: 'Cancel', style: 'cancel' },
                    { text: 'Lock', style: 'destructive', onPress: () => mobileApi.quickAction(creds, 'lock_workstation') },
                  ])
                }
              >
                <Text style={{ color: '#fca5a5', fontSize: 13 }}>Lock Laptop</Text>
              </Pressable>
            </View>

            <View style={styles.card}>
              <View style={styles.rowBetween}>
                <Text style={styles.cardTitle}>Screen View</Text>
                <View style={[styles.rowCenter, { gap: 8 }]}>
                  <Pressable
                    style={[styles.btnSmall, screenLive && { backgroundColor: theme.ok, borderColor: theme.ok }]}
                    onPress={() => setScreenLive((v) => !v)}
                  >
                    <Text style={[styles.btnText, screenLive && { color: '#052e16', fontWeight: '700' }]}>
                      {screenLive ? 'Live On' : 'Live'}
                    </Text>
                  </Pressable>
                  <Pressable style={styles.btnSmall} onPress={() => handleCaptureScreen(false)} disabled={screenLoading}>
                    <Text style={styles.btnText}>{screenLoading ? 'Capturing…' : 'Capture'}</Text>
                  </Pressable>
                </View>
              </View>
              {screenErr ? (
                <Text style={[styles.muted, { marginTop: 8, color: theme.err }]}>{screenErr}</Text>
              ) : screenUri ? (
                <Pressable onPress={() => setExpandedMedia('screen')}>
                  <Image
                    source={{ uri: screenUri }}
                    fadeDuration={0}
                    style={{ width: '100%', height: 210, borderRadius: 8, marginTop: 10, backgroundColor: theme.elevated }}
                    resizeMode="contain"
                  />
                  <Text style={[styles.muted, { fontSize: 11, textAlign: 'right', marginTop: 4 }]}>Tap to expand</Text>
                </Pressable>
              ) : null}
            </View>

            <View style={styles.card}>
              <View style={styles.rowBetween}>
                <Text style={styles.cardTitle}>Active Tasks</Text>
                <Pressable style={styles.btnSmall} onPress={() => refreshTasks(creds)}>
                  <Text style={styles.btnText}>Refresh</Text>
                </Pressable>
              </View>
              {tasks.length === 0 ? (
                <Text style={[styles.muted, { marginTop: 6 }]}>No active tasks.</Text>
              ) : (
                tasks.map((t) => (
                  <View key={t.task_id} style={[styles.listItem, styles.rowBetween]}>
                    <Text style={[styles.bodyText, { flex: 1 }]}>
                      {t.title} ({Math.round(t.progress || 0)}%)
                    </Text>
                    <Pressable
                      style={[styles.btnSmall, styles.btnDanger]}
                      onPress={async () => {
                        await mobileApi.controlTask(creds, t.task_id, 'cancel');
                        refreshTasks(creds);
                      }}
                    >
                      <Text style={{ color: '#fca5a5', fontSize: 12 }}>Cancel</Text>
                    </Pressable>
                  </View>
                ))
              )}
            </View>

            <View style={styles.card}>
              <View style={styles.rowBetween}>
                <View style={{ flex: 1 }}>
                  <Text style={styles.cardTitle}>Active Model</Text>
                  <Text style={styles.muted}>{overview?.active_model || 'Unknown'}</Text>
                </View>
                <Pressable style={styles.btnSmall} onPress={openModelPicker}>
                  <Text style={styles.btnText}>Change</Text>
                </Pressable>
              </View>
            </View>

            <View style={styles.card}>
              <Text style={styles.cardTitle}>Call Voice</Text>
              <Text style={[styles.muted, { marginTop: 2, marginBottom: 8 }]}>
                Default follows your laptop ({voicesData?.laptop_voice || 'loading…'}). Toggle ON to use a custom uploaded Piper voice (.onnx + .onnx.json) offline with zero delay.
              </Text>
              <View style={[styles.rowCenter, { flexWrap: 'wrap', gap: 8, marginBottom: 10 }]}>
                <Pressable
                  style={[styles.btnSmall, !voicesData?.use_custom && { borderColor: theme.ok }]}
                  disabled={voiceBusy}
                  onPress={async () => {
                    setVoiceBusy(true);
                    setVoiceMsg('');
                    try {
                      const res = await mobileApi.selectVoice(creds, false);
                      setVoicesData(res);
                      setCopyToast('Using laptop voice');
                      setTimeout(() => setCopyToast(''), 1600);
                    } catch (e: any) {
                      setVoiceMsg(String(e?.message || 'Failed to switch'));
                    } finally {
                      setVoiceBusy(false);
                    }
                  }}
                >
                  <Text style={{ color: !voicesData?.use_custom ? theme.ok : theme.text, fontSize: 12 }}>
                    {!voicesData?.use_custom ? '● Laptop Voice' : 'Use Laptop Voice'}
                  </Text>
                </Pressable>
                <Pressable
                  style={[styles.btnSmall, voicesData?.use_custom && { borderColor: theme.ok }]}
                  disabled={voiceBusy || !(voicesData?.selected_voice_id || voicesData?.voices?.[0]?.id)}
                  onPress={async () => {
                    const targetId = voicesData?.selected_voice_id || voicesData?.voices?.[0]?.id || '';
                    if (!targetId) return;
                    setVoiceBusy(true);
                    setVoiceMsg('');
                    try {
                      const res = await mobileApi.selectVoice(creds, true, targetId);
                      setVoicesData(res);
                      setCopyToast('Using custom voice');
                      setTimeout(() => setCopyToast(''), 1600);
                    } catch (e: any) {
                      setVoiceMsg(String(e?.message || 'Failed to switch'));
                    } finally {
                      setVoiceBusy(false);
                    }
                  }}
                >
                  <Text style={{ color: voicesData?.use_custom ? theme.ok : theme.text, fontSize: 12 }}>
                    {voicesData?.use_custom ? '● Custom Voice' : 'Use Custom Voice'}
                  </Text>
                </Pressable>
              </View>
              {(voicesData?.voices || []).length > 0 ? (
                <View style={{ marginBottom: 10 }}>
                  {(voicesData?.voices || []).map((v) => {
                    const isSel = voicesData?.use_custom && voicesData?.selected_voice_id === v.id;
                    return (
                      <View key={v.id} style={[styles.listItem, styles.rowBetween]}>
                        <View style={{ flex: 1, marginRight: 8 }}>
                          <Text style={{ color: isSel ? theme.ok : theme.text, fontSize: 13, fontWeight: '600' }}>
                            {v.name} {isSel ? '(Active)' : ''}
                          </Text>
                          <Text style={styles.muted}>{v.size_mb} MB · {v.filename}</Text>
                        </View>
                        <View style={styles.rowCenter}>
                          <Pressable
                            style={[styles.btnSmall, isSel && { borderColor: theme.ok }]}
                            disabled={voiceBusy}
                            onPress={async () => {
                              setVoiceBusy(true);
                              setVoiceMsg('');
                              try {
                                const res = await mobileApi.selectVoice(creds, true, v.id);
                                setVoicesData(res);
                              } catch (e: any) {
                                setVoiceMsg(String(e?.message || 'Select failed'));
                              } finally {
                                setVoiceBusy(false);
                              }
                            }}
                          >
                            <Text style={{ color: isSel ? theme.ok : theme.text, fontSize: 11 }}>
                              {isSel ? 'Active' : 'Use'}
                            </Text>
                          </Pressable>
                          <Pressable
                            style={[styles.btnSmall, { marginLeft: 6, borderColor: theme.err }]}
                            disabled={voiceBusy}
                            onPress={async () => {
                              setVoiceBusy(true);
                              setVoiceMsg('');
                              try {
                                const res = await mobileApi.deleteVoice(creds, v.id);
                                setVoicesData(res);
                              } catch (e: any) {
                                setVoiceMsg(String(e?.message || 'Delete failed'));
                              } finally {
                                setVoiceBusy(false);
                              }
                            }}
                          >
                            <Text style={{ color: '#fca5a5', fontSize: 11 }}>Del</Text>
                          </Pressable>
                        </View>
                      </View>
                    );
                  })}
                </View>
              ) : null}
              <TextInput
                style={[styles.input, { marginBottom: 8 }]}
                value={voiceNameInput}
                onChangeText={setVoiceNameInput}
                placeholder="Custom voice name (e.g. Jarvis, Amy)…"
                placeholderTextColor={theme.muted}
              />
              <View style={[styles.rowCenter, { flexWrap: 'wrap', gap: 8 }]}>
                <Pressable
                  style={styles.btnSmall}
                  disabled={voiceBusy}
                  onPress={async () => {
                    try {
                      const f = await nativeCall.pickDocumentFile();
                      if (f) setPickedOnnx(f);
                    } catch (e: any) {
                      setVoiceMsg(String(e?.message || 'Picker error'));
                    }
                  }}
                >
                  <Text style={styles.btnText} numberOfLines={1}>
                    {pickedOnnx ? `✓ ${pickedOnnx.name}` : 'Pick .onnx'}
                  </Text>
                </Pressable>
                <Pressable
                  style={styles.btnSmall}
                  disabled={voiceBusy}
                  onPress={async () => {
                    try {
                      const f = await nativeCall.pickDocumentFile();
                      if (f) setPickedJson(f);
                    } catch (e: any) {
                      setVoiceMsg(String(e?.message || 'Picker error'));
                    }
                  }}
                >
                  <Text style={styles.btnText} numberOfLines={1}>
                    {pickedJson ? `✓ ${pickedJson.name}` : 'Pick .onnx.json'}
                  </Text>
                </Pressable>
                <Pressable
                  style={styles.btnPrimarySmall}
                  disabled={voiceBusy || !pickedOnnx || !pickedJson || !voiceNameInput.trim()}
                  onPress={async () => {
                    if (!pickedOnnx || !pickedJson || !voiceNameInput.trim()) return;
                    setVoiceBusy(true);
                    setVoiceMsg('Uploading voice files to laptop…');
                    try {
                      const devId = await getOrCreateDeviceId();
                      const res = await nativeCall.uploadVoicePair(
                        creds.serverUrl,
                        creds.token,
                        devId,
                        getDeviceName(),
                        voiceNameInput.trim(),
                        pickedOnnx.uri,
                        pickedJson.uri,
                      );
                      setVoicesData(res);
                      setVoiceNameInput('');
                      setPickedOnnx(null);
                      setPickedJson(null);
                      setVoiceMsg('Saved! Tap "Use Custom Voice" to activate.');
                    } catch (e: any) {
                      setVoiceMsg(`Upload failed: ${String(e?.message || 'error').slice(0, 60)}`);
                    } finally {
                      setVoiceBusy(false);
                    }
                  }}
                >
                  <Text style={styles.btnPrimaryText}>{voiceBusy ? '…' : 'Upload'}</Text>
                </Pressable>
              </View>
              {voiceMsg ? <Text style={[styles.muted, { marginTop: 6, color: voiceMsg.startsWith('Saved') ? theme.ok : theme.text }]}>{voiceMsg}</Text> : null}
            </View>

            <View style={styles.card}>
              <Text style={styles.cardTitle}>Remote Camera & Mic</Text>
              <Text style={[styles.muted, { marginTop: 2, marginBottom: 8 }]}>
                On-demand access to your laptop webcam & mic (auto-releases when stopped).
              </Text>
              <View style={[styles.rowCenter, { flexWrap: 'wrap', gap: 8 }]}>
                <Pressable
                  style={styles.btnSmall}
                  onPress={() => fetchWebcamOnce(creds)}
                  disabled={webcamBusy}
                >
                  <Text style={styles.btnText}>{webcamBusy && !webcamLive ? 'Loading…' : 'Snap'}</Text>
                </Pressable>
                <Pressable
                  style={[styles.btnSmall, webcamLive && { borderColor: theme.ok }]}
                  onPress={handleToggleWebcamLive}
                >
                  <Text style={{ color: webcamLive ? theme.ok : theme.text, fontSize: 12 }}>
                    {webcamLive ? '● Stop Cam' : 'Live Cam'}
                  </Text>
                </Pressable>
                <Pressable
                  style={[styles.btnSmall, laptopMicListening && { borderColor: theme.err }]}
                  onPress={handleToggleLaptopMicListen}
                >
                  <Text style={{ color: laptopMicListening ? '#fca5a5' : theme.text, fontSize: 12 }}>
                    {laptopMicListening ? '● Stop Mic' : 'Listen Mic'}
                  </Text>
                </Pressable>
                <Pressable
                  style={[styles.btnSmall, laptopMicSpeaker && { borderColor: theme.ok }]}
                  onPress={() => {
                    const next = !laptopMicSpeaker;
                    setLaptopMicSpeaker(next);
                    nativeCall.setLaptopMicSpeaker(next);
                  }}
                >
                  <Text style={{ color: laptopMicSpeaker ? theme.ok : theme.text, fontSize: 12 }}>
                    {laptopMicSpeaker ? 'Speaker' : 'Earpiece'}
                  </Text>
                </Pressable>
              </View>
              {webcamErr ? <Text style={{ color: theme.err, fontSize: 12, marginTop: 6 }}>{webcamErr}</Text> : null}
              {webcamUri ? (
                <Pressable onPress={() => setExpandedMedia('webcam')}>
                  <Image
                    source={{ uri: webcamUri }}
                    fadeDuration={0}
                    style={{ width: '100%', height: 210, borderRadius: 8, marginTop: 10, backgroundColor: theme.elevated }}
                    resizeMode="contain"
                  />
                  <Text style={[styles.muted, { fontSize: 11, textAlign: 'right', marginTop: 4 }]}>Tap to expand</Text>
                </Pressable>
              ) : null}
            </View>

            <View style={styles.card}>
              <Text style={styles.cardTitle}>Laptop Speaker (Intercom)</Text>
              <Text style={[styles.muted, { marginTop: 2, marginBottom: 8 }]}>
                Speak or type here — plays straight out of your laptop speakers.
              </Text>
              <View style={styles.rowCenter}>
                <TextInput
                  style={[styles.input, { flex: 1, marginRight: 8 }]}
                  value={intercomText}
                  onChangeText={setIntercomText}
                  placeholder="Say something on laptop…"
                  placeholderTextColor={theme.muted}
                  onSubmitEditing={handleIntercomSendText}
                />
                <Pressable
                  style={[styles.btnSmall, intercomRec && { borderColor: theme.err }]}
                  onPress={handleIntercomVoiceToggle}
                  disabled={intercomBusy}
                >
                  <Text style={{ color: intercomRec ? '#fca5a5' : theme.text, fontSize: 12 }}>
                    {intercomRec ? '● Stop Live' : 'Live Mic'}
                  </Text>
                </Pressable>
                <Pressable
                  style={[styles.btnPrimarySmall, { marginLeft: 6 }]}
                  onPress={handleIntercomSendText}
                  disabled={intercomBusy}
                >
                  <Text style={styles.btnPrimaryText}>{intercomBusy ? '…' : 'Speak'}</Text>
                </Pressable>
              </View>
            </View>

            <View style={styles.card}>
              <View style={styles.rowBetween}>
                <Text style={styles.cardTitle}>Call Logs ({callLogs.length})</Text>
                <View style={styles.rowCenter}>
                  <Pressable style={styles.btnSmall} onPress={() => refreshCallLogs(creds)}>
                    <Text style={styles.btnText}>Refresh</Text>
                  </Pressable>
                  {callLogs.length > 0 ? (
                    <Pressable
                      style={[styles.btnSmall, styles.btnDanger, { marginLeft: 8 }]}
                      onPress={() =>
                        Alert.alert('Clear Call Logs', 'Delete all saved call transcripts?', [
                          { text: 'Cancel', style: 'cancel' },
                          {
                            text: 'Clear All',
                            style: 'destructive',
                            onPress: async () => {
                              try {
                                await mobileApi.clearCallLogs(creds);
                                setCallLogs([]);
                              } catch { /* ignore */ }
                            },
                          },
                        ])
                      }
                    >
                      <Text style={{ color: '#fca5a5', fontSize: 12 }}>Clear</Text>
                    </Pressable>
                  ) : null}
                </View>
              </View>
              {callLogs.length === 0 ? (
                <Text style={[styles.muted, { marginTop: 6 }]}>No recorded call logs yet.</Text>
              ) : (
                callLogs.slice(0, 15).map((log) => (
                  <Pressable
                    key={log.id}
                    style={[styles.listItem, styles.rowBetween]}
                    onPress={() => setSelectedCallLog(log)}
                  >
                    <View style={{ flex: 1, paddingRight: 8 }}>
                      <Text style={styles.bodyText} numberOfLines={1}>
                        {log.preview || 'Voice call'}
                      </Text>
                      <Text style={[styles.muted, { fontSize: 11, marginTop: 2 }]}>
                        {log.started_at ? log.started_at.slice(0, 16).replace('T', ' ') : ''} · {formatCallDuration(log.duration_sec || 0)} · {log.msg_count} msgs
                        {log.model ? ` · ${log.model.split(':')[0]}` : ''}
                      </Text>
                    </View>
                    <Text style={styles.muted}>›</Text>
                  </Pressable>
                ))
              )}
            </View>

            <View style={styles.card}>
              <View style={styles.rowBetween}>
                <View>
                  <Text style={styles.cardTitle}>App Updates</Text>
                  <Text style={styles.muted}>
                    Installed: v{APP_VERSION}
                    {updateInfo ? ` · Latest: v${updateInfo.latest_version}` : ''}
                  </Text>
                </View>
                <Pressable
                  style={styles.btnSmall}
                  onPress={() => checkAppUpdate(creds)}
                  disabled={checkingUpdate}
                >
                  <Text style={styles.btnText}>{checkingUpdate ? 'Checking…' : 'Check'}</Text>
                </Pressable>
              </View>
              {updateInfo?.update_available ? (
                <Pressable
                  style={[styles.btnPrimary, { marginTop: 10 }]}
                  onPress={() => Linking.openURL(mobileApi.appUpdateDownloadUrl(creds, deviceId))}
                >
                  <Text style={styles.btnPrimaryText}>
                    Download Update v{updateInfo.latest_version}
                  </Text>
                </Pressable>
              ) : updateInfo ? (
                <Text style={[styles.muted, { marginTop: 6 }]}>You are up to date.</Text>
              ) : null}
            </View>

            <View style={styles.card}>
              <View style={styles.rowBetween}>
                <View style={{ flex: 1 }}>
                  <Text style={styles.cardTitle}>Pairing</Text>
                  <Text style={styles.muted}>Disconnect this phone from your laptop</Text>
                </View>
                <Pressable
                  style={[styles.btnSmall, styles.btnDanger]}
                  onPress={() =>
                    Alert.alert('Unpair Phone', 'Disconnect this phone from your laptop?', [
                      { text: 'Cancel', style: 'cancel' },
                      {
                        text: 'Unpair',
                        style: 'destructive',
                        onPress: async () => {
                          Vibration.cancel();
                          Speech.stop();
                          await clearCreds();
                          setCreds(null);
                        },
                      },
                    ])
                  }
                >
                  <Text style={{ color: '#fca5a5', fontSize: 12 }}>Unpair</Text>
                </Pressable>
              </View>
            </View>
          </ScrollView>
        )}
      </KeyboardAvoidingView>

      <View style={styles.nav}>
        {(['chat', 'laptop'] as Tab[]).map((t) => (
          <Pressable
            key={t}
            style={styles.navBtn}
            onPress={() => {
              setTab(t);
              if (t === 'laptop') {
                refreshOverview(creds);
    mobileApi.voices(creds).then(setVoicesData).catch(() => { /* ignore */ });
                refreshTasks(creds);
                refreshCallLogs(creds);
              }
            }}
          >
            <View style={styles.rowCenter}>
              <Text style={[styles.navText, tab === t && { color: theme.text, fontWeight: '600' }]}>
                {t.charAt(0).toUpperCase() + t.slice(1)}
              </Text>
              {t === 'chat' && pendingAlerts.length > 0 ? <View style={styles.badge} /> : null}
            </View>
          </Pressable>
        ))}
      </View>

      {/* Call Log Transcript Modal */}
      <Modal
        visible={!!selectedCallLog}
        transparent
        animationType="fade"
        onRequestClose={() => setSelectedCallLog(null)}
      >
        <View style={styles.modalBackdrop}>
          <View style={styles.modalSheet}>
            <View style={[styles.rowBetween, { marginBottom: 10 }]}>
              <View style={{ flex: 1, paddingRight: 8 }}>
                <Text style={styles.cardTitle}>Call Transcript</Text>
                {selectedCallLog ? (
                  <Text style={[styles.muted, { fontSize: 11 }]}>
                    {selectedCallLog.started_at?.slice(0, 16).replace('T', ' ')} · {formatCallDuration(selectedCallLog.duration_sec || 0)}
                    {selectedCallLog.model ? ` · ${selectedCallLog.model.split(':')[0]}` : ''}
                  </Text>
                ) : null}
              </View>
              <Pressable style={styles.btnSmall} onPress={() => setSelectedCallLog(null)}>
                <Text style={styles.btnText}>Close</Text>
              </Pressable>
            </View>
            <ScrollView style={{ maxHeight: 360 }} contentContainerStyle={{ gap: 8 }}>
              {(selectedCallLog?.messages || []).map((m, i) => {
                const ts = formatMsgTime(m.created_at);
                return (
                  <Pressable
                    key={`${selectedCallLog?.id}_${i}`}
                    onLongPress={() => handleCopyText(m.text)}
                    style={[styles.msg, m.role === 'user' ? styles.msgUser : styles.msgBot]}
                  >
                    <Text style={m.role === 'user' ? styles.msgUserText : styles.msgBotText}>
                      {m.text}
                    </Text>
                    {ts ? (
                      <Text
                        style={{
                          fontSize: 10,
                          marginTop: 4,
                          color: m.role === 'user' ? '#52525b' : '#71717a',
                          alignSelf: m.role === 'user' ? 'flex-end' : 'flex-start',
                        }}
                      >
                        {ts}
                      </Text>
                    ) : null}
                  </Pressable>
                );
              })}
            </ScrollView>
            {selectedCallLog ? (
              <Pressable
                style={[styles.btnSmall, styles.btnDanger, { marginTop: 12, alignSelf: 'flex-end' }]}
                onPress={() => {
                  const target = selectedCallLog;
                  Alert.alert('Delete Call Log', 'Delete this call transcript?', [
                    { text: 'Cancel', style: 'cancel' },
                    {
                      text: 'Delete',
                      style: 'destructive',
                      onPress: async () => {
                        try {
                          await mobileApi.deleteCallLog(creds, target.id);
                          setCallLogs((prev) => prev.filter((x) => x.id !== target.id));
                          setSelectedCallLog(null);
                        } catch { /* ignore */ }
                      },
                    },
                  ]);
                }}
              >
                <Text style={{ color: '#fca5a5', fontSize: 12 }}>Delete Log</Text>
              </Pressable>
            ) : null}
          </View>
        </View>
      </Modal>

      {/* Model Picker Modal */}
      <Modal
        visible={modelPickerOpen}
        transparent
        animationType="fade"
        onRequestClose={() => setModelPickerOpen(false)}
      >
        <View style={styles.modalBackdrop}>
          <View style={styles.modalSheet}>
            <View style={[styles.rowBetween, { marginBottom: 10 }]}>
              <Text style={styles.cardTitle}>Select Model</Text>
              <Pressable style={styles.btnSmall} onPress={() => setModelPickerOpen(false)}>
                <Text style={styles.btnText}>Close</Text>
              </Pressable>
            </View>
            <ScrollView style={{ maxHeight: 360 }}>
              {modelsList.length === 0 ? (
                <Text style={styles.muted}>Loading models from Ollama…</Text>
              ) : (
                modelsList.map((m) => {
                  const active = m.name === overview?.active_model;
                  return (
                    <Pressable
                      key={m.name}
                      disabled={switchingModel}
                      style={[
                        styles.listItem,
                        styles.rowBetween,
                        active && { backgroundColor: theme.elevated, paddingHorizontal: 10, borderRadius: 8 },
                      ]}
                      onPress={() => handleSelectModel(m.name)}
                    >
                      <View style={{ flex: 1, paddingVertical: 4 }}>
                        <Text style={styles.bodyText}>{m.name}</Text>
                        <Text style={styles.muted}>
                          {m.size_gb > 0 ? `${m.size_gb} GB` : 'local'}
                          {m.size_gb > 0 && m.size_gb <= 5.5 ? ' · fast on GPU' : ''}
                        </Text>
                      </View>
                      {active ? <View style={[styles.dot, { backgroundColor: theme.ok, marginRight: 0 }]} /> : null}
                    </Pressable>
                  );
                })
              )}
            </ScrollView>
          </View>
        </View>
      </Modal>

      {/* Full-Screen Incoming Call Modal */}
      <Modal visible={!!incomingCall} transparent={false} animationType="fade">
        <SafeAreaView style={styles.callModal}>
          <StatusBar style="light" />
          <Text style={styles.muted}>INCOMING CALL FROM LAPTOP</Text>
          <View style={[styles.callOrb, { borderColor: theme.ok, marginVertical: 28 }]}>
            <Text style={{ color: theme.text, fontSize: 18, fontWeight: '700' }}>Unleash</Text>
          </View>
          <Text style={[styles.pairTitle, { textAlign: 'center' }]}>{incomingCall?.title || 'Unleash'}</Text>
          <Text style={[styles.muted, { textAlign: 'center', marginTop: 8, paddingHorizontal: 28 }]}>
            {incomingCall?.body || ''}
          </Text>
          <View style={[styles.rowCenter, { gap: 24, marginTop: 48 }]}>
            <Pressable
              style={[styles.callActionBtn, { backgroundColor: theme.errBg, borderColor: theme.errBorder, borderWidth: 1 }]}
              onPress={handleDeclineCall}
            >
              <Text style={{ color: '#fca5a5', fontSize: 15, fontWeight: '600' }}>Decline</Text>
            </Pressable>
            <Pressable
              style={[styles.callActionBtn, { backgroundColor: theme.ok }]}
              onPress={handleAnswerCall}
            >
              <Text style={{ color: '#052e16', fontSize: 15, fontWeight: '700' }}>Answer</Text>
            </Pressable>
          </View>
        </SafeAreaView>
      </Modal>

      <Modal
        visible={expandedMedia !== null}
        animationType="fade"
        transparent={false}
        supportedOrientations={['portrait', 'landscape', 'landscape-left', 'landscape-right']}
        onRequestClose={() => setExpandedMedia(null)}
      >
        <SafeAreaView style={{ flex: 1, backgroundColor: '#000' }}>
          <View style={[styles.rowBetween, { paddingHorizontal: 14, paddingVertical: 10, borderBottomWidth: 1, borderBottomColor: theme.border }]}>
            <Text style={{ color: '#fff', fontSize: 15, fontWeight: '600' }}>
              {expandedMedia === 'screen' ? 'Laptop Screen' : 'Laptop Camera'}
            </Text>
            <Pressable style={styles.btnSmall} onPress={() => setExpandedMedia(null)}>
              <Text style={styles.btnText}>Close</Text>
            </Pressable>
          </View>
          <View style={{ flex: 1, justifyContent: 'center', alignItems: 'center' }}>
            {(expandedMedia === 'screen' ? screenUri : webcamUri) ? (
              <Image
                source={{ uri: (expandedMedia === 'screen' ? screenUri : webcamUri) as string }}
                fadeDuration={0}
                style={{ width: '100%', height: '100%' }}
                resizeMode="contain"
              />
            ) : (
              <Text style={styles.muted}>No frame available.</Text>
            )}
          </View>
        </SafeAreaView>
      </Modal>
    </SafeAreaView>
  );
}

export default function App() {
  return (
    <SafeAreaProvider>
      <RootApp />
    </SafeAreaProvider>
  );
}

const styles = StyleSheet.create({
  root: { flex: 1, backgroundColor: theme.bg },
  center: { flex: 1, backgroundColor: theme.bg, alignItems: 'center', justifyContent: 'center' },
  pairWrap: { flex: 1, backgroundColor: theme.bg, padding: 24, justifyContent: 'center', gap: 12 },
  pairTitle: { color: theme.text, fontSize: 24, fontWeight: '700' },
  header: {
    flexDirection: 'row',
    alignItems: 'center',
    justifyContent: 'space-between',
    paddingHorizontal: 16,
    paddingVertical: 12,
    borderBottomWidth: 1,
    borderBottomColor: theme.border,
    backgroundColor: theme.surface,
  },
  headerTitle: { color: theme.text, fontSize: 16, fontWeight: '600' },
  dot: { width: 8, height: 8, borderRadius: 4, marginRight: 8 },
  pane: { flex: 1, padding: 14 },
  card: { backgroundColor: theme.surface, borderWidth: 1, borderColor: theme.border, borderRadius: 12, padding: 14, width: '100%' },
  cardTitle: { color: theme.text, fontSize: 14, fontWeight: '600' },
  bodyText: { color: theme.text, fontSize: 13 },
  itemTitle: { color: theme.text, fontSize: 14, fontWeight: '600', marginBottom: 2 },
  muted: { color: theme.muted, fontSize: 12, lineHeight: 18 },
  stat: { color: theme.text, fontSize: 18, fontWeight: '600', marginTop: 2 },
  input: {
    backgroundColor: theme.elevated,
    borderWidth: 1,
    borderColor: theme.border,
    borderRadius: 10,
    paddingHorizontal: 12,
    paddingVertical: 10,
    color: theme.text,
    fontSize: 14,
  },
  chatRow: { flexDirection: 'row', alignItems: 'center', gap: 8, paddingTop: 8 },
  msg: { maxWidth: '86%', borderRadius: 12, paddingHorizontal: 12, paddingVertical: 9 },
  msgUser: { alignSelf: 'flex-end', backgroundColor: theme.text },
  msgBot: { alignSelf: 'flex-start', backgroundColor: theme.surface, borderWidth: 1, borderColor: theme.border },
  msgUserText: { color: theme.bg, fontSize: 14 },
  msgBotText: { color: theme.text, fontSize: 14 },
  btnPrimary: { backgroundColor: theme.text, paddingHorizontal: 16, paddingVertical: 11, borderRadius: 10, alignItems: 'center' },
  btnPrimarySmall: { backgroundColor: theme.text, paddingHorizontal: 12, paddingVertical: 6, borderRadius: 8 },
  btnPrimaryText: { color: theme.bg, fontSize: 13, fontWeight: '600' },
  btnSmall: { backgroundColor: theme.elevated, borderWidth: 1, borderColor: theme.border, paddingHorizontal: 11, paddingVertical: 6, borderRadius: 8 },
  btnDanger: { backgroundColor: theme.errBg, borderColor: theme.errBorder },
  btnText: { color: theme.text, fontSize: 13 },
  callOrb: {
    width: 144,
    height: 144,
    borderRadius: 72,
    backgroundColor: theme.surface,
    borderWidth: 2,
    borderColor: theme.border,
    alignItems: 'center',
    justifyContent: 'center',
  },
  callControlsRow: {
    flexDirection: 'row',
    justifyContent: 'space-between',
    gap: 10,
  },
  callCtrlBtn: {
    flex: 1,
    alignItems: 'center',
    paddingVertical: 12,
    borderRadius: 12,
    backgroundColor: theme.surface,
    borderWidth: 1,
    borderColor: theme.border,
  },
  callCtrlActive: {
    backgroundColor: theme.elevated,
    borderColor: theme.text,
  },
  hangupBtn: {
    minWidth: 168,
    alignItems: 'center',
    paddingVertical: 14,
    paddingHorizontal: 28,
    borderRadius: 30,
    backgroundColor: '#dc2626',
  },
  answerBtn: {
    minWidth: 168,
    alignItems: 'center',
    paddingVertical: 14,
    paddingHorizontal: 28,
    borderRadius: 30,
    backgroundColor: theme.ok,
  },
  callModal: {
    flex: 1,
    backgroundColor: theme.bg,
    alignItems: 'center',
    justifyContent: 'center',
    padding: 24,
  },
  callActionBtn: {
    minWidth: 124,
    paddingVertical: 14,
    paddingHorizontal: 22,
    borderRadius: 28,
    alignItems: 'center',
  },
  qrOverlay: {
    position: 'absolute',
    bottom: 48,
    left: 24,
    right: 24,
    alignItems: 'center',
    backgroundColor: 'rgba(13,13,16,0.82)',
    padding: 16,
    borderRadius: 14,
  },
  modalBackdrop: {
    flex: 1,
    backgroundColor: 'rgba(0,0,0,0.6)',
    justifyContent: 'center',
    padding: 20,
  },
  modalSheet: {
    backgroundColor: theme.surface,
    borderWidth: 1,
    borderColor: theme.border,
    borderRadius: 14,
    padding: 16,
  },
  listItem: { marginTop: 10, paddingTop: 10, borderTopWidth: 1, borderTopColor: theme.border },
  rowCenter: { flexDirection: 'row', alignItems: 'center' },
  rowBetween: { flexDirection: 'row', alignItems: 'center', justifyContent: 'space-between' },
  nav: {
    flexDirection: 'row',
    borderTopWidth: 1,
    borderTopColor: theme.border,
    backgroundColor: theme.surface,
  },
  navBtn: { flex: 1, alignItems: 'center', paddingVertical: 13 },
  navText: { color: theme.muted, fontSize: 13 },
  badge: { width: 6, height: 6, borderRadius: 3, backgroundColor: theme.warn, marginLeft: 5 },
});
