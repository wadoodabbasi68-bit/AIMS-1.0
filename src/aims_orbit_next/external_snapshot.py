"""External GameAssembly snapshot builder for AIMS ORBIT.

This module mirrors RRTool's external pipeline while consuming only AIMS' current
method RVAs and live TypeInfo probes. Value offsets are inferred from live getter
machine code and checked against runtime data. Skeleton internals are discovered by
class/array/pose-shape validation; RRTool's old fixed offsets are not copied.

The sampler is intentionally fail-closed: missing/ambiguous position, camera or
bone data produces diagnostics and no fabricated frame coordinates.
"""
from __future__ import annotations

import math
import struct
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable, Mapping, Sequence

from .aim_engine import CameraFrame, CharacterFrame, FrameSnapshot, Vec3
from .dictionary_introspection import DictionaryEntryView, refresh_dictionary_entries
from .live_introspection import (
    AnchorProbe, GetterFieldCandidate, LiveGameAssemblyInspector,
    analyze_simple_x64_getter,
)
from .runtime_discovery import RuntimeDiscoveryError

CANONICAL_MIN = 0x10000
CANONICAL_MAX = 0x00007FFFFFFFFFFF


@dataclass(frozen=True)
class ValueField:
    getter_symbol: str
    displacement: int
    base_register: str
    kind: str
    support: int
    tested: int
    confidence: float
    width: int = 4


@dataclass(frozen=True)
class SkeletonLayout:
    skeleton_object: int
    config_object: int
    data_array: int
    count: int
    stride: int
    quaternion_index: int
    length_index: int
    group_indices: tuple[int, int, int, int]
    config_field_offset: int
    data_field_offset: int
    data_array_length: int
    root_index: int | None = None
    head2_index: int | None = None
    legs_index: int | None = None


@dataclass(frozen=True)
class SamplingDiagnostics:
    camera_object: int | None
    camera_fields: Mapping[str, ValueField]
    character_position_field: ValueField | None
    character_velocity_field: ValueField | None
    character_id_field: ValueField | None
    active_characters: int
    sampled_characters: int
    skeleton_layouts: int
    bone_samples: int
    warnings: tuple[str, ...]


@dataclass(frozen=True)
class ScreenViewport:
    width: int = 1920
    height: int = 1080
    fov_deg: float = 60.0


@dataclass(frozen=True)
class ExternalSample:
    frame: FrameSnapshot | None
    diagnostics: SamplingDiagnostics


def _is_ptr(value: int) -> bool:
    return CANONICAL_MIN <= int(value) <= CANONICAL_MAX and (int(value) & 7) == 0


def _read_exact(read: Callable[[int, int], bytes], address: int, size: int) -> bytes | None:
    try:
        raw = read(address, size)
        return raw if len(raw) == size else None
    except Exception:
        return None


def _read_many_exact(
    read: Callable[[int, int], bytes], ranges: Sequence[tuple[int, int]]
) -> list[bytes | None]:
    """Read small independent fields through the session batch API when present.

    Synthetic/test sessions and metadata adapters can expose only ``read_address``;
    those retain the straightforward per-range fallback.
    """
    requested = [(int(address), int(size)) for address, size in ranges]
    if not requested:
        return []
    owner = getattr(read, "__self__", None)
    batch_reader = getattr(owner, "read_many", None)
    values = None
    if callable(batch_reader):
        try:
            values = batch_reader(requested)
        except Exception:
            values = None
    if values is not None and len(values) == len(requested):
        return [
            raw if raw is not None and len(raw) == size else None
            for raw, (_, size) in zip(values, requested)
        ]
    output: list[bytes | None] = []
    for address, size in requested:
        output.append(_read_exact(read, address, size))
    return output


def _resolve_heading(look: Vec3 | None, transform_yaw: float | None = None) -> Vec3 | None:
    """Resolve heading without inventing a zero-yaw or ambiguous-unit fallback."""
    if look is not None and look.finite() and math.hypot(look.x, look.z) > 0.1:
        horizontal = math.hypot(look.x, look.z)
        return Vec3(look.x / horizontal, 0.0, look.z / horizontal)
    if isinstance(transform_yaw, (int, float)) and math.isfinite(float(transform_yaw)):
        angle = float(transform_yaw)
        # Small values are ambiguous: e.g. 1.0 can mean 1 degree or 1 radian.
        # Use this fallback only when the magnitude proves the source is in
        # degrees; otherwise wait for the primary LookDirection getter.
        if abs(angle) > (math.pi * 2.0 + 0.2):
            angle = math.radians(angle)
            return Vec3(math.sin(angle), 0.0, math.cos(angle))
    return None


def _floats3(raw: bytes) -> Vec3 | None:
    if len(raw) < 12:
        return None
    x, y, z = struct.unpack_from("<fff", raw, 0)
    v = Vec3(float(x), float(y), float(z))
    if not v.finite() or max(abs(v.x), abs(v.y), abs(v.z)) > 1.0e7:
        return None
    return v


def _quat_rotate(q: tuple[float, float, float, float], v: tuple[float, float, float]) -> tuple[float, float, float]:
    x, y, z, w = q
    vx, vy, vz = v
    tx = 2.0 * (y * vz - z * vy)
    ty = 2.0 * (z * vx - x * vz)
    tz = 2.0 * (x * vy - y * vx)
    return (
        vx + w * tx + (y * tz - z * ty),
        vy + w * ty + (z * tx - x * tz),
        vz + w * tz + (x * ty - y * tx),
    )


def reconstruct_skeleton_points(
    data: Sequence[float], *, count: int, stride: int,
    quaternion_index: int, length_index: int,
    origin: Vec3, yaw_radians: float,
) -> tuple[Vec3, ...] | None:
    """Reconstruct the ordered local quaternion/length chain used by SkeletonModel."""
    if count < 2 or count > 256 or stride < 8 or stride > 24:
        return None
    if quaternion_index < 0 or quaternion_index + 3 >= stride or length_index < 0 or length_index >= stride:
        return None
    if len(data) < count * stride:
        return None
    q = (0.0, 0.0, 0.0, 1.0)
    px = py = pz = 0.0
    c, s = math.cos(yaw_radians), math.sin(yaw_radians)
    points: list[Vec3] = []
    for index in range(count):
        base = index * stride
        local = tuple(float(data[base + quaternion_index + n]) for n in range(4))
        length = float(data[base + length_index])
        norm_sq = sum(v * v for v in local)
        if not all(math.isfinite(v) for v in local) or not math.isfinite(norm_sq) or not 0.25 <= norm_sq <= 2.25:
            return None
        if not math.isfinite(length) or not 0.0 <= length <= 3.0:
            return None
        # Unity pose data can carry small quaternion magnitude drift. Normalize
        # both local and accumulated rotations before applying them to a bone.
        local_inv = 1.0 / math.sqrt(norm_sq)
        lx, ly, lz, lw = (v * local_inv for v in local)
        ax, ay, az, aw = q
        composed = (
            aw * lx + ax * lw + ay * lz - az * ly,
            aw * ly - ax * lz + ay * lw + az * lx,
            aw * lz + ax * ly - ay * lx + az * lw,
            aw * lw - ax * lx - ay * ly - az * lz,
        )
        composed_norm_sq = sum(v * v for v in composed)
        if not math.isfinite(composed_norm_sq) or composed_norm_sq < 1.0e-8:
            return None
        composed_inv = 1.0 / math.sqrt(composed_norm_sq)
        q = tuple(v * composed_inv for v in composed)
        dx, dy, dz = _quat_rotate(q, (0.0, 0.0, length))
        if index > 0:
            px += dx
            py += dy
            pz += dz
        # The source rig's local coordinate convention maps bone Z to world Y,
        # and swaps the remaining axes before applying character yaw.
        wx, wy, wz = px, pz, py
        world = Vec3(
            origin.x + wx * c + wz * s,
            origin.y + wy,
            origin.z - wx * s + wz * c,
        )
        if not world.finite() or (world - origin).length() > 8.0:
            return None
        points.append(world)
    return tuple(points)


def semantic_bones_from_points(
    points: Sequence[Vec3],
    group_indices: tuple[int, int, int, int],
    *, root_index: int | None = None, head2_index: int | None = None,
    legs_index: int | None = None,
) -> dict[str, Vec3]:
    """Map validated SkeletonConfig indices to stable AIMS semantic bone keys.

    This mapping intentionally exposes only semantic joints that the current dump
    actually identifies. It does not invent shoulders/hands/knees from nearby slots.
    """
    if not points:
        return {}
    count = len(points)
    head_i, neck_i, upper_i, chest_i = group_indices
    indices = (head_i, neck_i, upper_i, chest_i)
    if any(not isinstance(i, int) or i < 0 or i >= count for i in indices):
        return {}
    result = {
        "head": points[head_i],
        "neck": points[neck_i],
        "upper_chest": points[upper_i],
        "chest": points[chest_i],
    }
    if head2_index is not None and 0 <= head2_index < count:
        candidate = points[head2_index]
        # Head2 is exposed as a separate optional joint only when its geometry
        # supports a cranial/top marker, rather than silently replacing Head1.
        if candidate.y > points[head_i].y and (candidate - points[head_i]).length() <= 0.65:
            result["head_top"] = candidate
    # RootIndex is the only dump-derived pelvis candidate. LegsIndex is not a
    # pelvis bone and must never be relabelled as one.
    if isinstance(root_index, int) and 0 <= root_index < count:
        root_point = points[root_index]
        if root_point.y < points[chest_i].y and (root_point - points[chest_i]).length() <= 3.0:
            result["pelvis"] = root_point
    return result


class DynamicGetterReader:
    """Infers simple getter backing fields from the currently loaded method bytes."""

    def __init__(self, inspector: LiveGameAssemblyInspector, read_memory: Callable[[int, int], bytes]):
        self.inspector = inspector
        self.read_memory = read_memory
        self._candidate_cache: dict[str, list[GetterFieldCandidate]] = {}
        self._field_cache: dict[tuple[object, ...], ValueField | None] = {}

    def candidates(self, getter_symbol: str) -> list[GetterFieldCandidate]:
        if getter_symbol not in self._candidate_cache:
            rva = self.inspector.methods.get(getter_symbol)
            if rva is None:
                self._candidate_cache[getter_symbol] = []
            else:
                code = self.inspector.session.read_module_rva("GameAssembly.dll", rva, 96)
                self._candidate_cache[getter_symbol] = analyze_simple_x64_getter(code)
        return self._candidate_cache[getter_symbol]

    def _read_many(self, ranges: Sequence[tuple[int, int]]) -> list[bytes | None]:
        return _read_many_exact(self.read_memory, ranges)

    def read_vector_many(
        self, owners: Iterable[int], field: ValueField | None
    ) -> dict[int, Vec3]:
        valid = tuple(dict.fromkeys(int(owner) for owner in owners if _is_ptr(int(owner))))
        if field is None or not valid:
            return {}
        width = 16 if field.width == 16 else 12
        raw_values = self._read_many([(owner + field.displacement, width) for owner in valid])
        output: dict[int, Vec3] = {}
        for owner, raw in zip(valid, raw_values):
            vector = _floats3(raw) if raw is not None else None
            if vector is not None:
                output[owner] = vector
        return output

    def read_scalar_many(
        self, owners: Iterable[int], field: ValueField | None, *, kind: str = "int"
    ) -> dict[int, int | float | bool]:
        valid = tuple(dict.fromkeys(int(owner) for owner in owners if _is_ptr(int(owner))))
        if field is None or not valid:
            return {}
        width = 1 if field.kind == "byte" else field.width
        raw_values = self._read_many([(owner + field.displacement, width) for owner in valid])
        output: dict[int, int | float | bool] = {}
        for owner, raw in zip(valid, raw_values):
            if raw is None:
                continue
            try:
                if kind == "bool":
                    value = raw[0] if len(raw) == 1 else struct.unpack("<I", raw[:4])[0]
                    if value in (0, 1):
                        output[owner] = bool(value)
                elif kind == "float":
                    value = struct.unpack("<f", raw[:4])[0]
                    if math.isfinite(value):
                        output[owner] = value
                elif kind == "pointer":
                    value = struct.unpack("<Q", raw[:8])[0]
                    if _is_ptr(value):
                        output[owner] = value
                else:
                    output[owner] = struct.unpack("<i", raw[:4])[0]
            except (IndexError, struct.error):
                continue
        return output

    def resolve_vector_field(
        self, getter_symbol: str, owner_objects: Iterable[int], *,
        bounds: float = 1.0e6, unit_vector: bool = False,
        min_support: int = 1,
    ) -> ValueField | None:
        owners = tuple(dict.fromkeys(int(p) for p in owner_objects if _is_ptr(p)))
        key = (getter_symbol, owners[:16], "vector", float(bounds), bool(unit_vector), int(min_support))
        if key in self._field_cache:
            return self._field_cache[key]
        raw_candidates = self.candidates(getter_symbol)
        # Vector3/Quaternion-like value returns use the x64 hidden return-buffer
        # convention: the return buffer occupies RCX and `this` is in RDX.
        candidates: list[GetterFieldCandidate] = [
            c for c in raw_candidates if c.width == 16 and c.base_register == "rdx"
        ]
        # Some x64 builds materialize Vector3 as three adjacent MOVSS loads.
        # Accept the first displacement only when the same method contains the
        # matching +4 and +8 loads from the same object register.
        scalars = [c for c in raw_candidates if c.width == 4 and c.kind == "float32"
                   and c.base_register == "rdx"]
        for first in scalars:
            offsets = {c.displacement for c in scalars if c.base_register == first.base_register}
            if first.displacement + 4 in offsets and first.displacement + 8 in offsets:
                candidates.append(GetterFieldCandidate(
                    first.displacement, 12, first.instruction_offset, first.instruction_hex,
                    "float32x3", first.base_register
                ))
        best: ValueField | None = None
        best_score: tuple[float, int] | None = None
        ambiguous = False
        for candidate in candidates:
            read_size = 16 if candidate.width == 16 else 12
            good = 0
            raw_values = self._read_many([(owner + candidate.displacement, read_size) for owner in owners])
            for raw in raw_values:
                if raw is None:
                    continue
                vec = _floats3(raw)
                if vec is None or max(abs(vec.x), abs(vec.y), abs(vec.z)) > bounds:
                    continue
                if unit_vector:
                    magnitude = vec.length()
                    if not 0.70 <= magnitude <= 1.30:
                        continue
                good += 1
            tested = len(owners)
            if good < min_support or tested == 0:
                continue
            confidence = good / tested
            row = ValueField(getter_symbol, candidate.displacement, candidate.base_register,
                             candidate.kind, good, tested, confidence, candidate.width)
            score = (row.confidence, row.support)
            if best_score is None or score > best_score:
                best, best_score, ambiguous = row, score, False
            elif score == best_score and best is not None and row.displacement != best.displacement:
                ambiguous = True
        # Never select an arbitrary field when multiple candidates look equally
        # plausible. An unresolved bone/camera vector is safer than bad geometry.
        if ambiguous:
            best = None
        self._field_cache[key] = best
        return best

    def resolve_quaternion_field(
        self, getter_symbol: str, owner_objects: Iterable[int], *, min_support: int = 1
    ) -> ValueField | None:
        owners = tuple(dict.fromkeys(int(p) for p in owner_objects if _is_ptr(p)))
        key = (getter_symbol, owners[:16], "quaternion", int(min_support))
        if key in self._field_cache:
            return self._field_cache[key]
        candidates = [c for c in self.candidates(getter_symbol)
                      if c.width == 16 and c.base_register == "rdx"]
        best: ValueField | None = None
        best_score: tuple[float, int] | None = None
        ambiguous = False
        for candidate in candidates:
            good = 0
            raw_values = self._read_many([(owner + candidate.displacement, 16) for owner in owners])
            for raw in raw_values:
                if raw is None:
                    continue
                values = struct.unpack("<ffff", raw)
                norm = sum(v * v for v in values)
                if all(math.isfinite(v) for v in values) and 0.25 <= norm <= 2.25:
                    good += 1
            if good < min_support or not owners:
                continue
            row = ValueField(getter_symbol, candidate.displacement, candidate.base_register,
                             "quaternion", good, len(owners), good / len(owners), 16)
            score = (row.confidence, row.support)
            if best_score is None or score > best_score:
                best, best_score, ambiguous = row, score, False
            elif score == best_score and best is not None and row.displacement != best.displacement:
                ambiguous = True
        if ambiguous:
            best = None
        self._field_cache[key] = best
        return best

    def resolve_scalar_field(
        self, getter_symbol: str, owner_objects: Iterable[int], *,
        kind: str = "int", minimum: float = -1.0e9, maximum: float = 1.0e9,
        min_unique: int = 1,
    ) -> ValueField | None:
        owners = tuple(dict.fromkeys(int(p) for p in owner_objects if _is_ptr(p)))
        key = (getter_symbol, owners[:16], "scalar", kind, float(minimum), float(maximum), int(min_unique))
        if key in self._field_cache:
            return self._field_cache[key]
        widths = {"int": {4}, "bool": {1, 4}, "float": {4}, "pointer": {8}}
        # Scalar/reference/bool getters use the ordinary x64 `this` register.
        # Do not use RDX candidates for these signatures.
        candidates = [c for c in self.candidates(getter_symbol)
                      if c.width in widths.get(kind, {4}) and c.base_register == "rcx"]
        best: ValueField | None = None
        best_score: tuple[float, int, int] | None = None
        ambiguous = False
        for candidate in candidates:
            values: list[float] = []
            raw_values = self._read_many([(owner + candidate.displacement, candidate.width) for owner in owners])
            for raw in raw_values:
                if raw is None:
                    continue
                try:
                    if kind == "pointer": value = float(struct.unpack("<Q", raw)[0])
                    elif kind == "bool": value = float(raw[0] if candidate.width == 1 else struct.unpack("<I", raw)[0])
                    elif kind == "float": value = float(struct.unpack("<f", raw)[0])
                    else: value = float(struct.unpack("<i", raw)[0])
                except (IndexError, struct.error):
                    continue
                if not math.isfinite(value) or not minimum <= value <= maximum:
                    continue
                values.append(value)
            unique = len(set(values))
            if len(values) < 1 or unique < min_unique:
                continue
            confidence = len(values) / max(1, len(owners))
            row = ValueField(getter_symbol, candidate.displacement, candidate.base_register,
                             candidate.kind, len(values), len(owners), confidence, candidate.width)
            score = (row.confidence, unique, row.support)
            if best_score is None or score > best_score:
                best, best_score, ambiguous = row, score, False
            elif score == best_score and best is not None and row.displacement != best.displacement:
                ambiguous = True
        if ambiguous:
            best = None
        self._field_cache[key] = best
        return best

    def read_vector(self, owner: int, field: ValueField | None) -> Vec3 | None:
        if field is None or not _is_ptr(owner):
            return None
        raw = _read_exact(self.read_memory, owner + field.displacement, 16 if field.width == 16 else 12)
        return _floats3(raw) if raw else None

    def read_quaternion(self, owner: int, field: ValueField | None) -> tuple[float, float, float, float] | None:
        if field is None or not _is_ptr(owner):
            return None
        raw = _read_exact(self.read_memory, owner + field.displacement, 16)
        if raw is None:
            return None
        values = struct.unpack("<ffff", raw)
        norm = sum(v * v for v in values)
        if not all(math.isfinite(v) for v in values) or not 0.25 <= norm <= 2.25:
            return None
        inv = 1.0 / math.sqrt(norm)
        return tuple(v * inv for v in values)

    def read_scalar(self, owner: int, field: ValueField | None, *, kind: str = "int") -> int | float | bool | None:
        if field is None or not _is_ptr(owner):
            return None
        raw = _read_exact(self.read_memory, owner + field.displacement, field.kind == "byte" and 1 or field.width)
        if raw is None:
            return None
        try:
            if kind == "bool":
                value = raw[0] if len(raw) == 1 else struct.unpack("<I", raw[:4])[0]
                return bool(value) if value in (0, 1) else None
            if kind == "float":
                value = struct.unpack("<f", raw[:4])[0]
                return value if math.isfinite(value) else None
            if kind == "pointer":
                value = struct.unpack("<Q", raw[:8])[0]
                return value if _is_ptr(value) else None
            return struct.unpack("<i", raw[:4])[0]
        except struct.error:
            return None


class SkeletonLayoutResolver:
    """Resolve SkeletonModel arrays using this build's SkeletonConfig getters.

    Config scalar locations are inferred from the live x64 getter code. The resulting
    count/stride/quaternion/length and semantic-index values are validated against
    a live float[] payload before a layout is accepted.
    """

    CONFIG_GETTERS = {
        "count": ("SkeletonConfig.get_BonesCount", 2, 128),
        "stride": ("SkeletonConfig.get_BoneDataSize", 9, 16),
        "quaternion": ("SkeletonConfig.get_BoneDataLocalPositionOrientationOffset", 0, 12),
        "length": ("SkeletonConfig.get_BoneDataLengthOffset", 0, 15),
        "head": ("SkeletonConfig.get_Head1Index", 0, 127),
        "head2": ("SkeletonConfig.get_Head2Index", 0, 127),
        "neck": ("SkeletonConfig.get_NeckIndex", 0, 127),
        "spine2": ("SkeletonConfig.get_Spine2Index", 0, 127),
        "spine3": ("SkeletonConfig.get_Spine3Index", 0, 127),
        "legs": ("SkeletonConfig.get_LegsIndex", 0, 127),
        "root": ("SkeletonConfig.get_RootIndex", 0, 127),
    }

    def __init__(self, inspector: LiveGameAssemblyInspector, read_memory: Callable[[int, int], bytes]):
        self.inspector = inspector
        self.read_memory = read_memory
        self.getters = DynamicGetterReader(inspector, read_memory)
        self._config_class: int | None = None
        self._float_array_class: int | None = None

    def _probe_config_class(self) -> int | None:
        if self._config_class:
            return self._config_class
        wanted = "Models.References.Character.SkeletonConfig_TypeInfo"
        anchor = next((a for a in self.inspector.anchors if a.symbol == wanted), None)
        if anchor is None:
            return None
        probe = self.inspector.probe_anchor(anchor)
        if probe.class_name_verified:
            self._config_class = probe.class_pointer
        return self._config_class

    def _probe_float_array_class(self) -> int | None:
        if self._float_array_class:
            return self._float_array_class
        wanted = "float[]_TypeInfo"
        anchor = next((a for a in self.inspector.anchors if a.symbol == wanted), None)
        if anchor is None:
            return None
        probe = self.inspector.probe_anchor(anchor)
        if probe.class_name_verified:
            self._float_array_class = probe.class_pointer
        return self._float_array_class

    def _find_arrays(self, skeleton_object: int, required_floats: int):
        expected_array_class = self._probe_float_array_class()
        if not expected_array_class:
            return []
        body = _read_exact(self.read_memory, skeleton_object, 0x180)
        if body is None:
            return []
        rows = []
        for offset in range(0x10, len(body) - 7, 8):
            pointer = struct.unpack_from("<Q", body, offset)[0]
            if not _is_ptr(pointer):
                continue
            header = _read_exact(self.read_memory, pointer, 0x20)
            if header is None:
                continue
            klass, bounds, length = struct.unpack_from("<QQQ", header)
            if klass != expected_array_class or (bounds and not _is_ptr(bounds)):
                continue
            # SkeletonModel's packed float array should be close to the exact
            # bonesCount * boneDataSize cardinality. This rejects unrelated arrays.
            if length < required_floats or length > required_floats + 32 or length > 8192:
                continue
            payload = _read_exact(self.read_memory, pointer + 0x20, required_floats * 4)
            if payload is None:
                continue
            floats = struct.unpack("<" + "f" * required_floats, payload)
            rows.append((offset, pointer, int(length), floats))
        return rows

    def _config_values(self, config: int) -> dict[str, int]:
        result: dict[str, int] = {}
        for key, (symbol, low, high) in self.CONFIG_GETTERS.items():
            field = self.getters.resolve_scalar_field(
                symbol, [config], kind="int", minimum=low, maximum=high, min_unique=1,
            )
            value = self.getters.read_scalar(config, field, kind="int") if field else None
            if isinstance(value, int) and low <= value <= high:
                result[key] = value
        return result

    @staticmethod
    def _semantic_groups(values: Mapping[str, int], count: int) -> list[tuple[int, int, int, int]]:
        """Build only complete, distinct semantic index groups from live getters."""
        candidates = [(values["head"], values["neck"], values["spine3"], values["spine2"])]
        if "head2" in values:
            candidates.append((values["head2"], values["neck"], values["spine3"], values["spine2"]))
        return [group for group in candidates
                if len(set(group)) == 4 and all(isinstance(index, int) and 0 <= index < count for index in group)]

    @staticmethod
    def _pose_quality(data: Sequence[float], count: int, stride: int, qidx: int, length_idx: int) -> int:
        good = 0
        for index in range(count):
            base = index * stride
            q = data[base + qidx:base + qidx + 4]
            norm = sum(float(x) * float(x) for x in q)
            length = float(data[base + length_idx])
            if math.isfinite(norm) and 0.25 <= norm <= 2.25 and math.isfinite(length) and 0.0 <= length <= 3.0:
                good += 1
        return good

    def resolve(self, skeleton_objects: Iterable[int]) -> list[SkeletonLayout]:
        config_class = self._probe_config_class()
        if not config_class:
            return []
        layouts_by_skeleton: dict[int, dict[int, SkeletonLayout]] = {}
        for skeleton in dict.fromkeys(int(p) for p in skeleton_objects if _is_ptr(p)):
            body = _read_exact(self.read_memory, skeleton, 0x180)
            if body is None:
                continue
            for config_offset in range(0x10, len(body) - 7, 8):
                config_ptr = struct.unpack_from("<Q", body, config_offset)[0]
                if not _is_ptr(config_ptr):
                    continue
                klass_raw = _read_exact(self.read_memory, config_ptr, 8)
                if klass_raw is None or struct.unpack("<Q", klass_raw)[0] != config_class:
                    continue
                values = self._config_values(config_ptr)
                # RootIndex is optional. It is only used to add a pelvis marker;
                # the required head/neck/spine indices are sufficient for a rig.
                required = ("count", "stride", "quaternion", "length", "head", "neck", "spine2", "spine3")
                if not all(key in values for key in required):
                    continue
                count, stride = values["count"], values["stride"]
                qidx, length_idx = values["quaternion"], values["length"]
                if stride < 9 or stride > 16 or count * stride > 8192:
                    continue
                if qidx + 3 >= stride or length_idx >= stride:
                    continue
                groups = self._semantic_groups(values, count)
                if not groups:
                    continue
                for array_offset, array_ptr, array_length, data in self._find_arrays(skeleton, count * stride):
                    good = self._pose_quality(data, count, stride, qidx, length_idx)
                    if good < max(4, int(count * 0.80)):
                        continue
                    # Validate the semantic group by reconstructing a neutral pose;
                    # choose the first ordering that is vertically coherent.
                    valid_group = None
                    neutral = reconstruct_skeleton_points(
                        data, count=count, stride=stride, quaternion_index=qidx,
                        length_index=length_idx, origin=Vec3(0.0, 0.0, 0.0), yaw_radians=0.0,
                    )
                    if neutral:
                        for group in groups:
                            h, n, upper, chest = (neutral[x] for x in group)
                            if h.y > n.y > upper.y > chest.y and h.y - chest.y >= 0.18:
                                valid_group = group
                                break
                    if valid_group is None:
                        # A plausible float[] is not enough: the semantic bone order
                        # must also match the reconstructed pose. Reject uncertain rigs.
                        continue
                    layout = SkeletonLayout(
                        skeleton_object=skeleton, config_object=config_ptr,
                        data_array=array_ptr, count=count, stride=stride,
                        quaternion_index=qidx, length_index=length_idx,
                        group_indices=valid_group,
                        config_field_offset=config_offset,
                        data_field_offset=array_offset,
                        data_array_length=array_length,
                        root_index=values.get("root"),
                        head2_index=values.get("head2"),
                        legs_index=values.get("legs"),
                    )
                    layouts_by_skeleton.setdefault(skeleton, {})[array_ptr] = layout
        # Multiple distinct arrays with the same shape and plausible pose data are
        # ambiguous. Do not let dict insertion order choose a random rig buffer.
        return [next(iter(rows.values())) for rows in layouts_by_skeleton.values() if len(rows) == 1]

    def _decode_pose_array(
        self, layout: SkeletonLayout, current_array: int, header: bytes | None,
        payload: bytes | None, expected_array_class: int, origin: Vec3, yaw: float,
    ) -> tuple[Vec3, ...] | None:
        if not _is_ptr(current_array) or header is None or payload is None:
            return None
        klass, bounds, array_length = struct.unpack_from("<QQQ", header, 0)
        required_floats = layout.count * layout.stride
        if klass != expected_array_class or (bounds and not _is_ptr(bounds)):
            return None
        if array_length < required_floats or array_length > required_floats + 32 or array_length > 8192:
            return None
        if len(payload) != required_floats * 4:
            return None
        data = struct.unpack("<" + "f" * required_floats, payload)
        quality = self._pose_quality(
            data, layout.count, layout.stride, layout.quaternion_index, layout.length_index,
        )
        if quality < max(4, int(layout.count * 0.80)):
            return None
        return reconstruct_skeleton_points(
            data, count=layout.count, stride=layout.stride,
            quaternion_index=layout.quaternion_index, length_index=layout.length_index,
            origin=origin, yaw_radians=yaw,
        )

    def read_points_many(
        self, entries: Sequence[tuple[SkeletonLayout, Vec3, float]]
    ) -> list[tuple[Vec3, ...] | None]:
        """Read pose pointers/headers in shared batches, then decode each pose.

        Most rigs fit in a single 4 KiB read, so up to sixteen characters' pose
        arrays can share one mailbox exchange. Larger arrays use the session's
        bounded chunked reader individually.
        """
        if not entries:
            return []
        expected_array_class = self._probe_float_array_class()
        if not expected_array_class:
            return [None] * len(entries)
        pointer_rows = _read_many_exact(
            self.read_memory,
            [(layout.skeleton_object + layout.data_field_offset, 8) for layout, _, _ in entries],
        )
        current_arrays = [
            struct.unpack("<Q", raw)[0] if raw is not None else 0 for raw in pointer_rows
        ]
        header_indices = [i for i, pointer in enumerate(current_arrays) if _is_ptr(pointer)]
        headers_by_index: dict[int, bytes] = {}
        header_rows = _read_many_exact(
            self.read_memory, [(current_arrays[i], 0x20) for i in header_indices]
        )
        for index, raw in zip(header_indices, header_rows):
            if raw is not None:
                headers_by_index[index] = raw

        payload_indices: list[int] = []
        payload_requests: list[tuple[int, int]] = []
        large_payloads: dict[int, bytes | None] = {}
        for index, (layout, _, _) in enumerate(entries):
            header = headers_by_index.get(index)
            if header is None:
                continue
            klass, bounds, array_length = struct.unpack_from("<QQQ", header, 0)
            required_floats = layout.count * layout.stride
            if (klass != expected_array_class or (bounds and not _is_ptr(bounds))
                    or array_length < required_floats
                    or array_length > required_floats + 32 or array_length > 8192):
                continue
            size = required_floats * 4
            address = current_arrays[index] + 0x20
            if size <= 4096:
                payload_indices.append(index)
                payload_requests.append((address, size))
            else:
                large_payloads[index] = _read_exact(self.read_memory, address, size)

        payload_by_index: dict[int, bytes] = {}
        payload_rows = _read_many_exact(self.read_memory, payload_requests)
        for index, raw in zip(payload_indices, payload_rows):
            if raw is not None:
                payload_by_index[index] = raw
        payload_by_index.update({i: raw for i, raw in large_payloads.items() if raw is not None})

        output: list[tuple[Vec3, ...] | None] = [None] * len(entries)
        for index, (layout, origin, yaw) in enumerate(entries):
            output[index] = self._decode_pose_array(
                layout, current_arrays[index], headers_by_index.get(index),
                payload_by_index.get(index), expected_array_class, origin, yaw,
            )
        return output

    def read_points(self, layout: SkeletonLayout, origin: Vec3, yaw: float) -> tuple[Vec3, ...] | None:
        """Read the current pose-array pointer and validate its live type/shape."""
        return self.read_points_many(((layout, origin, yaw),))[0]



class ExternalSnapshotSampler:
    """Build FrameSnapshot objects from a driver-backed AIMS runtime session."""

    def __init__(self, session, inspector: LiveGameAssemblyInspector, root_report, viewport: ScreenViewport):
        self.session = session
        self.inspector = inspector
        self.report = root_report
        self.viewport = viewport
        self.getters = DynamicGetterReader(inspector, session.read_address)
        self.skeleton_resolver = SkeletonLayoutResolver(inspector, session.read_address)
        self.warnings: list[str] = []
        self.active_characters = tuple(root_report.active_battle_characters)
        self._known_character_objects = set(self.active_characters)
        self._character_class = self._verified_class_pointer(
            "Models.Models.BattleCharacter.BattleCharacterModel_TypeInfo"
        )
        self._character_array_class = self._verified_class_pointer(
            "Models.Models.BattleCharacter.BattleCharacterModel[]_TypeInfo"
        )
        self._roster_views = tuple(root_report.character_collection_views)
        self._dictionary_views = tuple(root_report.dictionary_views)
        self.camera_object = self._choose_camera()
        self.camera_fields = self._resolve_camera_fields()
        self.position_field = self.getters.resolve_vector_field(
            "BattleCharacterModel.get_CenterPosition", root_report.active_battle_characters,
            bounds=100000.0, min_support=max(1, min(2, len(root_report.active_battle_characters))),
        )
        self.transform_link = self._best_class_link(
            self.active_characters, "BattleCharacterModel.get_Transform",
            "Models.Models.TransformModel.CharacterTransformModel_TypeInfo"
        )
        self.replicated_transform_link = self._best_class_link(
            self.active_characters, "BattleCharacterModel.get_ReplicatedTransform",
            "Models.Models.CharacterReplicatedTransform.CharacterReplicatedTransformModel_TypeInfo"
        )
        self._transform_by_character = self._object_link_map(self.active_characters, self.transform_link)
        self._replicated_by_character = self._object_link_map(self.active_characters, self.replicated_transform_link)
        transform_objects = tuple(dict.fromkeys(self._transform_by_character.values()))
        replicated_objects = tuple(dict.fromkeys(self._replicated_by_character.values()))
        self.transform_axis_fields = {
            axis: self.getters.resolve_scalar_field(
                f"CharacterTransformModel.get_{axis.upper()}", transform_objects,
                kind="float", minimum=-100000.0, maximum=100000.0, min_unique=1,
            ) for axis in ("x", "y", "z")
        }
        if any(self.transform_axis_fields.values()):
            offsets = [field.displacement for field in self.transform_axis_fields.values() if field]
            if len(set(offsets)) != len(offsets):
                self.transform_axis_fields = {"x": None, "y": None, "z": None}
        self.transform_yaw_field = self.getters.resolve_scalar_field(
            "CharacterTransformModel.get_Yaw", transform_objects,
            kind="float", minimum=-720.0, maximum=720.0, min_unique=1,
        )
        self.replicated_position_field = self.getters.resolve_vector_field(
            "CharacterReplicatedTransformModel.get_Position", replicated_objects,
            bounds=100000.0, min_support=1,
        )
        self.velocity_field = self.getters.resolve_vector_field(
            "BattleCharacterModel.get_Velocity", root_report.active_battle_characters,
            bounds=500.0, min_support=1,
        )
        self.id_field = self.getters.resolve_scalar_field(
            "BattleCharacterModel.get_Id", root_report.active_battle_characters,
            kind="int", minimum=0, maximum=2**31 - 1, min_unique=1,
        )
        self.dead_field = self.getters.resolve_scalar_field(
            "BattleCharacterModel.get_IsDead", root_report.active_battle_characters,
            kind="bool", minimum=0, maximum=1, min_unique=1,
        )
        self.look_field = self.getters.resolve_vector_field(
            "BattleCharacterModel.get_LookDirection", root_report.active_battle_characters,
            bounds=2.0, unit_vector=True, min_support=1,
        )
        self.orientation_field = self.getters.resolve_quaternion_field(
            "BattleCameraModel.get_Orientation", [self.camera_object] if self.camera_object else []
        )
        self.camera_fov_field, self.camera_fov_object = self._resolve_camera_fov()
        self.private_link = self._best_class_link(
            root_report.active_battle_characters, "BattleCharacterModel.get_PrivateModel",
            "Models.Models.BattleCharacterPrivate.BattleCharacterPrivateModel_TypeInfo"
        )
        self._private_by_character = self._object_link_map(
            root_report.active_battle_characters, self.private_link
        )
        private_objects = tuple(dict.fromkeys(self._private_by_character.values()))
        self.health_link = self._best_class_link(
            private_objects, "BattleCharacterPrivateModel.get_Health",
            "Models.Models.Health.HealthModel_TypeInfo"
        )
        self._health_by_character = self._nested_object_link_map(
            self._private_by_character, self.health_link
        )
        health_objects = tuple(dict.fromkeys(self._health_by_character.values()))
        self.health_amount_field = self.getters.resolve_scalar_field(
            "HealthModel.get_Amount", health_objects, kind="float", minimum=0.0, maximum=100000.0, min_unique=1
        )
        self.health_max_field = self.getters.resolve_scalar_field(
            "HealthModel.get_MaxAmount", health_objects, kind="float", minimum=0.0, maximum=100000.0, min_unique=1
        )
        self.role_by_character = self._resolve_roles(root_report.active_battle_characters)
        self.player_battle_link = self._best_class_link(
            self.active_characters, "BattleCharacterModel.get_PlayerBattleModel",
            "Models.Models.PlayerBattle.PlayerBattleModel_TypeInfo"
        )
        self._skeleton_link = self._best_link(root_report.skeleton_links)
        skeletons = self._skeleton_objects(root_report.active_battle_characters)
        self.skeleton_layouts = self.skeleton_resolver.resolve(skeletons)
        self._skeleton_layout_by_obj = {x.skeleton_object: x for x in self.skeleton_layouts}
        self.names_by_id = self._resolve_names()
        self._last_name_refresh = time.monotonic()
        self.local_character = self._resolve_local_character()
        # Resolve the game's current AimTargetModel through BattleModel's getter.
        # This reports the native game's selected target, not generic combat intent.
        self.aim_target_link = self._best_class_link(
            self.report.battle_model_instances, "BattleModel.get_AimTargetModel",
            "Game.Battle.AimTargetModel_TypeInfo",
        )
        self.aim_target_by_battle = self._object_link_map(
            self.report.battle_model_instances, self.aim_target_link,
        )
        self.aim_target_objects = tuple(dict.fromkeys(self.aim_target_by_battle.values()))
        self.aim_target_has_field = self.getters.resolve_scalar_field(
            "AimTargetModel.get_HasTarget", self.aim_target_objects,
            kind="bool", minimum=0, maximum=1, min_unique=1,
        )
        self.aim_target_character_field = self.getters.resolve_scalar_field(
            "AimTargetModel.get_CharacterId", self.aim_target_objects,
            kind="int", minimum=0, maximum=2**31 - 1, min_unique=1,
        )
        if not self.camera_object or not all(self.camera_fields.get(k) for k in ("position", "forward", "right", "up")):
            self.warnings.append("Camera vector fields could not be uniquely resolved from current getter bytes.")
        if self.position_field is None and self.replicated_position_field is None and not all(self.transform_axis_fields.values()):
            self.warnings.append("No validated position source: CenterPosition, ReplicatedTransform.Position and Transform XYZ candidates all unresolved.")
        if not self.skeleton_layouts:
            self.warnings.append("No SkeletonModel config/data layout passed live class, array and quaternion-shape validation.")
        if self.orientation_field is not None and not all(self.camera_fields.get(k) for k in ("forward", "right", "up")):
            self.warnings.append("Camera basis is reconstructed from BattleCameraModel.get_Orientation quaternion.")
        if self.camera_fov_field is None:
            self.warnings.append("Unity Camera fieldOfView was not recoverable from a direct getter field; using configured vertical FOV.")
        if not self.private_link or not self.health_link:
            self.warnings.append("Health chain was not fully corroborated; health bars will be omitted.")
        if not self.role_by_character:
            self.warnings.append("Role/team classification is unavailable; unknown-team actors are shown neutrally and excluded from aim selection.")
        if not (self.aim_target_link and self.aim_target_has_field and self.aim_target_character_field):
            self.warnings.append("Native AimTargetModel engagement telemetry could not be fully resolved; engaged-first acquisition is unavailable.")
        self.warnings.append("SkeletonConfig exposes a BonesHierarchyData getter, but its live hierarchy payload format is not yet validated; only config-index semantic bones are emitted.")

    def _verified_class_pointer(self, symbol: str) -> int | None:
        anchor = next((a for a in self.inspector.anchors if a.symbol == symbol), None)
        if anchor is None:
            return None
        try:
            probe = self.inspector.probe_anchor(anchor)
            return probe.class_pointer if probe.class_name_verified else None
        except Exception:
            return None

    def _pointer_map(self, owners: Iterable[int], displacement: int) -> dict[int, int]:
        valid = tuple(dict.fromkeys(int(owner) for owner in owners if _is_ptr(int(owner))))
        rows = _read_many_exact(
            self.session.read_address, [(owner + int(displacement), 8) for owner in valid]
        )
        result: dict[int, int] = {}
        for owner, raw in zip(valid, rows):
            pointer = struct.unpack("<Q", raw)[0] if raw is not None else 0
            if _is_ptr(pointer):
                result[owner] = int(pointer)
        return result

    def refresh_roster(self) -> tuple[int, ...]:
        """Refresh array/List and dictionary rosters using batched class checks.

        Backing pointers are reread on each sample; candidate object headers are
        validated in shared-channel batches. A source that stops validating is
        discarded rather than allowing stale actor pointers to survive.
        """
        if not self._character_class:
            self.active_characters = ()
            return self.active_characters
        if not self._roster_views and not self._dictionary_views:
            self.active_characters = ()
            return self.active_characters

        array_candidates: list[int] = []
        dictionary_members: list[int] = []
        valid_sources = 0
        if self._character_array_class:
            for view in self._roster_views:
                array_address = int(view.array_address)
                if not view.direct_array and view.source_collection and view.source_field_offset is not None:
                    raw_ptr = _read_exact(
                        self.session.read_address,
                        int(view.source_collection) + int(view.source_field_offset), 8,
                    )
                    if raw_ptr is None:
                        continue
                    array_address = struct.unpack("<Q", raw_ptr)[0]
                if not _is_ptr(array_address):
                    continue
                header = _read_exact(self.session.read_address, array_address, 0x20)
                if header is None or struct.unpack_from("<Q", header, 0)[0] != self._character_array_class:
                    continue
                length = struct.unpack_from("<Q", header, 0x18)[0]
                if length > 4096:
                    continue
                payload = _read_exact(self.session.read_address, array_address + 0x20, int(length) * 8)
                if payload is None:
                    continue
                valid_sources += 1
                array_candidates.extend(
                    int(candidate) for (candidate,) in struct.iter_unpack("<Q", payload)
                    if _is_ptr(candidate)
                )

        for view in self._dictionary_views:
            members = refresh_dictionary_entries(
                view, character_class=self._character_class,
                read_memory=self.session.read_address,
                read_many=getattr(self.session, "read_many", None),
            )
            if members is None:
                continue
            valid_sources += 1
            dictionary_members.extend(members)  # already class-validated by the dictionary reader

        array_candidates = list(dict.fromkeys(array_candidates))
        class_rows = _read_many_exact(
            self.session.read_address, [(candidate, 8) for candidate in array_candidates]
        )
        found = [
            candidate for candidate, raw in zip(array_candidates, class_rows)
            if raw is not None and struct.unpack("<Q", raw)[0] == self._character_class
        ]
        found.extend(dictionary_members)
        if valid_sources:
            self.active_characters = tuple(dict.fromkeys(found))[:128]
        else:
            self.active_characters = ()
        return self.active_characters

    def _refresh_character_links(self, characters: Iterable[int]) -> None:
        characters = tuple(dict.fromkeys(int(x) for x in characters if _is_ptr(int(x))))
        if not characters:
            self.local_character = None
            self._known_character_objects.clear()
            self.role_by_character.clear()
            self.names_by_id.clear()
            self._transform_by_character.clear()
            self._replicated_by_character.clear()
            self._private_by_character.clear()
            self._health_by_character.clear()
            self._skeleton_layout_by_obj.clear()
            self.skeleton_layouts = []
            return
        newly_seen = tuple(x for x in characters if x not in self._known_character_objects)
        active = set(characters)
        # Trim every per-character cache to the active roster so stale object
        # addresses cannot survive a round transition or be mistaken for a new actor.
        for cache in (self._transform_by_character, self._replicated_by_character,
                      self._private_by_character, self._health_by_character,
                      self.role_by_character):
            for stale in set(cache) - active:
                cache.pop(stale, None)
        # Track only the current roster so an object address reused in a later
        # round is treated as newly discovered and gets its links revalidated.
        self._known_character_objects = active

        # Refresh independently changing object links in read batches. This avoids
        # one shared-memory round-trip per player for each pointer hop.
        if self.transform_link:
            current = self._pointer_map(characters, self.transform_link.displacement)
            for character in characters:
                if character in current: self._transform_by_character[character] = current[character]
                else: self._transform_by_character.pop(character, None)
        if self.replicated_transform_link:
            current = self._pointer_map(characters, self.replicated_transform_link.displacement)
            for character in characters:
                if character in current: self._replicated_by_character[character] = current[character]
                else: self._replicated_by_character.pop(character, None)
        if self.private_link and self.health_link:
            private_current = self._pointer_map(characters, self.private_link.displacement)
            for character in characters:
                if character in private_current: self._private_by_character[character] = private_current[character]
                else:
                    self._private_by_character.pop(character, None)
                    self._health_by_character.pop(character, None)
            private_objects = tuple(dict.fromkeys(private_current.values()))
            health_current = self._pointer_map(private_objects, self.health_link.displacement)
            reverse_private = {value: key for key, value in private_current.items()}
            for private_obj in private_objects:
                character = reverse_private.get(private_obj)
                health_obj = health_current.get(private_obj)
                if character is not None and health_obj:
                    self._health_by_character[character] = health_obj
                elif character is not None:
                    self._health_by_character.pop(character, None)

        now = time.monotonic()
        # Roles can change at round boundaries even when the same character
        # instances remain in the roster. Refresh the team map periodically.
        if newly_seen or now - getattr(self, "_last_role_refresh", 0.0) >= 2.0:
            role_scope = characters if not newly_seen else tuple(dict.fromkeys((*newly_seen, *characters)))
            refreshed_roles = self._resolve_roles(role_scope)
            # Replace the current roster's classification. Keeping old entries
            # can misclassify an actor after role changes or address reuse.
            self.role_by_character = {
                character: refreshed_roles.get(character, "unknown")
                for character in characters
            }
            self._last_role_refresh = now
        # Resolving names currently requires a bounded heap scan (up to 64 MiB).
        # Do it on roster changes or at a relaxed refresh interval, not every 2 s.
        last_name_refresh = getattr(self, "_last_name_refresh", now)
        if (now - last_name_refresh >= 15.0
                or (newly_seen and now - last_name_refresh >= 3.0)):
            self.names_by_id = self._resolve_names()
            self._last_name_refresh = now

        if self._skeleton_link:
            skeleton_by_character = self._pointer_map(characters, self._skeleton_link.displacement)
            current_skeletons = set(skeleton_by_character.values())
            # Drop entries for objects no longer in the active roster. This also
            # prevents reusing stale layouts when the game recycles an address.
            self._skeleton_layout_by_obj = {
                pointer: layout for pointer, layout in self._skeleton_layout_by_obj.items()
                if pointer in current_skeletons
            }
            unresolved = [pointer for pointer in current_skeletons
                          if pointer not in self._skeleton_layout_by_obj]
            if unresolved:
                for layout in self.skeleton_resolver.resolve(unresolved):
                    self._skeleton_layout_by_obj[layout.skeleton_object] = layout
            self.skeleton_layouts = list(self._skeleton_layout_by_obj.values())

        transform_objects = tuple(dict.fromkeys(self._transform_by_character.values()))
        replicated_objects = tuple(dict.fromkeys(self._replicated_by_character.values()))
        for axis in ("x", "y", "z"):
            if self.transform_axis_fields.get(axis) is None and transform_objects:
                self.transform_axis_fields[axis] = self.getters.resolve_scalar_field(
                    f"CharacterTransformModel.get_{axis.upper()}", transform_objects,
                    kind="float", minimum=-100000.0, maximum=100000.0, min_unique=1,
                )
        if self.replicated_position_field is None and replicated_objects:
            self.replicated_position_field = self.getters.resolve_vector_field(
                "CharacterReplicatedTransformModel.get_Position", replicated_objects, bounds=100000.0, min_support=1,
            )
        if self.transform_yaw_field is None and transform_objects:
            self.transform_yaw_field = self.getters.resolve_scalar_field(
                "CharacterTransformModel.get_Yaw", transform_objects, kind="float",
                minimum=-720.0, maximum=720.0, min_unique=1,
            )
        if self.local_character not in characters:
            self.local_character = self._resolve_local_character()

    @staticmethod
    def _best_link(links):
        if not links:
            return None
        ranked = sorted(links, key=lambda x: (-x.support_count, x.displacement))
        # Two different displacements with identical corroboration are not a
        # ranking problem; they are an unresolved offset. Fail closed.
        if len(ranked) > 1 and ranked[0].support_count == ranked[1].support_count \
                and ranked[0].displacement != ranked[1].displacement:
            return None
        return ranked[0]

    def _choose_camera(self) -> int | None:
        link = self._best_link(self.report.camera_links)
        if not link:
            return None
        for target in link.sample_targets:
            if _is_ptr(target):
                return target
        return None

    def _resolve_camera_fields(self) -> dict[str, ValueField | None]:
        if not self.camera_object:
            return {}
        fields = {}
        for key, symbol in (
            ("position", "BattleCameraModel.get_Position"),
            ("forward", "BattleCameraModel.get_Forward"),
            ("right", "BattleCameraModel.get_Right"),
            ("up", "BattleCameraModel.get_Up"),
        ):
            fields[key] = self.getters.resolve_vector_field(
                symbol, [self.camera_object], bounds=1.0e7,
                unit_vector=key != "position", min_support=1,
            )
        return fields

    def _skeleton_objects(self, characters: Iterable[int]) -> tuple[int, ...]:
        link = self._skeleton_link
        if not link:
            return ()
        return tuple(dict.fromkeys(self._pointer_map(characters, link.displacement).values()))

    def _best_class_link(self, owners, getter_symbol: str, target_type_symbol: str):
        owners = tuple(owners)
        if not owners:
            return None
        try:
            rows = self.inspector.corroborate_pointer_field(
                owners, getter_symbol, target_type_symbol, max_objects=min(1024, len(owners))
            )
        except Exception:
            return None
        return self._best_link(rows)

    def _object_link_map(self, owners, link) -> dict[int, int]:
        if not link:
            return {}
        return self._pointer_map(owners, link.displacement)

    def _nested_object_link_map(self, parent_by_owner: Mapping[int, int], link) -> dict[int, int]:
        if not link or not parent_by_owner:
            return {}
        parents = tuple(dict.fromkeys(parent_by_owner.values()))
        by_parent = self._pointer_map(parents, link.displacement)
        return {int(owner): by_parent[parent]
                for owner, parent in parent_by_owner.items() if parent in by_parent}

    def _resolve_camera_fov(self):
        anchor = next((a for a in self.inspector.anchors if a.symbol == "UnityEngine.Camera_TypeInfo"), None)
        if anchor is None:
            return None, None
        probe = self.inspector.probe_anchor(anchor)
        if not probe.class_name_verified or not probe.class_pointer:
            return None, None
        try:
            scan = self.session.scan_pointer_instances(probe.class_pointer, max_bytes=64 * 1024 * 1024, max_hits=128)
        except Exception:
            return None, None
        field = self.getters.resolve_scalar_field(
            "Camera.get_fieldOfView", scan.instances, kind="float",
            minimum=10.0, maximum=170.0, min_unique=1
        )
        if field is None:
            return None, None
        # scan_pointer_instances can return UI, preview and scene cameras. Without
        # a verified BattleCameraModel -> Unity Camera object link, choosing the
        # first plausible camera is nondeterministic and can silently use a UI FOV.
        # Accept only a unanimous/near-unanimous value set; otherwise use the
        # configured viewport FOV and leave a diagnostic rather than guessing.
        readings: list[tuple[int, float]] = []
        for camera in scan.instances:
            value = self.getters.read_scalar(camera, field, kind="float")
            if isinstance(value, float) and math.isfinite(value) and 10.0 <= value <= 170.0:
                readings.append((camera, value))
        if not readings:
            return None, None
        median = sorted(value for _, value in readings)[len(readings) // 2]
        consistent = [(camera, value) for camera, value in readings if abs(value - median) <= 0.5]
        if len(consistent) != len(readings):
            self.warnings.append(
                "Multiple Unity Camera FOV values disagree; no battle camera link is verified, so configured FOV is used."
            )
            return None, None
        return field, consistent[0][0]

    @staticmethod
    def _team_from_role(role: str) -> str | None:
        token = "".join(ch for ch in str(role).casefold() if ch.isalnum())
        if not token:
            return None
        if any(word in token for word in ("cop", "police", "officer", "lawenforcement")):
            return "law"
        if any(word in token for word in ("robber", "criminal", "thief", "burglar", "heister")):
            return "robber"
        return None

    @staticmethod
    def _role_category(role: str) -> str:
        token = "".join(ch for ch in str(role).casefold() if ch.isalnum())
        if token in {"cop", "police", "officer", "law", "lawenforcement"}:
            return "cop"
        if token in {"robber", "criminal", "thief", "burglar", "heister"}:
            return "criminal"
        # The game exposes IsCitizen separately from IsCivilian. Both are
        # neutral ESP categories; neither is treated as an opposing team.
        if token in {"civilian", "citizen", "bystander"}:
            return "civilian"
        if token in {"prisoner", "inmate"}:
            return "prisoner"
        return "unknown"

    @staticmethod
    def _classify_role_flags(flags: Mapping[str, bool | None]) -> str:
        """Classify from explicit flags; tolerate missing neutral-role getters.

        The two faction flags are required to identify a team. Civilian/prisoner
        getters are optional for enemy detection: when both faction flags are false
        and neutral flags are unavailable, the result remains unknown rather than
        guessing a civilian role.
        """
        cop = flags.get("cop")
        robber = flags.get("robber")
        if type(cop) is not bool or type(robber) is not bool:
            return "unknown"
        civilian = flags.get("civilian")
        prisoner = flags.get("prisoner")
        citizen = flags.get("citizen") is True
        if cop and robber:
            return "unknown"
        if cop:
            if civilian is True or prisoner is True:
                return "unknown"
            return "cop"
        if robber:
            if civilian is True or prisoner is True:
                return "unknown"
            return "robber"
        if civilian is True and prisoner is True:
            return "unknown"
        if civilian is True:
            return "civilian"
        if prisoner is True:
            return "prisoner"
        if citizen and (civilian is False or civilian is None) and prisoner is not True:
            return "citizen"
        return "unknown"

    def _resolve_roles(self, characters: Iterable[int]) -> dict[int, str]:
        # Resolve the role wrapper using the concrete generic implementation first;
        # interface TypeInfo can identify the interface, not the concrete object.
        data_link = self._best_class_link(
            characters, "BattleCharacterModel.get_Data", "Models.Data.BattleCharacterData_TypeInfo"
        )
        data_by_character = self._object_link_map(characters, data_link)
        common_link = self._best_class_link(
            data_by_character.values(), "BattleCharacterData.get_CommonData",
            "Models.Data.BattleCharacterCommonData_TypeInfo"
        )
        common_by_character = self._nested_object_link_map(data_by_character, common_link)
        role_link = None
        for role_type in (
            "Models.Models.PrimitiveModel.PrimitiveModel_PlayerRoleDescription__TypeInfo",
            "Models.Models.PrimitiveModel.IPrimitiveModel_PlayerRoleDescription__TypeInfo",
            "Models.References.Battle.PlayerRoleDescription_TypeInfo",
        ):
            role_link = self._best_class_link(
                common_by_character.values(), "BattleCharacterCommonData.get_Role", role_type
            )
            if role_link:
                break
        role_objects = self._nested_object_link_map(common_by_character, role_link)

        description_anchor = next((a for a in self.inspector.anchors
                                   if a.symbol == "Models.References.Battle.PlayerRoleDescription_TypeInfo"), None)
        if description_anchor is None:
            self.warnings.append("PlayerRoleDescription TypeInfo is unavailable; roles remain unknown.")
            return {}
        description_probe = self.inspector.probe_anchor(description_anchor)
        if not description_probe.class_name_verified or not description_probe.class_pointer:
            self.warnings.append("PlayerRoleDescription class pointer is not verified; roles remain unknown.")
            return {}

        description_by_character: dict[int, int] = {}
        for character, role_object in role_objects.items():
            body = _read_exact(self.session.read_address, role_object, 0x100)
            if body is None:
                continue
            # Some builds return PlayerRoleDescription directly; others wrap it
            # in PrimitiveModel<T>. Accept only a pointer with the exact verified
            # class pointer, not the first printable string in the object.
            if struct.unpack_from("<Q", body, 0)[0] == description_probe.class_pointer:
                description_by_character[int(character)] = role_object
                continue
            for off in range(0x10, len(body) - 7, 8):
                ptr = struct.unpack_from("<Q", body, off)[0]
                if not _is_ptr(ptr):
                    continue
                klass = _read_exact(self.session.read_address, ptr, 8)
                if klass and struct.unpack("<Q", klass)[0] == description_probe.class_pointer:
                    description_by_character[int(character)] = ptr
                    break

        descriptions = tuple(dict.fromkeys(description_by_character.values()))
        if not descriptions:
            return {}
        getter_names = {
            "citizen": "PlayerRoleDescription.get_IsCitizen",
            "civilian": "PlayerRoleDescription.get_IsCivilian",
            "cop": "PlayerRoleDescription.get_IsCop",
            "prisoner": "PlayerRoleDescription.get_IsPrisoner",
            "robber": "PlayerRoleDescription.get_IsRobber",
        }
        flag_values: dict[str, dict[int, bool]] = {}
        for flag, getter in getter_names.items():
            field = self.getters.resolve_scalar_field(
                getter, descriptions, kind="bool", minimum=0, maximum=1, min_unique=1,
            )
            if field is not None:
                flag_values[flag] = self.getters.read_scalar_many(descriptions, field, kind="bool")
        resolved: dict[int, str] = {}
        # Cop/robber are the two faction-defining flags. Requiring optional
        # civilian/prisoner getters as well caused otherwise valid faction data
        # to become wholly unknown when one neutral getter was absent in a build.
        if not all(flag in flag_values for flag in ("cop", "robber")):
            self.warnings.append("Cop/robber role getters could not both be resolved; team classification remains unknown.")
            return {character: "unknown" for character in description_by_character}
        if not all(flag in flag_values for flag in ("civilian", "prisoner")):
            self.warnings.append("A neutral-role getter is unavailable; faction classification remains usable, but some neutral roles may be unknown.")
        for character, description in description_by_character.items():
            flags = {
                name: values.get(description)
                for name, values in flag_values.items()
            }
            resolved[character] = self._classify_role_flags(flags)
        return resolved

    def _resolve_names(self) -> dict[int, str]:
        wanted = "Models.Models.BattleCharacterSlots.BattleCharacterSlotModel_TypeInfo"
        anchor = next((a for a in self.inspector.anchors if a.symbol == wanted), None)
        if anchor is None:
            self.warnings.append("BattleCharacterSlotModel TypeInfo anchor not found; player names unavailable.")
            return {}
        probe = self.inspector.probe_anchor(anchor)
        if not probe.class_name_verified or not probe.class_pointer:
            self.warnings.append("BattleCharacterSlotModel class pointer is not verified; names unavailable.")
            return {}
        try:
            scan = self.session.scan_pointer_instances(probe.class_pointer, max_bytes=64 * 1024 * 1024, max_hits=1500)
        except Exception:
            return {}
        slots = scan.instances
        id_field = self.getters.resolve_scalar_field(
            "BattleCharacterSlotModel.get_EntityId", slots, kind="int",
            minimum=0, maximum=2**31 - 1, min_unique=1,
        )
        nickname_candidates = [
            c for c in self.getters.candidates("BattleCharacterSlotModel.get_Nickname")
            if c.width == 8 and c.base_register == "rcx"
        ]
        nickname_offsets = {candidate.displacement for candidate in nickname_candidates}
        string_field = nickname_candidates[0] if len(nickname_offsets) == 1 and nickname_candidates else None
        if id_field is None or string_field is None:
            self.warnings.append("Slot name/EntityId getters could not be resolved from live method bytes.")
            return {}
        result: dict[int, str] = {}
        for slot in slots:
            entity_id = self.getters.read_scalar(slot, id_field, kind="int")
            ptr = self.getters.read_scalar(
                slot, ValueField("BattleCharacterSlotModel.get_Nickname", string_field.displacement,
                                 string_field.base_register, string_field.kind, 1, 1, 1.0, string_field.width), kind="pointer"
            )
            if not isinstance(entity_id, int) or not isinstance(ptr, int):
                continue
            name = self._read_il2cpp_string(ptr)
            if name:
                result[entity_id] = name
        return result

    def _read_il2cpp_string(self, address: int) -> str:
        header = _read_exact(self.session.read_address, address, 0x14)
        if header is None:
            return ""
        klass = struct.unpack_from("<Q", header, 0)[0]
        length = struct.unpack_from("<i", header, 0x10)[0]
        if not _is_ptr(klass) or length < 1 or length > 64:
            return ""
        raw = _read_exact(self.session.read_address, address + 0x14, length * 2)
        if raw is None:
            return ""
        try:
            return raw.decode("utf-16-le", errors="strict").replace("\x00", "")[:64]
        except UnicodeDecodeError:
            return ""

    def _resolve_local_character(self) -> int | None:
        if self.player_battle_link and self._character_class:
            player_type = self._verified_class_pointer("Models.Models.PlayerBattle.PlayerBattleModel_TypeInfo")
            if player_type:
                for character in self.active_characters:
                    raw = _read_exact(
                        self.session.read_address,
                        character + self.player_battle_link.displacement, 8,
                    )
                    if raw is None:
                        continue
                    pointer = struct.unpack("<Q", raw)[0]
                    if not _is_ptr(pointer):
                        continue
                    klass = _read_exact(self.session.read_address, pointer, 8)
                    if klass and struct.unpack("<Q", klass)[0] == player_type:
                        return character
        entity_links = self.report.battle_entities_links
        if not entity_links or not self.active_characters:
            return None
        entity_objects = tuple(dict.fromkeys(ptr for link in entity_links for ptr in link.sample_targets))
        char_anchor = next((a for a in self.inspector.anchors
                            if a.symbol == "Models.Models.BattleCharacter.BattleCharacterModel_TypeInfo"), None)
        if not char_anchor:
            return None
        class_probe = self.inspector.probe_anchor(char_anchor)
        if not class_probe.class_name_verified or not class_probe.class_pointer:
            return None
        matches = self.inspector.corroborate_pointer_field(
            entity_objects, "BattleEntitiesModel.get_Player",
            "Models.Models.BattleCharacter.BattleCharacterModel_TypeInfo", max_objects=128,
        )
        if not matches:
            return None
        return matches[0].sample_targets[0] if matches[0].sample_targets else None

    def _character_position(self, character: int) -> Vec3 | None:
        direct = self.getters.read_vector(character, self.position_field)
        if direct is not None:
            return direct
        replicated = self._replicated_by_character.get(character)
        if replicated:
            value = self.getters.read_vector(replicated, self.replicated_position_field)
            if value is not None:
                return value
        transform = self._transform_by_character.get(character)
        if transform:
            values = [self.getters.read_scalar(transform, self.transform_axis_fields.get(axis), kind="float")
                      for axis in ("x", "y", "z")]
            if all(isinstance(value, float) and math.isfinite(value) for value in values):
                return Vec3(float(values[0]), float(values[1]), float(values[2]))
        return None

    def _character_look(self, character: int) -> Vec3 | None:
        look = self.getters.read_vector(character, self.look_field)
        transform = self._transform_by_character.get(character)
        yaw = (self.getters.read_scalar(transform, self.transform_yaw_field, kind="float")
               if transform and self.transform_yaw_field else None)
        return _resolve_heading(look, yaw)

    def _camera_frame(self, sample_time: float) -> CameraFrame | None:
        if not self.camera_object:
            return None
        values = {key: self.getters.read_vector(self.camera_object, field)
                  for key, field in self.camera_fields.items()}
        position = values.get("position")
        forward, right, up = values.get("forward"), values.get("right"), values.get("up")
        if position is None:
            return None
        if forward is None or right is None or up is None:
            q = self.getters.read_quaternion(self.camera_object, self.orientation_field)
            if q is None:
                return None
            forward = Vec3(*_quat_rotate(q, (0.0, 0.0, 1.0)))
            right = Vec3(*_quat_rotate(q, (1.0, 0.0, 0.0)))
            up = Vec3(*_quat_rotate(q, (0.0, 1.0, 0.0)))
        fov = self.viewport.fov_deg
        if self.camera_fov_field is not None and self.camera_fov_object is not None:
            value = self.getters.read_scalar(self.camera_fov_object, self.camera_fov_field, kind="float")
            if isinstance(value, float) and 10.0 <= value <= 170.0:
                fov = value
        try:
            return CameraFrame(
                position=position, forward=forward, right=right, up=up,
                vertical_fov_deg=fov,
                width=self.viewport.width, height=self.viewport.height,
                sample_time=sample_time,
            )
        except (TypeError, ValueError):
            return None

    def _bone_map(
        self, character: int, position: Vec3, look: Vec3 | None, skeleton: int | None = None
    ) -> dict[str, Vec3]:
        if skeleton is None:
            if not self._skeleton_link:
                return {}
            raw = _read_exact(self.session.read_address, character + self._skeleton_link.displacement, 8)
            if raw is None:
                return {}
            skeleton = struct.unpack("<Q", raw)[0]
        layout = self._skeleton_layout_by_obj.get(skeleton)
        if layout is None:
            return {}
        heading = _resolve_heading(look)
        if heading is None:
            return {}
        yaw = math.atan2(heading.x, heading.z)
        points = self.skeleton_resolver.read_points(layout, position, yaw)
        if points is None:
            return {}
        return semantic_bones_from_points(
            points, layout.group_indices, root_index=layout.root_index,
            head2_index=layout.head2_index, legs_index=layout.legs_index,
        )

    def _read_native_aim_target_ids(self) -> tuple[set[int], bool]:
        if not (self.aim_target_objects and self.aim_target_has_field and self.aim_target_character_field):
            return set(), False
        objects = self.aim_target_objects
        has_by_object = self.getters.read_scalar_many(objects, self.aim_target_has_field, kind="bool")
        ids_by_object = self.getters.read_scalar_many(objects, self.aim_target_character_field, kind="int")
        selected: set[int] = set()
        for obj in objects:
            if has_by_object.get(obj) is True:
                character_id = ids_by_object.get(obj)
                if isinstance(character_id, int) and 0 <= character_id <= 2**31 - 1:
                    selected.add(character_id)
        return selected, True

    def sample(self, frame_id: int = 0) -> ExternalSample:
        now = time.monotonic()
        camera = self._camera_frame(now)
        if camera is None:
            diagnostics = SamplingDiagnostics(
                self.camera_object, dict(self.camera_fields), self.position_field,
                self.velocity_field, self.id_field, len(self.active_characters),
                0, len(self.skeleton_layouts), 0, tuple(self.warnings + ["No coherent camera snapshot."]),
            )
            return ExternalSample(None, diagnostics)
        self.refresh_roster()
        self._refresh_character_links(self.active_characters)
        characters = tuple(self.active_characters[:128])

        # Gather same-sized fields by owner class. The session sends these in
        # 128-range shared-memory batches instead of issuing one request per actor.
        direct_positions = self.getters.read_vector_many(characters, self.position_field)
        velocity_by_character = self.getters.read_vector_many(characters, self.velocity_field)
        raw_look_by_character = self.getters.read_vector_many(characters, self.look_field)
        id_by_character = self.getters.read_scalar_many(characters, self.id_field, kind="int")
        dead_by_character = self.getters.read_scalar_many(characters, self.dead_field, kind="bool")

        replicated_objects = tuple(dict.fromkeys(
            self._replicated_by_character[c] for c in characters if c in self._replicated_by_character
        ))
        replicated_positions = self.getters.read_vector_many(replicated_objects, self.replicated_position_field)
        transform_objects = tuple(dict.fromkeys(
            self._transform_by_character[c] for c in characters if c in self._transform_by_character
        ))
        transform_axes = {
            axis: self.getters.read_scalar_many(transform_objects, self.transform_axis_fields.get(axis), kind="float")
            for axis in ("x", "y", "z")
        }
        yaw_by_transform = self.getters.read_scalar_many(
            transform_objects, self.transform_yaw_field, kind="float"
        )
        health_objects = tuple(dict.fromkeys(
            self._health_by_character[c] for c in characters if c in self._health_by_character
        ))
        health_by_object = self.getters.read_scalar_many(
            health_objects, self.health_amount_field, kind="float"
        )
        health_max_by_object = self.getters.read_scalar_many(
            health_objects, self.health_max_field, kind="float"
        )
        skeleton_by_character = (
            self._pointer_map(characters, self._skeleton_link.displacement)
            if self._skeleton_link else {}
        )

        position_by_character: dict[int, Vec3] = {}
        resolved_look_by_character: dict[int, Vec3 | None] = {}
        for pointer in characters:
            position = direct_positions.get(pointer)
            if position is None:
                replicated = self._replicated_by_character.get(pointer)
                position = replicated_positions.get(replicated) if replicated else None
            if position is None:
                transform = self._transform_by_character.get(pointer)
                if transform:
                    xyz = [transform_axes[axis].get(transform) for axis in ("x", "y", "z")]
                    if all(isinstance(value, float) and math.isfinite(value) for value in xyz):
                        position = Vec3(float(xyz[0]), float(xyz[1]), float(xyz[2]))
            if position is None:
                continue
            position_by_character[pointer] = position
            # Preserve the batch-read look vectors. Previously this local map
            # shadowed the batch result, silently discarding every valid getter read.
            look = raw_look_by_character.get(pointer)
            transform = self._transform_by_character.get(pointer)
            transform_yaw = yaw_by_transform.get(transform) if transform else None
            resolved_look_by_character[pointer] = _resolve_heading(look, transform_yaw)

        # Skeleton float[] pointers, array headers and normal-sized pose payloads
        # are read in cohorts. The session splits each cohort at the negotiated
        # 128-range / 64-KiB shared-memory protocol limit.
        bone_jobs: list[tuple[int, SkeletonLayout, Vec3, float]] = []
        for pointer, position in position_by_character.items():
            skeleton = skeleton_by_character.get(pointer)
            layout = self._skeleton_layout_by_obj.get(skeleton) if skeleton else None
            if layout is None:
                continue
            look = resolved_look_by_character.get(pointer)
            if look is None or not look.finite() or math.hypot(look.x, look.z) <= 0.1:
                continue
            yaw = math.atan2(look.x, look.z)
            bone_jobs.append((pointer, layout, position, yaw))
        if self.skeleton_layouts and position_by_character and not bone_jobs:
            warning = "Character heading unavailable; skeleton world positions omitted instead of assuming yaw zero."
            if warning not in self.warnings:
                self.warnings.append(warning)
        pose_rows = self.skeleton_resolver.read_points_many(
            [(layout, position, yaw) for _, layout, position, yaw in bone_jobs]
        )
        bones_by_character: dict[int, dict[str, Vec3]] = {}
        bone_count = 0
        for (pointer, layout, _position, _yaw), points in zip(bone_jobs, pose_rows):
            if points is None:
                continue
            bones = semantic_bones_from_points(
                points, layout.group_indices, root_index=layout.root_index,
                head2_index=layout.head2_index, legs_index=layout.legs_index,
            )
            bones_by_character[pointer] = bones
            bone_count += len(bones)

        characters_out: list[CharacterFrame] = []
        local_role = self.role_by_character.get(self.local_character, "") if self.local_character else ""
        local_team = self._team_from_role(local_role)
        selected_target_ids, engagement_known = self._read_native_aim_target_ids()
        for pointer, position in position_by_character.items():
            velocity = velocity_by_character.get(pointer, Vec3(0.0, 0.0, 0.0))
            bones = bones_by_character.get(pointer, {})
            entity_id_value = id_by_character.get(pointer)
            entity_id = str(entity_id_value if isinstance(entity_id_value, int) else f"0x{pointer:X}")
            dead_value = dead_by_character.get(pointer)
            alive_known = dead_value is not None
            alive = not bool(dead_value) if alive_known else False
            health_object = self._health_by_character.get(pointer)
            health = health_by_object.get(health_object) if health_object else None
            health_max = health_max_by_object.get(health_object) if health_object else None
            role = self.role_by_character.get(pointer, "")
            actor_team = self._team_from_role(role)
            role_known = actor_team is not None and local_team is not None
            is_enemy = actor_team != local_team if role_known else False
            actor_engaged = isinstance(entity_id_value, int) and entity_id_value in selected_target_ids
            characters_out.append(CharacterFrame(
                entity_id=entity_id, display_name=self.names_by_id.get(entity_id_value, "")
                if isinstance(entity_id_value, int) else "", position=position, bones=bones,
                is_enemy=is_enemy, team_known=role_known, is_alive=alive, is_alive_known=alive_known,
                is_engaged=actor_engaged, is_engaged_known=engagement_known,
                line_of_sight=False, line_of_sight_known=False, velocity=velocity,
                velocity_known=self.velocity_field is not None and pointer in velocity_by_character, sample_time=now,
                health=health if isinstance(health, float) else None,
                health_max=health_max if isinstance(health_max, float) else None, role=role,
                role_category=self._role_category(role),
            ))
        frame = FrameSnapshot(camera, characters_out, now, frame_id)
        diagnostics = SamplingDiagnostics(
            self.camera_object, dict(self.camera_fields), self.position_field,
            self.velocity_field, self.id_field, len(self.active_characters),
            len(characters_out), len(self.skeleton_layouts), bone_count, tuple(self.warnings),
        )
        return ExternalSample(frame, diagnostics)


def screen_window_for_pid(pid: int) -> tuple[int, int, int, int] | None:
    """Return client screen rect (x,y,width,height) for the largest visible game window."""
    if __import__("os").name != "nt":
        return None
    import ctypes
    from ctypes import wintypes
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    candidates = []
    enum_proc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    user32.GetClientRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
    user32.ClientToScreen.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.POINT)]
    def visit(hwnd, _param):
        owner = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
        if owner.value != pid or not user32.IsWindowVisible(hwnd) or user32.IsIconic(hwnd):
            return True
        rect = wintypes.RECT()
        if not user32.GetClientRect(hwnd, ctypes.byref(rect)):
            return True
        width, height = rect.right - rect.left, rect.bottom - rect.top
        if width >= 320 and height >= 200:
            point = wintypes.POINT(0, 0)
            user32.ClientToScreen(hwnd, ctypes.byref(point))
            candidates.append((width * height, point.x, point.y, width, height))
        return True
    user32.EnumWindows(enum_proc(visit), 0)
    if not candidates:
        return None
    _, x, y, w, h = max(candidates)
    return x, y, w, h
