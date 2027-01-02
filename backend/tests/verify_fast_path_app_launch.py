import unittest
from unittest.mock import patch

from backend.core import fast_path_router, gesture_pilot, visual_inspector


class TestFastPathAppLaunchPriority(unittest.TestCase):
    def test_open_camera_launches_app_instead_of_inspect_webcam(self) -> None:
        with (
            patch.object(fast_path_router, "match_semantic_intent", return_value=("inspect_webcam", 0.77)),
            patch.object(fast_path_router, "find_best_app_match", side_effect=lambda q, _m: (q, {"display_name": "Camera"}) if q == "camera" else None),
            patch.object(fast_path_router, "launch_app", return_value={"status": "success", "app": "Camera"}) as mock_launch,
            patch.object(visual_inspector, "inspect_webcam_on_demand") as mock_webcam,
        ):
            res = fast_path_router.try_fast_path_os_dispatch("open camera")
        self.assertIsNotNone(res)
        self.assertEqual(res["action"], "launch_app")
        mock_launch.assert_called_once_with("camera")
        mock_webcam.assert_not_called()

    def test_open_camera_app_and_launch_camera_skip_gesture_off(self) -> None:
        for prompt in ("open camera app", "launch camera", "start camera"):
            with (
                patch.object(fast_path_router, "match_semantic_intent", return_value=("gesture_off", 0.62)),
                patch.object(fast_path_router, "find_best_app_match", side_effect=lambda q, _m: (q, {"display_name": "Camera"}) if q == "camera" else None),
                patch.object(fast_path_router, "launch_app", return_value={"status": "success", "app": "Camera"}),
                patch.object(gesture_pilot, "stop_gesture_mode") as mock_stop,
            ):
                res = fast_path_router.try_fast_path_os_dispatch(prompt)
            self.assertEqual(res["action"], "launch_app", msg=prompt)
            mock_stop.assert_not_called()

    def test_unknown_open_command_never_triggers_webcam_or_gesture_off(self) -> None:
        with (
            patch.object(fast_path_router, "match_semantic_intent", return_value=("inspect_webcam", 0.77)),
            patch.object(fast_path_router, "find_best_app_match", return_value=None),
            patch.object(visual_inspector, "inspect_webcam_on_demand") as mock_webcam,
        ):
            self.assertIsNone(fast_path_router.try_fast_path_os_dispatch("open someunknownapp"))
            mock_webcam.assert_not_called()

        with (
            patch.object(fast_path_router, "match_semantic_intent", return_value=("gesture_off", 0.62)),
            patch.object(fast_path_router, "find_best_app_match", return_value=None),
            patch.object(gesture_pilot, "stop_gesture_mode") as mock_stop,
        ):
            self.assertIsNone(fast_path_router.try_fast_path_os_dispatch("launch someunknownapp"))
            mock_stop.assert_not_called()

    def test_chained_command_falls_through_to_tier2(self) -> None:
        with (
            patch.object(fast_path_router, "match_semantic_intent", return_value=None),
            patch.object(fast_path_router, "launch_app") as mock_launch,
        ):
            self.assertIsNone(fast_path_router.try_fast_path_os_dispatch("open spotify and play music"))
            mock_launch.assert_not_called()

    def test_explicit_webcam_inspect_and_gesture_off_still_work(self) -> None:
        with (
            patch.object(fast_path_router, "match_semantic_intent", return_value=("inspect_webcam", 0.84)),
            patch.object(visual_inspector, "inspect_webcam_on_demand", return_value={"reply": "a coffee mug"}),
        ):
            res = fast_path_router.try_fast_path_os_dispatch("look through my camera what am i holding")
        self.assertEqual(res["action"], "inspect_webcam")

        with (
            patch.object(fast_path_router, "match_semantic_intent", return_value=("gesture_off", 0.81)),
            patch.object(gesture_pilot, "stop_gesture_mode", return_value={"message": "stopped"}),
        ):
            res = fast_path_router.try_fast_path_os_dispatch("turn off hand gesture mode")
        self.assertEqual(res["action"], "gesture_off")


if __name__ == "__main__":
    unittest.main()
