// Extracted from frontend/index.html
// Jarvis Voice & Speech Engine UI Handlers
let jarvisWakeRecognizer = null;
let isWakeWordListening = false;
let jarvisWakeWords = ['hey jarvis', 'jarvis', 'hi jarvis', 'hello jarvis', 'ok jarvis', 'okay jarvis', 'he jarvis', 'friday', 'hey friday'];
let jarvisWakeSound = true;
let jarvisAutoSubmit = true;
let jarvisSpeakReplies = false;
let isProcessingCommand = false;

function playJarvisWakeChime() {
    try {
        const AudioContext = window.AudioContext || window.webkitAudioContext;
        if (!AudioContext) return;
        const ctx = new AudioContext();
        const now = ctx.currentTime;
        const osc = ctx.createOscillator();
        const gain = ctx.createGain();
        osc.type = 'sine';
        osc.frequency.setValueAtTime(587.33, now); // D5
        osc.frequency.exponentialRampToValueAtTime(880.00, now + 0.12); // A5
        gain.gain.setValueAtTime(0.12, now);
        gain.gain.exponentialRampToValueAtTime(0.001, now + 0.28);
        osc.connect(gain);
        gain.connect(ctx.destination);
        osc.start(now);
        osc.stop(now + 0.28);
    } catch(e) {}
}

async function loadHudStartupSetting() {
    const toggle = document.getElementById('chatHudStartupToggle');
    const popToggle = document.getElementById('popoverHudStartupToggle');
    try {
        const res = await fetch('/api/daemon/hud/startup');
        if (res.ok) {
            const data = await res.json();
            if (toggle) toggle.checked = !!data.enabled;
            if (popToggle) popToggle.checked = !!data.enabled;
        }
    } catch (e) {
        console.warn('HUD startup status check failed:', e);
    }
}

async function toggleHudStartupSetting(enabled) {
    const toggle = document.getElementById('chatHudStartupToggle');
    const popToggle = document.getElementById('popoverHudStartupToggle');
    const desc = document.getElementById('hudStartupStatusDesc');
    if (toggle) toggle.disabled = true;
    if (popToggle) popToggle.disabled = true;
    try {
        const res = await fetch('/api/daemon/hud/startup', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ enabled: !!enabled })
        });
        const data = await res.json();
        if (data.status === 'success') {
            if (toggle) toggle.checked = !!data.enabled;
            if (popToggle) popToggle.checked = !!data.enabled;
            if (desc) {
                desc.textContent = data.enabled
                    ? 'Armed at Windows Startup — press Ctrl+Shift+Space anytime to show/hide'
                    : 'Arms the global hotkey in silent standby on login (0 px & Mic OFF until summoned)';
            }
        } else {
            if (toggle) toggle.checked = !enabled;
            if (popToggle) popToggle.checked = !enabled;
            alert('Notice: ' + (data.error || 'Failed to update Windows Startup setting.'));
        }
    } catch (e) {
        if (toggle) toggle.checked = !enabled;
        if (popToggle) popToggle.checked = !enabled;
        console.warn('HUD startup toggle error:', e);
    } finally {
        if (toggle) toggle.disabled = false;
        if (popToggle) popToggle.disabled = false;
    }
}

async function initJarvisVoiceUI() {
    try {
        const res = await fetch('/api/voice/config');
        if (res.ok) {
            const data = await res.json();
            const cfg = data.config || {};
            updateJarvisVoiceUI(cfg.mode || 'work');
            const defaultWords = ['hey unleash', 'unleash'];
            const configured = (Array.isArray(cfg.wake_words) && cfg.wake_words.length > 0) ? cfg.wake_words : defaultWords;
            jarvisWakeWords = Array.from(new Set(configured));
            jarvisWakeSound = cfg.wake_sound !== false;
            jarvisAutoSubmit = cfg.auto_submit_speech !== false;
            jarvisSpeakReplies = window.jarvisSpeakReplies = cfg.auto_speak_replies !== false;
            
            // Populate settings modal inputs
            const wakeToggle = document.getElementById('chatWakeWordToggle');
            const wordsInput = document.getElementById('chatWakeWordsInput');
            const soundToggle = document.getElementById('chatWakeSoundToggle');
            const autoSubmitToggle = document.getElementById('chatAutoSubmitSpeechToggle');
            const speakToggle = document.getElementById('chatSpeakRepliesToggle');
            
            if (wakeToggle) wakeToggle.checked = !!cfg.wake_word_enabled;
            if (wordsInput) wordsInput.value = jarvisWakeWords.join(', ');
            if (soundToggle) soundToggle.checked = jarvisWakeSound;
            if (autoSubmitToggle) autoSubmitToggle.checked = jarvisAutoSubmit;
            
            // Discover any local custom models or extra Windows SAPI voices
            await loadAvailableVoices();

            const internetVoiceSelect = document.getElementById('chatDefaultInternetVoiceSelect');
            const fallbackVoiceSelect = document.getElementById('chatDefaultFallbackVoiceSelect');
            const sttModelSelect = document.getElementById('chatSttModelSelect');
            if (internetVoiceSelect && cfg.default_internet_voice) {
                internetVoiceSelect.value = cfg.default_internet_voice;
            }
            if (fallbackVoiceSelect && cfg.default_fallback_voice) {
                fallbackVoiceSelect.value = cfg.default_fallback_voice;
            }
            window._jarvisSttKeysConfigured = (data.stt_status && data.stt_status.keys_configured) || {};
            if (sttModelSelect) {
                sttModelSelect.value = cfg.stt_model || 'auto';
            }
            renderSttSettingsUI();
            
            // Initialize Chat Speech Toggle independently from localStorage
            initChatSpeechToggle();
            loadHudStartupSetting();
            
            if (cfg.wake_word_enabled) {
                startWakeWordListening();
            } else {
                updateWakeWordBadge(false);
            }
        }
    } catch(e) {
        console.warn('Voice config fetch failed:', e);
    }
}

function updateChatSpeechUI(enabled) {
    const btn = document.getElementById('btnToggleChatSpeech');
    const icon = document.getElementById('chatSpeechIcon');
    const txt = document.getElementById('chatSpeechText');
    const speakToggle = document.getElementById('chatSpeakRepliesToggle');

    if (speakToggle) speakToggle.checked = enabled;

    if (btn && icon && txt) {
        if (enabled) {
            icon.textContent = '';
            icon.style.background = '#10b981';
            txt.textContent = 'Chat Speech: ON';
            btn.style.color = 'var(--text-primary)';
            btn.style.borderColor = 'rgba(16, 185, 129, 0.35)';
            btn.style.background = 'rgba(16, 185, 129, 0.1)';
            btn.title = 'Chat Speech is ON: Typed chat replies are spoken aloud.';
        } else {
            icon.textContent = '';
            icon.style.background = 'var(--text-muted)';
            txt.textContent = 'Chat Speech: OFF';
            btn.style.color = 'var(--text-secondary)';
            btn.style.borderColor = 'var(--border-subtle)';
            btn.style.background = 'var(--bg-surface-elevated)';
            btn.title = 'Chat Speech is OFF: Typed chat responses are silent text only.';
        }
    }
}

function initChatSpeechToggle() {
    let saved = null;
    try {
        saved = localStorage.getItem('jarvis_chat_speech_enabled');
    } catch(e) {}
    // Default to false so typing is completely silent unless user explicitly turns it on
    const isEnabled = saved === 'true';
    window.jarvisChatSpeechEnabled = isEnabled;
    window.jarvisSpeakReplies = isEnabled;
    updateChatSpeechUI(isEnabled);
}

window.toggleChatSpeech = function(forcedState) {
    const currentState = Boolean(window.jarvisChatSpeechEnabled);
    const newState = (typeof forcedState === 'boolean') ? forcedState : !currentState;
    window.jarvisChatSpeechEnabled = newState;
    window.jarvisSpeakReplies = newState;
    try {
        localStorage.setItem('jarvis_chat_speech_enabled', newState ? 'true' : 'false');
    } catch(e) {}
    updateChatSpeechUI(newState);
};

function updateWakeWordBadge(active, customText = '') {
    const badge = document.getElementById('jarvisWakeWordBadge');
    const txt = document.getElementById('jarvisWakeWordText');
    if (badge) {
        badge.style.display = 'inline-flex';
        if (active) {
            badge.style.background = 'rgba(16, 185, 129, 0.12)';
            badge.style.borderColor = 'rgba(16, 185, 129, 0.3)';
            badge.style.color = '#10b981';
            const first = jarvisWakeWords[0] || 'Hey Jarvis';
            if (txt) txt.textContent = customText || `Wake: "${first}" (Listening)`;
        } else {
            badge.style.background = 'rgba(239, 68, 68, 0.12)';
            badge.style.borderColor = 'rgba(239, 68, 68, 0.3)';
            badge.style.color = '#f87171';
            if (txt) txt.textContent = customText || 'Mic Off - Click to Listen';
        }
    }
}

async function onWakeWordBadgeClick() {
    if (isWakeWordListening || window._nativeHostMicActive) {
        // User explicitly clicked to turn OFF the microphone
        window._nativeHostMicActive = false;
        stopWakeWordListening();
        updateWakeWordBadge(false, 'Mic Off - Click to Listen');
        try {
            await fetch('/api/voice/toggle_mic', {
                method: 'POST',
                headers: {'Content-Type': 'application/json'},
                body: JSON.stringify({ active: false })
            });
        } catch(e) {
            console.warn('Failed to sync mic off to backend:', e);
        }
    } else {
        // User clicked to turn ON the microphone
        try {
            const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
            stream.getTracks().forEach(t => t.stop());
            startWakeWordListening();
            window.isWakeWordListening = isWakeWordListening;
            await fetch('/api/voice/toggle_mic', {
                method: 'POST',
                headers: {'Content-Type': 'application/json'},
                body: JSON.stringify({ active: true })
            });
            updateWakeWordBadge(true);
        } catch(e) {
            console.warn('Microphone permission blocked in browser:', e);
            try {
                await fetch('/api/voice/toggle_mic', {
                    method: 'POST',
                    headers: {'Content-Type': 'application/json'},
                    body: JSON.stringify({ active: true })
                });
                window._nativeHostMicActive = true;
                updateWakeWordBadge(true, 'Native Host Mic Online (Browser WebSpeech Blocked)');
            } catch(err) {
                window._nativeHostMicActive = false;
                updateWakeWordBadge(false, 'Mic Blocked in Browser (Click Lock in URL bar to Allow)');
            }
        }
    }
}

window.testVoiceAudio = async function(selectId, isFallback = false) {
    const el = document.getElementById(selectId);
    const voiceVal = el ? el.value : (isFallback ? 'default' : 'en-US-GuyNeural');
    
    // Find caller button if triggered from click
    const btn = window.event ? (window.event.currentTarget || window.event.target) : null;
    const origHtml = btn ? btn.innerHTML : '';
    if (btn) {
        btn.disabled = true;
        btn.innerHTML = '<span>⏳</span><span>Testing...</span>';
    }

    const payload = isFallback ? 
        { voice: 'none', fallback_voice: voiceVal, text: 'Local Windows speech system calibrated and operational.', play_on_host: true } :
        { voice: voiceVal, fallback_voice: 'default', text: 'Neural vocal transmission online, ready for your directive.', play_on_host: true };

    try {
        const res = await fetch('/api/voice/test_voice', {
            method: 'POST',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify(payload)
        });
        const data = await res.json();
        if (data && data.status === 'success') {
            if (btn) btn.innerHTML = '<span></span><span>Playing</span>';
        } else {
            console.warn('Voice test response:', data);
            if (btn) btn.innerHTML = '<span></span><span>Error</span>';
        }
    } catch(e) {
        console.warn('Voice test failed:', e);
        if (btn) btn.innerHTML = '<span></span><span>Failed</span>';
    } finally {
        if (btn) {
            setTimeout(() => {
                btn.disabled = false;
                btn.innerHTML = origHtml;
            }, 1800);
        }
    }
};

function _getSelectedSttProvider() {
    const val = document.getElementById('chatSttModelSelect')?.value || 'auto';
    if (!val.startsWith('cloud:')) return null;
    return val.split(':')[1] || null;
}

function renderSttSettingsUI() {
    const provider = _getSelectedSttProvider();
    const keyBox = document.getElementById('chatSttApiKeyContainer');
    const provLabel = document.getElementById('chatSttProviderLabel');
    const badge = document.getElementById('chatSttKeyStatusBadge');
    const keys = window._jarvisSttKeysConfigured || {};

    if (!provider) {
        if (keyBox) keyBox.style.display = 'none';
        if (badge) {
            badge.textContent = 'Offline Silero + Whisper';
            badge.style.color = '#10b981';
        }
        return;
    }

    if (keyBox) keyBox.style.display = 'block';
    if (provLabel) provLabel.textContent = provider.toUpperCase();
    const hasKey = !!keys[provider];
    if (badge) {
        badge.textContent = hasKey ? `${provider.toUpperCase()} Key Saved (Encrypted)` : `${provider.toUpperCase()} Key Needed (Falls Back to Local)`;
        badge.style.color = hasKey ? '#38bdf8' : '#f59e0b';
    }
}

async function handleSttModelChange() {
    renderSttSettingsUI();
    await saveVoiceSettings();
}

async function saveSttApiKeyFromSettings() {
    const provider = _getSelectedSttProvider();
    const input = document.getElementById('chatSttApiKeyInput');
    const rawKey = input ? input.value.trim() : '';
    if (!provider || !rawKey) return;
    try {
        const res = await fetch('/api/voice/config', {
            method: 'POST',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({
                stt_model: document.getElementById('chatSttModelSelect')?.value || 'auto',
                stt_api_provider: provider,
                stt_api_key: rawKey
            })
        });
        if (res.ok) {
            const data = await res.json();
            window._jarvisSttKeysConfigured = (data.stt_status && data.stt_status.keys_configured) || {};
            if (input) input.value = '';
            renderSttSettingsUI();
        }
    } catch(e) {
        console.warn('Failed saving encrypted STT API key:', e);
    }
}

async function clearSttApiKeyFromSettings() {
    const provider = _getSelectedSttProvider();
    if (!provider) return;
    try {
        const res = await fetch('/api/voice/config', {
            method: 'POST',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({
                stt_api_provider: provider,
                clear_stt_api_key: true
            })
        });
        if (res.ok) {
            const data = await res.json();
            window._jarvisSttKeysConfigured = (data.stt_status && data.stt_status.keys_configured) || {};
            renderSttSettingsUI();
        }
    } catch(e) {
        console.warn('Failed clearing STT API key:', e);
    }
}

async function saveVoiceSettings() {
    const wakeToggle = document.getElementById('chatWakeWordToggle');
    const wordsInput = document.getElementById('chatWakeWordsInput');
    const soundToggle = document.getElementById('chatWakeSoundToggle');
    const autoSubmitToggle = document.getElementById('chatAutoSubmitSpeechToggle');
    const speakToggle = document.getElementById('chatSpeakRepliesToggle');
    const internetVoiceSelect = document.getElementById('chatDefaultInternetVoiceSelect');
    const fallbackVoiceSelect = document.getElementById('chatDefaultFallbackVoiceSelect');
    const sttModelSelect = document.getElementById('chatSttModelSelect');

    if (wordsInput) {
        jarvisWakeWords = wordsInput.value.split(',').map(s => s.trim().toLowerCase()).filter(Boolean);
        if (jarvisWakeWords.length === 0) jarvisWakeWords = ['hey jarvis', 'jarvis'];
    }
    if (soundToggle) jarvisWakeSound = soundToggle.checked;
    if (autoSubmitToggle) jarvisAutoSubmit = autoSubmitToggle.checked;
    if (speakToggle) {
        jarvisSpeakReplies = window.jarvisSpeakReplies = speakToggle.checked;
        window.jarvisChatSpeechEnabled = speakToggle.checked;
        try { localStorage.setItem('jarvis_chat_speech_enabled', speakToggle.checked ? 'true' : 'false'); } catch(e) {}
        updateChatSpeechUI(speakToggle.checked);
    }

    const enabled = wakeToggle ? wakeToggle.checked : false;

    const payload = {
        wake_word_enabled: enabled,
        wake_words: jarvisWakeWords,
        wake_sound: jarvisWakeSound,
        auto_submit_speech: jarvisAutoSubmit,
        auto_speak_replies: jarvisSpeakReplies,
        default_internet_voice: internetVoiceSelect ? internetVoiceSelect.value : 'en-US-GuyNeural',
        default_fallback_voice: fallbackVoiceSelect ? fallbackVoiceSelect.value : 'default',
        stt_model: sttModelSelect ? sttModelSelect.value : 'auto'
    };

    try {
        const res = await fetch('/api/voice/config', {
            method: 'POST',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify(payload)
        });
        if (res.ok) {
            const data = await res.json();
            if (data.stt_status && data.stt_status.keys_configured) {
                window._jarvisSttKeysConfigured = data.stt_status.keys_configured;
                renderSttSettingsUI();
            }
        }
        updateWakeWordBadge(enabled);
    } catch(e) {
        console.warn('Failed saving voice config:', e);
    }
}

function saveWakeWordsFromInput() {
    saveVoiceSettings();
}

async function toggleWakeWordListening(enable) {
    await saveVoiceSettings();
    if (enable) {
        startWakeWordListening();
    } else {
        stopWakeWordListening();
    }
}

let jarvisAwaitingFollowUp = false;
let jarvisFollowUpTimer = null;
let jarvisSilenceTimer = null;

function _cancelFollowUpListening() {
    jarvisAwaitingFollowUp = false;
    if (jarvisFollowUpTimer) { clearTimeout(jarvisFollowUpTimer); jarvisFollowUpTimer = null; }
    if (jarvisSilenceTimer) { clearTimeout(jarvisSilenceTimer); jarvisSilenceTimer = null; }
    const inputArea = document.getElementById('chatInputMessage');
    if (inputArea && inputArea.placeholder && inputArea.placeholder.includes('listening... speak your command now')) {
        inputArea.placeholder = 'Type an instruction, question, or command...';
    }
    const micBtn = document.getElementById('btnJarvisMic');
    if (micBtn) micBtn.style.color = 'var(--text-secondary)';
    updateWakeWordBadge(isWakeWordListening);
}

window.activateJarvisConversationalWindow = function(durationMs = 20000) {
    if (!isWakeWordListening) {
        startWakeWordListening();
    }
    jarvisAwaitingFollowUp = true;
    updateWakeWordBadge(true, 'Voice Attentive (Hands-free)');
    const inputArea = document.getElementById('chatInputMessage');
    if (inputArea) {
        inputArea.placeholder = 'Listening... (speak hands-free)';
    }
    const micBtn = document.getElementById('btnJarvisMic');
    if (micBtn) micBtn.style.color = '#10b981';

    clearTimeout(jarvisFollowUpTimer);
    jarvisFollowUpTimer = setTimeout(() => {
        _cancelFollowUpListening();
    }, durationMs);
};

window.dismissJarvisConversation = function() {
    _cancelFollowUpListening();
};

function isJarvisExecutiveQuery(text) {
    if (!text) return false;
    const t = text.toLowerCase().trim();
    return (
        // Weather & Atmospheric Conditions
        /\b(?:what(?:['\s]?s|\s+is)?\s+(?:the\s+)?weather|how(?:['\s]?s|\s+is)\s+(?:the\s+)?weather|weather(?:\s+forecast|\s+report)?|temperature\s+outside|is\s+it\s+(?:raining|cold|hot|sunny|snowing)|current\s+weather)\b/i.test(t) ||
        // Battery / System / Hardware / Fans / Thermals
        /\b(?:battery|power|charge|thermals?|fans?|friends?|temperature|cpu|ram|memory|gpu|hardware\s+specs?|system\s+specs?|how\s+much\s+(?:ram|memory))\b/i.test(t) ||
        // Auditory check / presence
        /\b(?:are\s+you\s+listening|can\s+you\s+hear\s+me|do\s+you\s+hear\s+me|you\s+listening|listening|are\s+you\s+there|you\s+there)\b/i.test(t) ||
        // Activity check ("what are you doing", "are you running something")
        /\b(?:what\s+are\s+you\s+doing|what\s+are\s+you\s+working\s+on|are\s+you\s+running\s+something|are\s+you\s+busy|what\s+is\s+running)\b/i.test(t) ||
        // Time / Date
        /\b(?:what(?:['\s]?s|\s+is)?\s+(?:the\s+)?(?:time|date)|what\s+time\s+is\s+it|what\s+day\s+is\s+it|current\s+(?:time|date))\b/i.test(t) ||
        // Volume / Mute
        /\b(?:mute|unmute|volume\s+(?:up|down)|turn\s+(?:up|down)\s+(?:the\s+)?volume)\b/i.test(t) ||
        // Greetings & Check-ins
        /\b(?:what(?:['\s]?s|\s+is)?\s*up|whatsup|whatsapp|wassup|how\s+are\s+you|hello|hi|hey)\b/i.test(t)
    );
}

window.showJarvisExecutiveHUD = function(title, message, durationMs = 7000) {
    let hud = document.getElementById('jarvisExecutiveHUD');
    if (!hud) {
        hud = document.createElement('div');
        hud.id = 'jarvisExecutiveHUD';
        hud.style.cssText = `
            position: fixed;
            top: 24px;
            right: 24px;
            z-index: 99999;
            background: rgba(15, 23, 42, 0.95);
            backdrop-filter: blur(14px);
            border: 1px solid rgba(56, 189, 248, 0.45);
            box-shadow: 0 10px 30px -5px rgba(0, 0, 0, 0.6), 0 0 20px rgba(56, 189, 248, 0.25);
            border-radius: 12px;
            padding: 14px 18px;
            max-width: 440px;
            font-family: inherit;
            color: #f8fafc;
            display: flex;
            align-items: flex-start;
            gap: 12px;
            transition: all 0.3s cubic-bezier(0.16, 1, 0.3, 1);
            transform: translateY(-20px);
            opacity: 0;
            pointer-events: auto;
        `;
        document.body.appendChild(hud);
    }

    hud.innerHTML = `
        <div style="font-size: 1.35rem; line-height: 1; margin-top: 2px;"></div>
        <div style="flex: 1;">
            <div style="font-size: 0.78rem; text-transform: uppercase; font-weight: 700; letter-spacing: 0.05em; color: #38bdf8;">${title}</div>
            <div style="font-size: 0.88rem; margin-top: 4px; line-height: 1.45; color: #e2e8f0;">${message}</div>
        </div>
        <button onclick="document.getElementById('jarvisExecutiveHUD').style.opacity='0'" style="background:none; border:none; color:#94a3b8; cursor:pointer; font-size:14px; padding:0 4px;"></button>
    `;

    hud.style.display = 'flex';
    requestAnimationFrame(() => {
        hud.style.transform = 'translateY(0)';
        hud.style.opacity = '1';
    });

    clearTimeout(window._jarvisHudTimer);
    window._jarvisHudTimer = setTimeout(() => {
        hud.style.transform = 'translateY(-20px)';
        hud.style.opacity = '0';
        setTimeout(() => { if (hud.style.opacity === '0') hud.style.display = 'none'; }, 300);
    }, durationMs);
};

window.executeConcurrentJarvisExecutive = async function(commandText) {
    if (!commandText || !commandText.trim()) return;
    const cleanCmd = commandText.trim();
    console.log("[Jarvis Concurrent Executive]: Dispatching query:", cleanCmd);

    if (jarvisWakeSound) playJarvisWakeChime();
    window.showJarvisExecutiveHUD("Jarvis Voice Pilot", `Processing: "${cleanCmd}"...`, 3000);

    try {
        const res = await fetch('/api/chat/executive', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
                command: cleanCmd,
                project_name: (window.activeProject ? window.activeProject.name : null)
            })
        });

        if (!res.ok) throw new Error("Executive endpoint returned status " + res.status);
        const data = await res.json();
        const reply = data.reply || "Directive executed.";

        window.showJarvisExecutiveHUD("Jarvis Executive", reply, 8000);
    } catch (err) {
        console.error("[Jarvis Concurrent Executive Error]:", err);
        window.showJarvisExecutiveHUD("Jarvis Alert", `Voice query error: ${err.message}`, 4000);
    }
};

function _executeJarvisVoiceCommand(commandText) {
    if (isProcessingCommand) return;
    _cancelFollowUpListening();

    // Reset speech recognizer session so subsequent utterances start fresh at index 0
    if (jarvisWakeRecognizer && isWakeWordListening) {
        try { jarvisWakeRecognizer.stop(); } catch(e) {}
    }

    // If chat is generating, handle concurrently via Jarvis Executive so active build is unhindered!
    if (window.isChatGenerating) {
        window.executeConcurrentJarvisExecutive(commandText);
        return;
    }

    isProcessingCommand = true;
    window.jarvisLastPromptWasVoice = true;

    const inputArea = document.getElementById('chatInputMessage');
    if (inputArea && commandText) {
        inputArea.value = commandText;
    }

    const micBtn = document.getElementById('btnJarvisMic');
    if (micBtn) micBtn.style.color = '#3b82f6';

    updateWakeWordBadge(true, 'Executing Voice Command...');

    if (jarvisAutoSubmit && typeof window.sendChatArenaMessage === 'function') {
        setTimeout(() => {
            window.sendChatArenaMessage();
            setTimeout(() => {
                isProcessingCommand = false;
                updateWakeWordBadge(isWakeWordListening);
                if (micBtn) micBtn.style.color = 'var(--text-secondary)';
                if (inputArea) inputArea.placeholder = 'Type an instruction, question, or command...';
            }, 1200);
        }, 150);
    } else {
        isProcessingCommand = false;
        updateWakeWordBadge(isWakeWordListening);
        if (micBtn) micBtn.style.color = 'var(--text-secondary)';
    }
}

function correctSpeechPhonetics(text) {
    if (!text) return '';
    let t = text;
    // Common App & service abbreviations
    t = t.replace(/\b(what\s*app|whats\s*app|wat\s*app)\b/gi, 'WhatsApp');
    t = t.replace(/\b(vs\s*code|v\s*s\s*code)\b/gi, 'VS Code');
    return t;
}

function startWakeWordListening() {
    const SpeechRecognition = window.SpeechRecognition || window.webkitSpeechRecognition;
    if (!SpeechRecognition) {
        alert('Wake-word detection requires Chrome or Edge browser with Web Speech API support.');
        const toggle = document.getElementById('chatWakeWordToggle');
        if (toggle) toggle.checked = false;
        return;
    }
    if (isWakeWordListening && jarvisWakeRecognizer) return;

    try {
        jarvisWakeRecognizer = new SpeechRecognition();
        jarvisWakeRecognizer.continuous = true;
        jarvisWakeRecognizer.interimResults = true;
        // Dynamically adopt host / browser system locale (e.g. en-IN, en-US, en-GB) for native regional name recognition
        jarvisWakeRecognizer.lang = window.jarvisSpeechLang || (navigator.language ? navigator.language : 'en-US');

        jarvisWakeRecognizer.onstart = () => {
            isWakeWordListening = true;
            updateWakeWordBadge(true);
        };

        jarvisWakeRecognizer.onresult = (evt) => {
            // Extract complete full sentence transcript across all results from start of this utterance
            let finalAccumulated = '';
            let interimAccumulated = '';
            let hasFinal = false;

            for (let i = 0; i < evt.results.length; ++i) {
                const item = evt.results[i];
                if (item.isFinal) {
                    finalAccumulated += item[0].transcript + ' ';
                    hasFinal = true;
                } else {
                    interimAccumulated += item[0].transcript;
                }
            }

            let fullRawSpeech = (finalAccumulated + interimAccumulated).trim();
            fullRawSpeech = correctSpeechPhonetics(fullRawSpeech);
            const cleanSpeech = fullRawSpeech.toLowerCase();

            // 0. Filter out acoustic self-echo from Jarvis's own TTS speaker playback
            const isJarvisSelfEcho = (
                cleanSpeech.includes("stopping all active") ||
                cleanSpeech.includes("workstation operations halted") ||
                cleanSpeech.includes("subroutines right away") ||
                cleanSpeech.includes("operations were cancelled")
            );
            if (isJarvisSelfEcho) {
                console.log("[Jarvis Voice]: Ignoring acoustic self-echo from speakers:", cleanSpeech);
                return;
            }

            // 0.1 Filter out acoustic self-echo from active TTS speech transcript ONLY while Jarvis is speaking
            if (window.jarvisIsSpeaking && window.jarvisCurrentSpeechTranscript && cleanSpeech.length > 2) {
                const words = cleanSpeech.split(/\s+/).filter(w => w.length > 2);
                const isPart = words.length > 0 && words.every(w => window.jarvisCurrentSpeechTranscript.includes(w));
                if (isPart && !jarvisWakeWords.some(w => cleanSpeech.includes(w))) {
                    console.log("[Jarvis Voice]: Ignoring acoustic self-echo matching TTS playback:", cleanSpeech);
                    return;
                }
            }

            // 0.2 Check for negative context or explanations (e.g. "i never told to stop", "why did you stop", "don't stop")
            const isNegatedStop = /\b(never|didn['’]?t|did\s+not|don['’]?t|do\s+not|haven['’]?t|have\s+not|why|who|not|without|stop\s+repeating)\b/i.test(cleanSpeech);

            const hasExplicitWakeWord = jarvisWakeWords.some(w => cleanSpeech.includes(w));

            // Emergency Task Abort directive (require wake word unless a task/speech is actively running)
            const isTaskHaltCmd = !isNegatedStop && (hasExplicitWakeWord || window.isChatGenerating || window.jarvisIsSpeaking) && (
                /\b(abort\s+mission|terminate\s+process|stop\s+execution|cancel\s+execution|stop\s+the\s+process|cancel\s+the\s+process)\b/i.test(cleanSpeech)
            );
            // Voice Mute directive (only mute without wake word when Jarvis is actively speaking)
            const isVoiceMuteCmd = !isNegatedStop && (hasExplicitWakeWord || window.jarvisIsSpeaking) && (
                /^(?:hey\s+)?(?:jarvis\s+)?(?:stop(?:\s+talking|\s+speaking|\s+audio)?|shut\s+up|quiet|silence|be\s+quiet|hush|pause)[.?!]*$/i.test(cleanSpeech)
            );

            if (isTaskHaltCmd) {
                console.log("[Jarvis Voice Interrupt]: Genuine task halt directive received:", cleanSpeech);
                try { fetch('/api/voice/stop', { method: 'POST' }).catch(() => {}); } catch(e) {}
                window.jarvisIsSpeaking = false;
                window.jarvisCurrentSpeechTranscript = '';
                if (window._jarvisVoicePollInterval) { clearInterval(window._jarvisVoicePollInterval); window._jarvisVoicePollInterval = null; }
                if (window._jarvisSpeechTimer) { clearTimeout(window._jarvisSpeechTimer); window._jarvisSpeechTimer = null; }
                if (typeof window.stopAllJarvisOperations === 'function') {
                    window.stopAllJarvisOperations('Voice interrupt: ' + cleanSpeech);
                }
                return;
            }

            if (isVoiceMuteCmd) {
                console.log("[Jarvis Voice Mute]: Muting active speech playback:", cleanSpeech);
                try { fetch('/api/voice/stop', { method: 'POST' }).catch(() => {}); } catch(e) {}
                window.jarvisIsSpeaking = false;
                window.jarvisCurrentSpeechTranscript = '';
                if (window._jarvisVoicePollInterval) { clearInterval(window._jarvisVoicePollInterval); window._jarvisVoicePollInterval = null; }
                if (window._jarvisSpeechTimer) { clearTimeout(window._jarvisSpeechTimer); window._jarvisSpeechTimer = null; }
                if (typeof window.dismissJarvisConversation === 'function') window.dismissJarvisConversation();
                return;
            }

            // Duplex Barge-in: If Jarvis is currently speaking, ONLY an explicit wake word or genuine STOP directive can interrupt!
            if (window.jarvisIsSpeaking) {
                const hasWake = jarvisWakeWords.some(w => cleanSpeech.includes(w));
                if (hasWake || isVoiceMuteCmd || isTaskHaltCmd) {
                    console.log("[Jarvis Duplex Barge-in]: User interrupted speech with directive:", cleanSpeech);
                    try { fetch('/api/voice/stop', { method: 'POST' }).catch(() => {}); } catch(e) {}
                    window.jarvisIsSpeaking = false;
                    window.jarvisCurrentSpeechTranscript = '';
                    if (window._jarvisVoicePollInterval) { clearInterval(window._jarvisVoicePollInterval); window._jarvisVoicePollInterval = null; }
                    if (window._jarvisSpeechTimer) { clearTimeout(window._jarvisSpeechTimer); window._jarvisSpeechTimer = null; }
                    if (isVoiceMuteCmd || isTaskHaltCmd) {
                        if (typeof window.dismissJarvisConversation === 'function') window.dismissJarvisConversation();
                        return;
                    }
                    let cmdAfterWake = cleanSpeech;
                    for (const w of jarvisWakeWords) {
                        cmdAfterWake = cmdAfterWake.replace(w, '').trim().replace(/^[,.:;!?-]+|[,.:;!?-]+$/g, '').trim();
                    }
                    if (cmdAfterWake.length < 2) {
                        if (typeof window.activateJarvisConversationalWindow === 'function') {
                            window.activateJarvisConversationalWindow(20000);
                        }
                        return;
                    }
                } else {
                    // While Jarvis is speaking, ignore ambient audio or self-echo that lacks a wake word or stop directive!
                    return;
                }
            }

            // --- CONCURRENT VOICE DIRECTIVE (Active while chat/task is generating) ---
            if (window.isChatGenerating) {
                const isExec = isJarvisExecutiveQuery(cleanSpeech);
                let hasWake = false;
                let cmdAfterWake = cleanSpeech;
                for (const w of jarvisWakeWords) {
                    const idx = cleanSpeech.indexOf(w);
                    if (idx !== -1) {
                        hasWake = true;
                        cmdAfterWake = cleanSpeech.replace(w, '').trim().replace(/^[,.:;!?-]+|[,.:;!?-]+$/g, '').trim();
                        break;
                    }
                }

                if (hasWake && cmdAfterWake.length > 2) {
                    const targetCmd = cmdAfterWake;
                    clearTimeout(jarvisSilenceTimer);
                    jarvisSilenceTimer = setTimeout(() => {
                        window.executeConcurrentJarvisExecutive(targetCmd);
                    }, 1000);
                }
                return;
            }

            // Normal idle chat arena flow
            if (isProcessingCommand) return;

            const inputArea = document.getElementById('chatInputMessage');
            const micBtn = document.getElementById('btnJarvisMic');

            // --- STATE A: Jarvis is ALREADY awake and capturing follow-up ---
            if (jarvisAwaitingFollowUp) {
                clearTimeout(jarvisFollowUpTimer);
                jarvisFollowUpTimer = setTimeout(() => {
                    _cancelFollowUpListening();
                }, 15000);

                // Re-awaken check: If user said "Hey Jarvis" while already in follow-up mode, acknowledge & re-arm
                const isJustWakeWord = jarvisWakeWords.some(w => cleanSpeech === w || cleanSpeech === `${w}.` || cleanSpeech === `${w}!`);
                if (isJustWakeWord) {
                    console.log("[Jarvis Voice]: Re-alerted with wake word in follow-up mode:", cleanSpeech);
                    if (jarvisWakeSound) playJarvisWakeChime();
                    if (micBtn) micBtn.style.color = '#10b981';
                    if (inputArea) {
                        inputArea.value = '';
                        inputArea.placeholder = 'Unleash is listening... speak your command now';
                        inputArea.focus();
                    }
                    updateWakeWordBadge(true, 'Voice Listening...');
                    return;
                }

                let speechText = fullRawSpeech;
                for (const w of jarvisWakeWords) {
                    const regex = new RegExp(`\\b${w}\\b`, 'gi');
                    speechText = speechText.replace(regex, '').trim().replace(/^[,.:;!?-]+|[,.:;!?-]+$/g, '').trim();
                }

                if (speechText && inputArea) {
                    inputArea.value = speechText;
                }

                clearTimeout(jarvisSilenceTimer);
                const silenceDelay = hasFinal ? 2400 : 3500;
                jarvisSilenceTimer = setTimeout(() => {
                    const finalVal = (inputArea ? inputArea.value : '').trim();
                    if (finalVal.length > 1) {
                        _executeJarvisVoiceCommand(finalVal);
                    }
                }, silenceDelay);

                return;
            }

            // --- STATE B: Standby — Listening for Wake Word OR Direct Executive Command ---
            let detectedWakeWord = null;
            let commandText = fullRawSpeech;

            for (const word of jarvisWakeWords) {
                const idx = cleanSpeech.indexOf(word);
                if (idx !== -1) {
                    detectedWakeWord = word;
                    const regex = new RegExp(`\\b${word}\\b`, 'i');
                    commandText = fullRawSpeech.replace(regex, '').trim().replace(/^[,.:;!?-]+|[,.:;!?-]+$/g, '').trim();
                    break;
                }
            }

            // If wake word was detected:
            if (detectedWakeWord) {
                if (commandText.length > 2) {
                    if (inputArea) inputArea.value = commandText;
                    clearTimeout(jarvisSilenceTimer);
                    const silenceDelay = hasFinal ? 2200 : 3200;
                    jarvisSilenceTimer = setTimeout(() => {
                        _executeJarvisVoiceCommand(commandText);
                    }, silenceDelay);
                } else {
                    // Two-stage wake: User said "Hey Jarvis" and paused
                    if (jarvisWakeSound) playJarvisWakeChime();
                    if (micBtn) micBtn.style.color = '#10b981';
                    jarvisAwaitingFollowUp = true;
                    if (inputArea) {
                        inputArea.value = '';
                        inputArea.placeholder = 'Unleash is listening... speak your command now';
                        inputArea.focus();
                    }
                    updateWakeWordBadge(true, 'Voice Listening...');
                    clearTimeout(jarvisFollowUpTimer);
                    jarvisFollowUpTimer = setTimeout(() => {
                        _cancelFollowUpListening();
                    }, 12000);
                }
                return;
            }

            // Strictly ignore ambient speech when in Standby without an explicit wake word!
            return;
        };

        jarvisWakeRecognizer.onerror = (e) => {
            if (e.error === 'not-allowed') {
                isWakeWordListening = false;
                updateWakeWordBadge(false, 'Mic Blocked: Click here to Allow');
                console.warn('Microphone permission blocked by browser.');
            } else {
                // Non-fatal errors like 'network', 'no-speech', 'aborted': keep isWakeWordListening alive so it reconnects seamlessly!
                console.warn('Wake word recognizer non-fatal event:', e.error);
            }
        };

        jarvisWakeRecognizer.onend = () => {
            if (isWakeWordListening) {
                setTimeout(() => {
                    if (isWakeWordListening) {
                        try { jarvisWakeRecognizer.start(); } catch(err) {}
                    }
                }, 200);
            } else {
                updateWakeWordBadge(false);
            }
        };

        // Watchdog to guarantee recognizer never goes deaf or stays frozen
        if (!window._jarvisWakeWatchdog) {
            window._jarvisWakeWatchdog = setInterval(() => {
                if (isWakeWordListening && jarvisWakeRecognizer) {
                    try { jarvisWakeRecognizer.start(); } catch(e) {}
                }
            }, 3000);
        }

        jarvisWakeRecognizer.start();
    } catch(e) {
        console.error('Failed to start wake word recognizer:', e);
        isWakeWordListening = false;
        updateWakeWordBadge(false);
    }
}

function stopWakeWordListening() {
    isWakeWordListening = false;
    window.isWakeWordListening = false;
    window._nativeHostMicActive = false;
    if (window._jarvisWakeWatchdog) {
        clearInterval(window._jarvisWakeWatchdog);
        window._jarvisWakeWatchdog = null;
    }
    if (jarvisWakeRecognizer) {
        try { jarvisWakeRecognizer.stop(); } catch(e) {}
        jarvisWakeRecognizer = null;
    }
    updateWakeWordBadge(false);
}

function updateJarvisVoiceUI(_mode) {
    const settingsBadge = document.getElementById('settingsVoiceModeBadge');
    if (settingsBadge) {
        settingsBadge.textContent = 'Neural + Offline Fallback';
        settingsBadge.style.color = '#10b981';
    }
}

window.openStandardSettings = function() {
    if (typeof openChatSettingsModal === 'function') {
        openChatSettingsModal();
    }
};

window.closeStandardSettings = function() {
    if (typeof closeChatSettingsModal === 'function') {
        closeChatSettingsModal();
    }
};

let jarvisSpeechRec = null;
let jarvisMediaRec = null;
let jarvisAudioChunks = [];

async function toggleJarvisVoiceRecording() {
    const micBtn = document.getElementById('btnJarvisMic');
    const inputArea = document.getElementById('chatInputMessage');
    const SpeechRecognition = window.SpeechRecognition || window.webkitSpeechRecognition;

    // If media recorder is active, stop and transcribe
    if (jarvisMediaRec && jarvisMediaRec.state === 'recording') {
        jarvisMediaRec.stop();
        if (micBtn) micBtn.style.color = 'var(--text-secondary)';
        return;
    }

    if (jarvisSpeechRec) {
        jarvisSpeechRec.stop();
        jarvisSpeechRec = null;
        if (micBtn) { micBtn.style.color = 'var(--text-secondary)'; }
        return;
    }

    // Attempt 1: Web Speech API (Instant client-side)
    if (SpeechRecognition) {
        try {
            jarvisSpeechRec = new SpeechRecognition();
            jarvisSpeechRec.lang = 'en-US';
            jarvisSpeechRec.interimResults = false;
            jarvisSpeechRec.onstart = () => {
                if (micBtn) { micBtn.style.color = '#ef4444'; }
            };
            jarvisSpeechRec.onresult = (evt) => {
                const transcript = evt.results[0][0].transcript;
                if (inputArea) {
                    inputArea.value = (inputArea.value ? inputArea.value + ' ' : '') + transcript;
                    inputArea.focus();
                }
                window.jarvisLastPromptWasVoice = true;
                if (typeof window.sendChatArenaMessage === 'function') {
                    setTimeout(window.sendChatArenaMessage, 300);
                }
            };
            jarvisSpeechRec.onerror = (e) => {
                console.warn('Web Speech error, activating MediaRecorder Gemini fallback:', e.error);
                _startMediaRecorderFallback(micBtn, inputArea);
            };
            jarvisSpeechRec.onend = () => {
                jarvisSpeechRec = null;
                if (micBtn) { micBtn.style.color = 'var(--text-secondary)'; }
            };
            jarvisSpeechRec.start();
            return;
        } catch(e) {
            console.warn('SpeechRecognition start failed, falling back:', e);
        }
    }

    // Attempt 2: Direct MediaRecorder (Brave / Firefox / Safari fallback)
    _startMediaRecorderFallback(micBtn, inputArea);
}

async function _startMediaRecorderFallback(micBtn, inputArea) {
    try {
        const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
        jarvisAudioChunks = [];
        jarvisMediaRec = new MediaRecorder(stream);
        jarvisMediaRec.ondataavailable = (e) => { if (e.data.size > 0) jarvisAudioChunks.push(e.data); };
        jarvisMediaRec.onstop = async () => {
            stream.getTracks().forEach(t => t.stop());
            if (micBtn) micBtn.style.color = 'var(--text-secondary)';
            if (jarvisAudioChunks.length > 0) {
                const blob = new Blob(jarvisAudioChunks, { type: 'audio/mp3' });
                const formData = new FormData();
                formData.append('file', blob, 'recording.mp3');
                if (inputArea) inputArea.placeholder = 'Transcribing voice...';
                try {
                    const res = await fetch('/api/voice/transcribe', { method: 'POST', body: formData });
                    const data = await res.json();
                    if (data.text && inputArea) {
                        inputArea.value = (inputArea.value ? inputArea.value + ' ' : '') + data.text;
                        inputArea.focus();
                        window.jarvisLastPromptWasVoice = true;
                        if (typeof window.sendChatArenaMessage === 'function') {
                            setTimeout(window.sendChatArenaMessage, 300);
                        }
                    }
                } catch(err) {
                    console.warn('Transcription failed:', err);
                } finally {
                    if (inputArea) inputArea.placeholder = 'Type an instruction, question, or command...';
                }
            }
        };
        jarvisMediaRec.start();
        if (micBtn) micBtn.style.color = '#ef4444';
    } catch(err) {
        console.warn('Microphone permission blocked:', err);
        alert('Microphone permission blocked. Please click the lock or camera/mic icon in your browser URL bar and choose "Allow".');
    }
}

