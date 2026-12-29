"""单实例启动辅助：识别历史打包版，只在热点已关闭时安全接管空闲旧进程。"""

from __future__ import annotations

import ntpath
import os
import time
from dataclasses import dataclass

import win32api
import win32con
import win32event
import win32process


MUTEX_NAME = r"Global\WiFiHotspotManagerMutex"

# 1.0.0 及更早的发布物共用同一个互斥量，却不会识别彼此。升级版必须避开
# 这种“新程序启动 → 给旧程序发激活信号 → 新程序退出”的单实例接管。
LEGACY_EXE_NAMES = frozenset(name.casefold() for name in (
    "WiFi热点管理工具.exe",
    "WiFi热点管理工具-5GHz修复版.exe",
    "WiFi热点管理工具-5GHz修复版-v2.exe",
    "WiFi热点管理工具-5GHz修复版-v3.exe",
    "WiFi热点管理工具-1.2.0.exe",
    "WiFi热点管理工具-1.3.0.exe",
    "WiFi热点管理工具-1.4.0.exe",
    "WiFi热点管理工具-1.5.0.exe",
    "WiFi热点管理工具-1.6.0.exe",
    "WiFi热点管理工具-1.7.0.exe",
    # 未发布的本地 1.7.1 中文名候选包；正式发布从 canwifi-1.7.1.exe 开始。
    "WiFi热点管理工具-1.7.1.exe",
    "canwifi-1.7.1.exe",
    "canwifi-1.7.2.exe",
    "canwifi-1.7.3.exe",
    "canwifi-1.7.4.exe",
    "canwifi-1.7.5.exe",
    "canwifi-1.7.6.exe",
    "canwifi-1.7.7.exe",
    "canwifi-1.7.8.exe",
    "canwifi-1.7.9.exe",
"canwifi-1.7.10.exe",
"canwifi-1.7.11.exe",
"canwifi-1.7.12.exe",
    "canwifi-1.7.13.exe",
    "canwifi-1.7.14.exe",
    "canwifi-1.8.0.exe",
    "canwifi-1.8.1.exe",
))

_QUERY_ACCESS = win32con.PROCESS_QUERY_INFORMATION | win32con.PROCESS_VM_READ
_TERMINATE_ACCESS = win32con.PROCESS_TERMINATE | win32con.SYNCHRONIZE
_NO_SUCH_PROCESS = {87, 1168}


@dataclass(frozen=True)
class LegacyProcess:
    pid: int
    path: str


def _normalise(path: str) -> str:
    return os.path.normcase(os.path.abspath(path))


def _query_image_path(pid: int) -> str:
    handle = None
    try:
        handle = win32api.OpenProcess(_QUERY_ACCESS, False, pid)
        return str(win32process.GetModuleFileNameEx(handle, 0))
    except Exception:
        # 系统进程、受保护进程或已退出的进程：无权/无法识别就不碰它。
        return ""
    finally:
        if handle is not None:
            win32api.CloseHandle(handle)


def find_legacy_instances(current_executable: str) -> tuple[LegacyProcess, ...]:
    """返回其它路径上仍在运行、且文件名属于已发布旧版的进程。"""
    current = _normalise(current_executable)
    found = []
    try:
        pids = win32process.EnumProcesses()
    except Exception:
        return ()
    for pid in pids:
        if not pid or pid == os.getpid():
            continue
        path = _query_image_path(int(pid))
        if not path:
            continue
        name = ntpath.basename(path).casefold()
        if name in LEGACY_EXE_NAMES and _normalise(path) != current:
            found.append(LegacyProcess(int(pid), path))
    return tuple(found)


def _error_code(exc: Exception):
    return getattr(exc, "winerror", None) or (exc.args[0] if exc.args else None)


def terminate_process(pid: int, timeout: float = 5.0) -> bool:
    """终止一个已核对身份的旧进程，并等待其退出；不处理无权限的进程。"""
    handle = None
    try:
        handle = win32api.OpenProcess(_TERMINATE_ACCESS, False, pid)
    except Exception as exc:
        return _error_code(exc) in _NO_SUCH_PROCESS
    try:
        try:
            win32api.TerminateProcess(handle, 1)
        except Exception:
            # 同时正在退出的进程可能拒绝 TerminateProcess；以等待结果为准。
            pass
        rc = win32event.WaitForSingleObject(handle, max(0, int(timeout * 1000)))
        return rc == win32event.WAIT_OBJECT_0
    except Exception:
        return False
    finally:
        win32api.CloseHandle(handle)


def terminate_legacy_instances(instances, timeout: float = 8.0) -> bool:
    """终止先前核对过的旧进程；全部确认退出才返回 True。"""
    if not instances:
        return True
    deadline = time.monotonic() + timeout
    ok = True
    for item in instances:
        remaining = deadline - time.monotonic()
        if remaining <= 0 or not terminate_process(item.pid, remaining):
            ok = False
    return ok
