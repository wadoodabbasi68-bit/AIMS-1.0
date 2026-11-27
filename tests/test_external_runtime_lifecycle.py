import threading
import unittest
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]


class _FakeThread:
    def __init__(self, alive=True):
        self.alive = alive
        self.joined = []

    def is_alive(self):
        return self.alive

    def join(self, timeout=None):
        self.joined.append(timeout)


class _FakeSocket:
    def __init__(self):
        self.closed = False

    def close(self):
        self.closed = True


class ExternalRuntimeLifecycleTests(unittest.TestCase):
    def setUp(self):
        from aims_orbit_next.external_runtime import ExternalFeatureRuntime
        self.runtime = ExternalFeatureRuntime.__new__(ExternalFeatureRuntime)
        self.runtime.stop_event = threading.Event()
        self.runtime.thread = _FakeThread(alive=True)
        self.runtime.socket = _FakeSocket()

    def test_stopping_worker_remains_running_until_thread_exits(self):
        self.runtime.stop_event.set()
        self.assertTrue(self.runtime.running)

    def test_stop_does_not_close_socket_under_live_worker(self):
        stopped = self.runtime.stop(timeout=0.1)
        self.assertFalse(stopped)
        self.assertTrue(self.runtime.stop_event.is_set())
        self.assertFalse(self.runtime.socket.closed)
        self.assertEqual(self.runtime.thread.joined, [0.1])

    def test_stop_reports_success_after_worker_exits(self):
        self.runtime.thread.alive = False
        self.assertTrue(self.runtime.stop(timeout=0.1))
        # Socket cleanup is owned by _run.finally, not stop().
        self.assertFalse(self.runtime.socket.closed)

    def test_stop_called_from_worker_does_not_join_itself(self):
        class _CurrentThread:
            def is_alive(self): return True
        self.runtime.thread = threading.current_thread()
        self.assertFalse(self.runtime.stop(timeout=0.1))


    def test_shared_channel_close_waits_for_inflight_request_lock(self):
        from aims_orbit_next.shared_runtime_channel import SharedMemoryRuntimeChannel

        class _FakeKernel32:
            def __init__(self):
                self.closed = False

            def CloseHandle(self, handle):
                self.closed = True
                return 1

            def VirtualFree(self, *args):
                return 1

        channel = SharedMemoryRuntimeChannel.__new__(SharedMemoryRuntimeChannel)
        channel._lock = threading.RLock()
        channel._kernel32 = _FakeKernel32()
        channel._device = 123
        channel._registered = False
        channel._buffer = None
        channel._request_event = None
        channel._response_event = None
        started = threading.Event()

        def close_channel():
            started.set()
            channel.close()

        with channel._lock:
            worker = threading.Thread(target=close_channel)
            worker.start()
            self.assertTrue(started.wait(1.0))
            self.assertFalse(channel._kernel32.closed)
        worker.join(timeout=1.0)
        self.assertFalse(worker.is_alive())
        self.assertTrue(channel._kernel32.closed)

    def test_ui_keeps_session_open_when_runtime_shutdown_is_incomplete(self):
        source = (ROOT / "src" / "aim_assist_studio.py").read_text(encoding="utf-8")
        stop = source[source.index("    def _stop_external_features"):source.index("    def _ensure_esp_overlay")]
        self.assertIn("if not stopped:", stop)
        self.assertIn("return False", stop)
        restart = source[source.index("    def _restart_auto_attach_after_runtime_failure"):source.index("    def _stop_external_features")]
        self.assertIn("if not self._stop_external_features(silent=True):", restart)


if __name__ == "__main__":
    unittest.main()
