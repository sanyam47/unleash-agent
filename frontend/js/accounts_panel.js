/**
 * Connected Accounts & On-Demand Watchers UI Controller.
 * Zero hardcoded providers: loads connector templates live from `/api/accounts/presets`.
 * Strictly communicates with localhost-only `/api/accounts/*` endpoints; never displays raw secrets.
 */
(function () {
  let _presets = [];
  let _accounts = [];
  let _refreshInFlight = null;

  function _esc(str) {
    return String(str == null ? "" : str)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function _setStatus(msg, isError) {
    const el = document.getElementById("acctHubStatus");
    if (!el) return;
    el.textContent = msg || "";
    el.style.color = isError ? "#f87171" : "var(--text-muted)";
  }

  async function _api(path, opts) {
    const res = await fetch(path, opts || {});
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      throw new Error(data.detail || data.error || "Request failed (" + res.status + ")");
    }
    return data;
  }

  window.onAccountPresetChange = function () {
    const sel = document.getElementById("acctPresetSelect");
    const fields = document.getElementById("acctDynamicFields");
    if (!sel || !fields) return;
    const preset = _presets.find((p) => p.id === sel.value) || _presets[0];
    if (!preset) return;
    const type = preset.connector_type || "api_token";
    let html = "";
    html += `<input id="acctLabelInput" type="text" placeholder="Display label (e.g. Work Account)" value="${_esc(preset.id.startsWith("custom") || preset.id.startsWith("generic") || preset.id === "mcp_server" || preset.id === "browser_site" ? "" : preset.label.split(" (")[0])}" style="font-size:0.74rem;padding:5px 8px;border-radius:6px;border:1px solid var(--border-subtle);background:var(--bg-input);color:var(--text-primary);width:100%;">`;
    if (type === "api_token") {
      html += `<input id="acctBaseUrlInput" type="url" placeholder="API Base URL (https://...)" value="${_esc(preset.base_url || "")}" style="font-size:0.74rem;padding:5px 8px;border-radius:6px;border:1px solid var(--border-subtle);background:var(--bg-input);color:var(--text-primary);width:100%;">`;
      html += `<input id="acctVerifyPathInput" type="text" placeholder="Verify path (optional, e.g. /user)" value="${_esc(preset.verify_path || "")}" style="font-size:0.74rem;padding:5px 8px;border-radius:6px;border:1px solid var(--border-subtle);background:var(--bg-input);color:var(--text-primary);width:100%;">`;
      html += `<input id="acctSecretInput" type="password" placeholder="API Token (stored encrypted in vault)" autocomplete="off" style="font-size:0.74rem;padding:5px 8px;border-radius:6px;border:1px solid var(--border-subtle);background:var(--bg-input);color:var(--text-primary);width:100%;">`;
    } else if (type === "imap_smtp") {
      html += `<input id="acctEmailInput" type="email" placeholder="Email address (auto-detects Gmail/Outlook/Yahoo)" style="font-size:0.74rem;padding:5px 8px;border-radius:6px;border:1px solid var(--border-subtle);background:var(--bg-input);color:var(--text-primary);width:100%;">`;
      html += `<input id="acctSecretInput" type="password" placeholder="App Password (stored encrypted in vault)" autocomplete="off" style="font-size:0.74rem;padding:5px 8px;border-radius:6px;border:1px solid var(--border-subtle);background:var(--bg-input);color:var(--text-primary);width:100%;">`;
    } else if (type === "mcp") {
      html += `<input id="acctMcpCmdInput" type="text" placeholder="Command (e.g. npx) OR leave blank for URL" style="font-size:0.74rem;padding:5px 8px;border-radius:6px;border:1px solid var(--border-subtle);background:var(--bg-input);color:var(--text-primary);width:100%;">`;
      html += `<input id="acctMcpUrlInput" type="url" placeholder="MCP Server URL (optional, https://...)" style="font-size:0.74rem;padding:5px 8px;border-radius:6px;border:1px solid var(--border-subtle);background:var(--bg-input);color:var(--text-primary);width:100%;">`;
    } else if (type === "browser_session") {
      html += `<input id="acctLoginUrlInput" type="url" placeholder="Site Login URL (https://...) — no password stored" style="font-size:0.74rem;padding:5px 8px;border-radius:6px;border:1px solid var(--border-subtle);background:var(--bg-input);color:var(--text-primary);width:100%;">`;
    }
    if (preset.notes) {
      html += `<div style="font-size:0.68rem;color:var(--text-muted);">${_esc(preset.notes)}</div>`;
    }
    fields.innerHTML = html;
  };

  window.saveConnectedAccountUI = async function () {
    const sel = document.getElementById("acctPresetSelect");
    const preset = _presets.find((p) => p.id === (sel ? sel.value : ""));
    if (!preset) return;
    const type = preset.connector_type || "api_token";
    const labelEl = document.getElementById("acctLabelInput");
    const payload = {
      label: (labelEl ? labelEl.value : "").trim(),
      preset_id: preset.id,
      connector_type: type,
    };
    const secretEl = document.getElementById("acctSecretInput");
    if (secretEl && secretEl.value.trim()) {
      payload.secret = secretEl.value.trim();
    }
    if (type === "api_token") {
      payload.base_url = (document.getElementById("acctBaseUrlInput")?.value || "").trim();
      payload.verify_path = (document.getElementById("acctVerifyPathInput")?.value || "").trim();
      payload.default_poll_path = preset.default_poll_path || "";
      payload.auth_header = preset.auth_header || "Authorization";
      payload.auth_scheme = preset.auth_scheme != null ? preset.auth_scheme : "Bearer";
      payload.user_field = preset.user_field || "login";
      payload.extra_headers = preset.extra_headers || {};
    } else if (type === "imap_smtp") {
      payload.email_address = (document.getElementById("acctEmailInput")?.value || "").trim();
    } else if (type === "mcp") {
      payload.command = (document.getElementById("acctMcpCmdInput")?.value || "").trim();
      payload.server_url = (document.getElementById("acctMcpUrlInput")?.value || "").trim();
    } else if (type === "browser_session") {
      payload.login_url = (document.getElementById("acctLoginUrlInput")?.value || "").trim();
    }
    try {
      _setStatus("Saving...");
      await _api("/api/accounts/", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      if (secretEl) secretEl.value = "";
      _setStatus("Account saved securely in vault.");
      await window.refreshConnectedAccountsUI();
    } catch (err) {
      _setStatus(err.message, true);
    }
  }

  window.testConnectedAccountUI = async function (accountId) {
    try {
      _setStatus("Testing " + accountId + "...");
      const res = await _api("/api/accounts/" + encodeURIComponent(accountId) + "/test", { method: "POST" });
      if (res.status === "ok") {
        _setStatus("Verified " + accountId + (res.identity ? " (" + res.identity + ")" : ""));
      } else {
        _setStatus(res.error || "Verification failed", true);
      }
      await window.refreshConnectedAccountsUI();
    } catch (err) {
      _setStatus(err.message, true);
    }
  }

  window.toggleAccountTriageUI = async function (accountId, enabled) {
    try {
      await _api("/api/accounts/" + encodeURIComponent(accountId) + "/triage", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ enabled: !!enabled }),
      });
      _setStatus((enabled ? "Smart Triage ON for " : "Smart Triage OFF for ") + accountId + ".");
      await window.refreshConnectedAccountsUI();
    } catch (err) {
      _setStatus(err.message, true);
    }
  };

  window.openAccountLoginUI = async function (accountId) {
    try {
      const res = await _api("/api/accounts/" + encodeURIComponent(accountId) + "/open-login", { method: "POST" });
      _setStatus(res.message || "Opened login window.");
    } catch (err) {
      _setStatus(err.message, true);
    }
  };

  window.toggleOsNotificationsUI = async function (enabled) {
    try {
      await _api("/api/accounts/os-notifications", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ enabled: !!enabled }),
      });
      await window.refreshConnectedAccountsUI();
    } catch (err) {
      _setStatus(err.message, true);
    }
  };

  window.deleteConnectedAccountUI = async function (accountId) {
    try {
      await _api("/api/accounts/" + encodeURIComponent(accountId), { method: "DELETE" });
      _setStatus("Disconnected " + accountId + ".");
      await window.refreshConnectedAccountsUI();
    } catch (err) {
      _setStatus(err.message, true);
    }
  }

  window.toggleAccountWatcherUI = async function (watchId, enabled) {
    try {
      await _api("/api/accounts/watchers/" + encodeURIComponent(watchId), {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ enabled: !!enabled }),
      });
      await window.refreshConnectedAccountsUI();
    } catch (err) {
      _setStatus(err.message, true);
    }
  }

  window.checkAccountWatcherNowUI = async function (watchId) {
    try {
      _setStatus("Checking " + watchId + "...");
      const res = await _api("/api/accounts/watchers/" + encodeURIComponent(watchId) + "/check-now", { method: "POST" });
      _setStatus(res.matched ? "Match found!" : (res.error || "No new matches."), !!res.error);
      await window.refreshConnectedAccountsUI();
    } catch (err) {
      _setStatus(err.message, true);
    }
  }

  window.deleteAccountWatcherUI = async function (watchId) {
    try {
      await _api("/api/accounts/watchers/" + encodeURIComponent(watchId), { method: "DELETE" });
      await window.refreshConnectedAccountsUI();
    } catch (err) {
      _setStatus(err.message, true);
    }
  }

  window.resolveAccountActionUI = async function (actionId, approve) {
    try {
      const endpoint = approve ? "approve" : "reject";
      const res = await _api("/api/accounts/actions/" + encodeURIComponent(actionId) + "/" + endpoint, { method: "POST" });
      _setStatus(res.status === "ok" ? (approve ? "Action executed." : "Action rejected.") : (res.error || "Action failed."), res.status !== "ok");
      await window.refreshConnectedAccountsUI();
    } catch (err) {
      _setStatus(err.message, true);
    }
  }

  window.refreshConnectedAccountsUI = async function () {
    if (_refreshInFlight) return _refreshInFlight;
    _refreshInFlight = _refreshConnectedAccountsUIImpl();
    try {
      return await _refreshInFlight;
    } finally {
      _refreshInFlight = null;
    }
  };

  async function _refreshConnectedAccountsUIImpl() {
    const presetSel = document.getElementById("acctPresetSelect");
    const acctList = document.getElementById("acctConnectedList");
    const watchList = document.getElementById("acctWatchersList");
    const watchBadge = document.getElementById("acctWatcherIdleBadge");
    const actionList = document.getElementById("acctPendingActionsList");
    if (!acctList || !watchList || !actionList) return;

    try {
      if (_presets.length === 0 && presetSel) {
        const pData = await _api("/api/accounts/presets");
        _presets = pData.presets || [];
        presetSel.innerHTML = _presets.map((p) => `<option value="${_esc(p.id)}">${_esc(p.label)}</option>`).join("");
        window.onAccountPresetChange();
      }
      const [aData, wData, actData, osData] = await Promise.all([
        _api("/api/accounts/"),
        _api("/api/accounts/watchers"),
        _api("/api/accounts/actions"),
        _api("/api/accounts/os-notifications"),
      ]);
      _accounts = aData.accounts || [];

      const osToggle = document.getElementById("acctOsNotifToggle");
      const osReason = document.getElementById("acctOsNotifReason");
      if (osToggle) {
        osToggle.checked = !!osData.enabled && !!osData.available;
        osToggle.disabled = !osData.supported || !osData.available;
      }
      if (osReason) {
        osReason.textContent = osData.reason || "";
      }

      if (_accounts.length === 0) {
        acctList.innerHTML = `<div style="font-size:0.72rem;color:var(--text-muted);">No accounts connected yet.</div>`;
      } else {
        acctList.innerHTML = _accounts.map((a) => {
          const canTriage = a.connector_type === "api_token" || a.connector_type === "imap_smtp";
          const triageOn = !!(a.triage_config && a.triage_config.enabled);
          const triageCtrl = canTriage
            ? `<label title="Toggle Smart Triage for this account" style="display:inline-flex;align-items:center;gap:3px;font-size:0.67rem;color:var(--text-muted);cursor:pointer;margin-right:2px;"><input type="checkbox" ${triageOn ? "checked" : ""} onchange="toggleAccountTriageUI('${_esc(a.id)}', this.checked)" style="cursor:pointer;">Triage</label>`
            : "";
          const loginBtn = a.connector_type === "browser_session"
            ? `<button type="button" onclick="openAccountLoginUI('${_esc(a.id)}')" style="font-size:0.68rem;padding:3px 7px;border-radius:5px;border:1px solid var(--border-subtle);background:transparent;color:var(--text-primary);cursor:pointer;">Login</button>`
            : "";
          return `
          <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;padding:6px 8px;border:1px solid var(--border-subtle);border-radius:6px;font-size:0.73rem;">
            <div style="min-width:0;">
              <div style="font-weight:600;color:var(--text-primary);">${_esc(a.label)} <span style="font-weight:400;color:var(--text-muted);">(${_esc(a.connector_type)})</span></div>
              <div style="font-size:0.68rem;color:var(--text-muted);">${a.last_identity ? "Verified: " + _esc(a.last_identity) : (a.secret_configured ? "Secret encrypted in vault" : "Configured")}</div>
            </div>
            <div style="display:flex;align-items:center;gap:4px;flex-shrink:0;">
              ${triageCtrl}
              ${loginBtn}
              <button type="button" onclick="testConnectedAccountUI('${_esc(a.id)}')" style="font-size:0.68rem;padding:3px 7px;border-radius:5px;border:1px solid var(--border-subtle);background:transparent;color:var(--text-primary);cursor:pointer;">Test</button>
              <button type="button" onclick="deleteConnectedAccountUI('${_esc(a.id)}')" style="font-size:0.68rem;padding:3px 7px;border-radius:5px;border:1px solid var(--border-subtle);background:transparent;color:#f87171;cursor:pointer;">Remove</button>
            </div>
          </div>`;
        }).join("");
      }

      const watchers = wData.watchers || [];
      if (watchBadge) {
        watchBadge.textContent = wData.active_count > 0
          ? `${wData.active_count} active`
          : "Idle (0% background polling)";
      }
      if (watchers.length === 0) {
        watchList.innerHTML = `<div style="font-size:0.72rem;color:var(--text-muted);">No watchers active — zero battery/RAM polling.</div>`;
      } else {
        watchList.innerHTML = watchers.map((w) => `
          <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;padding:6px 8px;border:1px solid var(--border-subtle);border-radius:6px;font-size:0.72rem;">
            <div style="min-width:0;">
              <div style="font-weight:600;color:var(--text-primary);">${_esc(w.label)}</div>
              <div style="font-size:0.67rem;color:var(--text-muted);">${_esc(w.account_id)} · every ${Math.round((w.interval_sec || 900) / 60)}m · ${w.enabled ? "Active" : "Paused"}${w.last_match_summary ? " · Match: " + _esc(w.last_match_summary) : ""}</div>
            </div>
            <div style="display:flex;gap:4px;flex-shrink:0;">
              <button type="button" onclick="checkAccountWatcherNowUI('${_esc(w.id)}')" style="font-size:0.67rem;padding:3px 6px;border-radius:5px;border:1px solid var(--border-subtle);background:transparent;color:var(--text-primary);cursor:pointer;">Check</button>
              <button type="button" onclick="toggleAccountWatcherUI('${_esc(w.id)}', ${w.enabled ? "false" : "true"})" style="font-size:0.67rem;padding:3px 6px;border-radius:5px;border:1px solid var(--border-subtle);background:transparent;color:var(--text-primary);cursor:pointer;">${w.enabled ? "Pause" : "Resume"}</button>
              <button type="button" onclick="deleteAccountWatcherUI('${_esc(w.id)}')" style="font-size:0.67rem;padding:3px 6px;border-radius:5px;border:1px solid var(--border-subtle);background:transparent;color:#f87171;cursor:pointer;">Del</button>
            </div>
          </div>`).join("");
      }

      const pending = (actData.actions || []).filter((x) => x.status === "pending_approval");
      if (pending.length === 0) {
        actionList.innerHTML = `<div style="font-size:0.72rem;color:var(--text-muted);">No actions waiting for approval.</div>`;
      } else {
        actionList.innerHTML = pending.map((act) => `
          <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;padding:6px 8px;border:1px solid var(--border-subtle);border-radius:6px;font-size:0.72rem;">
            <div style="min-width:0;">
              <div style="font-weight:600;color:var(--text-primary);">${_esc(act.summary)}</div>
              <div style="font-size:0.67rem;color:var(--text-muted);">${_esc(act.method)} ${_esc(act.path)} (${_esc(act.account_id)})</div>
            </div>
            <div style="display:flex;gap:4px;flex-shrink:0;">
              <button type="button" onclick="resolveAccountActionUI('${_esc(act.id)}', true)" style="font-size:0.67rem;padding:3px 8px;border-radius:5px;border:1px solid var(--border-subtle);background:#3b82f6;color:#fff;cursor:pointer;">Approve</button>
              <button type="button" onclick="resolveAccountActionUI('${_esc(act.id)}', false)" style="font-size:0.67rem;padding:3px 7px;border-radius:5px;border:1px solid var(--border-subtle);background:transparent;color:#f87171;cursor:pointer;">Reject</button>
            </div>
          </div>`).join("");
      }
    } catch (err) {
      _setStatus(err.message, true);
    }
  }

  document.addEventListener("DOMContentLoaded", () => {
    const modal = document.getElementById("chatSettingsModal");
    if (!modal) return;
    const observer = new MutationObserver(() => {
      if (modal.style.display !== "none" && _presets.length === 0) {
        window.refreshConnectedAccountsUI();
      }
    });
    observer.observe(modal, { attributes: true, attributeFilter: ["style"] });
  });
})();
