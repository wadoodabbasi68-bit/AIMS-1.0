import sys
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from aims_orbit_next.aim_engine import (AimConfig, AimEngine, CameraFrame, CharacterFrame, FrameSnapshot, Vec3, BONE_KEYS, config_from_dict)  # noqa: E402
from aims_orbit_next.external_runtime import MouseDeltaAccumulator  # noqa: E402
from aims_orbit_next.external_snapshot import ExternalSnapshotSampler, SkeletonLayoutResolver, semantic_bones_from_points  # noqa: E402


class AimRuntimeImprovementTests(unittest.TestCase):
    def setUp(self):
        self.now = time.monotonic()
        self.camera = CameraFrame(
            position=Vec3(0, 1.6, 0), forward=Vec3(0, 0, 1),
            right=Vec3(1, 0, 0), up=Vec3(0, 1, 0),
            vertical_fov_deg=60, width=1920, height=1080, sample_time=self.now,
        )
        self.actor = CharacterFrame(
            entity_id="target", position=Vec3(0.2, 0, 15),
            bones={"head": Vec3(0.2, 1.7, 15)}, is_enemy=True,
            is_alive=True, is_alive_known=True, is_engaged=False,
            is_engaged_known=False, team_known=True, sample_time=self.now,
        )

    def test_unknown_alive_state_is_not_aimed(self):
        actor = CharacterFrame(**{**self.actor.__dict__, "is_alive_known": False})
        result = AimEngine().update(
            FrameSnapshot(self.camera, [actor], self.now),
            AimConfig(enabled=True, fov_radius_deg=10), 1 / 60,
        )
        self.assertIsNone(result.target_id)

    def test_future_dated_actor_sample_is_rejected(self):
        actor = CharacterFrame(**{**self.actor.__dict__, "sample_time": self.now + 0.25})
        result = AimEngine().update(
            FrameSnapshot(self.camera, [actor], self.now),
            AimConfig(enabled=True, fov_radius_deg=10, max_future_sample_ms=10), 1 / 60,
        )
        self.assertIsNone(result.target_id)

    def test_native_engagement_unknown_does_not_win_engaged_first(self):
        nearby = CharacterFrame(**{**self.actor.__dict__, "entity_id": "near", "is_engaged": False, "is_engaged_known": False})
        engaged_unknown = CharacterFrame(**{**self.actor.__dict__, "entity_id": "unknown-engaged", "position": Vec3(0.4, 0, 15),
                                            "bones": {"head": Vec3(0.4, 1.7, 15)}, "is_engaged": True,
                                            "is_engaged_known": False})
        result = AimEngine().update(
            FrameSnapshot(self.camera, [nearby, engaged_unknown], self.now),
            AimConfig(enabled=True, acquisition_mode="engaged_first", activation_distance_m=30, fov_radius_deg=10),
            1 / 60,
        )
        self.assertEqual(result.target_id, "near")

    def test_projectile_prediction_leads_target_and_compensates_gravity(self):
        actor = CharacterFrame(**{
            **self.actor.__dict__,
            "bone_velocities": {"head": Vec3(1.0, 0.0, 0.0)},
            "bone_accelerations": {"head": Vec3(0.0, 0.0, 0.0)},
            "bone_motion_confidence": {"head": 1.0},
        })
        result = AimEngine().update(
            FrameSnapshot(self.camera, [actor], self.now),
            AimConfig(enabled=True, aim_method="aim_ai", target_bone="head", fov_radius_deg=10,
                      projectile_speed_mps=50, projectile_gravity_mps2=9.81,
                      ai_latency_compensation_ms=0, ai_max_prediction_ms=500, ai_max_lead_m=3),
            1 / 60,
        )
        self.assertIsNotNone(result.target_world)
        self.assertGreater(result.target_world.x, actor.bones["head"].x)
        self.assertGreater(result.target_world.y, actor.bones["head"].y)

    def test_aim_ai_uses_game_velocity_while_per_bone_track_warms_up(self):
        actor = CharacterFrame(**{
            **self.actor.__dict__,
            "velocity": Vec3(2.0, 0.0, 0.0),
            "bone_velocities": {"head": Vec3(0.0, 0.0, 0.0)},
            "bone_accelerations": {"head": Vec3(0.0, 0.0, 0.0)},
            "bone_motion_confidence": {"head": 0.0},
        })
        result = AimEngine().update(
            FrameSnapshot(self.camera, [actor], self.now),
            AimConfig(enabled=True, aim_method="aim_ai", target_bone="head", fov_radius_deg=15,
                      ai_prediction_horizon_ms=100, ai_latency_compensation_ms=0,
                      ai_acceleration_weight=0, ai_max_lead_m=1.0),
            1 / 60,
        )
        self.assertIsNotNone(result.target_world)
        self.assertGreater(result.target_world.x, actor.bones["head"].x)
        self.assertGreaterEqual(result.prediction_confidence, 0.25)

    def test_camera_basis_small_drift_is_orthogonalized(self):
        camera = CameraFrame(
            position=Vec3(0, 0, 0), forward=Vec3(0, 0, 1),
            right=Vec3(1, 0.01, 0), up=Vec3(0, 1, 0.01),
            vertical_fov_deg=60, width=1920, height=1080, sample_time=self.now,
        )
        fwd, right, up = camera.validated_basis()
        self.assertAlmostEqual(fwd.dot(right), 0.0, places=6)
        self.assertAlmostEqual(fwd.dot(up), 0.0, places=6)
        self.assertAlmostEqual(right.dot(up), 0.0, places=6)

    def test_mouse_delta_accumulates_subpixel_counts(self):
        accumulator = MouseDeltaAccumulator()
        first = accumulator.consume(0.04, 0.0, 7.5, 70)  # 0.3 counts
        second = accumulator.consume(0.04, 0.0, 7.5, 70)  # 0.6 total
        third = accumulator.consume(0.04, 0.0, 7.5, 70)  # 0.9 total
        fourth = accumulator.consume(0.04, 0.0, 7.5, 70)  # 1.2 -> emits one
        self.assertEqual([first, second, third, fourth], [(0, 0), (0, 0), (0, 0), (1, 0)])

    def test_role_classifier_only_accepts_known_role_families(self):
        classify = ExternalSnapshotSampler._team_from_role
        self.assertEqual(classify("Cop"), "law")
        self.assertEqual(classify("Police Officer"), "law")
        self.assertEqual(classify("Robber"), "robber")
        self.assertIsNone(classify("Spectator"))

    def test_head2_is_optional_in_skeleton_semantic_groups(self):
        values = {"head": 9, "neck": 7, "spine3": 5, "spine2": 4, "root": 1}
        groups = SkeletonLayoutResolver._semantic_groups(values, 12)
        self.assertTrue(groups)
        self.assertTrue(all(0 <= item < 12 for group in groups for item in group))

    def test_skeleton_semantic_groups_reject_duplicate_and_out_of_range_indices(self):
        values = {"head": 9, "neck": 9, "spine3": 5, "spine2": 4, "root": 1, "head2": 13}
        self.assertEqual(SkeletonLayoutResolver._semantic_groups(values, 12), [])

    def test_ui_bone_choices_match_only_dump_resolvable_semantics(self):
        points = [
            Vec3(0, 0.0, 0), Vec3(0, 0.35, 0), Vec3(0, 1.0, 0),
            Vec3(0, 1.35, 0), Vec3(0, 1.58, 0), Vec3(0, 1.78, 0), Vec3(0, 1.96, 0),
        ]
        bones = semantic_bones_from_points(points, (5, 4, 3, 2), root_index=0, head2_index=6, legs_index=1)
        self.assertEqual(set(bones), set(BONE_KEYS))
        self.assertNotIn("left_hand", bones)
        self.assertNotIn("spine", bones)  # was a misleading duplicate of chest

    def test_legs_index_is_not_mislabelled_as_pelvis(self):
        points = [Vec3(0, 0.2, 0), Vec3(0, 1.0, 0), Vec3(0, 1.3, 0), Vec3(0, 1.55, 0), Vec3(0, 1.8, 0)]
        bones = semantic_bones_from_points(points, (4, 3, 2, 1), root_index=None, legs_index=0)
        self.assertNotIn("pelvis", bones)

    def test_legacy_profile_migrates_unsupported_bones(self):
        self.assertEqual(config_from_dict({"target_bone": "spine"}).target_bone, "chest")
        self.assertEqual(config_from_dict({"target_bone": "left_hand"}).target_bone, "head")

    def test_aim_ai_default_latency_is_not_an_unmeasured_magic_value(self):
        self.assertEqual(AimConfig().ai_latency_compensation_ms, 0.0)

    def test_ballistic_prediction_respects_total_lead_cap(self):
        actor = CharacterFrame(**{
            **self.actor.__dict__,
            "bone_velocities": {"head": Vec3(4.0, 0.0, 0.0)},
            "bone_accelerations": {"head": Vec3(0.0, 0.0, 0.0)},
            "bone_motion_confidence": {"head": 1.0},
        })
        result = AimEngine().update(
            FrameSnapshot(self.camera, [actor], self.now),
            AimConfig(enabled=True, aim_method="aim_ai", target_bone="head", fov_radius_deg=20,
                      projectile_speed_mps=35, projectile_gravity_mps2=9.81,
                      ai_prediction_horizon_ms=180, ai_latency_compensation_ms=0,
                      ai_max_prediction_ms=600, ai_max_lead_m=0.25),
            1 / 60,
        )
        self.assertIsNotNone(result.target_world)
        self.assertLessEqual((result.target_world - actor.bones["head"]).length(), 0.250001)


class AimPriorityAndStabilityTests(unittest.TestCase):
    def setUp(self):
        self.now = time.monotonic()
        self.camera = CameraFrame(
            position=Vec3(0, 1.6, 0), forward=Vec3(0, 0, 1),
            right=Vec3(1, 0, 0), up=Vec3(0, 1, 0),
            vertical_fov_deg=60, width=1920, height=1080, sample_time=self.now,
        )

    def actor(self, entity_id, x, z, *, engaged=False, time_value=None):
        return CharacterFrame(
            entity_id=entity_id, position=Vec3(x, 0, z),
            bones={"head": Vec3(x, 1.7, z)}, is_enemy=True, is_alive=True,
            is_alive_known=True, team_known=True, is_engaged=engaged,
            is_engaged_known=True, sample_time=self.now if time_value is None else time_value,
        )

    def test_nearest_priority_can_prefer_close_target_over_better_center_alignment(self):
        import math
        close = self.actor("close", math.tan(math.radians(5.0)) * 10.0, 10.0)
        far = self.actor("far", math.tan(math.radians(1.0)) * 100.0, 100.0)
        frame = FrameSnapshot(self.camera, [close, far], self.now)
        result = AimEngine().update(frame, AimConfig(
            enabled=True, fov_radius_deg=10, max_distance_m=150,
            activation_distance_m=150, target_priority="nearest",
        ), 1 / 60)
        self.assertEqual(result.target_id, "close")

    def test_crosshair_priority_prefers_smaller_angular_error(self):
        import math
        close = self.actor("close", math.tan(math.radians(5.0)) * 10.0, 10.0)
        far = self.actor("far", math.tan(math.radians(1.0)) * 100.0, 100.0)
        frame = FrameSnapshot(self.camera, [close, far], self.now)
        result = AimEngine().update(frame, AimConfig(
            enabled=True, fov_radius_deg=10, max_distance_m=150,
            activation_distance_m=150, target_priority="crosshair",
        ), 1 / 60)
        self.assertEqual(result.target_id, "far")

    def test_engaged_priority_prefers_confirmed_native_target(self):
        near_unengaged = self.actor("near", 0.0, 10.0, engaged=False)
        farther_engaged = self.actor("engaged", 0.35, 20.0, engaged=True)
        frame = FrameSnapshot(self.camera, [near_unengaged, farther_engaged], self.now)
        result = AimEngine().update(frame, AimConfig(
            enabled=True, fov_radius_deg=10, max_distance_m=100,
            activation_distance_m=100, target_priority="engaged",
        ), 1 / 60)
        self.assertEqual(result.target_id, "engaged")

    def test_minimum_lock_duration_prevents_immediate_target_flip(self):
        import math
        engine = AimEngine()
        first = self.actor("locked", math.tan(math.radians(1.0)) * 20.0, 20.0)
        new = self.actor("new", 0.0, 12.0)
        cfg = AimConfig(enabled=True, fov_radius_deg=10, max_distance_m=100,
                        activation_distance_m=100, target_priority="crosshair",
                        sticky_target=True, lock_min_duration_ms=180)
        result1 = engine.update(FrameSnapshot(self.camera, [first, new], self.now), cfg, 1 / 60)
        self.assertEqual(result1.target_id, "new")
        # Move the first target to centre on the next sample; the old lock is still held.
        t2 = self.now + 0.05
        camera2 = CameraFrame(**{**self.camera.__dict__, "sample_time": t2})
        previous = self.actor("new", math.tan(math.radians(4.0)) * 12.0, 12.0, time_value=t2)
        improved = self.actor("locked", 0.0, 20.0, time_value=t2)
        result2 = engine.update(FrameSnapshot(camera2, [previous, improved], t2), cfg, 1 / 60)
        self.assertEqual(result2.target_id, "new")

    def test_critically_damped_axis_moves_toward_target_without_overshoot(self):
        movement, rate = AimEngine._critically_damped_axis(6.0, 0.0, 1 / 60, 40.0)
        self.assertGreater(movement, 0.0)
        self.assertLessEqual(movement, 6.0)
        self.assertGreaterEqual(rate, 0.0)

    def test_unvalidated_game_velocity_is_not_used_for_classic_lead(self):
        actor = CharacterFrame(
            entity_id="unknown-velocity", position=Vec3(0, 0, 10),
            bones={"head": Vec3(0, 1.7, 10)}, velocity=Vec3(10, 0, 0),
            velocity_known=False, is_enemy=True, is_alive=True, team_known=True,
            sample_time=self.now,
        )
        result = AimEngine().update(
            FrameSnapshot(self.camera, [actor], self.now),
            AimConfig(enabled=True, prediction_ms=100, fov_radius_deg=10), 1 / 60,
        )
        self.assertIsNotNone(result.target_world)
        self.assertAlmostEqual(result.target_world.x, 0.0, places=6)

    def test_config_roundtrip_preserves_new_priority_and_smoothing_settings(self):
        from aims_orbit_next.aim_engine import config_from_dict, config_to_dict
        cfg = AimConfig(target_priority="engaged", smoothing_mode="critically_damped", lock_min_duration_ms=210)
        roundtrip = config_from_dict(config_to_dict(cfg))
        self.assertEqual(roundtrip.target_priority, "engaged")
        self.assertEqual(roundtrip.smoothing_mode, "critically_damped")
        self.assertEqual(roundtrip.lock_min_duration_ms, 210.0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
