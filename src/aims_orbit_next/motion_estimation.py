"""Low-latency alpha-beta-gamma motion estimation for AIMS Aim AI.

Tracks are maintained independently for each entity and semantic bone. The estimator
uses a constant-acceleration state model, rejects stale timestamps and resets on
teleports/implausible residuals instead of converting them into extreme aim leads.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
import math
from typing import Dict, Tuple

from .aim_engine import FrameSnapshot, Vec3


@dataclass
class _MotionTrack:
    sample_time: float
    position: Vec3
    velocity: Vec3
    acceleration: Vec3
    samples: int = 1
    residual_ema: float = 0.0
    dt_ema: float = 0.0
    quality_ema: float = 0.25


class MotionEstimator:
    """Per-entity/per-bone alpha-beta-gamma tracker with confidence output."""

    def __init__(
        self, *, max_speed_mps: float = 55.0, max_accel_mps2: float = 100.0,
        history_ttl_s: float = 2.0, max_gap_s: float = 0.25,
        teleport_distance_m: float = 7.0,
    ):
        self.max_speed_mps = float(max_speed_mps)
        self.max_accel_mps2 = float(max_accel_mps2)
        self.history_ttl_s = float(history_ttl_s)
        self.max_gap_s = float(max_gap_s)
        self.teleport_distance_m = float(teleport_distance_m)
        self._history: Dict[Tuple[str, str], _MotionTrack] = {}
        self._entity_history: Dict[str, _MotionTrack] = {}

    @staticmethod
    def _clamp_vector(value: Vec3, maximum: float) -> Vec3:
        magnitude = value.length()
        if not math.isfinite(magnitude):
            return Vec3(0.0, 0.0, 0.0)
        if magnitude > maximum > 0.0:
            return value * (maximum / magnitude)
        return value

    def reset(self) -> None:
        self._history.clear()
        self._entity_history.clear()

    def _update_track(
        self, history: dict, key, now: float, measurement: Vec3, smoothing: float,
    ) -> tuple[Vec3, Vec3, float]:
        previous = history.get(key)
        if not math.isfinite(now) or not measurement.finite():
            # Never persist invalid samples: one NaN can poison all later deltas.
            history.pop(key, None)
            return Vec3(0.0, 0.0, 0.0), Vec3(0.0, 0.0, 0.0), 0.0
        if previous is None:
            history[key] = _MotionTrack(now, measurement, Vec3(0.0, 0.0, 0.0), Vec3(0.0, 0.0, 0.0))
            return Vec3(0.0, 0.0, 0.0), Vec3(0.0, 0.0, 0.0), 0.0

        dt = now - previous.sample_time
        displacement = measurement - previous.position
        distance = displacement.length()
        if not math.isfinite(dt) or dt < 0.004 or dt > self.max_gap_s:
            history[key] = _MotionTrack(now, measurement, Vec3(0.0, 0.0, 0.0), Vec3(0.0, 0.0, 0.0))
            return Vec3(0.0, 0.0, 0.0), Vec3(0.0, 0.0, 0.0), 0.0

        raw_speed = distance / dt
        predicted = previous.position + previous.velocity * dt + previous.acceleration * (0.5 * dt * dt)
        residual = measurement - predicted
        residual_limit = max(2.25, self.max_speed_mps * dt * 1.75)
        if (distance > self.teleport_distance_m or raw_speed > self.max_speed_mps * 1.8
                or residual.length() > residual_limit):
            # Treat discontinuities as a new track. Never turn a teleport into a huge lead.
            history[key] = _MotionTrack(now, measurement, Vec3(0.0, 0.0, 0.0), Vec3(0.0, 0.0, 0.0))
            return Vec3(0.0, 0.0, 0.0), Vec3(0.0, 0.0, 0.0), 0.0

        # Estimate observation quality from innovation and sample timing. This makes
        # confidence respond to jitter/noisy pose reads, not merely the number of frames.
        dt_ema = dt if previous.dt_ema <= 0.0 else previous.dt_ema * 0.85 + dt * 0.15
        timing_jitter = abs(dt - dt_ema) / max(0.008, dt_ema)
        timing_quality = math.exp(-min(3.0, timing_jitter) * 0.65)
        residual_scale = max(0.12, self.max_speed_mps * dt * 0.18)
        instant_quality = math.exp(-residual.length() / residual_scale)
        quality_ema = previous.quality_ema * 0.72 + instant_quality * 0.28
        residual_ema = previous.residual_ema * 0.75 + residual.length() * 0.25

        # Adaptive alpha-beta-gamma gains: position follows a valid pose promptly,
        # while velocity/acceleration updates are attenuated when the innovation is noisy.
        alpha = max(0.18, min(0.72, 0.18 + (1.0 - smoothing) * 0.54))
        beta_base = 0.045 + (1.0 - smoothing) * 0.19
        gamma_base = 0.0025 + (1.0 - smoothing) * 0.020
        beta = beta_base * (0.45 + 0.55 * instant_quality)
        gamma = gamma_base * instant_quality
        position = predicted + residual * alpha
        velocity = previous.velocity + residual * (beta / dt)
        acceleration = previous.acceleration + residual * (2.0 * gamma / (dt * dt))
        velocity = self._clamp_vector(velocity, self.max_speed_mps)
        acceleration = self._clamp_vector(acceleration, self.max_accel_mps2)
        samples = min(32, previous.samples + 1)
        history[key] = _MotionTrack(
            now, position, velocity, acceleration, samples, residual_ema, dt_ema, quality_ema
        )
        sample_confidence = min(1.0, max(0.0, (samples - 1) / 5.0))
        confidence = sample_confidence * max(0.0, min(1.0, quality_ema)) * timing_quality
        return velocity, acceleration, confidence

    def update(self, frame: FrameSnapshot, *, smoothing: float = 0.55) -> FrameSnapshot:
        smoothing = max(0.0, min(0.98, float(smoothing)))
        characters = []
        active_bones: set[Tuple[str, str]] = set()
        active_entities: set[str] = set()
        now = float(frame.sample_time)
        if not math.isfinite(now):
            raise ValueError("Frame sample_time must be finite")
        for actor in frame.characters:
            entity_id = str(actor.entity_id)
            active_entities.add(entity_id)
            entity_velocity, _entity_accel, entity_confidence = self._update_track(
                self._entity_history, entity_id, now, actor.position, smoothing,
            )
            if entity_confidence < 0.25 and actor.velocity_known and actor.velocity.finite() and actor.velocity.length() <= self.max_speed_mps:
                # Keep a validated game-provided velocity as a fallback while the
                # sample history warms up; it is not used as a bone acceleration.
                entity_velocity = self._clamp_vector(actor.velocity, self.max_speed_mps)

            velocities: dict[str, Vec3] = {}
            accelerations: dict[str, Vec3] = {}
            confidence_by_bone: dict[str, float] = {}
            for bone_name, position in actor.bones.items():
                key = (entity_id, str(bone_name))
                active_bones.add(key)
                velocity, acceleration, confidence = self._update_track(
                    self._history, key, now, position, smoothing,
                )
                velocities[bone_name] = velocity
                accelerations[bone_name] = acceleration
                confidence_by_bone[bone_name] = confidence

            characters.append(replace(
                actor, velocity=entity_velocity, bone_velocities=velocities,
                bone_accelerations=accelerations,
                bone_motion_confidence=confidence_by_bone,
            ))

        cutoff = now - self.history_ttl_s
        for key, track in list(self._history.items()):
            if track.sample_time < cutoff or (key not in active_bones and track.sample_time < now - 0.35):
                self._history.pop(key, None)
        for key, track in list(self._entity_history.items()):
            if track.sample_time < cutoff or (key not in active_entities and track.sample_time < now - 0.35):
                self._entity_history.pop(key, None)
        return replace(frame, characters=tuple(characters))
