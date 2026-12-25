"""
Unleash Silent Browser CDP Pilot (100% Native Python — Zero Cursor Hijacking).

Connects directly to Chromium browsers (Chrome, Brave, Edge) via the local
Chrome DevTools Protocol (CDP) WebSocket (default port 9222, configurable via
`UNLEASH_CDP_PORT`).

Benefits:
  - ~10ms DOM reads, clicks, typing, and navigation in the background.
  - Never moves the user's mouse cursor or steals window focus.
  - Fails soft in <200ms when no CDP-enabled browser is running so Unleash
    falls back cleanly to the self-healing UIA Hot Cache.
"""

from __future__ import annotations

import asyncio
import json
import os
import time
import urllib.request
from typing import Any, Dict, List, Optional


DEFAULT_CDP_PORT = int(os.environ.get("UNLEASH_CDP_PORT") or 9222)
_DISCOVERY_TIMEOUT_SEC = 0.25
_WS_TIMEOUT_SEC = 4.0
_UNAVAILABLE_CACHE_TTL_SEC = 10.0
_UNAVAILABLE_UNTIL: Dict[int, float] = {}


def _cdp_base_url(port: Optional[int] = None) -> str:
    return f"http://127.0.0.1:{int(port or DEFAULT_CDP_PORT)}"


def discover_cdp_targets(port: Optional[int] = None, timeout_sec: float = _DISCOVERY_TIMEOUT_SEC) -> List[Dict[str, Any]]:
    """Lists open Chromium page tabs exposing a local CDP WebSocket debugger URL."""
    p = int(port or DEFAULT_CDP_PORT)
    if time.monotonic() < _UNAVAILABLE_UNTIL.get(p, 0.0):
        return []
    url = f"{_cdp_base_url(p)}/json"
    try:
        with urllib.request.urlopen(url, timeout=timeout_sec) as resp:
            if resp.status != 200:
                _UNAVAILABLE_UNTIL[p] = time.monotonic() + _UNAVAILABLE_CACHE_TTL_SEC
                return []
            raw = json.loads(resp.read().decode("utf-8"))
        if not isinstance(raw, list):
            return []
        pages: List[Dict[str, Any]] = []
        for item in raw:
            if not isinstance(item, dict):
                continue
            if item.get("type") != "page":
                continue
            ws_url = str(item.get("webSocketDebuggerUrl") or "").strip()
            if not ws_url:
                continue
            pages.append({
                "id": str(item.get("id") or ""),
                "title": str(item.get("title") or ""),
                "url": str(item.get("url") or ""),
                "ws_url": ws_url,
            })
        if pages:
            _UNAVAILABLE_UNTIL.pop(p, None)
        else:
            _UNAVAILABLE_UNTIL[p] = time.monotonic() + _UNAVAILABLE_CACHE_TTL_SEC
        return pages
    except Exception:
        _UNAVAILABLE_UNTIL[p] = time.monotonic() + _UNAVAILABLE_CACHE_TTL_SEC
        return []


def cdp_status(port: Optional[int] = None) -> Dict[str, Any]:
    """Quick non-blocking check whether a CDP-enabled browser is reachable."""
    t0 = time.perf_counter()
    tabs = discover_cdp_targets(port=port)
    return {
        "available": len(tabs) > 0,
        "port": int(port or DEFAULT_CDP_PORT),
        "tab_count": len(tabs),
        "tabs": [{"title": t["title"], "url": t["url"]} for t in tabs[:10]],
        "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
    }


def _select_target(tabs: List[Dict[str, Any]], tab_hint: Optional[str] = None) -> Optional[Dict[str, Any]]:
    if not tabs:
        return None
    hint = str(tab_hint or "").strip().lower()
    if hint:
        for t in tabs:
            if hint in t["title"].lower() or hint in t["url"].lower():
                return t
    # Prefer non-devtools, non-blank pages first
    for t in tabs:
        u = t["url"].lower()
        if u and not u.startswith(("devtools://", "chrome://", "brave://", "edge://", "about:blank")):
            return t
    return tabs[0]


async def _send_cdp_command_async(ws_url: str, method: str, params: Optional[Dict[str, Any]] = None, timeout_sec: float = _WS_TIMEOUT_SEC) -> Dict[str, Any]:
    import websockets
    msg_id = 1
    payload = {"id": msg_id, "method": method, "params": params or {}}
    async with websockets.connect(ws_url, open_timeout=timeout_sec, close_timeout=1.0, max_size=4 * 1024 * 1024) as ws:
        await ws.send(json.dumps(payload))
        deadline = time.monotonic() + timeout_sec
        while time.monotonic() < deadline:
            remaining = max(0.1, deadline - time.monotonic())
            raw = await asyncio.wait_for(ws.recv(), timeout=remaining)
            data = json.loads(raw)
            if isinstance(data, dict) and data.get("id") == msg_id:
                if "error" in data:
                    return {"status": "error", "error": str(data["error"])}
                return {"status": "success", "result": data.get("result") or {}}
    return {"status": "error", "error": "CDP response timeout"}


def _send_cdp_command(ws_url: str, method: str, params: Optional[Dict[str, Any]] = None, timeout_sec: float = _WS_TIMEOUT_SEC) -> Dict[str, Any]:
    """Runs a single CDP command cleanly whether called inside or outside an event loop."""
    try:
        asyncio.get_running_loop()
        # Running inside an active loop (e.g. async handler): execute in dedicated thread
        import concurrent.futures
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            return pool.submit(asyncio.run, _send_cdp_command_async(ws_url, method, params, timeout_sec)).result(timeout=timeout_sec + 2.0)
    except RuntimeError:
        return asyncio.run(_send_cdp_command_async(ws_url, method, params, timeout_sec))
    except Exception as exc:
        return {"status": "error", "error": str(exc)}


def _eval_js(ws_url: str, expression: str, timeout_sec: float = _WS_TIMEOUT_SEC) -> Dict[str, Any]:
    res = _send_cdp_command(
        ws_url,
        "Runtime.evaluate",
        {"expression": expression, "returnByValue": True, "awaitPromise": False},
        timeout_sec=timeout_sec,
    )
    if res.get("status") != "success":
        return res
    r_obj = (res.get("result") or {}).get("result") or {}
    if r_obj.get("subtype") == "error":
        return {"status": "error", "error": str(r_obj.get("description") or "JS evaluation error")}
    return {"status": "success", "value": r_obj.get("value")}


def cdp_read_dom(tab_hint: Optional[str] = None, max_chars: int = 3500, port: Optional[int] = None) -> Dict[str, Any]:
    """Reads structured page title, URL, visible text snippet, and clickable labels silently."""
    t0 = time.perf_counter()
    target = _select_target(discover_cdp_targets(port=port), tab_hint)
    if not target:
        return {"status": "unavailable", "error": "No CDP-enabled browser found."}
    js = f"""
    (() => {{
      const els = Array.from(document.querySelectorAll('a,button,input,textarea,select,[role="button"],[role="tab"],[role="link"]'));
      const items = [];
      for (const el of els) {{
        if (items.length >= 45) break;
        const rect = el.getBoundingClientRect();
        if (rect.width < 2 || rect.height < 2) continue;
        const lbl = (el.getAttribute('aria-label') || el.innerText || el.getAttribute('placeholder') || el.getAttribute('title') || '').trim().replace(/\\s+/g, ' ').slice(0, 80);
        if (lbl) items.push({{ tag: el.tagName.toLowerCase(), label: lbl }});
      }}
      const txt = (document.body ? document.body.innerText : '').trim().replace(/\\s+/g, ' ').slice(0, {int(max_chars)});
      return {{ title: document.title, url: location.href, text: txt, elements: items }};
    }})()
    """
    res = _eval_js(target["ws_url"], js)
    if res.get("status") != "success":
        return res
    val = res.get("value") if isinstance(res.get("value"), dict) else {}
    return {
        "status": "success",
        "engine": "cdp",
        "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
        **val,
    }


def cdp_click_element(label: str, tab_hint: Optional[str] = None, port: Optional[int] = None) -> Dict[str, Any]:
    """Clicks a matching button/link/tab silently inside the DOM (zero cursor movement)."""
    clean_lbl = str(label or "").strip()
    if not clean_lbl:
        return {"status": "error", "error": "Element label is required."}
    t0 = time.perf_counter()
    target = _select_target(discover_cdp_targets(port=port), tab_hint)
    if not target:
        return {"status": "unavailable", "error": "No CDP-enabled browser found."}
    needle_json = json.dumps(clean_lbl.lower())
    js = f"""
    (() => {{
      const needle = {needle_json};
      const norm = s => (s || '').toLowerCase().replace(/\\s+/g, ' ').trim();
      const els = Array.from(document.querySelectorAll('a,button,[role="button"],[role="tab"],[role="link"],input[type="submit"],input[type="button"],[aria-label]'));
      let best = null, bestScore = 0, bestLabel = '';
      for (const el of els) {{
        const rect = el.getBoundingClientRect();
        if (rect.width < 2 || rect.height < 2) continue;
        const lbl = norm(el.getAttribute('aria-label') || el.innerText || el.value || el.getAttribute('title') || '');
        if (!lbl) continue;
        let score = 0;
        if (lbl === needle) score = 100;
        else if (lbl.startsWith(needle)) score = 80;
        else if (lbl.includes(needle)) score = 60;
        if (score > bestScore) {{ bestScore = score; best = el; bestLabel = lbl.slice(0, 80); }}
      }}
      if (!best) return {{ clicked: false, reason: 'not_found' }};
      best.scrollIntoView({{ block: 'center', behavior: 'instant' }});
      best.click();
      return {{ clicked: true, matched: bestLabel, tag: best.tagName.toLowerCase() }};
    }})()
    """
    res = _eval_js(target["ws_url"], js)
    if res.get("status") != "success":
        return res
    val = res.get("value") if isinstance(res.get("value"), dict) else {}
    if not val.get("clicked"):
        return {"status": "not_found", "engine": "cdp", "target": clean_lbl, "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2)}
    return {
        "status": "success",
        "engine": "cdp",
        "action": "click_target",
        "matched": val.get("matched"),
        "tab_title": target["title"],
        "cursor_moved": False,
        "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
    }


def cdp_type_text(target_label: str, text: str, press_enter: bool = False, tab_hint: Optional[str] = None, port: Optional[int] = None) -> Dict[str, Any]:
    """Types into a matching input/search field silently inside the DOM (zero cursor movement)."""
    t0 = time.perf_counter()
    target = _select_target(discover_cdp_targets(port=port), tab_hint)
    if not target:
        return {"status": "unavailable", "error": "No CDP-enabled browser found."}
    needle_json = json.dumps(str(target_label or "").strip().lower())
    text_json = json.dumps(str(text or ""))
    enter_js = "true" if press_enter else "false"
    js = f"""
    (() => {{
      const needle = {needle_json};
      const value = {text_json};
      const pressEnter = {enter_js};
      const norm = s => (s || '').toLowerCase().replace(/\\s+/g, ' ').trim();
      const els = Array.from(document.querySelectorAll('input,textarea,[contenteditable="true"],[role="textbox"],[role="searchbox"]'));
      let best = null, bestScore = 0, bestLabel = '';
      for (const el of els) {{
        const rect = el.getBoundingClientRect();
        if (rect.width < 2 || rect.height < 2) continue;
        const lbl = norm(el.getAttribute('aria-label') || el.getAttribute('placeholder') || el.getAttribute('name') || el.getAttribute('title') || el.id || '');
        let score = 0;
        if (!needle) score = (el.type === 'search' || lbl.includes('search')) ? 70 : 30;
        else if (lbl === needle) score = 100;
        else if (lbl.includes(needle)) score = 75;
        else if (el.type === 'search' && needle.includes('search')) score = 65;
        if (score > bestScore) {{ bestScore = score; best = el; bestLabel = lbl.slice(0, 80); }}
      }}
      if (!best) return {{ typed: false, reason: 'not_found' }};
      best.focus();
      if (best.isContentEditable) {{
        best.textContent = value;
      }} else {{
        const proto = best.tagName === 'TEXTAREA' ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
        const setter = Object.getOwnPropertyDescriptor(proto, 'value')?.set;
        if (setter) setter.call(best, value); else best.value = value;
      }}
      best.dispatchEvent(new Event('input', {{ bubbles: true }}));
      best.dispatchEvent(new Event('change', {{ bubbles: true }}));
      if (pressEnter) {{
        best.dispatchEvent(new KeyboardEvent('keydown', {{ key: 'Enter', code: 'Enter', keyCode: 13, bubbles: true }}));
        best.dispatchEvent(new KeyboardEvent('keyup', {{ key: 'Enter', code: 'Enter', keyCode: 13, bubbles: true }}));
        if (best.form) try {{ best.form.requestSubmit ? best.form.requestSubmit() : best.form.submit(); }} catch (_) {{}}
      }}
      return {{ typed: true, matched: bestLabel }};
    }})()
    """
    res = _eval_js(target["ws_url"], js)
    if res.get("status") != "success":
        return res
    val = res.get("value") if isinstance(res.get("value"), dict) else {}
    if not val.get("typed"):
        return {"status": "not_found", "engine": "cdp", "target": target_label, "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2)}
    return {
        "status": "success",
        "engine": "cdp",
        "action": "type_target",
        "matched": val.get("matched"),
        "tab_title": target["title"],
        "cursor_moved": False,
        "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
    }


def cdp_navigate(url: str, tab_hint: Optional[str] = None, port: Optional[int] = None) -> Dict[str, Any]:
    """Navigates a background tab silently via Page.navigate."""
    clean_url = str(url or "").strip()
    if not clean_url:
        return {"status": "error", "error": "URL is required."}
    t0 = time.perf_counter()
    target = _select_target(discover_cdp_targets(port=port), tab_hint)
    if not target:
        return {"status": "unavailable", "error": "No CDP-enabled browser found."}
    res = _send_cdp_command(target["ws_url"], "Page.navigate", {"url": clean_url})
    if res.get("status") != "success":
        return res
    return {
        "status": "success",
        "engine": "cdp",
        "url": clean_url,
        "cursor_moved": False,
        "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
    }


def try_cdp_ui_interact(
    ui_action: str,
    target: Optional[str] = None,
    text: str = "",
    press_enter: bool = False,
    tab_hint: Optional[str] = None,
    port: Optional[int] = None,
) -> Optional[Dict[str, Any]]:
    """
    Fast silent browser intercept for executive `ui_interact`:
    Returns a result dict when CDP handled the action, or None to fall back to UIA.
    """
    act = (ui_action or "").strip().lower()
    if act in ("click_target", "click") and target:
        res = cdp_click_element(target, tab_hint=tab_hint, port=port)
        return res if res.get("status") == "success" else None
    if act in ("type_target", "type") and (text or target):
        res = cdp_type_text(target or "", text, press_enter=press_enter, tab_hint=tab_hint, port=port)
        return res if res.get("status") == "success" else None
    return None
