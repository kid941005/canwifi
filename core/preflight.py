"""开启热点前的只读自测：检查权限、Wi-Fi 网卡、互联网上行与驱动健康。

这里不启动热点、不写注册表、不重启服务或网卡；结果只用于展示和阻止
明显无法成功的启动。实际启动后的端点绑定、共享配对和实测频段仍由启动
流程独立验证。原生 PnP 元数据缺失时健康状态为未知，不能用普通回退快照
当成已通过健康检查。
"""

from __future__ import annotations

import ctypes
from dataclasses import dataclass
from enum import Enum
from typing import Callable, Optional

from core.hotspot import (
    HotspotError,
    _CAPABILITY_MESSAGES,
    _active_wifi_direct_adapters,
    _adapter_display_label,
    _adapter_has_wifi_direct_child,
    _assess_driver_health,
    _canonical_guid,
    _enumerate_wifi_adapters,
    _enum_name,
    _get_runtime,
    _hosted_virtual_adapter_guid,
    _query_net_adapters,
)


class CheckState(str, Enum):
    """单项自测结果；只有 FAIL 会阻止启动。"""

    PASS = "pass"
    WARNING = "warning"
    FAIL = "fail"


@dataclass(frozen=True)
class PreflightCheck:
    title: str
    state: CheckState
    detail: str
    advice: str = ""


@dataclass(frozen=True)
class PreflightReport:
    checks: tuple[PreflightCheck, ...]

    @property
    def failures(self) -> tuple[PreflightCheck, ...]:
        return tuple(item for item in self.checks if item.state is CheckState.FAIL)

    @property
    def warnings(self) -> tuple[PreflightCheck, ...]:
        return tuple(item for item in self.checks if item.state is CheckState.WARNING)

    @property
    def ready(self) -> bool:
        return bool(self.checks) and not self.failures

    def to_text(self) -> str:
        if not self.checks:
            lines = ["启动前自测没有返回任何检查结果，热点未启动。"]
        elif self.ready and not self.warnings:
            lines = ["启动前自测通过：网卡、驱动与管理员权限已就绪。"]
        elif self.ready:
            lines = ["启动前自测发现需注意事项，仍可尝试开启热点。"]
        else:
            lines = ["启动前自测未通过，热点未启动。请先处理以下问题："]
        markers = {
            CheckState.PASS: "[通过]",
            CheckState.WARNING: "[注意]",
            CheckState.FAIL: "[未通过]",
        }
        for item in self.checks:
            lines.append(f"{markers[item.state]} {item.title}：{item.detail}")
            if item.advice:
                lines.append(f"    建议：{item.advice}")
        lines.append("自测只读，不会修改网卡、驱动或服务；它不能代替启动后的绑定、共享与客户端上网验证。")
        return "\n".join(lines)


class PreflightNotReady(HotspotError):
    """启动前自测未通过；消息直接由现有失败提示展示。"""

    def __init__(self, report: PreflightReport):
        super().__init__(report.to_text())
        self.report = report


def _pass(title: str, detail: str) -> PreflightCheck:
    return PreflightCheck(title, CheckState.PASS, detail)


def _warn(title: str, detail: str, advice: str) -> PreflightCheck:
    return PreflightCheck(title, CheckState.WARNING, detail, advice)


def _fail(title: str, detail: str, advice: str) -> PreflightCheck:
    return PreflightCheck(title, CheckState.FAIL, detail, advice)


def _process_is_elevated() -> Optional[bool]:
    """不改令牌、不弹 UAC，只读判断当前进程是否已提升。"""
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return None


def _admin_check(elevated: Optional[bool]) -> PreflightCheck:
    if elevated is True:
        return _pass("管理员权限", "当前进程已提升，可以启停系统热点。")
    if elevated is None:
        return _fail(
            "管理员权限", "无法确认当前进程是否具有管理员权限。",
            "退出 canwifi 后右键 canwifi.exe，选择“以管理员身份运行”再试。",
        )
    return _fail(
        "管理员权限", "当前进程不是管理员权限，Windows 不允许创建或共享热点。",
        "退出 canwifi 后右键 canwifi.exe，选择“以管理员身份运行”；登录自启任务应指向当前程序。",
    )


def _enumerate_check(runtime) -> tuple[list[tuple[str, object]], Optional[PreflightCheck]]:
    try:
        pairs = list(_enumerate_wifi_adapters(runtime))
    except HotspotError as exc:
        return [], _fail(
            "Wi-Fi 网卡", str(exc),
            "先尝试拔插 USB 无线网卡（换一个 USB 口）或重启电脑；仍失败时更新厂商驱动，再点击“刷新网卡”。",
        )
    except Exception as exc:
        return [], _fail(
            "Wi-Fi 网卡", f"读取 Wi-Fi 网卡失败（{type(exc).__name__}）。",
            "点击“刷新网卡”后重试；若反复失败，重新打开 canwifi、拔插 USB 无线网卡或重启电脑。",
        )
    if not pairs:
        return [], _fail(
            "Wi-Fi 网卡", "没有找到可用的 Wi-Fi 网卡。",
            "插入 USB 无线网卡并安装厂商驱动；如果是内置网卡，请在设备管理器确认它已启用，然后点击“刷新网卡”。",
        )
    guid_list = [guid for guid, _ in pairs]
    return pairs, _pass("Wi-Fi 网卡", f"系统识别到 {len(guid_list)} 张 Wi-Fi 网卡。")


def _uplink_check(runtime, profile) -> tuple[Optional[str], PreflightCheck]:
    if profile is None:
        return None, _fail(
            "互联网上行", "Windows 没有报告当前互联网连接。",
            "先让电脑连上 Wi-Fi 或有线网络并确认能打开网页，然后点击“刷新网卡”再试。",
        )
    try:
        adapter = getattr(profile, "network_adapter", None)
        if adapter is None:
            raise ValueError("network adapter missing")
        uplink_guid = _canonical_guid(adapter.network_adapter_id)
    except Exception:
        return None, _fail(
            "互联网上行", "Windows 报告了互联网连接，但无法识别对应的上行网卡。",
            "断开并重新连接当前 Wi-Fi 或有线网络后，再点击“刷新网卡”。",
        )
    try:
        capability = runtime.NetworkOperatorTetheringManager.get_tethering_capability_from_connection_profile(profile)
        capability_name = _enum_name(capability)
    except Exception as exc:
        return uplink_guid, _fail(
            "热点能力", f"Windows 没有返回当前互联网连接的热点能力（{type(exc).__name__}）。",
            "确认 Windows 是无网络的移动热点服务正常；关闭并重新打开 canwifi；仍失败时重启电脑后重试。",
        )
    if capability_name != "ENABLED":
        reason = _CAPABILITY_MESSAGES.get(capability_name, f"Windows 报告无法使用移动热点（{capability_name}）")
        return uplink_guid, _fail(
            "热点能力", f"{reason}。",
            "确认当前网络不是受限网络、Windows 已更新且不是组策略禁用了热点；可断开当前网络后换一个网络再试。",
        )
    return uplink_guid, _pass("互联网上行", "Windows 报告当前互联网连接可用，热点能力已启用。")


def _snapshot_check(error: Optional[Exception]) -> PreflightCheck:
    if error is not None:
        detail = f"读取 Windows 网络适配器状态失败（{type(error).__name__}）。"
    else:
        detail = "无法读取 Windows 的网络适配器详细状态（原生查询与回退查询都没有结果）。"
    return _fail(
        "网络适配器状态", detail,
        "点击“刷新网卡”后重试；仍失败时重新打开 canwifi，确认 _internal/native/canwifi-netprobe.exe 与发行包完整，必要时重启电脑。",
    )

def _target_check(adapters: dict, uplink_guid: Optional[str], adapter_id: Optional[str],
                  friendly: Optional[dict]) -> tuple[PreflightCheck, Optional[str]]:
    ordered = list(adapters)
    if adapter_id is not None:
        chosen = _canonical_guid(adapter_id)
        if chosen not in adapters:
            return _fail(
                "热点网卡", "当前选择的热点网卡已不在系统的 Wi-Fi 网卡列表中。",
                "点击“刷新网卡”，重新选择要发射热点的无线网卡后再试。",
            ), None
    else:
        chosen = next((guid for guid in ordered if guid != uplink_guid), None)
        if chosen is None:
            return _fail(
                "热点网卡", "除了正在上网的网卡，没有第二张可用的 Wi-Fi 网卡。",
                "插入另一张 USB 无线网卡，或改用有线网络作为上行，然后点击“刷新网卡”。",
            ), None
    if uplink_guid and chosen == uplink_guid:
        return _fail(
            "热点网卡", "所选网卡正在提供互联网上行，不能同时作为热点网卡。",
            "在“热点网卡”下拉框改选另一张 Wi-Fi 网卡；若只有一张，请改用有线网络上网或插入第二张 USB 无线网卡。",
        ), None
    info = friendly.get(chosen) if isinstance(friendly, dict) else None
    label = _adapter_display_label(info, "所选 Wi-Fi 网卡") if isinstance(info, dict) else "所选 Wi-Fi 网卡"
    return _pass("热点网卡", f"已选择「{label}」，与当前互联网上行网卡分离。"), chosen


def _health_detail(reasons: tuple[str, ...]) -> str:
    parts = []
    labels = {
        "network_snapshot_unavailable": "无法读取网络适配器状态",
        "adapter_missing": "系统未找到所选 Wi-Fi 网卡",
        "mac_missing": "驱动没有提供 MAC 地址",
        "mac_zero": "MAC 地址全为零，通常表示驱动初始化未完成或被重置",
        "mac_invalid": "MAC 地址无效",
        "pnp_identity_missing": "系统缺少网卡的 PnP 标识",
        "wfd_child_missing": "没有发现 Wi-Fi Direct 虚拟端点",
        "pnp_health_unavailable": "未能读取原生 PnP 健康信息",
        "pnp_not_present": "系统报告网卡当前不在位",
        "pnp_problem_unknown": "Windows 返回了无法识别的 PnP 问题码",
    }
    for reason in reasons:
        if reason.startswith("adapter_status_"):
            status = reason.removeprefix("adapter_status_")
            parts.append("网卡被禁用" if status == "disabled" else f"网卡状态异常（{status}）")
        elif reason.startswith("pnp_problem_"):
            parts.append(f"Windows 报告网卡存在问题（问题码 {reason[12:]}）")
        else:
            parts.append(labels.get(reason, f"系统报告异常（{reason}）"))
    return "；".join(parts) if parts else "系统没有给出具体原因"


def _health_advice(reasons: tuple[str, ...]) -> str:
    if any(reason in reasons for reason in ("network_snapshot_unavailable", "pnp_health_unavailable")):
        return "点击“刷新网卡”；仍失败时重新解压完整发行包或重新打开 canwifi。若设备管理器有黄色感叹号，更新或重装厂商驱动后再试。"
    if "adapter_status_disabled" in reasons:
        return "在 Windows“设置 → 网络和 Internet”或设备管理器中启用这张 Wi-Fi 网卡，然后点击“刷新网卡”。"
    if any(reason.startswith("adapter_status_") for reason in reasons):
        return "点击“刷新网卡”；仍异常时打开设备管理器确认网卡已启用，再重新插拔 USB 网卡或重启电脑。"
    return "先点击“刷新网卡”；若仍失败，打开设备管理器查看网卡问题码。可重新插拔 USB 网卡（换 USB 口）或重启电脑；不要反复重启驱动，仍无效时更新或重装厂商驱动。"


def _driver_check(adapter_guid: str, friendly: dict) -> PreflightCheck:
    health = _assess_driver_health(adapter_guid, friendly, require_wfd_child=False)
    if not health.checked or "pnp_health_unavailable" in health.reasons:
        detail = "Windows 没有提供完整的原生 PnP 健康信息" if health.checked else "无法读取网络适配器状态"
        return _fail(
            "驱动状态", f"驱动健康状态未知：{detail}，不能确认是否已就绪。",
            _health_advice(health.reasons),
        )
    if not health.healthy:
        return _fail(
            "驱动状态", f"所选网卡的驱动或系统状态未通过：{_health_detail(health.reasons)}。",
            _health_advice(health.reasons),
        )
    if _adapter_has_wifi_direct_child(adapter_guid, friendly):
        return _pass("驱动状态", "所选网卡的基础 PnP、MAC 地址与 Wi-Fi Direct 虚拟端点均正常。")
    return _warn(
        "驱动状态", "所选网卡的基础驱动状态正常，但当前没有 Wi-Fi Direct 虚拟端点。自动或 5 GHz 优先启动时可能先请求单独授权重启 Windows 无线网络服务，不会自动重启。",
        "先尝试拔插 USB 网卡或点击“刷新网卡”。启动时只有在健康检查通过且你明确同意后，才会执行一次受控恢复。",
    )


def _existing_hotspot_check(friendly: dict) -> PreflightCheck:
    active_wfd = _active_wifi_direct_adapters(friendly)
    hosted_guid = _hosted_virtual_adapter_guid(friendly)
    if not active_wfd and hosted_guid is None:
        return _pass("已有热点", "未发现其他程序或 Windows 已开启的热点接口。")
    kinds = []
    if active_wfd:
        kinds.append("Wi-Fi Direct 热点接口")
    if hosted_guid is not None:
        kinds.append("旧式承载热点接口")
    joined = "、".join(kinds)
    return _fail(
        "已有热点", f"检测到活动的{joined}，当前已有热点正在运行。",
        "请先手动关闭 Windows 移动热点或其他程序的热点，确认无线网络恢复后点击“刷新网卡”再试；canwifi 不会接管或停止已有热点。",
    )


def run_preflight_self_check(
    adapter_id: Optional[str] = None, *, runtime=None, elevated: Optional[bool] = None,
    snapshot_provider: Optional[Callable[[], object]] = None,
) -> PreflightReport:
    """执行只读自测。可注入 runtime/elevated/snapshot_provider 供离线测试。"""
    checks = [_admin_check(elevated if elevated is not None else _process_is_elevated())]
    try:
        rt = runtime if runtime is not None else _get_runtime()
    except Exception as exc:
        checks.append(_fail(
            "运行组件", f"无法加载 Windows 无线运行组件：{exc}",
            "确认使用的是完整发行包并以管理员身份运行；源码运行时先执行 pip install -r requirements.txt。",
        ))
        return PreflightReport(tuple(checks))
    pairs, enumerations = _enumerate_check(rt)
    if enumerations is not None and not pairs:
        checks.append(enumerations)
        return PreflightReport(tuple(checks))
    checks.append(enumerations)
    adapters = dict(pairs)
    profile = None
    try:
        profile = rt.NetworkInformation.get_internet_connection_profile()
    except Exception as exc:
        checks.append(_fail(
            "互联网上行", f"读取 Windows 当前互联网连接失败（{type(exc).__name__}）。",
            "点击“刷新网卡”后重试；仍失败时重新打开 canwifi 并确认电脑已经联网。",
        ))
    if profile is None and not any(item.title == "互联网上行" for item in checks):
        uplink_for_message = _fail(
            "互联网上行", "Windows 没有报告当前互联网连接。",
            "先让电脑连上 Wi-Fi 或有线网络并确认能打开网页，然后点击“刷新网卡”再试。",
        )
        checks.append(uplink_for_message)
        uplink_guid = None
    elif profile is not None:
        uplink_guid, uplink_check = _uplink_check(rt, profile)
        checks.append(uplink_check)
    else:
        uplink_guid = None
    provider = snapshot_provider or _query_net_adapters
    friendly = None
    snapshot_error = None
    try:
        candidate = provider()
        if isinstance(candidate, dict) and candidate:
            friendly = candidate
    except Exception as exc:
        snapshot_error = exc
    if friendly is None:
        checks.append(_snapshot_check(snapshot_error))
    target_check, chosen_guid = _target_check(adapters, uplink_guid, adapter_id, friendly)
    checks.append(target_check)
    if friendly is not None:
        checks.append(_existing_hotspot_check(friendly))
        if chosen_guid is not None:
            checks.append(_driver_check(chosen_guid, friendly))
    return PreflightReport(tuple(checks))
