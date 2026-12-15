"""界面状态回归：离屏创建真实窗口，隔离系统任务与热点接口，不发网络请求。"""

import os
import tempfile
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtCore import QSettings
from PyQt6.QtGui import QImage
from PyQt6.QtWidgets import QApplication

from core.autostart import AutostartStatus
from core.hotspot import WifiAdapterInfo
from core.version import APP_TITLE, APP_VERSION
from gui.main_window import MainWindow
from gui.speedtest_dialog import SpeedTestDialog
from gui.styles import MAIN_STYLE, _asset_url


ADAPTERS = [
    WifiAdapterInfo("usb-test-guid", "WLAN 2", "MediaTek USB Wi-Fi", "Disconnected", False),
    WifiAdapterInfo("uplink-test-guid", "WLAN", "Intel Wi-Fi 6", "Up", True),
]


class DummyWorker:
    def __init__(self):
        self.cancelled = 0
        self.deleted = False

    def cancel(self):
        self.cancelled += 1

    def deleteLater(self):
        self.deleted = True


class MainWindowUiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        cls.temp_settings = tempfile.TemporaryDirectory()
        QSettings.setDefaultFormat(QSettings.Format.IniFormat)
        QSettings.setPath(QSettings.Format.IniFormat, QSettings.Scope.UserScope, cls.temp_settings.name)

    @classmethod
    def tearDownClass(cls):
        cls.app.processEvents()
        cls.temp_settings.cleanup()

    def setUp(self):
        self.adapters_patch = patch("gui.main_window.HotspotManager.list_adapters", return_value=list(ADAPTERS))
        self.autostart_patch = patch(
            "gui.main_window.autostart.get_autostart_status",
            return_value=AutostartStatus(False, False, False),
        )
        self.adapters_patch.start()
        self.autostart_patch.start()
        self.addCleanup(self.adapters_patch.stop)
        self.addCleanup(self.autostart_patch.stop)
        QSettings("WiFiHotspot", "Settings").clear()
        self.window = MainWindow()
        self.app.processEvents()
        self.addCleanup(self._close_window)

    def _close_window(self):
        self.window.tray_icon.hide()
        self.window.hide()
        self.window.deleteLater()
        self.app.processEvents()

    def test_release_title_brand_and_controls_are_consistent(self):
        w = self.window
        self.assertEqual(w.windowTitle(), APP_TITLE)
        self.assertIn(APP_VERSION, w.windowTitle())
        self.assertEqual((w.width(), w.height()), (520, 720))
        self.assertEqual(w.adapter_combo.count(), 2)
        self.assertEqual(w.adapter_combo.currentData(), "usb-test-guid")
        self.assertEqual(w.band_combo.currentData(), "5")
        self.assertTrue(w.start_button.isEnabled())
        self.assertTrue(w.speed_test_button.isEnabled())
        self.assertEqual(w.start_button.height(), w.speed_test_button.height())
        self.assertEqual(w.start_button.height(), 46)
        self.assertEqual(w.adapter_combo.height(), 46)
        self.assertEqual(w.band_combo.height(), 46)
        self.assertEqual(w.ssid_input.height(), 46)
        self.assertEqual(w.input_container.height(), 46)
        self.assertEqual(w.hero_title_label.objectName(), "heroTitle")
        self.assertEqual(w.status_label.text(), "未启动")
        self.assertEqual(w.status_label.property("state"), "idle")
        self.assertEqual(w.signal_artwork._tone, "idle")
        self.assertEqual(w.start_button.property("variant"), None)

    def test_idle_hint_describes_selected_adapter_and_blocks_uplink(self):
        w = self.window
        hint = w.adapter_hint_label
        self.assertIn("WLAN 2 — MediaTek USB Wi-Fi", hint.text())
        self.assertIn("发射热点", hint.text())
        self.assertEqual(hint.property("tone"), "muted")
        # 切到正在承担上行的网卡：给出文字警告，主按钮禁用，不触发弹窗或系统调用。
        w.adapter_combo.setCurrentIndex(1)
        self.app.processEvents()
        self.assertIn("不能同时发射热点", hint.text())
        self.assertEqual(hint.property("tone"), "warning")
        self.assertFalse(w.start_button.isEnabled())
        self.assertEqual(w.start_button.text(), "开启热点")

    def test_running_state_shows_textual_status_and_danger_action(self):
        w = self.window
        w.hotspot.is_running = True
        w.hotspot.adapter_id = "usb-test-guid"
        w.hotspot.band = "5"
        w.hotspot.actual_band = "5"
        w.hotspot.driver_mode_changed = True
        w.hotspot.dns_repaired = True
        w._sync_hotspot_ui()
        w._update_controls()
        self.app.processEvents()
        self.assertEqual(w.status_label.text(), "运行中")
        self.assertEqual(w.status_label.property("state"), "running")
        self.assertEqual(w.hero_title_label.text(), "正在共享网络")
        self.assertEqual(w.signal_artwork._tone, "running")
        self.assertEqual(w.start_button.text(), "关闭热点")
        self.assertTrue(w.start_button.isEnabled())
        self.assertEqual(w.start_button.property("variant"), "danger")
        self.assertEqual(w.toggle_action.text(), "关闭热点")
        self.assertFalse(w.ssid_input.isEnabled())
        self.assertFalse(w.adapter_combo.isEnabled())
        self.assertFalse(w.input_container.isEnabled())
        hint = w.adapter_hint_label
        self.assertEqual(hint.property("tone"), "running")
        for text in ("已独立扫描实测确认", "已重载网卡驱动并确认频段", "已重置共享服务并修复 DNS"):
            self.assertIn(text, hint.text())
        # 切回停止/失败态时，必须恢复暖金主操作而不是保留红色关闭样式。
        w.hotspot.is_running = False
        w.hotspot.driver_mode_changed = False
        w.hotspot.dns_repaired = False
        w._sync_hotspot_ui(failed=True)
        w._update_controls()
        self.app.processEvents()
        self.assertEqual(w.status_label.text(), "启动失败")
        self.assertEqual(w.status_label.property("state"), "error")
        self.assertEqual(w.signal_artwork._tone, "error")
        self.assertEqual(w.hero_title_label.text(), "热点未能开启")
        self.assertEqual(w.start_button.text(), "开启热点")
        self.assertEqual(w.start_button.property("variant"), "primary")
        self.assertTrue(w.start_button.isEnabled())
        self.assertTrue(w.ssid_input.isEnabled())

    def test_busy_state_is_visible_without_color_and_autostart_is_textual(self):
        w = self.window
        w.is_processing = True
        w._task_action = "start"
        w._set_status_display("busy", "正在启动", "正在准备热点", "正在设置频段和网卡，完成后即可共享网络。")
        w._update_controls()
        self.assertEqual(w.status_label.property("state"), "busy")
        self.assertEqual(w.hero_title_label.text(), "正在准备热点")
        self.assertEqual(w.signal_artwork._tone, "busy")
        self.assertFalse(w.start_button.isEnabled())
        self.assertFalse(w.adapter_combo.isEnabled())
        self.assertFalse(w.input_container.isEnabled())
        w.is_processing = False
        w._task_action = None
        w._autostart_status = AutostartStatus(True, True, True, "cmd", "--arg")
        w._sync_autostart_widgets()
        self.assertTrue(w.autostart_checkbox.isChecked())
        self.assertIn("已启用", w.autostart_hint_label.text())
        self.assertIn("不会自动开启热点", w.autostart_hint_label.text())

    def test_style_assets_are_resolvable_and_painted_artwork_is_dependency_free(self):
        for asset in ("chevron_down.png", "check.png"):
            path = _asset_url(asset)
            self.assertTrue(os.path.isfile(path), path)
            self.assertFalse(QImage(path).isNull(), path)
        self.assertIn("heroCard", MAIN_STYLE)
        self.assertIn("metricCard", MAIN_STYLE)
        self.assertNotIn("__CHEVRON__", MAIN_STYLE)
        self.assertEqual(self.window.signal_artwork.size().width(), 108)


class SpeedTestVisualStateTests(unittest.TestCase):
    """补充测速状态的非颜色反馈：按钮变体与信号插画色调。"""

    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.dialog = SpeedTestDialog()
        self.worker = DummyWorker()
        self.dialog.worker = self.worker

    def tearDown(self):
        self.dialog.worker = None
        self.dialog.deleteLater()
        self.app.processEvents()

    def test_button_variant_and_artwork_tone_follow_test_lifecycle(self):
        from core.speedtest import SpeedTestResult
        d = self.dialog
        d._reset_display()
        self.assertEqual((d.test_button.property("variant"), d.signal_artwork._tone), ("stop", "busy"))
        d._on_completed(SpeedTestResult(20.0, 100.0, 50.0))
        self.assertEqual((d.test_button.property("variant"), d.signal_artwork._tone), ("primary", "running"))
        d._reset_display()
        d._on_failed("测速失败：测试用错误。")
        self.assertEqual((d.test_button.property("variant"), d.signal_artwork._tone), ("primary", "error"))
        d._reset_display()
        d._on_cancelled()
        self.assertEqual((d.test_button.property("variant"), d.signal_artwork._tone), ("primary", "idle"))


if __name__ == "__main__":
    unittest.main()
