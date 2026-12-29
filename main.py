import sys
import os
from pathlib import Path
from PyQt6.QtWidgets import QApplication, QMessageBox
from PyQt6.QtGui import QIcon
from gui.main_window import MainWindow
from core.hotspot import hotspot_is_active
from core.launcher import MUTEX_NAME, find_legacy_instances, terminate_legacy_instances
from core.version import APP_TITLE
from core.protected_paths import ProtectedPathError, ensure_protected_install_directory
import win32event
import win32api
import winerror
import mmap
import time
from PyQt6.QtCore import QTimer, QThread, pyqtSignal

class ActivationMonitor(QThread):
    """监控其他实例的激活请求"""
    activation_requested = pyqtSignal()

    def __init__(self):
        super().__init__()
        self.running = True

    def run(self):
        try:
            # 创建共享内存
            self.mm = mmap.mmap(-1, 1024, "Global\\WiFiHotspotActivation")
            while self.running:
                # 检查激活信号
                self.mm.seek(0)
                if self.mm.read_byte() == 1:
                    # 重置信号
                    self.mm.seek(0)
                    self.mm.write_byte(0)
                    # 发送激活信号
                    self.activation_requested.emit()
                time.sleep(0.1)
        except Exception as e:
            print(f"Monitor error: {e}")

    def stop(self):
        self.running = False

def send_activation_signal():
    """发送激活信号给现有实例"""
    try:
        mm = mmap.mmap(-1, 1024, "Global\\WiFiHotspotActivation")
        mm.seek(0)
        mm.write_byte(1)
        mm.close()
        return True
    except Exception as e:
        print(f"Send activation error: {e}")
        return False

def get_asset_path(relative_path):
    """获取资源文件的路径"""
    try:
        base_path = sys._MEIPASS
    except Exception:
        base_path = os.path.abspath(".")
    return os.path.join(base_path, relative_path)

def exception_hook(exctype, value, traceback):
    print(f'An exception has occurred: {exctype.__name__}: {value}')
    sys.__excepthook__(exctype, value, traceback)  # 调用默认的异常处理

sys.excepthook = exception_hook

def main():
    app = QApplication(sys.argv)
    # 打包版携带管理员清单，只能从管理员受保护目录运行：防止普通用户替换
    # 主程序、_internal 或原生助手后借高权限启动执行任意代码。
    if getattr(sys, "frozen", False):
        try:
            ensure_protected_install_directory(Path(sys.executable).resolve().parent)
        except ProtectedPathError as exc:
            QMessageBox.critical(None, f'{APP_TITLE} · 安装位置不安全', str(exc))
            return 6
    icon_path = get_asset_path(os.path.join('assets', 'icon.ico'))
    if os.path.exists(icon_path):
        app.setWindowIcon(QIcon(icon_path))

    # 创建一个全局互斥量
    mutex = win32event.CreateMutex(None, False, MUTEX_NAME)
    last_error = win32api.GetLastError()

    if last_error == winerror.ERROR_ALREADY_EXISTS:
        win32api.CloseHandle(mutex)  # 关闭本次打开的互斥量句柄
        mutex = None
        legacy = find_legacy_instances(sys.executable)
        if not legacy:
            # 同一版本已在运行：只激活它，不干预其热点。
            if send_activation_signal():
                time.sleep(0.5)
            return 0

        state = hotspot_is_active()
        if state is True:
            QMessageBox.warning(
                None, f'{APP_TITLE} · 旧版仍在共享热点',
                '检测到旧版 canwifi 正在运行，且热点仍处于开启状态。\n\n'
                '请先在旧版窗口中关闭热点，并从系统托盘退出旧版，然后重新运行本版本。\n'
                '为避免中断正在使用热点的设备，本次没有自动关闭旧版。',
            )
            return 2
        if state is not False:
            QMessageBox.warning(
                None, f'{APP_TITLE} · 检测到旧版',
                '检测到旧版 canwifi 仍在运行，但暂时无法确认它是否正在共享热点。\n\n'
                '请关闭旧版中的热点并从系统托盘退出旧版，然后重新运行本版本。',
            )
            return 3

        # 旧版的同一次发布使用了相同的互斥量，但新程序启动时只会激活旧程序，
        # 导致用户一直看到旧版本。热点已确认关闭时，结束已核对的空闲旧进程，
        # 然后由当前版本自己取得互斥量。热点开启或无法确认时绝不做这一步。
        if not terminate_legacy_instances(legacy):
            QMessageBox.warning(
                None, f'{APP_TITLE} · 无法关闭旧版',
                '检测到旧版 canwifi，但无法自动关闭（可能权限不足或旧版仍在处理操作）。\n\n'
                '请在任务管理器中结束旧版，或从系统托盘退出旧版，然后重新运行本版本。',
            )
            return 4

        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline:
            mutex = win32event.CreateMutex(None, False, MUTEX_NAME)
            if win32api.GetLastError() != winerror.ERROR_ALREADY_EXISTS:
                break
            win32api.CloseHandle(mutex)
            mutex = None
            time.sleep(0.15)
        if mutex is None:
            QMessageBox.warning(
                None, f'{APP_TITLE} · 旧版尚未退出',
                '已请求旧版退出，但它仍未释放单实例锁。请稍等几秒后重新运行本版本；'
                '若仍失败，请从系统托盘退出旧版。',
            )
            return 5

    window = MainWindow()
    window.setWindowTitle(APP_TITLE)

    # 创建并启动激活监控器
    monitor = ActivationMonitor()
    monitor.activation_requested.connect(window.activate_from_tray)
    monitor.start()

    window.show()

    # 在程序退出时清理资源
    try:
        result = app.exec()
    finally:
        monitor.stop()
        monitor.wait()
        win32api.CloseHandle(mutex)
    sys.exit(result)

if __name__ == "__main__":
    main()
