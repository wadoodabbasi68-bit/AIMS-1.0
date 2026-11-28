from __future__ import annotations

import argparse
import ctypes
from ctypes import wintypes
import math
import socket
import sys
import time
import tkinter as tk
from tkinter import ttk
from pathlib import Path

from telemetry import parse_frame, angular_fov_to_pixels, TelemetryFrame, EspEntity, TelemetrySessionCursor

UDP_HOST = "127.0.0.1"
UDP_PORT = 38631
MAGENTA = "#ff00ff"


def _configure_user32_window_api(user32):
    """Declare pointer-safe Win32 signatures and return the EnumWindows callback type."""
    callback_factory = getattr(ctypes, "WINFUNCTYPE", ctypes.CFUNCTYPE)
    enum_windows_proc = callback_factory(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    signatures = {
        "GetWindowThreadProcessId": ([wintypes.HWND, ctypes.POINTER(wintypes.DWORD)], wintypes.DWORD),
        "IsWindowVisible": ([wintypes.HWND], wintypes.BOOL),
        "IsIconic": ([wintypes.HWND], wintypes.BOOL),
        "GetClientRect": ([wintypes.HWND, ctypes.POINTER(wintypes.RECT)], wintypes.BOOL),
        "ClientToScreen": ([wintypes.HWND, ctypes.POINTER(wintypes.POINT)], wintypes.BOOL),
        "EnumWindows": ([enum_windows_proc, wintypes.LPARAM], wintypes.BOOL),
    }
    for name, (argtypes, restype) in signatures.items():
        function = getattr(user32, name)
        function.argtypes = argtypes
        function.restype = restype
    return enum_windows_proc


class WinOverlay:
    def __init__(self, pid: int | None = None, port: int = UDP_PORT, config_path: Path | None = None):
        if sys.platform != "win32":
            raise RuntimeError("The transparent click-through overlay requires Windows; telemetry parser works cross-platform.")
        self.pid = pid
        self.port = port
        self.config_path = config_path
        self._config_mtime = 0.0
        self.config = {
            "esp_enabled": True, "show_boxes": True, "show_glow": True,
            "show_skeleton": True, "show_names": True, "show_distance": True,
            "show_health": True, "show_tracers": False, "show_fov": True,
            "show_allies": False, "fov_radius_deg": 8.0,
        }
        self.frame: TelemetryFrame | None = None
        self._active_pid = int(pid) if pid else None
        self._cursor = TelemetrySessionCursor(pid)
        self._last_sequence = -1
        self._last_frame_perf = 0.0
        self._telemetry_hz = 0.0
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind((UDP_HOST, port)); self.sock.setblocking(False)
        self.root = tk.Tk()
        self.root.overrideredirect(True)
        self.root.attributes("-topmost", True)
        self.root.configure(bg=MAGENTA)
        self.root.attributes("-transparentcolor", MAGENTA)
        self.canvas = tk.Canvas(self.root, bg=MAGENTA, highlightthickness=0, bd=0)
        self.canvas.pack(fill="both", expand=True)
        self.root.geometry("800x600+0+0")
        self._make_clickthrough()
        self.root.bind("<Escape>", lambda _e: self.root.destroy())
        self._tick()

    def _make_clickthrough(self):
        user32 = ctypes.windll.user32
        hwnd = self.root.winfo_id()
        get_long = user32.GetWindowLongPtrW
        set_long = user32.SetWindowLongPtrW
        get_long.argtypes = [wintypes.HWND, ctypes.c_int]
        get_long.restype = ctypes.c_ssize_t
        set_long.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_ssize_t]
        set_long.restype = ctypes.c_ssize_t
        GWL_EXSTYLE = -20
        WS_EX_LAYERED = 0x00080000
        WS_EX_TRANSPARENT = 0x00000020
        WS_EX_TOOLWINDOW = 0x00000080
        style = get_long(hwnd, GWL_EXSTYLE)
        set_long(hwnd, GWL_EXSTYLE, style | WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_TOOLWINDOW)

    def _find_game_window(self):
        if not self.pid: return None
        user32 = ctypes.windll.user32
        EnumWindowsProc = _configure_user32_window_api(user32)
        candidates = []
        def visit(hwnd, _lparam):
            proc = wintypes.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(proc))
            if proc.value == self.pid and user32.IsWindowVisible(hwnd) and not user32.IsIconic(hwnd):
                rect = wintypes.RECT()
                if user32.GetClientRect(hwnd, ctypes.byref(rect)):
                    w, h = rect.right - rect.left, rect.bottom - rect.top
                    if w >= 320 and h >= 200:
                        pt = wintypes.POINT(0, 0)
                        if user32.ClientToScreen(hwnd, ctypes.byref(pt)):
                            candidates.append((w*h, pt.x, pt.y, w, h))
            return True
        callback = EnumWindowsProc(visit)
        user32.EnumWindows(callback, 0)
        if not candidates: return None
        return max(candidates)

    def _sync_rect(self):
        if self.pid:
            rect = self._find_game_window()
            if rect:
                _, x, y, w, h = rect
                self.root.geometry(f"{w}x{h}+{x}+{y}")
                self.canvas.configure(width=w, height=h)

    def _receive(self):
        newest = None
        for _ in range(128):
            try: data, _addr = self.sock.recvfrom(65535)
            except BlockingIOError: break
            try:
                parsed = parse_frame(data)
                if self.pid is not None and parsed.pid != self.pid:
                    continue
                if self._active_pid is None:
                    self._active_pid = parsed.pid
                    self._cursor.pid = parsed.pid
                if parsed.pid != self._active_pid or not self._cursor.accept(parsed):
                    continue
                newest = parsed
            except (ValueError, KeyError, TypeError):
                continue
        if newest is not None:
            now_perf = time.perf_counter()
            if self._last_frame_perf > 0.0:
                interval = now_perf - self._last_frame_perf
                if interval > 0.0:
                    measured = 1.0 / interval
                    self._telemetry_hz = measured if self._telemetry_hz <= 0 else (0.8 * self._telemetry_hz + 0.2 * measured)
            self._last_frame_perf = now_perf
            self._last_sequence = newest.sequence
            self.frame = newest

    def _line(self, a, b, color="#42f5a7", width=2):
        self.canvas.create_line(a.x, a.y, b.x, b.y, fill=color, width=width)

    def _load_config(self):
        if not self.config_path or not self.config_path.exists():
            return
        try:
            mtime = self.config_path.stat().st_mtime
            if mtime <= self._config_mtime:
                return
            import json
            payload = json.loads(self.config_path.read_text(encoding="utf-8"))
            if isinstance(payload, dict):
                self.config.update(payload)
                self._config_mtime = mtime
        except (OSError, ValueError, TypeError):
            return

    def _draw_entity(self, e: EspEntity, w: int, h: int):
        cfg = self.config
        if e.alive_known and not e.alive:
            return
        if e.team_known and not e.enemy and not cfg.get("show_allies", False):
            return
        if (not e.team_known and e.role_category == "unknown"
                and not cfg.get("show_unclassified", True)):
            return
        role_colors = {
            "cop": "#54c8ff", "criminal": "#ff625d",
            "civilian": "#f2c66d", "prisoner": "#b69cff",
        }
        color = (("#ff625d" if e.enemy else "#54c8ff") if e.team_known
                 else role_colors.get(e.role_category, "#aab4c0"))
        if not e.alive_known:
            color = "#aab4c0"
        if e.visibility_known and not e.visible:
            color = "#e2a64c"
        if e.bounds and cfg.get("show_glow", False):
            l, t, r, b = e.bounds
            for pad, glow_color, line_width in ((5, "#4b1d2b", 6), (3, "#8d3444", 4)):
                self.canvas.create_rectangle(l-pad, t-pad, r+pad, b+pad, outline=glow_color, width=line_width)
        if e.bounds and cfg.get("show_boxes", True):
            l, t, r, b = e.bounds
            self.canvas.create_rectangle(l, t, r, b, outline=color, width=2)
        if cfg.get("show_skeleton", True):
            edges = [
                ("head_top", "head"), ("head", "neck"),
                ("neck", "upper_chest"), ("upper_chest", "chest"),
                ("chest", "pelvis"),
            ]
            for a, b in edges:
                if a in e.bones and b in e.bones:
                    self._line(e.bones[a], e.bones[b], "#ffd166", 2)
        if e.head:
            self.canvas.create_oval(e.head.x-3, e.head.y-3, e.head.x+3, e.head.y+3, outline="#ffe66d", width=2)
        label_parts = []
        if cfg.get("show_names", True): label_parts.append(e.name or e.entity_id or "Player")
        if cfg.get("show_distance", True): label_parts.append(f"{e.distance_m:.0f}m")
        anchor = e.head or e.root
        if anchor and label_parts:
            self.canvas.create_text(anchor.x, anchor.y-16, text="  ".join(label_parts), fill="white", font=("Segoe UI", 9, "bold"), anchor="s")
        if e.alive_known and e.alive and e.bounds and cfg.get("show_health", True) and e.health is not None and e.health_max:
            l, t, r, b = e.bounds
            ratio = max(0.0, min(1.0, e.health / e.health_max))
            self.canvas.create_rectangle(l-8, t, l-4, b, fill="#202a32", outline="")
            self.canvas.create_rectangle(l-8, b-(b-t)*ratio, l-4, b, fill="#5fe08a", outline="")
        if e.root and cfg.get("show_tracers", False):
            self.canvas.create_line(w/2, h, e.root.x, e.root.y, fill=color, width=1)

    def _draw(self):
        self._load_config()
        self.canvas.delete("all")
        frame = self.frame
        if frame is None:
            self.canvas.create_text(12, 12, text=f"AIMS ORBIT  |  WAITING FOR LIVE TELEMETRY  |  UDP {self.port}",
                                    fill="#f0c879", font=("Segoe UI", 9, "bold"), anchor="nw")
            return
        if time.time() - frame.timestamp > 1.0:
            self.canvas.create_text(12, 12, text=f"AIMS ORBIT  |  NO LIVE DATA  |  LAST FRAME {frame.sequence}",
                                    fill="#f0c879", font=("Segoe UI", 9, "bold"), anchor="nw")
            return
        w, h = self.root.winfo_width(), self.root.winfo_height()
        cfg = self.config
        if cfg.get("show_fov", True):
            radius = angular_fov_to_pixels(float(cfg.get("fov_radius_deg", 8.0)), frame.camera_fov_deg, h)
            self.canvas.create_oval(w/2-radius, h/2-radius, w/2+radius, h/2+radius,
                                    outline="#65d6ff", dash=(5, 4), width=1)
        if cfg.get("esp_enabled", True):
            for entity in frame.entities: self._draw_entity(entity, w, h)
        self.canvas.create_text(10, 10,
            text=f"AIMS ORBIT  |  PID {frame.pid}  |  FRAME {frame.sequence}  |  ENTITIES {len(frame.entities)}  |  {self._telemetry_hz:.0f} Hz",
            fill="#b8f7d4", font=("Segoe UI", 9, "bold"), anchor="nw")

    def _tick(self):
        self._receive(); self._sync_rect(); self._draw()
        self.root.after(16, self._tick)

    def run(self): self.root.mainloop()


def main():
    parser = argparse.ArgumentParser(description="AIMS ORBIT external ESP overlay")
    parser.add_argument("--pid", type=int, default=None, help="filter telemetry and align overlay to this game PID")
    parser.add_argument("--port", type=int, default=UDP_PORT)
    parser.add_argument("--config", type=Path, default=None, help="ESP profile JSON updated by AIMS ORBIT Studio")
    args = parser.parse_args()
    WinOverlay(args.pid, args.port, args.config).run()

if __name__ == "__main__": main()
