/**
 * Runtime Diagnostics & Fallbacks Log UI Controller (Phase 4).
 * Lazy-loaded on demand: fetches `/api/system/diagnostics` ONLY when the user
 * expands the Settings card or clicks Re-check (0% background polling / startup overhead).
 */
(function () {
  let _loadedOnce = false;
  let _inFlight = null;

  function _esc(str) {
    return String(str == null ? "" : str)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function _formatTime(iso) {
    if (!iso) return "";
    try {
      const d = new Date(iso);
      if (Number.isNaN(d.getTime())) return String(iso);
      return d.toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
    } catch (_) {
      return String(iso);
    }
  }

  function _dotColor(status) {
    if (status === "ready") return "#10b981";
    if (status === "blocked" || status === "error") return "#f87171";
    if (status === "missing_dep" || status === "fallback") return "#f59e0b";
    return "#94a3b8";
  }

  function _statusLabel(status) {
    if (status === "missing_dep") return "missing";
    return String(status || "info");
  }

  function _renderFixHint(fixHint) {
    const cmd = String(fixHint || "").trim();
    if (!cmd) return "";
    return `
      <div style="display:flex;align-items:center;gap:6px;margin-top:4px;flex-wrap:wrap;">
        <code style="font-size:0.65rem;padding:2px 6px;border-radius:4px;background:var(--bg-input);border:1px solid var(--border-subtle);color:var(--text-primary);word-break:break-all;">${_esc(cmd)}</code>
        <button type="button" data-copy="${_esc(cmd)}" onclick="copyDiagnosticHint(this)" style="font-size:0.64rem;padding:2px 7px;border-radius:4px;border:1px solid var(--border-subtle);background:transparent;color:var(--text-primary);cursor:pointer;">Copy</button>
      </div>`;
  }

  window.copyDiagnosticHint = async function (btn) {
    if (!btn) return;
    const text = btn.getAttribute("data-copy") || "";
    if (!text) return;
    const orig = btn.textContent;
    try {
      if (navigator.clipboard && navigator.clipboard.writeText) {
        await navigator.clipboard.writeText(text);
      } else {
        const ta = document.createElement("textarea");
        ta.value = text;
        ta.style.position = "fixed";
        ta.style.opacity = "0";
        document.body.appendChild(ta);
        ta.select();
        document.execCommand("copy");
        document.body.removeChild(ta);
      }
      btn.textContent = "Copied";
      setTimeout(() => { btn.textContent = orig; }, 1400);
    } catch (_) {
      btn.textContent = "Copy failed";
      setTimeout(() => { btn.textContent = orig; }, 1400);
    }
  };

  function _setStatus(msg, isError) {
    const el = document.getElementById("diagPanelStatus");
    if (!el) return;
    el.textContent = msg || "";
    el.style.color = isError ? "#f87171" : "var(--text-muted)";
  }

  window.onDiagnosticsToggle = function () {
    const details = document.getElementById("diagnosticsPanelDetails");
    if (details && details.open && !_loadedOnce) {
      window.refreshDiagnosticsUI();
    }
  };

  window.clearDiagnosticsUI = async function () {
    try {
      _setStatus("Clearing log...");
      const res = await fetch("/api/system/diagnostics", { method: "DELETE" });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) {
        throw new Error(data.detail || "Clear failed (" + res.status + ")");
      }
      _setStatus(`Cleared ${data.removed || 0} log entries.`);
      await window.refreshDiagnosticsUI();
    } catch (err) {
      _setStatus(err.message, true);
    }
  };

  window.refreshDiagnosticsUI = async function () {
    if (_inFlight) return _inFlight;
    _inFlight = _refreshDiagnosticsImpl();
    try {
      return await _inFlight;
    } finally {
      _inFlight = null;
    }
  };

  async function _refreshDiagnosticsImpl() {
    const badge = document.getElementById("diagSummaryBadge");
    const readyList = document.getElementById("diagReadinessList");
    const eventList = document.getElementById("diagEventsList");
    if (!readyList || !eventList) return;

    try {
      _setStatus("Checking local subsystems...");
      const res = await fetch("/api/system/diagnostics?probe=true");
      const data = await res.json().catch(() => ({}));
      if (!res.ok) {
        throw new Error(data.detail || "Diagnostics request failed (" + res.status + ")");
      }
      _loadedOnce = true;

      const readiness = Array.isArray(data.readiness) ? data.readiness : [];
      const events = Array.isArray(data.events) ? data.events : [];
      const sum = data.summary || {};

      if (badge) {
        const parts = [];
        if (sum.ready_count) parts.push(`${sum.ready_count} ready`);
        if (sum.missing_count) parts.push(`${sum.missing_count} missing`);
        if (sum.event_count) parts.push(`${sum.event_count} logged`);
        badge.textContent = parts.length ? parts.join(" · ") : "All ready";
      }

      if (readiness.length === 0) {
        readyList.innerHTML = `<div style="font-size:0.71rem;color:var(--text-muted);">No probes returned.</div>`;
      } else {
        readyList.innerHTML = readiness.map((r) => {
          const color = _dotColor(r.status);
          return `
            <div style="padding:6px 8px;border:1px solid var(--border-subtle);border-radius:6px;font-size:0.72rem;">
              <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;">
                <div style="display:flex;align-items:center;gap:6px;min-width:0;font-weight:600;color:var(--text-primary);">
                  <span style="width:7px;height:7px;border-radius:50%;background:${color};flex-shrink:0;"></span>
                  <span>${_esc(r.feature)}</span>
                </div>
                <span style="font-size:0.65rem;color:${color};text-transform:uppercase;letter-spacing:0.3px;flex-shrink:0;">${_esc(_statusLabel(r.status))}</span>
              </div>
              <div style="font-size:0.67rem;color:var(--text-muted);margin-top:2px;">${_esc(r.reason)}</div>
              ${_renderFixHint(r.fix_hint)}
            </div>`;
        }).join("");
      }

      if (events.length === 0) {
        eventList.innerHTML = `<div style="font-size:0.71rem;color:var(--text-muted);">No fallbacks or blocks recorded yet.</div>`;
      } else {
        eventList.innerHTML = events.map((ev) => {
          const color = _dotColor(ev.status);
          const countTag = (ev.count || 1) > 1 ? ` ×${ev.count}` : "";
          const fbLine = ev.fallback
            ? `<div style="font-size:0.66rem;color:var(--text-muted);margin-top:2px;">Fallback: ${_esc(ev.fallback)}</div>`
            : "";
          return `
            <div style="padding:6px 8px;border:1px solid var(--border-subtle);border-radius:6px;font-size:0.72rem;">
              <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;">
                <div style="font-weight:600;color:var(--text-primary);min-width:0;">${_esc(ev.feature)} <span style="font-weight:400;color:var(--text-muted);font-size:0.65rem;">${_esc(_formatTime(ev.last_seen))}</span></div>
                <span style="font-size:0.64rem;color:${color};text-transform:uppercase;letter-spacing:0.3px;flex-shrink:0;">${_esc(_statusLabel(ev.status) + countTag)}</span>
              </div>
              <div style="font-size:0.67rem;color:var(--text-muted);margin-top:2px;">${_esc(ev.reason)}</div>
              ${fbLine}
              ${_renderFixHint(ev.fix_hint)}
            </div>`;
        }).join("");
      }

      _setStatus("On-demand check complete (0% idle polling).");
    } catch (err) {
      _setStatus(err.message, true);
    }
  }
})();
