from PyQt6.QtWidgets import (QMainWindow, QWidget, QVBoxLayout, QHBoxLayout,
                            QPushButton, QLabel, QLineEdit, QMessageBox, QFrame,
                            QSystemTrayIcon, QMenu, QApplication, QComboBox, QCheckBox,
                            QGraphicsDropShadowEffect)
from PyQt6.QtCore import Qt, QSettings, QTimer, QSize, QThread, pyqtSignal
from PyQt6.QtGui import QIcon, QAction, QPainter, QColor, QPixmap, QImage, QFont, QPalette
import os
import sys
from core.hotspot import HotspotManager
from core import autostart
from core.version import APP_TITLE, APP_VERSION
from gui.styles import MAIN_STYLE
from gui.speedtest_dialog import SpeedTestDialog
from gui.widgets import SignalArtwork
import base64

class HotspotWorker(QThread):
    """在后台线程调用同步 WinRT 接口，避免启动/停止时卡住界面。"""

    succeeded = pyqtSignal()
    failed = pyqtSignal(str)

    def __init__(self, manager, action, ssid="", passphrase="", adapter_id=None, band=None):
        super().__init__()
        self.manager = manager
        self.action = action
        self.ssid = ssid
        self.passphrase = passphrase
        self.adapter_id = adapter_id
        self.band = band

    def run(self):
        try:
            if self.action == "start":
                self.manager.create_hotspot(self.ssid, self.passphrase, self.adapter_id, self.band)
            else:
                self.manager.stop_hotspot()
        except Exception as exc:
            self.failed.emit(str(exc) or exc.__class__.__name__)
        else:
            self.succeeded.emit()

class AutostartWorker(QThread):
    """在后台登记或移除登录任务，完成后回读 Windows 任务计划的真实状态。"""

    completed = pyqtSignal(object)
    failed = pyqtSignal(str)

    def __init__(self, enabled):
        super().__init__()
        self.enabled = bool(enabled)

    def run(self):
        try:
            status = autostart.set_autostart(self.enabled)
        except Exception as exc:
            self.failed.emit(str(exc) or exc.__class__.__name__)
        else:
            self.completed.emit(status)


def get_asset_path(relative_path):
    """获取资源文件的路径"""
    try:
        base_path = sys._MEIPASS
    except Exception:
        base_path = os.path.abspath(".")
    
    return os.path.join(base_path, relative_path)


def _set_dynamic_property(widget, name, value):
    """更新 Qt 动态属性并重新应用样式；仅当值变化时刷新。"""
    if widget.property(name) != value:
        widget.setProperty(name, value)
        style = widget.style()
        if style is not None:
            style.unpolish(widget)
            style.polish(widget)
        widget.update()


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle(APP_TITLE)
        self.setFixedSize(520, 720)
        self.setFont(QFont("Microsoft YaHei UI", 10))
        self.setWindowFlags(self.windowFlags() & ~Qt.WindowType.WindowMaximizeButtonHint)
        self.setStyleSheet(MAIN_STYLE)
        
        # 添加眼睛图标的SVG定义
        self.eye_open_svg = """
        <svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24">
            <path fill="#64748B" d="M12 4.5C7 4.5 2.73 7.61 1 12c1.73 4.39 6 7.5 11 7.5s9.27-3.11 11-7.5c-1.73-4.39-6-7.5-11-7.5zM12 17c-2.76 0-5-2.24-5-5s2.24-5 5-5 5 2.24 5 5-2.24 5-5 5zm0-8c-1.66 0-3 1.34-3 3s1.34 3 3 3 3-1.34 3-3-1.34-3-3-3z"/>
        </svg>
        """
        
        self.eye_closed_svg = """
        <svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24">
            <path fill="#64748B" d="M12 7c2.76 0 5 2.24 5 5 0 .65-.13 1.26-.36 1.83l2.92 2.92c1.51-1.26 2.7-2.89 3.43-4.75-1.73-4.39-6-7.5-11-7.5-1.4 0-2.74.25-3.98.7l2.16 2.16C10.74 7.13 11.35 7 12 7zM2 4.27l2.28 2.28.46.46C3.08 8.3 1.78 10.02 1 12c1.73 4.39 6 7.5 11 7.5 1.55 0 3.03-.3 4.38-.84l.42.42L19.73 22 21 20.73 3.27 3 2 4.27zM7.53 9.8l1.55 1.55c-.05.21-.08.43-.08.65 0 1.66 1.34 3 3 3 .22 0 .44-.03.65-.08l1.55 1.55c-.67.33-1.41.53-2.2.53-2.76 0-5-2.24-5-5 0-.79.2-1.53.53-2.2zm4.31-.78l3.15 3.15.02-.16c0-1.66-1.34-3-3-3l-.17.01z"/>
        </svg>
        """
        
        # 设置窗口图标
        icon_path = get_asset_path(os.path.join('assets', 'icon.ico'))
        self.icon = QIcon(icon_path)
        if os.path.exists(icon_path):
            self.setWindowIcon(self.icon)
        
        self.settings = QSettings('WiFiHotspot', 'Settings')
        self.hotspot = HotspotManager()
        self.is_processing = False
        self.adapters = []
        self._adapters_error = None
        self._worker = None
        self._task_action = None
        self._task_succeeded = False
        self._autostart_worker = None
        self._autostart_status = None
        self._autostart_busy = False
        self._autostart_requested = None
        self._autostart_error = None
        self._speedtest_dialog = None
        
        # 创建系统托盘
        self.setup_tray()
        self.setup_ui()
        self.load_settings()
        self.refresh_adapters(silent=True)
        self.refresh_autostart(silent=True)

    def setup_tray(self):
        """设置系统托盘"""
        self.tray_icon = QSystemTrayIcon(self)
        self.tray_icon.setIcon(self.icon)
        self.tray_icon.setToolTip(f"{APP_TITLE} - 双击显示主窗口")
        
        # 创建托盘菜单并设置样式
        tray_menu = QMenu()
        tray_menu.setStyleSheet("""
            QMenu {
                background-color: #FFFFFF;
                color: #334155;
                border: 1px solid #DCE3ED;
                border-radius: 8px;
                padding: 6px;
                font-family: 'Microsoft YaHei UI';
                font-size: 12px;
            }
            QMenu::item {
                padding: 8px 24px 8px 14px;
                border-radius: 6px;
            }
            QMenu::item:selected {
                background-color: #FFF1E6;
                color: #9A3412;
            }
            QMenu::item:disabled {
                color: #94A3B8;
            }
            QMenu::separator {
                height: 1px;
                background: #E2E8F0;
                margin: 5px 8px;
            }
        """)
        
        # 定义所有SVG图标为样其他方法可以访问
        self.power_on_svg = """
        <svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24">
            <path fill="#4CAF50" d="M13 3h-2v10h2V3zm4.83 2.17l-1.42 1.42C17.99 7.86 19 9.81 19 12c0 3.87-3.13 7-7 7s-7-3.13-7-7c0-2.19 1.01-4.14 2.58-5.42L6.17 5.17C4.23 6.82 3 9.26 3 12c0 4.97 4.03 9 9 9s9-4.03 9-9c0-2.74-1.23-5.18-3.17-6.83z"/>
        </svg>
        """
        
        self.power_off_svg = """
        <svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24">
            <path fill="#FF5252" d="M13 3h-2v10h2V3zm4.83 2.17l-1.42 1.42C17.99 7.86 19 9.81 19 12c0 3.87-3.13 7-7 7s-7-3.13-7-7c0-2.19 1.01-4.14 2.58-5.42L6.17 5.17C4.23 6.82 3 9.26 3 12c0 4.97 4.03 9 9 9s9-4.03 9-9c0-2.74-1.23-5.18-3.17-6.83z"/>
        </svg>
        """
        
        window_svg = """
        <svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24">
            <path fill="#2196F3" d="M20 4H4c-1.1 0-2 .9-2 2v12c0 1.1.9 2 2 2h16c1.1 0 2-.9 2-2V6c0-1.1-.9-2-2-2zm0 14H4V8h16v10z"/>
        </svg>
        """
        
        quit_svg = """
        <svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24">
            <path fill="#757575" d="M19 6.41L17.59 5 12 10.59 6.41 5 5 6.41 10.59 12 5 17.59 6.41 19 12 13.41 17.59 19 19 17.59 13.41 12 19 6.41z"/>
        </svg>
        """
        
        # 将SVG转换为QIcon的函数保持不变
        def svg_to_icon(svg_data, size=24):
            svg_bytes = svg_data.encode('utf-8')
            svg_base64 = base64.b64encode(svg_bytes).decode('utf-8')
            icon = QIcon()
            icon.addPixmap(QPixmap.fromImage(QImage.fromData(base64.b64decode(svg_base64))))
            return icon
        
        # 示主窗口动作
        show_window_action = QAction("显示主窗口", self)
        show_window_action.setIcon(svg_to_icon(window_svg))  # 使用内嵌SVG图标
        show_window_action.triggered.connect(self.activate_from_tray)
        tray_menu.addAction(show_window_action)

        # 热点控制动作
        self.toggle_action = QAction("开启热点", self)
        self.toggle_action.setIcon(svg_to_icon(self.power_on_svg))
        self.toggle_action.triggered.connect(self.toggle_hotspot)
        tray_menu.addAction(self.toggle_action)
        
        tray_menu.addSeparator()
        
        # 退出动作
        quit_action = QAction("退出程序", self)
        quit_action.setIcon(svg_to_icon(quit_svg))  # 使用内嵌SVG图标
        quit_action.triggered.connect(self.quit_application)
        tray_menu.addAction(quit_action)
        
        # 设置托盘菜单
        self.tray_icon.setContextMenu(tray_menu)
        
        # 连接托盘图标的点击信号
        self.tray_icon.activated.connect(self.on_tray_activated)
        
        # 显示托盘图标
        self.tray_icon.show()

    def on_tray_activated(self, reason):
        """处理托盘图标的点击事件"""
        if reason == QSystemTrayIcon.ActivationReason.DoubleClick:
            self.activate_from_tray()

    def closeEvent(self, event):
        """处理窗口关闭事件"""
        event.ignore()  # 忽略关闭事件
        self.hide()     # 隐藏窗口
        self.tray_icon.showMessage(
            "WiFi热点管理工具",
            "已最小化到系统托盘，双击图标可以重新打开窗口。",
            QSystemTrayIcon.MessageIcon.Information,
            2000
        )

    def quit_application(self):
        """退出应用程序"""
        if self.is_processing:
            QMessageBox.information(self, "请稍候", "热点操作正在进行中，请等待完成后再退出。")
            return
        if self._autostart_busy:
            QMessageBox.information(self, "请稍候", "开机自启设置正在进行中，请等待完成后再退出。")
            return
        if self._speedtest_dialog is not None and self._speedtest_dialog.is_testing:
            QMessageBox.information(self, "请稍候", "网络测速正在进行中，请先点击“停止测速”或等待测速完成后再退出。")
            return

        if self.hotspot.is_running:
            reply = QMessageBox.question(
                self,
                "确认退出",
                "热点正在运行中，是否确认退出？退出将同时关闭热点。",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No
            )
            if reply != QMessageBox.StandardButton.Yes:
                return
            try:
                self.hotspot.stop_hotspot()
            except Exception as exc:
                QMessageBox.warning(self, "无法退出", f"停止热点失败，程序未退出：\n{exc}")
                return

        # 确保托盘图标被移除
        self.tray_icon.setVisible(False)
        QApplication.quit()

    def open_speed_test(self):
        """打开或激活唯一的测速面板；重复打开不会新建多个测速线程。"""
        if self._speedtest_dialog is None:
            self._speedtest_dialog = SpeedTestDialog(self)
        self._speedtest_dialog.show()
        self._speedtest_dialog.raise_()
        self._speedtest_dialog.activateWindow()

    def toggle_hotspot(self):
        """从按钮或托盘发起启动/停止；WinRT 调用在后台线程执行。"""
        if self.is_processing:
            return

        if not self.hotspot.is_running:
            ssid = self.ssid_input.text()
            passphrase = self.password_input.text()
            adapter = self._selected_adapter()

            if adapter is None:
                self._update_controls()
                QMessageBox.warning(self, "无法启动", "请先选择可用于热点的 Wi-Fi 网卡；如果没有可选网卡，请插入 USB Wi-Fi 网卡后点击“刷新网卡”。")
                return
            if adapter.is_uplink:
                QMessageBox.warning(self, "无法启动", "所选 Wi-Fi 网卡正在用于上网，不能同时发射热点。请选择另一张 Wi-Fi 网卡。")
                return
            if len(ssid.strip()) < 1 or len(ssid) > 32:
                QMessageBox.warning(self, "输入有误", "热点名称须为 1–32 个字符。")
                return
            if (len(passphrase) < 8 or len(passphrase) > 63 or
                    not passphrase.isascii() or not passphrase.isprintable()):
                QMessageBox.warning(self, "输入有误", "热点密码须为 8–63 位英文字母、数字或英文符号。")
                return

            self._start_task("start", ssid, passphrase, adapter.id, self.band_combo.currentData() or "auto")
        else:
            self._start_task("stop")

    def _start_task(self, action, ssid=None, passphrase=None, adapter_id=None, band=None):
        self.is_processing = True
        self._task_action = action
        self._task_succeeded = False
        if action == "start":
            self.start_button.setText("正在启动热点…")
            self._set_status_display("busy", "正在启动", "正在准备热点", "正在设置频段和网卡，完成后即可共享网络。")
        else:
            self.start_button.setText("正在停止热点…")
            self._set_status_display("busy", "正在停止", "正在关闭热点", "等待 Windows 释放承载网络，请稍候。")
        self._update_controls()

        worker = HotspotWorker(self.hotspot, action, ssid or "", passphrase or "", adapter_id, band)
        worker.succeeded.connect(self._on_task_succeeded)
        worker.failed.connect(self._on_task_failed)
        worker.finished.connect(self._on_task_finished)
        self._worker = worker
        worker.start()

    def _on_task_succeeded(self):
        self._task_succeeded = True
        if self._task_action == "start":
            self._sync_hotspot_ui()
            self.save_settings()
            adapter = next((item for item in self.adapters if item.id == self.hotspot.adapter_id), None)
            location = adapter.display_name if adapter else "所选网卡"
            band_text = self._band_description()
            message = f"热点已在 {location} 上开启" + (f"（{band_text}）。" if band_text else "。")
            if self.hotspot.driver_mode_changed:
                message += "\n已切换热点网卡的驱动频段模式并重新加载驱动（重启了该网卡），随后独立扫描确认了实际频段。"
            if self.hotspot.dns_repaired:
                message += "\n已自动重置 Windows 网络共享服务，修复 DNS 解析异常。"
            self.tray_icon.showMessage(
                "WiFi热点已开启", message,
                QSystemTrayIcon.MessageIcon.Information,
                6500
            )
        else:
            self._sync_hotspot_ui()
            self.tray_icon.showMessage(
                "WiFi热点已关闭",
                "热点服务已停止运行",
                QSystemTrayIcon.MessageIcon.Information,
                3000
            )

    def _on_task_failed(self, message):
        self._task_succeeded = False
        self._sync_hotspot_ui(failed=not self.hotspot.is_running)
        QMessageBox.warning(self, "热点操作失败", message or "未知错误")

    def _on_task_finished(self):
        action = self._task_action
        succeeded = self._task_succeeded
        self._worker = None
        self.is_processing = False
        self._task_action = None
        # 停止后或失败后刷新网卡；启动成功时保持当前选择不变。
        if not succeeded or action == "stop":
            self.refresh_adapters(silent=True)
        else:
            self._update_controls()

    def refresh_adapters(self, silent=False):
        """重新读取 WinRT Wi-Fi 网卡，并尽量保留当前选择。"""
        previous = self.adapter_combo.currentData() if hasattr(self, "adapter_combo") else None
        if not previous:
            previous = self.settings.value("hotspot_adapter_id", "")
        try:
            adapters = self.hotspot.list_adapters()
        except Exception as exc:
            self.adapters = []
            self._adapters_error = str(exc)
            self.adapter_combo.blockSignals(True)
            self.adapter_combo.clear()
            self.adapter_combo.blockSignals(False)
            self._update_controls()
            if not silent:
                QMessageBox.warning(self, "读取网卡失败", self._adapters_error)
            return False

        self._adapters_error = None
        self.adapters = adapters
        self.adapter_combo.blockSignals(True)
        try:
            self.adapter_combo.clear()
            for adapter in adapters:
                text = adapter.display_name
                if adapter.is_uplink:
                    text += "（当前上行）"
                self.adapter_combo.addItem(text, adapter.id)
                index = self.adapter_combo.count() - 1
                tooltip = f"{adapter.display_name}\n状态: {adapter.status or '未知'}"
                if adapter.is_uplink:
                    tooltip += "\n正在提供互联网，不能同时作为热点网卡"
                self.adapter_combo.setItemData(index, tooltip, Qt.ItemDataRole.ToolTipRole)
            preferred = str(previous) if previous else ""
            index = self.adapter_combo.findData(preferred) if preferred else -1
            if index < 0:
                index = next((i for i, adapter in enumerate(adapters) if not adapter.is_uplink), -1)
            if index < 0 and adapters:
                index = 0
            self.adapter_combo.setCurrentIndex(index)
        finally:
            self.adapter_combo.blockSignals(False)
        selected = self._selected_adapter()
        self.settings.setValue("hotspot_adapter_id", selected.id if selected else "")
        self._update_controls()
        return True

    def on_refresh_clicked(self):
        if self.is_processing or self.hotspot.is_running:
            return
        self.refresh_adapters()

    def on_adapter_changed(self, _index):
        if self.is_processing or self.hotspot.is_running:
            return
        selected = self._selected_adapter()
        self.settings.setValue("hotspot_adapter_id", selected.id if selected else "")
        self._update_controls()

    def on_band_changed(self, _index):
        if self.is_processing or self.hotspot.is_running:
            return
        self.settings.setValue("hotspot_band", self.band_combo.currentData() or "auto")

    def on_autostart_toggled(self, checked):
        """用户勾选/取消时，后台更新当前用户的任务计划；不操作热点。"""
        if self._autostart_busy:
            return
        self._start_autostart_update(bool(checked))

    def refresh_autostart(self, silent=False):
        """以 Windows 任务计划中的实际配置为准，而不是缓存上次的勾选状态。"""
        if self._autostart_busy:
            return False
        try:
            status = autostart.get_autostart_status()
        except Exception as exc:
            self._autostart_status = None
            self._autostart_error = str(exc) or exc.__class__.__name__
            self._sync_autostart_widgets()
            if not silent:
                QMessageBox.warning(self, "读取开机自启状态失败", self._autostart_error)
            return False
        self._autostart_status = status
        self._autostart_error = None
        self._sync_autostart_widgets()
        return True

    def _sync_autostart_widgets(self):
        status = self._autostart_status
        self.autostart_checkbox.blockSignals(True)
        self.autostart_checkbox.setChecked(bool(status and status.is_active))
        self.autostart_checkbox.blockSignals(False)
        self._update_autostart_hint()

    def _update_autostart_hint(self):
        self.autostart_checkbox.setEnabled(not self._autostart_busy)
        status = self._autostart_status
        if self._autostart_busy:
            action = "启用" if self._autostart_requested else "关闭"
            text = f"正在{action}开机自启，请稍候…"
        elif self._autostart_error:
            text = "开机自启设置未完成，请查看错误提示后重试。"
        elif status is None:
            text = "登录后只启动本工具，不会自动开启热点。"
        elif status.is_active:
            text = "已启用：登录 Windows 5 秒后自动启动本工具，不会自动开启热点。"
        elif status.installed:
            text = "已有登录自启任务，但未启用或指向其他版本；重新勾选可更新为当前版本。只启动程序，不会自动开启热点。"
        else:
            text = "仅当前 Windows 用户生效；登录后只启动本工具，不会自动开启热点。"
        self.autostart_hint_label.setText(text)
        self.autostart_hint_label.setToolTip(self._autostart_error or "")

    def _start_autostart_update(self, enabled):
        self._autostart_busy = True
        self._autostart_requested = enabled
        self._autostart_error = None
        # 先显示用户的目标状态；后台完成并回读成功后再以真实状态确认。
        self.autostart_checkbox.blockSignals(True)
        self.autostart_checkbox.setChecked(enabled)
        self.autostart_checkbox.blockSignals(False)
        self._update_autostart_hint()
        worker = AutostartWorker(enabled)
        worker.completed.connect(self._on_autostart_succeeded)
        worker.failed.connect(self._on_autostart_failed)
        worker.finished.connect(self._on_autostart_finished)
        self._autostart_worker = worker
        worker.start()

    def _on_autostart_succeeded(self, status):
        self._autostart_status = status
        self._autostart_error = None
        self._sync_autostart_widgets()

    def _on_autostart_failed(self, message):
        self._autostart_error = message or "未知错误"
        # 回滚到此前已由系统确认的状态，避免复选框与实际任务不一致。
        self._sync_autostart_widgets()
        QMessageBox.warning(self, "开机自启设置失败", self._autostart_error)

    def _on_autostart_finished(self):
        self._autostart_worker = None
        self._autostart_busy = False
        self._autostart_requested = None
        self._update_autostart_hint()

    def _selected_adapter(self):
        current = self.adapter_combo.currentData()
        if not current:
            return None
        current = str(current).lower()
        return next((item for item in self.adapters if item.id == current), None)

    def _update_controls(self):
        busy = self.is_processing
        running = self.hotspot.is_running
        editable = not busy and not running
        selected = self._selected_adapter()
        self.adapter_combo.setEnabled(editable and bool(self.adapters))
        self.band_combo.setEnabled(editable)
        self.refresh_button.setEnabled(editable)
        self.ssid_input.setEnabled(editable)
        self.password_input.setEnabled(editable)
        self.toggle_password_btn.setEnabled(editable)
        self.input_container.setEnabled(editable)
        _set_dynamic_property(self.input_container, "focused",
                              self.input_container.isEnabled() and self.password_input.hasFocus())
        if not busy:
            self.start_button.setText("关闭热点" if running else "开启热点")
        self.start_button.setEnabled(not busy and (running or (selected is not None and not selected.is_uplink)))
        if hasattr(self, "toggle_action"):
            self.toggle_action.setEnabled(not busy)
        self._update_adapter_hint()

    def _update_adapter_hint(self):
        if self.is_processing:
            if self._task_action == "start":
                self._set_adapter_hint("正在按所选频段设置并重新加载热点网卡驱动，随后会独立扫描实测频段；请稍候…", "warning")
            else:
                self._set_adapter_hint("正在停止热点，请稍候…", "warning")
            return
        if self._adapters_error:
            self._set_adapter_hint(f"无法读取网卡：{self._adapters_error}", "error")
            return
        if self.hotspot.is_running:
            selected = next((item for item in self.adapters if item.id == self.hotspot.adapter_id), self._selected_adapter())
            band_text = self._band_description()
            state = f"热点在 {selected.display_name} 上运行" if selected is not None else "热点正在运行"
            hint = state + (f"（{band_text}）" if band_text else "") + "，共享当前网络。"
            if self.hotspot.driver_mode_changed:
                hint += " 已重载网卡驱动并确认频段。"
            if self.hotspot.dns_repaired:
                hint += " 已重置共享服务并修复 DNS。"
            self._set_adapter_hint(hint, "running")
            return
        if not self.adapters:
            self._set_adapter_hint("未找到可用的 Wi-Fi 网卡。请连接 USB Wi-Fi 网卡后点击“刷新网卡”。", "warning")
            return
        selected = self._selected_adapter()
        if selected is None:
            self._set_adapter_hint("请选择用于发射热点的 Wi-Fi 网卡。", "muted")
        elif selected.is_uplink:
            self._set_adapter_hint(
                f"{selected.display_name} 正在用于上网，不能同时发射热点。请选择另一张 Wi-Fi 网卡；如果只有这一张，请改用有线网络上网。",
                "warning",
            )
        else:
            self._set_adapter_hint(f"将使用 {selected.display_name} 发射热点，并共享电脑当前的互联网连接。", "muted")

    def _set_adapter_hint(self, text, tone):
        self.adapter_hint_label.setText(text)
        _set_dynamic_property(self.adapter_hint_label, "tone", tone)

    def _set_status_display(self, state, status_text, title, subtitle):
        """同步状态胶囊、主标题、说明和右侧插画，避免只靠颜色表达状态。"""
        self.status_label.setText(status_text)
        _set_dynamic_property(self.status_label, "state", state)
        self.hero_title_label.setText(title)
        self.hero_subtitle_label.setText(subtitle)
        self.signal_artwork.set_tone(state)

    def _band_description(self):
        """把请求频段与独立扫描结果区分开，没有实测证据时不声称已验证。"""
        labels = {"2.4": "2.4 GHz", "5": "5 GHz", "6": "6 GHz", "auto": "自动频段"}
        requested = labels.get(self.hotspot.band, "")
        actual = labels.get(getattr(self.hotspot, "actual_band", None), "")
        if actual and self.hotspot.band == "auto":
            return f"自动频段，实测 {actual}"
        if actual and actual == requested:
            return f"{actual}，已独立扫描实测确认"
        return requested

    def _sync_hotspot_ui(self, failed=False):
        """把后端状态映射到按钮、托盘动作与状态主视觉。"""
        if self.hotspot.is_running:
            self.start_button.setText("关闭热点")
            _set_dynamic_property(self.start_button, "variant", "danger")
            self.start_button.setIcon(self.svg_to_icon(self.power_off_svg.replace("#FF5252", "#FFFFFF")))
            self.start_button.setIconSize(QSize(19, 19))
            self.toggle_action.setText("关闭热点")
            self.toggle_action.setIcon(self.svg_to_icon(self.power_off_svg))
            self._set_status_display("running", "运行中", "正在共享网络", "热点已开启；可最小化到系统托盘，网络会继续共享。")
        else:
            self.start_button.setText("开启热点")
            _set_dynamic_property(self.start_button, "variant", "primary")
            self.start_button.setIcon(self.svg_to_icon(self.power_on_svg.replace("#4CAF50", "#201504")))
            self.start_button.setIconSize(QSize(19, 19))
            self.toggle_action.setText("开启热点")
            self.toggle_action.setIcon(self.svg_to_icon(self.power_on_svg))
            if failed:
                self._set_status_display("error", "启动失败", "热点未能开启", "请根据刚才的提示检查网卡、频段或凭据，再试一次。")
            else:
                self._set_status_display("idle", "已停止", "热点已停止", "需要共享时，可随时重新开启。")

    def setup_ui(self):
        """构建品牌栏、状态主视觉、热点设置卡片和底部操作区。"""
        central_widget = QWidget()
        central_widget.setObjectName("appRoot")
        self.setCentralWidget(central_widget)
        main_layout = QVBoxLayout(central_widget)
        main_layout.setContentsMargins(24, 15, 24, 12)
        main_layout.setSpacing(0)

        # 品牌栏：沿用应用图标，标题更清晰，版本号不会抢主操作的视觉重心。
        top_bar = QHBoxLayout()
        top_bar.setContentsMargins(0, 0, 0, 0)
        top_bar.setSpacing(10)
        brand_icon_label = QLabel()
        brand_icon_label.setObjectName("brandIcon")
        brand_icon_label.setFixedSize(38, 38)
        brand_icon_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        brand_icon_label.setPixmap(self.icon.pixmap(QSize(38, 38)))
        brand_icon_label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        brand_text_layout = QVBoxLayout()
        brand_text_layout.setContentsMargins(0, 0, 0, 0)
        brand_text_layout.setSpacing(0)
        brand_title = QLabel("LiteWifi")
        brand_title.setObjectName("brandTitle")
        brand_subtitle = QLabel("随手热点 · 网络工具")
        brand_subtitle.setObjectName("brandSubtitle")
        brand_text_layout.addWidget(brand_title)
        brand_text_layout.addWidget(brand_subtitle)
        version_badge = QLabel(f"v{APP_VERSION}")
        version_badge.setObjectName("versionBadge")
        version_badge.setToolTip(f"当前版本 {APP_VERSION}")
        top_bar.addWidget(brand_icon_label)
        top_bar.addLayout(brand_text_layout)
        top_bar.addStretch(1)
        top_bar.addWidget(version_badge, 0, Qt.AlignmentFlag.AlignVCenter)
        main_layout.addLayout(top_bar)
        main_layout.addSpacing(13)

        # 深蓝状态卡：最大的标题直接回答“热点现在是否可用”。
        self.hero_card = QFrame()
        self.hero_card.setObjectName("heroCard")
        hero_layout = QHBoxLayout(self.hero_card)
        hero_layout.setContentsMargins(20, 12, 12, 10)
        hero_layout.setSpacing(8)
        hero_text_layout = QVBoxLayout()
        hero_text_layout.setContentsMargins(0, 0, 0, 0)
        hero_text_layout.setSpacing(2)
        status_row = QHBoxLayout()
        status_row.setContentsMargins(0, 0, 0, 0)
        status_row.setSpacing(0)
        self.status_label = QLabel("未启动")
        self.status_label.setObjectName("statusLabel")
        self.status_label.setProperty("state", "idle")
        self.status_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        status_row.addWidget(self.status_label)
        status_row.addStretch(1)
        self.hero_title_label = QLabel("准备开始共享")
        self.hero_title_label.setObjectName("heroTitle")
        self.hero_subtitle_label = QLabel("配置热点名称与频段，一键共享电脑的互联网连接。")
        self.hero_subtitle_label.setObjectName("heroSubtitle")
        self.hero_subtitle_label.setWordWrap(True)
        hero_text_layout.addLayout(status_row)
        hero_text_layout.addWidget(self.hero_title_label)
        hero_text_layout.addWidget(self.hero_subtitle_label)
        hero_text_layout.addStretch(1)
        self.signal_artwork = SignalArtwork(tone="idle")
        hero_layout.addLayout(hero_text_layout, 1)
        hero_layout.addWidget(self.signal_artwork, 0, Qt.AlignmentFlag.AlignVCenter)
        main_layout.addWidget(self.hero_card)
        main_layout.addSpacing(14)

        # 设置卡片：所有输入项共享一致的标签、高度、间距和焦点反馈。
        control_card = self.create_card()
        control_card.setObjectName("settingsCard")
        shadow = QGraphicsDropShadowEffect(control_card)
        shadow.setBlurRadius(30)
        shadow.setOffset(0, 7)
        shadow.setColor(QColor(15, 23, 42, 28))
        control_card.setGraphicsEffect(shadow)
        control_layout = QVBoxLayout(control_card)
        control_layout.setContentsMargins(20, 16, 20, 18)
        control_layout.setSpacing(0)

        heading_row = QHBoxLayout()
        heading_row.setContentsMargins(0, 0, 0, 0)
        heading_row.setSpacing(8)
        section_title = QLabel("热点设置")
        section_title.setObjectName("sectionTitle")
        section_meta = QLabel("更改在下次开启时生效")
        section_meta.setObjectName("sectionMeta")
        heading_row.addWidget(section_title)
        heading_row.addStretch(1)
        heading_row.addWidget(section_meta, 0, Qt.AlignmentFlag.AlignBottom)
        control_layout.addLayout(heading_row)
        control_layout.addSpacing(10)

        # 热点网卡选择
        adapter_label = QLabel("热点网卡")
        adapter_label.setObjectName("fieldLabel")
        self.adapter_combo = QComboBox()
        self.adapter_combo.setObjectName("adapterCombo")
        self.adapter_combo.setFixedHeight(46)
        self.adapter_combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.adapter_combo.setMinimumContentsLength(18)
        self.adapter_combo.setCursor(Qt.CursorShape.PointingHandCursor)
        self.adapter_combo.setToolTip("选择用于发射热点的 Wi-Fi 网卡；正在提供互联网的网卡不能同时作为热点")
        self.adapter_combo.currentIndexChanged.connect(self.on_adapter_changed)

        self.refresh_button = QPushButton("刷新网卡")
        self.refresh_button.setObjectName("secondaryButton")
        self.refresh_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.refresh_button.setFixedHeight(46)
        self.refresh_button.setMinimumWidth(88)
        self.refresh_button.setToolTip("重新读取当前可用的 Wi-Fi 网卡")
        self.refresh_button.clicked.connect(self.on_refresh_clicked)

        adapter_row = QHBoxLayout()
        adapter_row.setContentsMargins(0, 0, 0, 0)
        adapter_row.setSpacing(8)
        adapter_row.addWidget(self.adapter_combo, 1)
        adapter_row.addWidget(self.refresh_button)

        self.adapter_hint_label = QLabel("正在读取 Wi-Fi 网卡…")
        self.adapter_hint_label.setObjectName("adapterHint")
        self.adapter_hint_label.setWordWrap(True)

        adapter_section = QWidget()
        adapter_section_layout = QVBoxLayout(adapter_section)
        adapter_section_layout.setContentsMargins(0, 0, 0, 0)
        adapter_section_layout.setSpacing(5)
        adapter_section_layout.addWidget(adapter_label)
        adapter_section_layout.addLayout(adapter_row)
        adapter_section_layout.addSpacing(1)
        adapter_section_layout.addWidget(self.adapter_hint_label)
        control_layout.addWidget(adapter_section)
        control_layout.addSpacing(11)

        # 热点频段选择
        band_label = QLabel("热点频段")
        band_label.setObjectName("fieldLabel")

        self.band_combo = QComboBox()
        self.band_combo.setObjectName("bandCombo")
        self.band_combo.setFixedHeight(46)
        self.band_combo.setCursor(Qt.CursorShape.PointingHandCursor)
        self.band_combo.addItem("5 GHz（推荐）", "5")
        self.band_combo.addItem("自动（由 Windows 选择）", "auto")
        self.band_combo.addItem("2.4 GHz（兼容性更好）", "2.4")
        self.band_combo.setToolTip(
            "5 GHz 更快、干扰更少。选择固定的 5 GHz 或 2.4 GHz 时，LiteWifi 会切换热点网卡的驱动频段模式，"
            "并重新加载驱动（重启该网卡，通常需要十几到二十余秒），再用另一张 Wi-Fi 网卡实测确认实际频段；"
            "不支持 5 GHz 热点时请改选 2.4 GHz。"
        )
        self.band_combo.currentIndexChanged.connect(self.on_band_changed)

        band_section = QWidget()
        band_section_layout = QVBoxLayout(band_section)
        band_section_layout.setContentsMargins(0, 0, 0, 0)
        band_section_layout.setSpacing(5)
        band_section_layout.addWidget(band_label)
        band_section_layout.addWidget(self.band_combo)
        control_layout.addWidget(band_section)
        control_layout.addSpacing(11)

        # 凭据输入：名称与密码并排，节省纵向空间并让两项权重一致。
        placeholder_color = QColor("#94A3B8")
        ssid_label = QLabel("热点名称")
        ssid_label.setObjectName("fieldLabel")
        self.ssid_input = QLineEdit()
        self.ssid_input.setObjectName("ssidInput")
        self.ssid_input.setPlaceholderText("输入热点名称")
        self.ssid_input.setFixedHeight(46)
        ssid_palette = self.ssid_input.palette()
        ssid_palette.setColor(QPalette.ColorRole.PlaceholderText, placeholder_color)
        self.ssid_input.setPalette(ssid_palette)
        ssid_section = QWidget()
        ssid_section_layout = QVBoxLayout(ssid_section)
        ssid_section_layout.setContentsMargins(0, 0, 0, 0)
        ssid_section_layout.setSpacing(5)
        ssid_section_layout.addWidget(ssid_label)
        ssid_section_layout.addWidget(self.ssid_input)

        password_label = QLabel("密码")
        password_label.setObjectName("fieldLabel")
        self.input_container = QWidget()
        self.input_container.setObjectName("inputContainer")
        self.input_container.setFixedHeight(46)
        self.input_container.setProperty("focused", False)
        password_layout = QHBoxLayout(self.input_container)
        password_layout.setContentsMargins(0, 0, 0, 0)
        password_layout.setSpacing(0)
        self.password_input = QLineEdit()
        self.password_input.setPlaceholderText("至少 8 位")
        self.password_input.setEchoMode(QLineEdit.EchoMode.Password)
        self.password_input.setObjectName("passwordInput")
        self.password_input.setFixedHeight(44)
        password_palette = self.password_input.palette()
        password_palette.setColor(QPalette.ColorRole.PlaceholderText, placeholder_color)
        self.password_input.setPalette(password_palette)
        self.password_input.textChanged.connect(self.update_password_visibility_button)
        self.password_input.focusInEvent = self.password_focus_in
        self.password_input.focusOutEvent = self.password_focus_out

        self.toggle_password_btn = QPushButton()
        self.toggle_password_btn.setObjectName("togglePasswordButton")
        self.toggle_password_btn.setCheckable(True)
        self.toggle_password_btn.setFixedSize(44, 44)
        self.toggle_password_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.toggle_password_btn.clicked.connect(self.toggle_password_visibility)
        self.toggle_password_btn.hide()
        self.toggle_password_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.toggle_password_btn.setIcon(self.svg_to_icon(self.eye_closed_svg))
        self.toggle_password_btn.setIconSize(QSize(20, 20))
        password_layout.addWidget(self.password_input, 1)
        password_layout.addWidget(self.toggle_password_btn)
        password_section = QWidget()
        password_section_layout = QVBoxLayout(password_section)
        password_section_layout.setContentsMargins(0, 0, 0, 0)
        password_section_layout.setSpacing(5)
        password_section_layout.addWidget(password_label)
        password_section_layout.addWidget(self.input_container)

        credentials_row = QHBoxLayout()
        credentials_row.setContentsMargins(0, 0, 0, 0)
        credentials_row.setSpacing(12)
        credentials_row.addWidget(ssid_section, 1)
        credentials_row.addWidget(password_section, 1)
        control_layout.addLayout(credentials_row)
        control_layout.addSpacing(10)

        divider = QFrame()
        divider.setObjectName("divider")
        divider.setFixedHeight(1)
        control_layout.addWidget(divider)
        control_layout.addSpacing(9)

        # 登录自启（只启动应用，不自动开启热点）
        autostart_section = QWidget()
        autostart_section_layout = QVBoxLayout(autostart_section)
        autostart_section_layout.setContentsMargins(0, 0, 0, 0)
        autostart_section_layout.setSpacing(3)
        self.autostart_checkbox = QCheckBox("登录 Windows 后自动启动本工具")
        self.autostart_checkbox.setObjectName("autostartCheckBox")
        self.autostart_checkbox.setCursor(Qt.CursorShape.PointingHandCursor)
        self.autostart_checkbox.setToolTip(
            "为当前 Windows 用户登记登录任务，启用/关闭时由系统任务计划程序处理；"
            "只启动本工具，不会自动开启热点。移动或升级程序路径后需要重新勾选更新。"
        )
        self.autostart_checkbox.toggled.connect(self.on_autostart_toggled)
        self.autostart_hint_label = QLabel("正在读取开机自启状态…")
        self.autostart_hint_label.setObjectName("autostartHint")
        self.autostart_hint_label.setWordWrap(True)
        autostart_section_layout.addWidget(self.autostart_checkbox)
        autostart_section_layout.addWidget(self.autostart_hint_label)
        control_layout.addWidget(autostart_section)
        control_layout.addSpacing(11)

        # 主操作与次操作等高：暖金色用于开启，红色只用于关闭热点。
        self.start_button = QPushButton("开启热点")
        self.start_button.setObjectName("primaryButton")
        self.start_button.setFixedHeight(46)
        self.start_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.start_button.setIcon(self.svg_to_icon(self.power_on_svg.replace("#4CAF50", "#201504")))
        self.start_button.setIconSize(QSize(19, 19))
        self.start_button.clicked.connect(self.toggle_hotspot)
        self.speed_test_button = QPushButton("网络测速")
        self.speed_test_button.setObjectName("speedTestButton")
        self.speed_test_button.setFixedHeight(46)
        self.speed_test_button.setMinimumWidth(126)
        self.speed_test_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.speed_test_button.setToolTip("测试这台电脑当前的互联网延迟、下载和上传速度；热点运行期间也可以使用。")
        self.speed_test_button.clicked.connect(self.open_speed_test)
        action_row = QHBoxLayout()
        action_row.setContentsMargins(0, 0, 0, 0)
        action_row.setSpacing(10)
        action_row.addWidget(self.start_button, 1)
        action_row.addWidget(self.speed_test_button)
        control_layout.addLayout(action_row)

        main_layout.addWidget(control_card)
        main_layout.addSpacing(9)
        copyright_label = QLabel(
            "© 2024 Soleil · "
            "<a href='https://github.com/kid941005/canwifi' style='color: #64748B; text-decoration: none;'>GitHub</a>"
        )
        copyright_label.setObjectName("copyrightLabel")
        copyright_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        copyright_label.setOpenExternalLinks(True)
        main_layout.addWidget(copyright_label)
        main_layout.addStretch(1)

    def create_card(self) -> QWidget:
        """创建卡片式面板"""
        card = QFrame()
        card.setObjectName("card")
        return card

    def load_settings(self):
        """加载保存的设置"""
        ssid = self.settings.value('ssid', '')
        password = self.settings.value('password', '')
        self.ssid_input.setText(ssid)
        self.password_input.setText(password)
        band = str(self.settings.value("hotspot_band", "5") or "5")
        index = self.band_combo.findData(band)
        if index < 0:
            index = self.band_combo.findData("5")
        if index >= 0:
            self.band_combo.blockSignals(True)
            self.band_combo.setCurrentIndex(index)
            self.band_combo.blockSignals(False)

    def save_settings(self):
        """保存设置"""
        self.settings.setValue('ssid', self.ssid_input.text())
        self.settings.setValue('password', self.password_input.text())
        self.settings.setValue("hotspot_adapter_id", self.adapter_combo.currentData() or "")
        self.settings.setValue("hotspot_band", self.band_combo.currentData() or "auto")

    def showEvent(self, event):
        """窗口显示事件"""
        super().showEvent(event)
        # 只在必要时重绘
        if not self.isActiveWindow():
            self.repaint()

    def activate_from_tray(self):
        """从托盘激活窗口"""
        if self.isMinimized():
            self.showNormal()
        
        # 如果窗口经可见且活跃，则不需要做任何事
        if self.isVisible() and self.isActiveWindow():
            return
        
        # 确保窗口可见
        self.show()
        
        # 设置窗口位置到屏幕中心
        screen = QApplication.primaryScreen().geometry()
        x = (screen.width() - self.width()) // 2
        y = (screen.height() - self.height()) // 2
        self.move(x, y)
        
        # 激活窗口
        self.activateWindow()
        self.raise_()

    def toggle_password_visibility(self):
        """切换密码可见性"""
        if self.password_input.echoMode() == QLineEdit.EchoMode.Password:
            self.password_input.setEchoMode(QLineEdit.EchoMode.Normal)
            self.toggle_password_btn.setIcon(self.svg_to_icon(self.eye_open_svg))
        else:
            self.password_input.setEchoMode(QLineEdit.EchoMode.Password)
            self.toggle_password_btn.setIcon(self.svg_to_icon(self.eye_closed_svg))
        # 点击后让输入框重新获得焦点
        self.password_input.setFocus()

    def svg_to_icon(self, svg_data, size=24):
        """将SVG数据转换为QIcon"""
        if not hasattr(self, '_icon_cache'):
            self._icon_cache = {}
        
        # 使用SVG数据作为缓存键
        cache_key = hash(svg_data)
        if cache_key in self._icon_cache:
            return self._icon_cache[cache_key]
        
        svg_bytes = svg_data.encode('utf-8')
        svg_base64 = base64.b64encode(svg_bytes).decode('utf-8')
        icon = QIcon()
        icon.addPixmap(QPixmap.fromImage(QImage.fromData(base64.b64decode(svg_base64))))
        
        # 缓存图标
        self._icon_cache[cache_key] = icon
        return icon

    def update_password_visibility_button(self):
        """根据密码输入框的状态更新显示/隐藏按钮的可见性"""
        if self.password_input.text() and self.password_input.hasFocus():
            self.toggle_password_btn.show()
        else:
            self.toggle_password_btn.hide()
            # 如果隐藏按钮时密码是可见的，将其切换回隐藏状态
            if self.password_input.echoMode() == QLineEdit.EchoMode.Normal:
                self.password_input.setEchoMode(QLineEdit.EchoMode.Password)
                self.toggle_password_btn.setIcon(self.svg_to_icon(self.eye_closed_svg))

    def password_focus_in(self, event):
        """密码输入框获得焦点时的处理"""
        QLineEdit.focusInEvent(self.password_input, event)
        _set_dynamic_property(self.input_container, "focused", True)
        if self.password_input.text():
            self.toggle_password_btn.show()

    def password_focus_out(self, event):
        """密码输入框失去焦点时的处理"""
        QLineEdit.focusOutEvent(self.password_input, event)
        _set_dynamic_property(self.input_container, "focused", False)
        # 检查新的焦点是否是显示/隐藏按钮
        if QApplication.focusWidget() != self.toggle_password_btn:
            # 延迟隐藏按钮，以便点击按钮时能够正常工作
            QTimer.singleShot(200, self.delayed_hide_button)

    def delayed_hide_button(self):
        """延迟隐藏密码可见性按钮"""
        # 检查密码输入框是否真的失去了焦点
        if not self.password_input.hasFocus() and not self.toggle_password_btn.isDown():
            self.toggle_password_btn.hide()
            # 确保密码在失去焦点时恢复隐藏状态
            if self.password_input.echoMode() == QLineEdit.EchoMode.Normal:
                self.password_input.setEchoMode(QLineEdit.EchoMode.Password)
                self.toggle_password_btn.setIcon(self.svg_to_icon(self.eye_closed_svg))
