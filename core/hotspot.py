"""Windows 移动热点控制（基于 WinRT NetworkOperatorTetheringManager）。

Wi-Fi 网卡负责发射热点，上行网络则使用 Windows 当前的互联网连接
（可以是另一张 Wi-Fi 网卡，也可以是以太网）。DHCP、NAT 与地址分配由
Windows 移动热点服务完成，本模块只负责选择网卡、配置热点与启停。
"""

from __future__ import annotations

import datetime
import json
import os
import re
import socket
import struct
import subprocess
import time
import threading
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from enum import Enum
from types import SimpleNamespace
from typing import Optional

from core import hosted_network, netprobe, recovery
from core.netprobe import query_net_adapters as _query_native_net_adapters
from core.protected_paths import ProtectedPathError, ensure_state_subdirectory
from core.version import APP_VERSION

try:
    import winreg
except ImportError:  # 应用只面向 Windows；保留显式报错的可测试性。
    winreg = None


_WIFI_ENUM_TIMEOUT = 10.0
_CONFIGURE_TIMEOUT = 20.0
_START_TIMEOUT = 30.0
_STOP_TIMEOUT = 30.0
_STATE_TIMEOUT = 10.0

# 旧式承载网络兼容路径默认停用：它仍使用 netsh 命令行传递明文密钥，并在
# bind_ics 中覆盖已有共享。类型化 wlanapi 迁移与不覆盖既有共享完成前，
# 只允许在隔离的离线测试中显式打开；正式产品绝不进入该路径。
_LEGACY_HOSTED_NETWORK_ENABLED = False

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

# 启动超时多由老 USB 网卡驱动在 StartTethering 阶段无响应、被 Windows 重置引起。
_START_TIMEOUT_HINT = (
    "启动超时通常说明所选 Wi-Fi 网卡驱动没有响应或被 Windows 重置；"
    "请重新插拔 USB 无线网卡或重启电脑后再试。"
)
_START_TIMEOUT_CLEANUP_HINT = (
    "启动超时且停止接口也没有响应，通常是所选 USB Wi-Fi 网卡驱动被 Windows 重置或卡住了。"
    "请重新插拔该 USB 无线网卡或重启电脑后再试；重启后再次打开本工具即可，待清理状态不会保留。"
    "也可以从托盘菜单直接退出本工具，等驱动恢复后重新打开。"
)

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
_WFD_RECOVERY_TIMEOUT = 15.0
_BAND_LABELS = {"2.4": "2.4 GHz", "5": "5 GHz", "6": "6 GHz"}
# 信标扫描是独立频段证据：显式固定频段必须实测匹配；仅“自动/保留原设置”
# 允许未实测但只能报告“未确认”，不能宣称实际频段。
_BAND_SCAN_TIMEOUT = 8.0

# 启动后的 WFD 接口状态可能比 WinRT 返回稍晚更新；看到其他卡的活动 WFD 时
# 给一个短确认窗口，避免把尚未刷新的状态误报为错绑，同时远早于 8 秒信标扫描。
_HOTSPOT_BINDING_WAIT_TIMEOUT = 2.0
_HOTSPOT_BINDING_POLL_INTERVAL = 0.15
# 共享网关只读确认：WinRT 报 ON 后，SharedAccess 还需要数秒才会把固定 ICS
# 网关地址分配给热点虚拟网卡；2.5 秒在真机上会在网关就绪前误判失败。
_SHARE_CONFIRM_TIMEOUT = 10.0
_SHARE_CONFIRM_POLL_INTERVAL = 0.2

# Windows 移动热点（ICS）的固定网关也是其内置 DNS 代理的地址。
_ICS_GATEWAY = "192.168.137.1"
_ICS_GATEWAY_PREFIX_LENGTH = 24
_DNS_PROBE_NAME = "www.msftconnecttest.com"
_DNS_PROBE_TIMEOUT = 0.65
# 后台只读探测，不阻塞启动。共享服务重建 DNS 代理可能需要等第一次客户端关联，
# 首轮 30 秒观察不足以判定代理失效；失败后由界面定时复查，恢复后清除告警。
_DNS_PROBE_WINDOW = 30.0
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


class _HotspotAdapterBindingError(HotspotError):
    """WinRT 报告热点已开启，但实际承载网络的虚拟接口属于另一张物理网卡。"""


class ObservedBandMismatch(HotspotError):
    """独立扫描看到了热点，但实际发射频段与请求不符。"""

    def __init__(self, requested: str, observed: str, message: str):
        super().__init__(message)
        self.requested = requested
        self.observed = observed


class TetheringStartTimeout(HotspotError):
    """StartTetheringAsync 在限定时间内未完成（驱动可能无响应或被系统重置）。"""


class WifiEnumerationTimeout(HotspotError):
    """WiFiAdapter.find_all_adapters_async 在限定时间内未完成（枚举被异常网卡拖住）。"""


@dataclass(frozen=True)
class DriverHealth:
    """自动修复前对所选网卡的只读健康评估；health 细节缺失时保守拒绝。"""

    checked: bool
    healthy: bool
    reasons: tuple[str, ...] = ()


class DriverHealthBlocked(HotspotError):
    """所选网卡健康检查未通过，禁止自动写驱动参数或重启网卡。"""

    def __init__(self, health: DriverHealth, message: str):
        super().__init__(message)
        self.health = health


class DriverRepairLimitExceeded(HotspotError):
    """本次启动的受控自动驱动修复次数已用尽。"""


class ExternalHotspotConflict(HotspotError):
    """检测到不属于本管理器的高活动热点或虚拟接口，禁止接管。"""


class HighImpactRecoveryRequired(HotspotError):
    """缺少高影响恢复所需的单次明确授权，或授权动作不匹配/已使用。"""

    def __init__(self, message: str, action: Optional[HighImpactAction] = None):
        super().__init__(message)
        self.action = action


class HighImpactAction(str, Enum):
    """需要与普通启动分离、单独获得用户授权的系统级恢复动作。"""

    RESTART_WLAN_SERVICE = "restart_wlan_service"
    RESET_SHARED_ACCESS = "reset_shared_access"


class HighImpactRecoveryAuthorization:
    """一次性高影响恢复授权；必须由用户在启动之外明确作出，不能由适配器代授。"""

    def __init__(self, action: HighImpactAction):
        if not isinstance(action, HighImpactAction):
            raise ValueError("不支持的高影响恢复授权动作")
        self.action = action
        self._consumed = False

    @property
    def consumed(self) -> bool:
        return self._consumed

    def ensure_available(self, action: HighImpactAction) -> None:
        if action is not self.action:
            raise HighImpactRecoveryRequired(
                "这次高影响恢复授权与需要执行的动作不匹配，已拒绝执行；请重新明确授权对应动作。",
                action,
            )
        if self._consumed:
            raise HighImpactRecoveryRequired(
                "这次高影响恢复授权已经使用过，不能再次执行；如仍需恢复，请重新明确授权。",
                action,
            )

    def consume(self, action: HighImpactAction) -> None:
        self.ensure_available(action)
        self._consumed = True


@dataclass
class DriverRepairBudget:
    """一次完整启动最多允许的自动驱动修复次数；写入与重载都先消耗额度。"""

    limit: int = 1
    used: int = 0
    actions: list[str] = field(default_factory=list)

    def consume(self, action: str) -> None:
        if self.used >= self.limit:
            raise DriverRepairLimitExceeded(
                "本次启动已经执行过一次受控驱动修复；为避免反复重置网卡导致驱动卡死，"
                "已停止继续自动改写频段或重启网卡。请稍后重试；若仍失败，请更新网卡驱动。"
            )
        self.used += 1
        self.actions.append(action)


_ACTIVE_DRIVER_REPAIR_GATE: ContextVar[Optional[object]] = ContextVar(
    "canwifi_driver_repair_gate", default=None
)


@contextmanager
def _driver_repair_scope(gate):
    token = _ACTIVE_DRIVER_REPAIR_GATE.set(gate)
    try:
        yield
    finally:
        _ACTIVE_DRIVER_REPAIR_GATE.reset(token)


def _authorize_driver_repair(action: str) -> None:
    gate = _ACTIVE_DRIVER_REPAIR_GATE.get()
    if gate is not None:
        gate(action)


@dataclass(frozen=True)
class WifiAdapterInfo:
    """一张可用于创建热点的 Wi-Fi 网卡。id 是系统网卡 GUID。"""

    id: str
    name: str
    description: str
    status: str
    is_uplink: bool
    # 驱动明确支持旧式承载网络且没有 Wi-Fi Direct 子卡；该路线只发射 2.4 GHz。
    legacy_only: bool = False

    @property
    def display_name(self) -> str:
        if self.name and self.description and self.name.casefold() != self.description.casefold():
            return f"{self.name} — {self.description}"
        return self.name or self.description or self.id


@dataclass(frozen=True)
class DriverBandPolicy:
    """一次启动对驱动 Channel Mode 的处理结果；changed 表示本次实际重载了网卡。"""

    supported: bool = False
    changed: bool = False
    previous_mode: Optional[int] = None
    applied_mode: Optional[int] = None
    # 持久恢复记录标识；不参与策略值比较，仅用于本次启动成功核验后解决记录。
    recovery_id: Optional[str] = field(default=None, compare=False)


class HotspotLifecycleState(str, Enum):
    """后端热点的唯一持久生命周期；界面只读此状态，不自行推断。"""

    STOPPED = "stopped"
    STARTING = "starting"
    RUNNING = "running"
    STOPPING = "stopping"
    CLEANUP_PENDING = "cleanup_pending"


@dataclass(frozen=True)
class HotspotLifecycle:
    """供界面和诊断读取的不可变生命周期快照。"""

    state: HotspotLifecycleState
    active: bool
    cleanup_pending: bool
    cleanup_after_start_timeout: bool


class VerificationState(str, Enum):
    """绑定、共享和频段三项独立事实；未知或未实测绝不等同于确认。"""

    CONFIRMED = "confirmed"
    UNCONFIRMED = "unconfirmed"
    FAILED = "failed"


_LIFECYCLE_TRANSITIONS = {
    HotspotLifecycleState.STOPPED: frozenset({HotspotLifecycleState.STARTING, HotspotLifecycleState.STOPPING}),
    HotspotLifecycleState.STARTING: frozenset({HotspotLifecycleState.RUNNING, HotspotLifecycleState.STOPPED, HotspotLifecycleState.CLEANUP_PENDING}),
    HotspotLifecycleState.RUNNING: frozenset({HotspotLifecycleState.STOPPING}),
    HotspotLifecycleState.STOPPING: frozenset({HotspotLifecycleState.STOPPED, HotspotLifecycleState.CLEANUP_PENDING}),
    HotspotLifecycleState.CLEANUP_PENDING: frozenset({HotspotLifecycleState.STOPPING, HotspotLifecycleState.STOPPED}),
}


@dataclass(frozen=True)
class _ChannelModeEntry:
    subkey: str
    mode: int
    value_type: int
    adapter_guid: Optional[str] = None


@dataclass(frozen=True)
class _AdapterMacBackup:
    """写入 NetworkAddress 前，所选网卡驱动参数的原始值（用于停止或失败时还原）。"""

    adapter_guid: str
    subkey: str
    had_value: bool
    value: object = None
    value_type: Optional[int] = None


@dataclass(frozen=True)
class _LegacyHotspotSession:
    """旧式承载网络需要在停止/重试时恢复的系统状态（不保存密码）。"""

    adapter_id: str
    uplink_id: str
    hosted_adapter_id: Optional[str] = None
    ics_bound: bool = False
    hosted_running: bool = False
    disabled_adapters: tuple = ()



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


def _wait(operation, timeout: float, what: str, *, timeout_exc: type[HotspotError] = HotspotError):
    """同步等待 WinRT IAsyncOperation；PyWinRT 的异步对象不依赖 asyncio。"""
    runtime = _get_runtime()
    deadline = time.monotonic() + timeout
    while operation.status == runtime.AsyncStatus.STARTED:
        if time.monotonic() >= deadline:
            try:
                operation.cancel()
            except Exception:
                pass
            raise timeout_exc(f"{what}超时（{timeout:g} 秒），请稍后重试")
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


# 停止接口已经报错时，给 WinRT 一个短暂的收敛窗口；随后只读核对独立网卡快照。
_STOP_CONFIRM_SETTLE_TIMEOUT = 1.0
_STOP_CONFIRM_INTERVAL = 0.3
_STOPPED_WFD_STATUSES = frozenset({"disconnected", "disabled", "dormant", "not present"})


def _native_snapshot_confirms_hotspot_off(adapter_guid: str) -> bool:
    """停止接口失败后，连续两次只读核对所选网卡的 WFD 子接口均已停止。"""
    wanted = _canonical_guid(adapter_guid)
    for sample in range(2):
        try:
            entries = _query_net_adapters()
        except Exception:
            return False
        if not isinstance(entries, dict):
            return False
        chosen = entries.get(wanted)
        if not isinstance(chosen, dict):
            return False
        parent_pnp = _canonical_pnp_device_id(chosen.get("pnp_device_id"))
        if not parent_pnp:
            return False
        children = [
            item for item in entries.values()
            if isinstance(item, dict)
            and _is_wifi_direct_adapter(item)
            and _canonical_pnp_device_id(item.get("parent_device_id")) == parent_pnp
        ]
        # 没有子接口或状态未知时无法证明已关闭，不把枚举失败当作停止成功。
        if not children:
            return False
        if any(str(item.get("status") or "").strip().casefold() not in _STOPPED_WFD_STATUSES for item in children):
            return False
        if sample == 0 and _STOP_CONFIRM_INTERVAL > 0:
            time.sleep(_STOP_CONFIRM_INTERVAL)
    return True


def _query_net_adapters() -> dict:
    """优先用只读原生快照查询网卡及其父设备；失败时回退 PowerShell。

    PowerShell 只作为兼容回退，避免每次启动为两处相同查询各付一次进程冷启动。
    """
    native = _query_native_net_adapters()
    if native:
        return native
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
    try:
        adapters = list(_wait(
            operation, _WIFI_ENUM_TIMEOUT, "读取 Wi-Fi 网卡", timeout_exc=WifiEnumerationTimeout,
        ))
    except WifiEnumerationTimeout as exc:
        # 1.7.13 真机：MediaTek 驱动被 NDIS 重置后，Windows 的 WiFiAdapter 枚举会一直
        # 停在 STARTED（实测超过 60 秒），不只是本程序给的 10 秒太短。此时无法用
        # 另一张网卡单独绕过；给出可操作的恢复指引，避免用户只反复点击“刷新网卡”。
        raise HotspotError(
            f"读取 Wi-Fi 网卡超时（{_WIFI_ENUM_TIMEOUT:g} 秒），Windows 的 Wi-Fi 枚举没有响应。"
            "若此前热点异常退出，可能是 USB 无线网卡的驱动卡住；"
            "请拔插该 USB 无线网卡或重启电脑后再试。"
        ) from exc
    result = []
    for adapter in adapters:
        result.append((_canonical_guid(adapter.network_adapter.network_adapter_id), adapter))
    return result


def _is_legacy_only_adapter(adapter_guid: str, friendly: Optional[dict] = None, entries: Optional[dict] = None, is_uplink: bool = False) -> bool:
    """识别需要走 Hosted Network 的网卡，避免 WinRT 把热点错绑到另一张卡。

    只有驱动明确报告支持旧式承载网络，且系统里没有以这张物理网卡为父设备的
    Wi-Fi Direct 虚拟卡时才选择旧式路线；WinRT Wi-Fi Direct 工作正常的网卡
    （例如 Intel AX200）保持原路径。仅用 capability 判断不可靠：这台 MediaTek
    WDI 也报告 Wi-Fi Direct 能力，WinRT 却实际把承载接口建到了 Intel 上。
    """
    if is_uplink or not adapter_guid:
        return False
    if friendly is None:
        friendly = _query_net_adapters()
    if not isinstance(friendly, dict):
        return False
    info = friendly.get(_canonical_guid(adapter_guid))
    if not isinstance(info, dict):
        return False
    name = str(info.get("name") or "").strip()
    parent_pnp = _canonical_pnp_device_id(info.get("pnp_device_id"))
    if not name or not parent_pnp:
        return False
    if _adapter_has_wifi_direct_child(adapter_guid, friendly):
        return False
    try:
        return bool(hosted_network.supports_hosted_network(name))
    except Exception:
        return False


def _hosted_virtual_adapter_guid(friendly: dict) -> Optional[str]:
    for guid, info in (friendly or {}).items():
        if not isinstance(info, dict):
            continue
        description = str(info.get("description") or "").strip().casefold()
        if not description.startswith("microsoft hosted network virtual adapter"):
            continue
        if str(info.get("status") or "").strip().casefold() == "up":
            return _canonical_guid(guid)
    return None


def _wait_for_hosted_virtual_adapter(timeout: float = 12.0) -> str:
    deadline = time.monotonic() + timeout
    while True:
        guid = _hosted_virtual_adapter_guid(_query_net_adapters())
        if guid is not None:
            return guid
        if time.monotonic() >= deadline:
            raise HotspotError("旧式承载网络启动后没有出现可用的 Hosted 虚拟网卡，请检查网卡状态后重试。")
        time.sleep(0.4)


def _wait_for_hosted_virtual_adapter_stopped(timeout: float = 12.0) -> None:
    deadline = time.monotonic() + timeout
    while True:
        if _hosted_virtual_adapter_guid(_query_net_adapters()) is None:
            return
        if time.monotonic() >= deadline:
            raise HotspotError("Windows 没有在等待时间内停止旧式承载网络，热点可能仍在运行，请稍后重试关闭。")
        time.sleep(0.4)


def _wait_for_legacy_uplink(runtime, uplink_guid: str, timeout: float = 35.0) -> None:
    """恢复上行 Wi-Fi 后等待 Windows 重新提供指向同一网卡的互联网配置。"""
    deadline = time.monotonic() + timeout
    while True:
        try:
            current = runtime.NetworkInformation.get_internet_connection_profile()
            adapter = getattr(current, "network_adapter", None) if current is not None else None
            if adapter is not None and _canonical_guid(adapter.network_adapter_id) == uplink_guid:
                return
        except Exception:
            pass
        if time.monotonic() >= deadline:
            raise HotspotError("已启动旧式热点，但恢复 Wi-Fi 上行后 Windows 没有重新连上互联网；已尝试关闭热点并恢复网卡。")
        time.sleep(0.5)


def _wait_for_internet_uplink_profile(runtime, uplink_guid: str, timeout: float = _WFD_RECOVERY_TIMEOUT):
    """等待 Windows 在 WlanSvc 重启后重新把同一张网卡报告为当前互联网上行。"""
    deadline = time.monotonic() + timeout
    while True:
        try:
            current = runtime.NetworkInformation.get_internet_connection_profile()
            adapter = getattr(current, "network_adapter", None) if current is not None else None
            if adapter is not None and _canonical_guid(adapter.network_adapter_id) == uplink_guid:
                return current
        except Exception:
            pass
        if time.monotonic() >= deadline:
            raise HotspotError("恢复无线网络服务后，电脑没有重新连上原来的互联网连接，请检查 Wi-Fi 连接后重试。")
        time.sleep(0.5)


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
                    return _ChannelModeEntry(subkey, mode, value_type, adapter_guid)
            except OSError:
                continue
    return None


def _write_channel_mode(entry: _ChannelModeEntry, mode: int) -> None:
    """通过网卡高级属性写入 ChannelMode，让驱动收到配置变更（1.8.5 真机修复）。

    直接改注册表虽然回读正确，老 MediaTek netr28ux 驱动却不会实际切换频段；
    Set-NetAdapterAdvancedProperty 是 Windows 支持的属性写入路径。此函数只写值，
    不重启网卡；调用方仍负责恢复记录、健康门禁、额度与重载。
    """
    try:
        adapter_guid = str(uuid.UUID(str(entry.adapter_guid))).lower()
    except (ValueError, AttributeError, TypeError):
        raise OSError("缺少网卡标识，无法写入 ChannelMode 高级属性") from None
    if mode not in _CHANNEL_MODE_LABELS:
        raise OSError("不支持的 ChannelMode 目标值")
    script = r'''
$ErrorActionPreference = 'Stop'
$wanted = '{%s}'
try {
    $adapter = Get-NetAdapter -IncludeHidden -ErrorAction Stop |
        Where-Object { [string]$_.InterfaceGuid -eq $wanted } |
        Select-Object -First 1
} catch { exit 41 }
if ($null -eq $adapter) { exit 41 }
try {
    Set-NetAdapterAdvancedProperty -Name $adapter.Name -RegistryKeyword 'ChannelMode' -RegistryValue %d -NoRestart -ErrorAction Stop
} catch { exit 42 }
exit 0
''' % (adapter_guid, int(mode))
    try:
        completed = subprocess.run(
            [
                "powershell.exe", "-NoLogo", "-NoProfile", "-NonInteractive",
                "-ExecutionPolicy", "Bypass", "-Command", script,
            ],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=20, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise OSError("写入网卡 ChannelMode 高级属性失败：系统调用未完成") from exc
    if completed.returncode != 0:
        raise OSError(f"写入网卡 ChannelMode 高级属性失败（错误码 {completed.returncode}）")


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


def _adapter_has_wifi_direct_child(adapter_guid: str, friendly: Optional[dict] = None) -> bool:
    """所选物理网卡目前是否有以它为父设备、由 Windows 枚举的 WFD 虚拟卡。"""
    if friendly is None:
        friendly = _query_net_adapters()
    if not isinstance(friendly, dict):
        return False
    info = friendly.get(_canonical_guid(adapter_guid))
    if not isinstance(info, dict):
        return False
    parent_pnp = _canonical_pnp_device_id(info.get("pnp_device_id"))
    if not parent_pnp:
        return False
    for other in friendly.values():
        if not isinstance(other, dict) or not _is_wifi_direct_adapter(other):
            continue
        if _canonical_pnp_device_id(other.get("parent_device_id")) == parent_pnp:
            return True
    return False


def _adapter_display_label(info: dict, fallback: str = "") -> str:
    name = str(info.get("name") or "").strip()
    description = str(info.get("description") or "").strip()
    if name and description and name.casefold() != description.casefold():
        return f"{name}（{description}）"
    return name or description or fallback or "未知网卡"


def _active_wifi_direct_adapters(entries: object) -> list:
    """返回状态为 Up 的 WFD 虚拟接口及其父设备 PnP ID。"""
    active = []
    if not isinstance(entries, dict):
        return active
    for info in entries.values():
        if not isinstance(info, dict) or not _is_wifi_direct_adapter(info):
            continue
        if str(info.get("status") or "").strip().casefold() != "up":
            continue
        active.append((info, _canonical_pnp_device_id(info.get("parent_device_id"))))
    return active


def _reject_external_hotspot(entries: object) -> None:
    """已有活动的 WFD 接口或旧式承载时直接报告冲突，不停止、不接管。"""
    if not isinstance(entries, dict) or not entries:
        raise HotspotError(
            "无法读取网络适配器状态，不能确认是否已有热点正在运行，已停止启动；请稍后重试。"
        )
    active_wfd = _active_wifi_direct_adapters(entries)
    hosted_guid = _hosted_virtual_adapter_guid(entries)
    if not active_wfd and hosted_guid is None:
        return
    raise ExternalHotspotConflict(
        "检测到已有热点正在运行（活动的 Wi-Fi Direct 接口或旧式承载网络）。"
        "为避免接管其他程序或 Windows 设置的热点，canwifi 不会停止、重启或覆盖它。"
        "请先手动关闭已有热点，确认无线网络恢复后再重试。"
    )


def _check_active_hotspot_binding(adapter_guid: str, adapters: Optional[dict] = None) -> str:
    """确认正在承载热点的 Wi-Fi Direct 虚拟接口属于所选的物理 Wi-Fi 网卡。

    有些 Windows/Realtek 驱动组合会让 WinRT 的 StartTethering 返回成功，但实际
    把热点建到另一张无线网卡的 WFD 虚拟接口上。此时另一张卡作为独立扫描器无法
    收到自己发射的信标，最终只会误报“15 秒内没有扫描到”；必须在扫描前识别。
    只有系统明确报告属于所选物理网卡的活动 WFD 才算确认绑定。查询失败、
    看不到活动 WFD 或父设备关系不完整都表示无法确认，绝不当作成功。
    """
    entries = _query_net_adapters() if adapters is None else adapters
    if not isinstance(entries, dict) or not entries:
        raise HotspotError("无法确认热点实际绑定：无法读取当前网络适配器状态。")
    chosen = entries.get(_canonical_guid(adapter_guid))
    if not isinstance(chosen, dict):
        raise HotspotError("无法确认热点实际绑定：系统未报告所选热点网卡。")
    chosen_pnp = _canonical_pnp_device_id(chosen.get("pnp_device_id"))
    if not chosen_pnp:
        raise HotspotError("无法确认热点实际绑定：系统未提供所选网卡的父设备信息。")
    active = _active_wifi_direct_adapters(entries)
    if not active:
        raise HotspotError("无法确认热点实际绑定：系统未报告活动的 Wi-Fi Direct 热点接口。")
    own_guid = next((
        str(guid) for guid, info in entries.items()
        if isinstance(info, dict) and _is_wifi_direct_adapter(info)
        and str(info.get("status") or "").strip().casefold() == "up"
        and _canonical_pnp_device_id(info.get("parent_device_id")) == chosen_pnp
    ), None)
    if own_guid is not None:
        return own_guid
    if any(not parent for _, parent in active):
        raise HotspotError("无法确认热点实际绑定：活动的 Wi-Fi Direct 接口缺少父设备信息。")
    physical = [
        info for info in entries.values()
        if isinstance(info, dict) and not _is_wifi_direct_adapter(info)
    ]
    details = []
    for info, parent in active:
        interface = _adapter_display_label(info, str(info.get("name") or "").strip())
        parent_info = next((
            other for other in physical
            if _canonical_pnp_device_id(other.get("pnp_device_id")) == parent
        ), None)
        if parent_info is not None:
            details.append(f"「{interface}」，父设备为「{_adapter_display_label(parent_info)}」")
        else:
            details.append(f"「{interface}」")
    chosen_label = _adapter_display_label(chosen, _canonical_guid(adapter_guid))
    actual = "；".join(details)
    raise _HotspotAdapterBindingError(
        f"Windows 报告热点已开启，但实际承载热点的虚拟接口并不属于所选的「{chosen_label}」："
        f"{actual}。这说明 Windows 或所选网卡驱动把热点建到了另一张网卡上，所选网卡并未发射热点；"
        "这不是热点名称、密码或扫描结果的问题。请更新或重新安装所选网卡的官方驱动后重试。"
    )


def _wait_for_active_hotspot_binding(adapter_guid: str, timeout: Optional[float] = None) -> str:
    """等待 WFD 状态更新后，再判断热点实际绑定到了哪张物理网卡。

    WinRT 返回成功时，WFD 状态可能还未刷新，因此在确认窗口内轮询；只有所选卡
    的 WFD 明确为 Up 才放行。持续错绑抛归属错误，其他无法确认的情况超时抛错。
    """
    wait = _HOTSPOT_BINDING_WAIT_TIMEOUT if timeout is None else timeout
    deadline = time.monotonic() + max(0.0, float(wait))
    pending_error = None
    while True:
        adapters = _query_net_adapters()
        try:
            return _check_active_hotspot_binding(adapter_guid, adapters)
        except HotspotError as exc:
            pending_error = exc
        now = time.monotonic()
        if now >= deadline:
            raise pending_error if pending_error is not None else HotspotError(
                "无法确认热点实际绑定：确认窗口内未收到所选网卡的活动 Wi-Fi Direct 接口。"
            )
        time.sleep(min(_HOTSPOT_BINDING_POLL_INTERVAL, max(0.0, deadline - now)))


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


def _recovery_records_path() -> str:
    """恢复记录与遥测分离，只保存在管理员受保护的 ProgramData 状态目录。

    普通用户可写的本地应用数据目录里的恢复记录可被篡改或替换，高权限
    进程不能据此改写驱动注册表；目录无法创建或未通过保护校验时直接拒绝。
    """
    try:
        directory = ensure_state_subdirectory("recovery")
    except ProtectedPathError as exc:
        raise recovery.RecoveryRecordError(str(exc)) from exc
    return os.path.join(str(directory), "records.json")


def _persist_recovery_record(record: recovery.RecoveryRecord) -> recovery.RecoveryRecord:
    """在修改任何持久驱动设置前落盘并回读；失败则不允许继续修改。"""
    try:
        recovery.RecoveryRecordStore(_recovery_records_path()).upsert(record)
    except recovery.RecoveryRecordError as exc:
        raise HotspotError(
            "无法在修改网卡驱动参数前安全保存恢复记录，未修改驱动。"
            "请检查受保护的公共应用数据目录写入权限，或恢复记录文件是否损坏后重试。"
        ) from exc
    return record


def _resolve_recovery_record(record_id: str) -> bool:
    """删除已恢复或已被成功启动接受的一条记录；失败时保留记录供下次核对。"""
    try:
        return recovery.RecoveryRecordStore(_recovery_records_path()).remove(record_id)
    except recovery.RecoveryRecordError:
        return False


def _resolve_recovery_records(record_ids) -> bool:
    resolved = True
    for record_id in dict.fromkeys(record_ids):
        if record_id and not _resolve_recovery_record(record_id):
            resolved = False
    return resolved


def _resolve_recovery_target(kind: str, adapter_guid: str, registry_subkey: str) -> bool:
    try:
        recovery.RecoveryRecordStore(_recovery_records_path()).remove_matching(
            kind=kind, adapter_guid=adapter_guid, registry_subkey=registry_subkey
        )
        return True
    except recovery.RecoveryRecordError:
        return False


def _load_pending_recovery_records() -> tuple:
    try:
        return recovery.RecoveryRecordStore(_recovery_records_path()).load()
    except recovery.RecoveryRecordError as exc:
        raise HotspotError(
            "无法读取未完成的驱动恢复记录，为避免覆盖或丢失恢复信息，已停止启动。"
            "请检查受保护的公共应用数据目录的写入权限，或记录文件是否损坏。"
        ) from exc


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
        record = recovery.new_recovery_record(
            kind=recovery.KIND_NETWORK_ADDRESS,
            adapter_guid=adapter_guid,
            registry_subkey=subkey,
            original_exists=backup.had_value,
            original_value=backup.value if backup.had_value else None,
            original_value_type=backup.value_type if backup.had_value else None,
            intended_value=mac_address.replace(":", ""),
            intended_value_type=winreg.REG_SZ,
        )
    except recovery.RecoveryRecordError as exc:
        raise HotspotError(
            "所选网卡原来的 MAC 驱动参数格式无法安全写入恢复记录，未修改网卡。"
            "为避免丢失原值，已停止设置自定义 MAC。"
        ) from exc
    # 必须先落盘并回读成功，之后才允许写注册表或重启网卡。
    _persist_recovery_record(record)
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
        actual = _read_network_address_backup(backup.adapter_guid, backup.subkey)
    except HotspotError as exc:
        raise HotspotError(
            "写回原来的 MAC 驱动参数后无法回读校验，恢复记录已保留。请保留管理员权限后重试关闭热点。"
        ) from exc
    value_matches = (
        not backup.had_value
        or (actual.value == backup.value and actual.value_type == backup.value_type)
    )
    if actual.had_value != backup.had_value or not value_matches:
        raise HotspotError(
            "写回原来的 MAC 驱动参数后回读校验未通过，恢复记录已保留。"
            "请保留管理员权限后重试关闭热点；如仍失败，请在设备管理器中检查该网卡的 NetworkAddress 设置。"
        )
    try:
        _restart_net_adapter(backup.adapter_guid)
    except Exception as exc:
        raise HotspotError(
            "已写回原来的 MAC 驱动参数，但重新加载热点网卡失败，恢复记录已保留。"
            "请确认网卡仍在位后重试关闭热点。"
        ) from exc
    # 只有回读原值并成功重载后才解决记录；清除失败时保留记录供下次启动核对。
    _resolve_recovery_target(recovery.KIND_NETWORK_ADDRESS, backup.adapter_guid, backup.subkey)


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


def _assess_driver_health(
    adapter_guid: str, entries: Optional[dict], *, require_wfd_child: bool = True
) -> DriverHealth:
    """只读判断所选网卡是否适合执行自动驱动修复；任何缺失或不一致都拒绝。"""
    if not isinstance(entries, dict) or not entries:
        return DriverHealth(False, False, ("network_snapshot_unavailable",))
    info = entries.get(adapter_guid)
    if not isinstance(info, dict):
        return DriverHealth(True, False, ("adapter_missing",))
    reasons = []
    status = str(info.get("status") or "").strip().casefold()
    if status not in {"up", "disconnected", "dormant"}:
        reasons.append("adapter_status_" + (status or "unknown"))
    raw_mac = str(info.get("mac_address") or "").strip()
    if not raw_mac:
        reasons.append("mac_missing")
    else:
        compact_mac = re.sub(r"[:\-.\s]", "", raw_mac).upper()
        if compact_mac and set(compact_mac) == {"0"}:
            reasons.append("mac_zero")
        else:
            try:
                normalize_mac_address(raw_mac)
            except HotspotError:
                reasons.append("mac_invalid")
    if not str(info.get("pnp_device_id") or "").strip():
        reasons.append("pnp_identity_missing")
    if require_wfd_child and not _adapter_has_wifi_direct_child(adapter_guid, entries):
        reasons.append("wfd_child_missing")
    # 缺少原生 PnP 健康元数据（旧 schema 1 或 PowerShell 回退快照）时不能证明
    # PnP 状态正常，不允许自动修复；频段已匹配的普通启动不经过这里。
    health_details = getattr(entries, "health", None)
    selected = health_details.get(adapter_guid) if isinstance(health_details, dict) else None
    if not isinstance(selected, dict):
        reasons.append("pnp_health_unavailable")
    else:
        if "pnp_problem" not in selected or "pnp_present" not in selected:
            reasons.append("pnp_health_unavailable")
        else:
            problem = selected.get("pnp_problem")
            if problem is not None:
                try:
                    if int(problem) != 0:
                        reasons.append(f"pnp_problem_{int(problem)}")
                except (TypeError, ValueError):
                    reasons.append("pnp_problem_unknown")
            if selected.get("pnp_present") is not True:
                reasons.append("pnp_not_present")
    return DriverHealth(True, not reasons, tuple(reasons))


def _prepare_driver_band(
    adapter_guid: str, band_key: Optional[str], *, force_reload: bool = False
) -> DriverBandPolicy:
    """让所选频段与驱动 ChannelMode 一致；只在确有该高级选项且值不同时改动所选网卡。

    MediaTek 驱动默认 1（2.4G + 5G）时无视 WinRT 的 5 GHz 请求。请求 5 GHz
    时切到 2（5G Only），请求 2.4 GHz 时切回 1。

    只有值真的改变时才写入并重启所选网卡；值已正确时不写注册表、不重启
    网卡，避免每次启动都打断网卡。只有启动后独立扫描确认“值正确但实际
    频段不符”时，调用方才以 force_reload=True 要求仅重载一次、不重复写值。
    实际发射频段仍由后续独立扫描验证。
    5 GHz 优先策略的两次尝试分别调用本函数。调整后不自动恢复；由下一次
    启动按新选择管理。
    """
    desired = _CHANNEL_MODE_REQUESTS.get(str(band_key).strip().lower()) if band_key is not None else None
    if desired is None:
        return DriverBandPolicy()
    entry = _find_channel_mode_entry(adapter_guid)
    if entry is None:
        return DriverBandPolicy()
    if entry.mode == desired:
        if force_reload:
            # 老 MediaTek 驱动可能保留上次发射频段，即使 ChannelMode 已正确。
            # 此时不重复写注册表，只重载所选热点网卡，让驱动重新读取当前值。
            _authorize_driver_repair("reload_only")
            _restart_net_adapter(adapter_guid)
            return DriverBandPolicy(True, True, entry.mode, entry.mode)
        return DriverBandPolicy(True, False, entry.mode, entry.mode)
    # 自动修复前先通过健康门禁并消耗本次启动的唯一修复额度。
    _authorize_driver_repair("write_and_reload")
    try:
        record = recovery.new_recovery_record(
            kind=recovery.KIND_CHANNEL_MODE,
            adapter_guid=adapter_guid,
            registry_subkey=entry.subkey,
            original_exists=True,
            original_value=entry.mode,
            original_value_type=entry.value_type,
            intended_value=desired,
            intended_value_type=entry.value_type,
        )
    except recovery.RecoveryRecordError as exc:
        raise HotspotError(
            "所选网卡原来的频段驱动参数无法安全写入恢复记录，未修改网卡。"
            "为避免丢失原值，已停止调整驱动频段设置。"
        ) from exc
    # 先原子落盘并回读恢复记录，再允许写 ChannelMode 或重启网卡。
    _persist_recovery_record(record)
    try:
        _write_channel_mode(entry, desired)
    except OSError as exc:
        raise HotspotError(
            "检测到所选 Wi-Fi 网卡的驱动频段模式（Channel Mode）会把 5 GHz 热点回落到 2.4 GHz；"
            "自动调整该驱动设置需要管理员权限。请以管理员身份运行 canwifi 后重试，"
            "或在设备管理器的网卡高级设置中把 Channel Mode 改为 5G Only。"
            "未修改驱动，恢复记录已保留，将在下次启动时核对。"
        ) from exc
    try:
        _restart_net_adapter(adapter_guid)
    except Exception as exc:
        gated = _ACTIVE_DRIVER_REPAIR_GATE.get() is not None
        restored = False
        try:
            _write_channel_mode(entry, entry.mode)
            readback = _find_channel_mode_entry(adapter_guid)
            if (
                readback is None
                or readback.mode != entry.mode
                or readback.value_type != entry.value_type
            ):
                raise HotspotError("回写原驱动模式后回读校验未通过")
            if not gated:
                _restart_net_adapter(adapter_guid)
            restored = True
        except Exception:
            restored = False
        if restored:
            if gated:
                # 受控路径不再为回滚做第二次自动重启，避免突破本次启动的唯一修复额度。
                # 原值已写回但网卡尚未重载，不能当作恢复完成；保留记录让下次健康启动先重载再清除。
                resolved = False
                message = (
                    "已写入频段设置，但重启网卡失败；已写回原驱动模式值，未再次自动重启网卡。"
                    "恢复记录已保留，将在下次启动时先重新加载网卡再核对。"
                )
            else:
                resolved = _resolve_recovery_record(record.id)
                message = "已写入频段设置，但重启网卡失败，已尝试恢复原驱动模式并重新加载网卡。"
            if not gated and not resolved:
                message += "恢复记录暂未清除，将在下次启动时自动核对。"
        else:
            message = (
                "已写入频段设置，但重启网卡失败；回写原驱动模式值失败，未能恢复原驱动模式，"
                "恢复记录已保留，未再次自动重启网卡。"
                if gated
                else "已写入频段设置，但重启网卡失败，且未能恢复原驱动模式，恢复记录已保留。"
            )
        if isinstance(exc, HotspotError):
            raise HotspotError(message + str(exc)) from exc
        raise HotspotError(message + "请刷新网卡列表后重试。") from exc
    return DriverBandPolicy(True, True, entry.mode, desired, record.id)


def _wait_for_wifi_adapter(
    runtime, adapter_guid: str, timeout: float = _DRIVER_RESTART_TIMEOUT,
    failure_message: str = "调好网卡频段模式后没有重新找到所选 Wi-Fi 网卡，请刷新网卡列表后重试。",
):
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
    raise HotspotError(failure_message)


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


def _check_observed_band(
    requested: Optional[str], observed: Optional[str], *, allow_unmeasured: bool = False
) -> VerificationState:
    """核对独立扫描频段；返回确认状态，硬约束无实测或错频时抛错。"""
    if observed is None:
        if requested in ("2.4", "5") and not allow_unmeasured:
            requested_name = _BAND_LABELS.get(requested, requested)
            raise HotspotError(
                f"无法确认热点实际频段：请求固定使用 {requested_name}，但独立扫描没有得到实测结果。"
                "为避免把未实测当作已满足固定频段要求，热点不会标记为启动成功；请稍后重试或检查扫描网卡。"
            )
        return VerificationState.UNCONFIRMED
    if requested in ("2.4", "5") and observed != requested:
        requested_name = _BAND_LABELS.get(requested, requested)
        observed_name = _BAND_LABELS.get(observed, observed)
        raise ObservedBandMismatch(
            requested, observed,
            f"请求的频段是 {requested_name}，但独立扫描实测为 {observed_name}。"
            "所选网卡的驱动或硬件没有按请求切换频段；请更新网卡驱动、更换支持该频段的网卡，"
            "或改选可用的频段后重试。"
        )
    return VerificationState.CONFIRMED if observed in ("2.4", "5") else VerificationState.UNCONFIRMED


def _observe_hotspot_sharing(uplink_guid: str, private_guid: str) -> VerificationState:
    """只读核对 WinRT 热点的真实共享网关与可用上行地址。

    现代移动热点由 WinRT 交给 SharedAccess 配置，实际生效时热点虚拟网卡会获得
    固定 ICS 网关 192.168.137.1/24，但旧式 HNetCfg COM 仍报告共享未启用。
    因此这里只认 IP Helper API 返回的地址事实，不把旧 COM 标志当作现代热点状态。
    """
    try:
        public_key = str(uuid.UUID(str(uplink_guid))).lower()
        private_key = str(uuid.UUID(str(private_guid))).lower()
    except (ValueError, AttributeError, TypeError):
        return VerificationState.UNCONFIRMED
    try:
        private_addresses = netprobe.read_ipv4_addresses(private_key)
        uplink_addresses = netprobe.read_ipv4_addresses(public_key)
        private_ok = any(
            item.address == _ICS_GATEWAY and item.prefix_length == _ICS_GATEWAY_PREFIX_LENGTH
            for item in private_addresses
        )
        uplink_ok = any(
            item.address != "0.0.0.0" and not item.address.startswith("169.254.")
            and 1 <= item.prefix_length <= 32
            for item in uplink_addresses
        )
    except Exception:
        return VerificationState.UNCONFIRMED
    return VerificationState.CONFIRMED if private_ok and uplink_ok else VerificationState.UNCONFIRMED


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


def _probe_ics_dns(cancel_event: Optional[threading.Event] = None) -> bool:
    """等待并在时间窗内反复验证 ICS 内置 DNS 代理确实能返回解析结果。

    热点刚启动时 SharedAccess 的 DNS 代理可能还要几秒就绪；只探测一次会把
    正常的启动误判为故障，导致不必要的共享服务重置和客户端掉线。
    可由后台线程调用；cancel_event 置位后尽快结束并返回 False。
    """
    if cancel_event is not None and cancel_event.is_set():
        return False
    deadline = time.monotonic() + _DNS_PROBE_WINDOW
    attempt = 0
    while True:
        if cancel_event is not None and cancel_event.is_set():
            return False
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
                    return not (cancel_event is not None and cancel_event.is_set())
        except (OSError, ValueError, struct.error):
            pass
        if cancel_event is not None and cancel_event.is_set():
            return False
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        wait = min(_DNS_PROBE_RETRY_INTERVAL, remaining)
        if cancel_event is None:
            time.sleep(wait)
        elif cancel_event.wait(wait):
            return False


def _restart_ics_service() -> None:
    """启动前重置 Windows 的 SharedAccess（ICS）服务，清理可能残留的失效状态。"""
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
            "启动前重置互联网连接共享（ICS）服务失败。"
            "请确认以管理员身份运行 canwifi 后重试，或直接再次启动热点。"
        ) from exc
    if completed.returncode != 0:
        raise HotspotError(
            "启动前重置互联网连接共享（ICS）服务失败"
            f"（错误码 {completed.returncode}）。请确认以管理员身份运行 canwifi 后重试，"
            "或直接再次启动热点。"
        )


def _ics_service_is_running() -> bool:
    """只读查询 SharedAccess 是否在运行；查询失败时保守返回 False。"""
    sc_exe = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "sc.exe")
    try:
        completed = subprocess.run(
            [sc_exe, "query", "SharedAccess"],
            capture_output=True, timeout=3, check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.SubprocessError):
        return False
    if completed.returncode != 0:
        return False
    match = re.search(rb"(?m)^\s*STATE\s*:\s*(\d+)\b", completed.stdout or b"")
    return bool(match and int(match.group(1)) == 4)


class _StartupTrace:
    """追加一条只含阶段耗时、频段和结果的启动记录，写失败绝不影响启动。"""

    def __init__(self, path: Optional[str]):
        self.path = path
        self.started = time.perf_counter()
        self.last = self.started
        self.stages = []
        self.context = {}
        self.finished = False

    def lap(self, stage: str) -> None:
        if self.finished:
            return
        now = time.perf_counter()
        self.stages.append({"stage": stage, "ms": round((now - self.last) * 1000, 1)})
        self.last = now

    def note(self, key: str, value) -> None:
        if not self.finished:
            self.context[key] = value

    def finish(self, outcome: str, error: Optional[BaseException] = None) -> None:
        if self.finished:
            return
        self.finished = True
        if not self.path:
            return
        record = {
            "time": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
            "version": APP_VERSION,
            "outcome": outcome,
            "total_ms": round((time.perf_counter() - self.started) * 1000, 1),
            "stages": self.stages,
            **self.context,
        }
        if error is not None:
            record["error_type"] = type(error).__name__
        try:
            directory = os.path.dirname(os.path.abspath(self.path))
            os.makedirs(directory, exist_ok=True)
            with open(self.path, "a", encoding="utf-8") as stream:
                stream.write(json.dumps(record, ensure_ascii=False) + "\n")
        except (OSError, TypeError, ValueError):
            pass


def _stop_tethering_manager(runtime, manager, what: str, adapter_guid: Optional[str] = None) -> bool:
    """停止一个 WinRT 热点管理器；已关闭时不重复调用 Stop。

    返回 True 表示 WinRT 停止接口报告错误/超时，但随后状态轮询或连续两次
    只读原生网卡快照已确认热点关闭。没有 adapter_guid 或无法确认时仍抛出
    原错误，绝不把超时直接当作停止成功。
    """
    if manager.tethering_operational_state == runtime.TetheringOperationalState.OFF:
        return False
    try:
        result = _wait(manager.stop_tethering_async(), _STOP_TIMEOUT, what)
        _check_result(result, what)
    except HotspotError as stop_error:
        deadline = time.monotonic() + _STOP_CONFIRM_SETTLE_TIMEOUT
        while manager.tethering_operational_state != runtime.TetheringOperationalState.OFF and time.monotonic() < deadline:
            time.sleep(0.1)
        if manager.tethering_operational_state == runtime.TetheringOperationalState.OFF:
            return True
        if adapter_guid and _native_snapshot_confirms_hotspot_off(adapter_guid):
            return True
        raise stop_error
    _wait_for_state(manager, runtime.TetheringOperationalState.OFF, _STATE_TIMEOUT, what)
    return False


def _configure_and_start(
    runtime, manager, ssid: str, passphrase: str, target_band, adapter_guid: Optional[str] = None
) -> None:
    """按新凭据（以及可选频段）配置当前热点并等待启动完成。

    调用方先确认没有外部热点，只配置并启动本次新建的管理器，不停止未知承载；
    启动或验证失败时由调用方清理本次创建的资源。
    """
    config = manager.get_current_access_point_configuration()
    config.ssid = ssid
    config.passphrase = passphrase
    if target_band is not None:
        config.band = target_band
    # ConfigureAccessPointAsync 是 IAsyncAction：成功时没有返回值/状态对象。
    _wait(manager.configure_access_point_async(config), _CONFIGURE_TIMEOUT, "配置热点")
    result = _wait(
        manager.start_tethering_async(), _START_TIMEOUT, "启动热点", timeout_exc=TetheringStartTimeout
    )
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

    def __init__(self, trace_path: Optional[str] = None):
        self.ssid: Optional[str] = None
        self.passphrase: Optional[str] = None
        self.adapter_id: Optional[str] = None
        # 生命周期是唯一持久真相源；旧布尔字段只作为只读/测试兼容视图。
        self._lifecycle_state = HotspotLifecycleState.STOPPED
        self._cleanup_after_start_timeout = False
        # 三项事实各自独立，仅在成功启动时写入；停止或失败后清空。
        self.binding_state: Optional[VerificationState] = None
        self.sharing_state: Optional[VerificationState] = None
        self.band_state: Optional[VerificationState] = None
        self.band: Optional[str] = None
        # 只在当前实例第一次真正进入 WinRT 启动路径前预检一次；不写任何敏感信息。
        self._trace_path = trace_path
        self._ics_preflight_done = False
        # 只有后台 DNS 探测失败，才在下一次启动前修复共享服务；首次启动不预检。
        self._ics_repair_pending = False
        self.ics_preflight_repaired = False
        self.actual_band: Optional[str] = None
        self.effective_band: Optional[str] = None
        self.fallback_from: Optional[str] = None
        self.fallback_reason: Optional[str] = None
        self.driver_mode_changed = False
        self.driver_repair_budget = DriverRepairBudget()
        # 停止接口报错但独立核对确认关闭时置 True，供界面如实说明。
        self.stop_used_fallback = False
        self.custom_mac: Optional[str] = None
        self.actual_bssid: Optional[str] = None
        self._mac_backup: Optional[_AdapterMacBackup] = None
        self._tethering_manager = None
        # 旧式承载网络不使用 WinRT 管理器，单独保存其共享/虚拟网卡清理凭据。
        self._legacy_session: Optional[_LegacyHotspotSession] = None
        self.legacy_mode = False
        # 备注：pending_cleanup / pending_cleanup_after_start_timeout 由生命周期派生。

    @property
    def lifecycle_state(self) -> HotspotLifecycleState:
        """当前生命周期状态；写入只能通过内部显式转移。"""
        return self._lifecycle_state

    @property
    def lifecycle(self) -> HotspotLifecycle:
        """不可变快照，供 GUI/诊断作为单一真相源。"""
        state = self._lifecycle_state
        cleanup = state is HotspotLifecycleState.CLEANUP_PENDING
        return HotspotLifecycle(
            state=state,
            active=state in (HotspotLifecycleState.RUNNING, HotspotLifecycleState.CLEANUP_PENDING),
            cleanup_pending=cleanup,
            cleanup_after_start_timeout=cleanup and self._cleanup_after_start_timeout,
        )

    def _transition(self, target: HotspotLifecycleState, *, after_start_timeout: bool = False) -> None:
        current = self._lifecycle_state
        if target is not current:
            if target not in _LIFECYCLE_TRANSITIONS.get(current, frozenset()):
                raise RuntimeError(f"非法热点状态转移：{current.value} -> {target.value}")
            self._lifecycle_state = target
        if target is HotspotLifecycleState.CLEANUP_PENDING:
            self._cleanup_after_start_timeout = bool(after_start_timeout)
        else:
            self._cleanup_after_start_timeout = False

    @property
    def is_running(self) -> bool:
        """兼容视图：仅表示热点/待清理资源仍由本管理器持有。"""
        return self.lifecycle.active

    @is_running.setter
    def is_running(self, value: bool) -> None:
        # 兼容历史测试直接注入运行态；生产代码只调用 _transition。
        if value:
            if not self.lifecycle.active:
                self._lifecycle_state = HotspotLifecycleState.RUNNING
                self._cleanup_after_start_timeout = False
        else:
            self._lifecycle_state = HotspotLifecycleState.STOPPED
            self._cleanup_after_start_timeout = False

    @property
    def pending_cleanup(self) -> bool:
        return self.lifecycle.cleanup_pending

    @pending_cleanup.setter
    def pending_cleanup(self, value: bool) -> None:
        # 兼容测试注入；不改写原生命周期之外的状态语义。
        if value:
            if self._lifecycle_state is not HotspotLifecycleState.CLEANUP_PENDING:
                self._lifecycle_state = HotspotLifecycleState.CLEANUP_PENDING
                self._cleanup_after_start_timeout = False
        else:
            self._cleanup_after_start_timeout = False
            if self._lifecycle_state is HotspotLifecycleState.CLEANUP_PENDING:
                self._lifecycle_state = HotspotLifecycleState.RUNNING

    @property
    def pending_cleanup_after_start_timeout(self) -> bool:
        return self.lifecycle.cleanup_after_start_timeout

    @pending_cleanup_after_start_timeout.setter
    def pending_cleanup_after_start_timeout(self, value: bool) -> None:
        if value:
            if self._lifecycle_state is not HotspotLifecycleState.CLEANUP_PENDING:
                self._lifecycle_state = HotspotLifecycleState.CLEANUP_PENDING
            self._cleanup_after_start_timeout = True
        else:
            self._cleanup_after_start_timeout = False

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
            is_uplink = uplink_guid is not None and guid == uplink_guid
            adapters.append(WifiAdapterInfo(
                id=guid, name=name, description=description,
                status=(info.get("status") or "").strip(),
                is_uplink=is_uplink,
                legacy_only=_is_legacy_only_adapter(guid, friendly, is_uplink=is_uplink),
            ))
        return sorted(adapters, key=lambda item: (item.is_uplink, item.display_name.casefold()))

    def probe_gateway_dns(self, cancel_event: Optional[threading.Event] = None) -> bool:
        """只读探测热点网关的 DNS 代理，不改变热点、网卡或共享服务状态。

        启动已不再等待该探测。调用方可在启动成功后于后台线程调用本方法；
        取消时返回 False，但调用方应自行区分“已取消”和“探测失败”。
        """
        ok = _probe_ics_dns(cancel_event)
        if cancel_event is not None and cancel_event.is_set():
            return False
        if ok:
            self._ics_repair_pending = False
        else:
            # 只记录供下一次用户主动启动时修复；不停止当前热点，也不改网卡。
            self._ics_repair_pending = True
            self._ics_preflight_done = False
        return ok

    def _confirm_hotspot_sharing(self, uplink_guid: str, private_guid: str) -> VerificationState:
        """在有界窗口内只读确认共享配对；无法确认则抛错，由调用方清理本次热点。"""
        deadline = time.monotonic() + max(0.0, float(_SHARE_CONFIRM_TIMEOUT))
        while True:
            state = _observe_hotspot_sharing(uplink_guid, private_guid)
            if state is VerificationState.CONFIRMED:
                return state
            now = time.monotonic()
            if now >= deadline:
                raise HotspotError(
                    "未能确认互联网共享已生效：热点虚拟网卡尚未获得 Windows 的 ICS 网关地址（192.168.137.1/24），"
                    "或上行网卡没有有效的 IPv4 地址。"
                    "热点不会标记为可用；请确认以管理员身份运行 canwifi、SharedAccess 服务正常后重试。"
                )
            time.sleep(min(_SHARE_CONFIRM_POLL_INTERVAL, max(0.0, deadline - now)))

    def _note_trace_lifecycle(self, trace: "_StartupTrace", error: Optional[BaseException] = None) -> None:
        """只记录修复预算、健康原因与生命周期结果，不写入任何凭据。"""
        trace.note("driver_repair_used", self.driver_repair_budget.used)
        trace.note("driver_repair_actions", list(self.driver_repair_budget.actions))
        trace.note("lifecycle_state", self.lifecycle_state.value)
        if isinstance(error, DriverHealthBlocked):
            trace.note("driver_health_reasons", list(error.health.reasons))

    def _recover_missing_wfd_with_authorization(
        self, runtime, friendly, chosen_guid: str, uplink_guid: str,
        authorization, trace: "_StartupTrace",
    ):
        """仅在用户单独授权且网卡健康时重启一次 WlanSvc，并确认所选网卡恢复出 WFD 端点。"""
        action = HighImpactAction.RESTART_WLAN_SERVICE
        if not isinstance(authorization, HighImpactRecoveryAuthorization):
            raise HighImpactRecoveryRequired(
                "所选网卡没有出现 Wi-Fi Direct 端点，无法启动现代热点。"
                "重启 Windows 无线网络服务会短暂断开 Wi-Fi，必须由用户单独授权，canwifi 不会自动执行；"
                "请重新插拔 USB 无线网卡或重启电脑后再试，或明确授权本次重启无线网络服务后重试。",
                action,
            )
        authorization.ensure_available(action)
        health = _assess_driver_health(chosen_guid, friendly, require_wfd_child=False)
        if not health.healthy:
            reasons = "、".join(health.reasons) or "状态未知"
            raise DriverHealthBlocked(
                health,
                f"所选 Wi-Fi 网卡健康状态未知或异常（{reasons}），即使已获授权也不会重启 Windows 无线网络服务。"
                "请重新插拔该 USB 无线网卡或重启电脑后再试。",
            )
        authorization.consume(action)
        trace.note("high_impact_action", action.value)
        try:
            hosted_network.restart_wlan_service()
        except Exception as exc:
            raise HotspotError(
                "已获授权重启 Windows 无线网络服务，但重启失败："
                f"{exc}。请确认 Wi-Fi 网卡仍在位，并手动检查网络后再试。"
            ) from exc
        recovery_deadline = time.monotonic() + _WFD_RECOVERY_TIMEOUT
        refreshed = friendly
        while True:
            refreshed = _query_net_adapters()
            if _adapter_has_wifi_direct_child(chosen_guid, refreshed):
                break
            remaining = recovery_deadline - time.monotonic()
            if remaining <= 0:
                break
            time.sleep(min(0.4, remaining))
        if not _adapter_has_wifi_direct_child(chosen_guid, refreshed):
            raise HotspotError(
                "已获授权重启 Windows 无线网络服务，但所选 Wi-Fi 网卡仍未出现 Wi-Fi Direct 端点；"
                "不会自动改用旧式热点，也不会再次重启服务。请重新插拔 USB 无线网卡或重启电脑后再试。"
            )
        profile = _wait_for_internet_uplink_profile(runtime, uplink_guid)
        target = _wait_for_wifi_adapter(
            runtime, chosen_guid,
            failure_message="恢复无线网络服务后没有重新找到所选 Wi-Fi 网卡，请刷新网卡列表后重试。",
        )
        entries = _enumerate_wifi_adapters(runtime)
        available = dict(entries)
        if chosen_guid not in available:
            raise HotspotError("恢复无线网络服务后没有重新找到所选 Wi-Fi 网卡，请刷新网卡列表后重试。")
        scanner_guid = _choose_band_scanner(available, chosen_guid, uplink_guid)
        trace.lap("wlan_service_restart")
        return profile, target, entries, available, scanner_guid

    def _reset_shared_access_with_authorization(
        self, friendly, authorization, trace: "_StartupTrace",
    ) -> None:
        """仅在后台 DNS 探测失败、无活动热点且用户单独授权时重置一次 SharedAccess。"""
        action = HighImpactAction.RESET_SHARED_ACCESS
        if not isinstance(authorization, HighImpactRecoveryAuthorization):
            return
        if authorization.action is not action or not self._ics_repair_pending or self._ics_preflight_done:
            return
        if not isinstance(friendly, dict) or not friendly:
            return
        if _active_wifi_direct_adapters(friendly) or _hosted_virtual_adapter_guid(friendly) is not None:
            return
        authorization.ensure_available(action)
        authorization.consume(action)
        self._ics_preflight_done = True
        trace.note("high_impact_action", action.value)
        try:
            _restart_ics_service()
        except Exception as exc:
            trace.note("ics_preflight_failed", True)
            raise HotspotError(
                "已获授权重置 Windows 互联网连接共享（ICS）服务，但重置失败："
                f"{exc}。热点未启动；请手动检查共享服务后再试。"
            ) from exc
        self._ics_repair_pending = False
        self.ics_preflight_repaired = True
        trace.note("ics_preflight_reset", True)
        trace.lap("ics_preflight_reset")

    def _recover_pending_driver_records(
        self, adapter_guid: str, friendly: dict, trace: "_StartupTrace",
    ) -> bool:
        """启动前核对所选网卡未完成的驱动修改；只在目标、当前值与健康全部匹配时恢复原值。"""
        target_guid = str(adapter_guid).lower()
        records = [
            record for record in _load_pending_recovery_records()
            if record.adapter_guid == target_guid
        ]
        if not records:
            return False
        health = _assess_driver_health(adapter_guid, friendly, require_wfd_child=False)
        if not health.healthy:
            reasons = "、".join(health.reasons) or "状态未知"
            raise HotspotError(
                "检测到上次未完成的网卡驱动修改，但所选网卡当前健康状态不适合自动恢复"
                f"（{reasons}）。已保留恢复记录并停止启动；请重新插拔该 USB 无线网卡或重启电脑后再试。"
            )
        restored_any = False
        for record in reversed(records):
            if record.kind == recovery.KIND_CHANNEL_MODE:
                restored_any = self._recover_channel_mode_record(adapter_guid, record, trace) or restored_any
            elif record.kind == recovery.KIND_NETWORK_ADDRESS:
                restored_any = self._recover_network_address_record(adapter_guid, record, trace) or restored_any
        return restored_any

    def _recover_channel_mode_record(self, adapter_guid: str, record, trace: "_StartupTrace") -> bool:
        current = _find_channel_mode_entry(adapter_guid)
        mismatch_message = (
            "检测到上次未完成的驱动频段修改，但当前网卡目标、参数类型或当前值与恢复记录不一致；"
            "为避免覆盖其他修改，已保留恢复记录并停止启动。请重新插拔该 USB 无线网卡或重启电脑后再试。"
        )
        if (
            current is None
            or current.subkey != record.registry_subkey
            or current.value_type != record.original_value_type
        ):
            raise HotspotError(mismatch_message)
        if current.mode == record.original_value:
            # 原值已写入注册表不代表驱动已重载：上次可能停在“回写成功但重载失败”。
            # 记录仍是未解决状态，必须重新加载一次成功后才能清除。
            try:
                _restart_net_adapter(adapter_guid)
            except Exception as exc:
                raise HotspotError(
                    "检测到上次未完成的驱动频段修改，原值已在注册表但重新加载网卡失败："
                    f"{exc}。恢复记录已保留，热点未启动；请重新插拔该 USB 无线网卡或重启电脑后再试。"
                ) from exc
        else:
            if current.mode != record.intended_value:
                raise HotspotError(mismatch_message)
            try:
                _write_channel_mode(current, int(record.original_value))
                readback = _find_channel_mode_entry(adapter_guid)
                if (
                    readback is None
                    or readback.mode != record.original_value
                    or readback.value_type != record.original_value_type
                ):
                    raise HotspotError("回写后回读校验未通过")
                _restart_net_adapter(adapter_guid)
            except Exception as exc:
                raise HotspotError(
                    "检测到上次未完成的驱动频段修改，自动恢复原值失败："
                    f"{exc}。恢复记录已保留，热点未启动；请重新插拔该 USB 无线网卡或重启电脑后再试。"
                ) from exc
        _resolve_recovery_record(record.id)
        trace.lap("recover_driver_record")
        return True

    def _recover_network_address_record(self, adapter_guid: str, record, trace: "_StartupTrace") -> bool:
        mismatch_message = (
            "检测到上次未完成的 MAC 驱动修改，但当前网卡目标、当前值与恢复记录不一致；"
            "为避免覆盖其他修改，已保留恢复记录并停止启动。请重新插拔该 USB 无线网卡或重启电脑后再试。"
        )
        subkey = _find_adapter_driver_subkey(adapter_guid)
        if subkey is None or subkey != record.registry_subkey:
            raise HotspotError(mismatch_message)
        try:
            actual = _read_network_address_backup(adapter_guid, subkey)
        except HotspotError as exc:
            raise HotspotError(
                "检测到上次未完成的 MAC 驱动修改，但无法读取当前值核对恢复记录；"
                "已保留恢复记录并停止启动。"
            ) from exc
        original_matches = (
            not record.original_exists and not actual.had_value
        ) or (
            record.original_exists and actual.had_value
            and actual.value == record.original_value
            and actual.value_type == record.original_value_type
        )
        if original_matches:
            # 原值已写回也可能停在上次“重载失败”；不能只删记录而不确认驱动已重新加载。
            try:
                _restart_net_adapter(adapter_guid)
            except Exception as exc:
                raise HotspotError(
                    "检测到上次未完成的 MAC 驱动修改，原值已在注册表但重新加载网卡失败："
                    f"{exc}。恢复记录已保留，热点未启动；请重新插拔该 USB 无线网卡或重启电脑后再试。"
                ) from exc
            _resolve_recovery_record(record.id)
            trace.lap("recover_driver_record")
            return True
        intended_matches = (
            actual.had_value == record.intended_exists
            and actual.value == record.intended_value
            and actual.value_type == record.intended_value_type
        )
        if not intended_matches:
            raise HotspotError(mismatch_message)
        backup = _AdapterMacBackup(
            adapter_guid, subkey, record.original_exists,
            record.original_value, record.original_value_type,
        )
        try:
            _restore_driver_mac(backup)
        except HotspotError as exc:
            raise HotspotError(
                "检测到上次未完成的 MAC 驱动修改，自动恢复原值失败："
                f"{exc} 恢复记录已保留，热点未启动。"
            ) from exc
        _resolve_recovery_record(record.id)
        trace.lap("recover_driver_record")
        return True

    def create_hotspot(self, ssid: str, passphrase: str, adapter_id: Optional[str] = None, band: Optional[str] = None, ssid_24: Optional[str] = None, custom_mac: Optional[str] = None, *, recovery_authorization: Optional[HighImpactRecoveryAuthorization] = None) -> None:
        """用 adapter_id 指定的 Wi-Fi 网卡创建热点，共享当前互联网连接。

        band="auto" 表示 5 GHz 优先：5 GHz 启动失败，或独立扫描明确看到发射在
        另一个频段时才清理并回退 2.4 GHz。WinRT 启动、活动 WFD 归属确认均通过，
        但旁路扫描超时没有结论时保留热点并返回 actual_band=None，不把“未观测到”
        当作“确认错频”。
        ssid 是 5 GHz 名称；ssid_24 不为 None 时，2.4 GHz 使用该名称（单频广播）。
        band=None 保留 Windows 原有频段设置。失败时抛出 HotspotError，成功后才
        把 is_running 置为 True。

        custom_mac 不为 None 时，把手动填写的单播 MAC 写入所选热点网卡的
        NetworkAddress 驱动参数，并独立扫描确认实际 BSSID 与请求匹配。实际 BSSID
        必须是填写值，或 Windows 为所选物理网卡新派生的 Wi-Fi Direct 虚拟地址；
        不同驱动/型号的派生规则不同（不能假设固定 +2 / +3），以系统实际报告的
        WFD 虚拟网卡地址为准。该修改仅在本次热点运行期间有效，停止或启动失败时
        还原原驱动参数。需要管理员权限、驱动支持和另一张 Wi-Fi 网卡用于独立观测。
        网关 DNS 代理只在启动成功后由调用方异步检查，本方法不等待、也不因
        探测失败停止热点或重置共享服务。检测到外部热点时直接报冲突，不停止或接管。
        recovery_authorization 是用户在启动之外单独给出的一次性高影响恢复授权；
        不传时绝不自动重启 WlanSvc 或重置 SharedAccess。
        """
        ssid = str(ssid) if ssid is not None else ""
        passphrase = str(passphrase) if passphrase is not None else ""
        _validate_credentials(ssid, passphrase)
        alt_ssid = str(ssid_24) if ssid_24 is not None else None
        if alt_ssid is not None:
            _validate_credentials(alt_ssid, passphrase)
        custom_mac_value = normalize_mac_address(custom_mac) if custom_mac is not None else None
        if self.lifecycle_state is not HotspotLifecycleState.STOPPED:
            if self.lifecycle.active:
                raise HotspotError("热点已经在运行，请先关闭热点")
            raise HotspotError("热点正在启动或停止，请稍候")

        band_key = None if band is None else str(band).strip().lower()
        if band_key is not None and band_key not in _BAND_ATTEMPTS:
            raise HotspotError("不支持的热点频段，请选择 5 GHz 优先、5 GHz 或 2.4 GHz")
        attempt_bands = _BAND_ATTEMPTS[band_key] if band_key is not None else (None,)

        self.ics_preflight_repaired = False
        self.driver_repair_budget = DriverRepairBudget()
        self.binding_state = None
        self.sharing_state = None
        self.band_state = None
        trace = _StartupTrace(self._trace_path)
        trace.note("band_requested", band_key or "saved")
        trace.note("band_reload_retries", 0)
        runtime = _get_runtime()
        manager_cls = runtime.NetworkOperatorTetheringManager
        mac_backup = None
        mac_baseline = None
        pending_manager = None
        self._transition(HotspotLifecycleState.STARTING)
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
            # 旧式承载网络只支持 2.4 GHz，且必须先临时停用其他 Wi-Fi 网卡。
            # 在改动任何驱动频段/运行 WinRT 之前分流，避免把热点错绑到上行网卡。
            legacy_friendly = _query_net_adapters()
            # 先报告外部热点冲突，再做任何启动动作；绝不停止或接管已有热点。
            _reject_external_hotspot(legacy_friendly)
            # 上次修改驱动后崩溃/回写失败时，先核对记录；只在健康、目标与值均匹配时
            # 恢复原值，不停止外部热点，也不在值不匹配时覆盖其他程序的修改。
            recovery_restored = self._recover_pending_driver_records(chosen_guid, legacy_friendly, trace)
            if recovery_restored:
                legacy_friendly = _query_net_adapters()
                _reject_external_hotspot(legacy_friendly)
            legacy_only = _is_legacy_only_adapter(chosen_guid, legacy_friendly, is_uplink=False)
            trace.lap("preflight_checks")
            if legacy_only and band_key in ("auto", "5"):
                # 缺少 WFD 端点时不再自动重启 WlanSvc：只有用户在启动之外单独
                # 给出一次性授权且网卡健康，才允许恢复一次并继续现代热点路径；
                # 否则明确失败，绝不自动改用旧式承载网络。
                profile, target, entries, available, scanner_guid = (
                    self._recover_missing_wfd_with_authorization(
                        runtime, legacy_friendly, chosen_guid, uplink_guid,
                        recovery_authorization, trace,
                    )
                )
                legacy_friendly = _query_net_adapters()
                legacy_only = False
            if legacy_only:
                if custom_mac_value is not None:
                    raise HotspotError(
                        "这张网卡需要通过 Windows 旧式承载网络发射热点，暂不支持自定义热点 MAC。"
                        "请先关闭“自定义热点 MAC”再开启热点。"
                    )
                self._create_legacy_hotspot(
                    runtime, profile, available, legacy_friendly, chosen_guid, uplink_guid, scanner_guid,
                    ssid, alt_ssid, band_key, passphrase,
                )
                trace.note("mode", "legacy")
                self._note_trace_lifecycle(trace)
                # 遥测必须对缺失/意外的状态保持保守：绝不把未知写成已确认，
                # 也不能因为记录失败而改变一次真实启动的结果。
                binding_state = self.binding_state if isinstance(self.binding_state, VerificationState) else VerificationState.UNCONFIRMED
                sharing_state = self.sharing_state if isinstance(self.sharing_state, VerificationState) else VerificationState.UNCONFIRMED
                band_state = self.band_state if isinstance(self.band_state, VerificationState) else VerificationState.UNCONFIRMED
                trace.note("binding_verification", binding_state.value)
                trace.note("sharing_verification", sharing_state.value)
                trace.note("band_verification", "confirmed" if band_state is VerificationState.CONFIRMED else "unverified")
                trace.finish("success")
                return
            # DNS 探测失败只告警；不再在下次启动时自动重置 SharedAccess。
            # 只有用户单独授权 RESET_SHARED_ACCESS、确实有待修复告警且当前
            # 没有任何活动 WFD/Hosted 接口时，才重置一次；失败明确报告。
            self._reset_shared_access_with_authorization(legacy_friendly, recovery_authorization, trace)
            if recovery_restored:
                # 恢复记录可能重载了所选网卡，重新取得 WinRT 对象后再配置启动。
                target = _wait_for_wifi_adapter(runtime, chosen_guid)
            driver_mode_changed = False
            band_recovery_ids = []
            first_failure = None
            final_manager = None
            final_actual_band = None
            final_actual_bssid = None
            final_band_state = None
            final_sharing_state = None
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

            def authorize_driver_repair(action: str) -> None:
                health = _assess_driver_health(chosen_guid, _query_net_adapters())
                if not health.healthy:
                    reasons = "、".join(health.reasons) or "状态未知"
                    raise DriverHealthBlocked(
                        health,
                        "所选 Wi-Fi 网卡当前健康状态不适合自动修复"
                        f"（{reasons}）。为避免驱动挂起或再次重置网卡，已停止自动改写频段或重启网卡。"
                        "请尝试重新插拔该 USB 无线网卡或重启电脑后再试；不要反复重启驱动。",
                    )
                self.driver_repair_budget.consume(action)

            reload_retry_count = 0
            unmeasured_allowed = band_key not in ("2.4", "5")
            for index, attempt_band in enumerate(attempt_bands):
                attempt_ssid = alt_ssid if attempt_band == "2.4" and alt_ssid is not None else ssid
                attempt_actual_band = None
                attempt_actual_bssid = None
                attempt_band_state = None
                attempt_sharing_state = None
                band_reload_retry_used = False
                while True:
                    stage_prefix = f"{attempt_band or 'saved'}:"
                    if band_reload_retry_used:
                        stage_prefix = f"{attempt_band or 'saved'}:retry:"
                    driver_policy = None
                    try:
                        target_band = _resolve_band(runtime, attempt_band)
                        with _driver_repair_scope(authorize_driver_repair):
                            driver_policy = _prepare_driver_band(chosen_guid, attempt_band)
                        if driver_policy.changed:
                            driver_mode_changed = True
                            if getattr(driver_policy, "recovery_id", None):
                                band_recovery_ids.append(driver_policy.recovery_id)
                            # 网卡被重启过，旧 WinRT 对象可能失效，必须使用重新枚举的对象。
                            target = _wait_for_wifi_adapter(runtime, chosen_guid)
                        trace.lap(stage_prefix + "prepare_band")
                        manager = manager_cls.create_from_connection_profile(profile, target.network_adapter)
                        if manager is None:
                            raise HotspotError("Windows 无法为该网卡创建热点管理器（网卡可能不支持移动热点）")
                        trace.lap(stage_prefix + "create_manager")
                        try:
                            _configure_and_start(
                                runtime, manager, attempt_ssid, passphrase, target_band, adapter_guid=chosen_guid
                            )
                            trace.lap(stage_prefix + "configure_and_start")
                            # 必须先确认实际发射接口，再做独立扫描；Windows 可能返回 SUCCESS
                            # 却把 AP 建到上行网卡（实测 Realtek + Intel 双 WiFi）。
                            private_wfd_guid = _wait_for_active_hotspot_binding(chosen_guid)
                            trace.lap(stage_prefix + "verify_binding")
                            # WinRT 的配置值不代表无线电真的应用了频段/MAC。用另一张 Wi-Fi 网卡
                            # 独立扫描信标；自定义 MAC 模式还必须实测 BSSID 与填写地址或派生值匹配。
                            if custom_mac_value is not None:
                                observation = _observe_actual_hotspot(attempt_ssid, scanner_guid)
                                trace.lap(stage_prefix + "verify_actual_band")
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
                                attempt_band_state = _check_observed_band(
                                    attempt_band, attempt_actual_band, allow_unmeasured=unmeasured_allowed
                                )
                            elif attempt_band is not None and scanner_guid is not None:
                                attempt_actual_band = _verify_actual_band(attempt_ssid, scanner_guid)
                                trace.lap(stage_prefix + "verify_actual_band")
                                # 固定频段必须实测匹配；自动模式无实测仅可报告未确认，
                                # 实测错频仍抛 ObservedBandMismatch 进入纠错/回退。
                                attempt_band_state = _check_observed_band(
                                    attempt_band, attempt_actual_band, allow_unmeasured=unmeasured_allowed
                                )
                            else:
                                # 没有独立扫描器（自动或保留原设置）时只能如实标记未确认。
                                attempt_band_state = _check_observed_band(
                                    attempt_band, None, allow_unmeasured=unmeasured_allowed
                                )
                            # WinRT 报 ON 不等于共享已建立：只读确认上行公用、WFD 专用配对。
                            attempt_sharing_state = self._confirm_hotspot_sharing(uplink_guid, private_wfd_guid)
                            trace.lap(stage_prefix + "verify_sharing")
                        except Exception as attempt_exc:
                            # 不要留下一个已经启动、却未登记到本管理器且频段/绑定不合格的热点。
                            # 如果清理本身失败，绝不能把「清理失败」当成可回退的普通启动失败：
                            # 必须保留管理器与驱动备份，让用户重试关闭并还原。
                            try:
                                _stop_tethering_manager(runtime, manager, "清理未完成的热点", chosen_guid)
                                trace.lap(stage_prefix + "cleanup_failed_attempt")
                            except Exception as cleanup_exc:
                                failure = (
                                    attempt_exc if isinstance(attempt_exc, HotspotError)
                                    else HotspotError(f"启动热点失败：{attempt_exc}")
                                )
                                cleanup_after_start_timeout = isinstance(attempt_exc, TetheringStartTimeout)
                                cleanup_message = (
                                    f"{failure}\n此外，关闭未完成的热点失败，热点可能仍在运行：{cleanup_exc}"
                                )
                                if cleanup_after_start_timeout:
                                    cleanup_message += "\n" + _START_TIMEOUT_CLEANUP_HINT
                                combined = HotspotError(
                                    cleanup_message
                                )
                                combined.pending_cleanup_manager = manager
                                combined.pending_cleanup_after_start_timeout = cleanup_after_start_timeout
                                raise combined from cleanup_exc
                            if (
                                isinstance(attempt_exc, ObservedBandMismatch)
                                and driver_policy is not None
                                and driver_policy.supported
                                and not driver_policy.changed
                                and not band_reload_retry_used
                                and attempt_band in ("5", "2.4")
                            ):
                                # 1.7.9 真机：ChannelMode 已匹配，但老驱动保留了上一次的
                                # 发射频段，WinRT 请求 5 GHz 却实测 2.4 GHz。此前直接
                                # 回落会改写模式、再等一次重载并以 2.4 GHz 重启。
                                # 这里不重复写注册表，只受控重载所选热点网卡一次，
                                # 然后重新完整启动并独立验证同一个请求频段。
                                try:
                                    with _driver_repair_scope(authorize_driver_repair):
                                        reload_policy = _prepare_driver_band(
                                            chosen_guid, attempt_band, force_reload=True
                                        )
                                except Exception as reload_exc:
                                    reload_error = (
                                        reload_exc if isinstance(reload_exc, HotspotError)
                                        else HotspotError(f"启动热点失败：{reload_exc}")
                                    )
                                    raise HotspotError(
                                        f"{attempt_exc}\n此外，为修正实际频段而重新加载所选热点网卡失败：{reload_error}"
                                    ) from reload_exc
                                if not reload_policy.changed:
                                    raise HotspotError(
                                        f"{attempt_exc}\n此外，驱动没有确认重新加载所选热点网卡，已停止重试。"
                                    ) from attempt_exc
                                driver_mode_changed = True
                                if getattr(reload_policy, "recovery_id", None):
                                    band_recovery_ids.append(reload_policy.recovery_id)
                                target = _wait_for_wifi_adapter(runtime, chosen_guid)
                                band_reload_retry_used = True
                                reload_retry_count += 1
                                trace.note("band_reload_retries", reload_retry_count)
                                trace.lap(stage_prefix + "reload_driver")
                                attempt_actual_band = None
                                attempt_actual_bssid = None
                                continue
                            raise
                    except Exception as exc:
                        if getattr(exc, "pending_cleanup_manager", None) is not None:
                            # 清理失败时禁止继续尝试下一频段（否则新尝试会覆盖待清理的管理器）。
                            pending_manager = exc.pending_cleanup_manager
                            raise exc
                        attempt_error = exc if isinstance(exc, HotspotError) else HotspotError(f"启动热点失败：{exc}")
                        if index + 1 < len(attempt_bands):
                            # 这次尝试的启动失败原因只用于成功回退后的说明或最终合并错误。
                            first_failure = str(attempt_error)
                            break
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
                        # 本次尝试通过启动、绑定和独立频段校验，成为最终热点。
                        final_manager = manager
                        final_actual_band = attempt_actual_band
                        final_actual_bssid = attempt_actual_bssid
                        final_band_state = attempt_band_state
                        final_sharing_state = attempt_sharing_state
                        active_band = attempt_band
                        active_ssid = attempt_ssid
                        break
                if final_manager is not None:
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
                self.driver_mode_changed = driver_mode_changed
                self.custom_mac = custom_mac_value if mac_backup is not None else None
                self.actual_bssid = None
                self._mac_backup = mac_backup
                self._transition(
                    HotspotLifecycleState.CLEANUP_PENDING,
                    after_start_timeout=bool(getattr(exc, "pending_cleanup_after_start_timeout", False)),
                )
                self._note_trace_lifecycle(trace, exc)
                trace.finish("failed", exc)
                if failure is exc:
                    raise
                raise failure from exc
            if self.lifecycle_state is HotspotLifecycleState.STARTING:
                self._transition(HotspotLifecycleState.STOPPED)
            if isinstance(failure, TetheringStartTimeout) and "\n" not in str(failure):
                failure = TetheringStartTimeout(f"{failure}\n{_START_TIMEOUT_HINT}")
            self._note_trace_lifecycle(trace, exc)
            trace.finish("failed", exc)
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
        self.driver_mode_changed = driver_mode_changed
        self.custom_mac = custom_mac_value
        self.actual_bssid = final_actual_bssid
        self._mac_backup = mac_backup
        self.binding_state = VerificationState.CONFIRMED
        self.sharing_state = final_sharing_state
        self.band_state = final_band_state
        self._transition(HotspotLifecycleState.RUNNING)
        # 启动、绑定、共享与频段核验已通过：本次写入的频段值被视为有效配置，
        # 解决对应恢复记录；清除失败时保留记录，下次启动只做只读核对/恢复。
        _resolve_recovery_records(band_recovery_ids)
        trace.note("effective_band", active_band or "saved")
        trace.note("driver_mode_changed", driver_mode_changed)
        trace.note("fallback", first_failure is not None)
        self._note_trace_lifecycle(trace)
        trace.note("binding_verification", self.binding_state.value)
        trace.note("sharing_verification", self.sharing_state.value)
        trace.note("band_verification", "confirmed" if self.band_state is VerificationState.CONFIRMED else "unverified")
        trace.note("dns_probe", "background")
        trace.finish("success")

    def _cleanup_legacy_session(self, session: _LegacyHotspotSession):
        """解除本次 ICS、停止旧式承载网络并启用临时停用的网卡；每步独立尝试。"""
        errors = []
        current = session
        if current.ics_bound:
            try:
                guids = [guid for guid in (current.hosted_adapter_id, current.uplink_id) if guid]
                hosted_network.unbind_ics(guids)
                current = replace(current, ics_bound=False)
            except Exception as exc:
                errors.append(str(exc) or "解除 Internet 连接共享失败")
        if current.hosted_running:
            try:
                hosted_network.stop_hosted_network()
                _wait_for_hosted_virtual_adapter_stopped(10.0)
                current = replace(current, hosted_running=False)
            except Exception as exc:
                errors.append(str(exc) or "停止旧式承载网络失败")
        if current.disabled_adapters:
            still_disabled = []
            for guid in current.disabled_adapters:
                try:
                    hosted_network.enable_adapter(guid)
                except Exception as exc:
                    still_disabled.append(guid)
                    if str(exc) not in errors:
                        errors.append(str(exc))
            current = replace(current, disabled_adapters=tuple(still_disabled))
        return current, errors

    def _create_legacy_hotspot(
        self, runtime, profile, available: dict, friendly: dict, chosen_guid: str,
        uplink_guid: str, scanner_guid: Optional[str], ssid: str, alt_ssid: Optional[str],
        band_key: Optional[str], passphrase: str,
    ) -> None:
        """用 Windows 旧式承载网络在仅有 Hosted Network 的网卡上创建 2.4 GHz 热点。

        Hosted Network 没有指定物理网卡的接口，Windows 会在其他已启用的 Wi-Fi
        网卡上选择承载接口。因此先临时停用其他 Wi-Fi 网卡（含上行），启动旧式
        虚拟网卡后恢复原网卡，再把恢复后的上行共享给 Hosted 虚拟网卡。
        已有外部 WFD 或旧式承载活动时直接报冲突，绝不停止或接管它们。
        """
        if not _LEGACY_HOSTED_NETWORK_ENABLED:
            raise HotspotError(
                "旧式承载网络兼容模式默认停用：该路径仍可能通过命令行传递无线密钥并改写已有共享，"
                "尚未完成类型化 wlanapi 迁移。请更新该网卡驱动以使用 Windows 现代移动热点；"
                "现代路径不可用时 canwifi 不会自动回退到旧式承载网络。"
            )
        if band_key == "5":
            raise HotspotError(
                "这张网卡只有 Windows 旧式承载网络可用，它只支持 2.4 GHz，不能创建 5 GHz 热点。"
                "请改选 2.4 GHz 或 5 GHz 优先（后者会直接使用 2.4 GHz）。"
            )
        latest_friendly = _query_net_adapters()
        if not isinstance(latest_friendly, dict) or not latest_friendly:
            raise HotspotError(
                "无法读取当前网络适配器状态，不能确认是否已有热点运行，已停止启动；请稍后重试。"
            )
        _reject_external_hotspot(latest_friendly)
        friendly = latest_friendly
        if self._lifecycle_state is HotspotLifecycleState.STOPPED:
            # 仅私有单测会直接调用此方法；正常路径由 create_hotspot 已转入 STARTING。
            self._transition(HotspotLifecycleState.STARTING)
        if alt_ssid is not None and band_key in ("auto", "2.4"):
            active_ssid = alt_ssid
        else:
            active_ssid = ssid
        disabled: list[str] = []
        session: Optional[_LegacyHotspotSession] = None
        try:
            # Hosted Network 会优先选其他 Wi-Fi 网卡（本机就是 Intel 上行），先让它们离线。
            for other_guid, info in friendly.items():
                if not isinstance(info, dict) or other_guid == chosen_guid:
                    continue
                # 只有 WinRT 枚举到的其他物理 Wi-Fi 卡才临时停用；不碰 WFD 虚拟卡。
                if other_guid not in available:
                    continue
                if str(info.get("status") or "").strip().casefold() == "disabled":
                    continue
                try:
                    hosted_network.disable_adapter(other_guid)
                except Exception as exc:
                    raise HotspotError(f"无法暂时停用 {_adapter_display_label(info, other_guid)}，以免旧式热点被建到错误的网卡上：" + str(exc)) from exc
                disabled.append(other_guid)
                session = _LegacyHotspotSession(chosen_guid, uplink_guid, disabled_adapters=tuple(disabled))
            session = _LegacyHotspotSession(chosen_guid, uplink_guid, disabled_adapters=tuple(disabled))
            try:
                hosted_network.set_hosted_network(active_ssid, passphrase)
                # start 命令可能超时但系统已经启动，先标记，失败时 cleanup 会尝试停止。
                session = replace(session, hosted_running=True)
                hosted_network.start_hosted_network()
                hosted_guid = _wait_for_hosted_virtual_adapter()
                session = replace(session, hosted_adapter_id=hosted_guid)
                for guid in list(disabled):
                    hosted_network.enable_adapter(guid)
                    disabled.remove(guid)
                    session = replace(session, disabled_adapters=tuple(disabled))
                _wait_for_legacy_uplink(runtime, uplink_guid)
                # bind_ics 失败时可能已写入部分共享配置；先按“可能已绑定”记录，
                # 让清理流程始终尝试解绑，不能用调用成功与否决定是否需要回滚。
                session = replace(session, ics_bound=True)
                hosted_network.bind_ics(uplink_guid, hosted_guid)
            except Exception as exc:
                if isinstance(exc, HotspotError):
                    raise
                raise HotspotError(str(exc)) from exc
            observed_band = None
            if scanner_guid:
                observed_band = _verify_actual_band(active_ssid, scanner_guid)
            legacy_band_state = _check_observed_band(
                "2.4", observed_band, allow_unmeasured=band_key not in ("2.4", "5")
            )
        except Exception as exc:
            original = exc if isinstance(exc, HotspotError) else HotspotError(str(exc))
            if session is None:
                raise original from exc
            remaining, cleanup_errors = self._cleanup_legacy_session(session)
            if cleanup_errors or remaining.ics_bound or remaining.hosted_running or remaining.disabled_adapters:
                self._tethering_manager = None
                self._mac_backup = None
                self._legacy_session = remaining
                self.adapter_id = chosen_guid
                self.ssid = active_ssid
                self.passphrase = passphrase
                self.band = band_key
                self.effective_band = "2.4"
                self.actual_band = None
                self.fallback_from = None
                self.fallback_reason = None
                self.driver_mode_changed = False
                self.custom_mac = None
                self.actual_bssid = None
                self.legacy_mode = True
                self._transition(HotspotLifecycleState.CLEANUP_PENDING)
                detail = "；".join(dict.fromkeys(cleanup_errors)) or "系统网络资源尚未完全恢复"
                raise HotspotError(
                    f"{original}\n此外，关闭未完成的旧式热点或恢复网卡失败：{detail}。热点可能仍在运行或上行网卡仍被停用，请再点击一次“关闭热点”重试恢复。"
                ) from exc
            raise original from exc

        self._tethering_manager = None
        self._mac_backup = None
        self._legacy_session = session
        self.adapter_id = chosen_guid
        self.ssid = active_ssid
        self.passphrase = passphrase
        self.band = band_key
        self.effective_band = "2.4"
        self.actual_band = observed_band
        self.fallback_from = None
        self.fallback_reason = None
        self.driver_mode_changed = False
        self.custom_mac = None
        self.actual_bssid = None
        self.legacy_mode = True
        # 旧式路线没有独立的 WFD 父设备证据；绑定不冒充已确认。ICS bind_ics
        # 已回读公用/专用标志和网关地址，频段按实测结果如实标记。
        self.binding_state = VerificationState.UNCONFIRMED
        self.sharing_state = VerificationState.CONFIRMED
        self.band_state = legacy_band_state
        self._transition(HotspotLifecycleState.RUNNING)

    def stop_hotspot(self) -> None:
        """停止本管理器创建/遗留的热点并还原 MAC；任一步失败都保留状态供重试。"""
        self.stop_used_fallback = False
        if self._lifecycle_state is HotspotLifecycleState.STARTING:
            raise HotspotError("热点正在启动，请稍候再关闭")
        if self._lifecycle_state is HotspotLifecycleState.STOPPING:
            raise HotspotError("热点正在停止，请稍候")
        if self._lifecycle_state is HotspotLifecycleState.STOPPED:
            if self._legacy_session is None and self._tethering_manager is None and self._mac_backup is None:
                self.legacy_mode = False
                return
            self._transition(HotspotLifecycleState.STOPPING)
        elif self.lifecycle.active:
            self._transition(HotspotLifecycleState.STOPPING)
        try:
            self._stop_hotspot_resources()
        except Exception:
            if self._lifecycle_state is HotspotLifecycleState.STOPPING:
                self._transition(HotspotLifecycleState.CLEANUP_PENDING)
            raise

    def _stop_hotspot_resources(self) -> None:
        """执行停止；由 stop_hotspot 负责开始/结束状态转移。"""
        if self._legacy_session is not None:
            remaining, errors = self._cleanup_legacy_session(self._legacy_session)
            if errors or remaining.ics_bound or remaining.hosted_running or remaining.disabled_adapters:
                self._legacy_session = remaining
                detail = "；".join(dict.fromkeys(errors)) or "系统网络资源尚未完全恢复"
                raise HotspotError(
                    f"停止旧式热点未完全成功：{detail}。热点可能仍在运行或上行网卡仍被停用，请再点击一次“关闭热点”重试恢复。"
                )
            self._legacy_session = None
            self._tethering_manager = None
            self._mac_backup = None
            self.adapter_id = None
            self.ssid = None
            self.passphrase = None
            self.band = None
            self.actual_band = None
            self.effective_band = None
            self.fallback_from = None
            self.fallback_reason = None
            self.driver_mode_changed = False
            self.custom_mac = None
            self.actual_bssid = None
            self.legacy_mode = False
            self.binding_state = None
            self.sharing_state = None
            self.band_state = None
            self._transition(HotspotLifecycleState.STOPPED)
            return
        if self._tethering_manager is None and self._mac_backup is None:
            self.legacy_mode = False
            self._transition(HotspotLifecycleState.STOPPED)
            return

        manager = self._tethering_manager
        if manager is not None:
            try:
                runtime = _get_runtime()
                self.stop_used_fallback = _stop_tethering_manager(runtime, manager, "停止热点", self.adapter_id)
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
        self.actual_band = None
        self.effective_band = None
        self.fallback_from = None
        self.fallback_reason = None
        self.driver_mode_changed = False
        self.custom_mac = None
        self.actual_bssid = None
        self._mac_backup = None
        self._legacy_session = None
        self.legacy_mode = False
        self.binding_state = None
        self.sharing_state = None
        self.band_state = None
        self._transition(HotspotLifecycleState.STOPPED)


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
