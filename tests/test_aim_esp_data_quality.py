import json
import math
import struct
import sys
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "python" / "aims_orbit_esp"))

from aims_orbit_next.aim_engine import config_from_dict  # noqa: E402
from aims_orbit_next.external_runtime import _esp_bounds_from_points  # noqa: E402
from aims_orbit_next.external_snapshot import (  # noqa: E402
    DynamicGetterReader, ExternalSnapshotSampler, GetterFieldCandidate,
    SkeletonLayoutResolver, reconstruct_skeleton_points, _resolve_heading,
)
from aims_orbit_next.live_introspection import (  # noqa: E402
    PointerFieldMatch, analyze_simple_x64_getter,
)
from aims_orbit_next.motion_estimation import MotionEstimator  # noqa: E402
from aims_orbit_next.aim_engine import CameraFrame, CharacterFrame, FrameSnapshot, Vec3  # noqa: E402
from telemetry import parse_frame  # noqa: E402


class _Memory:
    def __init__(self):
        self.regions = {}

    def put(self, address, data):
        self.regions[int(address)] = bytes(data)

    def read(self, address, size):
        for base, data in self.regions.items():
            offset = int(address) - base
            if 0 <= offset <= len(data) - int(size):
                return data[offset:offset + int(size)]
        raise RuntimeError(f"unmapped {address:#x}+{size}")

    def read_many(self, ranges):
        rows = []
        for address, size in ranges:
            try:
                rows.append(self.read(address, size))
            except Exception:
                rows.append(None)
        return rows


class OffsetResolverSafetyTests(unittest.TestCase):
    def test_getter_scanner_stops_at_function_return(self):
        # A valid-looking load after RET belongs to another function and must not
        # become a candidate for the current getter.
        code = bytes.fromhex("90 C3 48 8B 41 20 C3")
        self.assertEqual(analyze_simple_x64_getter(code), [])

    def test_scalar_fields_only_use_rcx_this_argument(self):
        memory = _Memory()
        owner = 0x100000
        memory.put(owner + 0x20, struct.pack("<f", 17.5))
        memory.put(owner + 0x28, struct.pack("<f", 88.0))
        reader = DynamicGetterReader(SimpleNamespace(), memory.read)
        reader.candidates = lambda _symbol: [
            GetterFieldCandidate(0x20, 4, 0, "F3 0F 10 41 20", "float32", "rcx"),
            GetterFieldCandidate(0x28, 4, 5, "F3 0F 10 42 28", "float32", "rdx"),
        ]
        field = reader.resolve_scalar_field("example", [owner], kind="float", minimum=0, maximum=100)
        self.assertIsNotNone(field)
        self.assertEqual(field.displacement, 0x20)
        self.assertEqual(field.base_register, "rcx")

    def test_equally_plausible_scalar_fields_are_rejected_as_ambiguous(self):
        memory = _Memory()
        owner = 0x110000
        memory.put(owner + 0x20, struct.pack("<i", 5))
        memory.put(owner + 0x28, struct.pack("<i", 5))
        reader = DynamicGetterReader(SimpleNamespace(), memory.read)
        reader.candidates = lambda _symbol: [
            GetterFieldCandidate(0x20, 4, 0, "8B 41 20", "dword", "rcx"),
            GetterFieldCandidate(0x28, 4, 3, "8B 41 28", "dword", "rcx"),
        ]
        self.assertIsNone(reader.resolve_scalar_field("example", [owner], kind="int", minimum=0, maximum=10))

    def test_struct_vector_fields_use_hidden_return_buffer_convention(self):
        memory = _Memory()
        owner = 0x120000
        memory.put(owner + 0x30, struct.pack("<ffff", 1.0, 2.0, 3.0, 0.0))
        memory.put(owner + 0x40, struct.pack("<ffff", 9.0, 9.0, 9.0, 0.0))
        reader = DynamicGetterReader(SimpleNamespace(), memory.read)
        reader.candidates = lambda _symbol: [
            GetterFieldCandidate(0x40, 16, 0, "0F 10 41 40", "vector128", "rcx"),
            GetterFieldCandidate(0x30, 16, 4, "0F 10 42 30", "vector128", "rdx"),
        ]
        field = reader.resolve_vector_field("vector_getter", [owner])
        self.assertIsNotNone(field)
        self.assertEqual(field.displacement, 0x30)
        self.assertEqual(field.base_register, "rdx")

    def test_skeleton_root_index_is_optional(self):
        values = {"head": 9, "neck": 7, "spine3": 5, "spine2": 4}
        groups = SkeletonLayoutResolver._semantic_groups(values, 12)
        self.assertEqual(groups, [(9, 7, 5, 4)])

    def test_best_link_rejects_equal_support_from_different_offsets(self):
        rows = [
            PointerFieldMatch("get_A", "A_TypeInfo", 0x20, 4, (1, 2, 3, 4)),
            PointerFieldMatch("get_A", "A_TypeInfo", 0x38, 4, (5, 6, 7, 8)),
        ]
        self.assertIsNone(ExternalSnapshotSampler._best_link(rows))

    def test_best_link_keeps_uniquely_better_corroborated_offset(self):
        rows = [
            PointerFieldMatch("get_A", "A_TypeInfo", 0x20, 3, (1, 2, 3)),
            PointerFieldMatch("get_A", "A_TypeInfo", 0x38, 4, (5, 6, 7, 8)),
        ]
        self.assertEqual(ExternalSnapshotSampler._best_link(rows).displacement, 0x38)

    def test_camera_fov_resolver_refuses_to_guess_between_ui_and_game_cameras(self):
        class FakeInspector:
            anchors = [SimpleNamespace(symbol="UnityEngine.Camera_TypeInfo")]
            def probe_anchor(self, _anchor):
                return SimpleNamespace(class_name_verified=True, class_pointer=0x123000)

        class FakeSession:
            def scan_pointer_instances(self, _class_pointer, **_kwargs):
                return SimpleNamespace(instances=(0x100000, 0x110000))

        class FakeGetters:
            def resolve_scalar_field(self, *_args, **_kwargs):
                return object()
            def read_scalar(self, camera, _field, *, kind):
                assert kind == "float"
                return {0x100000: 60.0, 0x110000: 90.0}[camera]

        sampler = object.__new__(ExternalSnapshotSampler)
        sampler.inspector = FakeInspector()
        sampler.session = FakeSession()
        sampler.getters = FakeGetters()
        sampler.warnings = []
        self.assertEqual(sampler._resolve_camera_fov(), (None, None))
        self.assertTrue(any("FOV values disagree" in warning for warning in sampler.warnings))

    def test_camera_fov_resolver_accepts_consistent_camera_instances(self):
        class FakeInspector:
            anchors = [SimpleNamespace(symbol="UnityEngine.Camera_TypeInfo")]
            def probe_anchor(self, _anchor):
                return SimpleNamespace(class_name_verified=True, class_pointer=0x123000)

        class FakeSession:
            def scan_pointer_instances(self, _class_pointer, **_kwargs):
                return SimpleNamespace(instances=(0x100000, 0x110000))

        field = object()
        class FakeGetters:
            def resolve_scalar_field(self, *_args, **_kwargs):
                return field
            def read_scalar(self, _camera, _field, *, kind):
                assert kind == "float"
                return 60.0

        sampler = object.__new__(ExternalSnapshotSampler)
        sampler.inspector = FakeInspector()
        sampler.session = FakeSession()
        sampler.getters = FakeGetters()
        sampler.warnings = []
        resolved_field, camera = sampler._resolve_camera_fov()
        self.assertIs(resolved_field, field)
        self.assertEqual(camera, 0x100000)

    def test_heading_prefers_live_look_vector_over_transform_yaw(self):
        heading = _resolve_heading(Vec3(2.0, 0.5, 0.0), 1.2)
        self.assertIsNotNone(heading)
        self.assertAlmostEqual(heading.x, 1.0)
        self.assertAlmostEqual(heading.z, 0.0)

    def test_heading_uses_unambiguous_degree_transform_yaw_when_look_is_missing(self):
        heading = _resolve_heading(None, 90.0)
        self.assertIsNotNone(heading)
        self.assertAlmostEqual(heading.x, 1.0, places=6)
        self.assertAlmostEqual(heading.z, 0.0, places=6)

    def test_heading_rejects_ambiguous_small_transform_yaw_units(self):
        self.assertIsNone(_resolve_heading(None, 1.0))

    def test_heading_does_not_invent_zero_yaw(self):
        self.assertIsNone(_resolve_heading(None, None))
        self.assertIsNone(_resolve_heading(Vec3(0.0, 1.0, 0.0), None))

    def test_skeleton_quaternions_are_normalized_before_chain_reconstruction(self):
        origin = Vec3(10.0, 2.0, 5.0)
        unit = [0.0, 0.0, 0.0, 1.0, 0.5, 0.0, 0.0, 0.0,
                0.0, 0.0, 0.0, 1.0, 0.5, 0.0, 0.0, 0.0]
        scaled = [0.0, 0.0, 0.0, 0.8, 0.5, 0.0, 0.0, 0.0,
                  0.0, 0.0, 0.0, 0.8, 0.5, 0.0, 0.0, 0.0]
        points_unit = reconstruct_skeleton_points(
            unit, count=2, stride=8, quaternion_index=0, length_index=4,
            origin=origin, yaw_radians=0.0,
        )
        points_scaled = reconstruct_skeleton_points(
            scaled, count=2, stride=8, quaternion_index=0, length_index=4,
            origin=origin, yaw_radians=0.0,
        )
        self.assertIsNotNone(points_unit)
        self.assertIsNotNone(points_scaled)
        self.assertAlmostEqual((points_unit[1] - origin).length(), (points_scaled[1] - origin).length(), places=6)


class RoleClassificationTests(unittest.TestCase):
    def test_role_boolean_flags_are_used_not_text_guessing(self):
        classify = ExternalSnapshotSampler._classify_role_flags
        self.assertEqual(classify({"cop": True, "robber": False, "civilian": False, "prisoner": False}), "cop")
        self.assertEqual(classify({"cop": False, "robber": True, "civilian": False, "prisoner": False}), "robber")
        self.assertEqual(classify({"cop": False, "robber": False, "civilian": True, "prisoner": False}), "civilian")
        self.assertEqual(classify({"cop": True, "robber": True, "civilian": False, "prisoner": False}), "unknown")

    def test_faction_classification_does_not_require_optional_neutral_flags(self):
        classify = ExternalSnapshotSampler._classify_role_flags
        self.assertEqual(classify({"cop": True, "robber": False}), "cop")
        self.assertEqual(classify({"cop": False, "robber": True}), "robber")
        self.assertEqual(classify({"cop": False, "robber": False}), "unknown")

    def test_citizens_are_rendered_as_neutral_civilians(self):
        self.assertEqual(ExternalSnapshotSampler._role_category("citizen"), "civilian")
        self.assertEqual(
            ExternalSnapshotSampler._classify_role_flags({
                "cop": False, "robber": False, "citizen": True,
            }),
            "citizen",
        )

    def test_role_boolean_dump_entries_are_catalogued(self):
        payload = json.loads((ROOT / "research" / "aim_runtime_symbols.json").read_text())
        names = {row["symbol"] for row in payload["method_rvas"]}
        self.assertTrue({
            "PlayerRoleDescription.get_IsCop",
            "PlayerRoleDescription.get_IsRobber",
            "PlayerRoleDescription.get_IsCivilian",
            "PlayerRoleDescription.get_IsPrisoner",
        }.issubset(names))


class AimAndMotionValidationTests(unittest.TestCase):
    def test_string_false_is_not_silently_converted_to_true(self):
        with self.assertRaisesRegex(ValueError, "JSON boolean"):
            config_from_dict({"enabled": "false"})
        with self.assertRaisesRegex(ValueError, "JSON boolean"):
            config_from_dict({"sticky_target": 0})
        self.assertFalse(config_from_dict({"enabled": False}).enabled)

    def test_nonfinite_motion_sample_does_not_poison_history(self):
        now = 1.0
        camera = CameraFrame(Vec3(0, 0, 0), Vec3(0, 0, 1), Vec3(1, 0, 0), Vec3(0, 1, 0),
                             60.0, 1920, 1080, now)
        estimator = MotionEstimator()
        actor_bad = CharacterFrame("p", Vec3(float("nan"), 0, 10), {"head": Vec3(0, 1, 10)}, sample_time=now)
        bad_frame = FrameSnapshot(camera, [actor_bad], now)
        out = estimator.update(bad_frame).characters[0]
        self.assertEqual(out.velocity, Vec3(0.0, 0.0, 0.0))
        self.assertEqual(estimator._entity_history, {})
        actor_good = CharacterFrame("p", Vec3(0, 0, 10), {"head": Vec3(0, 1, 10)}, sample_time=now + 0.016)
        good_camera = CameraFrame(**{**camera.__dict__, "sample_time": now + 0.016})
        estimator.update(FrameSnapshot(good_camera, [actor_good], now + 0.016))
        self.assertTrue(estimator._entity_history["p"].position.finite())


class EspQualityTests(unittest.TestCase):
    def test_box_uses_head_and_pelvis_not_only_torso_points(self):
        bones = {
            "head": [100.0, 100.0], "neck": [100.0, 125.0],
            "upper_chest": [100.0, 150.0], "chest": [100.0, 175.0],
            "pelvis": [100.0, 280.0],
        }
        bounds = _esp_bounds_from_points([100.0, 270.0], bones)
        self.assertIsNotNone(bounds)
        self.assertAlmostEqual(bounds[1], 100.0)
        self.assertAlmostEqual(bounds[3], 280.0)

    def test_telemetry_never_treats_string_false_as_true(self):
        payload = {
            "type": "aims_frame", "pid": 123, "sequence": 1,
            "timestamp": time.time(), "screen_width": 1280, "screen_height": 720,
            "camera_fov_deg": 60,
            "entities": [{"id": "x", "enemy": "false", "alive": "false",
                          "visible": "true", "visibility_known": "true",
                          "team_known": "true", "distance_m": 8}],
        }
        entity = parse_frame(json.dumps(payload)).entities[0]
        self.assertFalse(entity.enemy)
        self.assertFalse(entity.alive)
        self.assertFalse(entity.visible)
        self.assertFalse(entity.visibility_known)
        self.assertFalse(entity.team_known)

    def test_role_category_and_alive_validity_are_preserved(self):
        payload = {
            "type": "aims_frame", "pid": 123, "sequence": 3,
            "timestamp": time.time(), "screen_width": 1280, "screen_height": 720,
            "camera_fov_deg": 60, "session_id": "run-b", "session_epoch": 200,
            "entities": [{"id": "cop-1", "distance_m": 12, "alive": False,
                          "alive_known": False, "role_category": "cop"}],
        }
        frame = parse_frame(json.dumps(payload))
        self.assertEqual(frame.session_id, "run-b")
        self.assertEqual(frame.session_epoch, 200)
        self.assertEqual(frame.entities[0].role_category, "cop")
        self.assertFalse(frame.entities[0].alive_known)

    def test_legacy_telemetry_defaults_to_legacy_session(self):
        payload = {
            "type": "aims_frame", "pid": 123, "sequence": 4,
            "timestamp": time.time(), "screen_width": 1280, "screen_height": 720,
            "camera_fov_deg": 60, "entities": [],
        }
        frame = parse_frame(json.dumps(payload))
        self.assertEqual(frame.session_id, "")
        self.assertEqual(frame.session_epoch, 0)

    def test_telemetry_session_cursor_accepts_restart_and_rejects_delayed_old_packets(self):
        from telemetry import TelemetrySessionCursor
        base = {"pid": 123, "timestamp": time.time(), "screen_width": 1280,
                "screen_height": 720, "camera_fov_deg": 60, "entities": []}
        cursor = TelemetrySessionCursor(123)
        first = parse_frame(json.dumps({**base, "type": "aims_frame", "sequence": 50,
                                        "session_id": "old", "session_epoch": 100}))
        restart = parse_frame(json.dumps({**base, "type": "aims_frame", "sequence": 1,
                                          "session_id": "new", "session_epoch": 200}))
        delayed = parse_frame(json.dumps({**base, "type": "aims_frame", "sequence": 51,
                                          "session_id": "old", "session_epoch": 100}))
        self.assertTrue(cursor.accept(first))
        self.assertTrue(cursor.accept(restart))
        self.assertFalse(cursor.accept(delayed))

    def test_missing_team_and_visibility_metadata_default_to_unknown(self):
        payload = {
            "type": "aims_frame", "pid": 123, "sequence": 2,
            "timestamp": time.time(), "screen_width": 1280, "screen_height": 720,
            "camera_fov_deg": 60, "entities": [{"id": "x", "distance_m": 8}],
        }
        entity = parse_frame(json.dumps(payload)).entities[0]
        self.assertFalse(entity.team_known)
        self.assertFalse(entity.visibility_known)
        self.assertFalse(entity.visible)


if __name__ == "__main__":
    unittest.main()
