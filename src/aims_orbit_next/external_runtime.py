"""External AIMS runtime loop: live snapshots -> Aim Assist/Aim AI -> ESP telemetry.

This module consumes the existing driver-backed session. It does not require a Unity
plugin: GameAssembly objects are sampled externally, ESP frames are published to the
standalone overlay, and aim corrections are emitted as foreground-game mouse deltas.
"""
from __future__ import annotations

import ctypes
import json
import math
import os
from pathlib import Path
import socket
import threading
import time
import uuid
from dataclasses import replace
from typing import Callable, Mapping

from .aim_engine import AimConfig, AimEngine, FrameSnapshot, config_from_dict, project_world_point
from .external_snapshot import ExternalSnapshotSampler, ScreenViewport, screen_window_for_pid
from .motion_estimation import MotionEstimator


DEFAULT_ESP = {
    "schema_version": 1, "esp_enabled": True, "show_boxes": True,
    "show_glow": True, "show_skeleton": True, "show_names": True,
    "show_distance": True, "show_health": True, "show_tracers": False,
    "show_fov": True, "show_allies": False, "show_unclassified": True, "fov_radius_deg": 8.0,
}

VK_CODES = {
    "Mouse0": 0x01, "Mouse1": 0x02, "Mouse2": 0x04, "Mouse4": 0x05, "Mouse5": 0x06,
    "Backspace": 0x08, "Tab": 0x09, "Enter": 0x0D, "Shift": 0x10, "Control": 0x11,
    "Alt": 0x12, "Pause": 0x13, "CapsLock": 0x14, "Escape": 0x1B, "Space": 0x20,
    "PageUp": 0x21, "PageDown": 0x22, "End": 0x23, "Home": 0x24,
    "Left": 0x25, "Up": 0x26, "Right": 0x27, "Down": 0x28,
    "Insert": 0x2D, "Delete": 0x2E,
    "LeftAlt": 0xA4, "RightAlt": 0xA5,
    "LeftShift": 0xA0, "RightShift": 0xA1,
    "LeftControl": 0xA2, "RightControl": 0xA3,
    **{chr(code): code for code in range(0x30, 0x3A)},
    **{chr(code): code for code in range(0x41, 0x5B)},
    **{f"F{index}": 0x6F + index for index in range(1, 13)},
}


class MouseDeltaAccumulator:
    """Preserve fractional mouse counts across frames to avoid slow-target stutter."""

    def __init__(self) -> None:
        self._x = 0.0
        self._y = 0.0

    def reset(self) -> None:
        self._x = self._y = 0.0

    def consume(self, yaw_deg: float, pitch_deg: float, counts_per_degree: float,
                max_counts: int) -> tuple[int, int]:
        scale = max(0.1, min(30.0, float(counts_per_degree)))
        cap = max(1, min(250, int(max_counts)))
        self._x += float(yaw_deg) * scale
        self._y += -float(pitch_deg) * scale
        dx = max(-cap, min(cap, int(self._x)))
        dy = max(-cap, min(cap, int(self._y)))
        self._x -= dx
        self._y -= dy
        return dx, dy


class ActivationState:
    """Pure hold/toggle activation state machine, testable without Windows."""

    def __init__(self):
        self._key = None
        self._mode = None
        self._was_down = False
        self._toggled = False

    def update(self, *, key: str, mode: str, down: bool, foreground: bool = True) -> bool:
        key, mode = str(key), str(mode)
        if (key, mode) != (self._key, self._mode):
            self._key, self._mode = key, mode
            self._was_down = False
            self._toggled = False
        if key == "None":
            self._was_down = bool(down)
            return bool(foreground)
        pressed_edge = bool(down) and not self._was_down
        self._was_down = bool(down)
        if mode == "toggle" and pressed_edge:
            self._toggled = not self._toggled
        active = bool(down) if mode == "hold" else self._toggled
        return bool(active and foreground)


class Win32Input:
    """Foreground gating, activation-key sampling and relative mouse output."""

    def __init__(self):
        if os.name != "nt":
            raise RuntimeError("Live keyboard/mouse input requires Windows.")
        self.user32 = ctypes.WinDLL("user32", use_last_error=True)
        self.user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
        self.user32.GetAsyncKeyState.restype = ctypes.c_short
        self.user32.GetForegroundWindow.restype = ctypes.c_void_p
        self.user32.GetWindowThreadProcessId.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32)]
        self.user32.GetWindowThreadProcessId.restype = ctypes.c_uint32
        class _MOUSEINPUT(ctypes.Structure):
            _fields_ = [
                ("dx", ctypes.c_long), ("dy", ctypes.c_long),
                ("mouseData", ctypes.c_uint32), ("dwFlags", ctypes.c_uint32),
                ("time", ctypes.c_uint32), ("dwExtraInfo", ctypes.c_size_t),
            ]
        class _INPUTUNION(ctypes.Union):
            _fields_ = [("mi", _MOUSEINPUT)]
        class _INPUT(ctypes.Structure):
            _anonymous_ = ("data",)
            _fields_ = [("type", ctypes.c_uint32), ("data", _INPUTUNION)]
        self._MOUSEINPUT, self._INPUT = _MOUSEINPUT, _INPUT
        self.user32.SendInput.argtypes = [ctypes.c_uint32, ctypes.POINTER(_INPUT), ctypes.c_int]
        self.user32.SendInput.restype = ctypes.c_uint32

    def foreground_is(self, pid: int) -> bool:
        hwnd = self.user32.GetForegroundWindow()
        if not hwnd:
            return False
        owner = ctypes.c_uint32()
        self.user32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
        return int(owner.value) == int(pid)

    def key_down(self, key: str) -> bool:
        if key == "None":
            return True
        vk = VK_CODES.get(key)
        if vk is None:
            return False
        return bool(self.user32.GetAsyncKeyState(vk) & 0x8000)

    def move_mouse(self, dx: int, dy: int) -> None:
        # SendInput emits a signed relative MOUSEINPUT delta. Foreground and activation
        # checks are performed by ExternalFeatureRuntime before reaching this method.
        if dx or dy:
            event = self._INPUT(type=0, mi=self._MOUSEINPUT(
                dx=int(dx), dy=int(dy), mouseData=0, dwFlags=0x0001, time=0, dwExtraInfo=0,
            ))
            sent = self.user32.SendInput(1, ctypes.byref(event), ctypes.sizeof(self._INPUT))
            if sent != 1:
                raise OSError(ctypes.get_last_error(), "SendInput failed")


def _esp_bounds_from_points(root: list[float] | None, bones: Mapping[str, list[float]]) -> list[float] | None:
    """Build an ESP box from semantic anchors, preferring verified pelvis data.

    If pelvis is not available, use the game CenterPosition as a fallback only
    when it is clearly below the head. A partial torso-only box is not expanded
    into an invented full-body box.
    """
    head_top = bones.get("head_top") or bones.get("head")
    pelvis = bones.get("pelvis") or root
    if head_top is not None and pelvis is not None:
        top_y, bottom_y = float(head_top[1]), float(pelvis[1])
        height = bottom_y - top_y
        # Avoid degenerate boxes when CenterPosition is near the torso/head.
        if math.isfinite(height) and height >= 18.0:
            width_points = [bones[name] for name in
                            ("head", "neck", "upper_chest", "chest", "pelvis") if name in bones]
            if root is not None:
                width_points.append(root)
            xs = [float(point[0]) for point in width_points]
            center_x = (float(head_top[0]) + float(pelvis[0])) * 0.5
            spread = max(xs) - min(xs) if xs else 0.0
            box_width = max(12.0, spread * 1.6, height * 0.34)
            return [round(center_x - box_width / 2.0, 2), round(top_y, 2),
                    round(center_x + box_width / 2.0, 2), round(bottom_y, 2)]

    # Fallback: a genuinely extended set of projected joints can still provide
    # a partial box. Do not use head+neck alone as a fake full-character box.
    if len(bones) >= 3:
        torso_keys = ("head_top", "head", "neck", "upper_chest", "chest", "pelvis")
        points = [bones[name] for name in torso_keys if name in bones]
        if len(points) >= 3:
            xs = [float(point[0]) for point in points]
            ys = [float(point[1]) for point in points]
            top_y, bottom_y = min(ys), max(ys)
            height = bottom_y - top_y
            if height >= 24.0:
                width = max(12.0, (max(xs) - min(xs)) * 1.6, height * 0.34)
                center_x = (min(xs) + max(xs)) * 0.5
                return [round(center_x - width / 2.0, 2), round(top_y, 2),
                        round(center_x + width / 2.0, 2), round(bottom_y, 2)]
    return None


class ExternalFeatureRuntime:
    """Owns a sampler, motion estimator, aim engine and ESP telemetry publisher."""

    def __init__(
        self, *, session, inspector, root_report,
        aim_profile_path: Path, esp_profile_path: Path,
        pid: int | None = None, udp_host: str = "127.0.0.1", udp_port: int = 38631,
        sample_hz: float = 60.0, counts_per_degree: float = 7.5,
        input_backend=None, status_callback: Callable[[str], None] | None = None,
    ):
        self.session = session
        self.inspector = inspector
        self.root_report = root_report
        self.pid = int(pid or session.process.pid)
        self.aim_profile_path = Path(aim_profile_path)
        self.esp_profile_path = Path(esp_profile_path)
        self.udp_host, self.udp_port = udp_host, int(udp_port)
        self.sample_hz = max(5.0, min(120.0, float(sample_hz)))
        self.counts_per_degree = max(0.1, min(100.0, float(counts_per_degree)))
        self.input_backend = input_backend
        self.status_callback = status_callback
        self.stop_event = threading.Event()
        self.thread: threading.Thread | None = None
        self.socket: socket.socket | None = None
        self.sampler: ExternalSnapshotSampler | None = None
        self.aim_engine = AimEngine()
        self.motion = MotionEstimator()
        self.activation = ActivationState()
        self.mouse_accumulator = MouseDeltaAccumulator()
        self.sequence = 0
        # A fresh epoch lets the overlay distinguish a restarted runtime (whose
        # sequence restarts at 1) from delayed packets belonging to the old run.
        self.session_epoch = time.monotonic_ns()
        self.session_id = uuid.uuid4().hex
        self.last_aim_result = None
        self.last_diagnostics = None
        self.last_error = ""
        self._aim_config = AimConfig()
        self._aim_extras = {"mouse_counts_per_degree": self.counts_per_degree,
                            "max_mouse_counts_per_frame": 70}
        self._esp_config = dict(DEFAULT_ESP)
        self._aim_mtime_ns = -1
        self._esp_mtime_ns = -1
        self._last_status = 0.0
        self._window_rect = None
        self._foreground = False
        self._frame_counter = 0
        self._last_config_reload = 0.0

    @property
    def running(self) -> bool:
        # A stop request does not mean the worker has exited. Keep reporting it
        # as running until the thread has completed its cleanup/finally block.
        return self.thread is not None and self.thread.is_alive()

    def start(self) -> None:
        # Never start a second sampler while an earlier worker is still unwinding.
        if self.running:
            return
        if not getattr(self.session, "attached", False):
            raise RuntimeError("AIMS driver-backed game session is not attached.")
        if os.name != "nt" and self.input_backend is None:
            raise RuntimeError("External live runtime requires Windows for the process reader and input backend.")
        self.stop_event.clear()
        self.last_error = ""
        self.thread = threading.Thread(target=self._run, name="AIMS-External-Runtime", daemon=True)
        self.thread.start()

    def stop(self, timeout: float = 8.0) -> bool:
        """Request shutdown and wait for the worker to finish its own cleanup.

        Returns False when the worker is still alive after ``timeout``. In that
        case callers must keep the session/channel open and retry later; closing
        resources underneath a sampling thread risks use-after-close failures.
        The worker's ``finally`` block owns and closes the UDP socket.
        """
        self.stop_event.set()
        thread = self.thread
        if thread is None:
            return True
        if thread is threading.current_thread():
            return False
        if thread.is_alive():
            thread.join(timeout=max(0.1, float(timeout)))
        return not thread.is_alive()

    def _notify(self, text: str) -> None:
        folded = text.casefold()
        if "error" in folded or "failed" in folded:
            self.last_error = text
        elif folded != "external runtime stopped.":
            # Keep the terminal failure available after the generic shutdown message.
            self.last_error = ""
        if self.status_callback:
            try: self.status_callback(text)
            except Exception: pass

    @staticmethod
    def _read_profile(path: Path, default: Mapping[str, object], old_mtime: int):
        try:
            stat = path.stat()
            if stat.st_mtime_ns <= old_mtime:
                return None, old_mtime
            payload = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(payload, dict):
                return None, stat.st_mtime_ns
            merged = dict(default); merged.update(payload)
            return merged, stat.st_mtime_ns
        except FileNotFoundError:
            return dict(default), old_mtime
        except (OSError, ValueError, TypeError):
            return None, old_mtime

    def _reload_profiles(self, force: bool = False) -> None:
        now = time.monotonic()
        if not force and now - self._last_config_reload < 0.35:
            return
        self._last_config_reload = now
        aim_default = {key: value for key, value in AimConfig().__dict__.items() if key != "activation_active"}
        if force: self._aim_mtime_ns = -1; self._esp_mtime_ns = -1
        aim, self._aim_mtime_ns = self._read_profile(self.aim_profile_path, aim_default, self._aim_mtime_ns)
        esp, self._esp_mtime_ns = self._read_profile(self.esp_profile_path, DEFAULT_ESP, self._esp_mtime_ns)
        if aim is not None:
            try:
                self._aim_config = config_from_dict(aim)
                self._aim_extras = {
                    "mouse_counts_per_degree": max(0.1, min(30.0, float(aim.get("mouse_counts_per_degree", self.counts_per_degree)))),
                    "max_mouse_counts_per_frame": max(1, min(250, int(aim.get("max_mouse_counts_per_frame", 70)))),
                }
            except (TypeError, ValueError) as exc:
                self._notify(f"Aim profile rejected: {exc}")
        if esp is not None:
            self._esp_config = esp

    def _window_and_viewport(self) -> tuple[int, int]:
        rect = screen_window_for_pid(self.pid)
        if rect:
            self._window_rect = rect
            return int(rect[2]), int(rect[3])
        return 1920, 1080

    def _input(self):
        if self.input_backend is not None:
            return self.input_backend
        if os.name == "nt":
            self.input_backend = Win32Input()
            return self.input_backend
        raise RuntimeError("No Windows input backend available")

    def _project_entity(self, frame: FrameSnapshot, actor) -> dict | None:
        from .aim_engine import project_world_point
        root_proj = project_world_point(frame.camera, actor.position)
        bone_points = {}
        for name, world in actor.bones.items():
            projection = project_world_point(frame.camera, world)
            if projection and -2000 <= projection.screen_x <= frame.camera.width + 2000 and -2000 <= projection.screen_y <= frame.camera.height + 2000:
                bone_points[str(name)] = [round(projection.screen_x, 2), round(projection.screen_y, 2)]
        head = bone_points.get("head")
        root = [round(root_proj.screen_x, 2), round(root_proj.screen_y, 2)] if root_proj else None
        bounds = _esp_bounds_from_points(root, bone_points)
        if root is None and head is None and not bone_points:
            return None
        return {
            "id": actor.entity_id, "name": actor.display_name or actor.entity_id,
            "enemy": bool(actor.is_enemy), "team_known": bool(actor.team_known),
            "alive": bool(actor.is_alive), "alive_known": bool(actor.is_alive_known),
            "role_category": actor.role_category,
            "distance_m": round((actor.position - frame.camera.position).length(), 2),
            "root": root, "head": head, "bones": bone_points, "bounds": bounds,
            "visible": False, "visibility_known": False,
            "health": actor.health, "health_max": actor.health_max,
        }

    def _publish_esp(self, frame: FrameSnapshot) -> None:
        if not self._esp_config.get("esp_enabled", False):
            return
        if self.socket is None:
            self.socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        rows = []
        show_allies = bool(self._esp_config.get("show_allies", False))
        show_unclassified = bool(self._esp_config.get("show_unclassified", True))
        for actor in frame.characters[:128]:
            # Unknown is not the same as dead. Keep the actor visible in a neutral
            # style, but never treat an unverified alive flag as aim-eligible.
            if actor.is_alive_known and not actor.is_alive:
                continue
            if actor.team_known and not actor.is_enemy and not show_allies:
                continue
            if (not actor.team_known and actor.role_category == "unknown"
                    and not show_unclassified):
                continue
            row = self._project_entity(frame, actor)
            if row is not None:
                rows.append(row)
        self.sequence += 1
        payload = {
            "type": "aims_frame", "pid": self.pid, "sequence": self.sequence,
            "session_id": self.session_id, "session_epoch": self.session_epoch,
            "timestamp": time.time(), "screen_width": frame.camera.width,
            "screen_height": frame.camera.height,
            "camera_fov_deg": frame.camera.vertical_fov_deg,
            "entities": rows,
        }
        try:
            data = json.dumps(payload, separators=(",", ":"), allow_nan=False).encode("utf-8")
            if len(data) <= 60000:
                self.socket.sendto(data, (self.udp_host, self.udp_port))
            else:
                # Keep the packet under UDP's practical payload budget.
                payload["entities"] = rows[:64]
                data = json.dumps(payload, separators=(",", ":"), allow_nan=False).encode("utf-8")
                self.socket.sendto(data, (self.udp_host, self.udp_port))
        except (OSError, ValueError):
            pass

    def _apply_aim(self, frame: FrameSnapshot, dt: float) -> None:
        cfg = self._aim_config
        input_backend = self._input()
        foreground = input_backend.foreground_is(self.pid)
        self._foreground = foreground
        key_down = input_backend.key_down(cfg.activation_key) if foreground else False
        active = self.activation.update(
            key=cfg.activation_key, mode=cfg.activation_mode,
            down=key_down, foreground=foreground,
        )
        live_cfg = replace(cfg, activation_active=active)
        result = self.aim_engine.update(frame, live_cfg, dt)
        self.last_aim_result = result
        if result.target_id and active and cfg.enabled and foreground:
            dx, dy = self.mouse_accumulator.consume(
                result.yaw_correction_deg, result.pitch_correction_deg,
                cfg.mouse_counts_per_degree, cfg.max_mouse_counts_per_frame,
            )
            if dx or dy:
                input_backend.move_mouse(dx, dy)
        else:
            self.mouse_accumulator.reset()

    def _run(self) -> None:
        try:
            width, height = self._window_and_viewport()
            self.sampler = ExternalSnapshotSampler(
                self.session, self.inspector, self.root_report,
                ScreenViewport(width=width, height=height, fov_deg=60.0),
            )
            self._reload_profiles(force=True)
            self._notify(
                f"External runtime started for PID {self.pid}. "
                f"Camera={'ready' if self.sampler.camera_object else 'unresolved'}, "
                f"characters={len(self.root_report.active_battle_characters)}, "
                f"skeleton layouts={len(self.sampler.skeleton_layouts)}."
            )
            if self.sampler.warnings:
                self._notify("Runtime diagnostics: " + " | ".join(self.sampler.warnings[:5]))
            interval = 1.0 / self.sample_hz
            previous = time.monotonic()
            last_window_refresh = 0.0
            frame_count = 0
            last_metrics = time.monotonic()
            consecutive_sample_errors = 0
            last_sample_error_notice = 0.0
            while not self.stop_event.is_set():
                now = time.monotonic()
                dt = now - previous
                previous = now
                try:
                    if now - last_window_refresh > 1.0:
                        width, height = self._window_and_viewport()
                        if self.sampler and (self.sampler.viewport.width != width or self.sampler.viewport.height != height):
                            self.sampler.viewport = ScreenViewport(width, height, self.sampler.viewport.fov_deg)
                        last_window_refresh = now
                    self._reload_profiles()
                    sample = self.sampler.sample(frame_count + 1)
                    self.last_diagnostics = sample.diagnostics
                    consecutive_sample_errors = 0
                    if sample.frame is not None:
                        frame = self.motion.update(
                            sample.frame, smoothing=self._aim_config.ai_velocity_smoothing
                        )
                        try:
                            self._apply_aim(frame, max(0.004, min(0.25, dt)))
                        except Exception as exc:
                            if now - last_sample_error_notice >= 2.0:
                                self._notify(f"Aim input error: {exc}")
                                last_sample_error_notice = now
                        self._publish_esp(frame)
                        frame_count += 1
                    if now - last_metrics >= 1.0:
                        target = self.last_aim_result.target_name if self.last_aim_result and self.last_aim_result.target_id else "none"
                        chars = sample.diagnostics.sampled_characters
                        bone_samples = sample.diagnostics.bone_samples
                        self._notify(f"LIVE | PID {self.pid} | frames {frame_count} | entities {chars} | bone points {bone_samples} | target {target}")
                        last_metrics = now
                except Exception as exc:
                    consecutive_sample_errors += 1
                    if now - last_sample_error_notice >= 2.0:
                        self._notify(f"Transient runtime sample error ({consecutive_sample_errors}): {type(exc).__name__}: {exc}")
                        last_sample_error_notice = now
                    if consecutive_sample_errors >= 60:
                        raise RuntimeError(f"Runtime stopped after {consecutive_sample_errors} consecutive sample failures: {exc}") from exc
                elapsed = time.monotonic() - now
                self.stop_event.wait(max(0.0, interval - elapsed))
        except Exception as exc:
            self._notify(f"External runtime failed: {type(exc).__name__}: {exc}")
        finally:
            if self.socket:
                try: self.socket.close()
                except OSError: pass
                self.socket = None
            self._notify("External runtime stopped.")
