import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from aims_orbit_next.aim_engine import CameraFrame, CharacterFrame, FrameSnapshot, Vec3  # noqa: E402
from aims_orbit_next.motion_estimation import MotionEstimator  # noqa: E402


class MotionEstimatorTests(unittest.TestCase):
    def setUp(self):
        self.camera = CameraFrame(
            position=Vec3(0, 0, 0), forward=Vec3(0, 0, 1),
            right=Vec3(1, 0, 0), up=Vec3(0, 1, 0),
            vertical_fov_deg=60, width=1920, height=1080, sample_time=1.0,
        )

    def _frame(self, t, x):
        actor = CharacterFrame(
            entity_id="p1", position=Vec3(x, 0, 10),
            bones={"head": Vec3(x, 1.7, 10)}, sample_time=t,
        )
        camera = CameraFrame(**{**self.camera.__dict__, "sample_time": t})
        return FrameSnapshot(camera, [actor], t)

    def test_confidence_warms_up_and_velocity_tracks_motion(self):
        estimator = MotionEstimator()
        first = estimator.update(self._frame(1.0, 0.0)).characters[0]
        second = estimator.update(self._frame(1.016, 0.016)).characters[0]
        third = estimator.update(self._frame(1.032, 0.032)).characters[0]
        self.assertEqual(first.bone_motion_confidence["head"], 0.0)
        self.assertGreater(second.bone_velocities["head"].x, 0.0)
        self.assertGreater(third.bone_motion_confidence["head"], second.bone_motion_confidence["head"])

    def test_teleport_resets_velocity_and_confidence(self):
        estimator = MotionEstimator()
        estimator.update(self._frame(1.0, 0.0))
        estimator.update(self._frame(1.016, 0.016))
        teleported = estimator.update(self._frame(1.032, 50.0)).characters[0]
        self.assertEqual(teleported.bone_velocities["head"], Vec3(0.0, 0.0, 0.0))
        self.assertEqual(teleported.bone_motion_confidence["head"], 0.0)

    def test_long_sample_gap_resets_track(self):
        estimator = MotionEstimator()
        estimator.update(self._frame(1.0, 0.0))
        stale_gap = estimator.update(self._frame(1.5, 1.0)).characters[0]
        self.assertEqual(stale_gap.bone_motion_confidence["head"], 0.0)
        self.assertEqual(stale_gap.bone_accelerations["head"], Vec3(0.0, 0.0, 0.0))




    def test_unresolved_game_velocity_is_not_treated_as_a_fallback_source(self):
        estimator = MotionEstimator()
        actor = CharacterFrame(
            entity_id="p1", position=Vec3(0, 0, 10),
            bones={"head": Vec3(0, 1.7, 10)}, velocity=Vec3(20, 0, 0),
            velocity_known=False, sample_time=2.0,
        )
        frame = FrameSnapshot(
            CameraFrame(**{**self.camera.__dict__, "sample_time": 2.0}), [actor], 2.0
        )
        result = estimator.update(frame).characters[0]
        self.assertEqual(result.velocity, Vec3(0.0, 0.0, 0.0))

    def test_confidence_is_finite_and_bounded_with_sample_jitter(self):
        estimator = MotionEstimator()
        confidence = []
        for index, (t, x) in enumerate(((3.0, 0.0), (3.016, 0.016), (3.039, 0.039), (3.054, 0.054), (3.080, 0.080))):
            out = estimator.update(self._frame(t, x)).characters[0]
            value = out.bone_motion_confidence["head"]
            self.assertTrue(0.0 <= value <= 1.0)
            confidence.append(value)
        self.assertGreater(confidence[-1], 0.0)

    def test_unresolved_game_velocity_is_not_treated_as_a_fallback_source(self):
        estimator = MotionEstimator()
        actor = CharacterFrame(
            entity_id="p1", position=Vec3(0, 0, 10),
            bones={"head": Vec3(0, 1.7, 10)}, velocity=Vec3(20, 0, 0),
            velocity_known=False, sample_time=2.0,
        )
        frame = FrameSnapshot(
            CameraFrame(**{**self.camera.__dict__, "sample_time": 2.0}), [actor], 2.0
        )
        result = estimator.update(frame).characters[0]
        self.assertEqual(result.velocity, Vec3(0.0, 0.0, 0.0))

    def test_confidence_is_finite_and_bounded_with_sample_jitter(self):
        estimator = MotionEstimator()
        confidence = []
        for t, x in ((3.0, 0.0), (3.016, 0.016), (3.039, 0.039), (3.054, 0.054), (3.080, 0.080)):
            out = estimator.update(self._frame(t, x)).characters[0]
            value = out.bone_motion_confidence["head"]
            self.assertTrue(0.0 <= value <= 1.0)
            confidence.append(value)
        self.assertGreater(confidence[-1], 0.0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
