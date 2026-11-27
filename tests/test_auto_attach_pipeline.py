from __future__ import annotations

import json
import threading
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from aims_orbit_next.live_introspection import (
    discover_gameassembly_processes,
    process_name_matches,
)
from aims_orbit_next.runtime_discovery import ModuleInfo


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from aim_assist_studio import AimAssistStudio, select_driver_observed_candidate  # noqa: E402


class FakeRuntimeSession:
    opened = []

    def __init__(self, process):
        self.process = process
        self.modules = [ModuleInfo(process.pid, "GameAssembly.dll", "C:/Game/GameAssembly.dll", 0x180000000, 0x100000)]
        self.opened.append(process.name)

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False


class AutoAttachPipelineTests(unittest.TestCase):
    def test_process_name_match_is_case_insensitive_and_path_independent(self):
        process = SimpleNamespace(name="RobRun.EXE")
        self.assertTrue(process_name_matches(process, "robrun.exe"))
        self.assertFalse(process_name_matches(process, "other.exe"))
        self.assertTrue(process_name_matches(process, None))

    def test_gameassembly_discovery_filters_to_requested_executable(self):
        robrun = SimpleNamespace(pid=101, name="robrun.exe")
        unrelated = SimpleNamespace(pid=202, name="other.exe")
        FakeRuntimeSession.opened = []
        with patch("aims_orbit_next.runtime_discovery.enumerate_processes", return_value=[unrelated, robrun]), \
             patch("aims_orbit_next.live_introspection.RuntimeSession", FakeRuntimeSession):
            rows = discover_gameassembly_processes(process_name="RobRun.exe")
        self.assertEqual([row[0].pid for row in rows], [101])
        self.assertEqual(FakeRuntimeSession.opened, ["robrun.exe"])

    def test_studio_starts_automatic_pipeline_and_waits_for_robrun(self):
        source = (ROOT / "src" / "aim_assist_studio.py").read_text(encoding="utf-8")
        self.assertIn("self.root.after(350, self._auto_pipeline_start)", source)
        self.assertIn('discover_gameassembly_processes(process_name="robrun.exe")', source)
        self.assertIn("runtime.resolve_root_chain(inspector, session", source)
        self.assertIn("self._start_external_features()", source)
        self.assertIn("_restart_auto_attach_after_runtime_failure", source)
        self.assertIn("self._runtime_reconnect_pending", source)
        self.assertIn("self._esp_overlay_pid == pid", source)

    def test_first_run_profile_enables_external_aim_and_esp(self):
        live = json.loads((ROOT / "config" / "live_features.json").read_text(encoding="utf-8"))
        aim = json.loads((ROOT / "config" / "aim_assist_profile.json").read_text(encoding="utf-8"))
        esp = json.loads((ROOT / "config" / "esp_profile.json").read_text(encoding="utf-8"))
        self.assertTrue(live["aim_assist_enabled"])
        self.assertTrue(live["esp_enabled"])
        self.assertTrue(aim["enabled"])
        self.assertTrue(esp["esp_enabled"])

    def test_runtime_build_scripts_target_game_runtime_not_monitor(self):
        runtime = (ROOT / "build_game_runtime.ps1").read_text(encoding="utf-8")
        self.assertIn("AimsOrbitGameRuntime", runtime)
        for name in ("build_driver.ps1", "build_windows.ps1"):
            source = (ROOT / name).read_text(encoding="utf-8")
            self.assertIn("build_game_runtime.ps1", source)
            self.assertNotIn("AimsOrbitMonitor.vcxproj", source)


    def test_reconnect_retries_without_closing_session_if_worker_is_still_alive(self):
        studio = AimAssistStudio.__new__(AimAssistStudio)
        studio._closing = False
        studio._runtime_reconnect_pending = True
        studio.auto_pipeline_active = True
        studio.auto_pipeline_stop_event = threading.Event()
        studio.root = SimpleNamespace(after=lambda delay, callback: scheduled.append((delay, callback)))
        studio.session_closed = False
        studio.live_session = SimpleNamespace(close=lambda: setattr(studio, "session_closed", True))
        studio.live_runtime_channel = SimpleNamespace(close=lambda: setattr(studio, "channel_closed", True))
        studio._stop_external_features = lambda silent=False: False
        scheduled = []

        studio._restart_auto_attach_after_runtime_failure()

        self.assertFalse(studio.session_closed)
        self.assertFalse(getattr(studio, "channel_closed", False))
        self.assertTrue(studio._runtime_reconnect_pending)
        self.assertEqual(scheduled[0][0], 500)



class _FakeOverlayProcess:
    def __init__(self, running=True):
        self.running = running
        self.terminated = False
        self.killed = False

    def poll(self):
        return None if self.running else 0

    def terminate(self):
        self.terminated = True
        self.running = False

    def wait(self, timeout=None):
        return 0

    def kill(self):
        self.killed = True
        self.running = False


class OverlayProcessLifecycleTests(unittest.TestCase):
    def _studio(self, process, pid):
        studio = AimAssistStudio.__new__(AimAssistStudio)
        studio.esp_overlay_process = process
        studio._esp_overlay_pid = pid
        studio._save_esp_profile = lambda: None
        return studio

    def test_overlay_is_reused_for_same_game_pid(self):
        process = _FakeOverlayProcess()
        studio = self._studio(process, 101)
        with patch("aim_assist_studio.subprocess.Popen") as popen:
            studio._ensure_esp_overlay(101)
        popen.assert_not_called()
        self.assertIs(studio.esp_overlay_process, process)

    def test_overlay_restarts_when_game_pid_changes(self):
        old_process = _FakeOverlayProcess()
        new_process = _FakeOverlayProcess()
        studio = self._studio(old_process, 101)
        with patch("aim_assist_studio.subprocess.Popen", return_value=new_process) as popen:
            studio._ensure_esp_overlay(202)
        self.assertTrue(old_process.terminated)
        self.assertIs(studio.esp_overlay_process, new_process)
        self.assertEqual(studio._esp_overlay_pid, 202)
        self.assertIn("202", popen.call_args.args[0])


class RuntimeReconnectTests(unittest.TestCase):
    class _Value:
        def __init__(self):
            self.value = ""
        def set(self, value):
            self.value = value

    def test_unexpected_failure_schedules_only_one_reconnect(self):
        studio = AimAssistStudio.__new__(AimAssistStudio)
        studio.external_runtime_status = self._Value()
        studio.game_apply_status = self._Value()
        studio.rig_status = self._Value()
        studio._closing = False
        studio._runtime_reconnect_pending = False
        scheduled = []
        studio.root = SimpleNamespace(after=lambda delay, callback: scheduled.append((delay, callback)))

        studio._external_runtime_status("External runtime failed: sample read failed")
        studio._external_runtime_status("External runtime failed: sample read failed")

        self.assertEqual(len(scheduled), 1)
        self.assertEqual(scheduled[0][0], 900)
        self.assertTrue(studio._runtime_reconnect_pending)

    def test_reconnect_closes_old_session_and_channel_before_restarting(self):
        studio = AimAssistStudio.__new__(AimAssistStudio)
        studio._closing = False
        studio._runtime_reconnect_pending = True
        studio.auto_pipeline_active = True
        studio.auto_pipeline_stop_event = threading.Event()
        studio.external_runtime = None
        studio.esp_overlay_process = None
        studio._esp_overlay_pid = None
        studio.live_session = SimpleNamespace(close=lambda: setattr(studio, "session_closed", True))
        studio.live_runtime_channel = SimpleNamespace(close=lambda: setattr(studio, "channel_closed", True))
        studio.live_inspector = object()
        studio.live_root_report = object()
        studio.live_feature_status = self._Value()
        studio.session_closed = False
        studio.channel_closed = False
        starts = []
        studio._stop_external_features = lambda silent=False: True
        studio._auto_pipeline_start = lambda: starts.append(True)

        studio._restart_auto_attach_after_runtime_failure()

        self.assertTrue(studio.session_closed)
        self.assertTrue(studio.channel_closed)
        self.assertIsNone(studio.live_session)
        self.assertIsNone(studio.live_runtime_channel)
        self.assertEqual(starts, [True])


class DriverObservedCandidateTests(unittest.TestCase):
    def test_selects_exact_pid_base_and_size_not_first_enumerated_process(self):
        rows = [
            (SimpleNamespace(pid=101), SimpleNamespace(base=0x10000000, size=0x1000)),
            (SimpleNamespace(pid=202), SimpleNamespace(base=0x50000000, size=0x2000)),
        ]
        status = SimpleNamespace(
            gameassembly_seen=True, process_id=202,
            module_base=0x50000000, module_size=0x2000,
        )
        self.assertIs(select_driver_observed_candidate(rows, status), rows[1])

    def test_rejects_candidate_when_driver_module_tuple_differs(self):
        rows = [(SimpleNamespace(pid=202), SimpleNamespace(base=0x50000000, size=0x2000))]
        status = SimpleNamespace(
            gameassembly_seen=True, process_id=202,
            module_base=0x50001000, module_size=0x2000,
        )
        self.assertIsNone(select_driver_observed_candidate(rows, status))

    def test_waits_until_driver_has_seen_gameassembly(self):
        rows = [(SimpleNamespace(pid=202), SimpleNamespace(base=0x50000000, size=0x2000))]
        status = SimpleNamespace(
            gameassembly_seen=False, process_id=0, module_base=0, module_size=0,
        )
        self.assertIsNone(select_driver_observed_candidate(rows, status))



class LiveDetachLifecycleTests(unittest.TestCase):
    class _Value:
        def __init__(self): self.value = ""
        def set(self, value): self.value = value

    def test_detach_keeps_session_when_sampler_is_still_stopping(self):
        studio = AimAssistStudio.__new__(AimAssistStudio)
        closed = []
        studio.live_feature_status = self._Value()
        studio.live_session = SimpleNamespace(close=lambda: closed.append(True))
        studio.live_inspector = object()
        studio.live_root_report = object()
        studio._stop_external_features = lambda silent=True: False
        self.assertFalse(studio._live_detach())
        self.assertEqual(closed, [])
        self.assertIsNotNone(studio.live_session)

    def test_detach_closes_session_and_returns_true(self):
        studio = AimAssistStudio.__new__(AimAssistStudio)
        closed = []
        studio.live_feature_status = self._Value()
        studio.external_runtime_status = self._Value()
        studio.live_session = SimpleNamespace(close=lambda: closed.append(True))
        studio.live_inspector = object()
        studio.live_root_report = object()
        studio._stop_external_features = lambda silent=True: True
        self.assertTrue(studio._live_detach())
        self.assertEqual(closed, [True])
        self.assertIsNone(studio.live_session)
        self.assertIsNone(studio.live_inspector)
        self.assertIsNone(studio.live_root_report)

    def test_detach_preserves_session_reference_when_close_raises(self):
        studio = AimAssistStudio.__new__(AimAssistStudio)
        studio.live_feature_status = self._Value()
        session = SimpleNamespace(close=lambda: (_ for _ in ()).throw(RuntimeError("close failed")))
        studio.live_session = session
        studio.live_inspector = object()
        studio.live_root_report = object()
        studio._stop_external_features = lambda silent=True: True
        self.assertFalse(studio._live_detach())
        self.assertIs(studio.live_session, session)


if __name__ == "__main__":
    unittest.main()
