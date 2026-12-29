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
from pathlib import Path
from typing import Optional

from core.protected_paths import ProtectedPathError, ensure_protected_install_directory


SCHEMA_VERSION = 2
LEGACY_SCHEMA_VERSIONS = (1,)
_PROBE_TIMEOUT = 1.5
_MAX_SNAPSHOT_BYTES = 2 * 1024 * 1024
_MAX_ADAPTERS = 4096
_FIELDS = ("name", "description", "status", "mac_address", "pnp_device_id", "parent_device_id")
_GUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")


class AdapterInventory(dict):
    """Snapshot mapping with optional per-adapter PnP health metadata."""

    def __init__(self, values: dict, health: Optional[dict] = None):
        super().__init__(values)
        self.health = health if health is not None else {}


def _probe_path() -> Path:
    """解析随源码树或打包安装树分发的原生助手；打包版绝不使用临时解包目录。"""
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
    if getattr(sys, "frozen", False):
        # 打包版只从受保护安装目录执行固定助手；目录不可信时宁可没有健康元数据，
        # 也不运行可能被普通用户替换的高权限原生程序（调用方据此拒绝自动修复）。
        try:
            ensure_protected_install_directory(Path(sys.executable).resolve().parent)
        except ProtectedPathError:
            return None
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
