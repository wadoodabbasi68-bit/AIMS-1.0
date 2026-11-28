import json
import sys
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from aims_orbit_next.aim_engine import (  # noqa: E402
    AimConfig, AimEngine, CameraFrame, CharacterFrame, FrameSnapshot, RigResolver, Vec3,
    project_world_point, sample_frame_from_json,
)


class AimEngineTests(unittest.TestCase):
    def setUp(self):
        self.now = time.monotonic()
        self.camera = CameraFrame(
            position=Vec3(0, 1.65, 0),
            forward=Vec3(0, 0, 1), right=Vec3(1, 0, 0), up=Vec3(0, 1, 0),
            vertical_fov_deg=60, width=1920, height=1080, sample_time=self.now,
        )
        self.actor = CharacterFrame(
            entity_id="enemy-1", display_name="Enemy",
            position=Vec3(0.4, 0, 12),
            bones={"head": Vec3(0.4, 1.7, 12), "chest": Vec3(0.4, 1.2, 12)},
            is_enemy=True, is_alive=True, is_engaged=True, line_of_sight=True,
            sample_time=self.now,
        )
        self.frame = FrameSnapshot(self.camera, [self.actor], self.now, 1)

    def test_projection_center_point(self):
        result = project_world_point(self.camera, Vec3(0, 1.65, 10))
        self.assertIsNotNone(result)
        self.assertAlmostEqual(result.screen_x, 960.0, places=4)
        self.assertAlmostEqual(result.screen_y, 540.0, places=4)
        self.assertAlmostEqual(result.angular_error_deg, 0.0, places=4)

    def test_projection_rejects_behind_camera(self):
        self.assertIsNone(project_world_point(self.camera, Vec3(0, 1.65, -3)))

    def test_selects_selected_bone(self):
        cfg = AimConfig(enabled=True, target_bone="head", fov_radius_deg=10, require_line_of_sight=True)
        result = AimEngine().update(self.frame, cfg, 1 / 60)
        self.assertEqual(result.target_id, "enemy-1")
        self.assertEqual(result.target_bone, "head")

    def test_missing_selected_bone_is_not_silently_replaced(self):
        cfg = AimConfig(enabled=True, target_bone="neck", fov_radius_deg=10)
        result = AimEngine().update(self.frame, cfg, 1 / 60)
        self.assertIsNone(result.target_id)

    def test_fov_filters_target(self):
        cfg = AimConfig(enabled=True, target_bone="head", fov_radius_deg=0.1)
        result = AimEngine().update(self.frame, cfg, 1 / 60)
        self.assertIsNone(result.target_id)

    def test_nearby_trigger_and_engaged_trigger(self):
        unengaged = CharacterFrame(**{**self.actor.__dict__, "is_engaged": False, "position": Vec3(0, 0, 12)})
        frame = FrameSnapshot(self.camera, [unengaged], self.now, 2)
        cfg = AimConfig(enabled=True, target_bone="head", acquisition_mode="engaged_or_near", activation_distance_m=20, fov_radius_deg=10)
        self.assertEqual(AimEngine().update(frame, cfg, 1 / 60).target_id, "enemy-1")

    def test_engaged_first_prefers_engaged_when_both_inside_fov(self):
        nearby = CharacterFrame(
            entity_id="near", position=Vec3(0, 0, 10), bones={"head": Vec3(0, 1.7, 10)},
            is_enemy=True, is_alive=True, is_engaged=False, line_of_sight=True, sample_time=self.now,
        )
        engaged = CharacterFrame(
            entity_id="engaged", position=Vec3(0.1, 0, 18), bones={"head": Vec3(0.1, 1.7, 18)},
            is_enemy=True, is_alive=True, is_engaged=True, line_of_sight=True, sample_time=self.now,
        )
        frame = FrameSnapshot(self.camera, [nearby, engaged], self.now, 3)
        cfg = AimConfig(enabled=True, target_bone="head", acquisition_mode="engaged_first", fov_radius_deg=10, activation_distance_m=30)
        self.assertEqual(AimEngine().update(frame, cfg, 1 / 60).target_id, "engaged")

    def test_line_of_sight_filter(self):
        blocked = CharacterFrame(**{**self.actor.__dict__, "line_of_sight": False})
        frame = FrameSnapshot(self.camera, [blocked], self.now, 4)
        cfg = AimConfig(enabled=True, target_bone="head", fov_radius_deg=10, require_line_of_sight=True)
        self.assertIsNone(AimEngine().update(frame, cfg, 1 / 60).target_id)

    def test_stale_actor_rejected(self):
        stale = CharacterFrame(**{**self.actor.__dict__, "sample_time": self.now - 2.0})
        frame = FrameSnapshot(self.camera, [stale], self.now, 5)
        cfg = AimConfig(enabled=True, target_bone="head", fov_radius_deg=10, max_sample_age_ms=100)
        self.assertIsNone(AimEngine().update(frame, cfg, 1 / 60).target_id)

    def test_enemy_alive_filters(self):
        ally = CharacterFrame(**{**self.actor.__dict__, "is_enemy": False})
        dead = CharacterFrame(**{**self.actor.__dict__, "entity_id": "dead", "is_alive": False})
        frame = FrameSnapshot(self.camera, [ally, dead], self.now, 6)
        cfg = AimConfig(enabled=True, target_bone="head", fov_radius_deg=10)
        self.assertIsNone(AimEngine().update(frame, cfg, 1 / 60).target_id)

    def test_unknown_team_is_never_selected_as_enemy(self):
        unclassified = CharacterFrame(**{**self.actor.__dict__, "team_known": False, "is_enemy": False})
        frame = FrameSnapshot(self.camera, [unclassified], self.now, 61)
        cfg = AimConfig(enabled=True, target_bone="head", fov_radius_deg=10)
        result = AimEngine().update(frame, cfg, 1 / 60)
        self.assertIsNone(result.target_id)
        self.assertIn("No valid bone target", result.reason)

    def test_prediction_uses_velocity(self):
        moving = CharacterFrame(**{**self.actor.__dict__, "velocity": Vec3(1, 0, 0)})
        frame = FrameSnapshot(self.camera, [moving], self.now, 7)
        cfg = AimConfig(enabled=True, target_bone="head", fov_radius_deg=10, prediction_ms=100)
        result = AimEngine().update(frame, cfg, 1 / 60)
        self.assertIsNotNone(result.target_world)
        self.assertAlmostEqual(result.target_world.x, 0.5, places=4)

    def test_combined_turn_rate_caps_diagonal_correction(self):
        diagonal = CharacterFrame(
            entity_id="diagonal", position=Vec3(8, 0, 10),
            bones={"head": Vec3(8, 4, 10)}, is_enemy=True, is_alive=True,
            is_engaged=True, line_of_sight=True, sample_time=self.now,
        )
        frame = FrameSnapshot(self.camera, [diagonal], self.now, 8)
        cfg = AimConfig(enabled=True, target_bone="head", fov_radius_deg=45,
                        max_turn_rate_deg_s=60, smoothing_ms=1)
        result = AimEngine().update(frame, cfg, 1 / 60)
        step = (result.yaw_correction_deg ** 2 + result.pitch_correction_deg ** 2) ** 0.5
        self.assertLessEqual(step, 1.0 + 1e-6)

    def test_disabled_returns_no_target(self):
        result = AimEngine().update(self.frame, AimConfig(enabled=False), 1 / 60)
        self.assertIsNone(result.target_id)

    def test_rig_resolver_rejects_ambiguous_alias(self):
        resolver = RigResolver({"head": ["Head", "head"]})
        mapping, issues = resolver.resolve(["Head", "HEAD"])
        self.assertNotIn("head", mapping)
        self.assertIn("head", issues)


    def test_sample_json_requires_explicit_team_and_alive_evidence_for_targeting(self):
        data = {
            "camera": {
                "position": {"x": 0, "y": 1.6, "z": 0},
                "forward": {"x": 0, "y": 0, "z": 1},
                "right": {"x": 1, "y": 0, "z": 0},
                "up": {"x": 0, "y": 1, "z": 0},
                "vertical_fov_deg": 60, "width": 1280, "height": 720,
            },
            "characters": [{
                "id": "unclassified", "position": {"x": 0, "y": 0, "z": 10},
                "bones": {"head": {"x": 0, "y": 1.7, "z": 10}},
            }],
        }
        frame = sample_frame_from_json(data, self.now)
        actor = frame.characters[0]
        self.assertFalse(actor.team_known)
        self.assertFalse(actor.is_alive_known)
        result = AimEngine().update(frame, AimConfig(enabled=True), 1 / 60)
        self.assertIsNone(result.target_id)

    def test_sample_json_rejects_string_boolean_values(self):
        data = json.loads((ROOT / "data" / "sample_aim_frame.json").read_text(encoding="utf-8"))
        data["characters"][0]["is_enemy"] = "false"
        with self.assertRaisesRegex(ValueError, "JSON boolean"):
            sample_frame_from_json(data, self.now)

    def test_sample_json_load(self):
        data = json.loads((ROOT / "data" / "sample_aim_frame.json").read_text(encoding="utf-8"))
        frame = sample_frame_from_json(data, self.now)
        cfg = AimConfig(enabled=True, target_bone="head", fov_radius_deg=8)
        result = AimEngine().update(frame, cfg, 1 / 60)
        self.assertEqual(result.target_id, "actor-01")


if __name__ == "__main__":
    unittest.main(verbosity=2)
