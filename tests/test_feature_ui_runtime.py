import json
import sys
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "python" / "aims_orbit_esp"))

from aims_orbit_next.aim_engine import (  # noqa: E402
    AimConfig, AimEngine, CameraFrame, CharacterFrame, FrameSnapshot, Vec3, config_to_dict,
)
from telemetry import parse_frame  # noqa: E402
from overlay import _configure_user32_window_api  # noqa: E402
from aims_orbit_next.external_runtime import ExternalFeatureRuntime  # noqa: E402


class FeatureProfileTests(unittest.TestCase):
    def setUp(self):
        self.now = time.monotonic()
        self.camera = CameraFrame(
            position=Vec3(0, 1.65, 0), forward=Vec3(0, 0, 1),
            right=Vec3(1, 0, 0), up=Vec3(0, 1, 0),
            vertical_fov_deg=60, width=1920, height=1080, sample_time=self.now,
        )
        self.actor = CharacterFrame(
            entity_id="target-1", position=Vec3(0.4, 0, 12),
            bones={"head": Vec3(0.4, 1.7, 12)}, is_enemy=True,
            is_alive=True, is_engaged=True, line_of_sight=True, sample_time=self.now,
            bone_velocities={"head": Vec3(1.0, 0.0, 0.0)},
            bone_accelerations={"head": Vec3(2.0, 0.0, 0.0)},
        )
        self.frame = FrameSnapshot(self.camera, [self.actor], self.now, 1)

    def test_ai_method_uses_selected_bone_velocity_and_acceleration(self):
        cfg = AimConfig(enabled=True, aim_method="aim_ai", target_bone="head",
                        ai_prediction_horizon_ms=100, ai_acceleration_weight=0.5,
                        ai_latency_compensation_ms=28.0,
                        ai_max_lead_m=3.0, fov_radius_deg=10)
        result = AimEngine().update(self.frame, cfg, 1 / 60)
        self.assertEqual(result.target_id, "target-1")
        # 100 ms flight horizon + 28 ms sample/transport compensation; with
        # confidence 1, weighted acceleration adds 0.5 * (1.0 m/s²) * t².
        self.assertAlmostEqual(result.target_world.x, 0.536192, places=4)

    def test_ai_prediction_lead_is_bounded(self):
        cfg = AimConfig(enabled=True, aim_method="aim_ai", target_bone="head",
                        ai_prediction_horizon_ms=250, ai_max_lead_m=0.05,
                        ai_acceleration_weight=1.0, fov_radius_deg=10)
        result = AimEngine().update(self.frame, cfg, 1 / 60)
        self.assertIsNotNone(result.target_world)
        original = self.actor.bones["head"].x
        self.assertLessEqual(abs(result.target_world.x - original), 0.050001)

    def test_profile_serializes_activation_and_ai_options(self):
        cfg = AimConfig(enabled=True, aim_method="aim_ai", activation_mode="toggle",
                        activation_key="F", ai_prediction_horizon_ms=125)
        payload = config_to_dict(cfg)
        self.assertEqual(payload["aim_method"], "aim_ai")
        self.assertEqual(payload["activation_mode"], "toggle")
        self.assertEqual(payload["activation_key"], "F")
        self.assertEqual(payload["ai_prediction_horizon_ms"], 125)
        self.assertEqual(payload["ai_latency_compensation_ms"], 0.0)
        self.assertEqual(payload["projectile_speed_mps"], 0.0)

    def test_invalid_activation_mode_rejected(self):
        with self.assertRaises(ValueError):
            AimConfig(activation_mode="sticky").validate()

    def test_invalid_aim_method_rejected(self):
        with self.assertRaises(ValueError):
            AimConfig(aim_method="magic").validate()

    def test_activation_inactive_preview_is_gated(self):
        cfg = AimConfig(enabled=True, activation_active=False)
        result = AimEngine().update(self.frame, cfg, 1 / 60)
        self.assertIsNone(result.target_id)
        self.assertEqual(result.reason, "Activation key is not active")


class EspTelemetryTests(unittest.TestCase):
    def test_unknown_team_flag_is_preserved(self):
        payload = {
            "type": "aims_frame", "pid": 123, "sequence": 10,
            "timestamp": time.time(), "screen_width": 1920,
            "screen_height": 1080, "camera_fov_deg": 60,
            "entities": [{"id": "unknown", "enemy": False, "team_known": False,
                          "alive": True, "distance_m": 10, "root": [950, 800]}],
        }
        frame = parse_frame(json.dumps(payload))
        self.assertFalse(frame.entities[0].team_known)

    def test_health_and_visibility_fields_parse(self):
        payload = {
            "type": "aims_frame", "pid": 123, "sequence": 9,
            "timestamp": time.time(), "screen_width": 1920,
            "screen_height": 1080, "camera_fov_deg": 60,
            "entities": [{
                "id": "enemy-a", "name": "Enemy", "enemy": True, "alive": True,
                "visible": False, "distance_m": 24.5, "root": [960, 800],
                "head": [960, 250], "bounds": [900, 220, 1020, 820],
                "bones": {"head": [960, 250]}, "health": 55, "health_max": 100,
            }],
        }
        frame = parse_frame(json.dumps(payload))
        actor = frame.entities[0]
        self.assertFalse(actor.visible)
        self.assertEqual(actor.health, 55.0)
        self.assertEqual(actor.health_max, 100.0)


class _FakeWin32Function:
    def __call__(self, *_args):
        return 1


class Win32OverlayApiTests(unittest.TestCase):
    def test_window_api_declares_pointer_safe_signatures(self):
        class FakeUser32:
            pass

        user32 = FakeUser32()
        names = ("GetWindowThreadProcessId", "IsWindowVisible", "IsIconic",
                 "GetClientRect", "ClientToScreen", "EnumWindows")
        for name in names:
            setattr(user32, name, _FakeWin32Function())

        callback_type = _configure_user32_window_api(user32)
        self.assertIsNotNone(callback_type)
        self.assertEqual(user32.GetWindowThreadProcessId.restype, __import__("ctypes").wintypes.DWORD)
        self.assertEqual(user32.IsWindowVisible.argtypes, [__import__("ctypes").wintypes.HWND])
        self.assertEqual(len(user32.EnumWindows.argtypes), 2)


class ExternalRuntimeStatusTests(unittest.TestCase):
    def test_terminal_stop_does_not_erase_failure_diagnostic(self):
        runtime = ExternalFeatureRuntime.__new__(ExternalFeatureRuntime)
        runtime.last_error = "External runtime failed: sample access violation"
        statuses = []
        runtime.status_callback = statuses.append

        runtime._notify("External runtime stopped.")

        self.assertEqual(runtime.last_error, "External runtime failed: sample access violation")
        self.assertEqual(statuses, ["External runtime stopped."])

    def test_new_status_clears_recovered_failure_diagnostic(self):
        runtime = ExternalFeatureRuntime.__new__(ExternalFeatureRuntime)
        runtime.last_error = "External runtime failed: sample access violation"
        runtime.status_callback = None
        runtime._notify("LIVE | PID 123 | frames 42")
        self.assertEqual(runtime.last_error, "")


class SourceContractTests(unittest.TestCase):
    def test_studio_has_dedicated_aim_ai_and_esp_tabs(self):
        source = (ROOT / "src" / "aim_assist_studio.py").read_text(encoding="utf-8")
        self.assertIn('text="Aim AI"', source)
        self.assertIn('text="ESP"', source)
        self.assertIn("_apply_game_settings", source)
        self.assertIn("_launch_esp_overlay", source)
        self.assertIn("load_dump_symbol_catalog", source)
        self.assertIn("self.dump_method_rvas.get", source)

    def test_live_los_option_is_disabled_until_a_verified_visibility_source_exists(self):
        source = (ROOT / "src" / "aim_assist_studio.py").read_text(encoding="utf-8")
        self.assertIn('los_option.state(["disabled"])', source)
        self.assertIn("Live LOS is not yet validated", source)

    def test_ui_does_not_advertise_unsupported_limb_bones(self):
        engine = (ROOT / "src" / "aims_orbit_next" / "aim_engine.py").read_text(encoding="utf-8")
        snapshot = (ROOT / "src" / "aims_orbit_next" / "external_snapshot.py").read_text(encoding="utf-8")
        self.assertIn('"head_top"', engine)
        self.assertNotIn('"left_hand"', engine)
        self.assertIn('result["head_top"] = candidate', snapshot)
        self.assertNotIn('"spine": points[chest_i]', snapshot)

    def test_external_runtime_receives_profiles_and_publishes_esp_frames(self):
        runtime = (ROOT / "src" / "aims_orbit_next" / "external_runtime.py").read_text(encoding="utf-8")
        ui = (ROOT / "src" / "aim_assist_studio.py").read_text(encoding="utf-8")
        self.assertIn("def _read_profile", runtime)
        self.assertIn("def _reload_profiles", runtime)
        self.assertIn("def _publish_esp", runtime)
        self.assertIn("self.socket.sendto(data, (self.udp_host, self.udp_port))", runtime)
        self.assertIn("ExternalFeatureRuntime(", ui)
        self.assertIn("aim_profile_path=self.profile_path", ui)
        self.assertIn('udp_port: int = 38631', runtime)

    def test_all_esp_controls_are_wired_to_external_profile_and_overlay(self):
        ui = (ROOT / "src" / "aim_assist_studio.py").read_text(encoding="utf-8")
        runtime = (ROOT / "src" / "aims_orbit_next" / "external_runtime.py").read_text(encoding="utf-8")
        overlay = (ROOT / "python" / "aims_orbit_esp" / "overlay.py").read_text(encoding="utf-8")
        keys = ("esp_enabled", "show_boxes", "show_glow", "show_skeleton", "show_names",
                "show_distance", "show_health", "show_tracers", "show_fov", "show_allies",
                "show_unclassified")
        for key in keys:
            self.assertIn(key, ui)
            self.assertIn(key, runtime)
            self.assertIn(key, overlay)

    def test_aim_controls_reach_external_aim_engine_and_mouse_backend(self):
        runtime = (ROOT / "src" / "aims_orbit_next" / "external_runtime.py").read_text(encoding="utf-8")
        engine = (ROOT / "src" / "aims_orbit_next" / "aim_engine.py").read_text(encoding="utf-8")
        for key in ("target_bone", "fov_radius_deg", "activation_mode", "activation_key",
                    "ai_prediction_horizon_ms", "ai_acceleration_weight", "ai_velocity_smoothing", "ai_max_lead_m",
                    "ai_latency_compensation_ms", "projectile_speed_mps", "projectile_gravity_mps2",
                    "correction_deadzone_deg", "mouse_counts_per_degree"):
            self.assertIn(key, engine + runtime)
        self.assertIn("self.aim_engine.update(frame, live_cfg, dt)", runtime)
        self.assertIn("input_backend.move_mouse(dx, dy)", runtime)
        self.assertIn('if cfg.aim_method == "aim_ai":', engine)

    def test_runtime_has_hold_toggle_and_per_bone_predictor(self):
        runtime = (ROOT / "src" / "aims_orbit_next" / "external_runtime.py").read_text(encoding="utf-8")
        engine = (ROOT / "src" / "aims_orbit_next" / "aim_engine.py").read_text(encoding="utf-8")
        motion = (ROOT / "src" / "aims_orbit_next" / "motion_estimation.py").read_text(encoding="utf-8")
        self.assertIn('mode == "toggle"', runtime)
        self.assertIn('mode == "hold"', runtime)
        self.assertIn("bone_velocities", motion)
        self.assertIn("bone_accelerations", motion)
        self.assertIn("ai_prediction_horizon_ms", engine)
        self.assertIn("_predict_ai_point", engine)
        self.assertIn("ai_latency_compensation_ms", engine)
        self.assertIn("projectile_speed_mps", engine)
        self.assertIn("alpha-beta-gamma", motion)

    def test_external_runtime_has_bounded_transient_sample_recovery(self):
        runtime = (ROOT / "src" / "aims_orbit_next" / "external_runtime.py").read_text(encoding="utf-8")
        self.assertIn("consecutive_sample_errors", runtime)
        self.assertIn(">= 60", runtime)
        self.assertIn("Transient runtime sample error", runtime)

    def test_unknown_team_is_not_implicitly_aimed_and_has_neutral_esp_option(self):
        aim = (ROOT / "src" / "aims_orbit_next" / "aim_engine.py").read_text(encoding="utf-8")
        runtime = (ROOT / "src" / "aims_orbit_next" / "external_runtime.py").read_text(encoding="utf-8")
        overlay = (ROOT / "python" / "aims_orbit_esp" / "overlay.py").read_text(encoding="utf-8")
        self.assertIn("not actor.team_known", aim)
        self.assertIn("show_unclassified", runtime)
        self.assertIn("show_unclassified", overlay)

    def test_overlay_reports_waiting_stale_and_live_telemetry(self):
        overlay = (ROOT / "python" / "aims_orbit_esp" / "overlay.py").read_text(encoding="utf-8")
        self.assertIn("WAITING FOR LIVE TELEMETRY", overlay)
        self.assertIn("NO LIVE DATA", overlay)
        self.assertIn("ENTITIES {len(frame.entities)}", overlay)
        self.assertIn("self._telemetry_hz", overlay)

    def test_new_aim_priority_lock_and_smoothing_controls_are_wired(self):
        ui = (ROOT / "src" / "aim_assist_studio.py").read_text(encoding="utf-8")
        engine = (ROOT / "src" / "aims_orbit_next" / "aim_engine.py").read_text(encoding="utf-8")
        self.assertIn('"target_priority"', ui)
        self.assertIn('"smoothing_mode"', ui)
        self.assertIn('"lock_min_duration_ms"', ui)
        self.assertIn("_candidate_score", engine)
        self.assertIn("_critically_damped_axis", engine)
        self.assertIn("lock_min_duration_ms", engine)

    def test_external_velocity_is_marked_known_only_when_getter_resolves(self):
        snapshot = (ROOT / "src" / "aims_orbit_next" / "external_snapshot.py").read_text(encoding="utf-8")
        self.assertIn("velocity_known=self.velocity_field is not None", snapshot)

    def test_overlay_skeleton_draws_only_supported_semantic_edges(self):
        overlay = (ROOT / "python" / "aims_orbit_esp" / "overlay.py").read_text(encoding="utf-8")
        self.assertIn('("head_top", "head")', overlay)
        self.assertIn('("upper_chest", "chest")', overlay)
        self.assertNotIn('("upper_chest", "left_shoulder")', overlay)


if __name__ == "__main__":
    unittest.main(verbosity=2)
