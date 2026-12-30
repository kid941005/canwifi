"""Read-only native adapter inventory with an explicit legacy fallback.

The bundled probe is a small compiled helper that reads adapter metadata directly
from Windows. If it is missing, times out, or returns an unexpected payload, the
caller falls back to the original PowerShell implementation without failing.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
import uuid
from pathlib import Path
from typing import NamedTuple, Optional

SCHEMA_VERSION = 2
LEGACY_SCHEMA_VERSIONS = (1,)
_PROBE_TIMEOUT = 1.5
_MAX_SNAPSHOT_BYTES = 2 * 1024 * 1024
_MAX_ADAPTERS = 4096
_MAX_IPV4_ROWS = 4096
_FIELDS = ("name", "description", "status", "mac_address", "pnp_device_id", "parent_device_id")
_GUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")


class AdapterInventory(dict):
    """Snapshot mapping with optional per-adapter PnP health metadata."""

    def __init__(self, values: dict, health: Optional[dict] = None):
        super().__init__(values)
        self.health = health if health is not None else {}


class Ipv4InterfaceAddress(NamedTuple):
    """一张网卡上的一个 IPv4 地址及其前缀长度。"""

    address: str
    prefix_length: int


def _probe_path() -> Path:
    """解析随源码树或打包目录分发的原生助手；不使用 _MEIPASS、PATH 或当前目录。"""
    if getattr(sys, "frozen", False):
        install_root = Path(sys.executable).resolve().parent
        return install_root / "_internal" / "native" / "canwifi-netprobe.exe"
    return Path(__file__).resolve().parent.parent / "native" / "bin" / "canwifi-netprobe.exe"


def _canonical_guid(value: str) -> Optional[str]:
    normalized = value.strip().strip("{}").lower()
    return normalized if _GUID_RE.fullmatch(normalized) else None


def _parse_snapshot(payload: bytes) -> Optional[dict]:
    """Validate the whole native payload before trusting any adapter in it."""
    if not payload or len(payload) > _MAX_SNAPSHOT_BYTES:
        return None
    try:
        snapshot = json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    if not isinstance(snapshot, dict):
        return None
    schema = snapshot.get("schema")
    if type(schema) is not int or schema not in (SCHEMA_VERSION, *LEGACY_SCHEMA_VERSIONS):
        return None
    adapters = snapshot.get("adapters")
    if not isinstance(adapters, list) or not adapters or len(adapters) > _MAX_ADAPTERS:
        return None

    result = {}
    health = {}
    for adapter in adapters:
        if not isinstance(adapter, dict) or not isinstance(adapter.get("guid"), str):
            return None
        guid = _canonical_guid(adapter["guid"])
        if guid is None or guid in result:
            return None
        fields = {}
        for field in _FIELDS:
            value = adapter.get(field)
            if not isinstance(value, str):
                return None
            fields[field] = value
        if schema == SCHEMA_VERSION:
            if "pnp_present" not in adapter or "pnp_problem" not in adapter:
                return None
            present = adapter.get("pnp_present")
            problem = adapter.get("pnp_problem")
            if type(present) is not bool:
                return None
            if problem is not None and (type(problem) is not int or not 0 <= problem <= 0xFFFFFFFF):
                return None
            health[guid] = {"pnp_present": present, "pnp_problem": problem}
        result[guid] = fields
    return AdapterInventory(result, health) if schema == SCHEMA_VERSION else result


def query_net_adapters() -> Optional[dict]:
    """Return a complete native snapshot, or None so the caller can fall back.

    The helper is read-only, receives no user input, and is launched without a
    shell. A partial or malformed response is never returned as an inventory.
    """
    executable = _probe_path()
    try:
        completed = subprocess.run(
            [str(executable)],
            capture_output=True,
            timeout=_PROBE_TIMEOUT,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if completed.returncode != 0:
        return None
    return _parse_snapshot(completed.stdout)
def _prefix_length_from_mask(mask: int) -> int:
    """把连续的 IPv4 子网掩码转成前缀长度；非连续掩码视为无法观测。"""
    if type(mask) is not int or not 0 <= mask <= 0xFFFFFFFF:
        raise ValueError("invalid IPv4 mask")
    inverse = (~mask) & 0xFFFFFFFF
    if inverse & (inverse + 1):
        raise ValueError("non-contiguous IPv4 mask")
    return 32 - inverse.bit_length()


def read_ipv4_addresses(interface_guid: str) -> tuple[Ipv4InterfaceAddress, ...]:
    """只读查询指定接口当前拥有的 IPv4 地址（Windows IP Helper API）。

    使用已安装的 iphlpapi.dll，不启动进程、不修改网络配置。接口不存在、API
    失败或返回结构异常时抛 OSError/ValueError，由调用方视为“无法确认”；
    接口存在但没有地址时返回空元组，这是已确认的“没有地址”。
    """
    try:
        normalized = str(uuid.UUID(str(interface_guid).strip("{}")))
    except (ValueError, AttributeError, TypeError) as exc:
        raise ValueError("invalid interface GUID") from exc
    import ctypes
    from ctypes import wintypes

    class _Guid(ctypes.Structure):
        _fields_ = [
            ("Data1", wintypes.DWORD), ("Data2", wintypes.WORD), ("Data3", wintypes.WORD),
            ("Data4", ctypes.c_ubyte * 8),
        ]

    class _IpAddrRow(ctypes.Structure):
        _fields_ = [
            ("dwAddr", wintypes.DWORD), ("dwIndex", wintypes.DWORD), ("dwMask", wintypes.DWORD),
            ("dwBCastAddr", wintypes.DWORD), ("dwReasmSize", wintypes.DWORD),
            ("unused1", wintypes.USHORT), ("wType", wintypes.USHORT),
        ]

    try:
        iphlpapi = ctypes.WinDLL("iphlpapi", use_last_error=True)
    except (OSError, AttributeError) as exc:
        raise OSError("Windows IP Helper API unavailable") from exc
    guid = _Guid.from_buffer_copy(uuid.UUID(normalized).bytes_le)
    luid = ctypes.c_ulonglong()
    if iphlpapi.ConvertInterfaceGuidToLuid(ctypes.byref(guid), ctypes.byref(luid)) != 0:
        raise OSError("interface GUID not found")
    interface_index = wintypes.DWORD()
    if iphlpapi.ConvertInterfaceLuidToIndex(ctypes.byref(luid), ctypes.byref(interface_index)) != 0:
        raise OSError("interface index unavailable")
    size = wintypes.DWORD(0)
    iphlpapi.GetIpAddrTable(None, ctypes.byref(size), False)
    if not 4 <= size.value <= _MAX_IPV4_ROWS * ctypes.sizeof(_IpAddrRow) + 4:
        raise OSError("unexpected IPv4 table size")
    buffer = ctypes.create_string_buffer(size.value)
    if iphlpapi.GetIpAddrTable(buffer, ctypes.byref(size), False) != 0:
        raise OSError("IPv4 address table unavailable")
    count = ctypes.c_uint32.from_buffer(buffer).value
    if count > _MAX_IPV4_ROWS:
        raise OSError("unexpected IPv4 table row count")
    rows = (_IpAddrRow * count).from_buffer(buffer, 4)
    result = []
    for row in rows:
        if int(row.dwIndex) != int(interface_index.value):
            continue
        # dwMask 的 DWORD 按网络字节序存放；转成主机数值再做连续掩码校验。
        mask = int.from_bytes(int(row.dwMask).to_bytes(4, "little"), "big")
        prefix_length = _prefix_length_from_mask(mask)
        address = ".".join(str((int(row.dwAddr) >> shift) & 0xFF) for shift in (0, 8, 16, 24))
        result.append(Ipv4InterfaceAddress(address, prefix_length))
    return tuple(result)
