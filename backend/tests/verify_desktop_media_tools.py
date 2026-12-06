"""
Verification Suite for General Windows Desktop UI Automation (`inspect_desktop_ui`, `gui_computer_use`)
and Bundled FFmpeg Media Editing (`media_edit`).
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.core.agent_tools import dispatch_tool, get_tool_schemas
from backend.core.media_tools import resolve_ffmpeg_executable


def test_tool_schemas_and_frontier_parity() -> None:
    ft = get_tool_schemas("frontier")
    assert len(ft) == 14, f"Expected 14 tools in frontier schema, got {len(ft)}"

    fp_names = {t["name"] for t in get_tool_schemas("frontier_pro")}
    full_names = {t["name"] for t in get_tool_schemas("full")}
    expected = {"inspect_desktop_ui", "gui_computer_use", "desktop_type", "desktop_hotkey", "media_edit"}
    assert expected.issubset(fp_names), f"Missing from frontier_pro: {expected - fp_names}"
    assert expected.issubset(full_names), f"Missing from full: {expected - full_names}"
    print("-> PASS: frontier (14), frontier_pro, and full schemas expose desktop UI + media_edit cleanly.")


def test_inspect_desktop_ui() -> None:
    if os.name != "nt":
        print("-> SKIP: Windows UIA inspection skipped on non-Windows host.")
        return
    res = dispatch_tool("inspect_desktop_ui", {"limit": 12}, {"project_name": "desktop_ui_test"})
    assert res.get("status") in ("success", "ok") or "elements" in res, f"Unexpected inspect_desktop_ui output: {res}"
    print(f"-> PASS: inspect_desktop_ui queried Windows UIA tree (window={res.get('window_name')!r}, elements={len(res.get('elements') or [])}).")


def test_media_edit_e2e() -> None:
    ff = resolve_ffmpeg_executable()
    if not ff:
        print("-> SKIP: ffmpeg/imageio_ffmpeg unavailable in this environment.")
        return

    tmp_dir = Path(tempfile.mkdtemp(prefix="unleash_media_test_"))
    try:
        src = tmp_dir / "sample.mp4"
        cflags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
        gen = subprocess.run(
            [ff, "-y", "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc=duration=2:size=640x360:rate=15", "-c:v", "libx264", "-pix_fmt", "yuv420p", str(src)],
            capture_output=True,
            text=True,
            timeout=30.0,
            creationflags=cflags,
        )
        assert gen.returncode == 0 and src.exists(), f"Failed generating synthetic test MP4: {gen.stderr}"

        ctx = {"project_name": "media_test"}

        # 1. Probe
        p_res = dispatch_tool("media_edit", {"operation": "probe", "input_path": str(src)}, ctx)
        assert p_res.get("status") == "success", p_res
        assert p_res.get("width") == 640 and p_res.get("height") == 360, p_res
        assert 1.5 <= float(p_res.get("duration_sec", 0)) <= 2.5, p_res

        # 2. Trim 0 -> 1s
        t_out = tmp_dir / "trimmed.mp4"
        t_res = dispatch_tool("media_edit", {"operation": "trim", "input_path": str(src), "output_path": str(t_out), "start_sec": 0, "duration_sec": 1}, ctx)
        assert t_res.get("status") == "success" and t_out.exists(), t_res
        assert 0.7 <= float(t_res["media_info"]["duration_sec"]) <= 1.3, t_res

        # 3. Crop to 9:16 vertical Reel (height 360 -> width ~202)
        v_out = tmp_dir / "reel_vertical.mp4"
        v_res = dispatch_tool("media_edit", {"operation": "crop_vertical", "input_path": str(src), "output_path": str(v_out)}, ctx)
        assert v_res.get("status") == "success" and v_out.exists(), v_res
        assert v_res["media_info"]["width"] < v_res["media_info"]["height"], v_res

        # 4. Speed 2.0x
        s_out = tmp_dir / "fast.mp4"
        s_res = dispatch_tool("media_edit", {"operation": "speed", "input_path": str(src), "output_path": str(s_out), "speed_factor": 2.0}, ctx)
        assert s_res.get("status") == "success" and s_out.exists(), s_res
        assert float(s_res["media_info"]["duration_sec"]) <= 1.3, s_res

        # 5. Path safety check
        bad_path = r"C:\Windows\System32\nope.mp4" if os.name == "nt" else "/etc/nope.mp4"
        blocked = False
        try:
            dispatch_tool("media_edit", {"operation": "probe", "input_path": bad_path}, ctx)
        except PermissionError:
            blocked = True
        assert blocked, f"Protected OS path {bad_path} was NOT blocked!"

        print("-> PASS: media_edit probe, trim, crop_vertical (9:16), speed (2.0x), and OS path guard verified.")
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


if __name__ == "__main__":
    test_tool_schemas_and_frontier_parity()
    test_inspect_desktop_ui()
    test_media_edit_e2e()
    print("\nALL DESKTOP UI & MEDIA EDIT TOOL VERIFICATIONS PASSED!")
