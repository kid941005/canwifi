"""界面状态回归：离屏创建真实窗口，隔离系统任务与热点接口，不发网络请求。"""

import os
import tempfile
import unittest
from unittest.mock import MagicMock, patch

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
        self.assertEqual(w.hero_title_label.text(), "已在 2.4 GHz 上共享")
        self.assertIn("已自动回退", w.hero_subtitle_label.text())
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
        self.assertEqual(w.hero_title_label.text(), "正在共享网络")
        self.assertEqual(w.adapter_hint_label.property("tone"), "running")
        self.assertIn("5 GHz，已独立扫描实测确认", w.adapter_hint_label.text())
        self.assertEqual(w.adapter_hint_label.toolTip(), "")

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
        with patch.object(w.tray_icon, "showMessage") as toast:
            w._on_task_succeeded()
        self.assertIn("实测热点 BSSID：02:1A:2B:3C:4D:60", toast.call_args.args[1])
        w.hotspot.is_running = False
        w._task_action = "stop"
        w._stopping_custom_mac = True
        with patch.object(w.tray_icon, "showMessage") as toast:
            w._on_task_succeeded()
        self.assertIn("热点网卡 MAC 设置已还原", toast.call_args.args[1])
        self.assertFalse(w._close_retry_needed)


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
