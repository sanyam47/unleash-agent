// Calm Monochrome Right-Side Slide-Over Drawer: Lab (Suggestions | Sim Lab | Patches | Activity)
// Zero neon chrome; color reserved strictly for tiny semantic status dots.
var _labDrawerTimer = null;
var _labActiveTab = 'suggestions';
var _labActiveSimId = null;
var _labLastSimId = null;
var _labSimPollTimer = null;

function _escLab(s) {
    return String(s == null ? '' : s)
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;');
}

function updateCognitiveHeaderBadge(count) {
    var dot = document.getElementById('labPendingDot');
    var n = parseInt(count || 0, 10) || 0;
    if (dot) dot.style.display = n > 0 ? 'inline-block' : 'none';
    var badge = document.getElementById('labPendingTabCount');
    if (badge) {
        badge.textContent = n > 0 ? (' ' + n) : '';
    }
    var btn = document.getElementById('btnHeaderLab');
    if (btn) {
        btn.title = n > 0 ? ('Lab — ' + n + ' suggestion' + (n === 1 ? '' : 's') + ' waiting') : 'Open Lab (Suggestions, Sim Lab, Patches, Activity)';
    }
}

function _ensureLabDrawer() {
    var el = document.getElementById('labDrawerOverlay');
    if (el) return el;

    el = document.createElement('div');
    el.id = 'labDrawerOverlay';
    el.style.cssText = 'position:fixed;inset:0;background:rgba(0,0,0,0.42);z-index:9650;display:none;justify-content:flex-end;';
    el.onmousedown = function(e) { if (e.target === el) { e.stopPropagation(); e.preventDefault(); } };
    el.onclick = function(e) { if (e.target === el) { e.stopPropagation(); e.preventDefault(); closeLabDrawer(); } };

    el.innerHTML = ''
        + '<aside id="labDrawerPanel" style="width:min(450px,96vw);height:100vh;background:var(--bg-surface,#121216);border-left:1px solid var(--border-subtle,rgba(255,255,255,0.1));box-shadow:-12px 0 40px rgba(0,0,0,0.45);display:flex;flex-direction:column;color:var(--text-primary,#f4f4f5);font-family:var(--font-sans,system-ui,sans-serif);">'
        + '  <div style="display:flex;align-items:center;justify-content:space-between;padding:14px 16px;border-bottom:1px solid var(--border-subtle,rgba(255,255,255,0.08));">'
        + '    <div style="display:flex;align-items:center;gap:8px;">'
        + '      <strong style="font-size:0.9rem;font-weight:600;letter-spacing:-0.01em;">Lab</strong>'
        + '      <span id="labCalmStatus" style="font-size:0.74rem;color:var(--text-muted,#a1a1aa);">All quiet</span>'
        + '    </div>'
        + '    <button type="button" onclick="closeLabDrawer()" class="btn-quiet" style="padding:4px 8px;font-size:0.74rem;border-radius:6px;white-space:nowrap;">Close</button>'
        + '  </div>'
        + '  <div style="display:flex;gap:4px;padding:8px 16px;border-bottom:1px solid var(--border-subtle,rgba(255,255,255,0.08));">'
        + '    <button type="button" data-lab-tab="suggestions" onclick="switchLabTab(\'suggestions\')" class="lab-tab-btn" style="flex:1;padding:6px 8px;font-size:0.74rem;font-weight:500;border-radius:6px;border:1px solid transparent;background:transparent;color:var(--text-secondary,#a1a1aa);cursor:pointer;white-space:nowrap;">Suggestions<span id="labPendingTabCount" style="color:#f59e0b;font-weight:600;"></span></button>'
        + '    <button type="button" data-lab-tab="sim" onclick="switchLabTab(\'sim\')" class="lab-tab-btn" style="flex:1;padding:6px 8px;font-size:0.74rem;font-weight:500;border-radius:6px;border:1px solid transparent;background:transparent;color:var(--text-secondary,#a1a1aa);cursor:pointer;white-space:nowrap;">Sim Lab</button>'
        + '    <button type="button" data-lab-tab="patches" onclick="switchLabTab(\'patches\')" class="lab-tab-btn" style="flex:1;padding:6px 8px;font-size:0.74rem;font-weight:500;border-radius:6px;border:1px solid transparent;background:transparent;color:var(--text-secondary,#a1a1aa);cursor:pointer;white-space:nowrap;">Patches</button>'
        + '    <button type="button" data-lab-tab="activity" onclick="switchLabTab(\'activity\')" class="lab-tab-btn" style="flex:1;padding:6px 8px;font-size:0.74rem;font-weight:500;border-radius:6px;border:1px solid transparent;background:transparent;color:var(--text-secondary,#a1a1aa);cursor:pointer;white-space:nowrap;">Activity</button>'
        + '  </div>'
        + '  <div id="labToastBar" style="display:none;margin:10px 16px 0;padding:8px 10px;border-radius:7px;font-size:0.74rem;border:1px solid var(--border-subtle,rgba(255,255,255,0.12));background:var(--bg-surface-elevated,rgba(255,255,255,0.04));color:var(--text-primary,#f4f4f5);"></div>'
        + '  <div style="flex:1;overflow:auto;padding:14px 16px;">'
        + '    <div id="labPaneSuggestions" data-lab-pane="suggestions" style="display:flex;flex-direction:column;gap:10px;"></div>'
        + '    <div id="labPaneSim" data-lab-pane="sim" style="display:none;flex-direction:column;gap:10px;">'
        + '      <textarea id="labSimGoalInput" rows="3" placeholder="Describe an app, script, or tool to build and test in a sandbox..." style="width:100%;box-sizing:border-box;padding:10px;border-radius:8px;border:1px solid var(--border-subtle,rgba(255,255,255,0.12));background:var(--bg-surface-elevated,#18181d);color:var(--text-primary,#f4f4f5);font-size:0.8rem;resize:vertical;"></textarea>'
        + '      <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">'
        + '        <label style="font-size:0.73rem;color:var(--text-secondary,#a1a1aa);">Rounds <input id="labSimRoundsInput" type="number" min="1" max="100" value="5" style="width:54px;margin-left:4px;padding:4px 6px;border-radius:6px;border:1px solid var(--border-subtle,rgba(255,255,255,0.12));background:var(--bg-surface-elevated,#18181d);color:var(--text-primary,#f4f4f5);font-size:0.75rem;"></label>'
        + '        <button type="button" id="btnLabSimStart" onclick="startLabSimulation()" class="btn-primary-quiet" style="margin-left:auto;padding:6px 12px;border-radius:7px;font-size:0.76rem;white-space:nowrap;">Run Simulation</button>'
        + '        <button type="button" id="btnLabSimStop" onclick="stopLabSimulation()" class="btn-quiet" style="display:none;padding:6px 10px;border-radius:7px;font-size:0.74rem;white-space:nowrap;">Stop</button>'
        + '      </div>'
        + '      <div id="labSimRunsList" style="display:flex;flex-direction:column;gap:8px;margin-top:6px;"></div>'
        + '      <button type="button" id="btnLabSimOpenFolder" onclick="openLabSimFolder()" class="btn-quiet" style="display:none;align-self:flex-start;padding:5px 10px;border-radius:7px;font-size:0.73rem;white-space:nowrap;">Open Output Folder</button>'
        + '    </div>'
        + '    <div id="labPanePatches" data-lab-pane="patches" style="display:none;flex-direction:column;gap:8px;"></div>'
        + '    <div id="labPaneActivity" data-lab-pane="activity" style="display:none;flex-direction:column;gap:8px;">'
        + '      <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:2px;">'
        + '        <span style="font-size:0.73rem;color:var(--text-muted,#a1a1aa);">Recent background checks</span>'
        + '        <button type="button" id="btnLabCheckNow" onclick="triggerCognitiveReflectNow()" class="btn-quiet" style="padding:3px 9px;font-size:0.72rem;border-radius:6px;white-space:nowrap;">Check now</button>'
        + '      </div>'
        + '      <div id="labActivityList" style="display:flex;flex-direction:column;gap:6px;"></div>'
        + '    </div>'
        + '  </div>'
        + '</aside>';

    document.body.appendChild(el);
    return el;
}

function openLabDrawer(tab) {
    var el = _ensureLabDrawer();
    el.style.display = 'flex';
    switchLabTab(tab || _labActiveTab || 'suggestions');
    refreshCognitivePanel();
    if (_labDrawerTimer) clearInterval(_labDrawerTimer);
    _labDrawerTimer = setInterval(refreshCognitivePanel, 12000);
}

function closeLabDrawer() {
    var el = document.getElementById('labDrawerOverlay');
    if (el) el.style.display = 'none';
    if (_labDrawerTimer) { clearInterval(_labDrawerTimer); _labDrawerTimer = null; }
    if (_labSimPollTimer) { clearInterval(_labSimPollTimer); _labSimPollTimer = null; }
}

// Backwards-compatible entry points
function openCognitiveModal() { openLabDrawer('suggestions'); }
function closeCognitiveModal() { closeLabDrawer(); }
function openSimLabModal() { openLabDrawer('sim'); }
function closeSimLabModal() { closeLabDrawer(); }

function switchLabTab(tab) {
    _labActiveTab = tab || 'suggestions';
    var tabs = document.querySelectorAll('.lab-tab-btn');
    for (var i = 0; i < tabs.length; i++) {
        var b = tabs[i];
        var active = b.getAttribute('data-lab-tab') === _labActiveTab;
        b.style.background = active ? 'var(--bg-surface-elevated,rgba(255,255,255,0.08))' : 'transparent';
        b.style.borderColor = active ? 'var(--border-subtle,rgba(255,255,255,0.12))' : 'transparent';
        b.style.color = active ? 'var(--text-primary,#f4f4f5)' : 'var(--text-secondary,#a1a1aa)';
    }
    var panes = document.querySelectorAll('[data-lab-pane]');
    for (var j = 0; j < panes.length; j++) {
        var p = panes[j];
        p.style.display = p.getAttribute('data-lab-pane') === _labActiveTab ? 'flex' : 'none';
    }
}

function _showCogToast(text, isError, titleTooltip) {
    var bar = document.getElementById('labToastBar');
    if (!bar) return;
    bar.style.display = 'flex';
    bar.style.alignItems = 'center';
    bar.style.gap = '8px';
    bar.title = titleTooltip || '';
    var dotColor = isError ? '#ef4444' : '#10b981';
    bar.innerHTML = '<span style="width:6px;height:6px;border-radius:50%;flex-shrink:0;background:' + dotColor + ';"></span><span>' + _escLab(text) + '</span>';
}

function _humanizeReflection(h) {
    var d = String(h.decision || 'NO_ACTION').toUpperCase();
    var title = h.title || '';
    var msg = h.message || '';
    if (d === 'PROPOSE_VIA_HUD') return (title || 'Suggested an action') + (msg ? ' — ' + msg : '');
    if (d === 'PREPARE_SILENTLY') return 'Quietly prepared: ' + (title || msg || 'background note');
    return 'Stayed quiet — nothing needed attention.';
}

function _statusDotColor(st) {
    var s = String(st || '').toLowerCase();
    if (s === 'verified' || s === 'applied' || s === 'passed' || s === 'approved') return '#10b981';
    if (s === 'pending' || s === 'running' || s === 'partial') return '#f59e0b';
    if (s === 'discarded' || s === 'rolled_back' || s === 'failed' || s === 'error') return '#ef4444';
    return '#71717a';
}

async function refreshCognitivePanel() {
    var calm = document.getElementById('labCalmStatus');
    var pList = document.getElementById('labPaneSuggestions');
    var sList = document.getElementById('labPanePatches');
    var simList = document.getElementById('labSimRunsList');
    var aList = document.getElementById('labActivityList');
    try {
        var results = await Promise.all([
            fetch('/api/daemon/cognitive/status').then(function(r){ return r.json(); }),
            fetch('/api/daemon/cognitive/proposals?limit=20').then(function(r){ return r.json(); }),
            fetch('/api/daemon/self-patch/runs?limit=12').then(function(r){ return r.json(); }),
            fetch('/api/daemon/sim-lab/runs?limit=8').then(function(r){ return r.json(); }),
            fetch('/api/daemon/cognitive/history?limit=10').then(function(r){ return r.json(); }),
        ]);
        var st = results[0] || {};
        var props = (results[1] && results[1].proposals) || [];
        var patches = (results[2] && results[2].runs) || [];
        var simRuns = (results[3] && results[3].runs) || [];
        var hist = (results[4] && results[4].reflections) || [];

        var pendingCount = parseInt(st.pending_proposals_count || 0, 10) || 0;
        updateCognitiveHeaderBadge(pendingCount);
        if (calm) {
            calm.textContent = pendingCount > 0 ? (pendingCount + ' waiting') : 'All quiet';
        }

        if (pList) {
            var pending = props.filter(function(p){ return p.status === 'pending'; });
            if (!pending.length) {
                pList.innerHTML = '<div style="font-size:0.78rem;color:var(--text-muted,#a1a1aa);padding:12px 4px;">No suggestions waiting right now. Unleash stays quiet unless something genuinely needs your review.</div>';
            } else {
                pList.innerHTML = pending.map(function(p){
                    var isActionable = (p.action_kind === 'self_patch_proposal' || p.action_kind === 'sim_lab_prep');
                    var btnsHtml = isActionable
                        ? '  <button type="button" onclick="resolveCognitiveProposal(\'' + _escLab(p.proposal_id) + '\',\'approve\')" class="btn-primary-quiet" style="padding:4px 12px;border-radius:6px;font-size:0.73rem;">Approve</button>'
                        + '  <button type="button" onclick="resolveCognitiveProposal(\'' + _escLab(p.proposal_id) + '\',\'dismiss\')" class="btn-quiet" style="padding:4px 10px;border-radius:6px;font-size:0.73rem;">Dismiss</button>'
                        : '  <button type="button" onclick="resolveCognitiveProposal(\'' + _escLab(p.proposal_id) + '\',\'dismiss\')" class="btn-quiet" style="padding:4px 12px;border-radius:6px;font-size:0.73rem;">Got it</button>';
                    return '<div style="padding:12px;border-radius:8px;background:var(--bg-surface-elevated,#18181d);border:1px solid var(--border-subtle,rgba(255,255,255,0.09));">'
                        + '<div style="display:flex;align-items:center;gap:7px;margin-bottom:4px;">'
                        + '  <span style="width:6px;height:6px;border-radius:50%;background:#f59e0b;flex-shrink:0;"></span>'
                        + '  <strong style="font-size:0.8rem;font-weight:600;">' + _escLab(p.title) + '</strong>'
                        + '</div>'
                        + '<div style="font-size:0.76rem;color:var(--text-secondary,#a1a1aa);line-height:1.45;margin-bottom:10px;">' + _escLab(p.message) + '</div>'
                        + '<div style="display:flex;gap:8px;">'
                        + btnsHtml
                        + '</div></div>';
                }).join('');
            }
        }

        if (simList) {
            if (!simRuns.length) {
                simList.innerHTML = '<div style="font-size:0.76rem;color:var(--text-muted,#a1a1aa);padding:8px 2px;">No sandbox runs yet.</div>';
            } else {
                _labLastSimId = simRuns[0].sim_id;
                var openBtn = document.getElementById('btnLabSimOpenFolder');
                if (openBtn) openBtn.style.display = 'inline-flex';
                simList.innerHTML = simRuns.map(function(x){
                    return '<div style="padding:9px 10px;border-radius:8px;background:var(--bg-surface-elevated,#18181d);border:1px solid var(--border-subtle,rgba(255,255,255,0.08));display:flex;flex-direction:column;gap:3px;">'
                        + '<div style="display:flex;align-items:center;gap:7px;font-size:0.76rem;">'
                        + '  <span style="width:6px;height:6px;border-radius:50%;flex-shrink:0;background:' + _statusDotColor(x.status) + ';"></span>'
                        + '  <span style="flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;font-weight:500;">' + _escLab(x.goal) + '</span>'
                        + '  <span style="color:var(--text-muted,#a1a1aa);font-size:0.7rem;white-space:nowrap;">' + Math.round((x.best_score || 0)*100) + '%</span>'
                        + '</div>'
                        + '<div style="font-size:0.69rem;color:var(--text-muted,#a1a1aa);padding-left:13px;">' + _escLab(x.status) + ' &middot; ' + (x.rounds_completed || 0) + '/' + (x.max_rounds || 0) + ' rounds</div>'
                        + '</div>';
                }).join('');
            }
        }

        if (sList) {
            if (!patches.length) {
                sList.innerHTML = '<div style="font-size:0.76rem;color:var(--text-muted,#a1a1aa);padding:12px 4px;">No self-patch attempts yet.</div>';
            } else {
                sList.innerHTML = patches.map(function(x){
                    var btn = '';
                    if (x.status === 'verified') {
                        btn = '<button type="button" onclick="applySelfPatch(\'' + _escLab(x.patch_id) + '\')" class="btn-primary-quiet" style="padding:3px 9px;border-radius:6px;font-size:0.7rem;white-space:nowrap;">Apply</button>';
                    } else if (x.status === 'applied') {
                        btn = '<button type="button" onclick="rollbackSelfPatch(\'' + _escLab(x.patch_id) + '\')" class="btn-quiet" style="padding:3px 9px;border-radius:6px;font-size:0.7rem;white-space:nowrap;">Rollback</button>';
                    }
                    return '<div style="padding:9px 10px;border-radius:8px;background:var(--bg-surface-elevated,#18181d);border:1px solid var(--border-subtle,rgba(255,255,255,0.08));display:flex;align-items:center;justify-content:space-between;gap:8px;">'
                        + '<div style="min-width:0;display:flex;align-items:flex-start;gap:7px;">'
                        + '  <span style="width:6px;height:6px;border-radius:50%;margin-top:5px;flex-shrink:0;background:' + _statusDotColor(x.status) + ';"></span>'
                        + '  <div style="min-width:0;">'
                        + '    <div style="font-size:0.75rem;font-weight:500;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">' + _escLab(x.target_rel_path) + '</div>'
                        + '    <div style="font-size:0.7rem;color:var(--text-muted,#a1a1aa);">' + _escLab(x.status) + (x.summary ? ' &middot; ' + _escLab(x.summary) : '') + '</div>'
                        + '  </div>'
                        + '</div>'
                        + btn
                        + '</div>';
                }).join('');
            }
        }

        if (aList) {
            if (!hist.length) {
                aList.innerHTML = '<div style="font-size:0.76rem;color:var(--text-muted,#a1a1aa);padding:8px 2px;">No background checks recorded yet.</div>';
            } else {
                aList.innerHTML = hist.map(function(h){
                    var cDot = h.decision === 'PROPOSE_VIA_HUD' ? '#f59e0b' : (h.decision === 'PREPARE_SILENTLY' ? '#10b981' : '#71717a');
                    return '<div style="padding:8px 10px;border-radius:7px;background:var(--bg-surface-elevated,#18181d);border:1px solid var(--border-subtle,rgba(255,255,255,0.06));display:flex;align-items:flex-start;gap:8px;font-size:0.74rem;color:var(--text-secondary,#a1a1aa);">'
                        + '<span style="width:6px;height:6px;border-radius:50%;margin-top:5px;flex-shrink:0;background:' + cDot + ';"></span>'
                        + '<span>' + _escLab(_humanizeReflection(h)) + '</span>'
                        + '</div>';
                }).join('');
            }
        }
    } catch (err) {
        _showCogToast('Could not reach backend: ' + err, true);
    }
}

async function startLabSimulation() {
    var goal = (document.getElementById('labSimGoalInput') || {}).value || '';
    var maxRounds = parseInt((document.getElementById('labSimRoundsInput') || {}).value || '5', 10);
    var btn = document.getElementById('btnLabSimStart');
    var stopBtn = document.getElementById('btnLabSimStop');
    if (!goal.trim()) { _showCogToast('Describe what you want to test first.', true); return; }
    if (btn) { btn.disabled = true; btn.textContent = 'Starting...'; }
    try {
        var r = await fetch('/api/daemon/sim-lab/start', {
            method: 'POST',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({ goal: goal.trim(), max_rounds: maxRounds, max_minutes: 15 })
        });
        var d = await r.json().catch(function(){ return {}; });
        if (!r.ok) {
            _showCogToast(d.detail || 'Could not start simulation.', true);
        } else {
            _labActiveSimId = d.sim_id;
            _labLastSimId = d.sim_id;
            if (stopBtn) stopBtn.style.display = 'inline-flex';
            _showCogToast('Sandbox simulation started.', false);
            if (_labSimPollTimer) clearInterval(_labSimPollTimer);
            _labSimPollTimer = setInterval(refreshCognitivePanel, 4000);
        }
    } catch (err) {
        _showCogToast('Simulation error: ' + err, true);
    } finally {
        if (btn) { btn.disabled = false; btn.textContent = 'Run Simulation'; }
    }
    refreshCognitivePanel();
}

async function stopLabSimulation() {
    if (!_labActiveSimId) return;
    try {
        await fetch('/api/daemon/sim-lab/' + encodeURIComponent(_labActiveSimId) + '/cancel', { method: 'POST' });
        _showCogToast('Cancellation requested.', false);
    } catch (_) {}
    var stopBtn = document.getElementById('btnLabSimStop');
    if (stopBtn) stopBtn.style.display = 'none';
    if (_labSimPollTimer) { clearInterval(_labSimPollTimer); _labSimPollTimer = null; }
}

async function openLabSimFolder() {
    var targetId = _labLastSimId || _labActiveSimId;
    if (!targetId) return;
    try {
        var r = await fetch('/api/daemon/sim-lab/' + encodeURIComponent(targetId) + '/open-folder', { method: 'POST' });
        if (!r.ok) _showCogToast('Output folder is not ready yet.', true);
    } catch (_) {}
}

async function triggerCognitiveReflectNow() {
    var btn = document.getElementById('btnLabCheckNow');
    if (btn) { btn.disabled = true; btn.textContent = 'Checking...'; }
    try {
        var r = await fetch('/api/daemon/cognitive/reflect', {
            method: 'POST',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({force: true})
        });
        var d = await r.json().catch(function(){ return {}; });
        if (d.status === 'error') {
            var reason = String(d.reason || '');
            if (reason.indexOf('Ollama offline') !== -1) {
                _showCogToast('Ollama is offline — start it to run a live check.', true, reason);
            } else if (reason.indexOf('timed out') !== -1) {
                _showCogToast('Local model timed out while loading. Try again once warm.', true, reason);
            } else {
                _showCogToast('Check failed: ' + reason, true, reason);
            }
        } else if (d.status === 'skipped') {
            _showCogToast('Skipped quietly to keep your system responsive.', false);
        } else {
            _showCogToast(_humanizeReflection(d), false);
        }
    } catch (err) {
        _showCogToast('Check failed: ' + err, true);
    } finally {
        if (btn) { btn.disabled = false; btn.textContent = 'Check now'; }
    }
    refreshCognitivePanel();
}

async function resolveCognitiveProposal(proposalId, action) {
    try {
        await fetch('/api/daemon/cognitive/proposals/' + encodeURIComponent(proposalId) + '/resolve', {
            method: 'POST',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({action: action})
        });
        _showCogToast(action === 'approve' ? 'Approved — running safely in sandbox.' : 'Dismissed.', false);
    } catch (_) {}
    refreshCognitivePanel();
}

async function applySelfPatch(patchId) {
    try {
        var r = await fetch('/api/daemon/self-patch/' + encodeURIComponent(patchId) + '/apply', { method: 'POST' });
        var d = await r.json().catch(function(){ return {}; });
        _showCogToast(d.status === 'applied' ? 'Patch applied cleanly.' : ('Status: ' + (d.status || d.detail || 'error')), d.status !== 'applied');
    } catch (_) {}
    refreshCognitivePanel();
}

async function rollbackSelfPatch(patchId) {
    try {
        await fetch('/api/daemon/self-patch/' + encodeURIComponent(patchId) + '/rollback', { method: 'POST' });
        _showCogToast('Rolled back to previous backup.', false);
    } catch (_) {}
    refreshCognitivePanel();
}

async function exportTrajectoriesToForge() {
    var statusEl = document.getElementById('forgeExportStatus');
    try {
        var r = await fetch('/api/daemon/self-patch/trajectories/export-to-forge', {
            method: 'POST',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({output_name: 'self_improvement_sft.jsonl'})
        });
        var d = await r.json();
        var msg = 'Exported ' + (d.exported_count || 0) + ' examples to self_improvement_sft.jsonl';
        if (statusEl) { statusEl.textContent = msg; statusEl.title = d.output_path || ''; }
        else _showCogToast(msg, false, d.output_path || '');
    } catch (err) {
        if (statusEl) statusEl.textContent = 'Export failed';
        else _showCogToast('Export failed: ' + err, true);
    }
}

// Human-friendly Settings controls (no GPU °C or raw seconds exposed)
async function loadCognitiveSettingsUI() {
    try {
        var r = await fetch('/api/daemon/cognitive/status');
        if (!r.ok) return;
        var d = await r.json();
        var c = d.config || {};
        var tog = document.getElementById('settingsAwarenessToggle');
        if (tog) tog.checked = c.enabled !== false;
        var pace = document.getElementById('settingsAwarenessPace');
        if (pace) {
            var iv = Number(c.min_interval_sec || 180);
            pace.value = iv <= 90 ? 'active' : (iv >= 360 ? 'quiet' : 'balanced');
        }
        updateCognitiveHeaderBadge(d.pending_proposals_count || 0);
    } catch (_) {}
}

async function saveCognitiveSettingsUI() {
    var tog = document.getElementById('settingsAwarenessToggle');
    var pace = document.getElementById('settingsAwarenessPace');
    var preset = pace ? pace.value : 'balanced';
    var map = {
        quiet: { min_interval_sec: 420, idle_trigger_sec: 120 },
        balanced: { min_interval_sec: 180, idle_trigger_sec: 60 },
        active: { min_interval_sec: 60, idle_trigger_sec: 30 }
    };
    var cfg = map[preset] || map.balanced;
    cfg.enabled = tog ? !!tog.checked : true;
    try {
        await fetch('/api/daemon/cognitive/configure', {
            method: 'POST',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify(cfg)
        });
    } catch (_) {}
}

(function pollCognitiveBadge() {
    loadCognitiveSettingsUI();
    loadMobileRemoteSettingsUI();
    async function _tick() {
        try {
            var r = await fetch('/api/daemon/cognitive/status');
            if (!r.ok) return;
            var d = await r.json();
            updateCognitiveHeaderBadge(d.pending_proposals_count || 0);
        } catch (_) {}
    }
    setInterval(_tick, 25000);
})();

// Calm Monochrome Mobile Remote & Security Settings Helpers (localhost-only endpoints)
function _setMobileToast(msg, isErr) {
    var el = document.getElementById('mobileRemoteToast');
    if (!el) return;
    el.textContent = msg || '';
    el.style.color = isErr ? '#f87171' : '#34d399';
}

async function loadMobileRemoteSettingsUI() {
    var urlIn = document.getElementById('mobilePairUrlInput');
    if (!urlIn) return;
    try {
        var r = await fetch('/api/mobile/pair-info');
        if (!r.ok) return;
        var d = await r.json();
        urlIn.value = d.recommended_url || d.lan_url || '';
        var tokIn = document.getElementById('mobilePairTokenInput');
        if (tokIn) tokIn.value = d.token || '';
        var qrImg = document.getElementById('mobilePairQrImg');
        if (qrImg) qrImg.src = '/api/mobile/pair-qr?t=' + Date.now();
        var dot = document.getElementById('mobileTailscaleDot');
        var txt = document.getElementById('mobileTailscaleText');
        if (dot && txt) {
            if (d.tailscale_active) {
                dot.style.background = '#10b981';
                txt.textContent = 'Tailscale active';
            } else if (d.tailscale_installed) {
                dot.style.background = '#f59e0b';
                txt.textContent = 'Tailscale installed (sign in)';
            } else {
                dot.style.background = '#71717a';
                txt.textContent = 'Local Wi-Fi only';
            }
        }
        var lockEl = document.getElementById('mobileDeviceLockStatus');
        if (lockEl) {
            lockEl.textContent = d.bound_device_id
                ? ('Locked to: ' + (d.bound_device_name || 'Paired Phone'))
                : 'Waiting for phone to pair';
        }
        renderMobileConnectedDevices(d);
        var tsOnly = document.getElementById('mobileTailscaleOnlyToggle');
        if (tsOnly) tsOnly.checked = !!d.tailscale_only;
    } catch (_) {}
}

function toggleMobileTokenVisibility() {
    var tokIn = document.getElementById('mobilePairTokenInput');
    if (!tokIn) return;
    tokIn.type = tokIn.type === 'password' ? 'text' : 'password';
}

async function copyMobileField(inputId) {
    var el = document.getElementById(inputId);
    if (!el || !el.value) return;
    try {
        await navigator.clipboard.writeText(el.value);
        _setMobileToast('Copied.', false);
    } catch (_) {
        el.type = 'text';
        el.select();
        _setMobileToast('Selected — press Ctrl+C.', false);
    }
}

async function saveMobileSecurityPolicyUI(enabled) {
    try {
        var r = await fetch('/api/mobile/security-policy', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ tailscale_only: !!enabled })
        });
        if (!r.ok) throw new Error('HTTP ' + r.status);
        _setMobileToast(enabled ? 'Tailscale-only lock enabled.' : 'Wi-Fi + Tailscale allowed.', false);
    } catch (e) {
        _setMobileToast('Could not update policy.', true);
    }
}

function renderMobileConnectedDevices(d) {
    var badge = document.getElementById('mobileConnectedCountBadge');
    var list = document.getElementById('mobileConnectedDevicesList');
    if (!list) return;
    list.innerHTML = '';
    if (!d || !d.bound_device_id) {
        if (badge) badge.textContent = '0 / 1';
        list.textContent = 'No devices connected.';
        return;
    }
    if (badge) badge.textContent = '1 / 1';
    var row = document.createElement('div');
    row.style.cssText = 'display:flex; align-items:center; justify-content:space-between; gap:8px;';

    var info = document.createElement('div');
    info.style.cssText = 'min-width:0; flex:1;';

    var nameEl = document.createElement('div');
    nameEl.style.cssText = 'font-weight:600; color:var(--text-primary); font-size:0.74rem; white-space:nowrap; overflow:hidden; text-overflow:ellipsis;';
    nameEl.textContent = d.bound_device_name || 'Paired Phone';

    var timeEl = document.createElement('div');
    timeEl.style.cssText = 'font-size:0.68rem; color:var(--text-muted); margin-top:2px;';
    var formattedTime = 'Unknown time';
    if (d.bound_at) {
        var parsed = new Date(d.bound_at);
        formattedTime = isNaN(parsed.getTime()) ? String(d.bound_at) : parsed.toLocaleString();
    }
    timeEl.textContent = 'Connected: ' + formattedTime;

    info.appendChild(nameEl);
    info.appendChild(timeEl);

    var removeBtn = document.createElement('button');
    removeBtn.type = 'button';
    removeBtn.className = 'btn-quiet';
    removeBtn.style.cssText = 'padding:3px 9px; font-size:0.69rem; color:#f87171; border-color:rgba(248,113,113,0.3); flex-shrink:0;';
    removeBtn.textContent = 'Remove';
    removeBtn.onclick = removeMobileDevice;

    row.appendChild(info);
    row.appendChild(removeBtn);
    list.appendChild(row);
}

async function removeMobileDevice() {
    try {
        var r = await fetch('/api/mobile/pair-unbind', { method: 'POST' });
        if (!r.ok) throw new Error('HTTP ' + r.status);
        _setMobileToast('Device removed.', false);
        loadMobileRemoteSettingsUI();
    } catch (_) {
        _setMobileToast('Remove failed.', true);
    }
}

async function revokeMobileDevice() {
    try {
        var r = await fetch('/api/mobile/pair-rotate', { method: 'POST' });
        if (!r.ok) throw new Error('HTTP ' + r.status);
        _setMobileToast('Old phone revoked & token rotated.', false);
        loadMobileRemoteSettingsUI();
    } catch (_) {
        _setMobileToast('Revoke failed.', true);
    }
}

async function sendMobileTestEvent(kind) {
    try {
        var payload = kind === 'call'
            ? { kind: 'call', title: 'Unleash Calling', body: 'Incoming live voice check from your laptop.' }
            : { kind: 'message', title: 'Unleash', body: 'Test alert from your laptop — remote alerts are working.' };
        var r = await fetch('/api/mobile/notify', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(payload)
        });
        if (!r.ok) throw new Error('HTTP ' + r.status);
        _setMobileToast(kind === 'call' ? 'Ringing phone…' : 'Test message queued.', false);
    } catch (_) {
        _setMobileToast('Could not queue alert.', true);
    }
}

// ---------------------------------------------------------------------------
// Live Background Job Wakeup Stream (SSE -> inline Chat Arena card)
// ---------------------------------------------------------------------------
function _appendBackgroundJobCard(ev) {
    var thread = document.getElementById('chatMessagesThread');
    if (!thread || !ev) return;
    if (ev.event_type === 'subagent' && ev.subagent_id) {
        var subOk = ev.status === 'completed';
        var sCard = document.createElement('div');
        sCard.style.cssText = 'margin:10px 0; padding:10px 12px; border-radius:8px; background:var(--bg-surface-elevated); border:1px solid ' + (subOk ? 'rgba(96,165,250,0.4)' : 'rgba(248,113,113,0.35)') + '; font-size:0.78rem;';

        var sHead = document.createElement('div');
        sHead.style.cssText = 'display:flex; align-items:center; justify-content:space-between; gap:8px;';

        var sTitle = document.createElement('div');
        sTitle.style.cssText = 'font-weight:600; color:' + (subOk ? '#93c5fd' : '#f87171') + ';';
        sTitle.textContent = 'Subagent "' + String(ev.role || 'Helper') + '" ' + String(ev.status || 'done') + ' (' + String(ev.steps_taken ?? 0) + ' steps, ' + String(ev.duration_sec ?? 0) + 's)';

        var sBtn = document.createElement('button');
        sBtn.type = 'button';
        sBtn.className = 'btn-quiet';
        sBtn.style.cssText = 'padding:2px 8px; font-size:0.7rem;';
        sBtn.textContent = 'View Summary';

        sHead.appendChild(sTitle);
        sHead.appendChild(sBtn);

        var sBody = document.createElement('pre');
        sBody.style.cssText = 'display:none; margin-top:8px; padding:8px; border-radius:6px; background:var(--bg-surface); color:var(--text-primary); font-family:var(--font-mono); font-size:0.71rem; max-height:200px; overflow:auto; white-space:pre-wrap;';
        var filesLine = (Array.isArray(ev.created_files) && ev.created_files.length) ? ('\nFiles: ' + ev.created_files.join(', ')) : '';
        sBody.textContent = String(ev.summary || ev.error || '(no summary)') + filesLine;

        sBtn.onclick = function () {
            var showing = sBody.style.display !== 'none';
            sBody.style.display = showing ? 'none' : 'block';
            sBtn.textContent = showing ? 'View Summary' : 'Hide Summary';
        };

        sCard.appendChild(sHead);
        sCard.appendChild(sBody);
        thread.appendChild(sCard);
        thread.scrollTop = thread.scrollHeight;
        return;
    }
    if (!ev.job_id) return;
    var ok = ev.status === 'completed';
    var card = document.createElement('div');
    card.style.cssText = 'margin:10px 0; padding:10px 12px; border-radius:8px; background:var(--bg-surface-elevated); border:1px solid ' + (ok ? 'rgba(16,185,129,0.35)' : 'rgba(248,113,113,0.35)') + '; font-size:0.78rem;';

    var header = document.createElement('div');
    header.style.cssText = 'display:flex; align-items:center; justify-content:space-between; gap:8px;';

    var title = document.createElement('div');
    title.style.cssText = 'font-weight:600; color:' + (ok ? '#34d399' : '#f87171') + ';';
    title.textContent = 'Background job ' + String(ev.status || 'done') + ' (exit ' + String(ev.exit_code ?? '?') + ', ' + String(ev.duration_sec ?? 0) + 's)';

    var toggleBtn = document.createElement('button');
    toggleBtn.type = 'button';
    toggleBtn.className = 'btn-quiet';
    toggleBtn.style.cssText = 'padding:2px 8px; font-size:0.7rem;';
    toggleBtn.textContent = 'View Output';

    header.appendChild(title);
    header.appendChild(toggleBtn);

    var cmdLine = document.createElement('div');
    cmdLine.style.cssText = 'margin-top:4px; font-family:var(--font-mono); font-size:0.72rem; color:var(--text-secondary); word-break:break-all;';
    cmdLine.textContent = String(ev.command || '');

    var outPre = document.createElement('pre');
    outPre.style.cssText = 'display:none; margin-top:8px; padding:8px; border-radius:6px; background:var(--bg-surface); color:var(--text-primary); font-family:var(--font-mono); font-size:0.7rem; max-height:180px; overflow:auto; white-space:pre-wrap;';
    outPre.textContent = String(ev.output_tail || '(no output)');

    toggleBtn.onclick = function () {
        var showing = outPre.style.display !== 'none';
        outPre.style.display = showing ? 'none' : 'block';
        toggleBtn.textContent = showing ? 'View Output' : 'Hide Output';
    };

    card.appendChild(header);
    card.appendChild(cmdLine);
    card.appendChild(outPre);
    thread.appendChild(card);
    thread.scrollTop = thread.scrollHeight;
}

(function initBackgroundJobStream() {
    if (typeof window === 'undefined' || typeof EventSource === 'undefined') return;
    if (window._unleashBgJobEs) return;
    try {
        var es = new EventSource('/api/daemon/background-jobs/stream');
        window._unleashBgJobEs = es;
        es.onmessage = function (msg) {
            try {
                var ev = JSON.parse(msg.data);
                _appendBackgroundJobCard(ev);
            } catch (_) {}
        };
    } catch (_) {}
})();
