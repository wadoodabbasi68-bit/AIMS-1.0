from __future__ import annotations

from dataclasses import dataclass, field
import json
import math
import time
from typing import Any


@dataclass(frozen=True)
class ScreenPoint:
    x: float
    y: float


@dataclass(frozen=True)
class EspEntity:
    entity_id: str
    name: str
    enemy: bool
    alive: bool
    distance_m: float
    root: ScreenPoint | None
    head: ScreenPoint | None
    bones: dict[str, ScreenPoint] = field(default_factory=dict)
    bounds: tuple[float, float, float, float] | None = None
    visible: bool = True
    visibility_known: bool = True
    health: float | None = None
    health_max: float | None = None
    team_known: bool = True


@dataclass(frozen=True)
class TelemetryFrame:
    pid: int
    sequence: int
    timestamp: float
    screen_width: int
    screen_height: int
    camera_fov_deg: float
    entities: tuple[EspEntity, ...]


def _point(value: Any) -> ScreenPoint | None:
    if value is None:
        return None
    if not isinstance(value, (list, tuple)) or len(value) < 2:
        raise ValueError("screen point must be a two-number array")
    x, y = float(value[0]), float(value[1])
    if not math.isfinite(x) or not math.isfinite(y):
        raise ValueError("screen point contains a non-finite coordinate")
    return ScreenPoint(x, y)


def parse_frame(payload: bytes | str, *, now: float | None = None,
                max_age_s: float = 1.0) -> TelemetryFrame:
    """Parse and validate one Unity telemetry datagram.

    `timestamp` is a sender-side UTC Unix timestamp. Frames too far in the
    future or older than max_age_s are rejected to prevent stale overlay data.
    """
    if isinstance(payload, bytes):
        payload = payload.decode("utf-8")
    obj = json.loads(payload)
    if not isinstance(obj, dict) or obj.get("type") != "aims_frame":
        raise ValueError("unexpected telemetry packet type")
    pid = int(obj["pid"])
    seq = int(obj["sequence"])
    stamp = float(obj["timestamp"])
    width, height = int(obj["screen_width"]), int(obj["screen_height"])
    fov = float(obj.get("camera_fov_deg", 60.0))
    now = time.time() if now is None else now
    if pid <= 0 or seq < 0:
        raise ValueError("invalid PID or sequence")
    if width < 100 or height < 100 or width > 16384 or height > 16384:
        raise ValueError("invalid render dimensions")
    if not 1.0 <= fov <= 179.0:
        raise ValueError("invalid camera FOV")
    if not math.isfinite(stamp) or stamp > now + 2.0 or now - stamp > max_age_s:
        raise ValueError("stale or future telemetry frame")

    entities: list[EspEntity] = []
    rows = obj.get("entities", [])
    if not isinstance(rows, list) or len(rows) > 512:
        raise ValueError("invalid entity list")
    for row in rows:
        if not isinstance(row, dict):
            continue
        distance = float(row.get("distance_m", 0.0))
        if not math.isfinite(distance) or distance < 0 or distance > 10000:
            continue
        bone_obj = row.get("bones", {})
        bones: dict[str, ScreenPoint] = {}
        if isinstance(bone_obj, dict):
            for name, value in bone_obj.items():
                try:
                    parsed = _point(value)
                    if parsed is not None:
                        bones[str(name)] = parsed
                except (TypeError, ValueError):
                    continue
        bounds_obj = row.get("bounds")
        bounds = None
        if isinstance(bounds_obj, (list, tuple)) and len(bounds_obj) == 4:
            vals = tuple(float(v) for v in bounds_obj)
            if all(math.isfinite(v) for v in vals) and vals[2] > vals[0] and vals[3] > vals[1]:
                bounds = vals  # left, top, right, bottom
        health = row.get("health")
        health_max = row.get("health_max")
        try:
            health = float(health) if health is not None else None
            health_max = float(health_max) if health_max is not None else None
            if health is not None and (not math.isfinite(health) or health < 0): health = None
            if health_max is not None and (not math.isfinite(health_max) or health_max <= 0): health_max = None
        except (TypeError, ValueError):
            health = health_max = None
        entities.append(EspEntity(
            entity_id=str(row.get("id", ""))[:96],
            name=str(row.get("name", "Player"))[:64],
            enemy=bool(row.get("enemy", False)),
            alive=bool(row.get("alive", True)),
            distance_m=distance,
            root=_point(row.get("root")),
            head=_point(row.get("head")),
            bones=bones,
            bounds=bounds,
            visible=bool(row.get("visible", True)),
            visibility_known=bool(row.get("visibility_known", True)),
            health=health,
            health_max=health_max,
            team_known=bool(row.get("team_known", True)),
        ))
    return TelemetryFrame(pid, seq, stamp, width, height, fov, tuple(entities))


def angular_fov_to_pixels(angle_deg: float, camera_fov_deg: float, screen_height: int) -> float:
    """Convert a horizontal angular radius to a screen-space radius.

    Unity's Camera.fieldOfView is vertical. This uses the vertical projection
    scale and is accurate for a circular angular cone near screen center.
    """
    angle = math.radians(max(0.0, min(89.0, angle_deg)))
    half_fov = math.radians(max(1.0, min(179.0, camera_fov_deg))) / 2.0
    denom = math.tan(half_fov)
    if denom <= 0:
        return 0.0
    return math.tan(angle) / denom * (screen_height / 2.0)
