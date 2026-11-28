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
    visible: bool = False
    visibility_known: bool = False
    health: float | None = None
    health_max: float | None = None
    team_known: bool = False
    alive_known: bool = True
    role_category: str = "unknown"


@dataclass(frozen=True)
class TelemetryFrame:
    pid: int
    sequence: int
    timestamp: float
    screen_width: int
    screen_height: int
    camera_fov_deg: float
    entities: tuple[EspEntity, ...]
    session_id: str = ""
    session_epoch: int = 0


class TelemetrySessionCursor:
    """Reject stale frames while allowing a restarted sender to reset sequence."""

    def __init__(self, pid: int | None = None):
        self.pid = int(pid) if pid else None
        self.session_id = ""
        self.session_epoch = 0
        self.last_sequence = -1

    def accept(self, frame: TelemetryFrame) -> bool:
        if self.pid is not None and frame.pid != self.pid:
            return False
        if frame.session_epoch < self.session_epoch:
            return False
        if frame.session_epoch == self.session_epoch:
            if self.session_id and frame.session_id and frame.session_id != self.session_id:
                return False
            if frame.sequence <= self.last_sequence:
                return False
        else:
            self.session_epoch = frame.session_epoch
            self.session_id = frame.session_id
            self.last_sequence = -1
        if not self.session_id and frame.session_id:
            self.session_id = frame.session_id
        self.last_sequence = frame.sequence
        return True


def _point(value: Any) -> ScreenPoint | None:
    if value is None:
        return None
    if not isinstance(value, (list, tuple)) or len(value) < 2:
        raise ValueError("screen point must be a two-number array")
    x, y = float(value[0]), float(value[1])
    if not math.isfinite(x) or not math.isfinite(y):
        raise ValueError("screen point contains a non-finite coordinate")
    return ScreenPoint(x, y)




def _json_bool(row: dict[str, Any], key: str, default: bool) -> bool:
    """Read only actual JSON booleans; strings like "false" are not truthy flags."""
    value = row.get(key, default)
    return value if type(value) is bool else default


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
    session_epoch = int(obj.get("session_epoch", 0))
    session_id_raw = obj.get("session_id", "")
    if not isinstance(session_id_raw, str) or len(session_id_raw) > 64:
        raise ValueError("invalid telemetry session identifier")
    session_id = session_id_raw
    stamp = float(obj["timestamp"])
    width, height = int(obj["screen_width"]), int(obj["screen_height"])
    fov = float(obj.get("camera_fov_deg", 60.0))
    now = time.time() if now is None else now
    if pid <= 0 or seq < 0 or session_epoch < 0 or session_epoch > 2**63 - 1:
        raise ValueError("invalid PID, sequence or session epoch")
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
        entity_id = str(row.get("id", ""))[:96].strip()
        if not entity_id:
            continue
        role_category = str(row.get("role_category", "unknown")).casefold()
        if role_category not in {"cop", "criminal", "civilian", "prisoner", "unknown"}:
            role_category = "unknown"
        entities.append(EspEntity(
            entity_id=entity_id,
            name=str(row.get("name", "Player"))[:64],
            enemy=_json_bool(row, "enemy", False),
            alive=_json_bool(row, "alive", False),
            distance_m=distance,
            root=_point(row.get("root")),
            head=_point(row.get("head")),
            bones=bones,
            bounds=bounds,
            visible=_json_bool(row, "visible", False),
            visibility_known=_json_bool(row, "visibility_known", False),
            health=health,
            health_max=health_max,
            team_known=_json_bool(row, "team_known", False),
            alive_known=_json_bool(row, "alive_known", "alive" in row),
            role_category=role_category,
        ))
    return TelemetryFrame(pid, seq, stamp, width, height, fov, tuple(entities), session_id, session_epoch)


def angular_fov_to_pixels(angle_deg: float, camera_fov_deg: float, screen_height: int) -> float:
    """Convert a small angular-cone radius to a screen-space pixel radius.

    Unity's Camera.fieldOfView is vertical. With square pixels, the horizontal
    and vertical focal scales are equal after accounting for viewport aspect
    ratio, so a small centered angular cone projects to a circle in pixels.
    """
    angle = math.radians(max(0.0, min(89.0, angle_deg)))
    half_fov = math.radians(max(1.0, min(179.0, camera_fov_deg))) / 2.0
    denom = math.tan(half_fov)
    if denom <= 0:
        return 0.0
    return math.tan(angle) / denom * (screen_height / 2.0)
