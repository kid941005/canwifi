"""启动前只读自测的离线契约：真实判定函数 + 假运行时/假系统快照，不触碰本机网络。"""

import unittest
import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from core.hotspot import HotspotError, WifiAdapterInfo
from core.netprobe import AdapterInventory
from core import preflight
from core.preflight import (
    CheckState, PreflightCheck, PreflightNotReady, PreflightReport,
    _admin_check, _driver_check, _health_detail, run_preflight_self_check,
)

USB_ID = "15f3d3c9-78ed-4d1c-9a4c-3653786614da"
INTEL_ID = "9cf46101-75ba-4520-913d-0b935f2b9408"
WFD_ID = "42f8e1fd-925f-4380-be50-7890d0862695"
USB_PNP_ID = r"USB\VID_0E8D&PID_7612\000000000"
INTEL_PNP_ID = r"PCI\VEN_8086&DEV_2723&SUBSYS_40808086&REV_1A\4&2dd5e221&0&00E8"
WFD_PNP_ID = r"{5d624f94-8850-40c3-a3fa-a4fd2080baf3}\vwifimp_wfd\6&30b02e43&0&14"


def make_inventory(*, wfd_status="Disconnected", usb_mac="20-0D-B0-45-23-C0",
                   include_wfd=True, with_health=True, hosted_status=None, usb_status="Disconnected"):
    entries = {
        USB_ID: {"name": "WLAN 2", "description": "802.11ac Wireless LAN Card", "status": usb_status,
                 "mac_address": usb_mac, "pnp_device_id": USB_PNP_ID, "parent_device_id": ""},
        INTEL_ID: {"name": "WLAN", "description": "Intel(R) Wi-Fi 6 AX200 160MHz", "status": "Up",
                   "mac_address": "48-68-4A-FF-9C-18", "pnp_device_id": INTEL_PNP_ID, "parent_device_id": ""},
    }
    if include_wfd:
        entries[WFD_ID] = {"name": "本地连接* 12", "description": "Microsoft Wi-Fi Direct Virtual Adapter #4",
                           "status": wfd_status, "mac_address": "20-0D-B0-45-23-C3",
                           "pnp_device_id": WFD_PNP_ID, "parent_device_id": USB_PNP_ID}
    if hosted_status is not None:
        entries["11111111-2222-3333-4444-555555555555"] = {
            "name": "本地连接* 11", "description": "Microsoft Hosted Network Virtual Adapter #2",
            "status": hosted_status, "mac_address": "20-0D-B0-45-23-C1",
            "pnp_device_id": r"{5d624f94-8850-40c3-a3fa-a4fd2080baf3}\vwifimp_sap\6&30b02e43&0&16",
            "parent_device_id": USB_PNP_ID,
        }
    if not with_health:
        return entries
    inventory = AdapterInventory(entries)
    inventory.health = {guid: {"pnp_present": True, "pnp_problem": 0} for guid in entries}
    return inventory


def make_pairs():
    return [
        (USB_ID, WifiAdapterInfo(USB_ID, "WLAN 2", "802.11ac Wireless LAN Card", "Disconnected", False)),
        (INTEL_ID, WifiAdapterInfo(INTEL_ID, "WLAN", "Intel(R) Wi-Fi 6 AX200 160MHz", "Up", True)),
    ]


class FakeNetworkInformation:
    def __init__(self, profile=..., error=None):
        self.profile = profile
        self.error = error

    def get_internet_connection_profile(self):
        if self.error is not None:
            raise self.error
        return self.profile


class FakeTetheringManager:
    capability = "ENABLED"

    @classmethod
    def get_tethering_capability_from_connection_profile(cls, _profile):
        return cls.capability


def make_runtime(*, profile=True, capability="ENABLED", profile_error=None):
    manager = type("ScenarioTetheringManager", (FakeTetheringManager,), {"capability": capability})
    if profile is True:
        profile_value = SimpleNamespace(network_adapter=SimpleNamespace(network_adapter_id=uuid.UUID(INTEL_ID)))
    elif profile is False:
        profile_value = None
    else:
        profile_value = profile
    return SimpleNamespace(
        NetworkInformation=FakeNetworkInformation(profile_value, profile_error),
        NetworkOperatorTetheringManager=manager,
    )


def run_check(*, inventory=None, pairs=None, runtime=None, elevated=True, adapter_id=None,
              provider=None):
    if runtime is None:
        runtime = make_runtime()
    if pairs is None:
        pairs = make_pairs()
    if provider is None:
        provider = lambda: make_inventory() if inventory is None else inventory
    with patch("core.preflight._enumerate_wifi_adapters", return_value=pairs):
        return run_preflight_self_check(adapter_id, runtime=runtime, elevated=elevated,
                                        snapshot_provider=provider)


class PreflightReportTests(unittest.TestCase):
    def test_empty_report_is_not_ready_and_never_claims_pass(self):
        report = PreflightReport(())
        self.assertFalse(report.ready)
        self.assertIn("没有返回任何检查结果", report.to_text())

    def test_report_text_distinguishes_pass_warning_failure_and_advice(self):
        passed = PreflightCheck("管理员权限", CheckState.PASS, "已提升。")
        self.assertTrue(PreflightReport((passed,)).ready)
        self.assertIn("启动前自测通过", PreflightReport((passed,)).to_text())
        warning = PreflightCheck("驱动状态", CheckState.WARNING, "缺少虚拟端点。", "先拔插网卡。")
        report = PreflightReport((passed, warning))
        self.assertTrue(report.ready)
        self.assertIn("需注意事项", report.to_text())
        self.assertIn("[注意] 驱动状态：缺少虚拟端点。", report.to_text())
        self.assertIn("建议：先拔插网卡。", report.to_text())
        failed = PreflightCheck("管理员权限", CheckState.FAIL, "未提升。", "以管理员身份运行。")
        report = PreflightReport((passed, warning, failed))
        self.assertFalse(report.ready)
        self.assertEqual(report.failures, (failed,))
        self.assertEqual(report.warnings, (warning,))
        text = report.to_text()
        self.assertTrue(text.startswith("启动前自测未通过，热点未启动。"))
        self.assertIn("[未通过] 管理员权限：未提升。", text)
        self.assertIn("建议：以管理员身份运行。", text)
        self.assertIn("自测只读", text)

    def test_not_ready_error_carries_report_for_worker_display(self):
        report = PreflightReport((PreflightCheck("管理员权限", CheckState.FAIL, "未提升。", "右键以管理员身份运行。"),))
        error = PreflightNotReady(report)
        self.assertIs(error.report, report)
        self.assertEqual(str(error), report.to_text())
        self.assertIsInstance(error, HotspotError)


class PreflightCheckTests(unittest.TestCase):
    def test_admin_check_is_tri_state_and_unknown_is_not_passed(self):
        self.assertEqual(_admin_check(True).state, CheckState.PASS)
        self.assertEqual(_admin_check(False).state, CheckState.FAIL)
        self.assertIn("管理员身份", _admin_check(False).advice)
        self.assertEqual(_admin_check(None).state, CheckState.FAIL)
        self.assertIn("无法确认", _admin_check(None).detail)

    def test_health_detail_names_known_and_unknown_reasons(self):
        detail = _health_detail(("pnp_problem_28", "adapter_status_disabled"))
        self.assertIn("问题码 28", detail)
        self.assertIn("网卡被禁用", detail)
        self.assertIn("网卡状态异常（weird）", _health_detail(("adapter_status_weird",)))
        self.assertIn("new_reason", _health_detail(("new_reason",)))

    def test_healthy_adapter_with_wfd_child_passes_driver_check(self):
        item = _driver_check(USB_ID, make_inventory())
        self.assertEqual(item.state, CheckState.PASS)
        self.assertIn("Wi-Fi Direct", item.detail)

    def test_healthy_adapter_without_wfd_child_warns_about_authorized_recovery(self):
        item = _driver_check(USB_ID, make_inventory(include_wfd=False))
        self.assertEqual(item.state, CheckState.WARNING)
        self.assertIn("Wi-Fi Direct", item.detail)
        self.assertIn("单独授权", item.detail)
        self.assertIn("不会自动重启", item.detail)

    def test_missing_native_pnp_metadata_is_unknown_not_healthy(self):
        item = _driver_check(USB_ID, make_inventory(with_health=False))
        self.assertEqual(item.state, CheckState.FAIL)
        self.assertIn("驱动健康状态未知", item.detail)
        self.assertIn("PnP", item.detail)

    def test_zero_mac_and_pnp_problem_fail_with_actionable_reason(self):
        zero = _driver_check(USB_ID, make_inventory(usb_mac="00-00-00-00-00-00"))
        self.assertEqual(zero.state, CheckState.FAIL)
        self.assertIn("MAC 地址全为零", zero.detail)
        self.assertIn("设备管理器", zero.advice)
        inv = make_inventory()
        inv.health[USB_ID] = {"pnp_present": True, "pnp_problem": 28}
        problem = _driver_check(USB_ID, inv)
        self.assertEqual(problem.state, CheckState.FAIL)
        self.assertIn("问题码 28", problem.detail)
        self.assertIn("设备管理器", problem.advice)

    def test_disabled_adapter_is_rejected_with_enable_advice(self):
        item = _driver_check(USB_ID, make_inventory(usb_status="Disabled"))
        self.assertEqual(item.state, CheckState.FAIL)
        self.assertIn("网卡被禁用", item.detail)
        self.assertIn("启用", item.advice)


class PreflightFlowTests(unittest.TestCase):
    def test_ready_path_reports_admin_adapter_uplink_target_existing_hotspot_and_driver(self):
        report = run_check()
        self.assertTrue(report.ready, report.to_text())
        self.assertEqual([item.title for item in report.checks],
                         ["管理员权限", "Wi-Fi 网卡", "互联网上行", "热点网卡", "已有热点", "驱动状态"])
        self.assertTrue(all(item.state is CheckState.PASS for item in report.checks))
        self.assertIn("WLAN 2", report.checks[3].detail)
        self.assertIn("启动前自测通过", report.to_text())

    def test_explicit_adapter_id_is_selected_and_default_skips_uplink(self):
        explicit = run_check(adapter_id=USB_ID)
        self.assertTrue(explicit.ready, explicit.to_text())
        default = run_check(adapter_id=None)
        self.assertTrue(default.ready, default.to_text())
        self.assertIn("WLAN 2", default.checks[3].detail)

    def test_non_admin_fails_before_any_start_and_suggests_manual_run_as_admin(self):
        report = run_check(elevated=False)
        self.assertFalse(report.ready)
        self.assertEqual(report.checks[0].title, "管理员权限")
        self.assertIn("以管理员身份运行", report.checks[0].advice)
        self.assertIn("启动前自测未通过，热点未启动", report.to_text())

    def test_enumeration_timeout_is_fast_failure_with_repair_advice_and_skips_snapshot(self):
        provider = MagicMock(side_effect=AssertionError("enumeration failure must stop self-check"))
        with patch("core.preflight._enumerate_wifi_adapters",
                   side_effect=HotspotError("读取 Wi-Fi 网卡超时（10 秒）")):
            report = run_preflight_self_check(runtime=make_runtime(), elevated=True, snapshot_provider=provider)
        self.assertFalse(report.ready)
        self.assertEqual(report.failures[-1].title, "Wi-Fi 网卡")
        self.assertIn("读取 Wi-Fi 网卡超时", report.failures[-1].detail)
        self.assertIn("拔插 USB", report.failures[-1].advice)
        provider.assert_not_called()

    def test_empty_wifi_adapter_list_fails_and_skips_snapshot(self):
        provider = MagicMock()
        report = run_check(pairs=[], provider=provider)
        self.assertFalse(report.ready)
        self.assertEqual(report.failures[-1].title, "Wi-Fi 网卡")
        self.assertIn("没有找到", report.failures[-1].detail)
        provider.assert_not_called()

    def test_capability_disabled_fails_with_explicit_capability_check(self):
        report = run_check(runtime=make_runtime(capability="DISABLED_BY_HARDWARE_LIMITATION"))
        self.assertFalse(report.ready)
        capability = next(item for item in report.failures if item.title == "热点能力")
        self.assertIn("组策略", capability.advice)
        self.assertNotIn("热点能力", [item.title for item in report.checks if item.state is CheckState.PASS])

    def test_no_internet_profile_fails_with_connect_first_advice(self):
        report = run_check(runtime=make_runtime(profile=False))
        self.assertFalse(report.ready)
        item = next(item for item in report.failures if item.title == "互联网上行")
        self.assertIn("没有报告当前互联网连接", item.detail)
        self.assertIn("连上", item.advice)

    def test_profile_read_error_is_reported_by_exception_type(self):
        report = run_check(runtime=make_runtime(profile_error=OSError("模拟查询失败")))
        self.assertFalse(report.ready)
        item = next(item for item in report.failures if item.title == "互联网上行")
        self.assertIn("OSError", item.detail)
        self.assertIn("点击“刷新网卡”", item.advice)

    def test_selected_uplink_is_rejected_before_driver_check(self):
        with patch("core.preflight._driver_check") as driver:
            report = run_check(adapter_id=INTEL_ID)
        self.assertFalse(report.ready)
        self.assertIn("不能同时作为热点网卡", report.failures[-1].detail)
        self.assertIn("另一张 Wi-Fi 网卡", report.failures[-1].advice)
        driver.assert_not_called()

    def test_missing_selected_adapter_fails_instead_of_falling_back(self):
        report = run_check(adapter_id="aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee")
        self.assertFalse(report.ready)
        self.assertEqual(report.failures[-1].title, "热点网卡")
        self.assertIn("不在", report.failures[-1].detail)

    def test_single_uplink_without_second_wifi_fails_with_second_adapter_advice(self):
        pairs = [(INTEL_ID, WifiAdapterInfo(INTEL_ID, "WLAN", "Intel", "Up", True))]
        report = run_check(pairs=pairs, adapter_id=None)
        self.assertFalse(report.ready)
        self.assertEqual(report.failures[-1].title, "热点网卡")
        self.assertIn("没有第二张", report.failures[-1].detail)
        self.assertIn("插入另一张 USB 无线网卡", report.failures[-1].advice)

    def test_snapshot_provider_exception_and_empty_result_fail_distinctly(self):
        failed = run_check(provider=MagicMock(side_effect=RuntimeError("模拟快照失败")))
        self.assertFalse(failed.ready)
        item = next(item for item in failed.failures if item.title == "网络适配器状态")
        self.assertIn("RuntimeError", item.detail)
        empty = run_check(provider=lambda: {})
        self.assertFalse(empty.ready)
        item = next(item for item in empty.failures if item.title == "网络适配器状态")
        self.assertIn("没有结果", item.detail)

    def test_existing_wifi_direct_or_hosted_hotspot_is_reported_without_takeover(self):
        wfd = run_check(inventory=make_inventory(wfd_status="Up"))
        self.assertFalse(wfd.ready)
        item = next(item for item in wfd.failures if item.title == "已有热点")
        self.assertIn("Wi-Fi Direct", item.detail)
        self.assertIn("不会接管", item.advice)
        hosted = run_check(inventory=make_inventory(hosted_status="Up"))
        self.assertFalse(hosted.ready)
        item = next(item for item in hosted.failures if item.title == "已有热点")
        self.assertIn("旧式承载", item.detail)
        self.assertIn("不会接管", item.advice)

    def test_disconnected_wfd_and_hosted_stubs_are_not_treated_as_active_hotspots(self):
        report = run_check(inventory=make_inventory(wfd_status="Disconnected", hosted_status="Disabled"))
        self.assertTrue(report.ready, report.to_text())
        item = next(item for item in report.checks if item.title == "已有热点")
        self.assertEqual(item.state, CheckState.PASS)

    def test_driver_failure_is_part_of_report_and_blocks_readiness(self):
        report = run_check(inventory=make_inventory(usb_mac="00-00-00-00-00-00"))
        self.assertFalse(report.ready)
        item = next(item for item in report.failures if item.title == "驱动状态")
        self.assertIn("MAC 地址全为零", item.detail)
        self.assertIn("[未通过] 驱动状态", report.to_text())

    def test_driver_warning_without_wfd_does_not_block_start_attempt(self):
        report = run_check(inventory=make_inventory(include_wfd=False))
        self.assertTrue(report.ready, report.to_text())
        self.assertEqual([item.title for item in report.warnings], ["驱动状态"])
        self.assertIn("仍可尝试", report.to_text())

    def test_missing_health_metadata_from_plain_fallback_blocks_with_unknown_reason(self):
        report = run_check(inventory=make_inventory(with_health=False))
        self.assertFalse(report.ready)
        item = next(item for item in report.failures if item.title == "驱动状态")
        self.assertIn("驱动健康状态未知", item.detail)


if __name__ == "__main__":
    unittest.main()
