"""
Interactive Study & Research Dashboard Engine.

Allows LLMs (across Studio Chat, Agentic Loop, Voice, and Dynamic Island) to autonomously
render multi-panel visual dashboards (KPI metrics, SVG bar/progress charts, study cards,
step diagrams, and resource links) whenever visual structure helps the user.
"""

from __future__ import annotations

import html
import json
import os
from pathlib import Path
import re
import time
import urllib.request
import uuid
from typing import Any, Dict, List, Optional, Tuple

DASHBOARD_DIR = Path(__file__).resolve().parent.parent / "data" / "dashboards"
DASHBOARD_DIR.mkdir(parents=True, exist_ok=True)


def _sanitize_freeform_html(raw_html: Any, strip_external: bool = True) -> Optional[str]:
    """Validates freeform HTML output and strips external CDN links so it runs cleanly offline."""
    if not isinstance(raw_html, str):
        return None
    txt = raw_html.strip()
    if len(txt) < 60:
        return None
    low = txt.lower()
    if not any(tag in low for tag in ("<html", "<body", "<div", "<section", "<main", "<svg", "<style")):
        return None
    # Guard against truncated scripts or broken half-written tags
    if low.count("<script") > low.count("</script>"):
        return None
    if low.count("<style") > low.count("</style>"):
        return None
    if strip_external:
        txt = re.sub(
            r'<script[^>]+src\s*=\s*["\']https?://[^"\']+["\'][^>]*>\s*</script>',
            "",
            txt,
            flags=re.IGNORECASE,
        )
        txt = re.sub(
            r'<link[^>]+href\s*=\s*["\']https?://[^"\']+["\'][^>]*/?>',
            "",
            txt,
            flags=re.IGNORECASE,
        )
    return txt.strip()[:250_000]


def _normalize_dashboard_spec(raw: Dict[str, Any]) -> Dict[str, Any]:
    """Sanitizes and normalizes any partial/complete LLM dashboard spec cleanly."""
    if not isinstance(raw, dict):
        raw = {}

    dash_id = str(raw.get("id") or f"dash_{uuid.uuid4().hex[:10]}")
    title = str(raw.get("title") or "Interactive Study & Research Canvas").strip()[:140]
    subtitle = str(raw.get("subtitle") or "").strip()[:220]
    category = str(raw.get("category") or "study").strip().lower()[:32]

    metrics: List[Dict[str, str]] = []
    for m in (raw.get("metrics") or [])[:6]:
        if isinstance(m, dict) and (m.get("label") or m.get("value")):
            metrics.append({
                "label": str(m.get("label") or "")[:60],
                "value": str(m.get("value") or "")[:40],
                "note": str(m.get("note") or "")[:80],
            })

    charts: List[Dict[str, Any]] = []
    for c in (raw.get("charts") or [])[:4]:
        if not isinstance(c, dict):
            continue
        labels = [str(x)[:36] for x in (c.get("labels") or [])[:12]]
        vals: List[float] = []
        for v in (c.get("values") or [])[:len(labels)]:
            try:
                vals.append(float(v))
            except Exception:
                vals.append(0.0)
        if labels and vals:
            charts.append({
                "title": str(c.get("title") or "Comparison")[:80],
                "type": "progress" if str(c.get("type")).lower() == "progress" else "bar",
                "labels": labels[:len(vals)],
                "values": vals[:len(labels)],
                "unit": str(c.get("unit") or "")[:16],
            })

    cards: List[Dict[str, Any]] = []
    for card in (raw.get("cards") or [])[:8]:
        if not isinstance(card, dict):
            continue
        bullets = [str(b)[:240] for b in (card.get("bullets") or [])[:6] if str(b).strip()]
        cards.append({
            "title": str(card.get("title") or "Key Concept")[:90],
            "badge": str(card.get("badge") or "")[:32],
            "body": str(card.get("body") or "")[:600],
            "bullets": bullets,
        })

    steps: List[Dict[str, str]] = []
    for idx, st in enumerate((raw.get("steps") or [])[:8], start=1):
        if isinstance(st, dict):
            steps.append({
                "step": str(st.get("step") or f"Step {idx}")[:64],
                "detail": str(st.get("detail") or "")[:240],
            })
        elif isinstance(st, str) and st.strip():
            steps.append({"step": f"Step {idx}", "detail": st.strip()[:240]})

    links: List[Dict[str, str]] = []
    for lk in (raw.get("links") or [])[:6]:
        if isinstance(lk, dict) and lk.get("url"):
            u = str(lk["url"]).strip()
            if u.startswith(("http://", "https://")):
                links.append({
                    "label": str(lk.get("label") or u)[:80],
                    "url": u[:300],
                    "type": str(lk.get("type") or "ref")[:20],
                })

    custom_html = _sanitize_freeform_html(raw.get("custom_html") or raw.get("html") or "")
    mode = "freeform_html" if custom_html else "structured"

    out: Dict[str, Any] = {
        "id": dash_id,
        "created_at": raw.get("created_at") or time.time(),
        "title": title,
        "subtitle": subtitle,
        "category": category,
        "mode": mode,
        "metrics": metrics,
        "charts": charts,
        "cards": cards,
        "steps": steps,
        "links": links,
    }
    if custom_html:
        out["custom_html"] = custom_html
    return out


def save_dashboard_spec(raw_spec: Dict[str, Any]) -> Dict[str, Any]:
    """Validates and persists a dashboard JSON spec, pruning old artifacts cleanly."""
    DASHBOARD_DIR.mkdir(parents=True, exist_ok=True)
    spec = _normalize_dashboard_spec(raw_spec)
    out_path = DASHBOARD_DIR / f"{spec['id']}.json"
    out_path.write_text(json.dumps(spec, ensure_ascii=False, indent=2), encoding="utf-8")

    # Keep workspace tidy (retain most recent 40 dashboards)
    try:
        files = sorted(DASHBOARD_DIR.glob("dash_*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
        for stale in files[40:]:
            stale.unlink(missing_ok=True)
    except Exception:
        pass
    return spec


def get_dashboard_spec(dash_id: str) -> Optional[Dict[str, Any]]:
    safe_id = re.sub(r"[^a-zA-Z0-9_-]", "", str(dash_id or ""))
    if not safe_id:
        return None
    target = DASHBOARD_DIR / f"{safe_id}.json"
    if not target.exists():
        return None
    try:
        return json.loads(target.read_text(encoding="utf-8"))
    except Exception:
        return None


def extract_dashboard_from_text(text: str) -> Tuple[str, Optional[Dict[str, Any]]]:
    """
    Extracts an LLM-emitted ```dashboard { ... } ``` or ```dashboard-html ... ``` block from prose reply.
    Returns `(cleaned_reply_text, parsed_dashboard_dict_or_None)`.
    """
    raw = text or ""
    html_pattern = re.compile(r"```dashboard-html\s*([\s\S]*?)```", re.IGNORECASE)
    html_match = html_pattern.search(raw)
    if html_match:
        clean_html = _sanitize_freeform_html(html_match.group(1))
        if clean_html:
            cleaned = (raw[:html_match.start()] + raw[html_match.end():]).strip()
            title_match = re.search(r"<title[^>]*>(.*?)</title>", clean_html, re.IGNORECASE | re.DOTALL)
            t_str = html.unescape(title_match.group(1).strip()) if title_match else "Interactive AI Canvas"
            return cleaned, {"title": t_str[:140], "category": "interactive", "custom_html": clean_html}

    pattern = re.compile(r"```dashboard\s*([\s\S]*?)```", re.IGNORECASE)
    match = pattern.search(raw)
    if not match:
        return raw, None

    json_blob = match.group(1).strip()
    parsed: Optional[Dict[str, Any]] = None
    try:
        parsed = json.loads(json_blob)
    except Exception:
        # Attempt tolerant extraction between outer braces
        s_i = json_blob.find("{")
        e_i = json_blob.rfind("}")
        if s_i != -1 and e_i > s_i:
            try:
                parsed = json.loads(json_blob[s_i:e_i + 1])
            except Exception:
                parsed = None

    if not isinstance(parsed, dict) or not any(
        k in parsed for k in ("title", "cards", "metrics", "charts", "steps", "html", "custom_html")
    ):
        return raw, None

    cleaned = (raw[:match.start()] + raw[match.end():]).strip()
    return cleaned, parsed


def _resolve_dashboard_model(ollama_base_url: str, requested_model: Optional[str] = None) -> str:
    """Respects the active requested chat model (including QLoRA) without swapping VRAM unless missing/non-chat."""
    env_m = (os.environ.get("UNLEASH_DASHBOARD_MODEL") or "").strip()
    if env_m:
        return env_m

    req = (requested_model or "").strip()
    if req and not any(tok in req.lower() for tok in ("embed", "moondream", "llava", "bakllava")):
        return req

    try:
        r = urllib.request.urlopen(f"{ollama_base_url}/api/tags", timeout=2.0)
        names = [m.get("name", "") for m in json.loads(r.read().decode("utf-8")).get("models", []) if m.get("name")]
        candidates = [n for n in names if not any(bad in n.lower() for bad in ("embed", "moondream", "llava", "bakllava"))]
        preferred_order = ("qwen2.5", "mistral", "llama3.1", "llama3", "dolphin3", "gemma2", "unleash:latest", "unleash")
        for pref in preferred_order:
            for n in candidates:
                if pref in n.lower() and "qlora" not in n.lower():
                    return n
        if candidates:
            return candidates[0]
    except Exception:
        pass
    return req or "unleash-qlora:latest"


def _parse_json_lenient(raw_text: str) -> Optional[Dict[str, Any]]:
    """Parses JSON from LLM output, recovering valid top-level panels even if truncated at max tokens."""
    txt = (raw_text or "").strip()
    s_i = txt.find("{")
    if s_i == -1:
        return None
    candidate = txt[s_i:]
    e_i = candidate.rfind("}")
    if e_i > 0:
        try:
            obj = json.loads(candidate[:e_i + 1])
            if isinstance(obj, dict):
                return obj
        except Exception:
            pass

    # If response was truncated before final closing braces, trim partial trailing item and close open scopes
    stack: List[str] = []
    in_str = False
    esc = False
    last_safe = -1
    for i, ch in enumerate(candidate):
        if esc:
            esc = False
            continue
        if ch == "\\" and in_str:
            esc = True
            continue
        if ch == '"':
            in_str = not in_str
            continue
        if in_str:
            continue
        if ch in "{[":
            stack.append("}" if ch == "{" else "]")
        elif ch in "}]":
            if stack:
                stack.pop()
            if stack and stack[-1] == "}":
                last_safe = i
        elif ch == "," and len(stack) >= 2:
            last_safe = i

    if last_safe > 0:
        clipped = candidate[:last_safe].rstrip(", \t\r\n")
        rem_stack: List[str] = []
        in_str = False
        esc = False
        for ch in clipped:
            if esc:
                esc = False
                continue
            if ch == "\\" and in_str:
                esc = True
                continue
            if ch == '"':
                in_str = not in_str
                continue
            if in_str:
                continue
            if ch == "{":
                rem_stack.append("}")
            elif ch == "[":
                rem_stack.append("]")
            elif ch in "}]" and rem_stack:
                rem_stack.pop()
        repaired = clipped + "".join(reversed(rem_stack))
        try:
            obj = json.loads(repaired)
            if isinstance(obj, dict):
                return obj
        except Exception:
            pass
    return None


def _extract_freeform_payload(raw_out: str, fallback_title: str) -> Optional[Dict[str, Any]]:
    """Extracts either JSON {title, html} or raw HTML/fragment from a capable model response."""
    txt = (raw_out or "").strip()
    if not txt:
        return None
    parsed = _parse_json_lenient(txt)
    if isinstance(parsed, dict):
        html_blob = _sanitize_freeform_html(parsed.get("html") or parsed.get("custom_html"))
        if html_blob:
            return {
                "title": str(parsed.get("title") or fallback_title)[:140],
                "subtitle": str(parsed.get("subtitle") or "Interactive AI Canvas")[:220],
                "category": str(parsed.get("category") or "interactive")[:32],
                "custom_html": html_blob,
            }
    fence = re.search(r"```(?:html|dashboard-html)?\s*([\s\S]*?)```", txt, re.IGNORECASE)
    html_candidate = fence.group(1).strip() if fence else txt
    clean_html = _sanitize_freeform_html(html_candidate)
    if clean_html:
        title_match = re.search(r"<title[^>]*>(.*?)</title>", clean_html, re.IGNORECASE | re.DOTALL)
        t_str = html.unescape(title_match.group(1).strip()) if title_match else fallback_title
        return {
            "title": str(t_str)[:140],
            "subtitle": "Interactive Freeform Canvas",
            "category": "interactive",
            "custom_html": clean_html,
        }
    return None


def _can_model_use_freeform(model_name: Optional[str]) -> Dict[str, Any]:
    """Queries adaptive_tier.resolve_dashboard_generation_mode cleanly with safe fallback."""
    try:
        from backend.core.adaptive_tier import resolve_dashboard_generation_mode
        return resolve_dashboard_generation_mode(model_name=model_name)
    except Exception:
        return {"mode": "structured", "reason": "Adaptive tier unavailable"}


def generate_dashboard_for_topic(prompt: str, model: Optional[str] = None) -> Dict[str, Any]:
    """
    Capability-aware dashboard generator:
    - Capable Frontier / >=14B models get full freeform single-file HTML/CSS/JS freedom
      (custom diagrams, interactive quizzes/flashcards, comparison tables, charts, simulations),
      with automatic fallback to structured JSON if validation fails.
    - Compact/Edge local models (<=8B) use the fast structured Obsidian JSON schema.
    """
    freeform_prompt = (
        "Design a custom, visually polished, interactive single-file HTML5 dashboard specifically tailored "
        "to the user's request. You have FULL layout freedom: choose whatever visual components serve the "
        "topic best (interactive SVG architecture/flow diagrams, comparison tables, clickable tabs, "
        "flashcards or self-check quizzes, live calculators/sliders, bar/line SVG charts, or structured cards).\n"
        "Requirements:\n"
        "- Completely self-contained zero-CDN HTML (inline <style> and vanilla <script> only — no external links).\n"
        "- Dark Obsidian palette (#090a0d background, #11131a surface cards, #232836 borders, #10b981 emerald & #60a5fa blue accents), responsive layout, readable typography.\n"
        "- Include a small 'Print / Save PDF' button in the header.\n"
        "- Output ONLY valid JSON: "
        '{"title": str, "subtitle": str, "category": str, "html": "<!doctype html>..."}\n'
    )

    sys_prompt = (
        "Generate an interactive multi-panel Study & Research Dashboard JSON for the user's topic. "
        "Output ONLY compact valid JSON with keys:\n"
        '{"title": str, "subtitle": str, "category": "study"|"research"|"comparison", '
        '"metrics": [{"label": str, "value": str, "note": str}], '
        '"charts": [{"title": str, "type": "bar", "labels": [str], "values": [number], "unit": str}], '
        '"cards": [{"title": str, "badge": str, "body": str, "bullets": [str]}], '
        '"steps": [{"step": str, "detail": str}]}.\n'
        "Keep text crisp: include 2-3 short metrics, 3 concise study cards (2-3 brief bullets each), "
        "and 3-4 short learning steps. Only include charts if numeric values are accurate (else []). "
        "Make cards clear, structured, and ideal for studying."
    )

    spec_dict: Optional[Dict[str, Any]] = None
    try:
        from backend.core.privacy_mode import is_frontier_allowed, is_frontier_mode
        req_m = (model or "").strip()
        is_req_cloud = False
        try:
            from backend.core.cloud_llm_client import is_cloud_model
            is_req_cloud = bool(is_cloud_model(req_m)) or any(t in req_m.lower() for t in ("gemini", "claude", "gpt-"))
        except Exception:
            is_req_cloud = any(t in req_m.lower() for t in ("gemini", "claude", "gpt-"))

        should_try_gemini = is_frontier_allowed() and (is_frontier_mode() or not req_m or is_req_cloud)
        if should_try_gemini:
            from backend.core.gemini_client import gemini_available, _call_gemini
            if gemini_available():
                dash_gate = _can_model_use_freeform(req_m or "gemini-2.5-flash")
                if dash_gate.get("mode") == "freeform_html":
                    out = _call_gemini(f"{freeform_prompt}\nUser Request: {prompt}")
                    ff = _extract_freeform_payload(out, fallback_title=prompt[:80])
                    if ff:
                        spec_dict = ff
                if spec_dict is None:
                    out = _call_gemini(f"{sys_prompt}\n\nTopic / Request: {prompt}")
                    parsed = _parse_json_lenient(out)
                    if isinstance(parsed, dict) and (parsed.get("cards") or parsed.get("metrics") or parsed.get("steps")):
                        spec_dict = parsed
    except Exception:
        spec_dict = None

    if spec_dict is None:
        try:
            from backend.core.paths import get_ollama_base_url
            base_url = get_ollama_base_url()
            target_m = _resolve_dashboard_model(base_url, requested_model=model)
            dash_gate = _can_model_use_freeform(target_m)
            dash_timeout = float(os.environ.get("UNLEASH_DASHBOARD_TIMEOUT_SEC", "90.0"))

            if dash_gate.get("mode") == "freeform_html":
                try:
                    ff_body = json.dumps({
                        "model": target_m,
                        "messages": [
                            {"role": "system", "content": freeform_prompt},
                            {"role": "user", "content": prompt},
                        ],
                        "stream": False,
                        "format": "json",
                        "keep_alive": "10m",
                        "options": {"temperature": 0.3, "num_predict": 2600, "repeat_penalty": 1.08},
                    }).encode("utf-8")
                    ff_req = urllib.request.Request(
                        f"{base_url}/api/chat",
                        data=ff_body,
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                    with urllib.request.urlopen(ff_req, timeout=max(dash_timeout, 120.0)) as ff_resp:
                        ff_data = json.loads(ff_resp.read().decode("utf-8"))
                        ff_txt = (ff_data.get("message") or {}).get("content", "")
                        ff_parsed = _extract_freeform_payload(ff_txt, fallback_title=prompt[:80])
                        if ff_parsed:
                            spec_dict = ff_parsed
                except Exception:
                    spec_dict = None

            if spec_dict is None:
                body = json.dumps({
                    "model": target_m,
                    "messages": [
                        {"role": "system", "content": sys_prompt},
                        {"role": "user", "content": prompt},
                    ],
                    "stream": False,
                    "format": "json",
                    "keep_alive": "10m",
                    "options": {"temperature": 0.2, "num_predict": 1200, "repeat_penalty": 1.12},
                }).encode("utf-8")
                req = urllib.request.Request(
                    f"{base_url}/api/chat",
                    data=body,
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=dash_timeout) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                    txt = (data.get("message") or {}).get("content", "")
                    parsed = _parse_json_lenient(txt)
                    if isinstance(parsed, dict) and (parsed.get("cards") or parsed.get("metrics") or parsed.get("steps")):
                        spec_dict = parsed
        except Exception:
            pass

    if not isinstance(spec_dict, dict):
        spec_dict = {
            "title": prompt[:80],
            "subtitle": "Interactive Study & Research Canvas",
            "category": "study",
            "cards": [{"title": "Topic Overview", "badge": "Note", "body": prompt, "bullets": []}],
        }

    saved = save_dashboard_spec(spec_dict)
    saved["dashboard_url"] = f"/api/dashboard/view/{saved['id']}"
    return saved


def render_dashboard_html(spec: Dict[str, Any]) -> str:
    """Renders either a capable model's bespoke freeform HTML canvas or the dark Obsidian structured canvas."""
    custom_html = spec.get("custom_html")
    if isinstance(custom_html, str) and custom_html.strip():
        clean = _sanitize_freeform_html(custom_html)
        if clean:
            low = clean.lower()
            if "<html" in low or "<!doctype" in low:
                return clean
            title_esc = html.escape(str(spec.get("title") or "Interactive Canvas"))
            return (
                f'<!doctype html><html lang="en"><head><meta charset="utf-8"/>'
                f'<meta name="viewport" content="width=device-width,initial-scale=1"/>'
                f'<title>{title_esc} — Unleash Canvas</title>'
                f'<style>body{{margin:0;padding:24px;background:#090a0d;color:#f1f5f9;font-family:Segoe UI,Inter,system-ui,sans-serif;}}</style>'
                f'</head><body>{clean}</body></html>'
            )

    title = html.escape(str(spec.get("title") or "Interactive Canvas"))
    subtitle = html.escape(str(spec.get("subtitle") or ""))
    cat = html.escape(str(spec.get("category") or "study").upper())

    metrics_html = ""
    if spec.get("metrics"):
        items = []
        for m in spec["metrics"]:
            items.append(
                f'<div class="kpi">'
                f'<div class="kpi-label">{html.escape(m.get("label",""))}</div>'
                f'<div class="kpi-val">{html.escape(m.get("value",""))}</div>'
                f'<div class="kpi-note">{html.escape(m.get("note",""))}</div>'
                f'</div>'
            )
        metrics_html = f'<section class="kpis">{"".join(items)}</section>'

    charts_html = ""
    if spec.get("charts"):
        c_blocks = []
        for ch in spec["charts"]:
            labels = ch.get("labels") or []
            values = ch.get("values") or []
            unit = html.escape(str(ch.get("unit") or ""))
            max_v = max([abs(float(v)) for v in values] or [1.0]) or 1.0
            bars = []
            for lbl, val in zip(labels, values):
                pct = max(4.0, min(100.0, (float(val) / max_v) * 100.0))
                bars.append(
                    f'<div class="bar-row">'
                    f'<div class="bar-lbl">{html.escape(str(lbl))}</div>'
                    f'<div class="bar-track"><div class="bar-fill" style="width:{pct:.1f}%"></div></div>'
                    f'<div class="bar-val">{html.escape(str(val))}{unit}</div>'
                    f'</div>'
                )
            c_blocks.append(
                f'<div class="panel"><h3>{html.escape(ch.get("title","Chart"))}</h3>{"".join(bars)}</div>'
            )
        charts_html = f'<section class="grid-2">{"".join(c_blocks)}</section>'

    steps_html = ""
    if spec.get("steps"):
        s_items = []
        for idx, st in enumerate(spec["steps"], start=1):
            s_items.append(
                f'<div class="step-pill">'
                f'<div class="step-num">{idx}</div>'
                f'<div><div class="step-t">{html.escape(st.get("step",""))}</div>'
                f'<div class="step-d">{html.escape(st.get("detail",""))}</div></div>'
                f'</div>'
            )
        steps_html = f'<section class="panel"><h3>Concept Flow / Roadmap</h3><div class="steps-row">{"".join(s_items)}</div></section>'

    cards_html = ""
    if spec.get("cards"):
        card_items = []
        for card in spec["cards"]:
            badge = f'<span class="badge">{html.escape(card["badge"])}</span>' if card.get("badge") else ""
            body = f'<p class="card-body">{html.escape(card["body"])}</p>' if card.get("body") else ""
            buls = "".join(f"<li>{html.escape(b)}</li>" for b in (card.get("bullets") or []))
            ul = f"<ul>{buls}</ul>" if buls else ""
            card_items.append(
                f'<div class="panel"><h3>{html.escape(card.get("title",""))} {badge}</h3>{body}{ul}</div>'
            )
        cards_html = f'<section class="grid-2">{"".join(card_items)}</section>'

    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8"/>
<meta name="viewport" content="width=device-width,initial-scale=1"/>
<title>{title} — Unleash Canvas</title>
<style>
  :root {{ --bg:#090a0d; --card:#11131a; --rim:#232836; --txt:#f1f5f9; --mut:#94a3b8; --acc:#10b981; --blue:#60a5fa; }}
  * {{ box-sizing:border-box; }}
  body {{ margin:0; padding:28px; background:var(--bg); color:var(--txt); font-family:Segoe UI,Inter,system-ui,sans-serif; }}
  .wrap {{ max-width:1160px; margin:0 auto; display:flex; flex-direction:column; gap:18px; }}
  header {{ display:flex; justify-content:space-between; align-items:flex-end; border-bottom:1px solid var(--rim); padding-bottom:14px; }}
  .cat {{ font-size:11px; letter-spacing:.12em; color:var(--acc); font-weight:700; margin-bottom:4px; }}
  h1 {{ margin:0; font-size:26px; font-weight:700; }}
  .sub {{ margin:4px 0 0; color:var(--mut); font-size:14px; }}
  .kpis {{ display:grid; grid-template-columns:repeat(auto-fit,minmax(190px,1fr)); gap:12px; }}
  .kpi,.panel {{ background:var(--card); border:1px solid var(--rim); border-radius:14px; padding:16px; }}
  .kpi-label {{ font-size:12px; color:var(--mut); }}
  .kpi-val {{ font-size:26px; font-weight:700; margin:4px 0; color:#fff; }}
  .kpi-note {{ font-size:12px; color:var(--acc); }}
  .grid-2 {{ display:grid; grid-template-columns:repeat(auto-fit,minmax(320px,1fr)); gap:14px; }}
  h3 {{ margin:0 0 12px; font-size:15px; display:flex; align-items:center; justify-content:space-between; gap:8px; }}
  .badge {{ font-size:11px; padding:2px 8px; border-radius:999px; background:#0f2922; color:var(--acc); border:1px solid #14532d; }}
  .card-body {{ margin:0 0 8px; color:#cbd5e1; font-size:13.5px; line-height:1.5; }}
  ul {{ margin:0; padding-left:18px; color:#cbd5e1; font-size:13.5px; line-height:1.6; }}
  .bar-row {{ display:grid; grid-template-columns:120px 1fr 64px; align-items:center; gap:10px; margin-bottom:9px; font-size:13px; }}
  .bar-lbl {{ color:#cbd5e1; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }}
  .bar-track {{ height:9px; border-radius:999px; background:#1b202c; overflow:hidden; }}
  .bar-fill {{ height:100%; border-radius:999px; background:linear-gradient(90deg,var(--blue),var(--acc)); }}
  .bar-val {{ text-align:right; color:var(--txt); font-weight:600; font-variant-numeric:tabular-nums; }}
  .steps-row {{ display:grid; grid-template-columns:repeat(auto-fit,minmax(210px,1fr)); gap:10px; }}
  .step-pill {{ display:flex; gap:10px; align-items:flex-start; background:#151923; border:1px solid var(--rim); border-radius:10px; padding:10px 12px; }}
  .step-num {{ width:24px; height:24px; border-radius:50%; background:#172554; color:var(--blue); display:flex; align-items:center; justify-content:center; font-weight:700; font-size:12px; flex-shrink:0; }}
  .step-t {{ font-weight:600; font-size:13px; }}
  .step-d {{ font-size:12.5px; color:var(--mut); margin-top:2px; line-height:1.4; }}
  button.print {{ background:#181c26; color:var(--txt); border:1px solid var(--rim); border-radius:8px; padding:7px 12px; cursor:pointer; font-size:12px; }}
  @media print {{ button.print {{ display:none; }} body {{ background:#fff; color:#000; }} .kpi,.panel {{ border-color:#ccc; }} }}
</style>
</head>
<body>
<div class="wrap">
  <header>
    <div>
      <div class="cat">{cat} DASHBOARD</div>
      <h1>{title}</h1>
      <div class="sub">{subtitle}</div>
    </div>
    <button class="print" onclick="window.print()">Print / Save PDF</button>
  </header>
  {metrics_html}
  {charts_html}
  {steps_html}
  {cards_html}
</div>
</body>
</html>"""
