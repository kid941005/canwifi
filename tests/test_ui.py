"""界面状态回归：离屏创建真实窗口，隔离系统任务与热点接口，不发网络请求。"""

import os
import tempfile
import unittest
from unittest.mock import MagicMock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtCore import QSettings, QObject, QRect, pyqtSignal
from PyQt6.QtGui import QImage
from PyQt6.QtWidgets import QApplication, QLabel, QMessageBox, QSystemTrayIcon

from core.autostart import AutostartStatus
from core.hotspot import (
    HighImpactAction, HighImpactRecoveryAuthorization, HighImpactRecoveryRequired,
    WifiAdapterInfo,
)
from core.secure_store import SecretStoreError, is_protected_secret, protect_secret, unprotect_secret
from core.preflight import CheckState, PreflightCheck, PreflightReport
from core.version import APP_TITLE, APP_VERSION
from gui.main_window import HotspotWorker, MainWindow
from gui.speedtest_dialog import SpeedTestDialog
from gui.styles import MAIN_STYLE, _asset_url


READY_PREFLIGHT = PreflightReport((PreflightCheck("启动前自测", CheckState.PASS, "已就绪。"),))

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


class DummyQuitWorker(QObject):
    """记录退出时发起的后台停止请求；由测试显式发出信号模拟线程完成。"""

    succeeded = pyqtSignal()
    failed = pyqtSignal(str)
    finished = pyqtSignal()

    def __init__(self, manager, action):
        super().__init__()
        self.manager = manager
        self.action = action
        self.started = False
        self.deleted = False

    def start(self):
        self.started = True

    def deleteLater(self):
        self.deleted = True


class DummyTaskWorker(QObject):
    """记录启动/停止任务的信号替身；由测试显式发出线程信号。"""

    succeeded = pyqtSignal()
    failed = pyqtSignal(str)
    recovery_required = pyqtSignal(str, str)
    finished = pyqtSignal()

    def __init__(self, manager, action, ssid="", passphrase="", adapter_id=None, band=None,
                 ssid_24=None, custom_mac=None, recovery_authorization=None):
        super().__init__()
        self.manager = manager
        self.action = action
        self.ssid = ssid
        self.passphrase = passphrase
        self.adapter_id = adapter_id
        self.band = band
        self.ssid_24 = ssid_24
        self.custom_mac = custom_mac
        self.recovery_authorization = recovery_authorization
        self.started = False
        self.deleted = False

    def start(self):
        self.started = True

    def deleteLater(self):
        self.deleted = True


class DummyPreflightWorker(QObject):
    """手动发出只读自测结果的线程替身，不启动真实后台线程。"""

    checked = pyqtSignal(object)
    finished = pyqtSignal()

    def __init__(self, adapter_id=None):
        super().__init__()
        self.adapter_id = adapter_id
        self.started = False
        self.deleted = False

    def start(self):
        self.started = True

    def deleteLater(self):
        self.deleted = True

class DummyDnsWorker(QObject):
    """可手动发出 DNS 结果的线程替身；不启动真实后台线程。"""

    checked = pyqtSignal(int, bool)
    finished = pyqtSignal()

    def __init__(self, manager, generation):
        super().__init__()
        self.manager = manager
        self.generation = generation
        self.started = False
        self.cancelled = 0
        self.deleted = False
        self.running = True
        self.waited = []

    def start(self):
        self.started = True

    def cancel(self):
        self.cancelled += 1

    def isRunning(self):
        return self.running

    def wait(self, timeout=0):
        self.waited.append(timeout)
        self.running = False
        return True

    def deleteLater(self):
        self.deleted = True


class MainWindowUiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        cls.temp_settings = tempfile.TemporaryDirectory()
        # 保存进程级 QSettings 配置，避免本模块把其他测试的默认存储也改到临时 ini。
        cls.previous_settings_format = QSettings.defaultFormat()
        QSettings.setDefaultFormat(QSettings.Format.IniFormat)
        QSettings.setPath(QSettings.Format.IniFormat, QSettings.Scope.UserScope, cls.temp_settings.name)

    @classmethod
    def tearDownClass(cls):
        cls.app.processEvents()
        QSettings.setDefaultFormat(cls.previous_settings_format)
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
        # 离屏平台的默认屏幕只有 800 高；普通断言按常见桌面屏幕验证完整展开高度。
        # 小屏/滚动行为由独立用例显式模拟。
        self.geometry_patch = patch.object(MainWindow, "_available_screen_geometry", return_value=QRect(0, 0, 1920, 1040))
        self.geometry_patch.start()
        self.addCleanup(self.geometry_patch.stop)
        QSettings("WiFiHotspot", "Settings").clear()
        self.window = MainWindow()
        self.app.processEvents()
        self.addCleanup(self._close_window)

    def _close_window(self):
        self.window._dns_recheck_timer.stop()
        self.window._invalidate_dns_probe()
        self.window.tray_icon.hide()
        self.window.hide()
        self.window.deleteLater()
        self.app.processEvents()

    def test_release_title_brand_and_controls_are_consistent(self):
        w = self.window
        self.assertEqual(w.windowTitle(), APP_TITLE)
        self.assertIn(APP_VERSION, w.windowTitle())
        self.assertEqual(w.brand_title.text(), "canwifi")
        self.assertTrue(w.windowTitle().startswith("canwifi "))
        self.assertEqual((w.width(), w.height()), (520, 720))
        self.assertEqual(w.adapter_combo.count(), 2)
        self.assertEqual(w.adapter_combo.currentData(), "usb-test-guid")
        self.assertEqual(w.band_combo.currentData(), "auto")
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
        w._dns_check_state = "checking"
        w._sync_hotspot_ui()
        w._update_controls()
        self.app.processEvents()
        self.assertEqual(w.status_label.text(), "运行中")
        self.assertEqual(w.status_label.property("state"), "running")
        self.assertEqual(w.hero_title_label.text(), "热点运行中")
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
        self.assertIn("已确认 Windows 共享配对；客户端连接和上网尚未验证", hint.text())
        self.assertIn("客户端连接和上网尚未验证", w.hero_subtitle_label.text())
        for text in ("已独立扫描实测确认", "已重载网卡驱动并确认频段", "正在后台检查热点 DNS 代理…"):
            self.assertIn(text, hint.text())
        # 后台检查通过只更新提示；失败进入警告态，但热点保持运行、不自动修复。
        w._dns_check_state = "ok"
        w._update_adapter_hint()
        self.assertEqual(hint.property("tone"), "running")
        self.assertIn("DNS 代理检查通过。", hint.text())
        w._dns_check_state = "failed"
        w._sync_hotspot_ui()
        w._update_adapter_hint()
        self.assertEqual(w.status_label.text(), "DNS 异常")
        self.assertEqual(w.status_label.property("state"), "warning")
        self.assertEqual(w.hero_title_label.text(), "热点已开启，DNS 检查未通过")
        self.assertEqual(w.signal_artwork._tone, "warning")
        self.assertEqual(hint.property("tone"), "warning")
        self.assertIn("DNS 代理检查未通过", hint.text())
        self.assertIn("热点已开启，但网关未能返回解析结果", hint.text())
        self.assertIn("热点没有自动关闭", hint.toolTip())
        self.assertEqual(w.start_button.text(), "关闭热点")
        self.assertTrue(w.start_button.isEnabled())
        self.assertEqual(w.start_button.property("variant"), "danger")
        # 切回停止/失败态时，必须恢复暖金主操作而不是保留红色关闭样式。
        w.hotspot.is_running = False
        w.hotspot.driver_mode_changed = False
        w._dns_check_state = "idle"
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

    def test_preferred_band_and_independent_ssid_controls_are_explicit(self):
        w = self.window
        self.assertEqual([w.band_combo.itemData(i) for i in range(w.band_combo.count())], ["auto", "5", "2.4"])
        self.assertIn("5 GHz 优先", w.band_combo.itemText(0))
        self.assertIn("失败回退 2.4 GHz", w.band_combo.itemText(0))
        self.assertIn("不回退", w.band_combo.itemText(1))
        self.assertIn("不会同时发射两个频段", w.band_combo.toolTip())
        self.assertFalse(w.separate_ssid_checkbox.isChecked())
        self.assertTrue(w.ssid_24_section.isHidden())
        self.assertEqual((w.width(), w.height()), (520, 720))
        self.assertEqual(w.ssid_label.text(), "热点名称")
        w.separate_ssid_checkbox.click()
        self.app.processEvents()
        self.assertTrue(w.separate_ssid_checkbox.isChecked())
        self.assertFalse(w.ssid_24_section.isHidden())
        self.assertEqual((w.width(), w.height()), (520, 800))
        self.assertEqual(w.ssid_label.text(), "5 GHz 热点名称")
        self.assertEqual(w.ssid_input.placeholderText(), "输入 5 GHz 热点名称")
        self.assertEqual(w.ssid_24_input.height(), 46)
        self.assertIn("不会同时发射", w.separate_ssid_checkbox.toolTip())
        self.assertIn("separateSsidCheckBox", MAIN_STYLE)

    def test_toggle_passes_separate_2_4ghz_ssid_and_rejects_duplicate_or_blank(self):
        w = self.window
        w.ssid_input.setText("KID")
        w.password_input.setText("testpass8")
        w.separate_ssid_checkbox.setChecked(True)
        w.ssid_24_input.setText("KID-2.4")
        with patch.object(w, "_start_task", MagicMock()) as start:
            w.toggle_hotspot()
            start.assert_called_once_with("start", "KID", "testpass8", "usb-test-guid", "auto", "KID-2.4", None)
            start.reset_mock()
            w.ssid_24_input.setText("KID")
            with patch("gui.main_window.QMessageBox.warning") as warning:
                w.toggle_hotspot()
                warning.assert_called_once()
                self.assertEqual(warning.call_args.args[1], "输入有误")
                start.assert_not_called()
            w.ssid_24_input.setText("   ")
            with patch("gui.main_window.QMessageBox.warning") as warning:
                w.toggle_hotspot()
                warning.assert_called_once()
                start.assert_not_called()
            w.ssid_24_input.setText("KID-2.4")
            w.separate_ssid_checkbox.setChecked(False)
            w.toggle_hotspot()
            start.assert_called_once_with("start", "KID", "testpass8", "usb-test-guid", "auto", None, None)

    def test_separate_ssid_choices_round_trip_through_settings(self):
        w = self.window
        w.separate_ssid_checkbox.click()
        w.ssid_input.setText("KID-5")
        w.ssid_24_input.setText("KID-24")
        w.band_combo.setCurrentIndex(w.band_combo.findData("auto"))
        w.save_settings()
        w.ssid_input.clear()
        w.ssid_24_input.clear()
        w.separate_ssid_checkbox.blockSignals(True)
        w.separate_ssid_checkbox.setChecked(False)
        w.separate_ssid_checkbox.blockSignals(False)
        w.band_combo.blockSignals(True)
        w.band_combo.setCurrentIndex(w.band_combo.findData("2.4"))
        w.band_combo.blockSignals(False)
        w.load_settings()
        self.assertEqual(w.band_combo.currentData(), "auto")
        self.assertTrue(w.separate_ssid_checkbox.isChecked())
        self.assertEqual((w.ssid_input.text(), w.ssid_24_input.text()), ("KID-5", "KID-24"))
        self.assertEqual((w.width(), w.height()), (520, 800))

    def test_auto_fallback_state_is_textual_warning_and_keeps_reason_in_hint(self):
        w = self.window
        w.hotspot.is_running = True
        w.hotspot.adapter_id = "usb-test-guid"
        w.hotspot.band = "auto"
        w.hotspot.effective_band = "2.4"
        w.hotspot.actual_band = "2.4"
        w.hotspot.fallback_from = "5"
        w.hotspot.fallback_reason = "5 GHz 的模拟失败原因"
        w._sync_hotspot_ui()
        w._update_controls()
        self.assertEqual(w.status_label.text(), "已回退")
        self.assertEqual(w.status_label.property("state"), "warning")
        self.assertEqual(w.signal_artwork._tone, "warning")
        self.assertEqual(w.hero_title_label.text(), "已在 2.4 GHz 上运行")
        self.assertIn("已自动回退", w.hero_subtitle_label.text())
        self.assertIn("Windows 共享配对已确认，客户端连接和上网尚未验证", w.hero_subtitle_label.text())
        self.assertEqual(w.start_button.text(), "关闭热点")
        self.assertEqual(w.start_button.property("variant"), "danger")
        hint = w.adapter_hint_label
        self.assertEqual(hint.property("tone"), "warning")
        self.assertIn("5 GHz 启动未成功，已自动回退", hint.text())
        self.assertIn("热点在 WLAN 2 — MediaTek USB Wi-Fi 上运行", hint.text())
        self.assertIn("2.4 GHz，已独立扫描实测确认", hint.text())
        self.assertIn("5 GHz 的模拟失败原因", hint.toolTip())
        self.assertFalse(w.ssid_input.isEnabled())
        self.assertFalse(w.ssid_24_input.isEnabled())
        self.assertFalse(w.separate_ssid_checkbox.isEnabled())
        # 成功留在 5 GHz 时不应误显示回退；频段描述来自实测值。
        w.hotspot.effective_band = "5"
        w.hotspot.actual_band = "5"
        w.hotspot.fallback_from = None
        w.hotspot.fallback_reason = ""
        w._sync_hotspot_ui()
        w._update_controls()
        self.assertEqual(w.status_label.text(), "运行中")
        self.assertEqual(w.hero_title_label.text(), "热点运行中")
        self.assertEqual(w.adapter_hint_label.property("tone"), "running")
        self.assertIn("5 GHz，已独立扫描实测确认", w.adapter_hint_label.text())
        self.assertEqual(w.adapter_hint_label.toolTip(), "")

    def test_unverified_band_is_warning_and_never_claims_confirmed_ghz(self):
        w = self.window
        w.hotspot.is_running = True
        w.hotspot.adapter_id = "usb-test-guid"
        w.hotspot.band = "auto"
        w.hotspot.effective_band = "5"
        w.hotspot.actual_band = None
        w.hotspot.driver_mode_changed = True
        w._dns_check_state = "idle"
        w._sync_hotspot_ui()
        w._update_controls()
        self.assertEqual(w.status_label.text(), "频段未确认")
        self.assertEqual(w.status_label.property("state"), "warning")
        self.assertEqual(w.hero_title_label.text(), "热点已开启，实际频段未确认")
        self.assertEqual(w.signal_artwork._tone, "warning")
        hint = w.adapter_hint_label
        self.assertEqual(hint.property("tone"), "warning")
        self.assertIn("5 GHz（优先），未独立实测确认", hint.text())
        self.assertIn("未能在扫描窗口内发现信标", hint.text())
        self.assertNotIn("已独立扫描实测确认", hint.text())
        self.assertNotIn("已重载网卡驱动并确认频段", hint.text())
        self.assertIn("不等于确认错频", hint.toolTip())
        self.assertEqual(w.start_button.text(), "关闭热点")
        self.assertEqual(w.start_button.property("variant"), "danger")

        # 回退后也不能把“请求了 2.4 GHz”写成已经扫描确认。
        w.hotspot.effective_band = "2.4"
        w.hotspot.fallback_from = "5"
        w.hotspot.fallback_reason = "5 GHz 的模拟失败原因"
        w._sync_hotspot_ui()
        self.assertEqual(w.status_label.text(), "已回退 · 频段未确认")
        self.assertEqual(w.hero_title_label.text(), "已请求回退到 2.4 GHz")
        w._update_adapter_hint()
        self.assertIn("已回退到 2.4 GHz，未独立实测确认", w.adapter_hint_label.text())
        self.assertEqual(w.adapter_hint_label.property("tone"), "warning")

        # 固定频段同样不能因 WinRT 接受了配置就声称已实测确认。
        w.hotspot.band = "5"
        w.hotspot.effective_band = "5"
        w.hotspot.fallback_from = None
        w.hotspot.fallback_reason = ""
        w._sync_hotspot_ui()
        self.assertEqual(w.status_label.text(), "频段未确认")
        self.assertEqual(w.hero_title_label.text(), "热点已开启，实际频段未确认")
        w._update_adapter_hint()
        self.assertIn("5 GHz，未独立实测确认", w.adapter_hint_label.text())

    def test_unverified_band_success_message_does_not_claim_measured_frequency(self):
        w = self.window
        w.hotspot.is_running = True
        w.hotspot.adapter_id = "usb-test-guid"
        w.hotspot.band = "auto"
        w.hotspot.effective_band = "5"
        w.hotspot.actual_band = None
        w._task_action = "start"
        with patch.object(w, "_start_dns_probe") as start_dns, \
             patch.object(w.tray_icon, "showMessage") as toast:
            w._on_task_succeeded()
        message = toast.call_args.args[1]
        self.assertIn("热点已在 WLAN 2 — MediaTek USB Wi-Fi 上开启", message)
        self.assertIn("未能在扫描窗口内发现该热点信标，实际频段未独立确认", message)
        self.assertIn("已确认热点接口绑定与 Windows 共享配对；客户端连接和上网尚未验证", message)
        self.assertNotIn("已独立扫描实测确认", message)
        start_dns.assert_called_once_with()

    def test_auto_start_explanation_and_separate_controls_disable_while_busy(self):
        w = self.window
        w.separate_ssid_checkbox.setChecked(True)
        w.is_processing = True
        w._task_action = "start"
        w.start_button.setText("正在启动热点…")
        w._set_status_display("busy", "正在启动", "正在准备热点", "正在启动自动策略。")
        w._update_controls()
        w._update_adapter_hint()
        self.assertFalse(w.start_button.isEnabled())
        self.assertFalse(w.separate_ssid_checkbox.isEnabled())
        self.assertFalse(w.ssid_24_input.isEnabled())
        self.assertFalse(w.band_combo.isEnabled())
        self.assertEqual(w.adapter_hint_label.property("tone"), "warning")
        self.assertIn("优先尝试 5 GHz", w.adapter_hint_label.text())
        self.assertIn("回退到 2.4 GHz", w.adapter_hint_label.text())


    def test_custom_mac_controls_start_collapsed_and_expand_explicitly(self):
        w = self.window
        self.assertFalse(w.custom_mac_checkbox.isChecked())
        self.assertTrue(w.mac_section.isHidden())
        self.assertFalse(w.mac_input.isEnabled())
        self.assertEqual((w.width(), w.height()), (520, 720))
        self.assertIn("热点 BSSID", w.mac_hint_label.text())
        self.assertIn("不改上行网卡", w.mac_hint_label.text())
        self.assertIn("另一地址", w.mac_hint_label.text())
        self.assertIn("独立实测为准", w.mac_hint_label.text())
        self.assertNotIn("+2 或 +3", w.mac_hint_label.text())
        self.assertIn("新报告的派生地址", w.custom_mac_checkbox.toolTip())
        self.assertIn("还原", w.mac_hint_label.text())
        w.custom_mac_checkbox.click()
        self.app.processEvents()
        self.assertTrue(w.custom_mac_checkbox.isChecked())
        self.assertFalse(w.mac_section.isHidden())
        self.assertTrue(w.mac_input.isEnabled())
        self.assertEqual((w.width(), w.height()), (520, 824))
        self.assertIn("例如", w.mac_input.placeholderText())
        w.ssid_input.setText("KID")
        w.ssid_24_input.setText("KID-2.4")
        w.separate_ssid_checkbox.click()
        self.app.processEvents()
        self.assertEqual((w.width(), w.height()), (520, 904))
        self.assertIn("#customMacCheckBox", MAIN_STYLE)
        self.assertIn("#hotspotMacInput", MAIN_STYLE)
        self.assertIn("#macHint", MAIN_STYLE)

    def test_toggle_passes_normalized_custom_mac_and_rejects_invalid_input(self):
        w = self.window
        w.ssid_input.setText("KID")
        w.password_input.setText("testpass8")
        w.custom_mac_checkbox.click()
        w.mac_input.setText("02-1a-2b-3c-4d-5e")
        with patch.object(w, "_start_task", MagicMock()) as start:
            w.toggle_hotspot()
            start.assert_called_once_with(
                "start", "KID", "testpass8", "usb-test-guid", "auto", None, "02:1A:2B:3C:4D:5E"
            )
            self.assertEqual(w.mac_input.text(), "02:1A:2B:3C:4D:5E")
            start.reset_mock()
            w.mac_input.setText("01:1A:2B:3C:4D:5E")
            with patch("gui.main_window.QMessageBox.warning") as warning:
                w.toggle_hotspot()
                warning.assert_called_once()
                self.assertEqual(warning.call_args.args[1], "输入有误")
                self.assertIn("单播", warning.call_args.args[2])
                start.assert_not_called()
            w.mac_input.setText("not-a-mac")
            with patch("gui.main_window.QMessageBox.warning") as warning:
                w.toggle_hotspot()
                warning.assert_called_once()
                start.assert_not_called()
            w.mac_input.setText("02:1A:2B:3C:4D:5E")
            w.custom_mac_checkbox.setChecked(False)
            w.toggle_hotspot()
            start.assert_called_once_with(
                "start", "KID", "testpass8", "usb-test-guid", "auto", None, None
            )
        # 后端若没有默认前置 patch，校验失败不会调用任何热点操作；此用例不启动线程。

    def test_custom_mac_preferences_round_trip_including_height(self):
        w = self.window
        w.ssid_input.setText("KID")
        w.password_input.setText("testpass8")
        w.ssid_24_input.setText("KID-2.4")
        w.custom_mac_checkbox.click()
        w.mac_input.setText("02-1a-2b-3c-4d-5e")
        with patch.object(w, "_start_task", MagicMock()):
            w.toggle_hotspot()
        self.app.processEvents()
        w.save_settings()
        self.assertEqual(w.settings.value("hotspot_custom_mac_enabled", False, type=bool), True)
        self.assertEqual(w.settings.value("hotspot_custom_mac", ""), "02:1A:2B:3C:4D:5E")
        w.custom_mac_checkbox.blockSignals(True)
        w.custom_mac_checkbox.setChecked(False)
        w.custom_mac_checkbox.blockSignals(False)
        w.mac_input.clear()
        w._apply_mac_mode(False)
        self.assertTrue(w.mac_section.isHidden())
        w.load_settings()
        self.assertTrue(w.custom_mac_checkbox.isChecked())
        self.assertEqual(w.mac_input.text(), "02:1A:2B:3C:4D:5E")
        self.assertFalse(w.mac_section.isHidden())
        self.assertEqual((w.width(), w.height()), (520, 824))
        w.separate_ssid_checkbox.setChecked(True)
        self.assertEqual((w.width(), w.height()), (520, 904))

    def test_running_custom_mac_shows_verified_bssid_for_normal_and_fallback(self):
        w = self.window
        w.custom_mac_checkbox.click()
        w.hotspot.is_running = True
        w.hotspot.adapter_id = "usb-test-guid"
        w.hotspot.band = "auto"
        w.hotspot.effective_band = "5"
        w.hotspot.actual_band = "5"
        w.hotspot.custom_mac = "02:1A:2B:3C:4D:5E"
        w.hotspot.actual_bssid = "02:1A:2B:3C:4D:60"
        w._sync_hotspot_ui()
        w._update_controls()
        self.assertEqual(w.status_label.text(), "运行中")
        hint = w.adapter_hint_label.text()
        self.assertIn("实测 BSSID：02:1A:2B:3C:4D:60", hint)
        self.assertIn("实测 BSSID：02:1A:2B:3C:4D:60", w.hero_subtitle_label.text())
        self.assertEqual(w.adapter_hint_label.property("tone"), "running")
        self.assertFalse(w.custom_mac_checkbox.isEnabled())
        self.assertFalse(w.mac_input.isEnabled())
        self.assertEqual(w.start_button.text(), "关闭热点")
        # 运行中直接触发勾选变更也不允许展开/编辑，避免修改正在共享的网卡。
        w.custom_mac_checkbox.setChecked(False)
        self.assertTrue(w.custom_mac_checkbox.isChecked())
        self.assertFalse(w.mac_section.isHidden())
        # 明确的未实测状态不得声称已经验证了实际 BSSID。
        w.hotspot.actual_bssid = None
        w._sync_hotspot_ui()
        w._update_controls()
        self.assertIn("已请求自定义 MAC：02:1A:2B:3C:4D:5E；实际 BSSID 未独立实测。", w.adapter_hint_label.text())
        self.assertNotIn("实测 BSSID", w.hero_subtitle_label.text())
        # 自动回退成功后仍显示实测 BSSID；色调/药丸保持已回退，不假冒 5 GHz。
        w.hotspot.effective_band = "2.4"
        w.hotspot.actual_band = "2.4"
        w.hotspot.fallback_from = "5"
        w.hotspot.fallback_reason = "模拟 5 GHz 失败"
        w.hotspot.actual_bssid = "02:1A:2B:3C:4D:61"
        w._sync_hotspot_ui()
        w._update_controls()
        self.assertEqual(w.status_label.text(), "已回退")
        self.assertEqual(w.adapter_hint_label.property("tone"), "warning")
        self.assertIn("实测 BSSID：02:1A:2B:3C:4D:61", w.adapter_hint_label.text())
        self.assertIn("实测 BSSID：02:1A:2B:3C:4D:61", w.hero_subtitle_label.text())

    def test_stop_failure_keeps_running_state_and_offers_retry_to_restore_mac(self):
        w = self.window
        w.custom_mac_checkbox.click()
        w.hotspot.is_running = True
        w.hotspot.adapter_id = "usb-test-guid"
        w.hotspot.band = "5"
        w.hotspot.actual_band = "5"
        w.hotspot.custom_mac = "02:1A:2B:3C:4D:5E"
        w.hotspot.actual_bssid = "02:1A:2B:3C:4D:60"
        w.hotspot._mac_backup = object()
        w._task_action = "stop"
        with patch("gui.main_window.QMessageBox.warning") as warning:
            w._on_task_failed("恢复网卡驱动参数失败")
            warning.assert_called_once()
        self.assertFalse(w._task_succeeded)
        self.assertTrue(w._close_retry_needed)
        w._update_controls()
        self.assertEqual(w.start_button.text(), "重试关闭热点")
        self.assertEqual(w.start_button.property("variant"), "danger")
        self.assertEqual(w.status_label.text(), "关闭未完成")
        self.assertEqual(w.status_label.property("state"), "error")
        self.assertEqual(w.hero_title_label.text(), "热点尚未完全关闭")
        self.assertEqual(w.adapter_hint_label.property("tone"), "error")
        self.assertIn("重试关闭热点", w.adapter_hint_label.text())
        self.assertIn("还原", w.adapter_hint_label.text())
        self.assertFalse(w.custom_mac_checkbox.isEnabled())
        self.assertFalse(w.mac_input.isEnabled())
        self.assertEqual(w.toggle_action.text(), "重试关闭热点")
        # 再次点按钮会进入真正的 stop 任务，并重新检测 _mac_backup。
        with patch.object(w, "_start_task", MagicMock()) as start:
            w.toggle_hotspot()
            start.assert_called_once_with("stop")
        # 后端清理成功后的托盘消息不把“请求过修改”误写成“已经还原”。

    def test_success_messages_include_actual_bssid_and_restore_only_on_stop(self):
        w = self.window
        w.hotspot.is_running = True
        w.hotspot.adapter_id = "usb-test-guid"
        w.hotspot.band = "5"
        w.hotspot.actual_band = "5"
        w.hotspot.custom_mac = "02:1A:2B:3C:4D:5E"
        w.hotspot.actual_bssid = "02:1A:2B:3C:4D:60"
        w._task_action = "start"
        with patch.object(w, "_start_dns_probe") as start_dns, \
             patch.object(w.tray_icon, "showMessage") as toast:
            w._on_task_succeeded()
        self.assertIn("实测热点 BSSID：02:1A:2B:3C:4D:60", toast.call_args.args[1])
        start_dns.assert_called_once_with()
        w.hotspot.is_running = False
        w._task_action = "stop"
        w._stopping_custom_mac = True
        with patch.object(w, "_start_dns_probe") as start_dns, \
             patch.object(w.tray_icon, "showMessage") as toast:
            w._on_task_succeeded()
        self.assertIn("热点网卡 MAC 设置已还原", toast.call_args.args[1])
        start_dns.assert_not_called()
        self.assertFalse(w._close_retry_needed)

    def test_stop_success_after_timeout_explains_native_confirmation(self):
        w = self.window
        w.hotspot.is_running = False
        w.hotspot.stop_used_fallback = True
        w._task_action = "stop"
        w._stopping_custom_mac = True
        with patch.object(w.tray_icon, "showMessage") as toast:
            w._on_task_succeeded()
        message = toast.call_args.args[1]
        self.assertIn("热点网卡 MAC 设置已还原", message)
        self.assertIn("Windows 停止接口报告错误或超时，但已确认热点不再运行", message)
        self.assertEqual(toast.call_args.args[2], QSystemTrayIcon.MessageIcon.Information)


    def test_small_screen_caps_height_to_available_area_and_scrolls(self):
        w = self.window
        small_screen = QRect(0, 0, 1024, 600)
        with patch.object(w, "_available_screen_geometry", return_value=small_screen):
            w.separate_ssid_checkbox.setChecked(True)
            self.assertEqual((w.width(), w.height()), (520, 552))
            w.custom_mac_checkbox.setChecked(True)
            # 即使同时展开高级项，也不突破可用高度；完整内容通过纵向滚动访问。
            self.assertEqual((w.width(), w.height()), (520, 552))
            self.assertEqual(w.scroll_area.frameShape(), w.scroll_area.frameShape().NoFrame)
            w.show()
            self.app.processEvents()
            self.assertGreater(w.scroll_area.verticalScrollBar().maximum(), 0)
            w.scroll_area.ensureWidgetVisible(w.start_button)
            self.app.processEvents()
            self.assertGreater(w.scroll_area.verticalScrollBar().value(), 0)
            # 从托盘恢复时以鼠标所在屏幕的可用工作区居中，不把底部藏到任务栏下面。
            w.hide()
            w.activate_from_tray()
            self.app.processEvents()
            self.assertGreaterEqual(w.y(), 0)
            self.assertLessEqual(w.y() + w.height(), small_screen.bottom() + 1)
            w.hide()
            w._apply_window_height()
            w.custom_mac_checkbox.setChecked(False)
            w.separate_ssid_checkbox.setChecked(False)
            self.assertEqual(w.height(), 552)

    def test_ssid_validation_counts_utf8_bytes_not_only_characters(self):
        from gui import main_window as mw
        w = self.window
        self.assertFalse(mw._ssid_exceeds_utf8_limit("a" * 32))
        self.assertTrue(mw._ssid_exceeds_utf8_limit("a" * 33))
        self.assertFalse(mw._ssid_exceeds_utf8_limit("汉" * 10))  # 30 字节
        self.assertTrue(mw._ssid_exceeds_utf8_limit("汉" * 11))  # 33 字节
        w.ssid_input.setText("汉" * 11)
        w.password_input.setText("TestPass123")
        with patch.object(w, "_start_task") as start, patch("gui.main_window.QMessageBox.warning") as warning:
            w.toggle_hotspot()
            start.assert_not_called()
            self.assertIn("UTF-8", warning.call_args.args[2])
        w.ssid_input.setText("汉" * 10)
        with patch.object(w, "_start_task") as start:
            w.toggle_hotspot()
            start.assert_called_once()
        w.separate_ssid_checkbox.setChecked(True)
        w.ssid_input.setText("Main")
        w.ssid_24_input.setText("汉" * 11)
        with patch.object(w, "_start_task") as start, patch("gui.main_window.QMessageBox.warning") as warning:
            w.toggle_hotspot()
            start.assert_not_called()
            self.assertIn("2.4 GHz", warning.call_args.args[2])
        w.ssid_24_input.setText("汉" * 10)
        with patch.object(w, "_start_task") as start:
            w.toggle_hotspot()
            start.assert_called_once()
            self.assertEqual(start.call_args.args[5], "汉" * 10)

    def test_start_failure_that_leaves_cleanup_offers_retry_close_action(self):
        w = self.window
        w.hotspot.is_running = True
        w.hotspot.adapter_id = "usb-test-guid"
        w.hotspot.band = "auto"
        w._task_action = "start"
        with patch("gui.main_window.QMessageBox.warning"):
            w._on_task_failed("5 GHz 启动失败，清理失败，热点可能仍在运行")
        self.assertTrue(w._close_retry_needed)
        w._update_controls()
        self.assertEqual(w.start_button.text(), "重试关闭热点")
        self.assertEqual(w.status_label.text(), "关闭未完成")
        self.assertFalse(w.ssid_input.isEnabled())
        self.assertIn("重试关闭热点", w.adapter_hint_label.text())
        with patch.object(w, "_start_task", MagicMock()) as start:
            w.toggle_hotspot()
            start.assert_called_once_with("stop")

    def test_finished_worker_is_deleted_and_hidden_edits_are_saved(self):
        w = self.window
        dummy = DummyWorker()
        w._worker = dummy
        w._task_action = "start"
        w._task_succeeded = True
        w.is_processing = True
        w._on_task_finished()
        self.assertTrue(dummy.deleted)
        self.assertIsNone(w._worker)
        self.assertFalse(w.is_processing)
        # 关闭窗口只是隐藏到托盘，但编辑仍应持久化，不必等到成功开启热点。
        w.ssid_input.setText("Edited on tray")
        w.password_input.setText("TestPass123")
        w.separate_ssid_checkbox.setChecked(True)
        w.ssid_24_input.setText("Edited 2.4")
        w.custom_mac_checkbox.setChecked(True)
        w.mac_input.setText("02:1A:2B:3C:4D:5E")
        w.close()
        self.app.processEvents()
        self.assertFalse(w.isVisible())
        saved = QSettings("WiFiHotspot", "Settings")
        self.assertEqual(saved.value("ssid"), "Edited on tray")
        self.assertEqual(saved.value("ssid_24"), "Edited 2.4")
        stored = saved.value("password")
        self.assertTrue(is_protected_secret(stored))
        self.assertNotIn("TestPass123", stored)
        self.assertEqual(unprotect_secret(stored), "TestPass123")
        self.assertEqual(saved.value("hotspot_separate_ssids"), "true")
        self.assertEqual(saved.value("hotspot_custom_mac_enabled"), "true")
        self.assertEqual(saved.value("hotspot_custom_mac"), "02:1A:2B:3C:4D:5E")

    def test_empty_adapter_enumeration_keeps_saved_adapter_selection(self):
        w = self.window
        settings = QSettings("WiFiHotspot", "Settings")
        settings.setValue("hotspot_adapter_id", "remember-me")
        w.adapter_combo.blockSignals(True)
        w.adapter_combo.clear()
        w.adapter_combo.blockSignals(False)
        with patch.object(w.hotspot, "list_adapters", return_value=[]):
            self.assertTrue(w.refresh_adapters(silent=True))
        self.assertEqual(settings.value("hotspot_adapter_id"), "remember-me")

    def test_driver_reload_and_tray_action_follow_verifiable_state(self):
        w = self.window
        w.hotspot.is_running = True
        w.hotspot.adapter_id = "usb-test-guid"
        w.hotspot.band = "5"
        w.hotspot.driver_mode_changed = True
        w.hotspot.actual_band = None
        w._update_adapter_hint()
        self.assertNotIn("已重载网卡驱动并确认频段", w.adapter_hint_label.text())
        w.hotspot.actual_band = "5"
        w._update_adapter_hint()
        self.assertIn("已重载网卡驱动并确认频段", w.adapter_hint_label.text())
        w.hotspot.is_running = False
        w.hotspot.actual_band = None
        w.adapter_combo.setCurrentIndex(1)  # 当前上行网卡不能发射
        w._update_controls()
        self.assertFalse(w.start_button.isEnabled())
        self.assertFalse(w.toggle_action.isEnabled())
        w.adapter_combo.setCurrentIndex(0)
        w._update_controls()
        self.assertTrue(w.start_button.isEnabled())
        self.assertTrue(w.toggle_action.isEnabled())

    def test_password_visibility_button_reports_state_and_resets_when_hidden(self):
        w = self.window
        from PyQt6.QtWidgets import QLineEdit
        w.password_input.setText("TestPass123")
        w.toggle_password_visibility()
        self.assertEqual(w.password_input.echoMode(), QLineEdit.EchoMode.Normal)
        self.assertTrue(w.toggle_password_btn.isChecked())
        self.assertEqual(w.toggle_password_btn.toolTip(), "隐藏密码")
        self.assertEqual(w.toggle_password_btn.accessibleName(), "隐藏密码")
        w.password_input.clearFocus()
        w.update_password_visibility_button()
        self.assertEqual(w.password_input.echoMode(), QLineEdit.EchoMode.Password)
        self.assertFalse(w.toggle_password_btn.isChecked())
        self.assertEqual(w.toggle_password_btn.toolTip(), "显示密码")
        self.assertEqual(w.toggle_password_btn.accessibleName(), "显示密码")

    def test_legacy_plaintext_password_is_migrated_on_load(self):
        settings = QSettings("WiFiHotspot", "Settings")
        settings.setValue("password", "Legacy123!")
        migrated = MainWindow()
        try:
            self.assertEqual(migrated.password_input.text(), "Legacy123!")
            stored = settings.value("password")
            self.assertTrue(is_protected_secret(stored))
            self.assertNotIn("Legacy123!", stored)
            self.assertEqual(unprotect_secret(stored), "Legacy123!")
            self.assertEqual(migrated.password_input.toolTip(), "")
        finally:
            migrated.tray_icon.hide()
            migrated.hide()
            migrated.deleteLater()
            self.app.processEvents()

    def test_unreadable_protected_password_stays_empty_and_asks_for_reentry(self):
        w = self.window
        settings = w.settings
        settings.setValue("password", "dpapi:not-valid-base64-or-ciphertext")
        w.load_settings()
        self.assertEqual(w.password_input.text(), "")
        self.assertIn("无法解密", w.password_input.placeholderText())
        self.assertTrue(w.password_input.toolTip())
        self.assertNotIn("not-valid-base64", w.password_input.toolTip())

    def test_encryption_failure_does_not_overwrite_password_with_plaintext(self):
        w = self.window
        settings = w.settings
        previous_ciphertext = protect_secret("Previous123!")
        settings.setValue("password", previous_ciphertext)
        w.password_input.setText("NewPassword123!")
        w.ssid_input.setText("Saved despite lock")
        with patch("gui.main_window.protect_secret", side_effect=SecretStoreError("加密服务不可用")):
            self.assertFalse(w.save_settings())
        self.assertEqual(settings.value("password"), previous_ciphertext)
        self.assertNotEqual(settings.value("password"), "NewPassword123!")
        self.assertIn("加密服务不可用", w._settings_save_error)
        self.assertEqual(settings.value("ssid"), "Saved despite lock")
        self.assertEqual(unprotect_secret(settings.value("password")), "Previous123!")

    def test_ics_repair_needs_explicit_yes_before_start_and_never_auto_resets(self):
        w = self.window
        w.ssid_input.setText("KID")
        w.password_input.setText("TestPass123")
        w.hotspot._ics_repair_pending = True
        w.hotspot._ics_preflight_done = False
        with patch.object(w, "_start_task", MagicMock()) as start, \
             patch("gui.main_window.QMessageBox.question", return_value=QMessageBox.StandardButton.No) as question:
            w.toggle_hotspot()
            question.assert_called_once()
            self.assertIn("单独授权", question.call_args.args[2])
            self.assertEqual(question.call_args.args[4], QMessageBox.StandardButton.No)
            start.assert_called_once_with("start", "KID", "TestPass123", "usb-test-guid", "auto", None, None)
        start.reset_mock()
        with patch.object(w, "_start_task", MagicMock()) as start, \
             patch("gui.main_window.QMessageBox.question", return_value=QMessageBox.StandardButton.Yes) as question:
            w.toggle_hotspot()
            question.assert_called_once()
            self.assertEqual(start.call_args.args, ("start", "KID", "TestPass123", "usb-test-guid", "auto", None, None))
            authorization = start.call_args.kwargs["recovery_authorization"]
            self.assertIsInstance(authorization, HighImpactRecoveryAuthorization)
            self.assertEqual(authorization.action, HighImpactAction.RESET_SHARED_ACCESS)
            self.assertFalse(authorization.consumed)

    def test_start_task_forwards_single_authorization_and_wires_recovery_signal(self):
        w = self.window
        authorization = HighImpactRecoveryAuthorization(HighImpactAction.RESTART_WLAN_SERVICE)
        with patch("gui.main_window.HotspotWorker", DummyTaskWorker):
            w._start_task("start", "KID", "TestPass123", "usb-test-guid", "auto", None, None,
                          recovery_authorization=authorization)
            worker = w._worker
            self.assertIsInstance(worker, DummyTaskWorker)
            self.assertIs(worker.recovery_authorization, authorization)
            self.assertTrue(worker.started)
            self.assertTrue(w.is_processing)
            worker.recovery_required.emit(HighImpactAction.RESTART_WLAN_SERVICE.value, "需要授权")
            self.assertEqual(w._recovery_prompt_message, "需要授权")

    def test_manual_preflight_is_read_only_and_reports_warning_then_restores_controls(self):
        w = self.window
        report = PreflightReport((
            PreflightCheck("管理员权限", CheckState.PASS, "当前进程已提升。"),
            PreflightCheck("驱动状态", CheckState.WARNING, "当前没有 Wi-Fi Direct 虚拟端点。", "先拔插 USB 网卡。"),
        ))
        with patch("gui.main_window.PreflightWorker", DummyPreflightWorker), \
             patch("gui.main_window.QMessageBox.information") as info, \
             patch("gui.main_window.QMessageBox.warning") as warning:
            w.on_preflight_clicked()
            worker = w._preflight_worker
            self.assertIsInstance(worker, DummyPreflightWorker)
            self.assertEqual(worker.adapter_id, "usb-test-guid")
            self.assertTrue(worker.started)
            self.assertTrue(w._preflight_busy)
            self.assertEqual(w.preflight_button.text(), "正在自测…")
            self.assertFalse(w.preflight_button.isEnabled())
            self.assertFalse(w.start_button.isEnabled())
            self.assertFalse(w.is_processing)
            self.assertIn("只读", w.adapter_hint_label.text())
            worker.checked.emit(report)
            self.app.processEvents()
            self.assertIs(w.last_preflight_report, report)
            info.assert_called_once()
            self.assertEqual(info.call_args.args[1], "启动前自测：有需注意事项")
            self.assertEqual(info.call_args.args[2], report.to_text())
            self.assertIn("建议：先拔插 USB 网卡。", info.call_args.args[2])
            worker.finished.emit()
            self.app.processEvents()
            warning.assert_not_called()
        self.assertFalse(w._preflight_busy)
        self.assertIsNone(w._preflight_worker)
        self.assertTrue(worker.deleted)
        self.assertEqual(w.preflight_button.text(), "开始前自测")
        self.assertTrue(w.preflight_button.isEnabled())
        self.assertTrue(w.start_button.isEnabled())
        self.assertFalse(w.hotspot.is_running)
        self.assertIsNone(w._worker)

    def test_manual_preflight_failure_uses_warning_and_clear_failure_title(self):
        w = self.window
        report = PreflightReport((PreflightCheck("管理员权限", CheckState.FAIL, "当前进程不是管理员权限。", "请以管理员身份运行。"),))
        with patch("gui.main_window.PreflightWorker", DummyPreflightWorker), \
             patch("gui.main_window.QMessageBox.information") as info, \
             patch("gui.main_window.QMessageBox.warning") as warning:
            w.on_preflight_clicked()
            worker = w._preflight_worker
            worker.checked.emit(report)
            self.app.processEvents()
            warning.assert_called_once()
            self.assertEqual(warning.call_args.args[1], "启动前自测未通过")
            self.assertTrue(warning.call_args.args[2].startswith("启动前自测未通过，热点未启动。"))
            self.assertIn("请以管理员身份运行。", warning.call_args.args[2])
            info.assert_not_called()
            worker.finished.emit()
            self.app.processEvents()
        self.assertIs(w.last_preflight_report, report)
        self.assertFalse(w._preflight_busy)

    def test_manual_preflight_without_adapter_warns_and_starts_no_worker(self):
        w = self.window
        with patch.object(w, "_selected_adapter", return_value=None), \
             patch("gui.main_window.PreflightWorker") as worker_cls, \
             patch("gui.main_window.QMessageBox.warning") as warning:
            w.on_preflight_clicked()
        worker_cls.assert_not_called()
        warning.assert_called_once()
        self.assertEqual(warning.call_args.args[1], "无法自测")
        self.assertIn("请先选择", warning.call_args.args[2])
        self.assertFalse(w._preflight_busy)

    def test_worker_stops_before_hotspot_creation_when_preflight_fails(self):
        manager = MagicMock()
        report = PreflightReport((PreflightCheck("驱动状态", CheckState.FAIL, "MAC 地址全为零。", "请拔插 USB 网卡。"),))
        worker = HotspotWorker(manager, "start", "KID", "TestPass123", "usb-test-guid", "auto")
        failed, recovered = [], []
        worker.failed.connect(failed.append)
        worker.recovery_required.connect(lambda action, message: recovered.append((action, message)))
        with patch("gui.main_window.run_preflight_self_check", return_value=report) as check:
            worker.run()
        check.assert_called_once_with("usb-test-guid")
        self.assertEqual(failed, [report.to_text()])
        self.assertEqual(recovered, [])
        manager.create_hotspot.assert_not_called()

    def test_worker_turns_preflight_exception_into_clear_failure_without_starting(self):
        manager = MagicMock()
        worker = HotspotWorker(manager, "start", "KID", "TestPass123", "usb-test-guid", "auto")
        failed = []
        worker.failed.connect(failed.append)
        with patch("gui.main_window.run_preflight_self_check", side_effect=RuntimeError("内部细节")):
            worker.run()
        self.assertEqual(len(failed), 1)
        self.assertIn("启动前自测过程出错（RuntimeError）", failed[0])
        self.assertIn("热点未启动", failed[0])
        self.assertNotIn("内部细节", failed[0])
        manager.create_hotspot.assert_not_called()

    def test_stop_worker_never_runs_preflight_self_check(self):
        manager = MagicMock()
        worker = HotspotWorker(manager, "stop")
        failed = []
        worker.failed.connect(failed.append)
        with patch("gui.main_window.run_preflight_self_check", side_effect=AssertionError("停止不应运行启动前自测")):
            worker.run()
        self.assertEqual(failed, [])
        manager.stop_hotspot.assert_called_once_with()

    def test_preflight_failure_dialog_uses_dedicated_title_in_task_failure_handler(self):
        w = self.window
        with patch.object(w, "_sync_hotspot_ui") as sync, \
             patch("gui.main_window.QMessageBox.warning") as warning:
            w._on_task_failed("启动前自测未通过，热点未启动。请先处理以下问题：")
            self.assertEqual(warning.call_args.args[1], "启动前自测未通过")
            w._on_task_failed("无法读取网卡")
            self.assertEqual(warning.call_args.args[1], "热点操作失败")
        self.assertEqual(sync.call_count, 2)

    def test_worker_reports_high_impact_authorization_requirement_without_failed_signal(self):
        manager = MagicMock()
        manager.create_hotspot.side_effect = HighImpactRecoveryRequired("需要单独授权", HighImpactAction.RESTART_WLAN_SERVICE)
        worker = HotspotWorker(manager, "start", "KID", "TestPass123", "usb-test-guid", "auto")
        recovered, failed = [], []
        worker.recovery_required.connect(lambda action, message: recovered.append((action, message)))
        worker.failed.connect(failed.append)
        with patch("gui.main_window.run_preflight_self_check", return_value=READY_PREFLIGHT):
            worker.run()
        self.assertEqual(recovered, [("restart_wlan_service", "需要单独授权")])
        self.assertEqual(failed, [])
        manager.create_hotspot.assert_called_once_with("KID", "TestPass123", "usb-test-guid", "auto", None, None)

    def test_worker_only_passes_authorization_when_explicitly_supplied(self):
        manager = MagicMock()
        authorization = HighImpactRecoveryAuthorization(HighImpactAction.RESET_SHARED_ACCESS)
        worker = HotspotWorker(manager, "start", "KID", "TestPass123", "usb-test-guid", "auto", None, None,
                               recovery_authorization=authorization)
        with patch("gui.main_window.run_preflight_self_check", return_value=READY_PREFLIGHT):
            worker.run()
        manager.create_hotspot.assert_called_once_with(
            "KID", "TestPass123", "usb-test-guid", "auto", None, None, recovery_authorization=authorization,
        )

    def test_wlan_restart_prompt_requires_yes_and_retries_with_a_fresh_one_time_authorization(self):
        w = self.window
        w._task_action = "start"
        w._task_succeeded = False
        w._recovery_prompt_message = "所选网卡没有 Wi-Fi Direct 端点"
        w._last_start_request = {
            "ssid": "KID", "passphrase": "TestPass123", "adapter_id": "usb-test-guid",
            "band": "auto", "ssid_24": None, "custom_mac": None,
        }
        w._worker = DummyWorker()
        with patch.object(w, "_start_task", MagicMock()) as start, \
             patch.object(w, "refresh_adapters") as refresh, \
             patch("gui.main_window.QMessageBox.question", return_value=QMessageBox.StandardButton.Yes) as question:
            w._on_task_finished()
            question.assert_called_once()
            self.assertEqual(question.call_args.args[1], "需要单独授权")
            self.assertIn("重启 Windows 无线网络服务", question.call_args.args[2])
            self.assertIn("热点尚未启动", question.call_args.args[2])
            self.assertEqual(question.call_args.args[4], QMessageBox.StandardButton.No)
            start.assert_called_once()
            self.assertEqual(start.call_args.kwargs["ssid"], "KID")
            self.assertEqual(start.call_args.kwargs["passphrase"], "TestPass123")
            self.assertEqual(start.call_args.kwargs["adapter_id"], "usb-test-guid")
            authorization = start.call_args.kwargs["recovery_authorization"]
            self.assertEqual(authorization.action, HighImpactAction.RESTART_WLAN_SERVICE)
            self.assertFalse(authorization.consumed)
            refresh.assert_not_called()
            self.assertIsNone(w._recovery_prompt_message)
            self.assertIsNone(w._last_start_request)

    def test_declining_wlan_restart_reports_original_failure_and_does_not_retry(self):
        w = self.window
        w._task_action = "start"
        w._task_succeeded = False
        w._recovery_prompt_message = "所选网卡没有 Wi-Fi Direct 端点"
        w._last_start_request = {
            "ssid": "KID", "passphrase": "TestPass123", "adapter_id": "usb-test-guid",
            "band": "auto", "ssid_24": None, "custom_mac": None,
        }
        w._worker = DummyWorker()
        with patch.object(w, "_start_task") as start, \
             patch.object(w, "_on_task_failed") as failed, \
             patch.object(w, "refresh_adapters") as refresh, \
             patch("gui.main_window.QMessageBox.question", return_value=QMessageBox.StandardButton.No) as question:
            w._on_task_finished()
            question.assert_called_once()
            start.assert_not_called()
            failed.assert_called_once_with("所选网卡没有 Wi-Fi Direct 端点")
            refresh.assert_called_once_with(silent=True)

    def test_quit_running_hotspot_runs_stop_in_background_then_exits(self):
        w = self.window
        w.hotspot.is_running = True
        dummy = DummyQuitWorker(w.hotspot, "stop")
        with patch.object(w, "save_settings", return_value=True), \
             patch("gui.main_window.QMessageBox.question", return_value=QMessageBox.StandardButton.Yes), \
             patch("gui.main_window.HotspotWorker", return_value=dummy) as worker_cls, \
             patch.object(w, "_finish_quit") as finish, \
             patch.object(w.hotspot, "stop_hotspot") as direct_stop:
            w.quit_application()
            worker_cls.assert_called_once_with(w.hotspot, "stop")
            self.assertTrue(dummy.started)
            direct_stop.assert_not_called()
            self.assertTrue(w._quitting)
            self.assertEqual(w.status_label.text(), "正在退出")
            self.assertEqual(w.status_label.property("state"), "busy")
            self.assertFalse(w.start_button.isEnabled())
            self.assertFalse(w.adapter_combo.isEnabled())
            self.assertIn("完成后会自动退出", w.adapter_hint_label.text())
            finish.assert_not_called()
            dummy.succeeded.emit()
            dummy.finished.emit()
            self.assertTrue(dummy.deleted)
            self.assertIsNone(w._quit_worker)
            self.assertFalse(w._quitting)
            finish.assert_called_once()

    def test_quit_after_unconfirmed_start_timeout_warns_and_can_exit_directly(self):
        w = self.window
        w.hotspot.is_running = True
        w.hotspot.pending_cleanup = True
        w.hotspot.pending_cleanup_after_start_timeout = True
        w._close_retry_needed = True
        with patch.object(w, "save_settings", return_value=True), \
             patch("gui.main_window.QMessageBox.question",
                   return_value=QMessageBox.StandardButton.Yes) as question, \
             patch("gui.main_window.HotspotWorker") as worker_cls, \
             patch.object(w, "_finish_quit") as finish:
            w.quit_application()
            finish.assert_called_once_with()
            worker_cls.assert_not_called()
            prompt = question.call_args.args[2]
            self.assertIn("无法确认热点状态", prompt)
            self.assertIn("重新插拔 USB 无线网卡或重启电脑", prompt)
            self.assertIn("重试关闭热点", prompt)
        # 选择“否”时留在界面，也不发起无意义的停止调用。
        with patch.object(w, "save_settings", return_value=True), \
             patch("gui.main_window.QMessageBox.question",
                   return_value=QMessageBox.StandardButton.No), \
             patch("gui.main_window.HotspotWorker") as worker_cls, \
             patch.object(w, "_finish_quit") as finish:
            w.quit_application()
            finish.assert_not_called()
            worker_cls.assert_not_called()
        self.assertTrue(w.hotspot.is_running)
        self.assertTrue(w._close_retry_needed)

    def test_quit_stop_failure_stays_open_and_offers_cleanup_retry(self):
        w = self.window
        w.hotspot.is_running = True
        dummy = DummyQuitWorker(w.hotspot, "stop")
        with patch.object(w, "save_settings", return_value=True), \
             patch("gui.main_window.QMessageBox.question", return_value=QMessageBox.StandardButton.Yes), \
             patch("gui.main_window.HotspotWorker", return_value=dummy), \
             patch("gui.main_window.QMessageBox.warning") as warning:
            w.quit_application()
            dummy.failed.emit("还原网卡参数失败")
            dummy.finished.emit()
            warning.assert_called_once()
            self.assertEqual(warning.call_args.args[1], "无法退出")
            self.assertIn("还原网卡参数失败", warning.call_args.args[2])
            self.assertIn("程序未退出", warning.call_args.args[2])
            self.assertFalse(w._quitting)
            self.assertTrue(w._close_retry_needed)
            self.assertEqual(w.start_button.text(), "重试关闭热点")
            self.assertTrue(w.start_button.isEnabled())
            self.assertIn("重试关闭热点", w.adapter_hint_label.text())

    def test_small_screen_limits_window_height_and_scroll_area_reaches_content(self):
        w = self.window
        w.separate_ssid_checkbox.setChecked(True)
        w.custom_mac_checkbox.setChecked(True)
        with patch.object(MainWindow, "_available_screen_geometry", return_value=QRect(0, 0, 1366, 768)):
            w._apply_window_height()
            self.assertEqual(w.height(), 720)
            self.assertLess(w.height(), w._desired_window_height())
        w.show()
        self.app.processEvents()
        self.assertIs(w.centralWidget(), w.scroll_area)
        content = w.scroll_area.widget()
        self.assertIsNotNone(content)
        self.assertEqual(content.objectName(), "appRoot")
        self.assertTrue(w.scroll_area.widgetResizable())
        self.assertGreaterEqual(w.scroll_area.verticalScrollBar().maximum(), 1)

    def test_invalid_ssid_byte_length_blocks_before_start(self):
        w = self.window
        w.ssid_input.setText("汉" * 11)
        w.password_input.setText("Valid123!")
        with patch.object(w, "_start_task") as start, \
             patch("gui.main_window.QMessageBox.warning") as warning:
            w.toggle_hotspot()
            start.assert_not_called()
            warning.assert_called_once()
            self.assertIn("32 个字节", warning.call_args.args[2])
        w.ssid_input.setText("汉" * 10)
        with patch.object(w, "_start_task") as start:
            w.toggle_hotspot()
            start.assert_called_once()

    def test_start_failure_with_pending_cleanup_offers_retry_immediately(self):
        w = self.window
        w._task_action = "start"
        w.hotspot.is_running = True
        w.hotspot.pending_cleanup = True
        with patch("gui.main_window.QMessageBox.warning"):
            w._on_task_failed("清理未完成")
        self.assertTrue(w._close_retry_needed)
        w._update_controls()
        self.assertEqual(w.start_button.text(), "重试关闭热点")
        self.assertIn("重试关闭热点", w.adapter_hint_label.text())
    def test_start_timeout_pending_cleanup_shows_driver_reset_guidance(self):
        w = self.window
        w.hotspot.is_running = True
        w.hotspot.pending_cleanup = True
        w.hotspot.pending_cleanup_after_start_timeout = True
        w.hotspot.adapter_id = "usb-test-guid"
        with patch("gui.main_window.QMessageBox.warning") as warning:
            w._on_task_failed("启动热点超时（30 秒），请稍后重试。")
            warning.assert_called_once()
        self.assertTrue(w._close_retry_needed)
        self.assertEqual(w.start_button.text(), "重试关闭热点")
        self.assertEqual(w.toggle_action.text(), "重试关闭热点")
        w._update_controls()
        self.assertEqual(w.status_label.text(), "关闭未完成")
        self.assertEqual(w.hero_title_label.text(), "热点启停未能确认")
        hint = w.adapter_hint_label.text()
        self.assertIn("重新插拔该网卡或重启电脑", hint)
        self.assertIn("不会保留待清理状态", hint)
        self.assertEqual(w.adapter_hint_label.property("tone"), "error")
        self.assertNotIn("还原热点网卡设置", hint)
        # 非超时来源的待清理仍保留“还原 MAC/重试关闭”的原有说明。
        w.hotspot.pending_cleanup_after_start_timeout = False
        w._sync_hotspot_ui()
        w._update_controls()
        self.assertEqual(w.hero_title_label.text(), "热点尚未完全关闭")
        self.assertIn("还原热点网卡设置", w.adapter_hint_label.text())


    def test_controls_have_buddies_and_accessible_names_for_keyboard_users(self):
        w = self.window
        labels = w.findChildren(QLabel)
        for buddy in (w.adapter_combo, w.band_combo, w.ssid_input, w.password_input):
            self.assertTrue(any(label.buddy() is buddy for label in labels))
        self.assertEqual(w.adapter_combo.accessibleName(), "热点网卡")
        self.assertEqual(w.band_combo.accessibleName(), "热点频段")
        self.assertEqual(w.password_input.accessibleName(), "热点密码")
        w.show()
        w.activateWindow()
        w.ssid_input.setFocus()
        self.app.processEvents()
        # 标签可以离开鼠标点击取得焦点；焦点徽标不再只是依赖颜色。
        self.assertEqual(self.app.focusWidget(), w.ssid_input)
        self.assertIn("#primaryButton:focus", MAIN_STYLE)
        self.assertIn("#autostartCheckBox::indicator:focus", MAIN_STYLE)

    def _start_dummy_dns_probe(self, w):
        workers = []

        def factory(manager, generation):
            worker = DummyDnsWorker(manager, generation)
            workers.append(worker)
            return worker

        with patch("gui.main_window.DnsProbeWorker", side_effect=factory):
            w._start_dns_probe()
        return workers

    def test_background_dns_check_updates_hint_and_cleans_up_worker(self):
        w = self.window
        w.hotspot.is_running = True
        w._sync_hotspot_ui()
        worker = self._start_dummy_dns_probe(w)[0]
        self.assertTrue(worker.started)
        self.assertEqual(worker.generation, w._dns_probe_generation)
        self.assertEqual(w._dns_check_state, "checking")
        self.assertIn(worker, w._dns_probe_workers)
        self.assertIn("正在后台检查热点 DNS 代理…", w.adapter_hint_label.text())
        with patch.object(w.tray_icon, "showMessage") as toast:
            worker.checked.emit(worker.generation, True)
        self.assertEqual(w._dns_check_state, "ok")
        self.assertEqual(w.status_label.text(), "运行中")
        self.assertIn("DNS 代理检查通过。", w.adapter_hint_label.text())
        self.assertEqual(w.adapter_hint_label.property("tone"), "running")
        self.assertFalse(w._dns_recheck_timer.isActive())
        toast.assert_not_called()
        worker.finished.emit()
        self.assertNotIn(worker, w._dns_probe_workers)
        self.assertTrue(worker.deleted)

    def test_failed_background_dns_check_warns_without_stopping_hotspot(self):
        w = self.window
        w.hotspot.is_running = True
        w._sync_hotspot_ui()
        worker = self._start_dummy_dns_probe(w)[0]
        with patch.object(w.hotspot, "stop_hotspot") as stop, \
             patch.object(w.tray_icon, "showMessage") as toast:
            worker.checked.emit(worker.generation, False)
        self.assertTrue(w.hotspot.is_running)
        self.assertEqual(w._dns_check_state, "failed")
        self.assertEqual(w.status_label.text(), "DNS 异常")
        self.assertEqual(w.status_label.property("state"), "warning")
        self.assertEqual(w.hero_title_label.text(), "热点已开启，DNS 检查未通过")
        self.assertEqual(w.adapter_hint_label.property("tone"), "warning")
        self.assertIn("热点已开启，但网关未能返回解析结果", w.adapter_hint_label.text())
        self.assertIn("热点没有自动关闭", w.adapter_hint_label.toolTip())
        self.assertEqual(w.start_button.text(), "关闭热点")
        self.assertTrue(w.start_button.isEnabled())
        self.assertEqual(w.start_button.property("variant"), "danger")
        stop.assert_not_called()
        toast.assert_called_once()
        self.assertEqual(toast.call_args.args[0], "热点 DNS 检查未通过")
        self.assertIn("热点仍在运行", toast.call_args.args[1])
        self.assertIn("后台会继续只读复查", toast.call_args.args[1])
        self.assertIn("也可关闭热点后重试", toast.call_args.args[1])
        self.assertTrue(w._dns_recheck_timer.isActive())
        self.assertEqual(w._dns_recheck_timer.interval(), 15000)
        self.assertTrue(w._dns_recheck_timer.isSingleShot())

    def test_failed_dns_check_schedules_readonly_recheck_and_recovers(self):
        w = self.window
        w.hotspot.is_running = True
        w._sync_hotspot_ui()
        first = self._start_dummy_dns_probe(w)[0]
        with patch.object(w.hotspot, "stop_hotspot") as stop, \
             patch("core.hotspot._restart_ics_service") as restart_ics, \
             patch.object(w.tray_icon, "showMessage") as toast:
            first.checked.emit(first.generation, False)
            self.assertTrue(w._dns_recheck_timer.isActive())
            second_workers = []

            def factory(manager, generation):
                worker = DummyDnsWorker(manager, generation)
                second_workers.append(worker)
                return worker

            with patch("gui.main_window.DnsProbeWorker", side_effect=factory):
                w._dns_recheck_timer.timeout.emit()
            second = second_workers[0]
            self.assertEqual(first.cancelled, 1)
            self.assertTrue(second.started)
            self.assertEqual(w._dns_check_state, "failed")
            self.assertEqual(w.status_label.text(), "DNS 异常")
            self.assertFalse(w._dns_recheck_timer.isActive())
            self.assertIn("后台将继续只读复查", w.adapter_hint_label.text())
            second.checked.emit(second.generation, True)
            self.assertEqual(w._dns_check_state, "ok")
            self.assertEqual(w.status_label.text(), "运行中")
            self.assertIn("DNS 代理检查通过。", w.adapter_hint_label.text())
            self.assertFalse(w._dns_recheck_timer.isActive())
            toast.assert_called_once()
        stop.assert_not_called()
        restart_ics.assert_not_called()
        self.assertTrue(w.hotspot.is_running)

    def test_invalidating_dns_probe_stops_recheck_timer(self):
        w = self.window
        w.hotspot.is_running = True
        w._sync_hotspot_ui()
        worker = self._start_dummy_dns_probe(w)[0]
        with patch.object(w.tray_icon, "showMessage"):
            worker.checked.emit(worker.generation, False)
        self.assertTrue(w._dns_recheck_timer.isActive())
        w._invalidate_dns_probe()
        self.assertFalse(w._dns_recheck_timer.isActive())
        self.assertEqual(w._dns_check_state, "idle")
        self.assertEqual(worker.cancelled, 1)

    def test_restarting_dns_probe_cancels_and_ignores_old_generation(self):
        w = self.window
        w.hotspot.is_running = True
        w._sync_hotspot_ui()
        first = self._start_dummy_dns_probe(w)[0]
        second = self._start_dummy_dns_probe(w)[0]
        self.assertIsNot(first, second)
        self.assertEqual(first.cancelled, 1)
        self.assertGreater(second.generation, first.generation)
        self.assertEqual(w._dns_check_state, "checking")
        with patch.object(w.tray_icon, "showMessage") as toast:
            first.checked.emit(first.generation, False)
            self.assertEqual(w._dns_check_state, "checking")
            self.assertEqual(w.status_label.text(), "运行中")
            toast.assert_not_called()
            second.checked.emit(second.generation, True)
        self.assertEqual(w._dns_check_state, "ok")
        self.assertIn("DNS 代理检查通过。", w.adapter_hint_label.text())

    def test_finish_quit_cancels_dns_worker_and_waits_for_it(self):
        w = self.window
        worker = DummyDnsWorker(w.hotspot, 7)
        w._dns_probe_workers.add(worker)
        with patch("gui.main_window.QApplication") as app, \
             patch.object(w.tray_icon, "setVisible") as set_visible:
            w._finish_quit()
        self.assertEqual(worker.cancelled, 1)
        self.assertEqual(len(worker.waited), 1)
        self.assertGreaterEqual(worker.waited[0], 1)
        self.assertLessEqual(worker.waited[0], 1500)
        app.quit.assert_called_once_with()
        set_visible.assert_called_once_with(False)

    def test_dns_worker_runs_read_only_probe_and_honors_cancellation(self):
        from gui.main_window import DnsProbeWorker
        manager = MagicMock()
        manager.probe_gateway_dns.return_value = False
        worker = DnsProbeWorker(manager, 7)
        results = []
        worker.checked.connect(lambda generation, ok: results.append((generation, ok)))
        worker.run()
        manager.probe_gateway_dns.assert_called_once()
        self.assertIs(manager.probe_gateway_dns.call_args.args[0], worker._cancel_event)
        self.assertFalse(worker._cancel_event.is_set())
        self.assertEqual(results, [(7, False)])
        manager.probe_gateway_dns.reset_mock()
        cancelled = DnsProbeWorker(manager, 8)
        cancelled_results = []
        cancelled.checked.connect(lambda generation, ok: cancelled_results.append((generation, ok)))
        cancelled.cancel()
        cancelled.run()
        self.assertTrue(manager.probe_gateway_dns.call_args.args[0].is_set())
        self.assertEqual(cancelled_results, [])
        manager.probe_gateway_dns.side_effect = RuntimeError("探测异常")
        failing = DnsProbeWorker(manager, 9)
        failing_results = []
        failing.checked.connect(lambda generation, ok: failing_results.append((generation, ok)))
        failing.run()
        self.assertEqual(failing_results, [(9, False)])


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
