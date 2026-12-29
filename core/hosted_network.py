"""Windows 旧式承载网络（Hosted Network）的底层命令封装。

部分老 Wi-Fi 驱动无法通过 WinRT Wi-Fi Direct 在所选网卡上正确承载热点，
但仍支持 Windows 7 时代的 Hosted Network。此模块只负责调用 netsh、
安全启停网卡以及绑定 ICS；不记录命令参数或 netsh 的完整输出（其中可能
包含热点密码）。所有输入由调用方验证，脚本内只插值规范化后的网卡 GUID。
"""

from __future__ import annotations

import os
import subprocess
import uuid
import json
from typing import Iterable

_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_PS_PREFIX = "[Console]::OutputEncoding=[System.Text.Encoding]::UTF8; $ProgressPreference='SilentlyContinue'; "
_ICS_GATEWAY = "192.168.137.1"


class HostedNetworkError(RuntimeError):
    """旧式承载网络操作失败；消息不含任何命令输出或密码。"""


def _system32(name: str) -> str:
    return os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", name)


def _nl() -> str:
    return "\n"


def _run(args: list[str], timeout: float) -> subprocess.CompletedProcess:
    return subprocess.run(
        args,
        capture_output=True, timeout=timeout,
        creationflags=_CREATE_NO_WINDOW, check=False,
    )


def _decode_console(data: bytes) -> str:
    for encoding in ("utf-8", "mbcs"):
        try:
            return data.decode(encoding)
        except (UnicodeError, LookupError):
            continue
    return data.decode("latin-1", "replace")


def _guid_braced(guid: str) -> str:
    """只接受解析成功的 GUID，防止把外部文本拼进 PowerShell。"""
    try:
        parsed = str(uuid.UUID(str(guid).strip("{}")))
    except (ValueError, AttributeError, TypeError) as exc:
        raise HostedNetworkError("网卡标识无效，请刷新网卡列表后重试") from exc
    return "{" + parsed + "}"


def supports_hosted_network(interface_name: str) -> bool:
    """只读解析 netsh 驱动能力的“Hosted network supported / 支持的承载网络”。"""
    name = str(interface_name or "").strip()
    if not name or any(char in name for char in "\r\n\x00"):
        return False
    try:
        completed = _run([_system32("netsh.exe"), "wlan", "show", "drivers", "interface=" + name], 15)
    except (OSError, subprocess.SubprocessError):
        return False
    if completed.returncode != 0:
        return False
    for line in _decode_console(completed.stdout or b"").splitlines():
        key, separator, value = line.partition(":")
        if not separator:
            continue
        key_folded = key.strip().casefold()
        value_folded = value.strip().casefold()
        is_hosted_key = (
            ("hosted network" in key_folded and "support" in key_folded)
            or ("承载网络" in key_folded and "支持" in key_folded)
        )
        if is_hosted_key:
            return value_folded == "yes" or value_folded == "是" or value_folded.startswith("yes ")
    return False


def set_hosted_network(ssid: str, passphrase: str) -> None:
    """配置临时 WPA2 承载网络；keyUsage=temporary 不把密钥长期保存在配置中。"""
    try:
        completed = _run([
            _system32("netsh.exe"), "wlan", "set", "hostednetwork",
            "mode=allow", "ssid=" + ssid, "key=" + passphrase, "keyUsage=temporary",
        ], 20)
    except (OSError, subprocess.SubprocessError) as exc:
        raise HostedNetworkError("配置旧式承载网络失败，请确认以管理员身份运行 canwifi 后重试。") from exc
    if completed.returncode != 0:
        raise HostedNetworkError(
            f"配置旧式承载网络失败（netsh 错误码 {completed.returncode}）。请确认以管理员身份运行 canwifi，且所选网卡的驱动仍支持承载网络。"
        )


def start_hosted_network() -> None:
    try:
        completed = _run([_system32("netsh.exe"), "wlan", "start", "hostednetwork"], 35)
    except (OSError, subprocess.SubprocessError) as exc:
        raise HostedNetworkError("启动旧式承载网络失败，请确认以管理员身份运行 canwifi 后重试。") from exc
    if completed.returncode != 0:
        raise HostedNetworkError(
            f"启动旧式承载网络失败（netsh 错误码 {completed.returncode}）。请确认所选网卡处于启用状态、驱动支持 2.4 GHz 承载网络，并以管理员身份运行 canwifi。"
        )


def stop_hosted_network() -> int:
    """返回 netsh 退出码；调用方通过隐藏虚拟网卡状态而非退出码判断是否仍运行。"""
    try:
        return int(_run([_system32("netsh.exe"), "wlan", "stop", "hostednetwork"], 35).returncode)
    except (OSError, subprocess.SubprocessError):
        return -1


def _set_adapter_enabled(guid: str, enabled: bool) -> None:
    wanted = _guid_braced(guid)
    verb = "Enable-NetAdapter" if enabled else "Disable-NetAdapter"
    action = "启用" if enabled else "暂时停用"
    script = _nl().join([
        _PS_PREFIX + "$ErrorActionPreference = 'Stop';",
        "$a = @(Get-NetAdapter -IncludeHidden -ErrorAction Stop | Where-Object { $_.InterfaceGuid -eq '" + wanted + "' })",
        "if ($a.Count -ne 1) { exit 41 }",
        verb + " -InputObject $a[0] -Confirm:$false -ErrorAction Stop",
        "exit 0",
    ])
    try:
        completed = _run([_system32(r"WindowsPowerShell\v1.0\powershell.exe"), "-NoLogo", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", script], 30)
    except (OSError, subprocess.SubprocessError) as exc:
        raise HostedNetworkError(f"{action}其他 Wi-Fi 网卡失败，请确认以管理员身份运行 canwifi 后重试。") from exc
    if completed.returncode != 0:
        raise HostedNetworkError(
            f"{action}其他 Wi-Fi 网卡失败（错误码 {completed.returncode}）。请确认以管理员身份运行 canwifi、网卡仍在位，然后重试。"
        )


def disable_adapter(guid: str) -> None:
    _set_adapter_enabled(guid, False)


def enable_adapter(guid: str) -> None:
    _set_adapter_enabled(guid, True)


def restart_wlan_service() -> None:
    """重启 WLAN AutoConfig 服务，让 Windows 重新枚举缺失的 Wi-Fi Direct 虚拟网卡。

    只在所选网卡暂时没有自己的 WFD 子卡、且用户要尝试 5 GHz 时由热点流程调用一次。
    该操作会短暂断开 Wi-Fi，不保存或输出任何命令参数/输出。
    """
    script = _PS_PREFIX + "$ErrorActionPreference = 'Stop'; Restart-Service -Name WlanSvc -Force -ErrorAction Stop; exit 0"
    try:
        completed = _run([_system32(r"WindowsPowerShell\v1.0\powershell.exe"), "-NoLogo", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", script], 40)
    except (OSError, subprocess.SubprocessError) as exc:
        raise HostedNetworkError("恢复无线网络服务失败，请确认以管理员身份运行 canwifi 后重试。") from exc
    if completed.returncode != 0:
        raise HostedNetworkError(f"恢复无线网络服务失败（错误码 {completed.returncode}）。请确认以管理员身份运行 canwifi 后重试。")


def _clear_home_net_lines(variable: str) -> list[str]:
    """生成清理 HomeNet WMI 残留共享标志的 PowerShell；只匹配给定 GUID。"""
    return [
        "$homeNetConnections = @(Get-WmiObject -Namespace 'root/Microsoft/HomeNet' -Class HNet_ConnectionProperties -ErrorAction Stop)",
        "foreach ($entry in $homeNetConnections) {",
        "    $owned = $false",
        "    foreach ($guid in " + variable + ") { if ([string]$entry.Connection -match [regex]::Escape($guid)) { $owned = $true; break } }",
        "    if (-not $owned) { continue }",
        "    if ($entry.IsIcsPrivate -or $entry.IsIcsPublic) {",
        "        $entry.IsIcsPrivate = $false",
        "        $entry.IsIcsPublic = $false",
        "        [void]$entry.Put()",
        "    }",
        "}",
        "$stillBound = @()",
        "foreach ($entry in @(Get-WmiObject -Namespace 'root/Microsoft/HomeNet' -Class HNet_ConnectionProperties -ErrorAction Stop)) {",
        "    if (-not ($entry.IsIcsPrivate -or $entry.IsIcsPublic)) { continue }",
        "    foreach ($guid in " + variable + ") { if ([string]$entry.Connection -match [regex]::Escape($guid)) { $stillBound += $entry; break } }",
        "}",
        "if ($stillBound.Count -gt 0) { throw 'HomeNet ICS flags remained' }",
    ]


def read_ics_sharing(guids: Iterable[str]) -> dict[str, dict]:
    """只读查询指定网卡的 HNetCfg 共享状态；不启用、停用或修改任何连接。

    返回 {规范 GUID: {"enabled": bool, "type": 0 公用 | 1 专用}}。查询失败、
    超时或返回格式异常时抛 HostedNetworkError，由调用方视为“无法确认”。
    """
    wanted = ", ".join("'" + _guid_braced(guid) + "'" for guid in guids)
    if not wanted:
        return {}
    script = _nl().join([
        _PS_PREFIX + "$ErrorActionPreference = 'Stop';",
        "$wanted = @(" + wanted + ")",
        "$rows = @()",
        "try { $manager = New-Object -ComObject HNetCfg.HNetShare } catch { exit 52 }",
        "foreach ($connection in @($manager.EnumEveryConnection)) {",
        "    try {",
        "        $props = $manager.NetConnectionProps($connection)",
        "        $guid = [string]$props.Guid",
        "        if ($wanted -notcontains $guid) { continue }",
        "        $sharing = $manager.INetSharingConfigurationForINetConnection($connection)",
        "        $rows += [pscustomobject]@{ guid = $guid; enabled = [bool]$sharing.SharingEnabled; type = [int]$sharing.SharingConnectionType }",
        "    } catch { continue }",
        "}",
        "if ($rows.Count -eq 0) { exit 53 }",
        "[Console]::Out.Write((ConvertTo-Json -InputObject @($rows) -Compress))",
        "exit 0",
    ])
    try:
        completed = _run([_system32(r"WindowsPowerShell\v1.0\powershell.exe"), "-NoLogo", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", script], 4)
    except (OSError, subprocess.SubprocessError) as exc:
        raise HostedNetworkError("读取 Internet 连接共享状态超时或失败，无法确认共享关系。") from exc
    if completed.returncode != 0:
        raise HostedNetworkError("读取 Internet 连接共享状态失败，无法确认共享关系。")
    try:
        payload = json.loads(_decode_console(completed.stdout or b"").lstrip("\ufeff").strip())
    except (ValueError, UnicodeError) as exc:
        raise HostedNetworkError("Internet 连接共享状态返回格式异常，无法确认共享关系。") from exc
    if isinstance(payload, dict):
        payload = [payload]
    if not isinstance(payload, list):
        raise HostedNetworkError("Internet 连接共享状态返回格式异常，无法确认共享关系。")
    result = {}
    for row in payload:
        if not isinstance(row, dict) or not isinstance(row.get("enabled"), bool):
            raise HostedNetworkError("Internet 连接共享状态缺少必要字段，无法确认共享关系。")
        sharing_type = row.get("type")
        if isinstance(sharing_type, bool) or not isinstance(sharing_type, int):
            raise HostedNetworkError("Internet 连接共享类型无效，无法确认共享关系。")
        try:
            guid = str(uuid.UUID(str(row.get("guid", "")).strip("{}")))
        except (ValueError, AttributeError, TypeError) as exc:
            raise HostedNetworkError("Internet 连接共享状态包含无效网卡标识，无法确认共享关系。") from exc
        result[guid] = {"enabled": row["enabled"], "type": sharing_type}
    return result


def bind_ics(public_guid: str, private_guid: str) -> None:
    """把当前上行设为公用、Hosted 虚拟网卡设为专用共享，并等待网关地址就绪。"""
    public_wanted = _guid_braced(public_guid)
    private_wanted = _guid_braced(private_guid)
    script = _nl().join([
        _PS_PREFIX + "$ErrorActionPreference = 'Stop';",
        "$publicWanted = '" + public_wanted + "'",
        "$privateWanted = '" + private_wanted + "'",
        "$wanted = @($publicWanted, $privateWanted)",
        "$manager = New-Object -ComObject HNetCfg.HNetShare",
        "$publicConnection = $null; $privateConnection = $null",
        "foreach ($connection in @($manager.EnumEveryConnection)) {",
        "    try { $props = $manager.NetConnectionProps($connection); $guid = [string]$props.Guid } catch { continue }",
        "    if ($guid -eq $publicWanted) { $publicConnection = $connection }",
        "    if ($guid -eq $privateWanted) { $privateConnection = $connection }",
        "}",
        "if ($null -eq $publicConnection -or $null -eq $privateConnection) { exit 41 }",
        "$publicSharing = $manager.INetSharingConfigurationForINetConnection($publicConnection)",
        "$privateSharing = $manager.INetSharingConfigurationForINetConnection($privateConnection)",
        "try {",
        "    if ($publicSharing.SharingEnabled) { $publicSharing.DisableSharing() }",
        "    if ($privateSharing.SharingEnabled) { $privateSharing.DisableSharing() }",
        *_clear_home_net_lines("$wanted"),
        "    $publicSharing.EnableSharing(0)",
        "    $privateSharing.EnableSharing(1)",
        "    if (-not $publicSharing.SharingEnabled -or [int]$publicSharing.SharingConnectionType -ne 0) { exit 42 }",
        "    if (-not $privateSharing.SharingEnabled -or [int]$privateSharing.SharingConnectionType -ne 1) { exit 43 }",
        "} catch {",
        "    try { if ($privateSharing.SharingEnabled) { $privateSharing.DisableSharing() } } catch {}",
        "    try { if ($publicSharing.SharingEnabled) { $publicSharing.DisableSharing() } } catch {}",
        "    exit 44",
        "}",
        "$hosted = Get-NetAdapter -IncludeHidden -ErrorAction SilentlyContinue | Where-Object { $_.InterfaceGuid -eq $privateWanted } | Select-Object -First 1",
        "if ($null -eq $hosted) { exit 45 }",
        "$deadline = (Get-Date).AddSeconds(15)",
        "do {",
        "    $address = Get-NetIPAddress -InterfaceIndex $hosted.ifIndex -AddressFamily IPv4 -AddressState Preferred -ErrorAction SilentlyContinue | Where-Object { $_.IPAddress -eq '" + _ICS_GATEWAY + "' } | Select-Object -First 1",
        "    if ($null -ne $address) { exit 0 }",
        "    Start-Sleep -Milliseconds 300",
        "} while ((Get-Date) -lt $deadline)",
        "exit 46",
    ])
    try:
        completed = _run([_system32(r"WindowsPowerShell\v1.0\powershell.exe"), "-NoLogo", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", script], 50)
    except (OSError, subprocess.SubprocessError) as exc:
        raise HostedNetworkError("启用 Internet 连接共享失败，请确认以管理员身份运行 canwifi 后重试。") from exc
    if completed.returncode != 0:
        codes = {41: "找不到用于共享的上行或 Hosted 虚拟网卡", 42: "上行网卡的公用共享未生效", 43: "Hosted 虚拟网卡的专用共享未生效", 44: "Windows 拒绝绑定 Internet 连接共享", 45: "找不到 Hosted 虚拟网卡", 46: "等待 Hosted 网关地址 192.168.137.1 超时"}
        reason = codes.get(completed.returncode, f"错误码 {completed.returncode}")
        raise HostedNetworkError(f"启用 Internet 连接共享失败：{reason}。请确认以管理员身份运行 canwifi 后重试。")


def unbind_ics(guids: Iterable[str]) -> None:
    """移除本次使用的 HNetCfg 共享绑定及遗留的 HomeNet WMI 标志；只匹配给定 GUID，不重启 ICS 服务。"""
    wanted = ", ".join("'" + _guid_braced(guid) + "'" for guid in guids)
    if not wanted:
        return
    script = _nl().join([
        _PS_PREFIX + "$ErrorActionPreference = 'Stop';",
        "$wanted = @(" + wanted + ")",
        "$manager = New-Object -ComObject HNetCfg.HNetShare",
        "$failed = $false",
        "foreach ($connection in @($manager.EnumEveryConnection)) {",
        "    try {",
        "        $props = $manager.NetConnectionProps($connection)",
        "        if ($wanted -notcontains [string]$props.Guid) { continue }",
        "        $sharing = $manager.INetSharingConfigurationForINetConnection($connection)",
        "        if ($sharing.SharingEnabled) { $sharing.DisableSharing() }",
        "    } catch { $failed = $true }",
        "}",
        "try {",
        *_clear_home_net_lines("$wanted"),
        "} catch { $failed = $true }",
        "if ($failed) { exit 51 }",
        "exit 0",
    ])
    try:
        completed = _run([_system32(r"WindowsPowerShell\v1.0\powershell.exe"), "-NoLogo", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", script], 35)
    except (OSError, subprocess.SubprocessError) as exc:
        raise HostedNetworkError("解除 Internet 连接共享失败，请稍后重试关闭热点。") from exc
    if completed.returncode != 0:
        raise HostedNetworkError(f"解除 Internet 连接共享失败（错误码 {completed.returncode}）。请稍后重试关闭热点。")
