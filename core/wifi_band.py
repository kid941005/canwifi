"""通过 Windows 原生 WLAN API 观察热点实际发射频段。

WinRT 的 ``TetheringWiFiBand`` 只是请求值；部分老网卡驱动会把它退回到
2.4 GHz，而 API 仍回报 FIVE_GIGAHERTZ。这里让另一张 Wi-Fi 网卡扫描热点
的 BSS 信标，读取以 kHz 为单位的中心频率，得到独立的实际频段证据。
"""

from __future__ import annotations

import ctypes
import time
import uuid
from ctypes import wintypes
from dataclasses import dataclass
from typing import Optional


class WifiBandError(RuntimeError):
    """无法打开 WLAN 句柄或发起扫描。"""


@dataclass(frozen=True)
class BandObservation:
    """扫描到的热点信标；frequency_mhz 是实际中心频率。"""

    ssid: str
    bssid: str
    frequency_mhz: float
    band: str
    rssi: int
    host_timestamp: int = 0


class _GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", wintypes.DWORD), ("Data2", wintypes.WORD),
        ("Data3", wintypes.WORD), ("Data4", ctypes.c_ubyte * 8),
    ]


class _DOT11_SSID(ctypes.Structure):
    _fields_ = [("uSSIDLength", wintypes.ULONG), ("ucSSID", ctypes.c_ubyte * 32)]


class _WLAN_RATE_SET(ctypes.Structure):
    _fields_ = [("uRateSetLength", wintypes.ULONG), ("usRateSet", wintypes.USHORT * 126)]


class _WLAN_BSS_ENTRY(ctypes.Structure):
    _fields_ = [
        ("dot11Ssid", _DOT11_SSID),
        ("uPhyId", wintypes.ULONG),
        ("dot11Bssid", ctypes.c_ubyte * 6),
        ("dot11BssType", ctypes.c_int),
        ("dot11BssPhyType", ctypes.c_int),
        ("lRssi", wintypes.LONG),
        ("uLinkQuality", wintypes.ULONG),
        ("bInRegDomain", wintypes.BOOLEAN),
        ("usBeaconPeriod", wintypes.USHORT),
        ("ullTimestamp", ctypes.c_ulonglong),
        ("ullHostTimestamp", ctypes.c_ulonglong),
        ("usCapabilityInformation", wintypes.USHORT),
        ("ulChCenterFrequency", wintypes.ULONG),
        ("wlanRateSet", _WLAN_RATE_SET),
        ("ulIeOffset", wintypes.ULONG),
        ("ulIeSize", wintypes.ULONG),
    ]


class _WLAN_BSS_LIST(ctypes.Structure):
    _fields_ = [
        ("dwTotalSize", wintypes.DWORD),
        ("dwNumberOfItems", wintypes.DWORD),
        ("wlanBssEntries", _WLAN_BSS_ENTRY * 1),
    ]


def band_from_frequency(frequency_mhz: float) -> Optional[str]:
    """将信标中心频率归到频段；5.925 GHz 是 5 GHz 信道的上边界。"""
    if 2400.0 <= frequency_mhz <= 2500.0:
        return "2.4"
    if 4900.0 <= frequency_mhz <= 5925.0:
        return "5"
    if 5925.0 < frequency_mhz <= 7125.0:
        return "6"
    return None


def _guid(text: str) -> _GUID:
    parsed = uuid.UUID(str(text))
    value = _GUID()
    value.Data1 = parsed.time_low
    value.Data2 = parsed.time_mid
    value.Data3 = parsed.time_hi_version
    value.Data4[:] = parsed.bytes[8:]
    return value


def _ssid_struct(text: str) -> Optional[_DOT11_SSID]:
    raw = text.encode("utf-8")
    if not raw or len(raw) > 32:
        return None
    value = _DOT11_SSID()
    value.uSSIDLength = len(raw)
    value.ucSSID[: len(raw)] = raw
    return value


def _api():
    """延迟加载 wlanapi.dll，并声明本模块唯一用到的 Win32 接口。"""
    try:
        api = ctypes.WinDLL("wlanapi", use_last_error=True)
    except (AttributeError, OSError) as exc:
        raise WifiBandError("当前系统没有 WLAN 扫描接口") from exc
    api.WlanOpenHandle.argtypes = [
        wintypes.DWORD, ctypes.c_void_p, ctypes.POINTER(wintypes.DWORD),
        ctypes.POINTER(wintypes.HANDLE),
    ]
    api.WlanOpenHandle.restype = wintypes.DWORD
    api.WlanCloseHandle.argtypes = [wintypes.HANDLE, ctypes.c_void_p]
    api.WlanCloseHandle.restype = wintypes.DWORD
    api.WlanScan.argtypes = [
        wintypes.HANDLE, ctypes.POINTER(_GUID), ctypes.POINTER(_DOT11_SSID),
        ctypes.c_void_p, ctypes.c_void_p,
    ]
    api.WlanScan.restype = wintypes.DWORD
    api.WlanGetNetworkBssList.argtypes = [
        wintypes.HANDLE, ctypes.POINTER(_GUID), ctypes.POINTER(_DOT11_SSID),
        ctypes.c_int, wintypes.BOOL, ctypes.c_void_p,
        ctypes.POINTER(ctypes.POINTER(_WLAN_BSS_LIST)),
    ]
    api.WlanGetNetworkBssList.restype = wintypes.DWORD
    api.WlanFreeMemory.argtypes = [ctypes.c_void_p]
    api.WlanFreeMemory.restype = None
    return api


def _windows_filetime_now() -> int:
    """当前时间的 Windows FILETIME（自 1601 年起的 100 ns 计数）。"""
    return time.time_ns() // 100 + 116444736000000000


def _strongest_match(
    api, handle, interface: _GUID, ssid: _DOT11_SSID, fresh_after: int = 0
) -> Optional[BandObservation]:
    """返回扫描缓存中最强的同 SSID 信标，忽略 *fresh_after* 之前的旧条目。

    WlanGetNetworkBssList 会立即返回上一次扫描的缓存；切换频段或重启热点后，
    缓存的旧 2.4 GHz 条目可能仍与新热点同 SSID。ullHostTimestamp 是 WLAN
    服务收到该 BSS 条目的 FILETIME；只接受本次扫描开始后收到的记录，避免把
    上一次热点的残留信标当成当前无线电的实际频段。
    """
    pointer = ctypes.POINTER(_WLAN_BSS_LIST)()
    rc = api.WlanGetNetworkBssList(
        handle, ctypes.byref(interface), ctypes.byref(ssid), 1, True, None, ctypes.byref(pointer)
    )
    if rc != 0 or not pointer:
        return None
    try:
        entries = pointer.contents
        base = ctypes.addressof(entries.wlanBssEntries)
        entry_size = ctypes.sizeof(_WLAN_BSS_ENTRY)
        best = None
        requested = bytes(ssid.ucSSID[: ssid.uSSIDLength]).decode("utf-8")
        for index in range(min(int(entries.dwNumberOfItems), 2048)):
            entry = _WLAN_BSS_ENTRY.from_address(base + index * entry_size)
            raw = bytes(entry.dot11Ssid.ucSSID[: entry.dot11Ssid.uSSIDLength])
            try:
                candidate_ssid = raw.decode("utf-8")
            except UnicodeDecodeError:
                continue
            if candidate_ssid != requested:
                continue
            host_timestamp = int(entry.ullHostTimestamp)
            if host_timestamp < fresh_after:
                continue
            frequency_khz = int(entry.ulChCenterFrequency)
            if frequency_khz <= 0:
                continue
            frequency_mhz = frequency_khz / 1000.0
            band = band_from_frequency(frequency_mhz)
            if band is None:
                continue
            rssi = int(entry.lRssi)
            if best is None or rssi > best[0]:
                best = (rssi, BandObservation(
                    ssid=candidate_ssid,
                    bssid=":".join(f"{byte:02x}" for byte in entry.dot11Bssid),
                    frequency_mhz=frequency_mhz,
                    band=band,
                    rssi=rssi,
                    host_timestamp=host_timestamp,
                ))
        return best[1] if best is not None else None
    finally:
        api.WlanFreeMemory(pointer)


def observe_ssid(
    interface_guid: str,
    ssid: str,
    timeout: float = 10.0,
    poll_interval: float = 0.5,
    rescan_interval: float = 1.0,
) -> Optional[BandObservation]:
    """让 *另一张* Wi-Fi 网卡扫描 ssid，返回最强 BSS 的实际频段。

    扫描是异步的，驱动第一次返回可用 BSS 列表的时机并不固定（实测 Windows
    可能在几秒后才更新，偶尔一次扫描会漏报）。在 timeout 内定期重新发起扫描
    并轮询结果，并且只接受本次调用开始后收到的新 BSS 条目，旧缓存不算实测。
    未找到新条目时返回 None。不能用热点网卡自身扫描其承载网络。
    """
    target = _ssid_struct(ssid)
    if target is None:
        return None
    api = _api()
    negotiated = wintypes.DWORD()
    handle = wintypes.HANDLE()
    rc = api.WlanOpenHandle(2, None, ctypes.byref(negotiated), ctypes.byref(handle))
    if rc != 0:
        raise WifiBandError(f"无法打开 WLAN 扫描句柄（错误码 {rc}）")
    try:
        interface = _guid(interface_guid)
        deadline = time.monotonic() + max(timeout, 0.0)
        # 固定为本次调用的开始时刻，而不是每轮重扫的时刻：新信标若恰好在一轮
        # 扫描返回前到达，不能因下一轮重扫推进水位线而被丢弃。
        fresh_after = _windows_filetime_now()
        next_scan = 0.0
        first_scan = True
        while True:
            now = time.monotonic()
            if now >= next_scan:
                # 只请求扫描，不主动附加 WLAN 连接；上行接口仍正常工作。
                # 首次失败直接报错；后续重扫时驱动可能仍忙（例如 ERROR_BUSY），
                # 此时继续轮询上一轮的结果，稍后再试。
                rc = api.WlanScan(handle, ctypes.byref(interface), None, None, None)
                if rc != 0 and first_scan:
                    raise WifiBandError(f"无法发起 WLAN 扫描（错误码 {rc}）")
                first_scan = False
                next_scan = now + (rescan_interval if rc == 0 else poll_interval)
            observed = _strongest_match(api, handle, interface, target, fresh_after)
            if observed is not None:
                return observed
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            time.sleep(min(poll_interval, remaining))
    finally:
        api.WlanCloseHandle(handle, None)
