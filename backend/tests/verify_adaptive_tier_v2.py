import json
import os
import subprocess
import unittest
from unittest.mock import patch

from backend.core import adaptive_tier as at


class TestAdaptiveTierV2(unittest.TestCase):
    def setUp(self) -> None:
        at.clear_gpu_headroom_cache()
        at._PARAM_PROFILE_CACHE.clear()

    def test_multi_gpu_nvidia_aggregation(self) -> None:
        stdout = (
            "Tesla T4, 15360, 14000, 1360\n"
            "Tesla T4, 15360, 14500, 860\n"
        )
        with patch("backend.core.adaptive_tier.subprocess.run", return_value=subprocess.CompletedProcess([], 0, stdout=stdout, stderr="")):
            hd = at.get_realtime_gpu_headroom_mb()
        self.assertTrue(hd["has_gpu"])
        self.assertEqual(hd["gpu_vendor"], "nvidia")
        self.assertEqual(hd["gpu_count"], 2)
        self.assertEqual(hd["vram_total_gb"], 30.0)
        self.assertIn("2x", hd["gpu_name"])
        self.assertEqual(hd["dynamic_context_window"], 32768)

    def test_amd_rocm_fallback(self) -> None:
        rocm_json = json.dumps({
            "card0": {
                "Card series": "Radeon RX 7900 XTX",
                "VRAM Total Memory (B)": str(24 * 1024 ** 3),
                "VRAM Total Used Memory (B)": str(4 * 1024 ** 3),
            }
        })

        def fake_run(cmd, **_kwargs):
            if cmd[0] == "nvidia-smi":
                raise FileNotFoundError("no nvidia-smi")
            if cmd[0] == "rocm-smi":
                return subprocess.CompletedProcess(cmd, 0, stdout=rocm_json, stderr="")
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="")

        with patch("backend.core.adaptive_tier.subprocess.run", side_effect=fake_run):
            hd = at.get_realtime_gpu_headroom_mb()
        self.assertTrue(hd["has_gpu"])
        self.assertEqual(hd["gpu_vendor"], "amd")
        self.assertEqual(hd["source"], "rocm-smi")
        self.assertEqual(hd["vram_total_gb"], 24.0)
        self.assertEqual(hd["vram_free_gb"], 20.0)

    def test_apple_silicon_fallback(self) -> None:
        def fake_run(cmd, **_kwargs):
            if cmd[0] in ("nvidia-smi", "rocm-smi"):
                raise FileNotFoundError("not installed")
            if cmd == ["sysctl", "-n", "hw.memsize"]:
                return subprocess.CompletedProcess(cmd, 0, stdout=str(32 * 1024 ** 3), stderr="")
            if cmd == ["sysctl", "-n", "machdep.cpu.brand_string"]:
                return subprocess.CompletedProcess(cmd, 0, stdout="Apple M3 Max", stderr="")
            if cmd == ["sysctl", "-n", "iogpu.wired_limit_mb"]:
                return subprocess.CompletedProcess(cmd, 0, stdout="24576", stderr="")
            if cmd == ["vm_stat"]:
                vm = (
                    "Mach Virtual Memory Statistics: (page size of 16384 bytes)\n"
                    "Pages free: 500000.\n"
                    "Pages inactive: 400000.\n"
                )
                return subprocess.CompletedProcess(cmd, 0, stdout=vm, stderr="")
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="")

        with (
            patch("backend.core.adaptive_tier.platform.system", return_value="Darwin"),
            patch("backend.core.adaptive_tier.platform.machine", return_value="arm64"),
            patch("backend.core.adaptive_tier.subprocess.run", side_effect=fake_run),
        ):
            hd = at.get_realtime_gpu_headroom_mb()
        self.assertTrue(hd["has_gpu"])
        self.assertEqual(hd["gpu_vendor"], "apple")
        self.assertTrue(hd["is_unified_memory"])
        self.assertEqual(hd["source"], "apple-silicon")
        self.assertEqual(hd["vram_total_gb"], 24.0)

    def test_ttl_cache_reuses_snapshot(self) -> None:
        stdout = "NVIDIA GeForce RTX 3050 6GB Laptop GPU, 6144, 5200, 944\n"
        with patch("backend.core.adaptive_tier.subprocess.run", return_value=subprocess.CompletedProcess([], 0, stdout=stdout, stderr="")) as mock_run:
            h1 = at.get_realtime_gpu_headroom_mb(cache_ttl_s=60.0)
            h2 = at.get_realtime_gpu_headroom_mb(cache_ttl_s=60.0)
            self.assertEqual(h1["free_mb"], h2["free_mb"])
            self.assertEqual(mock_run.call_count, 1)

    def test_quantization_and_fp16_guard(self) -> None:
        self.assertEqual(at.infer_quantization("qwen3:8b-q4_K_M"), "q4")
        self.assertEqual(at.infer_quantization("qwen3:8b-fp16"), "fp16")
        small = at.estimate_model_memory_gb(8.0, "q4", 4096)
        large = at.estimate_model_memory_gb(8.0, "q4", 32768)
        self.assertGreater(large["kv_cache_gb"], small["kv_cache_gb"] * 5)

        stdout = "NVIDIA GeForce RTX 3050 6GB Laptop GPU, 6144, 4800, 1344\n"
        with (
            patch("backend.core.adaptive_tier.subprocess.run", return_value=subprocess.CompletedProcess([], 0, stdout=stdout, stderr="")),
            patch("backend.core.adaptive_tier._query_ollama_model_info", return_value={"param_billions": 8.0, "quantization_level": "F16", "trained_max_ctx": 32768}),
        ):
            res = at.resolve_ollama_num_ctx("qwen3:8b-fp16", requested_ctx=6144)
        self.assertTrue(res["offload_required"])
        self.assertTrue(res["memory_clamped"])
        self.assertEqual(res["allocated_ctx"], 2048)

    def test_extensible_cloud_hints_env(self) -> None:
        with patch.dict(os.environ, {"UNLEASH_EXTRA_CLOUD_HINTS": "acme-cloud"}):
            prof = at.get_model_parameter_profile("my-acme-cloud-v2")
        self.assertTrue(prof["is_cloud"])
        self.assertEqual(prof["param_tier"], "frontier")

        # Ensure famous local models stay local
        with patch("backend.core.adaptive_tier._query_ollama_model_info", return_value={"param_billions": 7.0, "quantization_level": "Q4_K_M", "trained_max_ctx": 32768}):
            local_prof = at.get_model_parameter_profile("mistral:7b")
        self.assertFalse(local_prof["is_cloud"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
