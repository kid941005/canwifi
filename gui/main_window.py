from PyQt6.QtWidgets import (QMainWindow, QWidget, QVBoxLayout, QHBoxLayout,
                            QPushButton, QLabel, QLineEdit, QMessageBox, QFrame,
                            QSystemTrayIcon, QMenu, QApplication, QComboBox, QCheckBox,
                            QGraphicsDropShadowEffect, QScrollArea)
from PyQt6.QtCore import Qt, QSettings, QTimer, QSize, QThread, pyqtSignal, QRect
from PyQt6.QtGui import QIcon, QAction, QPainter, QColor, QPixmap, QImage, QFont, QPalette, QCursor
import os
import sys
import threading
import time
from core.hotspot import (
    HighImpactAction, HighImpactRecoveryAuthorization, HighImpactRecoveryRequired,
    HotspotError, HotspotManager, normalize_mac_address,
)
from core import autostart
from core.preflight import (
    CheckState, PreflightCheck, PreflightReport, PreflightNotReady, run_preflight_self_check,
)
from core.secure_store import SecretStoreError, is_protected_secret, protect_secret, unprotect_secret
from core.version import APP_TITLE, APP_VERSION
from gui.styles import MAIN_STYLE
from gui.speedtest_dialog import SpeedTestDialog
from gui.widgets import SignalArtwork

_DNS_RECHECK_INTERVAL_MS = 15000

class HotspotWorker(QThread):
    """在后台线程调用同步 WinRT 接口，避免启动/停止时卡住界面。"""

    succeeded = pyqtSignal()
    failed = pyqtSignal(str)
    recovery_required = pyqtSignal(str, str)

    def __init__(self, manager, action, ssid="", passphrase="", adapter_id=None, band=None, ssid_24=None, custom_mac=None, recovery_authorization=None):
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

    def run(self):
        try:
            if self.action == "start":
                try:
                    report = run_preflight_self_check(self.adapter_id)
                except Exception as exc:
                    self.failed.emit(f"启动前自测过程出错（{type(exc).__name__}），热点未启动。请重新打开 canwifi 后再试。")
                    return
                if not report.ready:
                    raise PreflightNotReady(report)
                if self.recovery_authorization is None:
                    self.manager.create_hotspot(self.ssid, self.passphrase, self.adapter_id, self.band, self.ssid_24, self.custom_mac)
                else:
                    self.manager.create_hotspot(
                        self.ssid, self.passphrase, self.adapter_id, self.band, self.ssid_24, self.custom_mac,
                        recovery_authorization=self.recovery_authorization,
                    )
            else:
                self.manager.stop_hotspot()
        except HighImpactRecoveryRequired as exc:
            action = getattr(exc, "action", None)
            if action is None:
                self.failed.emit(str(exc) or exc.__class__.__name__)
            else:
                self.recovery_required.emit(action.value, str(exc) or exc.__class__.__name__)
        except Exception as exc:
            self.failed.emit(str(exc) or exc.__class__.__name__)
        else:
            self.succeeded.emit()

class PreflightWorker(QThread):
    """在后台执行只读自测；按钮主动触发的报告仅供查看，不改变热点状态。"""

    checked = pyqtSignal(object)

    def __init__(self, adapter_id=None):
        super().__init__()
        self.adapter_id = adapter_id

    def run(self):
        try:
            report = run_preflight_self_check(self.adapter_id)
        except Exception as exc:
            report = PreflightReport((PreflightCheck(
                "运行前置自测", CheckState.FAIL,
                f"自测过程出错（{type(exc).__name__}），无法确认当前状态。",
                "重新打开 canwifi 后再试；若反复出现，请重新解压完整发行包并确认以管理员身份运行。",
            ),))
        self.checked.emit(report)

class DnsProbeWorker(QThread):
    """启动成功后只读检查热点网关的 DNS 代理，不参与启动或自动修复。"""

    checked = pyqtSignal(int, bool)

    def __init__(self, manager, generation):
        super().__init__()
        self.manager = manager
        self.generation = generation
        self._cancel_event = threading.Event()

    def cancel(self):
        self._cancel_event.set()

    def run(self):
        try:
            ok = bool(self.manager.probe_gateway_dns(self._cancel_event))
        except Exception:
            ok = False
        if not self._cancel_event.is_set():
            self.checked.emit(self.generation, ok)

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
        # 源码运行时按项目根目录定位，不依赖启动时的工作目录。
        base_path = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base_path, relative_path)


def _startup_trace_path():
    """启动阶段日志只存耗时和结果；路径不可用时禁用记录，不影响启动。"""
    base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    if not base:
        return None
    return os.path.join(base, "canwifi", "logs", "startup.jsonl")


def _ssid_exceeds_utf8_limit(ssid: str) -> bool:
    """Windows 热点 SSID 的上限是 32 个 UTF-8 字节，而非 32 个字符。"""
    try:
        return len(ssid.encode("utf-8")) > 32
    except UnicodeEncodeError:
        return True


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
        self.hotspot = HotspotManager(trace_path=_startup_trace_path())
        self.is_processing = False
        self.adapters = []
        self._adapters_error = None
        self._worker = None
        self._task_action = None
        self._task_succeeded = False
        self._last_start_request = None
        self._recovery_prompt_message = None
        self._preflight_worker = None
        self._preflight_busy = False
        self.last_preflight_report = None
        self._dns_probe_workers = set()
        self._dns_probe_generation = 0
        self._dns_check_state = "idle"
        self._dns_recheck_timer = QTimer(self)
        self._dns_recheck_timer.setSingleShot(True)
        self._dns_recheck_timer.timeout.connect(self._recheck_dns_probe)
        self._autostart_worker = None
        self._autostart_status = None
        self._autostart_busy = False
        self._autostart_requested = None
        self._autostart_error = None
        self._speedtest_dialog = None
        self._close_retry_needed = False
        self._stopping_custom_mac = False
        self._quitting = False
        self._quit_worker = None
        self._quit_error = None
        self._credential_load_error = None
        self._settings_save_error = None
        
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
        
        # 与主窗口共用同一 SVG→QIcon 转换与缓存，避免两套实现。
        def svg_to_icon(svg_data, size=24):
            return self.svg_to_icon(svg_data, size)
        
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

    @property
    def _close_retry_needed(self) -> bool:
        """兼容只读视图；是否仍需清理只由热点生命周期决定。"""
        lifecycle = getattr(self.hotspot, "lifecycle", None)
        return bool(lifecycle is not None and lifecycle.cleanup_pending)

    @_close_retry_needed.setter
    def _close_retry_needed(self, value: bool) -> None:
        # 旧代码/单测可能以赋值标记清理未完成；统一映射回后端状态，不保留第二份真相。
        if value and getattr(self.hotspot, "is_running", False) and not self._close_retry_needed:
            if hasattr(self.hotspot, "pending_cleanup"):
                self.hotspot.pending_cleanup = True

    def closeEvent(self, event):
        """处理窗口关闭事件"""
        event.ignore()  # 忽略关闭事件
        # 隐藏到托盘就持久化未启动的编辑，不必等到真正开启热点。
        if not self.save_settings():
            QMessageBox.warning(self, "保存设置失败", self._settings_save_error or "无法安全保存热点密码。")
        self.hide()     # 隐藏窗口
        self.tray_icon.showMessage(
            APP_TITLE,
            "已最小化到系统托盘，双击图标可以重新打开窗口。",
            QSystemTrayIcon.MessageIcon.Information,
            2000
        )

    def quit_application(self):
        """退出应用程序；停止热点与还原网卡放到后台线程，避免界面无响应。"""
        if self._quitting:
            return
        if self.is_processing:
            QMessageBox.information(self, "请稍候", "热点操作正在进行中，请等待完成后再退出。")
            return
        if self._preflight_busy:
            QMessageBox.information(self, "请稍候", "启动前自测正在进行中，请等待结果后再退出。")
            return
        if self._autostart_busy:
            QMessageBox.information(self, "请稍候", "开机自启设置正在进行中，请等待完成后再退出。")
            return
        if self._speedtest_dialog is not None and self._speedtest_dialog.is_testing:
            QMessageBox.information(self, "请稍候", "网络测速正在进行中，请先点击“停止测速”或等待测速完成后再退出。")
            return

        if not self.save_settings():
            QMessageBox.warning(self, "保存设置失败", self._settings_save_error or "无法安全保存热点密码。")
        if self.hotspot.is_running:
            if getattr(self.hotspot, "pending_cleanup_after_start_timeout", False):
                # 启动超时且停止接口无响应时，热点的真实状态已无法通过 WinRT 确认。
                # 再点“退出”只会再次卡在 30 秒停止调用上，因此给出明确的驱动恢复指引，
                # 由用户确认后直接退出；不会把这次退出说成热点已关闭。
                reply = QMessageBox.question(
                    self,
                    "确认退出",
                    "上一次启动热点超时，且 Windows 停止接口未响应，当前无法确认热点状态。\n"
                    "是否仍然退出本工具？退出后请重新插拔 USB 无线网卡或重启电脑，再重新打开本工具。"
                    "（也可以留在界面点击“重试关闭热点”再试一次。）",
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                )
                if reply != QMessageBox.StandardButton.Yes:
                    return
                self._finish_quit()
                return
            reply = QMessageBox.question(
                self,
                "确认退出",
                "热点正在运行中，是否确认退出？退出将同时关闭热点。",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No
            )
            if reply != QMessageBox.StandardButton.Yes:
                return
            self._begin_quit_shutdown()
            return

        self._finish_quit()

    def _begin_quit_shutdown(self):
        """后台停止热点；成功后才退出，失败则留在界面中供用户重试。"""
        self._quitting = True
        self._quit_error = None
        self._invalidate_dns_probe()
        self.start_button.setText("正在退出…")
        self._set_status_display("busy", "正在退出", "正在关闭热点", "停止热点并还原网卡设置后会自动退出，请稍候。")
        self._update_controls()
        worker = HotspotWorker(self.hotspot, "stop")
        worker.succeeded.connect(self._on_quit_stop_succeeded)
        worker.failed.connect(self._on_quit_stop_failed)
        worker.finished.connect(self._on_quit_worker_finished)
        self._quit_worker = worker
        worker.start()

    def _on_quit_stop_succeeded(self):
        self._sync_hotspot_ui()

    def _on_quit_stop_failed(self, message):
        self._quit_error = message or "未知错误"

    def _on_quit_worker_finished(self):
        worker = self._quit_worker
        self._quit_worker = None
        if worker is not None:
            worker.deleteLater()
        self._quitting = False
        error = self._quit_error
        self._quit_error = None
        if error is None:
            self._finish_quit()
            return
        self._close_retry_needed = bool(self.hotspot.is_running)
        self._sync_hotspot_ui(failed=not self.hotspot.is_running)
        self._update_controls()
        QMessageBox.warning(self, "无法退出", f"停止热点失败，程序未退出：\n{error}")

    def _finish_quit(self):
        # 确保托盘图标被移除
        # 取消后最多等当前一次 UDP 接收超时结束，避免销毁仍在运行的 QThread。
        workers = list(self._dns_probe_workers)
        for worker in workers:
            worker.cancel()
        deadline = time.monotonic() + 1.5
        for worker in workers:
            remaining = max(0.0, deadline - time.monotonic())
            if worker.isRunning():
                worker.wait(max(1, int(remaining * 1000)))
        self.tray_icon.setVisible(False)
        QApplication.quit()

    def open_speed_test(self):
        """打开或激活唯一的测速面板；重复打开不会新建多个测速线程。"""
        if self._quitting:
            return
        if self._speedtest_dialog is None:
            self._speedtest_dialog = SpeedTestDialog(self)
        self._speedtest_dialog.show()
        self._speedtest_dialog.raise_()
        self._speedtest_dialog.activateWindow()

    def toggle_hotspot(self):
        """从按钮或托盘发起启动/停止；WinRT 调用在后台线程执行。"""
        if self.is_processing or self._quitting:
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
            if len(ssid.strip()) < 1:
                QMessageBox.warning(self, "输入有误", "请输入热点名称。")
                return
            if _ssid_exceeds_utf8_limit(ssid):
                QMessageBox.warning(self, "输入有误", "热点名称的 UTF-8 编码不能超过 32 个字节（中文通常每个字占 3 个字节）。")
                self.ssid_input.setFocus()
                return
            separate_names = self.separate_ssid_checkbox.isChecked()
            ssid_24 = self.ssid_24_input.text() if separate_names else None
            if ssid_24 is not None and len(ssid_24.strip()) < 1:
                QMessageBox.warning(self, "输入有误", "请输入 2.4 GHz 热点名称。")
                return
            if ssid_24 is not None and _ssid_exceeds_utf8_limit(ssid_24):
                QMessageBox.warning(self, "输入有误", "2.4 GHz 热点名称的 UTF-8 编码不能超过 32 个字节（中文通常每个字占 3 个字节）。")
                self.ssid_24_input.setFocus()
                return
            if ssid_24 is not None and ssid_24 == ssid:
                QMessageBox.warning(self, "输入有误", "5 GHz 与 2.4 GHz 热点名称不能相同；请为其中一个频段使用不同的名称。")
                return
            if (len(passphrase) < 8 or len(passphrase) > 63 or
                    not passphrase.isascii() or not passphrase.isprintable()):
                QMessageBox.warning(self, "输入有误", "热点密码须为 8–63 位英文字母、数字或英文符号。")
                return

            custom_mac = None
            if self.custom_mac_checkbox.isChecked():
                try:
                    custom_mac = normalize_mac_address(self.mac_input.text())
                except HotspotError as exc:
                    QMessageBox.warning(self, "输入有误", str(exc))
                    self.mac_input.setFocus()
                    self.mac_input.selectAll()
                    return
                # 在界面里显示规范化地址；后端仍会再次校验。
                self.mac_input.setText(custom_mac)
            recovery_authorization = None
            if (getattr(adapter, "legacy_only", False) is not True
                    and getattr(self.hotspot, "_ics_repair_pending", False) is True
                    and getattr(self.hotspot, "_ics_preflight_done", False) is False):
                answer = QMessageBox.question(
                    self, "需要单独授权",
                    "上次后台 DNS 检查未通过。本次启动前可以重置一次 Windows 互联网连接共享（ICS）服务，"
                    "但这可能短暂影响本机已有的共享连接，需要你单独授权。\n\n"
                    "是否授权本次仅重置一次？选择“否”仍会尝试启动热点，但不会重置共享服务。",
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                    QMessageBox.StandardButton.No,
                )
                if answer == QMessageBox.StandardButton.Yes:
                    recovery_authorization = HighImpactRecoveryAuthorization(HighImpactAction.RESET_SHARED_ACCESS)
            if recovery_authorization is None:
                self._start_task("start", ssid, passphrase, adapter.id, self.band_combo.currentData() or "auto", ssid_24, custom_mac)
            else:
                self._start_task("start", ssid, passphrase, adapter.id, self.band_combo.currentData() or "auto", ssid_24, custom_mac,
                                 recovery_authorization=recovery_authorization)
        else:
            self._start_task("stop")

    def _start_task(self, action, ssid=None, passphrase=None, adapter_id=None, band=None, ssid_24=None, custom_mac=None, recovery_authorization=None):
        # 开始新的启停操作时，旧热点上的后台 DNS 结果立即失效；不阻塞用户操作。
        self._invalidate_dns_probe()
        self.is_processing = True
        self._task_action = action
        self._task_succeeded = False
        if action == "start":
            self._last_start_request = {
                "ssid": ssid, "passphrase": passphrase, "adapter_id": adapter_id, "band": band,
                "ssid_24": ssid_24, "custom_mac": custom_mac,
            }
            self._recovery_prompt_message = None
        else:
            self._last_start_request = None
        if action == "start":
            self._close_retry_needed = False
            self._stopping_custom_mac = False
        else:
            # 还原失败时后端会保留管理器状态，可再次点击关闭重试。
            self._stopping_custom_mac = bool(getattr(self.hotspot, "_mac_backup", None))
        if action == "start":
            self.start_button.setText("正在启动热点…")
            selected_for_start = self._selected_adapter()
            if selected_for_start is not None and getattr(selected_for_start, "legacy_only", False):
                subtitle = "正在准备 Windows 旧式 2.4 GHz 热点：电脑 Wi-Fi 会短暂断开，随后恢复上行并启用共享，请稍候。"
            elif band == "auto":
                subtitle = "优先在 5 GHz 启动并实测；驱动未真正切换时会重载所选网卡并重试一次，仍失败才回退到 2.4 GHz，请稍候。"
            else:
                subtitle = "正在设置所选频段和网卡，完成后即可共享网络。"
            self._set_status_display("busy", "正在启动", "正在准备热点", subtitle)
        else:
            self.start_button.setText("正在停止热点…")
            self._set_status_display("busy", "正在停止", "正在关闭热点", "等待 Windows 释放承载网络，请稍候。")
        self._update_controls()

        if recovery_authorization is None:
            worker = HotspotWorker(self.hotspot, action, ssid or "", passphrase or "", adapter_id, band, ssid_24, custom_mac)
        else:
            worker = HotspotWorker(self.hotspot, action, ssid or "", passphrase or "", adapter_id, band, ssid_24, custom_mac,
                                   recovery_authorization=recovery_authorization)
        worker.succeeded.connect(self._on_task_succeeded)
        worker.failed.connect(self._on_task_failed)
        recovery_signal = getattr(worker, "recovery_required", None)
        if recovery_signal is not None:
            recovery_signal.connect(self._on_recovery_required)
        worker.finished.connect(self._on_task_finished)
        self._worker = worker
        worker.start()

    def _on_task_succeeded(self):
        self._task_succeeded = True
        self._close_retry_needed = False
        if self._task_action == "start":
            self._sync_hotspot_ui()
            if not self.save_settings():
                QMessageBox.warning(self, "保存设置失败", self._settings_save_error or "无法安全保存热点密码。")
            adapter = next((item for item in self.adapters if item.id == self.hotspot.adapter_id), None)
            location = adapter.display_name if adapter else "所选网卡"
            band_text = self._band_description()
            if getattr(self.hotspot, "fallback_from", None):
                message = f"5 GHz 启动未成功，已自动回退。热点已在 {location} 上开启（{band_text}）。"
            else:
                message = f"热点已在 {location} 上开启" + (f"（{band_text}）。" if band_text else "。")
            active_ssid = getattr(self.hotspot, "ssid", None)
            if active_ssid:
                message += f"\n当前热点名称：{active_ssid}"
            if self.hotspot.driver_mode_changed:
                message += "\n已按频段调整驱动并重新加载热点网卡"
                message += "，随后独立扫描确认了实际频段。" if getattr(self.hotspot, "actual_band", None) else "。"
            if getattr(self.hotspot, "ics_preflight_repaired", False):
                message += "\n上次后台 DNS 检查未通过，本次启动前已重置 Windows 共享服务。DNS 代理仍将在后台检查。"
            if getattr(self.hotspot, "custom_mac", None):
                actual_bssid = getattr(self.hotspot, "actual_bssid", None)
                if actual_bssid:
                    message += f"\n实测热点 BSSID：{actual_bssid}"
                else:
                    message += "\n已请求自定义热点 MAC，但未获得独立实测的 BSSID。"
            if (not getattr(self.hotspot, "legacy_mode", False)
                    and getattr(self.hotspot, "actual_band", None) is None
                    and getattr(self.hotspot, "effective_band", None) in ("2.4", "5")):
                message += "\n热点已由所选网卡承载；但另一张 Wi-Fi 网卡未能在扫描窗口内发现该热点信标，实际频段未独立确认。"
            if getattr(self.hotspot, "legacy_mode", False):
                message += "\n此网卡使用 Windows 旧式承载网络（仅 2.4 GHz）；上行 Wi-Fi 已恢复，Windows 共享配对已确认；客户端连接和上网尚未验证。"
            else:
                message += "\n已确认热点接口绑定与 Windows 共享配对；客户端连接和上网尚未验证。"
            self.tray_icon.showMessage(
                "WiFi热点已开启", message,
                QSystemTrayIcon.MessageIcon.Information,
                6500
            )
            # 到这里只表示后端启动核验通过（绑定、共享配对；固定频段还有实测），
            # 不等于客户端已经连接或能上网。DNS 检查只作后台诊断，不阻塞界面；
            # 失败也只提示，不自动停热点、不重载网卡、不重置共享服务。
            self._start_dns_probe()
        else:
            self._sync_hotspot_ui()
            stopped_message = "热点服务已停止运行，热点网卡 MAC 设置已还原" if self._stopping_custom_mac else "热点服务已停止运行"
            if getattr(self.hotspot, "stop_used_fallback", False):
                stopped_message += "\nWindows 停止接口报告错误或超时，但已确认热点不再运行。"
            self.tray_icon.showMessage(
                "WiFi热点已关闭",
                stopped_message,
                QSystemTrayIcon.MessageIcon.Information,
                3000
            )
            self._stopping_custom_mac = False

    def _on_task_failed(self, message):
        self._task_succeeded = False
        # 任何失败只要后端仍报告热点/驱动清理待重试，都需要在同一条错误状态上
        # 继续提供“重试关闭热点”；不能仅限主动停止的动作。
        self._close_retry_needed = bool(self.hotspot.is_running)
        self._sync_hotspot_ui(failed=not self.hotspot.is_running)
        title = "启动前自测未通过" if str(message or "").startswith("启动前自测未通过") else "热点操作失败"
        QMessageBox.warning(self, title, message or "未知错误")

    def _on_recovery_required(self, action, message):
        """后台线程只上报需要授权的动作；对话框和重试只在主线程处理。"""
        if self._task_action != "start" or action != HighImpactAction.RESTART_WLAN_SERVICE.value:
            return
        self._recovery_prompt_message = message

    def _on_task_finished(self):
        action = self._task_action
        succeeded = self._task_succeeded
        worker = self._worker
        self._worker = None
        if worker is not None:
            worker.deleteLater()
        self.is_processing = False
        self._task_action = None
        if not succeeded and action == "start" and self._recovery_prompt_message:
            message = self._recovery_prompt_message
            self._recovery_prompt_message = None
            request = self._last_start_request or {}
            self._last_start_request = None
            answer = QMessageBox.question(
                self, "需要单独授权",
                message + "\n\n重启 Windows 无线网络服务会短暂断开当前 Wi-Fi（热点尚未启动），需要你单独授权。"
                "是否授权本次仅重启一次？选择“否”将取消本次启动。",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if answer == QMessageBox.StandardButton.Yes:
                authorization = HighImpactRecoveryAuthorization(HighImpactAction.RESTART_WLAN_SERVICE)
                self._start_task("start", recovery_authorization=authorization, **request)
                return
            self._on_task_failed(message)
            self.refresh_adapters(silent=True)
            return
        self._recovery_prompt_message = None
        self._last_start_request = None
        # 停止后或失败后刷新网卡；启动成功时保持当前选择不变。
        if not succeeded or action == "stop":
            self.refresh_adapters(silent=True)
        else:
            self._update_controls()

    def _invalidate_dns_probe(self, reset_state=True):
        """让当前及所有旧探测结果失效；线程会收到取消信号并自行收尾。"""
        self._dns_recheck_timer.stop()
        self._dns_probe_generation += 1
        if reset_state:
            self._dns_check_state = "idle"
        for worker in list(self._dns_probe_workers):
            worker.cancel()

    def _start_dns_probe(self, recheck=False):
        was_failed = self._dns_check_state == "failed"
        self._invalidate_dns_probe(reset_state=not recheck)
        if (self._quitting or not self.hotspot.is_running
                or getattr(self.hotspot, "legacy_mode", False)):
            return
        generation = self._dns_probe_generation
        worker = DnsProbeWorker(self.hotspot, generation)
        worker.checked.connect(self._on_dns_probe_checked)
        worker.finished.connect(lambda current=worker: self._on_dns_probe_finished(current))
        self._dns_probe_workers.add(worker)
        if not (recheck and was_failed):
            self._dns_check_state = "checking"
        worker.start()
        self._update_adapter_hint()

    def _recheck_dns_probe(self):
        """首次后台检查未通过后，在热点仍运行时只读复查；成功后自动清除告警。"""
        if (self._quitting or not self.hotspot.is_running
                or self._dns_check_state != "failed"):
            return
        self._start_dns_probe(recheck=True)

    def _on_dns_probe_checked(self, generation, ok):
        if generation != self._dns_probe_generation or not self.hotspot.is_running or self._quitting:
            return
        was_failed = self._dns_check_state == "failed"
        self._dns_check_state = "ok" if ok else "failed"
        self._sync_hotspot_ui()
        self._update_adapter_hint()
        if ok:
            self._dns_recheck_timer.stop()
        else:
            self._dns_recheck_timer.start(_DNS_RECHECK_INTERVAL_MS)
        if not ok and not was_failed:
            self.tray_icon.showMessage(
                "热点 DNS 检查未通过",
                "热点仍在运行，但网关 DNS 代理未返回解析结果，连接设备可能无法打开网页。后台会继续只读复查；也可关闭热点后重试。下次启动前会询问是否授权重置 Windows 共享服务，不会自动重置。",
                QSystemTrayIcon.MessageIcon.Warning,
                7000
            )

    def _on_dns_probe_finished(self, worker):
        self._dns_probe_workers.discard(worker)
        worker.deleteLater()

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
                if getattr(adapter, "legacy_only", False):
                    tooltip += "\n此驱动使用 Windows 旧式承载网络，仅支持 2.4 GHz；启动时会临时断开上行 Wi-Fi 并自动恢复共享。"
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
        # 枚举暂时为空（如设备重枚举）时不要清掉之前保存的选择。
        if selected is not None:
            self.settings.setValue("hotspot_adapter_id", selected.id)
        self._sync_legacy_options()
        self._apply_ssid_mode(self.separate_ssid_checkbox.isChecked())
        self._update_controls()
        return True

    def on_refresh_clicked(self):
        if self.is_processing or self._preflight_busy or self.hotspot.is_running:
            return
        self.refresh_adapters()

    def on_adapter_changed(self, _index):
        if self.is_processing or self._preflight_busy or self.hotspot.is_running:
            return
        selected = self._selected_adapter()
        if selected is not None:
            self.settings.setValue("hotspot_adapter_id", selected.id)
        self._sync_legacy_options()
        self._apply_ssid_mode(self.separate_ssid_checkbox.isChecked())
        self._update_controls()

    def on_preflight_clicked(self):
        """手动只读自测；不启动热点，不修改网卡、驱动或服务配置。"""
        if self.is_processing or self._preflight_busy or self._quitting or self.hotspot.is_running:
            return
        adapter = self._selected_adapter()
        if adapter is None:
            QMessageBox.warning(self, "无法自测", "请先选择要检查的热点 Wi-Fi 网卡；若列表为空，请点击“刷新网卡”或插入 USB Wi-Fi 网卡。")
            return
        self._preflight_busy = True
        self.preflight_button.setText("正在自测…")
        worker = PreflightWorker(adapter.id)
        worker.checked.connect(self._on_preflight_checked)
        worker.finished.connect(self._on_preflight_finished)
        self._preflight_worker = worker
        self._update_controls()
        worker.start()

    def _on_preflight_checked(self, report):
        self.last_preflight_report = report
        if report.ready:
            title = "启动前自测：有需注意事项" if report.warnings else "启动前自测通过"
            QMessageBox.information(self, title, report.to_text())
        else:
            QMessageBox.warning(self, "启动前自测未通过", report.to_text())

    def _on_preflight_finished(self):
        worker = self._preflight_worker
        self._preflight_worker = None
        if worker is not None:
            worker.deleteLater()
        self._preflight_busy = False
        self.preflight_button.setText("开始前自测")
        self._update_controls()

    def _sync_legacy_options(self):
        """旧式承载网络只发射 2.4 GHz；禁用 5 GHz 固定项并先改回可用的自动选项。"""
        if not hasattr(self, "band_combo"):
            return
        selected = self._selected_adapter()
        legacy = bool(selected is not None and getattr(selected, "legacy_only", False))
        model = self.band_combo.model()
        index5 = self.band_combo.findData("5")
        if model is not None and index5 >= 0:
            item = model.item(index5)
            if item is not None:
                item.setEnabled(not legacy)
        if legacy and self.band_combo.currentData() == "5":
            auto_index = self.band_combo.findData("auto")
            if auto_index >= 0:
                self.band_combo.blockSignals(True)
                self.band_combo.setCurrentIndex(auto_index)
                self.band_combo.blockSignals(False)
                if not self.is_processing and not self.hotspot.is_running:
                    self.settings.setValue("hotspot_band", "auto")
        if legacy:
            self.band_combo.setToolTip("所选网卡使用 Windows 旧式承载网络，只支持 2.4 GHz；选择“5 GHz 优先”或“仅 2.4 GHz”都会直接创建 2.4 GHz 热点。")
        else:
            self.band_combo.setToolTip(
                "“5 GHz 优先”先在 5 GHz 完整启动并实测；若驱动、启动、DNS 或实际频段校验失败，会清理这次尝试，"
                "再自动改用 2.4 GHz 重新启动。\n仅 5 GHz / 仅 2.4 GHz 不会回退。切换固定频段会调整热点网卡的驱动频段模式"
                "并重载网卡（通常需要十几到二十余秒）。这是单频工作模式，不会同时发射两个频段。"
            )

    def on_band_changed(self, _index):
        if self.is_processing or self.hotspot.is_running:
            return
        selected = self._selected_adapter()
        if selected is not None and getattr(selected, "legacy_only", False) and self.band_combo.currentData() == "5":
            self._sync_legacy_options()
        self.settings.setValue("hotspot_band", self.band_combo.currentData() or "auto")

    def on_separate_ssid_toggled(self, checked):
        """切换独立名称设置；运行期间由 _update_controls 禁用，不中途改热点。"""
        if self.is_processing or self.hotspot.is_running:
            return
        self._apply_ssid_mode(bool(checked))
        self.settings.setValue("hotspot_separate_ssids", bool(checked))

    def _apply_ssid_mode(self, separate):
        separate = bool(separate)
        selected = self._selected_adapter()
        legacy = bool(selected is not None and getattr(selected, "legacy_only", False))
        if separate and legacy:
            self.ssid_label.setText("5 GHz 热点名称（旧式网卡不使用）")
            self.ssid_input.setPlaceholderText("旧式 2.4 GHz 热点使用下方名称")
            self.ssid_input.setToolTip("所选网卡只有旧式 2.4 GHz 承载网络，实际广播下方填写的 2.4 GHz 名称。")
        elif separate:
            self.ssid_label.setText("5 GHz 热点名称")
            self.ssid_input.setPlaceholderText("输入 5 GHz 热点名称")
            self.ssid_input.setToolTip("自动回退到 2.4 GHz 时会改用下方的 2.4 GHz 名称。")
        else:
            self.ssid_label.setText("热点名称")
            self.ssid_input.setPlaceholderText("输入热点名称")
            self.ssid_input.setToolTip("所选网卡使用旧式承载网络时，会使用此名称发射 2.4 GHz 热点。" if legacy else "")
        self.ssid_24_section.setVisible(separate)
        # 独立的 2.4 GHz 名称多一行；不使用可滚动表单，窗口随内容增高。
        self._apply_window_height()

    def on_custom_mac_toggled(self, checked):
        """展开/收起高级 MAC 输入；只在空闲时允许更改，运行中不碰网卡。"""
        if self.is_processing or self.hotspot.is_running:
            self.custom_mac_checkbox.blockSignals(True)
            self.custom_mac_checkbox.setChecked(not checked)
            self.custom_mac_checkbox.blockSignals(False)
            return
        self._apply_mac_mode(bool(checked))
        self._update_controls()
        if checked:
            self.mac_input.setFocus()

    def _available_screen_geometry(self) -> QRect:
        """返回鼠标所在屏幕（找不到时主屏）的可用区域，已排除任务栏。"""
        screen = QApplication.screenAt(QCursor.pos())
        if screen is None:
            screen = self.screen() or QApplication.primaryScreen()
        if screen is None:
            return QRect()
        return screen.availableGeometry()

    def _desired_window_height(self) -> int:
        """按展开的表单内容计算期望高度；窗口只在屏幕容纳得下时采用完整高度。"""
        height = 800 if self.separate_ssid_checkbox.isChecked() else 720
        if self.custom_mac_checkbox.isChecked():
            height += 104
        return height

    def _apply_window_height(self):
        """保持紧凑布局；小屏或高 DPI 下限制窗口高度，由滚动区保证可操作。"""
        desired = self._desired_window_height()
        available = self._available_screen_geometry()
        if available.isValid() and available.height() > 0:
            # 预留约 48 逻辑像素给标题栏/边框，窗口移动到可用区中央后不会越界。
            max_height = max(360, available.height() - 48)
            height = min(desired, max_height)
        else:
            height = desired
        self.setFixedHeight(height)

    def _apply_mac_mode(self, enabled):
        enabled = bool(enabled)
        self.mac_section.setVisible(enabled)
        self.mac_input.setEnabled(enabled and not self.is_processing and not self.hotspot.is_running)
        self.mac_input.setPlaceholderText("例如 02:1A:2B:3C:4D:5E" if enabled else "勾选后填写固定 MAC")
        self._apply_window_height()

    def on_autostart_toggled(self, checked):
        """用户勾选/取消时，后台更新当前用户的任务计划；不操作热点。"""
        if self._autostart_busy:
            return
        if self._quitting:
            self._sync_autostart_widgets()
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
        self.autostart_checkbox.setEnabled(not self._autostart_busy and not self._quitting)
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
        busy = self.is_processing or self._quitting or self._preflight_busy
        running = self.hotspot.is_running
        editable = not busy and not running
        selected = self._selected_adapter()
        self.adapter_combo.setEnabled(editable and bool(self.adapters))
        self.band_combo.setEnabled(editable)
        self.refresh_button.setEnabled(editable)
        self.preflight_button.setEnabled(editable and selected is not None)
        self.ssid_input.setEnabled(editable)
        self.separate_ssid_checkbox.setEnabled(editable)
        self.ssid_24_input.setEnabled(editable)
        self.custom_mac_checkbox.setEnabled(editable)
        self.mac_input.setEnabled(editable and self.custom_mac_checkbox.isChecked())
        self.password_input.setEnabled(editable)
        self.toggle_password_btn.setEnabled(editable)
        self.input_container.setEnabled(editable)
        _set_dynamic_property(self.input_container, "focused",
                              self.input_container.isEnabled() and self.password_input.hasFocus())
        if not busy:
            if running and self._close_retry_needed:
                self.start_button.setText("重试关闭热点")
            else:
                self.start_button.setText("关闭热点" if running else "开启热点")
        legacy_mac_conflict = bool(selected is not None and getattr(selected, "legacy_only", False) and self.custom_mac_checkbox.isChecked())
        can_start = not busy and (running or (selected is not None and not selected.is_uplink and not legacy_mac_conflict))
        self.start_button.setEnabled(can_start)
        if hasattr(self, "toggle_action"):
            # 托盘菜单与主按钮共用完全相同的可用性判定。
            self.toggle_action.setEnabled(can_start)
        self._update_adapter_hint()

    def _update_adapter_hint(self):
        if self._preflight_busy:
            self._set_adapter_hint("正在检查管理员权限、Wi-Fi 网卡、驱动端点和互联网上行（只读，不会修改任何设置）…", "warning")
            return
        if self._quitting:
            self._set_adapter_hint("正在停止热点并还原网卡设置，完成后会自动退出，请稍候…", "warning")
            return
        if self.is_processing:
            if self._task_action == "start":
                selected_for_legacy = self._selected_adapter()
                if selected_for_legacy is not None and getattr(selected_for_legacy, "legacy_only", False):
                    text = "正在准备 Windows 旧式 2.4 GHz 热点：电脑 Wi-Fi 会短暂断开，随后自动恢复上行并启用共享，请稍候…"
                elif (self.band_combo.currentData() or "auto") == "auto":
                    text = "正在设置网卡并优先尝试 5 GHz；失败会自动清理并回退到 2.4 GHz，请稍候…"
                else:
                    text = "正在按所选频段设置并重新加载热点网卡驱动，随后会独立扫描实测频段；请稍候…"
                self._set_adapter_hint(text, "warning")
            else:
                self._set_adapter_hint("正在停止热点，请稍候…", "warning")
            return
        if self._adapters_error:
            self._set_adapter_hint(f"无法读取网卡：{self._adapters_error}", "error")
            return
        if self.hotspot.is_running:
            if self._close_retry_needed:
                if getattr(self.hotspot, "pending_cleanup_after_start_timeout", False):
                    self._set_adapter_hint(
                        "启动超时且 Windows 停止接口未响应，USB 无线网卡驱动可能已被重置或卡住。"
                        "请重新插拔该网卡或重启电脑；重启后再次打开本工具即可（不会保留待清理状态）。"
                        "也可以从托盘菜单退出后再重试。",
                        "error",
                    )
                else:
                    self._set_adapter_hint("关闭操作未完成。请根据刚才的错误提示处理后，再次点击“重试关闭热点”完成清理并还原热点网卡设置。", "error")
                return
            selected = next((item for item in self.adapters if item.id == self.hotspot.adapter_id), self._selected_adapter())
            band_text = self._band_description()
            state = f"热点在 {selected.display_name} 上运行" if selected is not None else "热点正在运行"
            fallback_from = getattr(self.hotspot, "fallback_from", None)
            if fallback_from:
                hint = "5 GHz 启动未成功，已自动回退。" + state + (f"（{band_text}）" if band_text else "") + "，已确认 Windows 共享配对；客户端连接和上网尚未验证。"
                reason = (getattr(self.hotspot, "fallback_reason", "") or "").strip()
                tooltip = f"5 GHz 尝试失败的原因：\n{reason}" if reason else "已从 5 GHz 自动回退到 2.4 GHz。"
                tone = "warning"
            elif getattr(self.hotspot, "legacy_mode", False):
                hint = "此网卡使用 Windows 旧式承载网络（仅 2.4 GHz）。" + state + "，上行 Wi-Fi 已恢复，Windows 共享配对已确认；客户端连接和上网尚未验证。"
                tooltip = "旧式承载网络会先临时停用其他 Wi-Fi 网卡，启动虚拟承载网卡后恢复原 Wi-Fi 并启用 Internet 连接共享。"
                tone = "running"
            else:
                hint = state + (f"（{band_text}）" if band_text else "") + "，已确认 Windows 共享配对；客户端连接和上网尚未验证。"
                tooltip = ""
                tone = "running"
            if self.hotspot.driver_mode_changed and getattr(self.hotspot, "actual_band", None):
                hint += " 已重载网卡驱动并确认频段。"
            unverified_band = (
                not getattr(self.hotspot, "legacy_mode", False)
                and getattr(self.hotspot, "custom_mac", None) is None
                and getattr(self.hotspot, "actual_band", None) is None
                and getattr(self.hotspot, "effective_band", None) in ("2.4", "5")
            )
            if unverified_band:
                hint += " 热点已由所选网卡承载；但另一张 Wi-Fi 网卡未能在扫描窗口内发现信标，实际频段未独立确认，请以连接设备的实际表现为准。"
                tone = "warning"
                note = "WinRT 启动成功且活动热点接口归属已确认；旁路独立扫描只返回了“未发现信标”，并不等于确认错频，因此没有关闭热点、重载网卡或回退。"
                tooltip = (tooltip + "\n" + note) if tooltip else note
            if not getattr(self.hotspot, "legacy_mode", False):
                if self._dns_check_state == "checking":
                    hint += " 正在后台检查热点 DNS 代理…"
                elif self._dns_check_state == "ok":
                    hint += " DNS 代理检查通过。"
                elif self._dns_check_state == "failed":
                    hint += " DNS 代理检查未通过：热点已开启，但网关未能返回解析结果，连接设备可能无法打开网页。后台将继续只读复查；请关闭热点后重试；下次启动前会询问是否授权重置 Windows 共享服务，不会自动重置。"
                    tone = "warning"
                    note = "启动已完成；首轮后台只读检查未得到网关 DNS 的解析结果。热点没有自动关闭，也没有改动网卡或共享服务，随后会定时只读复查。"
                    tooltip = (tooltip + "\n" + note) if tooltip else note
            custom_mac = getattr(self.hotspot, "custom_mac", None)
            if custom_mac:
                actual_bssid = getattr(self.hotspot, "actual_bssid", None)
                if actual_bssid:
                    hint += f" 实测 BSSID：{actual_bssid}。"
                else:
                    hint += f" 已请求自定义 MAC：{custom_mac}；实际 BSSID 未独立实测。"
            self._set_adapter_hint(hint, tone, tooltip)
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
        elif getattr(selected, "legacy_only", False):
            if self.custom_mac_checkbox.isChecked():
                self._set_adapter_hint(
                    "此网卡使用 Windows 旧式承载网络（仅 2.4 GHz），暂不支持自定义热点 MAC。请取消勾选“自定义热点 MAC”后再开启热点。",
                    "warning",
                )
            else:
                self._set_adapter_hint(
                    f"将使用 {selected.display_name} 通过 Windows 旧式承载网络发射 2.4 GHz 热点；启动时会短暂断开电脑 Wi-Fi，随后恢复并共享当前互联网连接。",
                    "muted",
                )
        else:
            self._set_adapter_hint(f"将使用 {selected.display_name} 发射热点，并共享电脑当前的互联网连接。", "muted")

    def _set_adapter_hint(self, text, tone, tooltip=""):
        self.adapter_hint_label.setText(text)
        self.adapter_hint_label.setToolTip(tooltip)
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
        labels = {"2.4": "2.4 GHz", "5": "5 GHz", "6": "6 GHz"}
        requested = self.hotspot.band
        actual = labels.get(getattr(self.hotspot, "actual_band", None), "")
        effective = getattr(self.hotspot, "effective_band", None)
        if getattr(self.hotspot, "legacy_mode", False):
            return "2.4 GHz（旧式承载网络）" + ("，已独立扫描实测确认" if actual == "2.4" else "")
        if requested == "auto":
            if actual:
                return f"{actual}，已独立扫描实测确认"
            if getattr(self.hotspot, "fallback_from", None):
                return "已回退到 2.4 GHz，未独立实测确认"
            if effective == "5":
                return "5 GHz（优先），未独立实测确认"
            return "5 GHz 优先（失败回退 2.4 GHz）"
        requested_label = labels.get(requested, "")
        if actual and actual == requested_label:
            return f"{actual}，已独立扫描实测确认"
        if requested_label and effective == requested:
            return f"{requested_label}，未独立实测确认"
        return requested_label

    def _sync_hotspot_ui(self, failed=False):
        """把后端状态映射到按钮、托盘动作与状态主视觉。"""
        if self.hotspot.is_running:
            self.start_button.setText("重试关闭热点" if self._close_retry_needed else "关闭热点")
            _set_dynamic_property(self.start_button, "variant", "danger")
            self.start_button.setIcon(self.svg_to_icon(self.power_off_svg.replace("#FF5252", "#FFFFFF")))
            self.start_button.setIconSize(QSize(19, 19))
            self.toggle_action.setText("重试关闭热点" if self._close_retry_needed else "关闭热点")
            self.toggle_action.setIcon(self.svg_to_icon(self.power_off_svg))
            if self._close_retry_needed:
                if getattr(self.hotspot, "pending_cleanup_after_start_timeout", False):
                    self._set_status_display(
                        "error", "关闭未完成", "热点启停未能确认",
                        "启动超时且 Windows 停止接口未响应，USB 网卡驱动可能已被重置或卡住；"
                        "请拔插该网卡或重启电脑后再试，也可从托盘菜单退出后重开。",
                    )
                else:
                    self._set_status_display("error", "关闭未完成", "热点尚未完全关闭", "驱动或 MAC 设置可能尚未恢复；请根据刚才的提示处理后重试。")
            elif self._dns_check_state == "failed":
                self._set_status_display(
                    "warning", "DNS 异常", "热点已开启，DNS 检查未通过",
                    "热点仍在运行；网关 DNS 代理未返回解析结果，连接设备可能无法打开网页。后台会继续只读复查；也可关闭热点后重试。",
                )
            elif (not getattr(self.hotspot, "legacy_mode", False)
                    and getattr(self.hotspot, "custom_mac", None) is None
                    and getattr(self.hotspot, "actual_band", None) is None
                    and getattr(self.hotspot, "effective_band", None) in ("2.4", "5")):
                if getattr(self.hotspot, "fallback_from", None):
                    self._set_status_display(
                        "warning", "已回退 · 频段未确认", "已请求回退到 2.4 GHz",
                        "5 GHz 尝试失败后已按 2.4 GHz 回退启动；另一张网卡未能独立扫描确认最终频段。",
                    )
                else:
                    requested_label = {"5": "5 GHz", "2.4": "2.4 GHz"}.get(self.hotspot.effective_band, "所选频段")
                    self._set_status_display(
                        "warning", "频段未确认", "热点已开启，实际频段未确认",
                        f"热点已按 {requested_label} 请求启动并由所选网卡承载；另一张网卡未能独立扫描到信标。",
                    )
            elif getattr(self.hotspot, "fallback_from", None):
                actual = {"5": "5 GHz", "2.4": "2.4 GHz"}.get(getattr(self.hotspot, "actual_band", None), "2.4 GHz")
                subtitle = "5 GHz 启动未成功，已自动回退；Windows 共享配对已确认，客户端连接和上网尚未验证，可最小化到系统托盘。"
                if getattr(self.hotspot, "custom_mac", None) and getattr(self.hotspot, "actual_bssid", None):
                    subtitle = f"5 GHz 未成功，已回退；实测 BSSID：{self.hotspot.actual_bssid}。"
                self._set_status_display("warning", "已回退", f"已在 {actual} 上运行", subtitle)
            elif getattr(self.hotspot, "legacy_mode", False):
                subtitle = "旧式承载网络已开启；Windows 共享配对已确认，客户端连接和上网尚未验证，可最小化到系统托盘。"
                self._set_status_display("running", "运行中", "热点已在 2.4 GHz 上运行", subtitle)
            else:
                subtitle = "接口绑定与 Windows 共享配对已确认；客户端连接和上网尚未验证，可最小化到系统托盘。"
                if getattr(self.hotspot, "custom_mac", None) and getattr(self.hotspot, "actual_bssid", None):
                    subtitle = f"实测 BSSID：{self.hotspot.actual_bssid}；Windows 共享配对已确认，客户端连接和上网尚未验证，可最小化到系统托盘。"
                self._set_status_display("running", "运行中", "热点运行中", subtitle)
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
        # 正常屏幕上窗口保持紧凑的完整高度；小屏/高 DPI 时只缩小窗口并允许纵向滚动，
        # 避免底部主操作按钮被标题栏或任务栏挡在屏幕外。
        self.scroll_area = QScrollArea()
        self.scroll_area.setObjectName("contentScroll")
        self.scroll_area.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll_area.setWidgetResizable(True)
        self.scroll_area.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.scroll_area.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.setCentralWidget(self.scroll_area)
        central_widget = QWidget()
        central_widget.setObjectName("appRoot")
        self.scroll_area.setWidget(central_widget)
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
        self.brand_title = QLabel("canwifi")
        self.brand_title.setObjectName("brandTitle")
        brand_subtitle = QLabel("随手热点 · 网络工具")
        brand_subtitle.setObjectName("brandSubtitle")
        brand_text_layout.addWidget(self.brand_title)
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
        self.preflight_button = QPushButton("开始前自测")
        self.preflight_button.setObjectName("preflightLink")
        self.preflight_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.preflight_button.setToolTip("只读检查管理员权限、Wi-Fi 网卡、互联网上行、已有热点与驱动健康状态；不修改任何设置，不开启热点。")
        self.preflight_button.clicked.connect(self.on_preflight_clicked)
        self.adapter_combo = QComboBox()
        self.adapter_combo.setObjectName("adapterCombo")
        self.adapter_combo.setAccessibleName("热点网卡")
        adapter_label.setBuddy(self.adapter_combo)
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
        adapter_heading_row = QHBoxLayout()
        adapter_heading_row.setContentsMargins(0, 0, 0, 0)
        adapter_heading_row.addWidget(adapter_label)
        adapter_heading_row.addStretch(1)
        adapter_heading_row.addWidget(self.preflight_button)
        adapter_section_layout.addLayout(adapter_heading_row)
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
        self.band_combo.setAccessibleName("热点频段")
        band_label.setBuddy(self.band_combo)
        self.band_combo.setFixedHeight(46)
        self.band_combo.setCursor(Qt.CursorShape.PointingHandCursor)
        self.band_combo.addItem("5 GHz 优先（失败回退 2.4 GHz）", "auto")
        self.band_combo.addItem("仅 5 GHz（不回退）", "5")
        self.band_combo.addItem("仅 2.4 GHz（不回退）", "2.4")
        self.band_combo.setToolTip(
            "“5 GHz 优先”先在 5 GHz 完整启动并实测；若驱动、启动或实际频段校验失败，会清理这次尝试，"
            "再自动改用 2.4 GHz 重新启动。\n仅 5 GHz / 仅 2.4 GHz 不会回退。切换固定频段会调整热点网卡的驱动频段模式"
            "并重载网卡（通常需要十几到二十余秒）。这是单频工作模式，不会同时发射两个频段。"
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
        self.ssid_label = QLabel("热点名称")
        self.ssid_label.setObjectName("fieldLabel")
        self.ssid_input = QLineEdit()
        self.ssid_input.setObjectName("ssidInput")
        self.ssid_input.setAccessibleName("热点名称")
        self.ssid_label.setBuddy(self.ssid_input)
        self.ssid_input.setPlaceholderText("输入热点名称")
        self.ssid_input.setFixedHeight(46)
        ssid_palette = self.ssid_input.palette()
        ssid_palette.setColor(QPalette.ColorRole.PlaceholderText, placeholder_color)
        self.ssid_input.setPalette(ssid_palette)
        ssid_section = QWidget()
        ssid_section_layout = QVBoxLayout(ssid_section)
        ssid_section_layout.setContentsMargins(0, 0, 0, 0)
        ssid_section_layout.setSpacing(5)
        ssid_section_layout.addWidget(self.ssid_label)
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
        password_label.setBuddy(self.password_input)
        self.password_input.setAccessibleName("热点密码")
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
        self.toggle_password_btn.setToolTip("显示密码")
        self.toggle_password_btn.setAccessibleName("显示密码")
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
        control_layout.addSpacing(9)

        # 两个频段各用独立名称；仍是单射频单频广播，不暗示两个频段同时发射。
        self.separate_ssid_checkbox = QCheckBox("2.4 GHz 使用单独名称（每次仅广播一个频段）")
        self.separate_ssid_checkbox.setObjectName("separateSsidCheckBox")
        self.separate_ssid_checkbox.setCursor(Qt.CursorShape.PointingHandCursor)
        self.separate_ssid_checkbox.setToolTip(
            "不勾选：所有频段使用同一个热点名称。\n勾选：5 GHz 使用上方名称，2.4 GHz 使用下方名称；两者共用密码。"
            "\n每次只广播成功频段的一个名称，不会同时发射 5 GHz 和 2.4 GHz；自动回退到 2.4 GHz 时使用 2.4 GHz 的名称。"
        )
        self.separate_ssid_checkbox.toggled.connect(self.on_separate_ssid_toggled)

        # 可选高级项：默认收起，不占用已经紧凑的窗口高度。
        mac_tooltip = (
            "只修改所选热点网卡发射的热点（BSSID），不会伪装用于上网的 Wi-Fi 网卡。\n"
            "手动填写一个单播 MAC 地址；Windows 的 Wi-Fi Direct 虚拟热点可能按驱动规则派生为另一个地址。\n"
            "本工具会用另一张 Wi-Fi 网卡独立扫描，只有实测 BSSID 等于输入地址，或等于系统为所选网卡在本次设置后新报告的派生地址，才判定成功。\n"
            "停止或启动失败时会还原热点网卡原 NetworkAddress 并重启该网卡；需要管理员权限，取决于驱动是否支持。"
        )
        self.custom_mac_checkbox = QCheckBox("伪装热点 MAC")
        self.custom_mac_checkbox.setObjectName("customMacCheckBox")
        self.custom_mac_checkbox.setCursor(Qt.CursorShape.PointingHandCursor)
        self.custom_mac_checkbox.setToolTip(mac_tooltip)
        self.custom_mac_checkbox.toggled.connect(self.on_custom_mac_toggled)
        advanced_row = QHBoxLayout()
        advanced_row.setContentsMargins(0, 0, 0, 0)
        advanced_row.setSpacing(8)
        advanced_row.addWidget(self.separate_ssid_checkbox)
        advanced_row.addStretch(1)
        advanced_row.addWidget(self.custom_mac_checkbox)
        control_layout.addLayout(advanced_row)

        self.ssid_24_section = QWidget()
        ssid_24_layout = QVBoxLayout(self.ssid_24_section)
        ssid_24_layout.setContentsMargins(0, 0, 0, 0)
        ssid_24_layout.setSpacing(5)
        ssid_24_label = QLabel("2.4 GHz 热点名称")
        ssid_24_label.setObjectName("fieldLabel")
        self.ssid_24_input = QLineEdit()
        self.ssid_24_input.setObjectName("ssid24Input")
        self.ssid_24_input.setAccessibleName("2.4 GHz 热点名称")
        ssid_24_label.setBuddy(self.ssid_24_input)
        self.ssid_24_input.setPlaceholderText("输入 2.4 GHz 热点名称")
        self.ssid_24_input.setFixedHeight(46)
        ssid_24_palette = self.ssid_24_input.palette()
        ssid_24_palette.setColor(QPalette.ColorRole.PlaceholderText, placeholder_color)
        self.ssid_24_input.setPalette(ssid_24_palette)
        ssid_24_layout.addWidget(ssid_24_label)
        ssid_24_layout.addWidget(self.ssid_24_input)
        self.ssid_24_section.hide()
        control_layout.addSpacing(8)
        control_layout.addWidget(self.ssid_24_section)
        control_layout.addSpacing(10)

        # 热点自身的 MAC：不是上行伪装；实际 BSSID 由后端在启动后独立扫描验证。
        self.mac_section = QWidget()
        mac_section_layout = QVBoxLayout(self.mac_section)
        mac_section_layout.setContentsMargins(0, 0, 0, 10)
        mac_section_layout.setSpacing(5)
        mac_label = QLabel("热点 BSSID / MAC 地址（手动固定）")
        mac_label.setObjectName("fieldLabel")
        self.mac_input = QLineEdit()
        self.mac_input.setObjectName("hotspotMacInput")
        self.mac_input.setAccessibleName("热点 BSSID / MAC 地址（手动固定）")
        mac_label.setBuddy(self.mac_input)
        self.mac_input.setPlaceholderText("例如 02:1A:2B:3C:4D:5E")
        self.mac_input.setFixedHeight(46)
        self.mac_input.setToolTip(mac_tooltip)
        mac_palette = self.mac_input.palette()
        mac_palette.setColor(QPalette.ColorRole.PlaceholderText, placeholder_color)
        self.mac_input.setPalette(mac_palette)
        self.mac_hint_label = QLabel("仅作用于热点 BSSID，不改上行网卡。Windows 可能派生为另一地址，以独立实测为准；停止或启动失败时尝试还原，需管理员权限及驱动支持。")
        self.mac_hint_label.setObjectName("macHint")
        self.mac_hint_label.setWordWrap(True)
        self.mac_hint_label.setToolTip(mac_tooltip)
        mac_section_layout.addWidget(mac_label)
        mac_section_layout.addWidget(self.mac_input)
        mac_section_layout.addWidget(self.mac_hint_label)
        self.mac_section.hide()
        control_layout.addWidget(self.mac_section)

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
        """加载设置；密码用当前 Windows 用户的 DPAPI 解密，并迁移旧版明文。"""
        ssid = self.settings.value('ssid', '')
        stored_passphrase = str(self.settings.value('password', '') or '')
        self.ssid_input.setText(ssid)
        self.ssid_24_input.setText(str(self.settings.value('ssid_24', '') or ''))
        self._credential_load_error = None
        try:
            saved_password = unprotect_secret(stored_passphrase)
        except SecretStoreError as exc:
            saved_password = ""
            self._credential_load_error = str(exc)
            self.password_input.setToolTip(self._credential_load_error)
            self.password_input.setPlaceholderText("无法解密已保存的密码，请重新输入")
        else:
            self.password_input.setToolTip("")
            self.password_input.setPlaceholderText("至少 8 位")
        self.password_input.setText(saved_password)
        # 读取到 1.7.1 及更早版本遗留的明文时立即改为密文；迁移失败仍允许本次使用，
        # 下次保存会再次尝试，且不会用新的明文覆盖原有值。
        if stored_passphrase and saved_password and not is_protected_secret(stored_passphrase):
            try:
                self.settings.setValue('password', protect_secret(saved_password))
            except SecretStoreError as exc:
                self._credential_load_error = str(exc)
                self.password_input.setToolTip(self._credential_load_error)
        band = str(self.settings.value("hotspot_band", "auto") or "auto")
        index = self.band_combo.findData(band)
        if index < 0:
            index = self.band_combo.findData("auto")
        if index >= 0:
            self.band_combo.blockSignals(True)
            self.band_combo.setCurrentIndex(index)
            self.band_combo.blockSignals(False)
        separate = bool(self.settings.value("hotspot_separate_ssids", False, type=bool))
        self.separate_ssid_checkbox.blockSignals(True)
        self.separate_ssid_checkbox.setChecked(separate)
        self.separate_ssid_checkbox.blockSignals(False)
        custom_mac_enabled = bool(self.settings.value("hotspot_custom_mac_enabled", False, type=bool))
        self.custom_mac_checkbox.blockSignals(True)
        self.custom_mac_checkbox.setChecked(custom_mac_enabled)
        self.custom_mac_checkbox.blockSignals(False)
        self.mac_input.setText(str(self.settings.value("hotspot_custom_mac", "") or ""))
        self._apply_ssid_mode(separate)
        self._apply_mac_mode(custom_mac_enabled)

    def save_settings(self) -> bool:
        """保存设置；密码仅以 DPAPI 密文落盘，加密失败不覆盖已保存的值。"""
        self._settings_save_error = None
        self.settings.setValue('ssid', self.ssid_input.text())
        self.settings.setValue('ssid_24', self.ssid_24_input.text())
        self.settings.setValue('hotspot_separate_ssids', self.separate_ssid_checkbox.isChecked())
        try:
            protected_passphrase = protect_secret(self.password_input.text())
        except SecretStoreError as exc:
            self._settings_save_error = str(exc)
            return False
        # 其他设置始终保存；密码仅在成功取得密文后才写入，绝不回退为明文。
        self.settings.setValue('password', protected_passphrase)
        self.settings.setValue("hotspot_adapter_id", self.adapter_combo.currentData() or "")
        self.settings.setValue("hotspot_band", self.band_combo.currentData() or "auto")
        self.settings.setValue("hotspot_custom_mac_enabled", self.custom_mac_checkbox.isChecked())
        self.settings.setValue("hotspot_custom_mac", self.mac_input.text())
        return True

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
        
        # 先按鼠标所在屏幕的可用区域（不含任务栏）收紧高度，再显示并居中。
        self._apply_window_height()
        self.show()
        available = self._available_screen_geometry()
        if available.isValid():
            x = available.x() + max(0, (available.width() - self.width()) // 2)
            y = available.y() + max(0, (available.height() - self.height()) // 2)
            self.move(x, y)
        
        # 激活窗口
        self.activateWindow()
        self.raise_()

    def _sync_password_toggle_visuals(self):
        """让眼睛按钮的勾选态、工具提示和无障碍名称与真实密码可见性一致。"""
        revealed = self.password_input.echoMode() == QLineEdit.EchoMode.Normal
        self.toggle_password_btn.setChecked(revealed)
        label = "隐藏密码" if revealed else "显示密码"
        self.toggle_password_btn.setToolTip(label)
        self.toggle_password_btn.setAccessibleName(label)
        self.toggle_password_btn.setIcon(self.svg_to_icon(self.eye_open_svg if revealed else self.eye_closed_svg))

    def toggle_password_visibility(self):
        """切换密码可见性"""
        if self.password_input.echoMode() == QLineEdit.EchoMode.Password:
            self.password_input.setEchoMode(QLineEdit.EchoMode.Normal)
        else:
            self.password_input.setEchoMode(QLineEdit.EchoMode.Password)
        self._sync_password_toggle_visuals()
        # 点击后让输入框重新获得焦点
        self.password_input.setFocus()

    def svg_to_icon(self, svg_data, size=24):
        """将SVG数据转换为QIcon（无需经 Base64 往返）。"""
        if not hasattr(self, '_icon_cache'):
            self._icon_cache = {}
        cache_key = svg_data
        if cache_key in self._icon_cache:
            return self._icon_cache[cache_key]
        image = QImage.fromData(svg_data.encode('utf-8'))
        icon = QIcon()
        if not image.isNull():
            icon.addPixmap(QPixmap.fromImage(image))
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
                self._sync_password_toggle_visuals()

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
                self._sync_password_toggle_visuals()
