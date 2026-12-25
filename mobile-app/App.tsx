import React, { useEffect, useState } from 'react';
import {
  ActivityIndicator,
  Alert,
  FlatList,
  Image,
  KeyboardAvoidingView,
  Platform,
  Pressable,
  ScrollView,
  StyleSheet,
  Text,
  TextInput,
  View,
} from 'react-native';
import { StatusBar } from 'expo-status-bar';
import * as Speech from 'expo-speech';
import * as Updates from 'expo-updates';
import { SafeAreaProvider, SafeAreaView } from 'react-native-safe-area-context';
import {
  clearCreds,
  LabResponse,
  loadCreds,
  mobileApi,
  MobileCreds,
  OverviewResponse,
  saveCreds,
  TaskItem,
} from './src/api';
import { theme } from './src/theme';

type Tab = 'chat' | 'call' | 'lab' | 'laptop';

interface ChatMsg {
  id: string;
  role: 'user' | 'bot';
  text: string;
}

function RootApp() {
  const [booting, setBooting] = useState(true);
  const [creds, setCreds] = useState<MobileCreds | null>(null);
  const [urlInput, setUrlInput] = useState('http://');
  const [tokenInput, setTokenInput] = useState('');
  const [pairErr, setPairErr] = useState('');
  const [tab, setTab] = useState<Tab>('chat');

  const [overview, setOverview] = useState<OverviewResponse | null>(null);
  const [messages, setMessages] = useState<ChatMsg[]>([]);
  const [chatText, setChatText] = useState('');
  const [sending, setSending] = useState(false);

  const [callInput, setCallInput] = useState('');
  const [callReply, setCallReply] = useState('Ready to talk with your local PC.');
  const [callMuted, setCallMuted] = useState(false);
  const [callBusy, setCallBusy] = useState(false);

  const [lab, setLab] = useState<LabResponse>({ status: 'ok', proposals: [], sim_runs: [], patches: [] });
  const [tasks, setTasks] = useState<TaskItem[]>([]);
  const [openAppName, setOpenAppName] = useState('');
  const [screenUri, setScreenUri] = useState<string | null>(null);

  useEffect(() => {
    (async () => {
      // Check Expo OTA updates quietly on startup in production APK builds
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
      const saved = await loadCreds();
      if (saved) {
        setCreds(saved);
      }
      setBooting(false);
    })();
  }, []);

  const refreshOverview = async (c: MobileCreds) => {
    try {
      const ov = await mobileApi.overview(c);
      setOverview(ov);
    } catch (e: any) {
      if (e?.message === 'UNAUTHORIZED') {
        await clearCreds();
        setCreds(null);
        setPairErr('Pairing token expired or rotated. Pair again.');
      }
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

  useEffect(() => {
    if (!creds) return;
    refreshOverview(creds);
    refreshLab(creds);
    const id = setInterval(() => refreshOverview(creds), 20000);
    return () => clearInterval(id);
  }, [creds]);

  const handlePair = async () => {
    setPairErr('');
    const candidate: MobileCreds = { serverUrl: urlInput.trim(), token: tokenInput.trim() };
    if (!candidate.serverUrl.startsWith('http') || !candidate.token) {
      setPairErr('Enter your laptop URL (http://...) and pairing token.');
      return;
    }
    try {
      const ov = await mobileApi.overview(candidate);
      await saveCreds(candidate);
      setCreds(candidate);
      setOverview(ov);
    } catch (e: any) {
      setPairErr(e?.message === 'UNAUTHORIZED' ? 'Invalid pairing token.' : 'Could not reach your laptop.');
    }
  };

  const handleSendChat = async () => {
    if (!creds || !chatText.trim() || sending) return;
    const text = chatText.trim();
    setChatText('');
    setMessages((prev) => [...prev, { id: String(Date.now()), role: 'user', text }]);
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

  const handleCallTurn = async () => {
    if (!creds || !callInput.trim() || callBusy) return;
    const text = callInput.trim();
    setCallInput('');
    setCallBusy(true);
    try {
      const res = await mobileApi.voiceTurn(creds, text);
      const reply = res.reply || 'Done.';
      setCallReply(reply);
      if (!callMuted) {
        Speech.stop();
        Speech.speak(reply, { language: 'en-US', rate: 1.02 });
      }
    } catch {
      setCallReply('Could not reach your laptop.');
    } finally {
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
          Connect over your private Tailscale network (or local Wi-Fi). Open /api/mobile/pair-info on your PC to copy the token.
        </Text>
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
        <Pressable style={styles.btnPrimary} onPress={handlePair}>
          <Text style={styles.btnPrimaryText}>Connect to Laptop</Text>
        </Pressable>
        {pairErr ? <Text style={[styles.muted, { color: theme.err }]}>{pairErr}</Text> : null}
      </SafeAreaView>
    );
  }

  const pendingCount = overview?.pending_suggestions ?? lab.proposals.length;

  return (
    <SafeAreaView style={styles.root}>
      <StatusBar style="light" />
      <View style={styles.header}>
        <View style={styles.rowCenter}>
          <View style={[styles.dot, { backgroundColor: overview ? theme.ok : theme.err }]} />
          <Text style={styles.headerTitle}>Unleash</Text>
        </View>
        <View style={styles.rowCenter}>
          <Text style={styles.muted}>{(overview?.active_model || '').split(':')[0]}</Text>
          <Pressable
            style={[styles.btnSmall, { marginLeft: 10 }]}
            onPress={async () => {
              Speech.stop();
              await clearCreds();
              setCreds(null);
            }}
          >
            <Text style={styles.btnText}>Unpair</Text>
          </Pressable>
        </View>
      </View>

      <KeyboardAvoidingView
        style={{ flex: 1 }}
        behavior={Platform.OS === 'ios' ? 'padding' : undefined}
      >
        {tab === 'chat' && (
          <View style={styles.pane}>
            <FlatList
              data={messages}
              keyExtractor={(m) => m.id}
              contentContainerStyle={{ gap: 8, paddingBottom: 12 }}
              ListEmptyComponent={<Text style={styles.muted}>Send a command or question to your PC.</Text>}
              renderItem={({ item }) => (
                <View style={[styles.msg, item.role === 'user' ? styles.msgUser : styles.msgBot]}>
                  <Text style={item.role === 'user' ? styles.msgUserText : styles.msgBotText}>
                    {item.text}
                  </Text>
                </View>
              )}
            />
            <View style={styles.chatRow}>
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
          <View style={[styles.pane, { alignItems: 'center', justifyContent: 'center', gap: 14 }]}>
            <View style={[styles.callOrb, callBusy && { borderColor: theme.ok }]}>
              <Text style={{ color: theme.text, fontWeight: '600' }}>
                {callBusy ? 'Thinking…' : 'Unleash'}
              </Text>
            </View>
            <View style={styles.card}>
              <Text style={styles.bodyText}>{callReply}</Text>
            </View>
            <View style={[styles.chatRow, { width: '100%' }]}>
              <TextInput
                style={[styles.input, { flex: 1 }]}
                value={callInput}
                onChangeText={setCallInput}
                placeholder="Speak via keyboard mic…"
                placeholderTextColor={theme.muted}
                onSubmitEditing={handleCallTurn}
              />
              <Pressable style={styles.btnPrimary} onPress={handleCallTurn}>
                <Text style={styles.btnPrimaryText}>Talk</Text>
              </Pressable>
            </View>
            <View style={styles.rowCenter}>
              <Pressable
                style={styles.btnSmall}
                onPress={() => {
                  const next = !callMuted;
                  setCallMuted(next);
                  if (next) Speech.stop();
                }}
              >
                <Text style={styles.btnText}>{callMuted ? 'Unmute Voice' : 'Mute Voice'}</Text>
              </Pressable>
              <Pressable
                style={[styles.btnSmall, styles.btnDanger, { marginLeft: 10 }]}
                onPress={() => Speech.stop()}
              >
                <Text style={{ color: '#fca5a5', fontSize: 13 }}>Stop Speaking</Text>
              </Pressable>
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
            </View>

            <View style={styles.card}>
              <Text style={styles.cardTitle}>Quick Controls</Text>
              <View style={[styles.rowBetween, { marginTop: 10, gap: 8 }]}>
                {(['volume_down', 'volume_mute', 'volume_up'] as const).map((act) => (
                  <Pressable
                    key={act}
                    style={[styles.btnSmall, { flex: 1, alignItems: 'center' }]}
                    onPress={() => mobileApi.quickAction(creds, act)}
                  >
                    <Text style={styles.btnText}>
                      {act === 'volume_down' ? 'Vol −' : act === 'volume_up' ? 'Vol +' : 'Mute'}
                    </Text>
                  </Pressable>
                ))}
              </View>
              <View style={[styles.chatRow, { marginTop: 10 }]}>
                <TextInput
                  style={[styles.input, { flex: 1 }]}
                  value={openAppName}
                  onChangeText={setOpenAppName}
                  placeholder="Open app name…"
                  placeholderTextColor={theme.muted}
                />
                <Pressable
                  style={styles.btnSmall}
                  onPress={async () => {
                    if (!openAppName.trim()) return;
                    await mobileApi.quickAction(creds, 'open_app', openAppName.trim());
                    setOpenAppName('');
                  }}
                >
                  <Text style={styles.btnText}>Open</Text>
                </Pressable>
              </View>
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
                <Pressable style={styles.btnSmall} onPress={() => setScreenUri(mobileApi.screenUrl(creds))}>
                  <Text style={styles.btnText}>Capture</Text>
                </Pressable>
              </View>
              {screenUri ? (
                <Image
                  source={{ uri: screenUri }}
                  style={{ width: '100%', height: 210, borderRadius: 8, marginTop: 10, backgroundColor: theme.elevated }}
                  resizeMode="contain"
                />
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
          </ScrollView>
        )}
      </KeyboardAvoidingView>

      <View style={styles.nav}>
        {(['chat', 'call', 'lab', 'laptop'] as Tab[]).map((t) => (
          <Pressable
            key={t}
            style={styles.navBtn}
            onPress={() => {
              setTab(t);
              if (t === 'lab') refreshLab(creds);
              if (t === 'laptop') {
                refreshOverview(creds);
                refreshTasks(creds);
              }
            }}
          >
            <View style={styles.rowCenter}>
              <Text style={[styles.navText, tab === t && { color: theme.text, fontWeight: '600' }]}>
                {t.charAt(0).toUpperCase() + t.slice(1)}
              </Text>
              {t === 'lab' && pendingCount > 0 ? <View style={styles.badge} /> : null}
            </View>
          </Pressable>
        ))}
      </View>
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
