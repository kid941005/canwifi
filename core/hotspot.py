"""Windows 移动热点控制（基于 WinRT NetworkOperatorTetheringManager）。

Wi-Fi 网卡负责发射热点，上行网络则使用 Windows 当前的互联网连接
（可以是另一张 Wi-Fi 网卡，也可以是以太网）。DHCP、NAT 与地址分配由
Windows 移动热点服务完成，本模块只负责选择网卡、配置热点与启停。
"""

from __future__ import annotations

import json
import socket
import struct
import subprocess
import time
import uuid
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Optional

try:
    import winreg
except ImportError:  # 应用只面向 Windows；保留显式报错的可测试性。
    winreg = None


_WIFI_ENUM_TIMEOUT = 10.0
_CONFIGURE_TIMEOUT = 20.0
_START_TIMEOUT = 30.0
_STOP_TIMEOUT = 30.0
_STATE_TIMEOUT = 10.0

_CAPABILITY_MESSAGES = {
    "DISABLED_BY_GROUP_POLICY": "系统组策略禁用了移动热点",
    "DISABLED_BY_HARDWARE_LIMITATION": "这张网卡或此电脑不支持移动热点",
    "DISABLED_BY_OPERATOR": "移动运营商禁用了热点共享",
    "DISABLED_BY_SKU": "当前 Windows 版本不支持移动热点",
    "DISABLED_BY_REQUIRED_APP_NOT_INSTALLED": "缺少移动热点所需的系统组件",
    "DISABLED_BY_SYSTEM_CAPABILITY": "系统判定当前设备不支持移动热点",
    "DISABLED_DUE_TO_UNKNOWN_CAUSE": "移动热点功能不可用（未知原因）",
}

_OPERATION_MESSAGES = {
    "MOBILE_BROADBAND_DEVICE_OFF": "移动宽带设备未开启",
    "WI_FI_DEVICE_OFF": "Wi-Fi 网卡未开启",
    "ENTITLEMENT_CHECK_TIMEOUT": "运营商权限检查超时",
    "ENTITLEMENT_CHECK_FAILURE": "运营商权限检查失败",
    "OPERATION_IN_PROGRESS": "另一个热点操作仍在进行中",
    "BLUETOOTH_DEVICE_OFF": "蓝牙设备未开启",
    "NETWORK_LIMITED_CONNECTIVITY": "当前网络连接受限，无法共享",
    "RADIO_RESTRICTION": "无线功能受到系统限制",
    "BAND_INTERFERENCE": "无线频段受到干扰",
}

_STATE_NAMES = {
    "UNKNOWN": "未知",
    "ON": "已开启",
    "OFF": "已关闭",
    "IN_TRANSITION": "切换中",
}

# GUI 传入的频段键；None 表示不改动 Windows 已保存的频段。
# "auto" 是“5 GHz 优先”策略的持久化键名，不是 WinRT 的 AUTO：
# 先按 5 GHz 完整启动并实测，失败后才改用 2.4 GHz 重新启动。
_BAND_ATTRIBUTES = {
    "2.4": "TWO_POINT_FOUR_GIGAHERTZ",
    "5": "FIVE_GIGAHERTZ",
}
_BAND_ATTEMPTS = {
    "auto": ("5", "2.4"),
    "5": ("5",),
    "2.4": ("2.4",),
}

# MediaTek netr28ux 等驱动把 ChannelMode 保存在网卡类注册表键下（REG_SZ）。
# 默认的 1（双频）会让驱动无视 WinRT 的 5 GHz 请求，并把承载网络建在 2.4 GHz。
_CHANNEL_MODE_5 = 2
_CHANNEL_MODE_DUAL = 1
_CHANNEL_MODE_REQUESTS = {"5": _CHANNEL_MODE_5, "2.4": _CHANNEL_MODE_DUAL}
_CHANNEL_MODE_LABELS = {0: "2.4 GHz Only", 1: "2.4 GHz + 5 GHz", 2: "5 GHz Only"}
_NET_CLASS_KEY = r"SYSTEM\CurrentControlSet\Control\Class\{4d36e972-e325-11ce-bfc1-08002be10318}"
_DRIVER_RESTART_TIMEOUT = 25.0
_BAND_LABELS = {"2.4": "2.4 GHz", "5": "5 GHz", "6": "6 GHz"}
_BAND_SCAN_TIMEOUT = 15.0

# Windows 移动热点（ICS）的固定网关也是其内置 DNS 代理的地址。
_ICS_GATEWAY = "192.168.137.1"
_DNS_PROBE_NAME = "www.msftconnecttest.com"
_DNS_PROBE_TIMEOUT = 0.65
_DNS_PROBE_WINDOW = 10.0
_DNS_PROBE_RETRY_INTERVAL = 0.25

_ICS_RESTART_SCRIPT = r"""
$ErrorActionPreference = 'SilentlyContinue'
$name = 'SharedAccess'
$before = Get-CimInstance -ClassName Win32_Service -Filter "Name='SharedAccess'"
if ($null -eq $before) { exit 31 }
if ($before.State -ne 'Stopped') {
    $oldProcessId = [int]$before.ProcessId
    Stop-Service -Name $name -Force -ErrorAction SilentlyContinue
    # Windows 可能立即自动拉起 SharedAccess。必须看进程号是否已更新，
    # 不能只等它保持在 Stopped，否则会把已经成功的重置误判成失败。
    $deadline = (Get-Date).AddSeconds(20)
    $stopped = $false
    do {
        Start-Sleep -Milliseconds 200
        $now = Get-CimInstance -ClassName Win32_Service -Filter "Name='SharedAccess'"
        if ($null -eq $now) { exit 31 }
        if ($now.State -eq 'Stopped') { $stopped = $true; break }
        if ($now.State -eq 'Running' -and [int]$now.ProcessId -ne $oldProcessId) { exit 0 }
    } while ((Get-Date) -lt $deadline)
    if (-not $stopped) { exit 32 }
    Start-Service -Name $name -ErrorAction SilentlyContinue
}
if ($before.State -eq 'Stopped') {
    Start-Service -Name $name -ErrorAction SilentlyContinue
}
$deadline = (Get-Date).AddSeconds(20)
do {
    Start-Sleep -Milliseconds 200
    $now = Get-CimInstance -ClassName Win32_Service -Filter "Name='SharedAccess'"
    if ($null -eq $now) { exit 31 }
    if ($now.State -eq 'Running') { exit 0 }
} while ((Get-Date) -lt $deadline)
exit 33
"""


class HotspotError(RuntimeError):
    """热点操作失败，消息可直接展示给用户。"""


@dataclass(frozen=True)
class WifiAdapterInfo:
    """一张可用于创建热点的 Wi-Fi 网卡。id 是系统网卡 GUID。"""

    id: str
    name: str
    description: str
    status: str
    is_uplink: bool

    @property
    def display_name(self) -> str:
        if self.name and self.description and self.name.casefold() != self.description.casefold():
            return f"{self.name} — {self.description}"
        return self.name or self.description or self.id


@dataclass(frozen=True)
class DriverBandPolicy:
    """一次启动对网卡驱动 Channel Mode 的处理结果。"""

    supported: bool = False
    changed: bool = False
    previous_mode: Optional[int] = None
    applied_mode: Optional[int] = None


@dataclass(frozen=True)
class _ChannelModeEntry:
    subkey: str
    mode: int
    value_type: int


@dataclass(frozen=True)
class _AdapterMacBackup:
    """写入 NetworkAddress 前，所选网卡驱动参数的原始值（用于停止或失败时还原）。"""

    adapter_guid: str
    subkey: str
    had_value: bool
    value: object = None
    value_type: Optional[int] = None


@dataclass(frozen=True)
class _HotspotMacBaseline:
    """写入自定义 MAC 前所选物理网卡的地址，以及它当前对应的 WFD 虚拟地址。

    Windows 会把物理网卡的 MAC 变换成 Wi-Fi Direct 虚拟网卡的地址，实测自定义
    物理地址 02:1A:2B:3C:4D:5E 被派生为 ...58 / ...59，并非固定的 +2 / +3。
    因此校验实测 BSSID 时必须以系统上报的、属于所选父网卡的当前虚拟地址为准。
    """

    physical_mac: Optional[str]
    parent_device_id: str
    wifi_direct_macs: frozenset


_runtime: Optional[SimpleNamespace] = None


def _get_runtime() -> SimpleNamespace:
    """延迟导入 WinRT，缺少依赖时让主窗口仍可打开并给出安装提示。"""
    global _runtime
    if _runtime is None:
        try:
            from winrt.windows.devices.wifi import WiFiAdapter
            from winrt.windows.foundation import AsyncStatus
            from winrt.windows.networking.connectivity import NetworkInformation
            from winrt.windows.networking.networkoperators import (
                NetworkOperatorTetheringManager,
                TetheringCapability,
                TetheringOperationStatus,
                TetheringOperationalState,
                TetheringWiFiBand,
            )
        except ImportError as exc:
            raise HotspotError("缺少 PyWinRT 组件，请先运行：pip install -r requirements.txt") from exc
        _runtime = SimpleNamespace(
            WiFiAdapter=WiFiAdapter,
            NetworkInformation=NetworkInformation,
            NetworkOperatorTetheringManager=NetworkOperatorTetheringManager,
            AsyncStatus=AsyncStatus,
            TetheringCapability=TetheringCapability,
            TetheringOperationStatus=TetheringOperationStatus,
            TetheringOperationalState=TetheringOperationalState,
            TetheringWiFiBand=TetheringWiFiBand,
        )
    return _runtime


def _enum_name(value) -> str:
    return getattr(value, "name", None) or str(value)


def _canonical_guid(value) -> str:
    try:
        return str(uuid.UUID(str(value))).lower()
    except (ValueError, AttributeError, TypeError):
        return str(value).strip("{}").lower()


def _wait(operation, timeout: float, what: str):
    """同步等待 WinRT IAsyncOperation；PyWinRT 的异步对象不依赖 asyncio。"""
    runtime = _get_runtime()
    deadline = time.monotonic() + timeout
    while operation.status == runtime.AsyncStatus.STARTED:
        if time.monotonic() >= deadline:
            try:
                operation.cancel()
            except Exception:
                pass
            raise HotspotError(f"{what}超时（{timeout:g} 秒），请稍后重试")
        time.sleep(0.05)
    if operation.status != runtime.AsyncStatus.COMPLETED:
        error_code = getattr(operation, "error_code", None)
        raise HotspotError(f"{what}失败（WinRT 异步错误 {error_code}）")
    return operation.get_results()


def _check_result(result, what: str) -> None:
    runtime = _get_runtime()
    status = result.status
    if status == runtime.TetheringOperationStatus.SUCCESS:
        return
    if what == "启动热点" and status == runtime.TetheringOperationStatus.ALREADY_ON:
        return
    name = _enum_name(status)
    detail = result.additional_error_message or ""
    reason = _OPERATION_MESSAGES.get(name, name)
    message = f"{what}失败：{reason}"
    if detail:
        message += f"（{detail}）"
    raise HotspotError(message)


def _wait_for_state(manager, wanted, timeout: float, what: str) -> None:
    runtime = _get_runtime()
    deadline = time.monotonic() + timeout
    while manager.tethering_operational_state != wanted and time.monotonic() < deadline:
        time.sleep(0.1)
    if manager.tethering_operational_state != wanted:
        state = _enum_name(manager.tethering_operational_state)
        raise HotspotError(f"{what}失败：热点状态为{_STATE_NAMES.get(state, state)}")


def _query_net_adapters() -> dict:
    """用 Get-NetAdapter 查询可见与隐藏网卡（含 WFD 虚拟网卡及其父设备）。"""
    script = r"""
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$items = @(Get-NetAdapter -IncludeHidden -ErrorAction SilentlyContinue | ForEach-Object {
    $pnp = [string]$_.PnPDeviceID
    $parent = ''
    # Windows 的 Wi-Fi Direct 虚拟网卡可能按驱动规则派生 MAC，不能假设固定 +2 / +3。
    # 只对 WFD 读取父设备，避免逐张网卡查询拖慢网卡重启后的轮询。
    if ($pnp -like '*\vwifimp_wfd\*') {
        try {
            $parent = [string](Get-PnpDeviceProperty -InstanceId $pnp -KeyName 'DEVPKEY_Device_Parent' -ErrorAction Stop).Data
        } catch {}
    }
    [PSCustomObject]@{
        Name = [string]$_.Name
        Description = [string]$_.InterfaceDescription
        Status = [string]$_.Status
        Guid = [string]$_.InterfaceGuid
        MacAddress = [string]$_.MacAddress
        PnpDeviceId = $pnp
        ParentDeviceId = $parent
    }
})
if ($items.Count -eq 0) { ConvertTo-Json -InputObject @() -Compress }
else { ConvertTo-Json -InputObject $items -Compress }
"""
    try:
        completed = subprocess.run(
            [
                "powershell.exe", "-NoLogo", "-NoProfile", "-NonInteractive",
                "-ExecutionPolicy", "Bypass", "-Command", script,
            ],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=8, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            check=False,
        )
        if completed.returncode != 0:
            return {}
        payload = (completed.stdout or "").strip()
        if not payload:
            return {}
        items = json.loads(payload)
        if isinstance(items, dict):
            items = [items]
        result = {}
        for item in items:
            if not isinstance(item, dict) or not item.get("Guid"):
                continue
            result[_canonical_guid(item["Guid"])] = {
                "name": str(item.get("Name") or ""),
                "description": str(item.get("Description") or ""),
                "status": str(item.get("Status") or ""),
                "mac_address": str(item.get("MacAddress") or ""),
                "pnp_device_id": str(item.get("PnpDeviceId") or ""),
                "parent_device_id": str(item.get("ParentDeviceId") or ""),
            }
        return result
    except (OSError, subprocess.SubprocessError, ValueError, TypeError):
        return {}


def _enumerate_wifi_adapters(runtime):
    """返回 [(guid, WiFiAdapter)]。网络卡夹具测试也通过这里注入。"""
    operation = runtime.WiFiAdapter.find_all_adapters_async()
    adapters = list(_wait(operation, _WIFI_ENUM_TIMEOUT, "读取 Wi-Fi 网卡"))
    result = []
    for adapter in adapters:
        result.append((_canonical_guid(adapter.network_adapter.network_adapter_id), adapter))
    return result


def _find_channel_mode_entry(adapter_guid: str) -> Optional[_ChannelModeEntry]:
    """只读定位这张网卡的 ChannelMode（0/1/2），找不到或不兼容时返回 None。"""
    if winreg is None:
        return None
    try:
        root = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, _NET_CLASS_KEY)
    except OSError:
        return None
    with root:
        index = 0
        while index < 1024:
            try:
                subkey = winreg.EnumKey(root, index)
            except OSError:
                break
            index += 1
            if not subkey.isdigit():
                continue
            try:
                with winreg.OpenKey(root, subkey, 0, winreg.KEY_READ) as key:
                    try:
                        instance_id = winreg.QueryValueEx(key, "NetCfgInstanceId")[0]
                    except OSError:
                        continue
                    if _canonical_guid(instance_id) != adapter_guid:
                        continue
                    try:
                        raw, value_type = winreg.QueryValueEx(key, "ChannelMode")
                    except OSError:
                        return None
                    if value_type not in (winreg.REG_SZ, winreg.REG_DWORD):
                        return None
                    try:
                        mode = int(raw)
                    except (TypeError, ValueError):
                        return None
                    if mode not in _CHANNEL_MODE_LABELS:
                        return None
                    return _ChannelModeEntry(subkey, mode, value_type)
            except OSError:
                continue
    return None


def _write_channel_mode(entry: _ChannelModeEntry, mode: int) -> None:
    if winreg is None:
        raise OSError("winreg 不可用")
    data = str(mode) if entry.value_type == winreg.REG_SZ else int(mode)
    with winreg.OpenKey(
        winreg.HKEY_LOCAL_MACHINE, _NET_CLASS_KEY + "\\" + entry.subkey, 0, winreg.KEY_SET_VALUE
    ) as key:
        winreg.SetValueEx(key, "ChannelMode", 0, entry.value_type, data)


def _format_mac_address(number: int) -> str:
    return ":".join(f"{(number >> shift) & 0xFF:02X}" for shift in (40, 32, 24, 16, 8, 0))


def normalize_mac_address(value: str) -> str:
    """校验并规范手动填写的单播 MAC；允许冒号、连字符或不带分隔符。"""
    text = str(value).strip() if value is not None else ""
    compact = text.replace(":", "").replace("-", "")
    if len(compact) != 12 or any(char not in "0123456789abcdefABCDEF" for char in compact):
        raise HotspotError("MAC 地址格式无效，请输入 12 位十六进制地址，例如 02:1A:2B:3C:4D:5E。")
    number = int(compact, 16)
    if number == 0 or number == 0xFFFFFFFFFFFF:
        raise HotspotError("不能使用全 0 或广播地址作为热点 MAC，请输入单播地址，例如 02:1A:2B:3C:4D:5E。")
    if int(compact[:2], 16) & 1:
        raise HotspotError("热点 MAC 必须是单播地址（第一个字节最低位为 0），例如 02:1A:2B:3C:4D:5E。")
    return _format_mac_address(number)


def _try_normalize_mac(value: object) -> Optional[str]:
    try:
        return normalize_mac_address(str(value or ""))
    except HotspotError:
        return None


def _canonical_pnp_device_id(value: object) -> str:
    return str(value or "").strip().casefold()


def _is_wifi_direct_adapter(info: dict) -> bool:
    pnp = _canonical_pnp_device_id(info.get("pnp_device_id"))
    if "\\vwifimp_wfd\\" in pnp:
        return True
    description = str(info.get("description") or "").strip().casefold()
    return description.startswith("microsoft wi-fi direct virtual adapter")


def _wifi_direct_adapter_macs(adapters: dict, parent_device_id: object) -> frozenset:
    """只返回系统上报为指定物理网卡子设备的 WFD 虚拟网卡当前 MAC。"""
    parent = _canonical_pnp_device_id(parent_device_id)
    if not parent or not isinstance(adapters, dict):
        return frozenset()
    result = set()
    for info in adapters.values():
        if not isinstance(info, dict) or not _is_wifi_direct_adapter(info):
            continue
        if _canonical_pnp_device_id(info.get("parent_device_id")) != parent:
            continue
        mac = _try_normalize_mac(info.get("mac_address"))
        if mac is not None:
            result.add(mac)
    return frozenset(result)


def _capture_hotspot_mac_baseline(adapter_guid: str) -> _HotspotMacBaseline:
    """写入自定义 MAC 前记录所选网卡物理地址、父设备身份和 WFD 虚拟地址。"""
    adapters = _query_net_adapters()
    info = adapters.get(_canonical_guid(adapter_guid), {})
    if not isinstance(info, dict):
        info = {}
    parent = str(info.get("pnp_device_id") or "").strip()
    return _HotspotMacBaseline(
        physical_mac=_try_normalize_mac(info.get("mac_address")),
        parent_device_id=parent,
        wifi_direct_macs=_wifi_direct_adapter_macs(adapters, parent),
    )


def _current_hotspot_wifi_direct_macs(baseline: Optional[_HotspotMacBaseline]) -> frozenset:
    if baseline is None or not baseline.parent_device_id:
        return frozenset()
    return _wifi_direct_adapter_macs(_query_net_adapters(), baseline.parent_device_id)


def _check_observed_bssid(
    custom_mac: str,
    observed_bssid: Optional[str],
    current_wifi_direct_macs: frozenset = frozenset(),
    baseline: Optional[_HotspotMacBaseline] = None,
) -> None:
    """核实独立扫描的 BSSID 是填写值或系统上报的、本次新派生的 WFD 地址。

    实测 MediaTek MT7612U / Windows 10 在默认物理 MAC 上派生 +2 / +3，但写入
    自定义物理 MAC 后可能按完全不同的规则派生。因此不能把 +2 / +3 当成通用
    规则：必须比对系统报告的、属于所选物理网卡的 WFD 虚拟网卡 MAC。
    """
    try:
        observed = normalize_mac_address(observed_bssid or "")
    except HotspotError:
        observed = str(observed_bssid or "未知")
    if observed == custom_mac:
        return
    if baseline is not None and observed in current_wifi_direct_macs:
        # 填写原物理地址时派生结果不变是正常的；填写新地址则必须看到新派生地址。
        if observed not in baseline.wifi_direct_macs or baseline.physical_mac == custom_mac:
            return
    reported = "、".join(sorted(current_wifi_direct_macs)) or "未读取到属于所选网卡的虚拟地址"
    raise HotspotError(
        f"已为热点网卡设置自定义 MAC {custom_mac}，但另一张 Wi-Fi 网卡实测热点 BSSID 为 {observed}。"
        f"该地址既不等于填写值，也不是系统当前为所选网卡报告的、本次设置后新派生的 Wi-Fi Direct 虚拟地址（{reported}）。"
        "Windows 或驱动可能没有应用该设置，或虚拟网卡没有刷新；"
        "请更新网卡驱动、换用支持自定义 MAC 的热点网卡，或关闭自定义 MAC 后重试。"
    )


def _find_adapter_driver_subkey(adapter_guid: str) -> Optional[str]:
    """在网卡类键中按 NetCfgInstanceId 定位当前物理网卡的驱动参数子键。"""
    if winreg is None:
        return None
    try:
        root = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, _NET_CLASS_KEY)
    except OSError:
        return None
    with root:
        index = 0
        while index < 1024:
            try:
                subkey = winreg.EnumKey(root, index)
            except OSError:
                break
            index += 1
            if not subkey.isdigit():
                continue
            try:
                with winreg.OpenKey(root, subkey, 0, winreg.KEY_READ) as key:
                    try:
                        instance_id = winreg.QueryValueEx(key, "NetCfgInstanceId")[0]
                    except OSError:
                        continue
                    if _canonical_guid(instance_id) == adapter_guid:
                        return subkey
            except OSError:
                continue
    return None


def _read_network_address_backup(adapter_guid: str, subkey: str) -> _AdapterMacBackup:
    try:
        with winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE, _NET_CLASS_KEY + "\\" + subkey, 0, winreg.KEY_READ
        ) as key:
            try:
                value, value_type = winreg.QueryValueEx(key, "NetworkAddress")
            except FileNotFoundError:
                return _AdapterMacBackup(adapter_guid, subkey, False)
            return _AdapterMacBackup(adapter_guid, subkey, True, value, value_type)
    except OSError as exc:
        raise HotspotError("读取所选网卡原来的 MAC 驱动参数失败，未修改网卡。请以管理员身份运行后重试。") from exc


def _set_network_address_value(subkey: str, value_type: int, value: object) -> None:
    with winreg.OpenKey(
        winreg.HKEY_LOCAL_MACHINE, _NET_CLASS_KEY + "\\" + subkey, 0, winreg.KEY_SET_VALUE
    ) as key:
        winreg.SetValueEx(key, "NetworkAddress", 0, value_type, value)


def _delete_network_address_value(subkey: str) -> None:
    with winreg.OpenKey(
        winreg.HKEY_LOCAL_MACHINE, _NET_CLASS_KEY + "\\" + subkey, 0, winreg.KEY_SET_VALUE
    ) as key:
        try:
            winreg.DeleteValue(key, "NetworkAddress")
        except FileNotFoundError:
            pass


def _prepare_driver_mac(adapter_guid: str, mac_address: str) -> _AdapterMacBackup:
    """把自定义物理 MAC 写入所选网卡的 NetworkAddress 并重载驱动。

    这是驱动级、临时的修改：只影响所选热点网卡；返回备份供停止或失败时还原。
    不同驱动可能忽略该值或以自己的规则派生虚拟 BSSID，调用方还必须独立扫描校验。
    """
    if winreg is None:
        raise HotspotError("当前环境不支持网卡驱动参数，无法设置自定义 MAC。")
    subkey = _find_adapter_driver_subkey(adapter_guid)
    if subkey is None:
        raise HotspotError("未找到所选热点网卡的驱动参数，无法设置自定义 MAC。该网卡可能不支持此方式。")
    backup = _read_network_address_backup(adapter_guid, subkey)
    try:
        _set_network_address_value(subkey, winreg.REG_SZ, mac_address.replace(":", ""))
    except OSError as exc:
        raise HotspotError(
            "设置自定义 MAC 需要修改所选热点网卡的驱动参数，请以管理员身份运行 canwifi；"
            "如果已以管理员身份运行，则可能是这张网卡的驱动不支持 NetworkAddress 设置。"
        ) from exc
    try:
        _restart_net_adapter(adapter_guid)
    except Exception as exc:
        try:
            _restore_driver_mac(backup)
        except HotspotError as restore_exc:
            # 写入已经发生，但还原也失败：不能丢掉备份假装网卡已恢复。
            error = HotspotError(
                "已写入自定义 MAC，但重新加载热点网卡失败，且还原原驱动参数也失败："
                f"{exc}；{restore_exc} 请保留管理员权限，并点击“重试关闭热点”完成还原。"
            )
            error.pending_mac_backup = backup
            raise error from exc
        raise HotspotError(
            "已写入自定义 MAC，但重新加载热点网卡失败，已还原原驱动参数。请刷新网卡列表后重试。"
        ) from exc
    return backup


def _restore_driver_mac(backup: _AdapterMacBackup) -> None:
    """精确还原 NetworkAddress（原先没有则删除）并重新加载所选物理网卡。"""
    try:
        if backup.had_value:
            _set_network_address_value(backup.subkey, backup.value_type, backup.value)
        else:
            _delete_network_address_value(backup.subkey)
    except OSError as exc:
        raise HotspotError(
            "还原所选热点网卡原来的 MAC 驱动参数失败。请保留管理员权限后重试关闭热点；"
            "如仍失败，请在设备管理器中检查该网卡的 NetworkAddress 设置或重启电脑。"
        ) from exc
    try:
        _restart_net_adapter(backup.adapter_guid)
    except Exception as exc:
        raise HotspotError(
            "已写回原来的 MAC 驱动参数，但重新加载热点网卡失败。请确认网卡仍在位后重试关闭热点。"
        ) from exc


def _wait_for_adapter_physical_mac(adapter_guid: str, expected_mac: str, timeout: float = 10.0) -> None:
    """重载驱动后确认所选网卡实际报告的物理 MAC 已是用户填写的地址。"""
    deadline = time.monotonic() + timeout
    last_reported = "未知"
    while True:
        info = _query_net_adapters().get(adapter_guid, {})
        raw_mac = str(info.get("mac_address") or "").strip()
        if raw_mac:
            last_reported = raw_mac.replace("-", ":").upper()
            try:
                if normalize_mac_address(raw_mac) == expected_mac:
                    return
            except HotspotError:
                pass
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(0.35, remaining))
    raise HotspotError(
        f"已写入自定义 MAC {expected_mac}，但重新加载后网卡实际报告的物理 MAC 为 {last_reported}，"
        "驱动没有应用该设置。请更新网卡驱动后重试，或关闭自定义 MAC。"
    )


def _restart_net_adapter(adapter_guid: str) -> None:
    """重启所选物理网卡，让驱动重新读取 ChannelMode 高级属性。"""
    script = r'''
$ErrorActionPreference = 'Stop'
$wanted = '{%s}'
$adapter = Get-NetAdapter -IncludeHidden -ErrorAction Stop |
    Where-Object { [string]$_.InterfaceGuid -eq $wanted } |
    Select-Object -First 1
if ($null -eq $adapter) { exit 41 }
Restart-NetAdapter -InputObject $adapter -Confirm:$false -ErrorAction Stop
exit 0
''' % adapter_guid
    try:
        completed = subprocess.run(
            [
                "powershell.exe", "-NoLogo", "-NoProfile", "-NonInteractive",
                "-ExecutionPolicy", "Bypass", "-Command", script,
            ],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=30, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise HotspotError("为应用频段设置而重启所选 Wi-Fi 网卡失败，请刷新网卡列表后重试。") from exc
    if completed.returncode != 0:
        raise HotspotError(
            "为应用频段设置而重启所选 Wi-Fi 网卡失败"
            f"（错误码 {completed.returncode}）。请确认网卡仍在位，并以管理员身份运行 canwifi 后重试。"
        )


def _prepare_driver_band(adapter_guid: str, band_key: Optional[str]) -> DriverBandPolicy:
    """让所选频段与驱动 ChannelMode 一致；只在确有该高级选项时改动所选网卡。

    MediaTek 驱动默认 1（2.4G + 5G）时无视 WinRT 的 5 GHz 请求。请求 5 GHz
    时切到 2（5G Only），请求 2.4 GHz 时切回 1。

    注册表值不保证驱动运行时已经应用：实测值已经是 2，但驱动仍把热点发在
    2.4 GHz；必须重新加载驱动才会生效。因此固定选择 5 GHz/2.4 GHz 时，即使
    值未变也重启所选网卡。5 GHz 优先策略的两次尝试分别调用本函数。
    调整后不自动恢复；由下一次启动按新选择管理。
    """
    desired = _CHANNEL_MODE_REQUESTS.get(str(band_key).strip().lower()) if band_key is not None else None
    if desired is None:
        return DriverBandPolicy()
    entry = _find_channel_mode_entry(adapter_guid)
    if entry is None:
        return DriverBandPolicy()
    wrote_mode = entry.mode != desired
    if wrote_mode:
        try:
            _write_channel_mode(entry, desired)
        except OSError as exc:
            raise HotspotError(
                "检测到所选 Wi-Fi 网卡的驱动频段模式（Channel Mode）会把 5 GHz 热点回落到 2.4 GHz；"
                "自动调整该驱动设置需要管理员权限。请以管理员身份运行 canwifi 后重试，"
                "或在设备管理器的网卡高级设置中把 Channel Mode 改为 5G Only。"
            ) from exc
    try:
        _restart_net_adapter(adapter_guid)
    except Exception as exc:
        if wrote_mode:
            try:
                _write_channel_mode(entry, entry.mode)
                _restart_net_adapter(adapter_guid)
            except Exception:
                pass
            message = "已写入频段设置，但重启网卡失败，已尝试恢复原驱动模式。"
        else:
            message = "驱动频段模式已是所需值，但重新加载所选 Wi-Fi 网卡失败。"
        if isinstance(exc, HotspotError):
            raise HotspotError(message + str(exc)) from exc
        raise HotspotError(message + "请刷新网卡列表后重试。") from exc
    return DriverBandPolicy(True, True, entry.mode, desired)


def _wait_for_wifi_adapter(runtime, adapter_guid: str, timeout: float = _DRIVER_RESTART_TIMEOUT):
    """等待重启后的物理网卡重新出现在 WinRT 枚举中，并返回新的对象。"""
    deadline = time.monotonic() + timeout
    while True:
        try:
            adapter = dict(_enumerate_wifi_adapters(runtime)).get(adapter_guid)
            if adapter is not None:
                return adapter
        except Exception:
            pass
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(0.4, remaining))
    raise HotspotError("调好网卡频段模式后没有重新找到所选 Wi-Fi 网卡，请刷新网卡列表后重试。")


def _observe_actual_hotspot(ssid: str, scanner_guid: str):
    """用另一张 Wi-Fi 网卡读取热点信标（频段、BSSID）；无法扫描时返回 None。"""
    try:
        from core.wifi_band import observe_ssid

        return observe_ssid(scanner_guid, ssid, timeout=_BAND_SCAN_TIMEOUT)
    except Exception:
        return None


def _verify_actual_band(ssid: str, scanner_guid: str) -> Optional[str]:
    """用另一张 Wi-Fi 网卡扫描并返回实测频段键；无可用扫描结果时返回 None。"""
    observation = _observe_actual_hotspot(ssid, scanner_guid)
    return observation.band if observation is not None else None


def _check_observed_band(requested: Optional[str], observed: Optional[str]) -> None:
    if observed is None:
        return
    if requested in ("2.4", "5") and observed != requested:
        requested_name = _BAND_LABELS.get(requested, requested)
        observed_name = _BAND_LABELS.get(observed, observed)
        raise HotspotError(
            f"请求的频段是 {requested_name}，但独立扫描实测为 {observed_name}。"
            "所选网卡的驱动或硬件没有按请求切换频段；请更新网卡驱动、更换支持该频段的网卡，"
            "或改选可用的频段后重试。"
        )


def _choose_band_scanner(available: dict, chosen_guid: str, uplink_guid: Optional[str]) -> Optional[str]:
    """优先用 Wi-Fi 上行网卡扫描；没有第二张 Wi-Fi 卡时无法独立测量。"""
    if uplink_guid and uplink_guid != chosen_guid and uplink_guid in available:
        return uplink_guid
    return next((guid for guid in available if guid != chosen_guid), None)


def _resolve_band(runtime, band):
    """把界面键换成 WinRT 的 TetheringWiFiBand 成员。"""
    if band is None:
        return None
    key = str(band).strip().lower()
    attribute = _BAND_ATTRIBUTES.get(key)
    if attribute is None:
        raise HotspotError("不支持的热点频段，请选择 5 GHz 优先、5 GHz 或 2.4 GHz")
    band_enum = getattr(runtime, "TetheringWiFiBand", None)
    if band_enum is None or not hasattr(band_enum, attribute):
        raise HotspotError("当前 Windows 版本不支持选择热点频段，请更新系统后重试")
    return getattr(band_enum, attribute)


def _build_dns_query(name: str, transaction_id: int) -> bytes:
    labels = name.rstrip(".").split(".")
    qname = b"".join(bytes((len(label),)) + label.encode("ascii") for label in labels) + b"\x00"
    return struct.pack("!HHHHHH", transaction_id, 0x0100, 1, 0, 0, 0) + qname + struct.pack("!HH", 1, 1)


def _probe_ics_dns() -> bool:
    """等待并在时间窗内反复验证 ICS 内置 DNS 代理确实能返回解析结果。

    热点刚启动时 SharedAccess 的 DNS 代理可能还要几秒就绪；只探测一次会把
    正常的启动误判为故障，导致不必要的共享服务重置和客户端掉线。
    """
    deadline = time.monotonic() + _DNS_PROBE_WINDOW
    attempt = 0
    while True:
        transaction_id = ((time.monotonic_ns() & 0xFFFF) ^ (attempt * 0x1F31D)) & 0xFFFF
        attempt += 1
        try:
            query = _build_dns_query(_DNS_PROBE_NAME, transaction_id)
            remaining = max(0.05, deadline - time.monotonic())
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
                sock.settimeout(min(_DNS_PROBE_TIMEOUT, remaining))
                sock.sendto(query, (_ICS_GATEWAY, 53))
                response, _address = sock.recvfrom(4096)
            if len(response) >= 12:
                rid, flags, _qdcount, ancount, _nscount, _arcount = struct.unpack("!HHHHHH", response[:12])
                if rid == transaction_id and flags & 0x8000 and flags & 0x000F == 0 and ancount > 0:
                    return True
        except (OSError, ValueError, struct.error):
            pass
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        time.sleep(min(_DNS_PROBE_RETRY_INTERVAL, remaining))


def _restart_ics_service() -> None:
    """重置 Windows 的 SharedAccess（ICS）服务，修复卡死的 DNS 代理。"""
    try:
        completed = subprocess.run(
            [
                "powershell.exe", "-NoLogo", "-NoProfile", "-NonInteractive",
                "-ExecutionPolicy", "Bypass", "-Command", _ICS_RESTART_SCRIPT,
            ],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=40, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise HotspotError(
            "Windows 的 DNS 代理没有响应，自动重置互联网连接共享（ICS）服务失败。"
            "请确认以管理员身份运行 canwifi 后重试。"
        ) from exc
    if completed.returncode != 0:
        raise HotspotError(
            "Windows 的 DNS 代理没有响应，自动重置互联网连接共享（ICS）服务失败"
            f"（错误码 {completed.returncode}）。请确认以管理员身份运行 canwifi 后重试。"
        )


def _stop_tethering_manager(runtime, manager, what: str) -> None:
    """停止一个 WinRT 热点管理器；已关闭时不重复调用 Stop。"""
    if manager.tethering_operational_state != runtime.TetheringOperationalState.OFF:
        result = _wait(manager.stop_tethering_async(), _STOP_TIMEOUT, what)
        _check_result(result, what)
        _wait_for_state(manager, runtime.TetheringOperationalState.OFF, _STATE_TIMEOUT, what)


def _configure_and_start(runtime, manager, ssid: str, passphrase: str, target_band) -> None:
    """按新凭据（以及可选频段）配置当前热点并等待启动完成。

    已开启的旧热点先停止，使其旧配置失效；调用方负责在异常时清理。
    """
    _stop_tethering_manager(runtime, manager, "关闭旧热点")
    config = manager.get_current_access_point_configuration()
    config.ssid = ssid
    config.passphrase = passphrase
    if target_band is not None:
        config.band = target_band
    # ConfigureAccessPointAsync 是 IAsyncAction：成功时没有返回值/状态对象。
    _wait(manager.configure_access_point_async(config), _CONFIGURE_TIMEOUT, "配置热点")
    result = _wait(manager.start_tethering_async(), _START_TIMEOUT, "启动热点")
    _check_result(result, "启动热点")
    _wait_for_state(manager, runtime.TetheringOperationalState.ON, _STATE_TIMEOUT, "启动热点")


def _validate_credentials(ssid: str, passphrase: str) -> None:
    if not ssid.strip():
        raise HotspotError("热点名称不能为空")
    if len(ssid.encode("utf-8")) > 32:
        raise HotspotError("热点名称的 UTF-8 编码不能超过 32 个字节（中文通常每个字占 3 个字节）")
    if len(passphrase) < 8 or len(passphrase) > 63:
        raise HotspotError("热点密码长度必须为 8–63 位")
    if not passphrase.isascii() or any(ord(char) < 32 or ord(char) > 126 for char in passphrase):
        raise HotspotError("热点密码只能包含英文字母、数字和常见英文符号")


class HotspotManager:
    """管理由本进程启动的移动热点。Windows 负责 NAT / DHCP 地址分配。"""

    def __init__(self):
        self.ssid: Optional[str] = None
        self.passphrase: Optional[str] = None
        self.adapter_id: Optional[str] = None
        self.is_running = False
        self.band: Optional[str] = None
        self.dns_repaired = False
        self.actual_band: Optional[str] = None
        self.effective_band: Optional[str] = None
        self.fallback_from: Optional[str] = None
        self.fallback_reason: Optional[str] = None
        self.driver_mode_changed = False
        self.custom_mac: Optional[str] = None
        self.actual_bssid: Optional[str] = None
        self._mac_backup: Optional[_AdapterMacBackup] = None
        self._tethering_manager = None
        # 启动失败后若热点未能停止或驱动 MAC 未能还原，保留清理凭据供用户重试。
        self.pending_cleanup = False

    def list_adapters(self):
        """枚举可作为热点网卡的 Wi-Fi 网卡，并标记当前正在提供互联网的网卡。"""
        runtime = _get_runtime()
        uplink_guid = None
        try:
            profile = runtime.NetworkInformation.get_internet_connection_profile()
            if profile is not None:
                uplink_adapter = getattr(profile, "network_adapter", None)
                if uplink_adapter is not None:
                    uplink_guid = _canonical_guid(uplink_adapter.network_adapter_id)
        except Exception:
            # 当前没有互联网连接时，仍应能展示可用的有线/无线网卡。
            pass

        try:
            entries = _enumerate_wifi_adapters(runtime)
        except HotspotError:
            raise
        except Exception as exc:
            raise HotspotError(f"读取 Wi-Fi 网卡失败：{exc}") from exc

        friendly = _query_net_adapters()
        adapters = []
        for guid, wifi_adapter in entries:
            info = friendly.get(guid, {})
            network_adapter = wifi_adapter.network_adapter
            name = (info.get("name") or "").strip()
            description = (info.get("description") or "").strip()
            if not name:
                try:
                    network_item = getattr(network_adapter, "network_item", None)
                    name = (getattr(network_item, "name", "") or "").strip()
                except Exception:
                    name = ""
            if not description:
                description = name or f"Wi-Fi 网卡 {guid}"
            if not name:
                name = description
            adapters.append(WifiAdapterInfo(
                id=guid, name=name, description=description,
                status=(info.get("status") or "").strip(),
                is_uplink=(uplink_guid is not None and guid == uplink_guid),
            ))
        return sorted(adapters, key=lambda item: (item.is_uplink, item.display_name.casefold()))

    def create_hotspot(self, ssid: str, passphrase: str, adapter_id: Optional[str] = None, band: Optional[str] = None, ssid_24: Optional[str] = None, custom_mac: Optional[str] = None) -> None:
        """用 adapter_id 指定的 Wi-Fi 网卡创建热点，共享当前互联网连接。

        band="auto" 表示 5 GHz 优先：只有 5 GHz 完整启动并通过实际频段校验才
        算成功；否则清理这次尝试并用 2.4 GHz 重新完成全部启动步骤。
        ssid 是 5 GHz 名称；ssid_24 不为 None 时，2.4 GHz 使用该名称（单频广播）。
        band=None 保留 Windows 原有频段设置。失败时抛出 HotspotError，成功后才
        把 is_running 置为 True。

        custom_mac 不为 None 时，把手动填写的单播 MAC 写入所选热点网卡的
        NetworkAddress 驱动参数，并独立扫描确认实际 BSSID 与请求匹配。实际 BSSID
        必须是填写值，或 Windows 为所选物理网卡新派生的 Wi-Fi Direct 虚拟地址；
        不同驱动/型号的派生规则不同（不能假设固定 +2 / +3），以系统实际报告的
        WFD 虚拟网卡地址为准。该修改仅在本次热点运行期间有效，停止或启动失败时
        还原原驱动参数。需要管理员权限、驱动支持和另一张 Wi-Fi 网卡用于独立观测。
        """
        ssid = str(ssid) if ssid is not None else ""
        passphrase = str(passphrase) if passphrase is not None else ""
        _validate_credentials(ssid, passphrase)
        alt_ssid = str(ssid_24) if ssid_24 is not None else None
        if alt_ssid is not None:
            _validate_credentials(alt_ssid, passphrase)
        custom_mac_value = normalize_mac_address(custom_mac) if custom_mac is not None else None
        if self.is_running:
            raise HotspotError("热点已经在运行，请先关闭热点")

        band_key = None if band is None else str(band).strip().lower()
        if band_key is not None and band_key not in _BAND_ATTEMPTS:
            raise HotspotError("不支持的热点频段，请选择 5 GHz 优先、5 GHz 或 2.4 GHz")
        attempt_bands = _BAND_ATTEMPTS[band_key] if band_key is not None else (None,)

        runtime = _get_runtime()
        manager_cls = runtime.NetworkOperatorTetheringManager
        mac_backup = None
        mac_baseline = None
        pending_manager = None
        try:
            profile = runtime.NetworkInformation.get_internet_connection_profile()
            if profile is None:
                raise HotspotError("当前没有可用的互联网连接，请先让电脑连接网络")
            uplink_adapter = getattr(profile, "network_adapter", None)
            if uplink_adapter is None:
                raise HotspotError("当前互联网连接没有对应的网络适配器，无法共享")
            uplink_guid = _canonical_guid(uplink_adapter.network_adapter_id)

            capability = manager_cls.get_tethering_capability_from_connection_profile(profile)
            if capability != runtime.TetheringCapability.ENABLED:
                name = _enum_name(capability)
                reason = _CAPABILITY_MESSAGES.get(name, name)
                raise HotspotError(f"当前网络无法共享热点：{reason}")

            entries = _enumerate_wifi_adapters(runtime)
            if not entries:
                raise HotspotError("未找到 Wi-Fi 网卡，请连接 USB Wi-Fi 网卡后重试")
            available = dict(entries)

            if adapter_id is None:
                chosen_guid = next((guid for guid in available if guid != uplink_guid), None)
                if chosen_guid is None:
                    raise HotspotError(
                        "当前唯一可用的 Wi-Fi 网卡正在提供互联网，不能同时作为热点网卡。"
                        "请插入另一张 Wi-Fi 网卡，或改用有线网络上网。"
                    )
            else:
                chosen_guid = _canonical_guid(adapter_id)
                if chosen_guid not in available:
                    raise HotspotError("所选 Wi-Fi 网卡已不存在，请刷新网卡列表后重试")
                if chosen_guid == uplink_guid:
                    raise HotspotError(
                        "所选 Wi-Fi 网卡正在提供互联网，不能同时作为热点网卡。"
                        "请选择另一张 Wi-Fi 网卡；如果只有这一张，请改用有线网络上网后再共享。"
                    )

            target = available[chosen_guid]
            scanner_guid = _choose_band_scanner(available, chosen_guid, uplink_guid)
            dns_repaired = False
            driver_mode_changed = False
            first_failure = None
            final_manager = None
            final_actual_band = None
            final_actual_bssid = None
            active_band = None
            active_ssid = ssid
            if custom_mac_value is not None:
                if scanner_guid is None:
                    raise HotspotError(
                        "验证自定义 MAC 的实际热点 BSSID 需要另一张 Wi-Fi 网卡。"
                        "请保留一张用于上网的 Wi-Fi 网卡，或用有线网络提供上行；"
                        "否则无法确认驱动是否应用了该地址，未修改网卡。"
                    )
                # 先读取所选物理网卡的 WFD 虚拟地址基线，再写 NetworkAddress 并重载。
                mac_baseline = _capture_hotspot_mac_baseline(chosen_guid)
                try:
                    mac_backup = _prepare_driver_mac(chosen_guid, custom_mac_value)
                except Exception as exc:
                    # 重载失败且还原也失败时，_prepare_driver_mac 把原始备份挂在异常上。
                    # 必须在最外层失败处理前接住它，才能保留驱动参数供重试还原。
                    pending_backup = getattr(exc, "pending_mac_backup", None)
                    if pending_backup is not None:
                        mac_backup = pending_backup
                    raise
                target = _wait_for_wifi_adapter(runtime, chosen_guid)
                _wait_for_adapter_physical_mac(chosen_guid, custom_mac_value)

            for index, attempt_band in enumerate(attempt_bands):
                attempt_ssid = alt_ssid if attempt_band == "2.4" and alt_ssid is not None else ssid
                attempt_dns_repaired = False
                attempt_actual_band = None
                attempt_actual_bssid = None
                try:
                    target_band = _resolve_band(runtime, attempt_band)
                    driver_policy = _prepare_driver_band(chosen_guid, attempt_band)
                    if driver_policy.changed:
                        driver_mode_changed = True
                        # 网卡被重启过，旧 WinRT 对象可能失效，必须使用重新枚举的对象。
                        target = _wait_for_wifi_adapter(runtime, chosen_guid)
                    manager = manager_cls.create_from_connection_profile(profile, target.network_adapter)
                    if manager is None:
                        raise HotspotError("Windows 无法为该网卡创建热点管理器（网卡可能不支持移动热点）")
                    try:
                        _configure_and_start(runtime, manager, attempt_ssid, passphrase, target_band)
                        if not _probe_ics_dns():
                            # SharedAccess 进程偶尔会保留旧的 DNS 代理状态。仅重启热点
                            # 不够，需要重置 ICS 服务后用新的管理器重新配置并启动热点。
                            _stop_tethering_manager(runtime, manager, "停止热点以修复 DNS")
                            # 真机回归：重置 ICS 后直接在这张老 MediaTek 网卡上重启承载网络，
                            # WinRT 仍回报 FIVE_GIGAHERTZ，但独立扫描实测已回落到 2.4 GHz。
                            # 停止/重置后须重新按本次尝试频段准备驱动，并用重启后的新网卡对象。
                            recovery_policy = _prepare_driver_band(chosen_guid, attempt_band)
                            if recovery_policy.changed:
                                driver_mode_changed = True
                                target = _wait_for_wifi_adapter(runtime, chosen_guid)
                            _restart_ics_service()
                            repaired_manager = manager_cls.create_from_connection_profile(profile, target.network_adapter)
                            if repaired_manager is None:
                                raise HotspotError("重置网络共享服务后，Windows 无法重新创建热点管理器")
                            manager = repaired_manager
                            _configure_and_start(runtime, manager, attempt_ssid, passphrase, target_band)
                            if not _probe_ics_dns():
                                raise HotspotError(
                                    "热点已启动，但 Windows 的 DNS 代理仍无法解析域名。"
                                    "请检查电脑当前是否能正常上网和解析域名，然后重试。"
                                )
                            attempt_dns_repaired = True
                        # WinRT 的配置值不代表无线电真的应用了频段/MAC。用另一张 Wi-Fi 网卡
                        # 独立扫描信标；自定义 MAC 模式还必须实测 BSSID 与填写地址或派生值匹配。
                        if custom_mac_value is not None:
                            observation = _observe_actual_hotspot(attempt_ssid, scanner_guid)
                            if observation is None:
                                raise HotspotError(
                                    f"热点已启动，但另一张 Wi-Fi 网卡在 {_BAND_SCAN_TIMEOUT:g} 秒内"
                                    "没有扫描到该热点，无法验证自定义 MAC 对应的实际 BSSID。"
                                    "请确认热点网卡正在发射信号并更新其驱动后重试。"
                                )
                            attempt_actual_band = observation.band
                            attempt_actual_bssid = observation.bssid
                            current_wfd_macs = _current_hotspot_wifi_direct_macs(mac_baseline)
                            _check_observed_bssid(
                                custom_mac_value, attempt_actual_bssid, current_wfd_macs, mac_baseline
                            )
                            _check_observed_band(attempt_band, attempt_actual_band)
                        elif attempt_band is not None and scanner_guid is not None:
                            attempt_actual_band = _verify_actual_band(attempt_ssid, scanner_guid)
                            if attempt_actual_band is None and attempt_band in ("2.4", "5"):
                                raise HotspotError(
                                    f"热点已启动，但另一张 Wi-Fi 网卡在 {_BAND_SCAN_TIMEOUT:g} 秒内"
                                    "没有扫描到该热点，无法确认实际频段。请确认热点网卡正在发射信号，"
                                    "更新其驱动后重试；也可改选“2.4 GHz”频段。"
                                )
                            _check_observed_band(attempt_band, attempt_actual_band)
                    except Exception as attempt_exc:
                        # 不要留下一个已经启动、却未登记到本管理器且 DNS/频段不合格的热点。
                        # 如果清理本身失败，绝不能把「清理失败」当成可回退的普通启动失败：
                        # 必须保留管理器与驱动备份，让用户重试关闭并还原。
                        try:
                            _stop_tethering_manager(runtime, manager, "清理未完成的热点")
                        except Exception as cleanup_exc:
                            failure = (
                                attempt_exc if isinstance(attempt_exc, HotspotError)
                                else HotspotError(f"启动热点失败：{attempt_exc}")
                            )
                            combined = HotspotError(
                                f"{failure}\n此外，关闭未完成的热点失败，热点可能仍在运行：{cleanup_exc}"
                            )
                            combined.pending_cleanup_manager = manager
                            raise combined from cleanup_exc
                        raise
                except Exception as exc:
                    if attempt_dns_repaired:
                        dns_repaired = True
                    if getattr(exc, "pending_cleanup_manager", None) is not None:
                        # 清理失败时禁止继续尝试下一频段（否则新尝试会覆盖待清理的管理器）。
                        pending_manager = exc.pending_cleanup_manager
                        raise exc
                    attempt_error = exc if isinstance(exc, HotspotError) else HotspotError(f"启动热点失败：{exc}")
                    if index + 1 < len(attempt_bands):
                        # 这次尝试的启动失败原因只用于成功回退后的说明或最终合并错误。
                        first_failure = str(attempt_error)
                        continue
                    if len(attempt_bands) > 1 and first_failure is not None:
                        raise HotspotError(
                            "5 GHz 优先启动失败，且回退到 2.4 GHz 也未成功。\n"
                            f"5 GHz：{first_failure}\n"
                            f"2.4 GHz：{attempt_error}"
                        ) from exc
                    if attempt_error is exc:
                        raise
                    raise attempt_error from exc
                else:
                    # 本次尝试通过全部启动、DNS 和独立频段校验，成为最终热点。
                    if attempt_dns_repaired:
                        dns_repaired = True
                    final_manager = manager
                    final_actual_band = attempt_actual_band
                    final_actual_bssid = attempt_actual_bssid
                    active_band = attempt_band
                    active_ssid = attempt_ssid
                    break

            if final_manager is None:
                raise HotspotError("启动热点失败：没有可用的频段尝试")
        except Exception as exc:
            failure = exc if isinstance(exc, HotspotError) else HotspotError(f"启动热点失败：{exc}")
            pending_backup_failure = getattr(exc, "pending_mac_backup", None) is not None
            if pending_manager is None and not pending_backup_failure and mac_backup is not None:
                try:
                    _restore_driver_mac(mac_backup)
                except HotspotError as restore_exc:
                    failure = HotspotError(f"{failure}\n此外，{restore_exc}")
                    pending_backup_failure = True
            if pending_manager is not None or pending_backup_failure:
                # 热点可能仍在运行，或自定义 MAC 仍留在驱动参数里。保留所有恢复凭据，
                # 只有 stop_hotspot 重试成功后才会清除；create_hotspot 也必须拒绝再次启动。
                self._tethering_manager = pending_manager
                self.adapter_id = chosen_guid
                self.ssid = active_ssid
                self.passphrase = passphrase
                self.band = band_key
                self.effective_band = active_band
                self.actual_band = None
                self.fallback_from = None
                self.fallback_reason = None
                self.dns_repaired = dns_repaired
                self.driver_mode_changed = driver_mode_changed
                self.custom_mac = custom_mac_value if mac_backup is not None else None
                self.actual_bssid = None
                self._mac_backup = mac_backup
                self.pending_cleanup = True
                self.is_running = True
                if failure is exc:
                    raise
                raise failure from exc
            if failure is exc:
                raise
            raise failure from exc

        self._tethering_manager = final_manager
        self.adapter_id = chosen_guid
        self.ssid = active_ssid
        self.passphrase = passphrase
        self.band = band_key
        self.effective_band = active_band
        self.actual_band = final_actual_band
        self.fallback_from = "5" if first_failure is not None else None
        self.fallback_reason = first_failure
        self.dns_repaired = dns_repaired
        self.driver_mode_changed = driver_mode_changed
        self.custom_mac = custom_mac_value
        self.actual_bssid = final_actual_bssid
        self._mac_backup = mac_backup
        self.pending_cleanup = False
        self.is_running = True

    def stop_hotspot(self) -> None:
        """停止本管理器创建/遗留的热点并还原 MAC；任一步失败都保留状态供重试。"""
        if self._tethering_manager is None and self._mac_backup is None:
            self.is_running = False
            self.pending_cleanup = False
            return

        manager = self._tethering_manager
        if manager is not None:
            try:
                runtime = _get_runtime()
                _stop_tethering_manager(runtime, manager, "停止热点")
            except HotspotError:
                raise
            except Exception as exc:
                raise HotspotError(f"停止热点失败：{exc}") from exc

        backup = self._mac_backup
        if backup is not None:
            # 还原失败时保留两个恢复凭据，界面可再次点击关闭以重试还原。
            _restore_driver_mac(backup)

        self._tethering_manager = None
        self.adapter_id = None
        self.ssid = None
        self.passphrase = None
        self.band = None
        self.dns_repaired = False
        self.actual_band = None
        self.effective_band = None
        self.fallback_from = None
        self.fallback_reason = None
        self.driver_mode_changed = False
        self.custom_mac = None
        self.actual_bssid = None
        self._mac_backup = None
        self.pending_cleanup = False
        self.is_running = False



def hotspot_is_active() -> Optional[bool]:
    """只读查询 Windows Wi-Fi 热点是否已开启；无法确认时返回 None。"""
    try:
        runtime = _get_runtime()
        profile = runtime.NetworkInformation.get_internet_connection_profile()
        if profile is None:
            return None
        off = runtime.TetheringOperationalState.OFF
        checked = 0
        for _guid, wifi_adapter in _enumerate_wifi_adapters(runtime):
            manager = runtime.NetworkOperatorTetheringManager.create_from_connection_profile(
                profile, wifi_adapter.network_adapter
            )
            if manager is None:
                return None
            checked += 1
            if manager.tethering_operational_state != off:
                return True
        # 没有网卡、或任一管理器无法读取时，都不能证明热点已全部关闭；
        # 只有所有有效管理器都明确回报 OFF 才返回 False。
        return False if checked else None
    except Exception:
        return None
