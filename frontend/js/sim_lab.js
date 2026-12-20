// Autonomous Simulation Lab modal & polling logic (extracted from frontend/index.html)
var _simLabPollTimer = null;
var _activeSimLabId = null;
var _lastSimLabId = null;

function openSimLabModal() {
    var el = document.getElementById('simLabModalOverlay');
    if (!el) {
        el = document.createElement('div');
        el.id = 'simLabModalOverlay';
        el.style.cssText = 'position:fixed;inset:0;background:rgba(0,0,0,0.68);z-index:9600;display:flex;align-items:center;justify-content:center;padding:16px;';
        el.innerHTML = ''
            + '<div style="width:min(680px,96vw);max-height:88vh;overflow:auto;background:var(--bg-surface);border:1px solid var(--border-subtle);border-radius:12px;padding:18px;box-shadow:0 20px 60px rgba(0,0,0,0.45);color:var(--text-primary);font-family:var(--font-sans);">'
            + '  <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:12px;">'
            + '    <strong style="font-size:0.98rem;">Autonomous Simulation Lab (Sandbox Build → Test → Fix → Report)</strong>'
            + '    <button type="button" onclick="closeSimLabModal()" class="btn-quiet" style="padding:4px 8px;">Close</button>'
            + '  </div>'
            + '  <textarea id="simLabGoalInput" rows="3" placeholder="e.g. Build a rate-limited FastAPI file sanitizer and test with simulated users + path-traversal checks" style="width:100%;padding:10px;border-radius:8px;border:1px solid var(--border-subtle);background:var(--bg-surface-elevated);color:var(--text-primary);font-size:0.84rem;resize:vertical;"></textarea>'
            + '  <div style="display:flex;gap:10px;align-items:center;margin-top:10px;flex-wrap:wrap;">'
            + '    <label style="font-size:0.78rem;color:var(--text-secondary);">Max Rounds <input id="simLabRoundsInput" type="number" min="1" max="100" value="5" style="width:64px;margin-left:4px;padding:4px;border-radius:6px;border:1px solid var(--border-subtle);background:var(--bg-surface-elevated);color:var(--text-primary);"></label>'
            + '    <label style="font-size:0.78rem;color:var(--text-secondary);">Budget (min) <input id="simLabMinsInput" type="number" min="1" max="720" value="15" style="width:72px;margin-left:4px;padding:4px;border-radius:6px;border:1px solid var(--border-subtle);background:var(--bg-surface-elevated);color:var(--text-primary);"></label>'
            + '    <button type="button" id="btnStartSimLab" onclick="startSimLabFromModal()" style="margin-left:auto;padding:7px 14px;border-radius:8px;border:none;background:#10b981;color:#052e16;font-weight:600;cursor:pointer;">Start Simulation</button>'
            + '    <button type="button" id="btnStopSimLab" onclick="stopSimLabFromModal()" style="display:none;padding:7px 12px;border-radius:8px;border:1px solid rgba(248,113,113,0.45);background:rgba(239,68,68,0.14);color:#fca5a5;font-weight:600;cursor:pointer;">Stop</button>'
            + '  </div>'
            + '  <pre id="simLabOutputBox" style="margin-top:14px;padding:12px;border-radius:8px;background:var(--bg-surface-elevated);border:1px solid var(--border-subtle);font-size:0.75rem;white-space:pre-wrap;max-height:320px;overflow:auto;">Ready. Enter a niche app or defensive tool goal to simulate.</pre>'
            + '  <div id="simLabOutputActions" style="display:none;margin-top:10px;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap;">'
            + '    <span id="simLabPathLabel" style="font-size:0.72rem;color:var(--text-muted);font-family:var(--font-mono);word-break:break-all;"></span>'
            + '    <button type="button" id="btnOpenSimLabFolder" onclick="openSimLabOutputFolder()" style="padding:6px 12px;border-radius:8px;border:1px solid var(--border-subtle);background:var(--bg-surface-elevated);color:var(--text-primary);font-size:0.76rem;font-weight:600;cursor:pointer;">Open Built App Folder</button>'
            + '  </div>'
            + '</div>';
        document.body.appendChild(el);
    }
    el.style.display = 'flex';
    refreshSimLabRunsList();
}

function closeSimLabModal() {
    var el = document.getElementById('simLabModalOverlay');
    if (el) el.style.display = 'none';
    if (_simLabPollTimer) { clearInterval(_simLabPollTimer); _simLabPollTimer = null; }
}

async function openSimLabOutputFolder(simId) {
    var targetId = simId || _lastSimLabId || _activeSimLabId;
    if (!targetId) return;
    try {
        var r = await fetch('/api/daemon/sim-lab/' + encodeURIComponent(targetId) + '/open-folder', { method: 'POST' });
        if (!r.ok) {
            var d = await r.json().catch(function(){ return {}; });
            var box = document.getElementById('simLabOutputBox');
            if (box) box.textContent += '\n[Open folder error]: ' + (d.detail || r.status);
        }
    } catch(_) {}
}

function _showSimLabOutputActions(simId, folderPath) {
    _lastSimLabId = simId || _lastSimLabId;
    var row = document.getElementById('simLabOutputActions');
    var lbl = document.getElementById('simLabPathLabel');
    if (lbl && folderPath) lbl.textContent = 'Output: ' + folderPath;
    if (row && _lastSimLabId) row.style.display = 'flex';
}

async function refreshSimLabRunsList() {
    var box = document.getElementById('simLabOutputBox');
    try {
        var r = await fetch('/api/daemon/sim-lab/runs?limit=5');
        if (!r.ok || !box) return;
        var d = await r.json();
        if (d.runs && d.runs.length) {
            box.textContent = 'Recent runs:\n' + d.runs.map(function(x){
                return '- ' + x.sim_id + ' [' + x.status + '] ' + Math.round((x.best_score || 0)*100) + '% (' + x.rounds_completed + '/' + x.max_rounds + ') — ' + x.goal;
            }).join('\n');
            var latest = d.runs[0];
            _showSimLabOutputActions(latest.sim_id, latest.best_checkpoint_dir || latest.workspace_dir || '');
        }
    } catch(_) {}
}

async function stopSimLabFromModal() {
    if (!_activeSimLabId) return;
    var stopBtn = document.getElementById('btnStopSimLab');
    var box = document.getElementById('simLabOutputBox');
    if (stopBtn) stopBtn.disabled = true;
    try {
        var r = await fetch('/api/daemon/sim-lab/' + encodeURIComponent(_activeSimLabId) + '/cancel', { method: 'POST' });
        if (box && r.ok) box.textContent += '\n[Cancelling simulation ' + _activeSimLabId + '...]';
    } catch(_) {}
}

async function startSimLabFromModal() {
    var goal = (document.getElementById('simLabGoalInput') || {}).value || '';
    var maxRounds = parseInt((document.getElementById('simLabRoundsInput') || {}).value || '5', 10);
    var maxMins = parseFloat((document.getElementById('simLabMinsInput') || {}).value || '15');
    var box = document.getElementById('simLabOutputBox');
    var btn = document.getElementById('btnStartSimLab');
    var stopBtn = document.getElementById('btnStopSimLab');
    if (!goal.trim()) { if (box) box.textContent = 'Please enter a simulation goal first.'; return; }
    if (btn) btn.disabled = true;
    try {
        var r = await fetch('/api/daemon/sim-lab/start', {
            method: 'POST',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({goal: goal.trim(), max_rounds: maxRounds, max_minutes: maxMins})
        });
        var d = await r.json();
        if (!r.ok) { if (box) box.textContent = 'Blocked / Error: ' + (d.detail || JSON.stringify(d)); return; }
        var sid = d.sim_id;
        _activeSimLabId = sid;
        _lastSimLabId = sid;
        _showSimLabOutputActions(sid, d.best_checkpoint_dir || d.workspace_dir || '');
        if (stopBtn) { stopBtn.style.display = 'inline-block'; stopBtn.disabled = false; }
        if (box) box.textContent = 'Started ' + sid + '... Polling live simulation rounds...';
        if (_simLabPollTimer) clearInterval(_simLabPollTimer);
        _simLabPollTimer = setInterval(async function() {
            try {
                var sr = await fetch('/api/daemon/sim-lab/' + encodeURIComponent(sid));
                if (!sr.ok) return;
                var sd = (await sr.json()).simulation;
                if (box && sd) {
                    box.textContent = sd.report_markdown || ('[' + sd.status + '] Rounds: ' + sd.rounds_completed + '/' + sd.max_rounds + ' · Best: ' + Math.round((sd.best_score || 0)*100) + '%');
                    if (sd.status !== 'running' && sd.status !== 'queued' && sd.status !== 'cancelling') {
                        clearInterval(_simLabPollTimer);
                        _simLabPollTimer = null;
                        _activeSimLabId = null;
                        if (stopBtn) stopBtn.style.display = 'none';
                        _showSimLabOutputActions(sid, sd.best_checkpoint_dir || sd.workspace_dir || '');
                    }
                }
            } catch(_) {}
        }, 1500);
    } catch(err) {
        if (box) box.textContent = 'Error starting Simulation Lab: ' + err;
    } finally {
        if (btn) btn.disabled = false;
    }
}
