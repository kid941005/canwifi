"""Offline startup-decision tests for main.py.

All Win32/PyQt/legacy-process operations are replaced by mocks. No mutex,
window, worker thread, process lookup, termination, or sleep is real.
"""

import itertools
import sys
import unittest
from contextlib import ExitStack, contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

_previous_excepthook = sys.excepthook
try:
    import main as main_module
finally:
    # main.py installs a global excepthook at import time; keep the test process clean.
    sys.excepthook = _previous_excepthook

from core.protected_paths import ProtectedPathError


class FakeClock:
    def __init__(self, start=100.0):
        self.now = start
        self.sleeps = []

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


@contextmanager
def startup_env(
    *,
    last_errors,
    legacy=(),
    hotspot_state=False,
    terminated=True,
    activation=True,
    exec_result=0,
    exec_side_effect=None,
):
    """Patch every external effect reachable from main.main() and expose the mocks."""
    with ExitStack() as stack:
        handles = []

        def create_mutex(*_args, **_kwargs):
            handle = Mock(name=f"mutex-{len(handles)}")
            handles.append(handle)
            return handle

        app_cls = stack.enter_context(patch.object(main_module, "QApplication"))
        app = app_cls.return_value
        app.exec.return_value = exec_result
        if exec_side_effect is not None:
            app.exec.side_effect = exec_side_effect
        stack.enter_context(patch.object(main_module, "QIcon"))
        stack.enter_context(patch.object(main_module.os.path, "exists", return_value=False))
        create_mutex_mock = stack.enter_context(
            patch.object(main_module.win32event, "CreateMutex", side_effect=create_mutex)
        )
        get_last_error = stack.enter_context(
            patch.object(main_module.win32api, "GetLastError", side_effect=last_errors)
        )
        close_handle = stack.enter_context(patch.object(main_module.win32api, "CloseHandle"))
        find_legacy = stack.enter_context(
            patch.object(main_module, "find_legacy_instances", return_value=tuple(legacy))
        )
        terminate = stack.enter_context(
            patch.object(main_module, "terminate_legacy_instances", return_value=terminated)
        )
        send_activation = stack.enter_context(
            patch.object(main_module, "send_activation_signal", return_value=activation)
        )
        hotspot_state_mock = stack.enter_context(
            patch.object(main_module, "hotspot_is_active", return_value=hotspot_state)
        )
        message_box = stack.enter_context(patch.object(main_module, "QMessageBox"))
        warning = message_box.warning
        main_window_cls = stack.enter_context(patch.object(main_module, "MainWindow"))
        monitor_cls = stack.enter_context(patch.object(main_module, "ActivationMonitor"))
        clock = FakeClock()
        stack.enter_context(patch.object(main_module, "time", clock))
        yield SimpleNamespace(
            app_cls=app_cls,
            app=app,
            create_mutex=create_mutex_mock,
            get_last_error=get_last_error,
            close_handle=close_handle,
            find_legacy=find_legacy,
            terminate=terminate,
            send_activation=send_activation,
            hotspot_state=hotspot_state_mock,
            warning=warning,
            critical=message_box.critical,
            main_window_cls=main_window_cls,
            window=main_window_cls.return_value,
            monitor_cls=monitor_cls,
            monitor=monitor_cls.return_value,
            clock=clock,
            handles=handles,
        )


class MainStartupTests(unittest.TestCase):
    def test_first_instance_starts_window_and_cleans_up_after_normal_exit(self):
        with startup_env(last_errors=[0], exec_result=23) as env:
            with self.assertRaises(SystemExit) as raised:
                main_module.main()
        self.assertEqual(raised.exception.code, 23)
        env.create_mutex.assert_called_once_with(None, False, main_module.MUTEX_NAME)
        env.app_cls.assert_called_once_with(main_module.sys.argv)
        env.app.setWindowIcon.assert_not_called()
        env.find_legacy.assert_not_called()
        env.send_activation.assert_not_called()
        env.warning.assert_not_called()
        env.main_window_cls.assert_called_once_with()
        env.window.setWindowTitle.assert_called_once_with(main_module.APP_TITLE)
        env.monitor_cls.assert_called_once_with()
        env.monitor.activation_requested.connect.assert_called_once_with(env.window.activate_from_tray)
        env.monitor.start.assert_called_once_with()
        env.window.show.assert_called_once_with()
        env.app.exec.assert_called_once_with()
        env.monitor.stop.assert_called_once_with()
        env.monitor.wait.assert_called_once_with()
        env.close_handle.assert_called_once_with(env.handles[0])

    def test_first_instance_releases_resources_if_the_event_loop_raises(self):
        with startup_env(last_errors=[0], exec_side_effect=RuntimeError("event loop failed")) as env:
            with self.assertRaisesRegex(RuntimeError, "event loop failed"):
                main_module.main()
        env.monitor.start.assert_called_once_with()
        env.monitor.stop.assert_called_once_with()
        env.monitor.wait.assert_called_once_with()
        env.close_handle.assert_called_once_with(env.handles[0])

    def test_duplicate_instance_activates_existing_window_without_touching_hotspot(self):
        with startup_env(
            last_errors=[main_module.winerror.ERROR_ALREADY_EXISTS], legacy=(), activation=True
        ) as env:
            result = main_module.main()
        self.assertEqual(result, 0)
        env.close_handle.assert_called_once_with(env.handles[0])
        env.find_legacy.assert_called_once_with(main_module.sys.executable)
        env.send_activation.assert_called_once_with()
        self.assertEqual(env.clock.sleeps, [0.5])
        env.hotspot_state.assert_not_called()
        env.terminate.assert_not_called()
        env.warning.assert_not_called()
        env.main_window_cls.assert_not_called()
        env.monitor_cls.assert_not_called()
        env.app.exec.assert_not_called()

    def test_duplicate_instance_without_signal_failure_does_not_sleep_or_open_window(self):
        with startup_env(
            last_errors=[main_module.winerror.ERROR_ALREADY_EXISTS], legacy=(), activation=False
        ) as env:
            result = main_module.main()
        self.assertEqual(result, 0)
        env.send_activation.assert_called_once_with()
        self.assertEqual(env.clock.sleeps, [])
        env.close_handle.assert_called_once_with(env.handles[0])
        env.warning.assert_not_called()
        env.main_window_cls.assert_not_called()

    def test_active_legacy_hotspot_warns_and_returns_2_without_terminating_it(self):
        legacy = (object(),)
        with startup_env(
            last_errors=[main_module.winerror.ERROR_ALREADY_EXISTS],
            legacy=legacy,
            hotspot_state=True,
        ) as env:
            result = main_module.main()
        self.assertEqual(result, 2)
        env.hotspot_state.assert_called_once_with()
        env.warning.assert_called_once()
        args, kwargs = env.warning.call_args
        self.assertEqual(kwargs, {})
        self.assertIsNone(args[0])
        self.assertIn("旧版仍在共享热点", args[1])
        self.assertIn("本次没有自动关闭旧版", args[2])
        env.terminate.assert_not_called()
        env.send_activation.assert_not_called()
        env.main_window_cls.assert_not_called()
        env.monitor_cls.assert_not_called()
        env.close_handle.assert_called_once_with(env.handles[0])

    def test_unknown_legacy_hotspot_state_warns_and_returns_3_without_terminating_it(self):
        with startup_env(
            last_errors=[main_module.winerror.ERROR_ALREADY_EXISTS],
            legacy=(object(),),
            hotspot_state=None,
        ) as env:
            result = main_module.main()
        self.assertEqual(result, 3)
        env.warning.assert_called_once()
        args, _kwargs = env.warning.call_args
        self.assertEqual(args[1], f"{main_module.APP_TITLE} · 检测到旧版")
        self.assertIn("暂时无法确认", args[2])
        env.terminate.assert_not_called()
        env.main_window_cls.assert_not_called()
        env.monitor_cls.assert_not_called()
        env.close_handle.assert_called_once_with(env.handles[0])

    def test_failed_termination_of_idle_legacy_warns_and_returns_4(self):
        legacy = (object(),)
        with startup_env(
            last_errors=[main_module.winerror.ERROR_ALREADY_EXISTS],
            legacy=legacy,
            hotspot_state=False,
            terminated=False,
        ) as env:
            result = main_module.main()
        self.assertEqual(result, 4)
        env.terminate.assert_called_once_with(tuple(legacy))
        env.warning.assert_called_once()
        args, _kwargs = env.warning.call_args
        self.assertIn("无法关闭旧版", args[1])
        self.assertIn("无法自动关闭", args[2])
        env.main_window_cls.assert_not_called()
        env.monitor_cls.assert_not_called()
        env.close_handle.assert_called_once_with(env.handles[0])
        self.assertEqual(len(env.handles), 1)
        self.assertEqual(env.clock.sleeps, [])

    def test_legacy_that_never_releases_the_mutex_warns_and_returns_5(self):
        legacy = (object(),)
        with startup_env(
            last_errors=itertools.repeat(main_module.winerror.ERROR_ALREADY_EXISTS),
            legacy=legacy,
            hotspot_state=False,
            terminated=True,
        ) as env:
            result = main_module.main()
        self.assertEqual(result, 5)
        env.terminate.assert_called_once_with(tuple(legacy))
        env.warning.assert_called_once()
        args, _kwargs = env.warning.call_args
        self.assertIn("旧版尚未退出", args[1])
        self.assertGreater(len(env.handles), 1)
        self.assertEqual(env.close_handle.call_args_list, [call(handle) for handle in env.handles])
        self.assertGreater(len(env.clock.sleeps), 0)
        self.assertTrue(all(seconds == 0.15 for seconds in env.clock.sleeps))
        self.assertGreaterEqual(env.clock.now, 108.0)
        env.send_activation.assert_not_called()
        env.main_window_cls.assert_not_called()
        env.monitor_cls.assert_not_called()
        env.app.exec.assert_not_called()

    def test_retry_can_acquire_mutex_after_old_instance_releases_it(self):
        legacy = (object(),)
        with startup_env(
            last_errors=[
                main_module.winerror.ERROR_ALREADY_EXISTS,
                main_module.winerror.ERROR_ALREADY_EXISTS,
                0,
            ],
            legacy=legacy,
            hotspot_state=False,
            terminated=True,
            exec_result=0,
        ) as env:
            with self.assertRaises(SystemExit) as raised:
                main_module.main()
        self.assertEqual(raised.exception.code, 0)
        self.assertEqual(len(env.handles), 3)
        env.terminate.assert_called_once_with(tuple(legacy))
        self.assertEqual(env.clock.sleeps, [0.15])
        self.assertEqual(
            env.close_handle.call_args_list,
            [call(env.handles[0]), call(env.handles[1]), call(env.handles[2])],
        )
        env.warning.assert_not_called()
        env.main_window_cls.assert_called_once_with()
        env.monitor.start.assert_called_once_with()
        env.window.show.assert_called_once_with()
        env.monitor.stop.assert_called_once_with()
        env.monitor.wait.assert_called_once_with()

    def test_frozen_build_in_unprotected_directory_is_blocked_before_mutex_or_window(self):
        with startup_env(last_errors=[0]) as env, \
             patch.object(main_module.sys, "frozen", True, create=True), \
             patch.object(main_module.sys, "executable", r"C:\Users\Public\canwifi.exe"), \
             patch.object(main_module, "ensure_protected_install_directory", side_effect=ProtectedPathError("受保护目录校验失败")) as gate:
            result = main_module.main()
        self.assertEqual(result, 6)
        gate.assert_called_once()
        env.critical.assert_called_once()
        self.assertIn("安装位置不安全", env.critical.call_args.args[1])
        env.create_mutex.assert_not_called()
        env.main_window_cls.assert_not_called()
        env.app.exec.assert_not_called()

    def test_frozen_build_from_protected_install_directory_continues_to_window(self):
        install_dir = r"C:\Program Files\canwifi"
        with startup_env(last_errors=[0], exec_result=0) as env, \
             patch.object(main_module.sys, "frozen", True, create=True), \
             patch.object(main_module.sys, "executable", install_dir + r"\canwifi.exe"), \
             patch.object(main_module, "ensure_protected_install_directory", return_value=Path(install_dir)) as gate:
            with self.assertRaises(SystemExit) as raised:
                main_module.main()
        self.assertEqual(raised.exception.code, 0)
        gate.assert_called_once_with(Path(install_dir))
        env.create_mutex.assert_called_once()
        env.main_window_cls.assert_called_once()
        env.critical.assert_not_called()

    def test_source_checkout_startup_is_not_blocked_by_frozen_install_gate(self):
        with startup_env(last_errors=[0], exec_result=0) as env, \
             patch.object(main_module, "ensure_protected_install_directory") as gate:
            with self.assertRaises(SystemExit):
                main_module.main()
        gate.assert_not_called()
        env.main_window_cls.assert_called_once()


if __name__ == "__main__":
    unittest.main()
