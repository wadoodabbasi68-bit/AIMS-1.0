"""AIMS ORBIT deterministic rig, FOV and target-selection engine.

The engine is deliberately separated from the game-specific data provider. It consumes
coherent per-frame world-space snapshots and returns an angular correction proposal.
It does not read another process, write game memory, inject code, or load a driver.
The external runtime supplies validated world-space bone snapshots.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from math import atan2, degrees, exp, hypot, isfinite, sqrt, tan, radians
from typing import Dict, Iterable, Mapping, Optional, Sequence


@dataclass(frozen=True)
class Vec3:
    x: float
    y: float
    z: float

    def __add__(self, other: "Vec3") -> "Vec3":
        return Vec3(self.x + other.x, self.y + other.y, self.z + other.z)

    def __sub__(self, other: "Vec3") -> "Vec3":
        return Vec3(self.x - other.x, self.y - other.y, self.z - other.z)

    def __mul__(self, scalar: float) -> "Vec3":
        return Vec3(self.x * scalar, self.y * scalar, self.z * scalar)

    __rmul__ = __mul__

    def dot(self, other: "Vec3") -> float:
        return self.x * other.x + self.y * other.y + self.z * other.z

    def cross(self, other: "Vec3") -> "Vec3":
        return Vec3(
            self.y * other.z - self.z * other.y,
            self.z * other.x - self.x * other.z,
            self.x * other.y - self.y * other.x,
        )

    def length(self) -> float:
        return sqrt(self.dot(self))

    def normalized(self) -> "Vec3":
        length = self.length()
        if length <= 1e-9:
            raise ValueError("Cannot normalize a zero-length vector")
        return self * (1.0 / length)

    def finite(self) -> bool:
        return isfinite(self.x) and isfinite(self.y) and isfinite(self.z)


@dataclass(frozen=True)
class CameraFrame:
    position: Vec3
    forward: Vec3
    right: Vec3
    up: Vec3
    vertical_fov_deg: float
    width: int
    height: int
    sample_time: float

    def validated_basis(self) -> tuple[Vec3, Vec3, Vec3]:
        if not (self.position.finite() and self.forward.finite() and self.right.finite() and self.up.finite()):
            raise ValueError("Camera contains non-finite vectors")
        if not (1.0 < self.vertical_fov_deg < 179.0):
            raise ValueError("Camera vertical FOV must be between 1 and 179 degrees")
        if self.width < 1 or self.height < 1:
            raise ValueError("Camera viewport dimensions must be positive")
        fwd = self.forward.normalized()
        right_raw = self.right.normalized()
        up_raw = self.up.normalized()
        if abs(fwd.dot(right_raw)) > 0.08 or abs(fwd.dot(up_raw)) > 0.08 or abs(right_raw.dot(up_raw)) > 0.08:
            raise ValueError("Camera basis vectors are not approximately orthogonal")
        # Re-orthogonalize small animation/float drift with Gram-Schmidt.
        right = (right_raw - fwd * right_raw.dot(fwd)).normalized()
        up = fwd.cross(right).normalized()
        if up.dot(up_raw) < 0.0:
            right = right * -1.0
            up = up * -1.0
        return fwd, right, up


@dataclass(frozen=True)
class CharacterFrame:
    entity_id: str
    position: Vec3
    bones: Mapping[str, Vec3]
    is_enemy: bool = True
    is_alive: bool = True
    is_engaged: bool = False
    line_of_sight: bool = True
    velocity: Vec3 = Vec3(0.0, 0.0, 0.0)
    velocity_known: bool = True
    sample_time: float = 0.0
    display_name: str = ""
    bone_velocities: Mapping[str, Vec3] = field(default_factory=dict)
    bone_accelerations: Mapping[str, Vec3] = field(default_factory=dict)
    health: float | None = None
    health_max: float | None = None
    role: str = ""
    line_of_sight_known: bool = True
    team_known: bool = True
    is_alive_known: bool = True
    is_engaged_known: bool = True
    bone_motion_confidence: Mapping[str, float] = field(default_factory=dict)
    role_category: str = "unknown"


@dataclass(frozen=True)
class FrameSnapshot:
    camera: CameraFrame
    characters: Sequence[CharacterFrame]
    sample_time: float
    frame_id: int = 0


@dataclass(frozen=True)
class AimConfig:
    enabled: bool = False
    target_bone: str = "head"
    acquisition_mode: str = "engaged_or_near"  # engaged_or_near | engaged_first | near_only | any
    fov_radius_deg: float = 8.0
    activation_distance_m: float = 35.0
    max_distance_m: float = 180.0
    smoothing_ms: float = 85.0
    smoothing_mode: str = "critically_damped"  # critically_damped | exponential
    max_turn_rate_deg_s: float = 240.0
    prediction_ms: float = 0.0
    require_line_of_sight: bool = False
    sticky_target: bool = True
    lock_hysteresis_deg: float = 1.0
    lock_min_duration_ms: float = 120.0
    target_priority: str = "balanced"  # balanced | crosshair | nearest | engaged
    max_sample_age_ms: float = 100.0
    aim_method: str = "classic"  # classic | aim_ai
    activation_mode: str = "hold"  # hold | toggle
    activation_key: str = "Mouse1"
    ai_prediction_horizon_ms: float = 100.0
    ai_acceleration_weight: float = 0.35
    ai_velocity_smoothing: float = 0.55
    ai_max_lead_m: float = 3.0
    ai_latency_compensation_ms: float = 0.0
    ai_max_prediction_ms: float = 350.0
    projectile_speed_mps: float = 0.0  # 0 = hitscan / no projectile flight time
    projectile_gravity_mps2: float = 0.0  # positive magnitude; world Y is up
    correction_deadzone_deg: float = 0.025
    max_future_sample_ms: float = 15.0
    mouse_counts_per_degree: float = 7.5
    max_mouse_counts_per_frame: int = 70
    activation_active: bool = True  # preview/replay gate; runtime evaluates the actual key

    def validate(self) -> None:
        if self.target_bone not in BONE_KEYS:
            raise ValueError(f"Unsupported target bone: {self.target_bone}")
        if self.acquisition_mode not in {"engaged_or_near", "engaged_first", "near_only", "any"}:
            raise ValueError(f"Unsupported acquisition mode: {self.acquisition_mode}")
        if self.smoothing_mode not in {"critically_damped", "exponential"}:
            raise ValueError(f"Unsupported smoothing mode: {self.smoothing_mode}")
        if self.target_priority not in {"balanced", "crosshair", "nearest", "engaged"}:
            raise ValueError(f"Unsupported target priority: {self.target_priority}")
        if self.aim_method not in {"classic", "aim_ai"}:
            raise ValueError(f"Unsupported aim method: {self.aim_method}")
        if self.activation_mode not in {"hold", "toggle"}:
            raise ValueError(f"Unsupported activation mode: {self.activation_mode}")
        if not isinstance(self.activation_key, str) or not self.activation_key.strip() or len(self.activation_key) > 24:
            raise ValueError("Activation key must be a non-empty Unity KeyCode name")
        checks = (
            (self.fov_radius_deg, 0.1, 45.0, "FOV radius"),
            (self.activation_distance_m, 0.0, 2000.0, "Activation distance"),
            (self.max_distance_m, 0.1, 5000.0, "Maximum distance"),
            (self.smoothing_ms, 1.0, 2000.0, "Smoothing"),
            (self.max_turn_rate_deg_s, 1.0, 2000.0, "Maximum turn rate"),
            (self.prediction_ms, 0.0, 200.0, "Prediction"),
            (self.lock_hysteresis_deg, 0.0, 10.0, "Lock hysteresis"),
            (self.lock_min_duration_ms, 0.0, 1000.0, "Minimum target lock duration"),
            (self.max_sample_age_ms, 1.0, 1000.0, "Maximum sample age"),
            (self.ai_prediction_horizon_ms, 0.0, 250.0, "AI prediction horizon"),
            (self.ai_acceleration_weight, 0.0, 1.5, "AI acceleration weight"),
            (self.ai_velocity_smoothing, 0.0, 0.98, "AI velocity smoothing"),
            (self.ai_max_lead_m, 0.0, 8.0, "AI maximum lead"),
            (self.ai_latency_compensation_ms, 0.0, 150.0, "AI latency compensation"),
            (self.ai_max_prediction_ms, 1.0, 600.0, "AI maximum prediction"),
            (self.projectile_speed_mps, 0.0, 3000.0, "Projectile speed"),
            (self.projectile_gravity_mps2, 0.0, 100.0, "Projectile gravity"),
            (self.correction_deadzone_deg, 0.0, 2.0, "Correction deadzone"),
            (self.max_future_sample_ms, 0.0, 100.0, "Maximum future sample skew"),
            (self.mouse_counts_per_degree, 0.1, 30.0, "Mouse counts per degree"),
        )
        for value, low, high, label in checks:
            if not isfinite(value) or not low <= value <= high:
                raise ValueError(f"{label} must be between {low:g} and {high:g}")
        if not isinstance(self.max_mouse_counts_per_frame, int) or not 1 <= self.max_mouse_counts_per_frame <= 250:
            raise ValueError("Maximum mouse counts per frame must be an integer between 1 and 250")


@dataclass(frozen=True)
class Projection:
    screen_x: float
    screen_y: float
    depth: float
    yaw_deg: float
    pitch_deg: float
    angular_error_deg: float


@dataclass(frozen=True)
class AimResult:
    target_id: Optional[str]
    target_name: str
    target_bone: str
    target_world: Optional[Vec3]
    projection: Optional[Projection]
    distance_m: Optional[float]
    engaged: bool
    candidates_considered: int
    yaw_correction_deg: float
    pitch_correction_deg: float
    reason: str
    prediction_confidence: float = 0.0


# Semantic names are stable UI choices. The game adapter supplies resolved world-space
# positions under these keys; we do not assume RRTool's 94-slot palette or numeric indices.
# Only expose joints that the current AIMS dump and live SkeletonConfig resolver
# can actually provide. Do not advertise limb bones until a validated hierarchy layout
# is available for this exact GameAssembly build.
BONE_KEYS: tuple[str, ...] = (
    "head", "head_top", "neck", "upper_chest", "chest", "pelvis",
)

BONE_LABELS: dict[str, str] = {
    "head": "Head",
    "head_top": "Head top (Head2)",
    "neck": "Neck",
    "upper_chest": "Upper chest (Spine3)",
    "chest": "Chest (Spine2)",
    "pelvis": "Root / pelvis (approx.)",
}


def normalize_bone_name(name: str) -> str:
    return "".join(ch for ch in name.casefold() if ch.isalnum())


class RigResolver:
    """Resolve semantic bone keys from an explicit, versioned alias map.

    A mapping is accepted only when exactly one live transform name matches one semantic
    bone. Ambiguous or absent joints are reported instead of silently falling back.
    """

    def __init__(self, aliases: Optional[Mapping[str, Sequence[str]]] = None):
        self.aliases = {key: tuple(values) for key, values in (aliases or {}).items()}

    def resolve(self, transform_names: Iterable[str]) -> tuple[dict[str, str], dict[str, str]]:
        available: dict[str, list[str]] = {}
        for raw in transform_names:
            available.setdefault(normalize_bone_name(raw), []).append(raw)
        mapping: dict[str, str] = {}
        issues: dict[str, str] = {}
        for semantic, names in self.aliases.items():
            if semantic not in BONE_KEYS:
                issues[semantic] = "Unknown semantic bone key"
                continue
            matches: list[str] = []
            for alias in names:
                matches.extend(available.get(normalize_bone_name(alias), []))
            matches = list(dict.fromkeys(matches))
            if len(matches) == 1:
                mapping[semantic] = matches[0]
            elif not matches:
                issues[semantic] = "No alias matched"
            else:
                issues[semantic] = "Ambiguous aliases: " + ", ".join(matches)
        reverse: dict[str, str] = {}
        duplicates: set[str] = set()
        for semantic, actual in mapping.items():
            if actual in reverse:
                issues[semantic] = f"Transform already mapped to {reverse[actual]}"
                duplicates.add(semantic)
                duplicates.add(reverse[actual])
            else:
                reverse[actual] = semantic
        for semantic in duplicates:
            mapping.pop(semantic, None)
        return mapping, issues


def project_world_point(camera: CameraFrame, point: Vec3) -> Optional[Projection]:
    """Project a world point using a camera basis and vertical FOV.

    Returns None for points behind the camera or outside numeric validity.
    """
    forward, right, up = camera.validated_basis()
    relative = point - camera.position
    depth = relative.dot(forward)
    if not isfinite(depth) or depth <= 1e-4:
        return None
    x_camera = relative.dot(right)
    y_camera = relative.dot(up)
    horizontal_distance = hypot(x_camera, depth)
    yaw = degrees(atan2(x_camera, depth))
    pitch = degrees(atan2(y_camera, horizontal_distance))
    angular = hypot(yaw, pitch)
    focal = (camera.height * 0.5) / tan(radians(camera.vertical_fov_deg * 0.5))
    screen_x = camera.width * 0.5 + x_camera * focal / depth
    screen_y = camera.height * 0.5 - y_camera * focal / depth
    values = (screen_x, screen_y, depth, yaw, pitch, angular)
    if not all(isfinite(v) for v in values):
        return None
    return Projection(screen_x, screen_y, depth, yaw, pitch, angular)


class AimEngine:
    """Fast per-frame target selection and angular correction proposal."""

    def __init__(self) -> None:
        self._locked_target_id: Optional[str] = None
        self._locked_since: float = 0.0
        self._yaw_rate = 0.0
        self._pitch_rate = 0.0
        self._last_yaw = 0.0
        self._last_pitch = 0.0

    def reset(self) -> None:
        self._locked_target_id = None
        self._locked_since = 0.0
        self._yaw_rate = 0.0
        self._pitch_rate = 0.0
        self._last_yaw = 0.0
        self._last_pitch = 0.0

    @staticmethod
    def _fresh(sample_time: float, now: float, max_age_ms: float, max_future_ms: float = 15.0) -> bool:
        if not isfinite(sample_time) or not isfinite(now):
            return False
        age_ms = (now - sample_time) * 1000.0
        return -max_future_ms <= age_ms <= max_age_ms

    @staticmethod
    def _predict_ai_point(
        origin: Vec3, point: Vec3, velocity: Vec3, acceleration: Vec3,
        cfg: AimConfig, sample_age_s: float, confidence: float,
    ) -> Vec3:
        """Predict a selected bone with bounded latency and optional projectile interception.

        For hitscan, use the configured horizon plus sample/transport latency. For
        projectiles, iteratively solve flight time from predicted target range.
        Acceleration is attenuated by the motion track confidence to avoid noisy leads.
        """
        confidence = max(0.0, min(1.0, float(confidence)))
        weighted_accel = acceleration * (cfg.ai_acceleration_weight * confidence)
        latency = max(0.0, sample_age_s) + cfg.ai_latency_compensation_ms / 1000.0
        horizon = cfg.ai_prediction_horizon_ms / 1000.0
        flight = horizon
        if cfg.projectile_speed_mps > 0.1:
            flight = max(0.0, (point - origin).length() / cfg.projectile_speed_mps)
            for _ in range(5):
                total = min(cfg.ai_max_prediction_ms / 1000.0, latency + flight)
                predicted = point + velocity * total + weighted_accel * (0.5 * total * total)
                next_flight = (predicted - origin).length() / cfg.projectile_speed_mps
                if abs(next_flight - flight) < 0.001:
                    flight = next_flight
                    break
                flight = max(0.0, min(2.0, next_flight))
        total_time = min(cfg.ai_max_prediction_ms / 1000.0, latency + flight)
        predicted = point + velocity * total_time + weighted_accel * (0.5 * total_time * total_time)
        lead = predicted - point
        lead_length = lead.length()
        if cfg.ai_max_lead_m <= 0.0:
            predicted = point
        elif lead_length > cfg.ai_max_lead_m:
            predicted = point + lead * (cfg.ai_max_lead_m / lead_length)
        if cfg.ai_max_lead_m > 0.0 and cfg.projectile_speed_mps > 0.1 and cfg.projectile_gravity_mps2 > 0.0:
            # Compensate projectile drop over flight time; do not apply gravity during
            # pre-existing sample/transport latency.
            drop = 0.5 * cfg.projectile_gravity_mps2 * min(flight, 1.5) ** 2
            predicted = predicted + Vec3(0.0, drop, 0.0)
        # Keep the complete lead (including ballistic drop) inside the configured cap.
        final_lead = predicted - point
        final_length = final_lead.length()
        if cfg.ai_max_lead_m <= 0.0:
            return point
        if final_length > cfg.ai_max_lead_m:
            predicted = point + final_lead * (cfg.ai_max_lead_m / final_length)
        return predicted

    @staticmethod
    def _activation_allowed(actor: CharacterFrame, distance: float, cfg: AimConfig) -> bool:
        if cfg.acquisition_mode == "any":
            return True
        if cfg.acquisition_mode == "near_only":
            return distance <= cfg.activation_distance_m
        if cfg.acquisition_mode in {"engaged_or_near", "engaged_first"}:
            return (actor.is_engaged_known and actor.is_engaged) or distance <= cfg.activation_distance_m
        return False

    @staticmethod
    def _candidate_score(actor: CharacterFrame, projection: Projection, distance: float, cfg: AimConfig) -> float:
        """Normalize target priority so it behaves consistently across FOV/range settings."""
        angular = max(0.0, projection.angular_error_deg) / max(0.1, cfg.fov_radius_deg)
        range_ratio = min(1.0, max(0.0, distance / max(0.1, cfg.max_distance_m)))
        engaged = actor.is_engaged_known and actor.is_engaged
        if cfg.target_priority == "crosshair":
            return angular
        if cfg.target_priority == "nearest":
            return 0.20 * angular + 0.80 * range_ratio
        if cfg.target_priority == "engaged":
            return angular + (0.0 if engaged else (0.18 if actor.is_engaged_known else 0.30))
        # Balanced is deliberately angle-dominant; proximity and confirmed game-target
        # state are tie-breakers, not permission to pull toward a distant screen edge.
        score = 0.82 * angular + 0.18 * range_ratio
        if engaged:
            score -= 0.06
        return score

    @staticmethod
    def _critically_damped_axis(error_deg: float, rate_deg_s: float, dt: float, omega: float) -> tuple[float, float]:
        """Exact critically-damped response for one angular axis; stable at variable frame times."""
        b = omega * error_deg - rate_deg_s
        decay = exp(-omega * dt)
        remaining = (error_deg + b * dt) * decay
        new_rate = (rate_deg_s + omega * b * dt) * decay
        movement = error_deg - remaining
        # Never carry a stored velocity through the target or create a reversal overshoot.
        if movement * error_deg < 0.0:
            movement = 0.0
            new_rate = 0.0
        elif abs(movement) > abs(error_deg):
            movement = error_deg
            new_rate = 0.0
        return movement, new_rate

    def update(self, frame: FrameSnapshot, cfg: AimConfig, delta_time: float) -> AimResult:
        cfg.validate()
        if not cfg.enabled:
            self.reset()
            return AimResult(None, "", cfg.target_bone, None, None, None, False, 0, 0.0, 0.0, "Aim assist disabled")
        if not cfg.activation_active:
            self.reset()
            return AimResult(None, "", cfg.target_bone, None, None, None, False, 0, 0.0, 0.0, "Activation key is not active")
        if not (0.0 < delta_time <= 0.25):
            self._locked_target_id = None
            self._locked_since = 0.0
            self._yaw_rate = self._pitch_rate = 0.0
            self._last_yaw = self._last_pitch = 0.0
            return AimResult(None, "", cfg.target_bone, None, None, None, False, 0, 0.0, 0.0, "Invalid frame delta")
        now = frame.sample_time
        if not self._fresh(frame.camera.sample_time, now, cfg.max_sample_age_ms, cfg.max_future_sample_ms):
            self.reset()
            return AimResult(None, "", cfg.target_bone, None, None, None, False, 0, 0.0, 0.0, "Camera sample is stale")

        candidates: list[tuple[CharacterFrame, Vec3, Projection, float, float, float]] = []
        for actor in frame.characters:
            if (not actor.entity_id or not actor.team_known or not actor.is_enemy
                    or not actor.is_alive_known or not actor.is_alive):
                continue
            if not self._fresh(actor.sample_time, now, cfg.max_sample_age_ms, cfg.max_future_sample_ms):
                continue
            if cfg.require_line_of_sight and not (actor.line_of_sight_known and actor.line_of_sight):
                continue
            distance = (actor.position - frame.camera.position).length()
            if not isfinite(distance) or distance > cfg.max_distance_m:
                continue
            if not self._activation_allowed(actor, distance, cfg):
                continue
            point = actor.bones.get(cfg.target_bone)
            if point is None or not point.finite():
                continue
            prediction_confidence = 0.0
            if cfg.aim_method == "aim_ai":
                tracked_velocity = actor.bone_velocities.get(cfg.target_bone)
                bone_acceleration = actor.bone_accelerations.get(cfg.target_bone, Vec3(0.0, 0.0, 0.0))
                prediction_confidence = actor.bone_motion_confidence.get(
                    cfg.target_bone, 1.0 if tracked_velocity is not None else 0.55
                )
                prediction_confidence = max(0.0, min(1.0, float(prediction_confidence)))
                if tracked_velocity is None:
                    # Fall back only when the runtime positively resolved the game's
                    # velocity getter. An unresolved getter is not evidence of zero motion.
                    bone_velocity = actor.velocity if actor.velocity_known else Vec3(0.0, 0.0, 0.0)
                    prediction_confidence = max(prediction_confidence, 0.35 if actor.velocity_known else 0.0)
                elif prediction_confidence < 0.5 and actor.velocity_known and actor.velocity.finite():
                    # During the first few samples, blend the model velocity with
                    # the bone track. This avoids an artificial zero-lead warm-up
                    # while the per-bone alpha-beta-gamma estimate gains confidence.
                    blend = prediction_confidence / 0.5
                    bone_velocity = actor.velocity * (1.0 - blend) + tracked_velocity * blend
                    prediction_confidence = max(prediction_confidence, 0.25)
                else:
                    bone_velocity = tracked_velocity
                if not bone_velocity.finite():
                    bone_velocity = Vec3(0.0, 0.0, 0.0)
                speed = bone_velocity.length()
                if speed > 55.0:
                    bone_velocity = bone_velocity * (55.0 / speed)
                sample_age_s = max(0.0, (now - actor.sample_time))
                point = self._predict_ai_point(
                    frame.camera.position, point, bone_velocity, bone_acceleration,
                    cfg, sample_age_s, prediction_confidence,
                )
            else:
                lead_seconds = cfg.prediction_ms / 1000.0
                if lead_seconds > 0.0 and actor.velocity_known and actor.velocity.finite():
                    point = point + actor.velocity * lead_seconds
            projection = project_world_point(frame.camera, point)
            fov_limit = cfg.fov_radius_deg
            if cfg.sticky_target and actor.entity_id == self._locked_target_id:
                fov_limit += cfg.lock_hysteresis_deg
            if projection is None or projection.angular_error_deg > fov_limit:
                continue
            score = self._candidate_score(actor, projection, distance, cfg)
            candidates.append((actor, point, projection, distance, prediction_confidence, score))

        if not candidates:
            self._locked_target_id = None
            self._locked_since = 0.0
            self._yaw_rate = self._pitch_rate = 0.0
            self._last_yaw = self._last_pitch = 0.0
            return AimResult(None, "", cfg.target_bone, None, None, None, False, 0, 0.0, 0.0,
                             "No valid bone target inside acquisition rules and FOV")

        if cfg.acquisition_mode == "engaged_first":
            engaged_candidates = [candidate for candidate in candidates
                                  if candidate[0].is_engaged_known and candidate[0].is_engaged]
            if engaged_candidates:
                candidates = engaged_candidates

        candidates.sort(key=lambda c: (c[5], c[2].angular_error_deg, c[3], c[0].entity_id))
        best = candidates[0]
        locked = next((c for c in candidates if c[0].entity_id == self._locked_target_id), None) if self._locked_target_id else None
        lock_age_ms = max(0.0, (now - self._locked_since) * 1000.0) if locked else float("inf")
        if cfg.sticky_target and locked:
            if lock_age_ms < cfg.lock_min_duration_ms:
                best = locked
            elif locked[2].angular_error_deg <= best[2].angular_error_deg + cfg.lock_hysteresis_deg:
                best = locked

        actor, point, projection, distance, prediction_confidence, _score = best
        if actor.entity_id != self._locked_target_id:
            self._locked_target_id = actor.entity_id
            self._locked_since = now
            self._yaw_rate = self._pitch_rate = 0.0
        tau = max(0.001, cfg.smoothing_ms / 1000.0)
        max_step = cfg.max_turn_rate_deg_s * delta_time
        if cfg.smoothing_mode == "critically_damped":
            omega = 4.0 / tau
            yaw_step, self._yaw_rate = self._critically_damped_axis(
                projection.yaw_deg, self._yaw_rate, delta_time, omega
            )
            pitch_step, self._pitch_rate = self._critically_damped_axis(
                projection.pitch_deg, self._pitch_rate, delta_time, omega
            )
        else:
            alpha = 1.0 - exp(-delta_time / tau)
            yaw_step = projection.yaw_deg * alpha
            pitch_step = projection.pitch_deg * alpha
            self._yaw_rate = yaw_step / delta_time
            self._pitch_rate = pitch_step / delta_time
        if hypot(projection.yaw_deg, projection.pitch_deg) <= cfg.correction_deadzone_deg:
            yaw_step = pitch_step = 0.0
            self._yaw_rate = self._pitch_rate = 0.0
        # Clamp the vector rate rather than each axis independently.
        step_magnitude = hypot(yaw_step, pitch_step)
        if step_magnitude > max_step:
            scale = max_step / step_magnitude
            yaw_step *= scale
            pitch_step *= scale
            self._yaw_rate = yaw_step / delta_time
            self._pitch_rate = pitch_step / delta_time
        self._last_yaw, self._last_pitch = yaw_step, pitch_step
        return AimResult(
            target_id=actor.entity_id,
            target_name=actor.display_name or actor.entity_id,
            target_bone=cfg.target_bone,
            target_world=point,
            projection=projection,
            distance_m=distance,
            engaged=actor.is_engaged,
            candidates_considered=len(candidates),
            yaw_correction_deg=yaw_step,
            pitch_correction_deg=pitch_step,
            reason="Target acquired",
            prediction_confidence=prediction_confidence,
        )


def sample_frame_from_json(data: Mapping[str, object], now: float) -> FrameSnapshot:
    """Parse the explicit AIMS demo/replay schema; timestamps refresh at import time."""
    camera_data = data["camera"]
    if not isinstance(camera_data, Mapping):
        raise ValueError("camera must be an object")

    def vector(raw: object, label: str) -> Vec3:
        if not isinstance(raw, Mapping):
            raise ValueError(f"{label} must be an object")
        v = Vec3(float(raw["x"]), float(raw["y"]), float(raw["z"]))
        if not v.finite():
            raise ValueError(f"{label} contains non-finite values")
        return v

    def json_bool(raw: Mapping[str, object], key: str, default: bool) -> bool:
        value = raw.get(key, default)
        if type(value) is not bool:
            raise ValueError(f"{key} must be a JSON boolean (true or false)")
        return value

    camera = CameraFrame(
        position=vector(camera_data["position"], "camera.position"),
        forward=vector(camera_data["forward"], "camera.forward"),
        right=vector(camera_data["right"], "camera.right"),
        up=vector(camera_data["up"], "camera.up"),
        vertical_fov_deg=float(camera_data.get("vertical_fov_deg", 60.0)),
        width=int(camera_data.get("width", 1920)),
        height=int(camera_data.get("height", 1080)),
        sample_time=now,
    )
    actors: list[CharacterFrame] = []
    raw_actors = data.get("characters", [])
    if not isinstance(raw_actors, list):
        raise ValueError("characters must be an array")
    for raw in raw_actors:
        if not isinstance(raw, Mapping):
            continue
        raw_bones = raw.get("bones", {})
        if not isinstance(raw_bones, Mapping):
            continue
        bones = {str(name): vector(value, f"{raw.get('id', '?')}.bones.{name}")
                 for name, value in raw_bones.items()}
        def vector_map(raw_map: object, label: str) -> dict[str, Vec3]:
            parsed: dict[str, Vec3] = {}
            if isinstance(raw_map, Mapping):
                for name, value in raw_map.items():
                    parsed[str(name)] = vector(value, f"{label}.{name}")
            return parsed

        actors.append(CharacterFrame(
            entity_id=str(raw.get("id", "")),
            display_name=str(raw.get("name", "")),
            position=vector(raw["position"], f"{raw.get('id', '?')}.position"),
            bones=bones,
            # Missing classification/validity metadata must never default to an
            # aim-eligible enemy. The checked-in sample explicitly supplies these.
            is_enemy=json_bool(raw, "is_enemy", False),
            is_alive=json_bool(raw, "is_alive", False),
            is_engaged=json_bool(raw, "is_engaged", False),
            line_of_sight=json_bool(raw, "line_of_sight", False),
            velocity=vector(raw.get("velocity", {"x": 0, "y": 0, "z": 0}), "velocity"),
            velocity_known=("velocity" in raw and json_bool(raw, "velocity_known", True)),
            sample_time=now,
            bone_velocities=vector_map(raw.get("bone_velocities", {}), "bone_velocities"),
            bone_accelerations=vector_map(raw.get("bone_accelerations", {}), "bone_accelerations"),
            health=(float(raw["health"]) if raw.get("health") is not None else None),
            health_max=(float(raw["health_max"]) if raw.get("health_max") is not None else None),
            role=str(raw.get("role", "")),
            line_of_sight_known=json_bool(raw, "line_of_sight_known", "line_of_sight" in raw),
            team_known=json_bool(raw, "team_known", False),
            is_alive_known=json_bool(raw, "is_alive_known", "is_alive" in raw),
            is_engaged_known=json_bool(raw, "is_engaged_known", "is_engaged" in raw),
            bone_motion_confidence={str(k): float(v) for k, v in raw.get("bone_motion_confidence", {}).items()}
                if isinstance(raw.get("bone_motion_confidence", {}), Mapping) else {},
            role_category=str(raw.get("role_category", "unknown"))[:24],
        ))
    return FrameSnapshot(camera=camera, characters=actors, sample_time=now,
                         frame_id=int(data.get("frame_id", 1)))


def config_to_dict(config: AimConfig) -> dict:
    config.validate()
    return {
        "schema_version": 1,
        "enabled": config.enabled,
        "target_bone": config.target_bone,
        "acquisition_mode": config.acquisition_mode,
        "fov_radius_deg": config.fov_radius_deg,
        "activation_distance_m": config.activation_distance_m,
        "max_distance_m": config.max_distance_m,
        "smoothing_ms": config.smoothing_ms,
        "smoothing_mode": config.smoothing_mode,
        "max_turn_rate_deg_s": config.max_turn_rate_deg_s,
        "prediction_ms": config.prediction_ms,
        "require_line_of_sight": config.require_line_of_sight,
        "sticky_target": config.sticky_target,
        "lock_hysteresis_deg": config.lock_hysteresis_deg,
        "lock_min_duration_ms": config.lock_min_duration_ms,
        "target_priority": config.target_priority,
        "max_sample_age_ms": config.max_sample_age_ms,
        "aim_method": config.aim_method,
        "activation_mode": config.activation_mode,
        "activation_key": config.activation_key,
        "ai_prediction_horizon_ms": config.ai_prediction_horizon_ms,
        "ai_acceleration_weight": config.ai_acceleration_weight,
        "ai_velocity_smoothing": config.ai_velocity_smoothing,
        "ai_max_lead_m": config.ai_max_lead_m,
        "ai_latency_compensation_ms": config.ai_latency_compensation_ms,
        "ai_max_prediction_ms": config.ai_max_prediction_ms,
        "projectile_speed_mps": config.projectile_speed_mps,
        "projectile_gravity_mps2": config.projectile_gravity_mps2,
        "correction_deadzone_deg": config.correction_deadzone_deg,
        "max_future_sample_ms": config.max_future_sample_ms,
        "mouse_counts_per_degree": config.mouse_counts_per_degree,
        "max_mouse_counts_per_frame": config.max_mouse_counts_per_frame,
    }


def config_from_dict(payload: Mapping[str, object]) -> AimConfig:
    """Load a validated runtime profile, ignoring unknown UI-only keys."""
    allowed = {field_name for field_name in AimConfig.__dataclass_fields__}
    values = {key: value for key, value in payload.items() if key in allowed}
    for key in ("enabled", "require_line_of_sight", "sticky_target"):
        if key in values:
            value = values[key]
            # bool("false") is True in Python. Reject strings/numbers instead of
            # silently enabling an option from a malformed or hand-edited profile.
            if type(value) is not bool:
                raise ValueError(f"{key} must be a JSON boolean (true or false)")
    for key in ("target_bone", "acquisition_mode", "aim_method", "activation_mode", "activation_key", "smoothing_mode", "target_priority"):
        if key in values:
            values[key] = str(values[key])
    # Migrate older UI profiles that offered bones the current dump cannot resolve.
    legacy_bones = {"spine": "chest", "spine2": "chest", "spine3": "upper_chest"}
    if "target_bone" in values:
        requested_bone = values["target_bone"].casefold()
        values["target_bone"] = legacy_bones.get(requested_bone, requested_bone)
        if values["target_bone"] not in BONE_KEYS:
            values["target_bone"] = "head"
    numeric = {
        "fov_radius_deg", "activation_distance_m", "max_distance_m", "smoothing_ms",
        "max_turn_rate_deg_s", "prediction_ms", "lock_hysteresis_deg", "lock_min_duration_ms", "max_sample_age_ms",
        "ai_prediction_horizon_ms", "ai_acceleration_weight", "ai_velocity_smoothing", "ai_max_lead_m",
        "ai_latency_compensation_ms", "ai_max_prediction_ms", "projectile_speed_mps",
        "projectile_gravity_mps2", "correction_deadzone_deg", "max_future_sample_ms",
        "mouse_counts_per_degree",
    }
    for key in numeric & values.keys():
        values[key] = float(values[key])
    if "max_mouse_counts_per_frame" in values:
        values["max_mouse_counts_per_frame"] = int(values["max_mouse_counts_per_frame"])
    config = AimConfig(**values)
    config.validate()
    return config
