from __future__ import annotations

import argparse
import json
import sys
import time
import threading
import subprocess
import tkinter as tk
from dataclasses import replace
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

APP_ROOT = Path(__file__).resolve().parents[1]


def load_dump_symbol_catalog() -> dict:
    """Load method RVAs/TypeInfo anchors from the current supplied dump catalogue."""
    path = APP_ROOT / "research" / "aim_runtime_symbols.json"
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(payload, dict) or payload.get("schema_version") != 1:
            return {}
        payload["_catalog_path"] = str(path)
        return payload
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        return {}


sys.path.insert(0, str(Path(__file__).resolve().parent))

from aims_orbit_next.runtime_discovery import (  # noqa: E402
    FileFingerprint,
    ModuleInfo,
    ProcessInfo,
    RuntimeDiscoveryError,
    RuntimeSession,
    enumerate_modules,
    enumerate_processes,
    fingerprint_file,
    format_address,
    identity_matches,
)
from aims_orbit_next.kernel_monitor import (  # noqa: E402
    KernelMonitorClient,
    KernelMonitorError,
    POLICY_AUDIT_PROCESS_HANDLES,
    POLICY_AUDIT_THREAD_HANDLES,
    POLICY_PROTECT_PROCESS_HANDLES,
    POLICY_PROTECT_THREAD_HANDLES,
)
from aims_orbit_next.live_introspection import (  # noqa: E402
    LiveGameAssemblyInspector,
    discover_gameassembly_processes,
)
from aims_orbit_next.game_runtime import (  # noqa: E402
    AimsGameRuntime,
    RuntimeCandidate,
)
from aims_orbit_next.shared_runtime_channel import (  # noqa: E402
    SharedMemoryRuntimeChannel,
    RuntimeChannelError,
)
from aims_orbit_next.aim_engine import (  # noqa: E402
    AimConfig,
    AimEngine,
    BONE_KEYS,
    BONE_LABELS,
    config_to_dict,
    config_from_dict,
    sample_frame_from_json,
)
from aims_orbit_next.external_runtime import ExternalFeatureRuntime  # noqa: E402


def select_driver_observed_candidate(rows, driver_status):
    """Match process discovery to the exact process/module tuple tracked by the driver."""
    if not getattr(driver_status, "gameassembly_seen", False):
        return None
    pid = int(getattr(driver_status, "process_id", 0) or 0)
    base = int(getattr(driver_status, "module_base", 0) or 0)
    size = int(getattr(driver_status, "module_size", 0) or 0)
    if pid <= 0 or base <= 0 or size <= 0:
        return None
    return next((row for row in rows
                 if int(row[0].pid) == pid
                 and int(row[1].base) == base
                 and int(row[1].size) == size), None)


class AimAssistStudio:
    BG = "#0d141c"
    PANEL = "#15212d"
    PANEL2 = "#1d2d3a"
    FG = "#e7eff7"
    MUTED = "#91a3b5"
    ACCENT = "#63d2bd"
    BORDER = "#2d4353"
    GOOD = "#75d6a4"
    WARN = "#f0c879"

    def __init__(self, root: tk.Tk, profile_path: Path, sample_path: Path):
        self.root = root
        self.profile_path = profile_path
        self.sample_path = sample_path
        self.engine = AimEngine()
        self.frame = None
        self.last_result = None
        self.config = AimConfig()
        self._vars: dict[str, tk.Variable] = {}
        self._esp_vars: dict[str, tk.Variable] = {}
        self.game_apply_status = tk.StringVar(value="External runtime is not started.")
        self._config_sequence = 0
        self.dump_symbol_catalog = load_dump_symbol_catalog()
        self.dump_method_rvas = {
            item.get("symbol"): item.get("value")
            for item in self.dump_symbol_catalog.get("method_rvas", [])
            if isinstance(item, dict) and item.get("symbol") and item.get("value")
        }
        self.process_rows: dict[str, ProcessInfo] = {}
        self.module_rows: dict[str, ModuleInfo] = {}
        self.bound_process: ProcessInfo | None = None
        self.runtime_session: RuntimeSession | None = None
        self.driver_client: KernelMonitorClient | None = None
        self.live_session = None
        self.live_inspector: LiveGameAssemblyInspector | None = None
        self.live_runtime_channel: SharedMemoryRuntimeChannel | None = None
        self.live_root_report = None
        self.external_runtime: ExternalFeatureRuntime | None = None
        self.esp_overlay_process: subprocess.Popen | None = None
        self._esp_overlay_pid: int | None = None
        self._runtime_reconnect_pending = False
        self._closing = False
        self.live_candidates: dict[str, tuple[ProcessInfo, ModuleInfo]] = {}
        self.live_watch_active = False
        self.live_watch_thread: threading.Thread | None = None
        self.auto_pipeline_active = False
        self.auto_pipeline_stop_event = threading.Event()
        self.auto_pipeline_stop_event.set()
        self.auto_pipeline_thread: threading.Thread | None = None
        self._build()
        self._load_profile()
        self.load_sample()
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        # The driver is mapped/loaded by the user's existing external workflow.
        # Studio connects to its device and then handles the RobRun attach flow.
        self.root.after(350, self._auto_pipeline_start)

    def _build(self) -> None:
        self.root.title("AIMS ORBIT | Rig & Aim Assist Studio")
        self.root.geometry("1240x840")
        self.root.minsize(1080, 740)
        self.root.configure(bg=self.BG)
        style = ttk.Style()
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        style.configure(".", background=self.BG, foreground=self.FG, font=("Segoe UI", 10))
        style.configure("TFrame", background=self.BG)
        style.configure("Panel.TFrame", background=self.PANEL)
        style.configure("Panel2.TFrame", background=self.PANEL2)
        style.configure("TLabel", background=self.BG, foreground=self.FG)
        style.configure("Muted.TLabel", background=self.BG, foreground=self.MUTED)
        style.configure("Panel.TLabel", background=self.PANEL, foreground=self.FG)
        style.configure("Title.TLabel", font=("Segoe UI Semibold", 19), foreground=self.FG)
        style.configure("Header.TLabel", font=("Segoe UI Semibold", 11), foreground=self.ACCENT)
        style.configure("TButton", padding=(12, 8))
        style.configure("Accent.TButton", background=self.ACCENT, foreground="#071a19", font=("Segoe UI Semibold", 10))
        style.map("Accent.TButton", background=[("active", "#7ce3d1")])
        style.configure("TNotebook", background=self.BG, borderwidth=0)
        style.configure("TNotebook.Tab", padding=(16, 9), background=self.PANEL2, foreground=self.FG)
        style.map("TNotebook.Tab", background=[("selected", self.PANEL)], foreground=[("selected", self.ACCENT)])
        style.configure("TCombobox", fieldbackground=self.PANEL2, background=self.PANEL2, foreground=self.FG)
        style.configure("Horizontal.TScale", background=self.PANEL)
        style.configure("Treeview", background=self.PANEL2, fieldbackground=self.PANEL2, foreground=self.FG, rowheight=26)
        style.configure("Treeview.Heading", background=self.PANEL, foreground=self.ACCENT)

        top = ttk.Frame(self.root, padding=(22, 18, 22, 10))
        top.pack(fill="x")
        ttk.Label(top, text="AIMS ORBIT", style="Title.TLabel").pack(side="left")
        ttk.Label(top, text="RIG INTELLIGENCE  /  FOV  /  TARGET TRACKING", style="Muted.TLabel").pack(side="left", padx=18, pady=(7, 0))
        self.mode_label = ttk.Label(top, text="REPLAY PREVIEW", foreground=self.WARN, background=self.BG)
        self.mode_label.pack(side="right", pady=(7, 0))

        self.notebook = ttk.Notebook(self.root)
        self.notebook.pack(fill="both", expand=True, padx=18, pady=(4, 18))
        self.aim_tab = ttk.Frame(self.notebook, padding=16)
        self.ai_tab = ttk.Frame(self.notebook, padding=16)
        self.esp_tab = ttk.Frame(self.notebook, padding=16)
        self.rig_tab = ttk.Frame(self.notebook, padding=16)
        self.dump_tab = ttk.Frame(self.notebook, padding=16)
        self.runtime_tab = ttk.Frame(self.notebook, padding=16)
        self.driver_tab = ttk.Frame(self.notebook, padding=16)
        self.live_tab = ttk.Frame(self.notebook, padding=16)
        self.notebook.add(self.aim_tab, text="Aim Assist")
        self.notebook.add(self.ai_tab, text="Aim AI")
        self.notebook.add(self.esp_tab, text="ESP")
        self.notebook.add(self.rig_tab, text="Rig & Bone System")
        self.notebook.add(self.dump_tab, text="Dump References")
        self.notebook.add(self.runtime_tab, text="Runtime Attach")
        self.notebook.add(self.driver_tab, text="Legacy Monitor")
        self.notebook.add(self.live_tab, text="Live Game")
        self._build_aim_tab()
        self._build_aim_ai_tab()
        self._build_esp_tab()
        self._build_rig_tab()
        self._build_dump_tab()
        self._build_runtime_tab()
        self._build_driver_tab()
        self._build_live_tab()

    def _build_live_tab(self) -> None:
        ttk.Label(self.live_tab, text="LIVE GAME PIPELINE", style="Header.TLabel").pack(anchor="w")
        ttk.Label(
            self.live_tab,
            text="After AimsOrbitGameRuntime.sys is loaded with your existing mapper, Studio automatically connects to its shared-memory channel, waits for robrun.exe + GameAssembly.dll, validates the current AIMS dump-derived root chain, and starts the saved aim/telemetry profile.",
            style="Muted.TLabel", wraplength=1100, justify="left"
        ).pack(anchor="w", pady=(5, 10))

        flow = ttk.Frame(self.live_tab, style="Panel.TFrame", padding=10)
        flow.pack(fill="x", pady=(0, 10))
        ttk.Button(flow, text="RECONNECT RUNTIME", style="Accent.TButton", command=self._live_load_driver).pack(side="left", padx=(0, 8))
        ttk.Button(flow, text="MANUAL WAIT", command=self._live_start_watch).pack(side="left", padx=8)
        ttk.Button(flow, text="STOP WAIT", command=self._live_stop_watch).pack(side="left", padx=8)
        ttk.Button(flow, text="3  ATTACH SELECTED", command=self._live_attach_selected).pack(side="left", padx=8)
        ttk.Button(flow, text="PROBE LIVE DATA", command=self._live_probe).pack(side="left", padx=8)
        ttk.Button(flow, text="SCAN CHARACTERS", command=self._live_scan_characters).pack(side="left", padx=8)
        ttk.Button(flow, text="RESOLVE ROOT CHAIN", command=self._live_resolve_root_chain).pack(side="left", padx=8)
        ttk.Button(flow, text="DETACH", command=self._live_detach).pack(side="left", padx=8)
        ttk.Button(flow, text="DISCONNECT", command=self._live_unload_driver).pack(side="left", padx=8)

        runtime_actions = ttk.Frame(self.live_tab, style="Panel.TFrame", padding=10)
        runtime_actions.pack(fill="x", pady=(0, 10))
        ttk.Button(runtime_actions, text="START EXTERNAL AIM + ESP LOOP", style="Accent.TButton",
                   command=self._start_external_features).pack(side="left", padx=(0, 8))
        ttk.Button(runtime_actions, text="STOP EXTERNAL LOOP", command=self._stop_external_features).pack(side="left", padx=8)
        self.external_runtime_status = tk.StringVar(value="External feature loop stopped.")
        ttk.Label(runtime_actions, textvariable=self.external_runtime_status, style="Muted.TLabel",
                  wraplength=780, justify="left").pack(side="left", padx=14, fill="x", expand=True)

        split = ttk.Panedwindow(self.live_tab, orient="horizontal")
        split.pack(fill="both", expand=True)
        candidate_panel = ttk.Frame(split, style="Panel.TFrame", padding=10)
        report_panel = ttk.Frame(split, style="Panel.TFrame", padding=10)
        split.add(candidate_panel, weight=1)
        split.add(report_panel, weight=2)
        ttk.Label(candidate_panel, text="GAMEASSEMBLY CANDIDATES", style="Header.TLabel").pack(anchor="w", pady=(0, 8))
        cols = ("pid", "process", "base", "size")
        self.live_candidate_tree = ttk.Treeview(candidate_panel, columns=cols, show="headings", height=16)
        for col, width in (("pid", 65), ("process", 180), ("base", 150), ("size", 90)):
            self.live_candidate_tree.heading(col, text=col.upper())
            self.live_candidate_tree.column(col, width=width, anchor="w")
        self.live_candidate_tree.pack(fill="both", expand=True)
        ttk.Label(report_panel, text="LIVE IL2CPP INSPECTION", style="Header.TLabel").pack(anchor="w", pady=(0, 8))
        self.live_report = tk.Text(report_panel, height=18, bg=self.PANEL2, fg=self.FG,
                                  insertbackground=self.FG, relief="flat", wrap="word",
                                  font=("Consolas", 9))
        self.live_report.pack(fill="both", expand=True)
        self.live_report.insert("end", "Waiting for a GameAssembly.dll candidate.\n")
        self.live_report.configure(state="disabled")

        features = ttk.Frame(self.live_tab, style="Panel.TFrame", padding=10)
        features.pack(fill="x", pady=(10, 0))
        ttk.Label(features, text="LIVE FEATURE SWITCHES (EXTERNAL RUNTIME PROFILE)", style="Header.TLabel").grid(row=0, column=0, sticky="w", padx=(0, 20))
        self.live_esp_var = tk.BooleanVar(value=False)
        self.live_aim_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(features, text="ESP", variable=self.live_esp_var,
                        command=self._live_feature_changed).grid(row=0, column=1, sticky="w", padx=8)
        ttk.Checkbutton(features, text="Aim assist", variable=self.live_aim_var,
                        command=self._live_feature_changed).grid(row=0, column=2, sticky="w", padx=8)
        ttk.Label(features, text="Target bone").grid(row=0, column=3, sticky="e", padx=(18, 5))
        self.live_bone_var = tk.StringVar(value="Head")
        bone_combo = ttk.Combobox(features, state="readonly", width=16, textvariable=self.live_bone_var,
                                  values=[BONE_LABELS[k] for k in BONE_KEYS])
        bone_combo.grid(row=0, column=4, sticky="w")
        bone_combo.bind("<<ComboboxSelected>>", lambda _event: self._live_feature_changed())
        ttk.Label(features, text="FOV").grid(row=0, column=5, sticky="e", padx=(18, 5))
        self.live_fov_var = tk.DoubleVar(value=8.0)
        ttk.Scale(features, from_=1.0, to=30.0, variable=self.live_fov_var,
                  command=lambda _v: self._live_feature_changed()).grid(row=0, column=6, sticky="ew", padx=5)
        self.live_feature_status = tk.StringVar(value="Automatic startup: waiting for the loaded AIMS runtime and robrun.exe + GameAssembly.dll.")
        self._load_live_feature_config()
        ttk.Label(features, textvariable=self.live_feature_status, style="Muted.TLabel",
                  wraplength=1050, justify="left").grid(row=1, column=0, columnspan=7, sticky="w", pady=(8, 0))
        ttk.Button(features, text="SAVE + APPLY PROFILE", style="Accent.TButton",
                   command=self._apply_game_settings).grid(row=2, column=0, sticky="w", pady=(8, 0))
        features.columnconfigure(6, weight=1)

    def _live_report_write(self, text: str) -> None:
        self.live_report.configure(state="normal")
        self.live_report.delete("1.0", "end")
        self.live_report.insert("end", text.rstrip() + "\n")
        self.live_report.configure(state="disabled")
        try:
            report_path = APP_ROOT / "reports" / "live_game_last_report.txt"
            report_path.parent.mkdir(parents=True, exist_ok=True)
            report_path.write_text(text.rstrip() + "\n", encoding="utf-8")
        except OSError:
            pass

    def _auto_post(self, callback, *args) -> None:
        """Schedule a UI callback from the background startup worker."""
        try:
            self.root.after(0, callback, *args)
        except tk.TclError:
            pass

    def _stop_auto_pipeline(self, timeout: float = 0.05) -> bool:
        """Signal the discovery worker and report whether it has fully exited."""
        self.auto_pipeline_active = False
        self.auto_pipeline_stop_event.set()
        thread = getattr(self, "auto_pipeline_thread", None)
        if thread is None or not thread.is_alive():
            return True
        if thread is threading.current_thread():
            return False
        thread.join(timeout=max(0.0, float(timeout)))
        return not thread.is_alive()

    def _auto_pipeline_start(self) -> None:
        if self._closing or self.auto_pipeline_active:
            return
        self.auto_pipeline_stop_event.clear()
        self.auto_pipeline_active = True
        self.auto_pipeline_thread = threading.Thread(
            target=self._auto_pipeline_worker, name="AIMS-RobRun-AutoAttach", daemon=True
        )
        self.auto_pipeline_thread.start()

    def _auto_pipeline_worker(self) -> None:
        """Connect, wait for robrun.exe, attach, resolve roots, and hand off to sampling."""
        channel = None
        session = None
        inspector = None
        handed_off = False
        runtime = AimsGameRuntime(
            APP_ROOT / "data" / "dumps" / "TYPEINFO_DUMP.txt",
            APP_ROOT / "research" / "aim_runtime_symbols.json",
        )
        next_root_attempt = 0.0
        last_wait_notice = 0.0
        try:
            while self.auto_pipeline_active and not self.auto_pipeline_stop_event.is_set():
                if channel is None:
                    try:
                        channel = SharedMemoryRuntimeChannel(timeout_ms=1800)
                        channel.ping()
                        state = channel.query_status()
                        self._auto_post(self._auto_runtime_connected, channel, state)
                    except (RuntimeChannelError, OSError) as exc:
                        if channel is not None:
                            try:
                                channel.close()
                            except Exception:
                                pass
                            channel = None
                        now = time.monotonic()
                        if now - last_wait_notice > 3.0:
                            self._auto_post(
                                self.live_feature_status.set,
                                f"Waiting for AimsOrbitGameRuntime device: {exc}"
                            )
                            last_wait_notice = now
                        self.auto_pipeline_stop_event.wait(1.5)
                        continue

                if session is None:
                    try:
                        driver_status = channel.query_status()
                        rows = discover_gameassembly_processes(process_name="robrun.exe")
                        self._auto_post(self._live_apply_candidates, rows, None)
                    except Exception as exc:
                        self._auto_post(self.live_feature_status.set, f"Game discovery error: {exc}")
                        self.auto_pipeline_stop_event.wait(2.0)
                        continue

                    candidate = select_driver_observed_candidate(rows, driver_status)
                    if candidate is None:
                        now = time.monotonic()
                        if now - last_wait_notice > 3.0:
                            if driver_status.gameassembly_seen:
                                message = (
                                    f"Driver observed GameAssembly for PID {driver_status.process_id}, "
                                    "but its current module tuple is not in the process list yet. Refreshing..."
                                )
                            else:
                                message = "Runtime connected. Waiting for the driver to observe robrun.exe + GameAssembly.dll."
                            self._auto_post(self.live_feature_status.set, message)
                            last_wait_notice = now
                        self.auto_pipeline_stop_event.wait(1.5)
                        continue

                    process, module = candidate
                    try:
                        current = next((item for item in enumerate_processes() if item.pid == process.pid), None)
                        if current is None or not identity_matches(process, current):
                            raise RuntimeDiscoveryError("robrun.exe exited or its PID was reused during discovery.")
                        session, inspector = runtime.attach(
                            RuntimeCandidate(current, module), channel=channel
                        )
                        self._auto_post(self._auto_session_attached, session, inspector)
                        next_root_attempt = 0.0
                    except (RuntimeDiscoveryError, RuntimeChannelError, OSError, ValueError) as exc:
                        self._auto_post(
                            self.live_feature_status.set,
                            f"Found robrun.exe + GameAssembly.dll; waiting for driver attach validation: {exc}"
                        )
                        self.auto_pipeline_stop_event.wait(2.0)
                        continue

                if session is not None and inspector is not None:
                    try:
                        current = next((item for item in enumerate_processes() if item.pid == session.process.pid), None)
                        if current is None or not identity_matches(session.process, current):
                            raise RuntimeDiscoveryError("robrun.exe exited or its process identity changed.")
                        if time.monotonic() < next_root_attempt:
                            self.auto_pipeline_stop_event.wait(1.0)
                            continue
                        self._auto_post(
                            self.live_feature_status.set,
                            "robrun.exe attached. Resolving the AIMS TypeInfo, camera and character-roster chain..."
                        )
                        report = runtime.resolve_root_chain(inspector, session, max_scan_bytes=128 * 1024 * 1024)
                        if report.active_battle_characters and report.camera_links:
                            handed_off = True
                            self._auto_post(self._auto_pipeline_ready, channel, session, inspector, report)
                            return
                        self._auto_post(self._auto_root_chain_incomplete, report)
                        next_root_attempt = time.monotonic() + 15.0
                    except (RuntimeDiscoveryError, RuntimeChannelError, OSError, ValueError) as exc:
                        if "exited" in str(exc).casefold() or "identity changed" in str(exc).casefold():
                            try:
                                session.close()
                            except Exception:
                                pass
                            session = None
                            inspector = None
                            self._auto_post(self._auto_session_lost)
                            continue
                        self._auto_post(
                            self.live_feature_status.set,
                            f"Root-chain validation is retrying: {exc}"
                        )
                        next_root_attempt = time.monotonic() + 15.0
                self.auto_pipeline_stop_event.wait(1.0)
        finally:
            if not handed_off:
                if session is not None:
                    try:
                        session.close()
                    except Exception:
                        pass
                if channel is not None:
                    try:
                        channel.close()
                    except Exception:
                        pass

    def _auto_runtime_connected(self, channel, state) -> None:
        if self.live_runtime_channel is None:
            self.live_runtime_channel = channel
        elif self.live_runtime_channel is not channel:
            try:
                channel.close()
            except Exception:
                pass
        detail = (f"Kernel already observed GameAssembly for PID {state.process_id}.") if state.gameassembly_seen else "Waiting for the GameAssembly image-load event."
        self.live_feature_status.set("AIMS Game Runtime connected. " + detail + " Waiting for robrun.exe.")
        self._live_report_write(
            "CONNECTED TO AIMS ORBIT GAME RUNTIME\n"
            r"Device: \\.\AimsOrbitGameRuntime" + "\n"
            "Channel: MDL-pinned shared-memory mailbox, ABI v2 (128 ranges / 64 KiB)\n" + detail
        )

    def _auto_session_attached(self, session, inspector) -> None:
        if self._closing:
            return  # Worker still owns the session and closes it in its finally block.
        if self.live_session is not None and self.live_session is not session:
            try:
                self.live_session.close()
            except Exception:
                pass
        self.live_session = session
        self.live_inspector = inspector
        self.live_feature_status.set(
            f"Attached to robrun.exe PID {session.process.pid}; validating AIMS roots and roster..."
        )

    def _auto_root_chain_incomplete(self, report) -> None:
        self.live_root_report = None
        self._live_report_write(
            "AIMS ROOT-CHAIN VALIDATION IS NOT READY\n"
            f"BattleModel instances: {len(report.battle_model_instances)}\n"
            f"BattleCharacterModel instances: {len(report.character_instances)}\n"
            f"Active BattleCharacters: {len(report.active_battle_characters)}\n"
            f"Camera links: {len(report.camera_links)}\n"
            "AIMS will retry while robrun.exe remains attached.\n"
        )
        self.live_feature_status.set(
            "robrun.exe is attached; camera/roster links are not fully ready yet. Retrying automatically."
        )

    def _auto_pipeline_ready(self, channel, session, inspector, report) -> None:
        if self._closing:
            try:
                session.close()
            except Exception:
                pass
            try:
                channel.close()
            except Exception:
                pass
            return
        self.live_runtime_channel = channel
        self.live_session = session
        self.live_inspector = inspector
        self.live_root_report = report
        self._live_report_write(
            "AIMS AUTO-ATTACH READY\n"
            f"Process: {session.process.name}\nPID: {session.process.pid}\n"
            f"GameAssembly: {format_address(inspector.game_module.base)}\n"
            f"SHA-256: {inspector.fingerprint.sha256}\n"
            f"Validated BattleCharacters: {len(report.active_battle_characters)}\n"
            f"Validated camera links: {len(report.camera_links)}\n"
            "Dump-derived roots and current process identity passed validation.\n"
            "Starting the saved external aim/telemetry profile."
        )
        self.live_feature_status.set(
            f"AIMS attached to robrun.exe PID {session.process.pid}; "
            f"{len(report.active_battle_characters)} characters and camera links validated. Starting features."
        )
        self._start_external_features()

    def _auto_session_lost(self) -> None:
        self.live_session = None
        self.live_inspector = None
        self.live_root_report = None
        self.live_feature_status.set("robrun.exe exited. Waiting for the next robrun.exe + GameAssembly.dll instance.")

    def _live_load_driver(self) -> None:
        """Connect to the already-loaded AIMS shared-memory runtime device."""
        if self.live_runtime_channel is not None:
            try:
                self.live_runtime_channel.ping()
                state = self.live_runtime_channel.query_status()
                detail = (f"Kernel observed GameAssembly: PID {state.process_id}, "
                          f"base 0x{state.module_base:X}, size 0x{state.module_size:X}.") if state.gameassembly_seen else "Waiting for GameAssembly.dll image-load notification."
                self.live_feature_status.set("Runtime channel is already connected. " + detail)
                return
            except RuntimeChannelError:
                try:
                    self.live_runtime_channel.close()
                except Exception:
                    pass
                self.live_runtime_channel = None
        if not self._stop_auto_pipeline():
            self.live_feature_status.set("Waiting for the auto-attach worker before reconnecting to the driver...")
            self.root.after(150, self._live_load_driver)
            return
        if not self._live_detach():
            return
        try:
            channel = SharedMemoryRuntimeChannel()
            channel.ping()
            state = channel.query_status()
            self.live_runtime_channel = channel
            if state.gameassembly_seen:
                detail = (f"Kernel observed GameAssembly: PID {state.process_id}, "
                          f"base 0x{state.module_base:X}, size 0x{state.module_size:X}.")
            else:
                detail = ("Kernel has not observed GameAssembly.dll yet. "
                          "Start/restart the game after the driver is loaded.")
            self._live_report_write(
                "CONNECTED TO AIMS ORBIT GAME RUNTIME\n"
                r"Device: \\.\AimsOrbitGameRuntime" + "\n"
                "Channel: MDL-pinned shared-memory mailbox, ABI v2 (128 ranges / 64 KiB)\n" + detail
            )
            self.live_feature_status.set("Runtime channel connected. Wait for GameAssembly.dll.")
        except (RuntimeChannelError, OSError) as exc:
            self.live_runtime_channel = None
            self._live_report_write(f"Runtime connection failed: {exc}")
            self.live_feature_status.set(f"Runtime connection failed: {exc}")

    def _live_unload_driver(self) -> None:
        """Disconnect the client; driver lifetime is managed externally."""
        if not self._stop_auto_pipeline():
            self.live_feature_status.set("Waiting for the auto-attach worker to release its runtime channel...")
            self.root.after(150, self._live_unload_driver)
            return
        if not self._live_detach():
            return
        if self.live_runtime_channel is not None:
            self.live_runtime_channel.close()
            self.live_runtime_channel = None
        self._live_report_write("Shared-memory runtime channel disconnected. Driver remains loaded.")
        self.live_feature_status.set("Runtime channel disconnected; driver lifetime is managed externally.")

    def _live_start_watch(self) -> None:
        if self.live_watch_active:
            return
        self.live_watch_active = True
        self.live_feature_status.set("Searching for robrun.exe with GameAssembly.dll...")
        self._live_report_write("Watching for robrun.exe + GameAssembly.dll.")
        self.live_watch_thread = threading.Thread(target=self._live_watch_worker, daemon=True)
        self.live_watch_thread.start()

    def _live_stop_watch(self) -> None:
        self.live_watch_active = False
        self._stop_auto_pipeline()
        self.live_feature_status.set("Automatic game wait stopped.")

    def _live_watch_worker(self) -> None:
        while self.live_watch_active:
            try:
                rows = discover_gameassembly_processes(process_name="robrun.exe")
                message = None
            except Exception as exc:
                rows, message = [], str(exc)
            try:
                self.root.after(0, self._live_apply_candidates, rows, message)
            except tk.TclError:
                return
            if rows:
                # Keep monitoring for multiple candidate processes, but back off to reduce polling.
                time.sleep(2.5)
            else:
                time.sleep(2.0)

    def _live_apply_candidates(self, rows, error=None) -> None:
        if not self.live_watch_active and not self.auto_pipeline_active:
            return
        self.live_candidate_tree.delete(*self.live_candidate_tree.get_children())
        self.live_candidates.clear()
        if error:
            self.live_feature_status.set(f"Game discovery error: {error}")
            return
        for index, (process, module) in enumerate(rows):
            iid = f"{process.pid}:{index}"
            self.live_candidates[iid] = (process, module)
            self.live_candidate_tree.insert("", "end", iid=iid,
                values=(process.pid, process.name, format_address(module.base), f"{module.size:,}"))
        kernel_note = ""
        if self.live_runtime_channel is not None:
            try:
                state = self.live_runtime_channel.query_status()
                if state.gameassembly_seen:
                    kernel_note = f" Kernel observed PID {state.process_id} at 0x{state.module_base:X}."
            except RuntimeChannelError as exc:
                kernel_note = f" Driver status: {exc}"
        if rows:
            self.live_feature_status.set(
                f"Found {len(rows)} robrun.exe process(es) with GameAssembly.dll." + kernel_note
            )
        else:
            self.live_feature_status.set("Waiting for robrun.exe + GameAssembly.dll." + kernel_note)

    def _live_attach_selected(self) -> None:
        selection = self.live_candidate_tree.selection()
        candidate = self.live_candidates.get(selection[0]) if selection else None
        if candidate is None:
            self.live_feature_status.set("Select a GameAssembly.dll candidate first.")
            return
        if self.live_runtime_channel is None:
            self.live_feature_status.set("Connect to the AimsOrbitGameRuntime device first.")
            return
        process, expected_module = candidate
        if not self._stop_auto_pipeline():
            self.live_feature_status.set("Waiting for automatic discovery to release its channel before manual attach...")
            self.root.after(150, self._live_attach_selected)
            return
        if not self._live_detach():
            return
        if self.live_runtime_channel is not None:
            try:
                self.live_runtime_channel.ping()
            except RuntimeChannelError:
                self.live_feature_status.set("Runtime channel was released. Reconnecting; select the game candidate again after connection.")
                self._live_load_driver()
                return
        try:
            current = next((p for p in enumerate_processes() if p.pid == process.pid), None)
            if current is None or not identity_matches(process, current):
                raise RuntimeDiscoveryError("Process exited or PID was reused; run Wait for Game again.")
            runtime = AimsGameRuntime(
                APP_ROOT / "data" / "dumps" / "TYPEINFO_DUMP.txt",
                APP_ROOT / "research" / "aim_runtime_symbols.json",
            )
            session, inspector = runtime.attach(
                RuntimeCandidate(current, expected_module), channel=self.live_runtime_channel
            )
            self.live_session = session
            self.live_inspector = inspector
            self.live_feature_status.set(
                f"DRIVER-ATTACHED: {process.name} PID {process.pid} | GameAssembly {format_address(inspector.game_module.base)}"
            )
            self._live_report_write(
                f"DRIVER-BACKED ATTACH SUCCEEDED\nProcess: {process.name}\nPID: {process.pid}\n"
                f"Creation time: 0x{current.creation_time or 0:X}\n"
                f"GameAssembly: {format_address(inspector.game_module.base)}\n"
                f"Image size: 0x{inspector.game_module.size:X}\n"
                f"PE ImageBase: {format_address(inspector.fingerprint.pe_image_base or 0)}\n"
                f"SHA-256: {inspector.fingerprint.sha256}\n"
                "Runtime bytes are now read through the MDL-pinned shared-memory channel."
            )
        except (RuntimeDiscoveryError, RuntimeChannelError, OSError, ValueError) as exc:
            self.live_feature_status.set(f"Attach failed: {exc}")
            self._live_report_write(f"Driver-backed attach failed: {exc}")

    def _live_probe(self) -> None:
        if self.live_inspector is None or self.live_session is None or not self.live_session.attached:
            self.live_feature_status.set("Attach to GameAssembly.dll first.")
            return
        inspector = self.live_inspector
        lines = ["LIVE TYPEINFO ANCHORS"]
        for row in inspector.probe_core_anchors():
            lines.append(
                f"{row.symbol}\n  preferred VA={format_address(row.preferred_va)} "
                f"RVA={('0x%X' % row.rva) if row.rva is not None else 'unresolved'} "
                f"slot={format_address(row.slot_address or 0)} "
                f"class={format_address(row.class_pointer or 0)}\n  {row.note}"
            )
        lines.append("\nLIVE METHOD BYTES")
        method_names = [
            "BattleCharacterModel.get_CenterPosition", "BattleCharacterModel.get_IsDead",
            "BattleCharacterModel.get_Velocity", "BattleCharacterModel.get_Transform",
            "BattleCharacterModel.get_ReplicatedTransform", "BattleCharacterModel.get_Animator",
            "BattleCharacterModel.get_SkeletonModel", "BattleCharacterModel.get_SkeletonAnimationModel",
            "BattleCharacterModel.get_HitBoxAccess", "BattleCameraModel.get_Position",
            "BattleCameraModel.get_Forward", "BattleCameraModel.get_Right",
            "BattleCameraModel.get_Up", "Animator.GetBoneTransform",
            "Transform.GetChild", "Transform.GetParent", "Transform.GetPositionAndRotation",
            "SkeletonModel.GetBoneData", "SkeletonModel.GetBonesData",
            "SkeletonModel.GetLocalPositionOrientation", "BattleAimTargetUpdater.RaycastTarget",
            "AimAssistModel.get_TargetPoint", "PlayerRotationInputModel.SetRotation",
        ]
        for method in inspector.probe_methods(method_names, 24):
            lines.append(f"{method.symbol} RVA=0x{method.rva:X} @ {format_address(method.runtime_address)}\n  {method.status}: {method.bytes_hex}")
        lines.append("\nSIMPLE GETTER FIELD CANDIDATES (dynamic code analysis)")
        getters = [
            "BattleCharacterModel.get_CenterPosition", "BattleCharacterModel.get_IsDead",
            "BattleCharacterModel.get_Velocity", "BattleCharacterModel.get_Transform",
            "BattleCharacterModel.get_SkeletonModel", "BattleCharacterModel.get_SkeletonAnimationModel",
            "BattleCharacterModel.get_Animator", "BattleCameraModel.get_Position",
            "BattleCameraModel.get_Forward", "BattleCameraModel.get_Right", "BattleCameraModel.get_Up",
        ]
        try:
            candidates = inspector.resolve_getter_candidates(getters)
            for name, items in candidates.items():
                if items:
                    summary = ", ".join(f"+0x{x.displacement:X}/{x.width}B ({x.kind})" for x in items)
                else:
                    summary = "no simple direct-field load recognized"
                lines.append(f"{name}: {summary}")
        except RuntimeDiscoveryError as exc:
            lines.append(f"Getter analysis stopped: {exc}")
        lines.append("\nNOTE: candidate field displacements are provisional until corroborated against live objects and the exact build.")
        self._live_report_write("\n".join(lines))
        self.live_feature_status.set("Live module inspection complete. Entity-instance and transform validation is the next runtime stage.")

    def _live_scan_characters(self) -> None:
        if self.live_inspector is None or self.live_session is None or not self.live_session.attached:
            self.live_feature_status.set("Attach to GameAssembly.dll first.")
            return
        self.live_feature_status.set("Resolving BattleCharacterModel TypeInfo and scanning committed private heap regions...")
        inspector = self.live_inspector
        session = self.live_session
        threading.Thread(target=self._live_scan_characters_worker, args=(inspector, session), daemon=True).start()

    def _live_scan_characters_worker(self, inspector, session) -> None:
        try:
            anchor = next((row for row in inspector.probe_core_anchors()
                           if row.symbol.endswith("BattleCharacterModel_TypeInfo")), None)
            if anchor is None or not anchor.pointer_valid or not anchor.class_name_verified or not anchor.class_pointer:
                raise RuntimeDiscoveryError("BattleCharacterModel TypeInfo did not pass live class-name verification; object scan was not started.")
            result = session.scan_pointer_instances(
                anchor.class_pointer, max_bytes=256 * 1024 * 1024, max_hits=5000
            )
            skeleton_symbol = "Models.Models.Skeleton.SkeletonModel_TypeInfo"
            skeleton_links = inspector.corroborate_pointer_field(
                result.instances, "BattleCharacterModel.get_SkeletonModel", skeleton_symbol,
                max_objects=256,
            )
            animation_symbol = "Models.Models.SkeletonAnimation.SkeletonAnimationModel_TypeInfo"
            animation_links = inspector.corroborate_pointer_field(
                result.instances, "BattleCharacterModel.get_SkeletonAnimationModel", animation_symbol,
                max_objects=256,
            )
            animator_links = inspector.corroborate_pointer_field(
                result.instances, "BattleCharacterModel.get_Animator", "UnityEngine.Animator_TypeInfo",
                max_objects=256,
            )
            lines = [
                "BATTLE CHARACTER INSTANCE SCAN",
                f"Verified class pointer: {format_address(anchor.class_pointer)}",
                f"Candidate instances: {len(result.instances)}",
                f"Bytes scanned: {result.bytes_scanned:,}",
                f"Readable private regions: {result.regions_scanned}",
                f"Read failures: {result.read_failures}",
                f"Budget/hit cap reached: {result.truncated}",
                "\nDYNAMIC OBJECT-LINK CORRELATION",
            ]
            for title, matches in (("SkeletonModel", skeleton_links),
                                    ("SkeletonAnimationModel", animation_links),
                                    ("Unity Animator", animator_links)):
                if matches:
                    for match in matches:
                        lines.append(
                            f"{title}: BattleCharacterModel+0x{match.displacement:X} "
                            f"matched {match.support_count} object(s); samples: " +
                            ", ".join(format_address(x) for x in match.sample_targets[:4])
                        )
                else:
                    lines.append(f"{title}: no corroborated pointer field found in sampled objects.")
            lines.append("\nSample object addresses:")
            lines.extend(f"  {format_address(address)}" for address in result.instances[:100])
            lines.append("\nA field offset is reported only when the getter's live displacement and the target object's verified Il2CppClass pointer agree.")
            try:
                self.root.after(0, self._live_scan_done, "\n".join(lines),
                                f"Found {len(result.instances)} BattleCharacterModel candidate(s).")
            except tk.TclError:
                return
        except Exception as exc:
            try:
                self.root.after(0, self._live_scan_done, f"Character scan failed: {exc}", str(exc))
            except tk.TclError:
                return

    def _live_scan_done(self, report: str, status: str) -> None:
        self._live_report_write(report)
        self.live_feature_status.set(status)

    def _live_resolve_root_chain(self) -> None:
        if self.live_inspector is None or self.live_session is None or not self.live_session.attached:
            self.live_feature_status.set("Attach to GameAssembly.dll first.")
            return
        self.live_feature_status.set("Resolving AIMS BattleModel -> BattleEntitiesModel -> WorldEntitiesModel and rig links...")
        inspector, session = self.live_inspector, self.live_session
        threading.Thread(target=self._live_root_chain_worker, args=(inspector, session), daemon=True).start()

    def _live_root_chain_worker(self, inspector, session) -> None:
        try:
            runtime = AimsGameRuntime(
                APP_ROOT / "data" / "dumps" / "TYPEINFO_DUMP.txt",
                APP_ROOT / "research" / "aim_runtime_symbols.json",
            )
            report = runtime.resolve_root_chain(inspector, session, max_scan_bytes=128 * 1024 * 1024)
            lines = ["AIMS LIVE ROOT-CHAIN REPORT"]
            for probe in report.probes:
                if probe.symbol.endswith((
                    "BattleModel_TypeInfo", "BattleEntitiesModel_TypeInfo",
                    "WorldEntitiesModel_TypeInfo", "BattleCharacterModel_TypeInfo",
                    "SkeletonModel_TypeInfo", "SkeletonAnimationModel_TypeInfo",
                    "BattleCameraModel_TypeInfo", "BattleCharacterModel[]_TypeInfo",
                    "List_BattleCharacterModel__TypeInfo",
                    "Dictionary_int__BattleCharacterModel__TypeInfo",
                )):
                    lines.append(
                        f"{probe.symbol}: class={format_address(probe.class_pointer or 0)} | "
                        f"verified={probe.class_name_verified} | {probe.note}"
                    )
            lines.append(f"\nBattleModel instances: {len(report.battle_model_instances)}")
            lines.append(f"BattleCharacterModel instances: {len(report.character_instances)}")
            lines.append(f"Active BattleCharacters in validated array/list: {len(report.active_battle_characters)}")
            for view in report.character_collection_views:
                source = "direct array" if view.direct_array else f"collection+0x{view.source_field_offset:X}"
                lines.append(
                    f"  roster array {format_address(view.array_address)}: {view.matched_count}/{view.count} "
                    f"validated characters ({source})"
                )
            for title, matches in (
                ("BattleModel -> BattleEntitiesModel", report.battle_entities_links),
                ("BattleModel -> BattleCameraModel", report.camera_links),
                ("BattleEntitiesModel -> WorldEntitiesModel", report.world_entities_links),
                ("WorldEntitiesModel -> BattleCharacters collection", report.battle_character_collection_links),
                ("BattleCharacterModel -> SkeletonModel", report.skeleton_links),
                ("BattleCharacterModel -> SkeletonAnimationModel", report.skeleton_animation_links),
                ("BattleCharacterModel -> Unity Animator", report.animator_links),
            ):
                lines.append(f"\n{title}:")
                if not matches:
                    lines.append("  no cross-validated link yet")
                for match in matches:
                    lines.append(
                        f"  +0x{match.displacement:X} supported by {match.support_count} sampled object(s); "
                        f"targets=" + ", ".join(format_address(x) for x in match.sample_targets[:4])
                    )
            for index, scan in enumerate(report.scans, 1):
                lines.append(
                    f"\nHeap scan {index}: {len(scan.instances)} hits, {scan.bytes_scanned:,} bytes, "
                    f"{scan.regions_scanned} private regions, {scan.read_failures} failures, truncated={scan.truncated}"
                )
            self.root.after(0, self._live_root_chain_done, report, "\n".join(lines))
        except Exception as exc:
            try:
                self.root.after(0, self._live_scan_done, f"Root-chain resolution failed: {exc}", str(exc))
            except tk.TclError:
                return

    def _live_root_chain_done(self, report, text: str) -> None:
        self.live_root_report = report
        self._live_report_write(text)
        if report.active_battle_characters and report.camera_links:
            self.live_feature_status.set(
                f"Root chain resolved: {len(report.active_battle_characters)} validated BattleCharacters; "
                f"{len(report.camera_links)} camera link(s). Start the external loop to resolve fields and bones."
            )
        else:
            self.live_feature_status.set(
                "Root chain report saved, but camera or roster links are incomplete. Review diagnostics before starting features."
            )

    def _start_external_features(self) -> None:
        if self.external_runtime is not None and self.external_runtime.running:
            self.external_runtime_status.set("External runtime is already running.")
            return
        if self.live_session is None or self.live_inspector is None or not self.live_session.attached:
            self.external_runtime_status.set("Attach to GameAssembly.dll first.")
            return
        if self.live_root_report is None:
            self.external_runtime_status.set("Resolve the AIMS root chain before starting live sampling.")
            return
        try:
            self._apply_game_settings()
            self._ensure_esp_overlay(self.live_session.process.pid)
            self.external_runtime = ExternalFeatureRuntime(
                session=self.live_session, inspector=self.live_inspector,
                root_report=self.live_root_report,
                aim_profile_path=self.profile_path,
                esp_profile_path=APP_ROOT / "config" / "esp_profile.json",
                pid=self.live_session.process.pid,
                status_callback=lambda message: self.root.after(0, self._external_runtime_status, message),
            )
            self.external_runtime.start()
            self.external_runtime_status.set(
                f"Starting external sampler for PID {self.live_session.process.pid}; "
                "camera/roster/rig diagnostics will appear here."
            )
        except Exception as exc:
            self.external_runtime = None
            self.external_runtime_status.set(f"External runtime failed to start: {type(exc).__name__}: {exc}")

    def _external_runtime_status(self, message: str) -> None:
        self.external_runtime_status.set(message)
        self.game_apply_status.set(message)
        folded = message.casefold()
        if "bone points" in folded or "camera" in folded:
            self.rig_status.set("Live rig/runtime: " + message)
        if message.startswith("External runtime failed:") and not self._closing and not self._runtime_reconnect_pending:
            self._runtime_reconnect_pending = True
            # Let the worker finish its finally block before the channel/session are replaced.
            self.root.after(900, self._restart_auto_attach_after_runtime_failure)

    def _restart_auto_attach_after_runtime_failure(self) -> None:
        self._runtime_reconnect_pending = False
        if self._closing:
            return
        if not self._stop_auto_pipeline():
            self._runtime_reconnect_pending = True
            self.root.after(150, self._restart_auto_attach_after_runtime_failure)
            return
        if not self._stop_external_features(silent=True):
            # Do not close the session or mailbox while the sampler is still using it.
            self._runtime_reconnect_pending = True
            self.root.after(500, self._restart_auto_attach_after_runtime_failure)
            return
        session, self.live_session = self.live_session, None
        if session is not None:
            try:
                session.close()
            except Exception:
                pass
        self.live_inspector = None
        self.live_root_report = None
        channel, self.live_runtime_channel = self.live_runtime_channel, None
        if channel is not None:
            try:
                channel.close()
            except Exception:
                pass
        self.live_feature_status.set("Runtime stopped unexpectedly. Reconnecting to the driver and waiting for robrun.exe...")
        self._auto_pipeline_start()

    def _stop_external_features(self, *, silent: bool = False) -> bool:
        runtime = self.external_runtime
        if runtime is not None:
            try:
                stopped = runtime.stop(timeout=0.25)
            except Exception as exc:
                stopped = False
                if not silent and hasattr(self, "external_runtime_status"):
                    self.external_runtime_status.set(f"Runtime shutdown error: {exc}")
            if not stopped:
                if not silent and hasattr(self, "external_runtime_status"):
                    self.external_runtime_status.set(
                        "Runtime is still finishing a sample; resources have been kept open safely."
                    )
                return False
            if self.external_runtime is runtime:
                self.external_runtime = None
        overlay, self.esp_overlay_process = self.esp_overlay_process, None
        self._esp_overlay_pid = None
        if overlay is not None and overlay.poll() is None:
            try:
                overlay.terminate()
                overlay.wait(timeout=1.0)
            except Exception:
                try: overlay.kill()
                except Exception: pass
        if not silent and hasattr(self, "external_runtime_status"):
            self.external_runtime_status.set("External aim/ESP loop stopped.")
        return True

    def _ensure_esp_overlay(self, pid: int) -> None:
        pid = int(pid)
        current = self.esp_overlay_process
        if current is not None and current.poll() is None:
            if self._esp_overlay_pid == pid:
                return
            # A new game process needs a new overlay PID filter.
            try:
                current.terminate()
                current.wait(timeout=1.0)
            except Exception:
                try:
                    current.kill()
                except Exception:
                    pass
        self.esp_overlay_process = None
        self._esp_overlay_pid = None
        overlay = APP_ROOT / "python" / "aims_orbit_esp" / "overlay.py"
        config_path = APP_ROOT / "config" / "esp_profile.json"
        self._save_esp_profile()
        self.esp_overlay_process = subprocess.Popen(
            [sys.executable, str(overlay), "--pid", str(pid), "--config", str(config_path)],
            cwd=str(overlay.parent), close_fds=True,
        )
        self._esp_overlay_pid = pid

    def _live_detach(self) -> bool:
        """Stop sampling before releasing the session it depends on."""
        if not self._stop_external_features(silent=True):
            self.live_feature_status.set(
                "Sampler is still stopping; the attached session remains open until cleanup completes."
            )
            return False
        session = self.live_session
        if session is not None:
            try:
                session.close()
            except Exception as exc:
                self.live_feature_status.set(f"Session close reported an error: {exc}")
                return False
        self.live_session = None
        self.live_inspector = None
        self.live_root_report = None
        self.live_feature_status.set("Detached from GameAssembly.dll. Shared runtime channel remains connected.")
        if hasattr(self, "external_runtime_status"):
            self.external_runtime_status.set("External runtime stopped because the game session detached.")
        return True

    def _load_live_feature_config(self) -> None:
        import json
        path = APP_ROOT / "config" / "live_features.json"
        if not path.is_file():
            return
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            self.live_esp_var.set(bool(payload.get("esp_enabled", False)))
            self.live_aim_var.set(bool(payload.get("aim_assist_enabled", False)))
            bone = payload.get("target_bone", "head")
            self.live_bone_var.set(BONE_LABELS.get(bone, BONE_LABELS["head"]))
            self.live_fov_var.set(max(1.0, min(30.0, float(payload.get("fov_degrees", 8.0)))))
            if hasattr(self, "_esp_vars") and "esp_enabled" in self._esp_vars:
                self._esp_vars["esp_enabled"].set(bool(payload.get("esp_enabled", False)))
            if "enabled" in self._vars:
                self._vars["enabled"].set(bool(payload.get("aim_assist_enabled", False)))
                self._vars["target_bone"].set(BONE_LABELS.get(bone, BONE_LABELS["head"]))
                self._vars["fov_radius_deg"].set(self.live_fov_var.get())
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            self.live_feature_status.set("Saved feature profile could not be loaded; defaults are active.")

    def _live_feature_changed(self) -> None:
        import json
        bone_label = self.live_bone_var.get()
        bone = next((key for key, label in BONE_LABELS.items() if label == bone_label), "head")
        payload = {
            "schema_version": 1,
            "esp_enabled": bool(self.live_esp_var.get()),
            "aim_assist_enabled": bool(self.live_aim_var.get()),
            "target_bone": bone,
            "fov_degrees": round(float(self.live_fov_var.get()), 1),
        }
        target = APP_ROOT / "config" / "live_features.json"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        if hasattr(self, "_esp_vars") and "esp_enabled" in self._esp_vars:
            self._esp_vars["esp_enabled"].set(payload["esp_enabled"])
        if "enabled" in self._vars:
            self._vars["enabled"].set(payload["aim_assist_enabled"])
            self._vars["target_bone"].set(BONE_LABELS[bone])
            self._vars["fov_radius_deg"].set(payload["fov_degrees"])
        self.live_feature_status.set("Live feature profile updated. External runtime reloads the saved profiles automatically.")
        if hasattr(self, "game_apply_status"):
            self._apply_game_settings()

    def _build_aim_tab(self) -> None:
        layout = ttk.Frame(self.aim_tab)
        layout.pack(fill="both", expand=True)
        controls = ttk.Frame(layout, style="Panel.TFrame", padding=16)
        controls.pack(side="left", fill="y", padx=(0, 14))
        preview = ttk.Frame(layout, style="Panel.TFrame", padding=14)
        preview.pack(side="left", fill="both", expand=True)
        controls.configure(width=350)
        controls.pack_propagate(False)
        ttk.Label(controls, text="TARGETING PROFILE", style="Header.TLabel").pack(anchor="w", pady=(0, 12))

        self._vars["enabled"] = tk.BooleanVar(value=False)
        ttk.Checkbutton(controls, text="Enable aim-assist profile", variable=self._vars["enabled"], command=self.refresh).pack(anchor="w", pady=(0, 8))
        self._combo(controls, "Aim method", "aim_method", ["Classic", "Aim AI"], {"Classic": "classic", "Aim AI": "aim_ai"})
        self._combo(controls, "Target priority", "target_priority",
                    ["Balanced", "Closest to crosshair", "Nearest", "Game-engaged"],
                    {"Balanced": "balanced", "Closest to crosshair": "crosshair", "Nearest": "nearest", "Game-engaged": "engaged"})
        self._combo(controls, "Smoothing model", "smoothing_mode",
                    ["Critically damped", "Exponential"],
                    {"Critically damped": "critically_damped", "Exponential": "exponential"})
        self._combo(controls, "Activation mode", "activation_mode", ["Hold", "Toggle"], {"Hold": "hold", "Toggle": "toggle"})
        self._combo(controls, "Activation key", "activation_key",
                    ["Mouse1", "Mouse0", "Mouse2", "Mouse4", "Mouse5", "LeftAlt", "LeftShift", "LeftControl", "RightAlt", "RightShift", "RightControl", "Space", "Tab", "E", "Q", "F", "R", "C", "X", "V", "Z", "G", "T", "1", "2", "3", "4", "5", "F1", "F2", "F3", "F4", "None (always)"],
                    {"Mouse1": "Mouse1", "Mouse0": "Mouse0", "Mouse2": "Mouse2", "Mouse4": "Mouse4", "Mouse5": "Mouse5", "LeftAlt": "LeftAlt", "LeftShift": "LeftShift", "LeftControl": "LeftControl", "RightAlt": "RightAlt", "RightShift": "RightShift", "RightControl": "RightControl", "Space": "Space", "Tab": "Tab", "E": "E", "Q": "Q", "F": "F", "R": "R", "C": "C", "X": "X", "V": "V", "Z": "Z", "G": "G", "T": "T", "1": "1", "2": "2", "3": "3", "4": "4", "5": "5", "F1": "F1", "F2": "F2", "F3": "F3", "F4": "F4", "None (always)": "None"})
        self._combo(controls, "Target bone", "target_bone", [BONE_LABELS[k] for k in BONE_KEYS], {BONE_LABELS[k]: k for k in BONE_KEYS})
        self._combo(controls, "Acquisition mode", "acquisition_mode",
                    ["Game target OR nearby", "Game target first", "Nearby only", "Any valid target"],
                    {"Game target OR nearby": "engaged_or_near", "Game target first": "engaged_first", "Nearby only": "near_only", "Any valid target": "any"})
        self._scale(controls, "FOV radius", "fov_radius_deg", 0.5, 20.0, 0.5, "°")
        self._scale(controls, "Activation proximity", "activation_distance_m", 5, 150, 1, " m")
        self._scale(controls, "Maximum range", "max_distance_m", 10, 500, 5, " m")
        self._scale(controls, "Smoothing response", "smoothing_ms", 10, 300, 5, " ms")
        self._scale(controls, "Target lock hold", "lock_min_duration_ms", 0, 500, 10, " ms")
        self._scale(controls, "Maximum turn rate", "max_turn_rate_deg_s", 30, 720, 10, " °/s")
        self._scale(controls, "Motion lead", "prediction_ms", 0, 120, 5, " ms")
        self._scale(controls, "Correction deadzone", "correction_deadzone_deg", 0.0, 0.5, 0.005, "°")
        self._scale(controls, "Mouse calibration", "mouse_counts_per_degree", 0.1, 30.0, 0.1, " counts/°")
        self._scale(controls, "Per-frame output cap", "max_mouse_counts_per_frame", 1, 250, 1, " counts")
        self._vars["require_line_of_sight"] = tk.BooleanVar(value=False)
        self._vars["sticky_target"] = tk.BooleanVar(value=True)
        los_option = ttk.Checkbutton(controls, text="Require line of sight", variable=self._vars["require_line_of_sight"], command=self.refresh)
        los_option.state(["disabled"])
        los_option.pack(anchor="w", pady=(7, 2))
        ttk.Label(controls, text="Live LOS is not yet validated for this game build; this option remains disabled to avoid filtering every target as occluded.", style="Muted.TLabel", wraplength=290, justify="left").pack(anchor="w", pady=(0, 5))
        ttk.Checkbutton(controls, text="Sticky target lock", variable=self._vars["sticky_target"], command=self.refresh).pack(anchor="w", pady=(2, 10))
        btns = ttk.Frame(controls, style="Panel.TFrame")
        btns.pack(fill="x", pady=(6, 0))
        ttk.Button(btns, text="Load sample frame", command=self.load_sample).pack(fill="x", pady=3)
        ttk.Button(btns, text="Save profile", style="Accent.TButton", command=self.save_profile).pack(fill="x", pady=3)
        ttk.Button(btns, text="Export profile…", command=self.export_profile).pack(fill="x", pady=3)
        ttk.Button(btns, text="SAVE + APPLY TO EXTERNAL RUNTIME", style="Accent.TButton", command=self._apply_game_settings).pack(fill="x", pady=3)
        ttk.Label(controls, text="Preview uses a replay frame. Live bones are sampled externally from the attached GameAssembly process through the AIMS driver channel; no Unity plugin is required for this path.", style="Muted.TLabel", wraplength=300, justify="left").pack(anchor="w", pady=(12, 0))

        ttk.Label(preview, text="TARGET ACQUISITION PREVIEW", style="Header.TLabel").pack(anchor="w")
        self.canvas = tk.Canvas(preview, height=430, bg="#0b1118", highlightthickness=1, highlightbackground=self.BORDER)
        self.canvas.pack(fill="both", expand=True, pady=(10, 12))
        info = ttk.Frame(preview, style="Panel2.TFrame", padding=12)
        info.pack(fill="x")
        self.target_var = tk.StringVar(value="No target")
        self.detail_var = tk.StringVar(value="Load a sample frame to evaluate the current settings.")
        ttk.Label(info, textvariable=self.target_var, style="Panel.TLabel", font=("Segoe UI Semibold", 12)).pack(anchor="w")
        ttk.Label(info, textvariable=self.detail_var, style="Panel.TLabel", wraplength=760).pack(anchor="w", pady=(5, 0))
        ttk.Label(info, textvariable=self.game_apply_status, style="Muted.TLabel", wraplength=760).pack(anchor="w", pady=(8, 0))

    def _build_aim_ai_tab(self) -> None:
        ttk.Label(self.ai_tab, text="AIM AI · PER-BONE MOTION PREDICTION", style="Header.TLabel").pack(anchor="w")
        desc = (
            "Aim AI tracks each semantic bone independently after animation. It uses adaptive alpha-beta-gamma estimation, "
            "innovation/timing quality, validated game velocity during warm-up, bounded latency and optional ballistic lead. "
            "It is a deterministic motion predictor, not a trained neural network."
        )
        ttk.Label(self.ai_tab, text=desc, style="Muted.TLabel", wraplength=1050, justify="left").pack(anchor="w", pady=(6, 12))
        panel = ttk.Frame(self.ai_tab, style="Panel.TFrame", padding=18)
        panel.pack(fill="x", anchor="n")
        self._scale(panel, "Prediction horizon", "ai_prediction_horizon_ms", 0, 250, 5, " ms")
        self._scale(panel, "Acceleration contribution", "ai_acceleration_weight", 0, 1.5, 0.05, "x")
        self._scale(panel, "Velocity smoothing", "ai_velocity_smoothing", 0, 0.98, 0.02, "")
        self._scale(panel, "Maximum prediction lead", "ai_max_lead_m", 0, 8, 0.1, " m")
        self._scale(panel, "Read / input latency compensation", "ai_latency_compensation_ms", 0, 150, 1, " ms")
        self._scale(panel, "Maximum prediction horizon", "ai_max_prediction_ms", 50, 600, 5, " ms")
        self._scale(panel, "Projectile speed (0 = hitscan)", "projectile_speed_mps", 0, 3000, 10, " m/s")
        self._scale(panel, "Projectile gravity compensation", "projectile_gravity_mps2", 0, 30, 0.1, " m/s²")
        ttk.Label(panel, text="Aim AI now uses a confidence-weighted alpha-beta-gamma motion track, bounded latency compensation and optional iterative projectile interception. It is a kinematic predictor, not a trained neural network.",
                  style="Muted.TLabel", wraplength=1000, justify="left").pack(anchor="w", pady=(10, 8))
        ttk.Button(panel, text="APPLY AIM AI SETTINGS TO GAME", style="Accent.TButton",
                   command=self._apply_game_settings).pack(anchor="w", pady=(8, 0))
        dump_refs = [
            ("SkeletonModel.GetBoneData", "SkeletonModel.GetBoneData"),
            ("SkeletonModel.GetBonesData", "SkeletonModel.GetBonesData"),
            ("SkeletonModel.GetLocalPositionOrientation", "SkeletonModel.GetLocalPositionOrientation"),
            ("BattleCharacterModel.get_SkeletonModel", "BattleCharacterModel.get_SkeletonModel"),
            ("PlayerSkeletonUpdater.Update", "PlayerSkeletonUpdater.Update"),
        ]
        ref_text = "Current dump RVAs: " + "; ".join(
            f"{label} {self.dump_method_rvas.get(symbol, 'not found')}" for label, symbol in dump_refs
        ) + ". These are method RVAs, not bone-array indices or field offsets."
        ttk.Label(self.ai_tab, text=ref_text, style="Muted.TLabel", wraplength=1050, justify="left").pack(anchor="w", pady=(14, 0))

    def _build_esp_tab(self) -> None:
        ttk.Label(self.esp_tab, text="ESP · LIVE PLAYER OVERLAY", style="Header.TLabel").pack(anchor="w")
        ttk.Label(self.esp_tab, text="The external AIMS sampler reads the validated GameAssembly object graph, projects live camera/bone snapshots, and sends timestamped frames to the transparent overlay for the attached PID.",
                  style="Muted.TLabel", wraplength=1050, justify="left").pack(anchor="w", pady=(6, 12))
        panel = ttk.Frame(self.esp_tab, style="Panel.TFrame", padding=18)
        panel.pack(fill="x", anchor="n")
        defaults = {
            "esp_enabled": True, "show_boxes": True, "show_glow": True,
            "show_skeleton": True, "show_names": True, "show_distance": True,
            "show_health": True, "show_tracers": False, "show_fov": True,
            "show_allies": False, "show_unclassified": True,
        }
        labels = [
            ("esp_enabled", "Enable ESP overlay"), ("show_boxes", "2D player boxes"),
            ("show_glow", "Glow / outline halo"), ("show_skeleton", "Skeleton lines"),
            ("show_names", "Player names"), ("show_distance", "Distance labels"),
            ("show_health", "Health bars (when game supplies health)"),
            ("show_tracers", "Tracer lines"), ("show_fov", "Aim FOV circle"),
            ("show_allies", "Show allies"), ("show_unclassified", "Show unknown-team players (neutral)"),
        ]
        for index, (key, label) in enumerate(labels):
            self._esp_vars[key] = tk.BooleanVar(value=defaults[key])
            ttk.Checkbutton(panel, text=label, variable=self._esp_vars[key]).grid(
                row=index // 2, column=index % 2, sticky="w", padx=12, pady=7)
        self._load_esp_profile()
        ttk.Label(panel, text="FOV display follows the Aim Assist FOV radius. Glow is an overlay outline effect; true material/shader glow requires a game renderer feature.",
                  style="Muted.TLabel", wraplength=1000, justify="left").grid(row=5, column=0, columnspan=2, sticky="w", pady=(10, 6))
        buttons = ttk.Frame(panel, style="Panel.TFrame")
        buttons.grid(row=6, column=0, columnspan=2, sticky="ew", pady=(8, 2))
        ttk.Button(buttons, text="APPLY ESP + AIM SETTINGS", style="Accent.TButton", command=self._apply_game_settings).pack(side="left", padx=(0, 8))
        ttk.Button(buttons, text="LAUNCH EXTERNAL OVERLAY", command=self._launch_esp_overlay).pack(side="left")
        ttk.Label(panel, textvariable=self.game_apply_status, style="Muted.TLabel", wraplength=1000).grid(row=7, column=0, columnspan=2, sticky="w", pady=(10, 0))
        panel.columnconfigure(0, weight=1); panel.columnconfigure(1, weight=1)

    def _build_rig_tab(self) -> None:
        ttk.Label(self.rig_tab, text="SEMANTIC BONE RESOLUTION", style="Header.TLabel").pack(anchor="w")
        text = (
            "AIMS uses semantic bone keys, not RRTool's fixed numeric bone palette. The external sampler resolves SkeletonConfig getter fields from the current GameAssembly method bytes, validates the float[] TypeInfo and bone quaternion/length payload, then reconstructs world-space joints. No Unity C# plugin is required for this path.\n\n"
            "Current live SkeletonConfig outputs: Head1, optional Head2 / head-top, Neck, Spine3 / upper chest, Spine2 / chest, and RootIndex / approximate pelvis only when geometric checks pass. LegsIndex is not treated as pelvis. Shoulder/hand/knee/foot labels remain unavailable until BonesHierarchyData is validated.\n\n"
            "Field displacements are inferred from getter instructions and checked against live objects; they are not copied from RRTool's older build. The sampler refreshes the character roster and skeleton object links as characters spawn or change rigs.\n\n"
            "Acquisition: Engaged OR nearby uses the nearby distance gate unless the game exposes a validated engagement field. Engaged-first only prioritizes confirmed engaged values. Sampling is frame-loop driven at the configured 60 Hz default."
        )
        panel = ttk.Frame(self.rig_tab, style="Panel.TFrame", padding=18)
        panel.pack(fill="x", pady=(10, 14))
        ttk.Label(panel, text=text, style="Panel.TLabel", wraplength=1040, justify="left").pack(anchor="w")
        self.rig_status = tk.StringVar(value="Rig mapping status: demo semantic keys supplied by sample frame.")
        ttk.Label(self.rig_tab, textvariable=self.rig_status, style="Muted.TLabel", wraplength=1050).pack(anchor="w", pady=8)
        cols = ("semantic", "sample status", "purpose")
        tree = ttk.Treeview(self.rig_tab, columns=cols, show="headings", height=12)
        widths = {"semantic": 190, "sample status": 230, "purpose": 580}
        for col in cols:
            tree.heading(col, text=col.upper())
            tree.column(col, width=widths[col], anchor="w")
        optional_bones = {"head_top", "pelvis"}
        for key in BONE_KEYS:
            status = "Optional live index / geometry validation" if key in optional_bones else "Dump-derived live index candidate"
            purpose = "Resolved only when the current character rig exposes a valid SkeletonConfig index"
            tree.insert("", "end", values=(BONE_LABELS[key], status, purpose))
        tree.pack(fill="both", expand=True)

    def _build_dump_tab(self) -> None:
        ttk.Label(self.dump_tab, text="CURRENT AIMS DUMP: RELEVANT SYMBOL LEADS", style="Header.TLabel").pack(anchor="w")
        catalog_hash = self.dump_symbol_catalog.get("rva_file_sha256", "catalog unavailable")
        symbol_count = len(self.dump_method_rvas)
        ttk.Label(self.dump_tab, text=f"Loaded {symbol_count} method RVAs from the supplied current dump catalogue (AllDumpedRVA SHA-256: {catalog_hash[:16]}…). These are method RVAs, not field offsets or live pointers.", style="Muted.TLabel", wraplength=1050).pack(anchor="w", pady=(5, 12))
        cols = ("area", "symbol", "RVA", "use")
        tree = ttk.Treeview(self.dump_tab, columns=cols, show="headings", height=17)
        widths = {"area": 180, "symbol": 420, "RVA": 130, "use": 330}
        for col in cols:
            tree.heading(col, text=col.upper())
            tree.column(col, width=widths[col], anchor="w")
        rows = [
            ("Character rig", "BattleCharacterModel.get_SkeletonModel", "Skeleton model getter lead"),
            ("Character rig", "BattleCharacterModel.get_SkeletonAnimationModel", "Animated skeleton model getter lead"),
            ("Character rig", "BattleCharacterModel.get_HitBoxAccess", "Hitbox access getter lead"),
            ("Character rig", "BattleCharacterModel.get_HitBoxId", "Hitbox identity getter lead"),
            ("Character rig", "PlayerSkeletonUpdater.Update", "Skeleton update method lead"),
            ("Character rig", "SkeletonModel.GetBoneData", "Single bone data method lead"),
            ("Character rig", "SkeletonModel.GetBonesData", "Bone data collection method lead"),
            ("Character rig", "SkeletonModel.GetLength", "Skeleton length method lead"),
            ("Character rig", "SkeletonModel.GetLocalPositionOrientation", "Local transform method lead"),
            ("Character rig", "SkeletonAnimationModel.GetSkeletonWorldOrientation", "Animated world orientation method lead"),
            ("Camera", "BattleCameraModel.get_Position", "Camera position getter lead"),
            ("Camera", "BattleCameraModel.get_Forward", "Camera forward getter lead"),
            ("Camera", "BattleCameraModel.get_Right", "Camera right getter lead"),
            ("Camera", "BattleCameraModel.get_Up", "Camera up getter lead"),
            ("Aim", "AimAssistModel.get_TargetPoint", "Aim target-point getter lead"),
            ("Aim", "BattleAimTargetUpdater.RaycastTarget", "Target raycast method lead"),
            ("Aim", "AimAssistRotationUpdater.Update", "Aim correction update lead"),
            ("Input", "PlayerRotationInputModel.SetRotation", "Current dump's rotation setter RVA"),
        ]
        for area, symbol, purpose in rows:
            rva = self.dump_method_rvas.get(symbol, "NOT FOUND IN CURRENT DUMP")
            tree.insert("", "end", values=(area, symbol, rva, purpose))
        tree.pack(fill="both", expand=True)
        note = (
            "The two supplied text dumps do not contain a complete instance-field layout or a validated bone palette. "
            "RVA and TypeInfo entries cannot be used as if they were member offsets. The runtime adapter therefore uses live Unity Transform references; "
            "no RRTool numeric field offsets or 94-bone indices are copied."
        )
        ttk.Label(self.dump_tab, text=note, style="Muted.TLabel", wraplength=1050, justify="left").pack(anchor="w", pady=(14, 0))

    def _build_runtime_tab(self) -> None:
        ttk.Label(self.runtime_tab, text="PROCESS & MODULE DISCOVERY", style="Header.TLabel").pack(anchor="w")
        toolbar = ttk.Frame(self.runtime_tab, style="Panel.TFrame", padding=10)
        toolbar.pack(fill="x", pady=(10, 10))
        ttk.Button(toolbar, text="Refresh processes", command=self._refresh_runtime_processes).pack(side="left", padx=(0, 8))
        ttk.Button(toolbar, text="Inspect selected modules", command=self._inspect_selected_modules).pack(side="left", padx=8)
        ttk.Button(toolbar, text="Attach read-only", style="Accent.TButton", command=self._bind_selected_process).pack(side="left", padx=8)
        ttk.Button(toolbar, text="Detach", command=self._clear_process_binding).pack(side="left", padx=8)

        split = ttk.Panedwindow(self.runtime_tab, orient="horizontal")
        split.pack(fill="both", expand=True)
        left = ttk.Frame(split, style="Panel.TFrame", padding=10)
        right = ttk.Frame(split, style="Panel.TFrame", padding=10)
        split.add(left, weight=1)
        split.add(right, weight=1)

        ttk.Label(left, text="RUNNING PROCESSES", style="Header.TLabel").pack(anchor="w", pady=(0, 8))
        pcols = ("pid", "name", "architecture")
        self.process_tree = ttk.Treeview(left, columns=pcols, show="headings", height=18)
        for col, width in (("pid", 80), ("name", 210), ("architecture", 110)):
            self.process_tree.heading(col, text=col.upper())
            self.process_tree.column(col, width=width, anchor="w")
        self.process_tree.pack(fill="both", expand=True)
        self.process_tree.bind("<Double-1>", lambda _event: self._inspect_selected_modules())

        ttk.Label(right, text="LOADED HOST MODULES", style="Header.TLabel").pack(anchor="w", pady=(0, 8))
        mcols = ("name", "base", "size")
        self.module_tree = ttk.Treeview(right, columns=mcols, show="headings", height=18)
        for col, width in (("name", 190), ("base", 150), ("size", 100)):
            self.module_tree.heading(col, text=col.upper())
            self.module_tree.column(col, width=width, anchor="w")
        self.module_tree.pack(fill="both", expand=True)
        self.module_tree.bind("<Double-1>", lambda _event: self._fingerprint_selected_module())

        probe = ttk.Frame(self.runtime_tab, style="Panel.TFrame", padding=10)
        probe.pack(fill="x", pady=(10, 0))
        ttk.Label(probe, text="READ-ONLY MODULE RVA PROBE", style="Header.TLabel").pack(anchor="w")
        probe_row = ttk.Frame(probe, style="Panel.TFrame")
        probe_row.pack(fill="x", pady=(7, 0))
        self.rva_var = tk.StringVar(value="0x926CA0")
        self.read_len_var = tk.StringVar(value="16")
        ttk.Label(probe_row, text="RVA").pack(side="left")
        ttk.Entry(probe_row, textvariable=self.rva_var, width=16).pack(side="left", padx=(6, 14))
        ttk.Label(probe_row, text="Bytes (1-256)").pack(side="left")
        ttk.Entry(probe_row, textvariable=self.read_len_var, width=6).pack(side="left", padx=6)
        ttk.Button(probe_row, text="Read selected module RVA", command=self._read_selected_rva).pack(side="left", padx=10)
        self.read_result = tk.StringVar(value="Select a module, attach read-only, then probe a dump RVA.")
        ttk.Label(probe, textvariable=self.read_result, style="Panel.TLabel", wraplength=1030, justify="left").pack(anchor="w", pady=(7, 0))

        self.runtime_status = tk.StringVar(value="No process session bound. Refresh to enumerate Windows processes.")
        self.runtime_details = tk.StringVar(value="Select a process and attach read-only to open a native process handle.")
        status = ttk.Frame(self.runtime_tab, style="Panel2.TFrame", padding=12)
        status.pack(fill="x", pady=(10, 0))
        ttk.Label(status, textvariable=self.runtime_status, style="Panel.TLabel", font=("Segoe UI Semibold", 10)).pack(anchor="w")
        ttk.Label(status, textvariable=self.runtime_details, style="Panel.TLabel", wraplength=1030, justify="left").pack(anchor="w", pady=(5, 0))
        note = (
            "Attachment uses PSAPI EnumProcesses / EnumProcessModulesEx and a verified OpenProcess handle. "
            "The RVA probe performs bounded ReadProcessMemory reads only inside the selected module image; it never writes, injects, "
            "hides, scans arbitrary address ranges, or maps a driver. A normal process read may be denied by Windows or an anti-cheat. "
            "For an Android app inside an emulator, this sees the Windows emulator host, not the Android guest or libil2cpp.so."
        )
        ttk.Label(self.runtime_tab, text=note, style="Muted.TLabel", wraplength=1050, justify="left").pack(anchor="w", pady=(10, 0))


    def _build_driver_tab(self) -> None:
        ttk.Label(self.driver_tab, text="LEGACY PROCESS / HANDLE MONITOR", style="Header.TLabel").pack(anchor="w")
        controls = ttk.Frame(self.driver_tab, style="Panel.TFrame", padding=12)
        controls.pack(fill="x", pady=(10, 10))
        ttk.Button(controls, text="Install driver service…", command=self._driver_install).pack(side="left", padx=(0, 7))
        ttk.Button(controls, text="Start", command=lambda: self._driver_service_command("start")).pack(side="left", padx=7)
        ttk.Button(controls, text="Stop", command=lambda: self._driver_service_command("stop")).pack(side="left", padx=7)
        ttk.Button(controls, text="Service status", command=lambda: self._driver_service_command("status")).pack(side="left", padx=7)
        ttk.Button(controls, text="Remove service", command=lambda: self._driver_service_command("remove")).pack(side="left", padx=7)

        device = ttk.Frame(self.driver_tab, style="Panel.TFrame", padding=12)
        device.pack(fill="x", pady=(0, 10))
        ttk.Button(device, text="Connect device", style="Accent.TButton", command=self._driver_connect).pack(side="left", padx=(0, 8))
        ttk.Button(device, text="Disconnect", command=self._driver_disconnect).pack(side="left", padx=8)
        ttk.Label(device, text="Target PID").pack(side="left", padx=(18, 5))
        self.driver_pid_var = tk.StringVar(value="")
        ttk.Entry(device, textvariable=self.driver_pid_var, width=12).pack(side="left")
        ttk.Button(device, text="Use selected Runtime PID", command=self._driver_use_selected_pid).pack(side="left", padx=8)
        ttk.Button(device, text="Monitor PID", command=self._driver_set_target).pack(side="left", padx=8)
        ttk.Button(device, text="Clear target", command=lambda: self._driver_set_target(clear=True)).pack(side="left", padx=8)
        ttk.Button(device, text="Read events", command=self._driver_read_events).pack(side="right")

        policy = ttk.Frame(self.driver_tab, style="Panel.TFrame", padding=10)
        policy.pack(fill="x", pady=(0, 10))
        ttk.Label(policy, text="HANDLE POLICY").pack(side="left", padx=(0, 8))
        self.driver_policy_var = tk.StringVar(value="Off")
        ttk.Combobox(policy, textvariable=self.driver_policy_var, state="readonly", width=18,
                     values=("Off", "Audit only", "Protect process", "Protect process + threads")).pack(side="left")
        ttk.Button(policy, text="Apply policy", command=self._driver_set_policy).pack(side="left", padx=8)
        ttk.Label(policy, text="Protection strips selected dangerous handle rights; it does not revoke handles opened earlier.",
                  style="Muted.TLabel").pack(side="left", padx=10)

        self.driver_status_var = tk.StringVar(value="Separate legacy component: AimsOrbitMonitor.sys + AIMSOrbitDriverHost.exe. Not required by the AimsOrbitGameRuntime auto-attach path.")
        self.driver_device_var = tk.StringVar(value="Device disconnected.")
        panel = ttk.Frame(self.driver_tab, style="Panel2.TFrame", padding=12)
        panel.pack(fill="x", pady=(0, 10))
        ttk.Label(panel, textvariable=self.driver_status_var, style="Panel.TLabel", font=("Segoe UI Semibold", 10)).pack(anchor="w")
        ttk.Label(panel, textvariable=self.driver_device_var, style="Panel.TLabel", wraplength=1030).pack(anchor="w", pady=(5, 0))

        event_panel = ttk.Frame(self.driver_tab, style="Panel.TFrame", padding=10)
        event_panel.pack(fill="both", expand=True)
        ttk.Label(event_panel, text="KERNEL TELEMETRY / HANDLE ACCESS EVENTS", style="Header.TLabel").pack(anchor="w", pady=(0, 8))
        columns = ("sequence", "event", "pid", "source", "tid", "access", "image_base", "size", "image")
        self.driver_event_tree = ttk.Treeview(event_panel, columns=columns, show="headings", height=14)
        for col, width in (("sequence", 70), ("event", 145), ("pid", 70), ("source", 70),
                           ("tid", 70), ("access", 125), ("image_base", 115),
                           ("size", 85), ("image", 370)):
            self.driver_event_tree.heading(col, text=col.upper())
            self.driver_event_tree.column(col, width=width, anchor="w")
        self.driver_event_tree.pack(fill="both", expand=True)
        note = (
            "The driver records process/thread lifecycle, loaded-image base/size, and process/thread handle requests. "
            "Handle audit is optional; protection mode strips selected VM-write/read, thread-context and termination rights "
            "from new untrusted handles to the selected target. Existing handles are not revoked."
        )
        ttk.Label(self.driver_tab, text=note, style="Muted.TLabel", wraplength=1050, justify="left").pack(anchor="w", pady=(10, 0))

    def _driver_host_path(self) -> Path | None:
        candidates = [
            APP_ROOT / "native" / "build" / "Release" / "AIMSOrbitDriverHost.exe",
            APP_ROOT / "native" / "build" / "AIMSOrbitDriverHost.exe",
            APP_ROOT / "AIMSOrbitDriverHost.exe",
        ]
        return next((p for p in candidates if p.is_file()), None)

    def _driver_service_command(self, command: str, extra: str | None = None) -> None:
        host = self._driver_host_path()
        if host is None:
            self.driver_status_var.set("AIMSOrbitDriverHost.exe not found. Build the native CMake project first.")
            return
        args = [str(host), command]
        if extra:
            args.append(extra)
        try:
            result = subprocess.run(args, cwd=APP_ROOT, capture_output=True, text=True, timeout=35,
                                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            output = (result.stdout or result.stderr or "").strip()
            self.driver_status_var.set(output or f"Driver host command '{command}' exit code {result.returncode}.")
        except (OSError, subprocess.TimeoutExpired) as exc:
            self.driver_status_var.set(f"Driver host error: {exc}")

    def _driver_install(self) -> None:
        sys_path = filedialog.askopenfilename(
            title="Select AIMS ORBIT monitor driver",
            initialdir=str(APP_ROOT / "bin" / "Release"),
            filetypes=[("Windows driver", "*.sys"), ("All files", "*.*")],
        )
        if sys_path:
            self._driver_service_command("install", sys_path)

    def _driver_connect(self) -> None:
        self._driver_disconnect()
        try:
            self.driver_client = KernelMonitorClient()
            status = self.driver_client.query_status()
        except KernelMonitorError as exc:
            self.driver_client = None
            self.driver_device_var.set(str(exc))
            return
        ob_status = "registered" if status.flags & 8 else f"unavailable (0x{status.ob_callback_status & 0xFFFFFFFF:08X})"
        self.driver_device_var.set(
            f"Connected | driver v0x{status.version:08X} | target PID {status.target_pid or 'none'} | "
            f"events {status.pending_events} | dropped {status.dropped_events} | "
            f"process={'on' if status.flags & 1 else 'off'} image={'on' if status.flags & 2 else 'off'} "
            f"thread={'on' if status.flags & 4 else 'off'} object callbacks={ob_status}"
        )

    def _driver_disconnect(self) -> None:
        if self.driver_client:
            self.driver_client.close()
        self.driver_client = None
        if hasattr(self, "driver_device_var"):
            self.driver_device_var.set("Device disconnected.")

    def _driver_use_selected_pid(self) -> None:
        process = self._selected_process()
        if process is None:
            self.driver_device_var.set("Select a process in Runtime Attach first.")
            return
        self.driver_pid_var.set(str(process.pid))

    def _driver_set_target(self, clear: bool = False) -> None:
        if not self.driver_client:
            self.driver_device_var.set("Connect to the driver device first.")
            return
        try:
            pid = 0 if clear else int(self.driver_pid_var.get().strip(), 10)
            selected = next((p for p in self.process_rows.values() if p.pid == pid), None)
            expected_create_time = selected.creation_time if selected is not None else None
            self.driver_client.set_target_pid(pid, expected_create_time)
            state = self.driver_client.query_status()
            self.driver_device_var.set(
                f"Monitoring target PID {state.target_pid or 'none'}; create-time 0x{state.target_create_time:X}; "
                f"{state.pending_events} queued event(s)."
            )
        except (ValueError, KernelMonitorError) as exc:
            self.driver_device_var.set(f"Could not set target: {exc}")

    def _driver_set_policy(self) -> None:
        if not self.driver_client:
            self.driver_device_var.set("Connect to the driver device first.")
            return
        policies = {
            "Off": 0,
            "Audit only": POLICY_AUDIT_PROCESS_HANDLES | POLICY_AUDIT_THREAD_HANDLES,
            "Protect process": (POLICY_AUDIT_PROCESS_HANDLES | POLICY_AUDIT_THREAD_HANDLES |
                                POLICY_PROTECT_PROCESS_HANDLES),
            "Protect process + threads": (POLICY_AUDIT_PROCESS_HANDLES | POLICY_AUDIT_THREAD_HANDLES |
                                          POLICY_PROTECT_PROCESS_HANDLES | POLICY_PROTECT_THREAD_HANDLES),
        }
        try:
            flags = policies[self.driver_policy_var.get()]
            self.driver_client.set_policy(flags)
            state = self.driver_client.query_status()
            self.driver_device_var.set(
                f"Policy applied: {self.driver_policy_var.get()} | flags 0x{state.policy_flags:X} | "
                f"object callback={'ready' if state.flags & 8 else 'unavailable'}"
            )
        except (KeyError, KernelMonitorError, ValueError) as exc:
            self.driver_device_var.set(f"Could not apply handle policy: {exc}")

    def _driver_read_events(self) -> None:
        if not self.driver_client:
            self.driver_device_var.set("Connect to the driver device first.")
            return
        try:
            events = self.driver_client.get_events()
            names = {1: "PROCESS_CREATED", 2: "PROCESS_EXITED", 3: "IMAGE_LOADED",
                     4: "THREAD_CREATED", 5: "THREAD_EXITED", 6: "PROCESS_HANDLE",
                     7: "THREAD_HANDLE", 8: "TARGET_SELECTED", 9: "TARGET_CLEARED"}
            for event in events:
                iid = str(event.sequence)
                if self.driver_event_tree.exists(iid):
                    continue
                access = (f"{event.original_access:08X}->{event.final_desired_access:08X}"
                          if event.object_kind else "")
                if event.flags & 1:
                    access += " [FILTERED]"
                self.driver_event_tree.insert("", "end", iid=iid, values=(
                    event.sequence, names.get(event.event_type, f"EVENT_{event.event_type}"),
                    event.process_id, event.source_process_id, event.thread_id, access,
                    f"0x{event.image_base:X}" if event.image_base else "",
                    event.image_size, event.image_name
                ))
            state = self.driver_client.query_status()
            self.driver_device_var.set(
                f"Connected | target PID {state.target_pid or 'none'} | {state.pending_events} queued | "
                f"dropped {state.dropped_events} | read {len(events)} new event(s)."
            )
        except KernelMonitorError as exc:
            self.driver_device_var.set(str(exc))

    def _selected_process(self) -> ProcessInfo | None:
        selection = self.process_tree.selection()
        return self.process_rows.get(selection[0]) if selection else None

    def _refresh_runtime_processes(self) -> None:
        self.process_tree.delete(*self.process_tree.get_children())
        self.module_tree.delete(*self.module_tree.get_children())
        self.process_rows.clear()
        self.module_rows.clear()
        try:
            rows = enumerate_processes()
        except RuntimeDiscoveryError as exc:
            self.runtime_status.set("Process discovery unavailable")
            self.runtime_details.set(str(exc))
            return
        for index, process in enumerate(rows):
            iid = str(process.pid)
            self.process_rows[iid] = process
            self.process_tree.insert("", "end", iid=iid, values=(process.pid, process.name, process.architecture))
        self.runtime_status.set(f"Discovered {len(rows)} visible process entries.")
        self.runtime_details.set("Select one process and inspect its loaded modules. A PID is not treated as a stable identity by itself.")

    def _inspect_selected_modules(self) -> None:
        process = self._selected_process()
        if process is None:
            self.runtime_status.set("Select a process first")
            return
        self.module_tree.delete(*self.module_tree.get_children())
        self.module_rows.clear()
        try:
            current = next((item for item in enumerate_processes() if item.pid == process.pid), None)
            if current is None or not identity_matches(process, current):
                raise RuntimeDiscoveryError("The selected process exited or its PID was reused. Refresh the process list.")
            if self.runtime_session and self.bound_process and identity_matches(self.bound_process, current):
                modules = self.runtime_session.refresh_modules()
            else:
                modules = enumerate_modules(process.pid)
        except RuntimeDiscoveryError as exc:
            self.runtime_status.set("Module discovery failed")
            self.runtime_details.set(str(exc))
            return
        for index, module in enumerate(modules):
            iid = f"{module.pid}:{index}"
            self.module_rows[iid] = module
            self.module_tree.insert("", "end", iid=iid, values=(module.name, format_address(module.base), f"{module.size:,}"))
        self.runtime_status.set(f"PID {process.pid}: {len(modules)} loaded host modules enumerated.")
        self.runtime_details.set("Double-click a module to fingerprint its on-disk file. Module base + RVA is only meaningful after the exact module/build is validated.")

    def _bind_selected_process(self) -> None:
        process = self._selected_process()
        if process is None:
            self.runtime_status.set("Select a process first")
            return
        self._close_runtime_session()
        try:
            current = next((item for item in enumerate_processes() if item.pid == process.pid), None)
            if current is None or not identity_matches(process, current):
                raise RuntimeDiscoveryError("The process exited or its PID was reused. Refresh and select the current process.")
            session = RuntimeSession(current)
        except RuntimeDiscoveryError as exc:
            self.runtime_status.set("Read-only attachment failed")
            self.runtime_details.set(str(exc))
            self.read_result.set("No process memory handle was retained.")
            return
        self.runtime_session = session
        self.bound_process = session.process
        self.module_tree.delete(*self.module_tree.get_children())
        self.module_rows.clear()
        for index, module in enumerate(session.modules):
            iid = f"{module.pid}:{index}"
            self.module_rows[iid] = module
            self.module_tree.insert("", "end", iid=iid,
                                    values=(module.name, format_address(module.base), f"{module.size:,}"))
        self.runtime_status.set(
            f"READ-ONLY ATTACHED: {session.process.name} | PID {session.process.pid} | {len(session.modules)} modules"
        )
        self.runtime_details.set(
            "A native process handle is open with PROCESS_QUERY_INFORMATION and PROCESS_VM_READ. "
            "Module list came from PSAPI EnumProcessModulesEx. No write or injection rights were requested."
        )
        self.read_result.set("Select a loaded module, enter an RVA from the matching dump, and read a short byte sample.")

    def _close_runtime_session(self) -> None:
        if self.runtime_session:
            self.runtime_session.close()
        self.runtime_session = None
        self.bound_process = None

    def _clear_process_binding(self) -> None:
        self._close_runtime_session()
        self.runtime_status.set("Detached; process handle closed")
        self.runtime_details.set("No target-process handle is currently open.")
        self.read_result.set("Detached. No memory read is possible until a new attachment is established.")

    def _read_selected_rva(self) -> None:
        if not self.runtime_session or not self.runtime_session.attached:
            self.read_result.set("Attach read-only to a process first.")
            return
        selection = self.module_tree.selection()
        module = self.module_rows.get(selection[0]) if selection else None
        if module is None:
            self.read_result.set("Select a loaded module first.")
            return
        try:
            rva = int(self.rva_var.get().strip(), 0)
            length = int(self.read_len_var.get().strip(), 10)
            data = self.runtime_session.read_module_rva(module.name, rva, length)
        except (ValueError, RuntimeDiscoveryError) as exc:
            self.read_result.set(f"Read rejected: {exc}")
            return
        absolute = module.base + rva
        hex_bytes = " ".join(f"{byte:02X}" for byte in data)
        self.read_result.set(
            f"{module.name}+0x{rva:X} ({format_address(absolute)}) | {len(data)} bytes | {hex_bytes}"
        )
        self.runtime_status.set("Read-only memory probe completed")
        self.runtime_details.set(
            "Bytes were read from the selected module's validated image range. This is a raw byte sample, "
            "not proof that the RVA belongs to the expected function or build."
        )

    def _on_close(self) -> None:
        self._closing = True
        self.live_watch_active = False
        self._stop_auto_pipeline()
        if not self._stop_external_features(silent=True):
            # Keep the window and driver/session alive until the worker is done.
            try:
                self.root.after(250, self._on_close)
            except tk.TclError:
                pass
            return
        auto_thread = self.auto_pipeline_thread
        if auto_thread is not None and auto_thread.is_alive():
            auto_thread.join(timeout=0.1)
            if auto_thread.is_alive():
                try:
                    self.root.after(250, self._on_close)
                except tk.TclError:
                    pass
                return
        self._live_unload_driver()
        self._close_runtime_session()
        self._driver_disconnect()
        self.root.destroy()

    def _fingerprint_selected_module(self) -> None:
        selection = self.module_tree.selection()
        module = self.module_rows.get(selection[0]) if selection else None
        if module is None:
            return
        try:
            fp = fingerprint_file(module.path)
        except RuntimeDiscoveryError as exc:
            self.runtime_details.set(str(exc))
            return
        pe = "not a PE image" if fp.pe_timestamp is None else f"PE machine=0x{fp.pe_machine:04X}, timestamp=0x{fp.pe_timestamp:08X}"
        self.runtime_details.set(
            f"{fp.path} | size={fp.size:,} bytes | SHA-256={fp.sha256} | {pe}. "
            "Compare this identity with the exact dump's owning module before resolving any RVA."
        )

    def _combo(self, parent, label, key, labels, label_to_value):
        ttk.Label(parent, text=label, style="Panel.TLabel").pack(anchor="w", pady=(5, 3))
        self._vars[key] = tk.StringVar()
        combo = ttk.Combobox(parent, state="readonly", values=labels, textvariable=self._vars[key])
        combo.pack(fill="x", pady=(0, 7))
        combo._aim_label_to_value = label_to_value
        combo.bind("<<ComboboxSelected>>", lambda _e: self.refresh())

    def _scale(self, parent, label, key, low, high, step, suffix):
        ttk.Label(parent, text=label, style="Panel.TLabel").pack(anchor="w", pady=(5, 2))
        var = tk.DoubleVar()
        self._vars[key] = var
        value_label = ttk.Label(parent, text="", style="Panel.TLabel")
        value_label.pack(anchor="e")
        scale = ttk.Scale(parent, from_=low, to=high, variable=var,
                          command=lambda _v, v=var, lab=value_label, s=suffix, st=step:
                          (self._scale_changed(v, lab, s, st), self.refresh()))
        scale.pack(fill="x", pady=(0, 5))

    @staticmethod
    def _scale_changed(var, label, suffix, step):
        value = round(float(var.get()) / step) * step
        label.configure(text=f"{value:g}{suffix}")

    def _combo_value(self, key):
        var = self._vars[key]
        value = var.get()
        for widget in self.root.winfo_children():
            pass
        return value

    def _read_config(self) -> AimConfig:
        bone_label = self._vars["target_bone"].get()
        bone = next((key for key, label in BONE_LABELS.items() if label == bone_label), "head")
        mode_label = self._vars["acquisition_mode"].get()
        mode = {
            "Game target OR nearby": "engaged_or_near",
            "Game target first": "engaged_first",
            "Nearby only": "near_only",
            "Any valid target": "any",
        }.get(mode_label, "engaged_or_near")
        aim_method = {"Classic": "classic", "Aim AI": "aim_ai"}.get(self._vars["aim_method"].get(), "classic")
        target_priority = {"Balanced": "balanced", "Closest to crosshair": "crosshair",
                           "Nearest": "nearest", "Game-engaged": "engaged"}.get(
                               self._vars["target_priority"].get(), "balanced")
        smoothing_mode = {"Critically damped": "critically_damped", "Exponential": "exponential"}.get(
            self._vars["smoothing_mode"].get(), "critically_damped")
        activation_mode = {"Hold": "hold", "Toggle": "toggle"}.get(self._vars["activation_mode"].get(), "hold")
        activation_key = {"None (always)": "None"}.get(self._vars["activation_key"].get(), self._vars["activation_key"].get() or "Mouse1")
        return AimConfig(
            enabled=bool(self._vars["enabled"].get()),
            aim_method=aim_method,
            activation_mode=activation_mode,
            activation_key=activation_key,
            target_priority=target_priority,
            smoothing_mode=smoothing_mode,
            lock_min_duration_ms=round(float(self._vars["lock_min_duration_ms"].get()) / 10) * 10,
            ai_prediction_horizon_ms=round(float(self._vars["ai_prediction_horizon_ms"].get()) / 5) * 5,
            ai_acceleration_weight=round(float(self._vars["ai_acceleration_weight"].get()) / 0.05) * 0.05,
            ai_velocity_smoothing=round(float(self._vars["ai_velocity_smoothing"].get()) / 0.02) * 0.02,
            ai_max_lead_m=round(float(self._vars["ai_max_lead_m"].get()) / 0.1) * 0.1,
            ai_latency_compensation_ms=round(float(self._vars["ai_latency_compensation_ms"].get())),
            ai_max_prediction_ms=round(float(self._vars["ai_max_prediction_ms"].get()) / 5) * 5,
            projectile_speed_mps=round(float(self._vars["projectile_speed_mps"].get()) / 10) * 10,
            projectile_gravity_mps2=round(float(self._vars["projectile_gravity_mps2"].get()) / 0.1) * 0.1,
            correction_deadzone_deg=round(float(self._vars["correction_deadzone_deg"].get()) / 0.005) * 0.005,
            mouse_counts_per_degree=round(float(self._vars["mouse_counts_per_degree"].get()) / 0.1) * 0.1,
            max_mouse_counts_per_frame=round(float(self._vars["max_mouse_counts_per_frame"].get())),
            target_bone=bone,
            acquisition_mode=mode,
            fov_radius_deg=round(float(self._vars["fov_radius_deg"].get()) * 2) / 2,
            activation_distance_m=round(float(self._vars["activation_distance_m"].get())),
            max_distance_m=round(float(self._vars["max_distance_m"].get()) / 5) * 5,
            smoothing_ms=round(float(self._vars["smoothing_ms"].get()) / 5) * 5,
            max_turn_rate_deg_s=round(float(self._vars["max_turn_rate_deg_s"].get()) / 10) * 10,
            prediction_ms=round(float(self._vars["prediction_ms"].get()) / 5) * 5,
            require_line_of_sight=bool(self._vars["require_line_of_sight"].get()),
            sticky_target=bool(self._vars["sticky_target"].get()),
        )

    def _apply_config(self, cfg: AimConfig) -> None:
        self._vars["enabled"].set(cfg.enabled)
        self._vars["aim_method"].set("Aim AI" if cfg.aim_method == "aim_ai" else "Classic")
        self._vars["target_priority"].set({"balanced": "Balanced", "crosshair": "Closest to crosshair",
                                             "nearest": "Nearest", "engaged": "Game-engaged"}[cfg.target_priority])
        self._vars["smoothing_mode"].set({"critically_damped": "Critically damped",
                                           "exponential": "Exponential"}[cfg.smoothing_mode])
        self._vars["activation_mode"].set("Hold" if cfg.activation_mode == "hold" else "Toggle")
        key_labels = {key: key for key in ("Mouse1", "Mouse0", "Mouse2", "Mouse4", "Mouse5", "LeftAlt", "LeftShift", "LeftControl", "RightAlt", "RightShift", "RightControl", "Space", "Tab", "E", "Q", "F", "R", "C", "X", "V", "Z", "G", "T", "1", "2", "3", "4", "5", "F1", "F2", "F3", "F4")}
        key_labels["None"] = "None (always)"
        self._vars["activation_key"].set(key_labels.get(cfg.activation_key, "Mouse1"))
        self._vars["target_bone"].set(BONE_LABELS[cfg.target_bone])
        self._vars["acquisition_mode"].set({
            "engaged_or_near": "Game target OR nearby",
            "engaged_first": "Game target first",
            "near_only": "Nearby only",
            "any": "Any valid target",
        }[cfg.acquisition_mode])
        for key in ("fov_radius_deg", "activation_distance_m", "max_distance_m", "smoothing_ms", "lock_min_duration_ms", "max_turn_rate_deg_s", "prediction_ms", "ai_prediction_horizon_ms", "ai_acceleration_weight", "ai_velocity_smoothing", "ai_max_lead_m", "ai_latency_compensation_ms", "ai_max_prediction_ms", "projectile_speed_mps", "projectile_gravity_mps2", "correction_deadzone_deg", "mouse_counts_per_degree", "max_mouse_counts_per_frame"):
            self._vars[key].set(getattr(cfg, key))
        self._vars["require_line_of_sight"].set(cfg.require_line_of_sight)
        self._vars["sticky_target"].set(cfg.sticky_target)
        self.refresh()

    def _load_profile(self) -> None:
        if self.profile_path.exists():
            try:
                data = json.loads(self.profile_path.read_text(encoding="utf-8"))
                cfg = config_from_dict(data)
                self._apply_config(cfg)
                return
            except Exception as exc:
                messagebox.showwarning("Profile", f"Could not load profile. Defaults will be used.\n\n{exc}")
        self._apply_config(self.config)

    def load_sample(self) -> None:
        try:
            data = json.loads(self.sample_path.read_text(encoding="utf-8"))
            self.frame = sample_frame_from_json(data, time.monotonic())
            self.mode_label.configure(text="REPLAY PREVIEW", foreground=self.WARN)
            self.rig_status.set(f"Sample frame {self.frame.frame_id}: {len(self.frame.characters)} actors, semantic bone positions included.")
            self.refresh()
        except Exception as exc:
            messagebox.showerror("Sample frame", str(exc))

    def refresh(self) -> None:
        if self.frame is None:
            return
        try:
            cfg = self._read_config()
            # The sample canvas is a geometry preview even when the exported runtime
            # profile is disabled. The runtime itself remains opt-in.
            preview_cfg = cfg if cfg.enabled else replace(cfg, enabled=True)
            now = time.monotonic()
            preview_frame = replace(
                self.frame,
                sample_time=now,
                camera=replace(self.frame.camera, sample_time=now),
                characters=[replace(actor, sample_time=now) for actor in self.frame.characters],
            )
            self.last_result = self.engine.update(preview_frame, preview_cfg, 1.0 / 60.0)
            self._draw_preview(preview_cfg, self.last_result)
            result = self.last_result
            if result.target_id:
                self.target_var.set(f"Selected: {result.target_name}  ·  {BONE_LABELS[result.target_bone]}")
                p = result.projection
                profile_state = "runtime profile enabled" if cfg.enabled else "preview only · runtime profile disabled"
                predictor = (f"  |  motion confidence {result.prediction_confidence:.0%}"
                             if cfg.aim_method == "aim_ai" else "")
                self.detail_var.set(
                    f"{profile_state}  |  Range {result.distance_m:.1f} m  |  angular error {p.angular_error_deg:.2f}°  |  "
                    f"screen ({p.screen_x:.0f}, {p.screen_y:.0f})  |  game-target={result.engaged}  |  "
                    f"correction Δyaw {result.yaw_correction_deg:+.3f}°, Δpitch {result.pitch_correction_deg:+.3f}°  |  "
                    f"{result.candidates_considered} candidate(s){predictor}"
                )
            else:
                self.target_var.set("No target acquired")
                self.detail_var.set(result.reason)
        except Exception as exc:
            self.target_var.set("Configuration error")
            self.detail_var.set(str(exc))

    def _draw_preview(self, cfg: AimConfig, result) -> None:
        canvas = self.canvas
        canvas.delete("all")
        canvas.update_idletasks()
        w = max(100, canvas.winfo_width())
        h = max(100, canvas.winfo_height())
        cx, cy = w * 0.5, h * 0.5
        canvas.create_rectangle(1, 1, w - 1, h - 1, outline=self.BORDER)
        for i in range(1, 6):
            x = i * w / 6
            y = i * h / 6
            canvas.create_line(x, 0, x, h, fill="#17232e")
            canvas.create_line(0, y, w, y, fill="#17232e")
        canvas.create_line(cx - 15, cy, cx + 15, cy, fill="#8ba0b1", width=2)
        canvas.create_line(cx, cy - 15, cx, cy + 15, fill="#8ba0b1", width=2)
        # Display a 40-degree horizontal preview field; map angular offsets to panel pixels.
        px_per_deg = min(w, h) / 42.0
        radius = cfg.fov_radius_deg * px_per_deg
        canvas.create_oval(cx - radius, cy - radius, cx + radius, cy + radius, outline=self.ACCENT, dash=(5, 4), width=2)
        if self.frame:
            for actor in self.frame.characters:
                point = actor.bones.get(cfg.target_bone)
                if not point:
                    continue
                from aims_orbit_next.aim_engine import project_world_point
                pr = project_world_point(self.frame.camera, point)
                if not pr:
                    continue
                x = cx + pr.yaw_deg * px_per_deg
                y = cy - pr.pitch_deg * px_per_deg
                if not (-20 <= x <= w + 20 and -20 <= y <= h + 20):
                    continue
                is_selected = result.target_id == actor.entity_id
                color = self.ACCENT if is_selected else ("#c1a7ff" if actor.is_engaged else "#91a3b5")
                r = 7 if is_selected else 5
                canvas.create_oval(x - r, y - r, x + r, y + r, fill=color, outline="")
                canvas.create_text(x + 10, y - 9, text=actor.display_name or actor.entity_id, fill=color, anchor="w", font=("Segoe UI", 9))
                if is_selected:
                    canvas.create_line(cx, cy, x, y, fill=self.ACCENT, width=2)
                    canvas.create_oval(x - 13, y - 13, x + 13, y + 13, outline=self.ACCENT, width=2)
        canvas.create_text(12, 12, text=f"FOV radius: {cfg.fov_radius_deg:.1f}°", fill=self.MUTED, anchor="nw")
        canvas.create_text(w - 12, 12, text="Synthetic replay · not connected to a live game", fill=self.WARN, anchor="ne")

    def save_profile(self) -> None:
        try:
            cfg = self._read_config()
            cfg.validate()
            self.profile_path.parent.mkdir(parents=True, exist_ok=True)
            self.profile_path.write_text(json.dumps(config_to_dict(cfg), indent=2), encoding="utf-8")
            self._save_esp_profile()
            messagebox.showinfo("Profile saved", f"Saved profile to:\n{self.profile_path}")
        except Exception as exc:
            messagebox.showerror("Profile", str(exc))

    def _esp_payload(self) -> dict:
        return {key: bool(var.get()) for key, var in self._esp_vars.items()}

    def _load_esp_profile(self) -> None:
        target = APP_ROOT / "config" / "esp_profile.json"
        if not target.is_file():
            return
        try:
            payload = json.loads(target.read_text(encoding="utf-8"))
            for key, var in self._esp_vars.items():
                if key in payload:
                    var.set(bool(payload[key]))
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            pass

    def _save_esp_profile(self) -> Path:
        target = APP_ROOT / "config" / "esp_profile.json"
        target.parent.mkdir(parents=True, exist_ok=True)
        try:
            fov_radius = self._read_config().fov_radius_deg
        except Exception:
            fov_radius = 8.0
        payload = {"schema_version": 1, **self._esp_payload(), "fov_radius_deg": fov_radius}
        target.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        return target

    def _apply_game_settings(self) -> None:
        """Persist profiles consumed directly by ExternalFeatureRuntime.

        There is no game-side UDP config receiver in this external-memory path.
        The running runtime watches these files and applies updates without restart.
        """
        try:
            cfg = self._read_config()
            cfg.validate()
            profile = config_to_dict(cfg)
            self.profile_path.parent.mkdir(parents=True, exist_ok=True)
            self.profile_path.write_text(json.dumps(profile, indent=2), encoding="utf-8")
            self._save_esp_profile()
            self._config_sequence += 1
            if self.external_runtime is not None and self.external_runtime.running:
                status = f"Profiles saved; external runtime will reload them automatically (revision {self._config_sequence})."
            else:
                status = f"Profiles saved (revision {self._config_sequence}); start the external runtime after root-chain resolution."
            self.game_apply_status.set(status)
            self.live_feature_status.set(status)
        except Exception as exc:
            self.game_apply_status.set(f"Profile save failed: {exc}")

    def _launch_esp_overlay(self) -> None:
        pid = self.live_session.process.pid if self.live_session is not None else None
        if pid is None:
            selection = self.live_candidate_tree.selection()
            candidate = self.live_candidates.get(selection[0]) if selection else None
            if candidate is not None:
                pid = candidate[0].pid
        if pid is None:
            self.game_apply_status.set("Select or attach a GameAssembly.dll process before launching the overlay.")
            return
        try:
            self._ensure_esp_overlay(pid)
            if self.external_runtime is not None and self.external_runtime.running:
                self.game_apply_status.set(f"External ESP overlay active for PID {pid}; live frames arrive on UDP 38631.")
            else:
                self.game_apply_status.set(f"Overlay opened for PID {pid}; waiting for the external sampler on UDP 38631.")
        except OSError as exc:
            self.game_apply_status.set(f"Overlay launch failed: {exc}")

    def export_profile(self) -> None:
        try:
            cfg = self._read_config()
            cfg.validate()
            path = filedialog.asksaveasfilename(
                title="Export AIMS runtime profile",
                defaultextension=".json",
                initialfile="aim_profile.json",
                filetypes=[("JSON profile", "*.json")],
            )
            if not path:
                return
            Path(path).write_text(json.dumps(config_to_dict(cfg), indent=2), encoding="utf-8")
            messagebox.showinfo("Exported", f"AIMS runtime profile exported to:\n{path}")
        except Exception as exc:
            messagebox.showerror("Export", str(exc))


def main() -> int:
    parser = argparse.ArgumentParser(description="AIMS ORBIT rig and aim-assist configuration studio")
    parser.add_argument("--profile", type=Path, default=APP_ROOT / "config" / "aim_assist_profile.json")
    parser.add_argument("--sample", type=Path, default=APP_ROOT / "data" / "sample_aim_frame.json")
    args = parser.parse_args()
    root = tk.Tk()
    AimAssistStudio(root, args.profile, args.sample)
    root.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
