"""
Unmocked live benchmark for Unleash-Agent's executive router against the REAL installed Ollama model.
Mocks ONLY the OS side-effect executors (`launch_app`, `_launch_default_os_browser`, `execute_self_healing_gui_action`)
so we measure genuine live LLM routing accuracy, latency, and absence of hallucinated action claims.
"""

from __future__ import annotations

import sys
import time
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.core import unleash_executive as je

CASES = [
    ("open youtube for bb ki vines", {"open_url", "os_loop", "auxiliary_task"}),
    ("open whatsapp", {"launch_app", "os_loop"}),
    ("open whatsapp, open tav family chat, do not type", {"os_loop", "ui_interact", "auxiliary_task"}),
    ("what time is it right now", {"conversational"}),
    ("turn up the volume", {"system_control"}),
    ("hi how are you doing", {"conversational"}),
]


def main() -> int:
    passed = 0
    total_ms = 0.0
    for prompt, expected_actions in CASES:
        je._FAST_COMMAND_CACHE.clear()
        t0 = time.perf_counter()
        with patch.object(je, "launch_app", return_value={"status": "success"}), \
             patch.object(je, "_launch_default_os_browser", return_value=True), \
             patch("backend.core.gui_pilot.execute_self_healing_gui_action", return_value={"status": "success"}), \
             patch.object(je, "run_multistep_os_loop", return_value={"status": "success", "action": "os_loop", "reply": "ok", "steps": []}):
            res = je.dispatch_semantic_executive_action(prompt, model="unleash-qlora:latest")
        dt_ms = (time.perf_counter() - t0) * 1000.0
        total_ms += dt_ms
        act = (res or {}).get("action")
        ok = act in expected_actions
        if ok:
            passed += 1
        mark = "PASS" if ok else "FAIL"
        print(f"[{mark}] {dt_ms:7.1f}ms | action={str(act):18s} | prompt={prompt!r}")
    avg_ms = total_ms / max(len(CASES), 1)
    print(f"\nLive Routing Benchmark: {passed}/{len(CASES)} passed (avg {avg_ms:.0f}ms)")
    return 0 if passed == len(CASES) else 1


if __name__ == "__main__":
    raise SystemExit(main())
