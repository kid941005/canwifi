"""core.hotspot 的离线状态机测试：用假 WinRT 运行时替代真实网卡。"""

import ctypes
import unittest
import struct
import uuid
from enum import IntEnum
from types import SimpleNamespace
from unittest.mock import call, patch

from core import hotspot
from core.hotspot import DriverBandPolicy, HotspotError, HotspotManager


USB_ID = "5d11f36c-dddc-4d8f-af37-3f3c8a1e35f4"
INTEL_ID = "9cf46101-75ba-4520-913d-0b935f2b9408"

# 隐藏 WFD 虚拟网卡（真实 Windows 查询会为它们返回父网卡的 PnP 设备 ID）。
WFD3_ID = "150105a8-1ec1-4118-a468-12738c0e3718"
WFD4_ID = "42f8e1fd-925f-4380-be50-7890d0862695"
INTEL_WFD_ID = "70856805-fda5-4958-aeb3-407962fba1e5"
USB_PNP_ID = r"USB\VID_0E8D&PID_7612\000000000"
INTEL_PNP_ID = r"PCI\VEN_8086&DEV_2723&SUBSYS_40808086&REV_1A\4&2dd5e221&0&00E8"
WFD3_PNP_ID = r"{5d624f94-8850-40c3-a3fa-a4fd2080baf3}\vwifimp_wfd\6&30b02e43&0&13"
WFD4_PNP_ID = r"{5d624f94-8850-40c3-a3fa-a4fd2080baf3}\vwifimp_wfd\6&30b02e43&0&14"


class AsyncStatus(IntEnum):
    STARTED = 0
    COMPLETED = 1
    CANCELED = 2
    ERROR = 3


class TetheringCapability(IntEnum):
    ENABLED = 0
    DISABLED_BY_HARDWARE_LIMITATION = 2


class TetheringOperationStatus(IntEnum):
    SUCCESS = 0
    WI_FI_DEVICE_OFF = 3
    ALREADY_ON = 9


class TetheringOperationalState(IntEnum):
    UNKNOWN = 0
    ON = 1
    OFF = 2
    IN_TRANSITION = 3


class TetheringWiFiBand(IntEnum):
    AUTO = 0
    TWO_POINT_FOUR_GIGAHERTZ = 1
    FIVE_GIGAHERTZ = 2


class FakeOperation:
    def __init__(self, result=None):
        self.status = AsyncStatus.COMPLETED
        self.error_code = None
        self._result = result
        self.canceled = False

    def get_results(self):
        return self._result

    def cancel(self):
        self.canceled = True
        self.status = AsyncStatus.CANCELED


class FakeResult:
    def __init__(self, status, message=""):
        self.status = status
        self.additional_error_message = message


class FakeAccessPointConfig:
    def __init__(self):
        self.ssid = "Windows 默认名称"
        self.passphrase = "DefaultPass123"
        self.band = TetheringWiFiBand.AUTO


class FakeTetheringManager:
    """记录创建参数、配置和启停顺序的可复位测试替身。"""

    created = []
    instances = []
    capability = TetheringCapability.ENABLED
    next_start_status = TetheringOperationStatus.SUCCESS
    next_stop_status = TetheringOperationStatus.SUCCESS
    start_statuses = []

    @classmethod
    def reset(cls):
        cls.created = []
        cls.instances = []
        cls.capability = TetheringCapability.ENABLED
        cls.next_start_status = TetheringOperationStatus.SUCCESS
        cls.next_stop_status = TetheringOperationStatus.SUCCESS
        cls.start_statuses = []

    @classmethod
    def create_from_connection_profile(cls, profile, adapter):
        manager = cls(profile, adapter)
        cls.created.append((profile, adapter))
        cls.instances.append(manager)
        return manager

    @classmethod
    def get_tethering_capability_from_connection_profile(cls, profile):
        return cls.capability

    def __init__(self, profile, adapter):
        self.profile = profile
        self.adapter = adapter
        self.tethering_operational_state = TetheringOperationalState.OFF
        self.access_point = FakeAccessPointConfig()
        self.operations = []
        self.clients = []

    def get_current_access_point_configuration(self):
        return self.access_point

    def configure_access_point_async(self, config):
        self.operations.append(("configure", config.ssid, config.passphrase))
        self.access_point = config
        # 真实 ConfigureAccessPointAsync 是 IAsyncAction，get_results() 返回 None。
        return FakeOperation(None)

    def start_tethering_async(self):
        self.operations.append(("start",))
        # 回退测试可排队每次尝试的启动结果；没有队列时沿用 next_start_status。
        status = self.start_statuses.pop(0) if self.start_statuses else self.next_start_status
        if status in (TetheringOperationStatus.SUCCESS, TetheringOperationStatus.ALREADY_ON):
            self.tethering_operational_state = TetheringOperationalState.ON
            return FakeOperation(FakeResult(status))
        return FakeOperation(FakeResult(status, "模拟网卡拒绝"))

    def stop_tethering_async(self):
        self.operations.append(("stop",))
        if self.next_stop_status == TetheringOperationStatus.SUCCESS:
            self.tethering_operational_state = TetheringOperationalState.OFF
        return FakeOperation(FakeResult(self.next_stop_status))

    def get_tethering_clients(self):
        return self.clients


def wifi_adapter(guid):
    return SimpleNamespace(network_adapter=SimpleNamespace(network_adapter_id=uuid.UUID(guid)))


class HotspotManagerTests(unittest.TestCase):
    def setUp(self):
        FakeTetheringManager.reset()
        self.usb_adapter = wifi_adapter(USB_ID)
        self.intel_adapter = wifi_adapter(INTEL_ID)
        self.profile = SimpleNamespace(network_adapter=self.intel_adapter.network_adapter)
        self.runtime = SimpleNamespace(
            TetheringWiFiBand=TetheringWiFiBand,
            WiFiAdapter=SimpleNamespace(
                find_all_adapters_async=lambda: FakeOperation([self.usb_adapter, self.intel_adapter])
            ),
            AsyncStatus=AsyncStatus,
            NetworkInformation=SimpleNamespace(
                get_internet_connection_profile=lambda: self.profile
            ),
            NetworkOperatorTetheringManager=FakeTetheringManager,
            TetheringCapability=TetheringCapability,
            TetheringOperationStatus=TetheringOperationStatus,
            TetheringOperationalState=TetheringOperationalState,
        )
        self.friendly = {
            USB_ID: {
                "name": "WLAN 2", "description": "802.11ac Wireless LAN Card", "status": "Disconnected",
                "mac_address": "20-0D-B0-45-23-C0", "pnp_device_id": USB_PNP_ID, "parent_device_id": "",
            },
            INTEL_ID: {
                "name": "WLAN", "description": "Intel(R) Wi-Fi 6 AX200 160MHz", "status": "Up",
                "mac_address": "48-68-4A-FF-9C-18", "pnp_device_id": INTEL_PNP_ID, "parent_device_id": "",
            },
            WFD3_ID: {
                "name": "本地连接* 11", "description": "Microsoft Wi-Fi Direct Virtual Adapter #3",
                "status": "Disconnected", "mac_address": "20-0D-B0-45-23-C2",
                "pnp_device_id": WFD3_PNP_ID, "parent_device_id": USB_PNP_ID,
            },
            WFD4_ID: {
                "name": "本地连接* 12", "description": "Microsoft Wi-Fi Direct Virtual Adapter #4",
                "status": "Disconnected", "mac_address": "20-0D-B0-45-23-C3",
                "pnp_device_id": WFD4_PNP_ID, "parent_device_id": USB_PNP_ID,
            },
            INTEL_WFD_ID: {
                "name": "本地连接* 10", "description": "Microsoft Wi-Fi Direct Virtual Adapter #2",
                "status": "Up", "mac_address": "4A-68-4A-FF-9C-18",
                "pnp_device_id": r"{5d624f94-8850-40c3-a3fa-a4fd2080baf3}\vwifimp_wfd\7&intel&0&1",
                "parent_device_id": INTEL_PNP_ID,
            },
        }
        self.probe_patcher = patch.object(hotspot, "_probe_ics_dns", return_value=True)
        self.restart_ics_patcher = patch.object(hotspot, "_restart_ics_service")
        self.probe = self.probe_patcher.start()
        self.restart_ics = self.restart_ics_patcher.start()
        self.addCleanup(self.probe_patcher.stop)
        self.addCleanup(self.restart_ics_patcher.stop)
        # 网卡驱动注册表/重启与真实无线扫描独立测试；状态机测试显式替换这些边界。
        self.prepare_driver_patcher = patch.object(
            hotspot, "_prepare_driver_band", return_value=DriverBandPolicy()
        )
        self.verify_band_patcher = patch.object(hotspot, "_verify_actual_band", return_value=None)
        self.wait_adapter_patcher = patch.object(hotspot, "_wait_for_wifi_adapter")
        self.prepare_driver = self.prepare_driver_patcher.start()
        self.verify_band = self.verify_band_patcher.start()
        self.wait_adapter = self.wait_adapter_patcher.start()
        for patcher in (self.prepare_driver_patcher, self.verify_band_patcher, self.wait_adapter_patcher):
            self.addCleanup(patcher.stop)
        for patcher in (
            patch.object(hotspot, "_runtime", self.runtime),
            patch.object(hotspot, "_query_net_adapters", return_value=self.friendly),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_credentials_are_validated(self):
        hotspot._validate_credentials("a", "12345678")
        hotspot._validate_credentials("x" * 32, "!" * 63)
        hotspot._validate_credentials("汉" * 10, "TestPass123")  # 30 bytes
        hotspot._validate_credentials("wifi-" + "汉" * 9, "TestPass123")  # 32 bytes
        hotspot._validate_credentials("x" * 32, "TestPass123")
        invalid = [
            ("", "12345678"),
            ("   ", "12345678"),
            ("x" * 33, "12345678"),
            ("汉" * 11, "TestPass123"),  # 33 bytes, only 11 characters
            ("name", "1234567"),
            ("name", "x" * 64),
            ("name", "密码密码密码密码"),
            ("name", "1234\x005678"),
        ]
        for ssid, passphrase in invalid:
            with self.subTest(ssid=ssid, length=len(passphrase)):
                with self.assertRaises(HotspotError):
                    hotspot._validate_credentials(ssid, passphrase)

    def test_list_adapters_marks_uplink_and_sorts_hotspot_candidates_first(self):
        adapters = HotspotManager().list_adapters()
        self.assertEqual([adapter.id for adapter in adapters], [USB_ID, INTEL_ID])
        usb, intel = adapters
        self.assertFalse(usb.is_uplink)
        self.assertTrue(intel.is_uplink)
        self.assertEqual(usb.display_name, "WLAN 2 — 802.11ac Wireless LAN Card")
        self.assertEqual(intel.display_name, "WLAN — Intel(R) Wi-Fi 6 AX200 160MHz")
        self.assertEqual(usb.status, "Disconnected")

    def test_selected_usb_adapter_starts_with_current_internet_profile(self):
        manager = HotspotManager()
        manager.create_hotspot("LiteWifi-Test", "TestPass123", "{" + USB_ID.upper() + "}")

        self.assertEqual(len(FakeTetheringManager.created), 1)
        profile, adapter = FakeTetheringManager.created[0]
        self.assertIs(profile, self.profile)
        self.assertIs(adapter, self.usb_adapter.network_adapter)
        tethering = FakeTetheringManager.instances[0]
        self.assertEqual([op[0] for op in tethering.operations], ["configure", "start"])
        self.assertEqual(tethering.access_point.ssid, "LiteWifi-Test")
        self.assertEqual(tethering.access_point.passphrase, "TestPass123")
        self.assertEqual(tethering.tethering_operational_state, TetheringOperationalState.ON)
        self.assertTrue(manager.is_running)
        self.assertEqual(manager.adapter_id, USB_ID)
        self.assertEqual(manager.band, None)
        self.assertIs(manager._tethering_manager, tethering)
        self.probe.assert_called_once_with()
        self.restart_ics.assert_not_called()

    def test_selected_band_is_configured_and_healthy_dns_needs_no_restart(self):
        self.verify_band.return_value = "5"
        manager = HotspotManager()
        manager.create_hotspot("LiteWifi-Test", "TestPass123", USB_ID, "5")

        tethering = FakeTetheringManager.instances[0]
        self.assertEqual(tethering.access_point.band, TetheringWiFiBand.FIVE_GIGAHERTZ)
        self.assertEqual(tethering.access_point.ssid, "LiteWifi-Test")
        self.assertEqual(manager.band, "5")
        self.assertTrue(manager.is_running)
        self.assertFalse(manager.dns_repaired)
        self.probe.assert_called_once_with()
        self.restart_ics.assert_not_called()

    def test_preferred_band_starts_with_five_ghz_and_keeps_five_ssid_when_it_succeeds(self):
        # auto 不再是 WinRT 的 AUTO：先请求真正的 FIVE_GIGAHERTZ，成功后不尝试 2.4 GHz。
        self.verify_band.return_value = "5"
        manager = HotspotManager()
        manager.create_hotspot("LiteWifi-5G", "TestPass123", USB_ID, "auto", ssid_24="LiteWifi-2G")

        self.assertEqual(len(FakeTetheringManager.created), 1)
        tethering = FakeTetheringManager.instances[0]
        self.assertEqual(tethering.access_point.band, TetheringWiFiBand.FIVE_GIGAHERTZ)
        self.assertEqual(tethering.access_point.ssid, "LiteWifi-5G")
        self.assertEqual(self.prepare_driver.call_args_list, [call(USB_ID, "5")])
        self.assertEqual(self.verify_band.call_args_list, [call("LiteWifi-5G", INTEL_ID)])
        self.assertEqual(manager.band, "auto")
        self.assertEqual(manager.effective_band, "5")
        self.assertEqual(manager.actual_band, "5")
        self.assertEqual(manager.ssid, "LiteWifi-5G")
        self.assertIsNone(manager.fallback_from)
        self.assertIsNone(manager.fallback_reason)
        self.assertTrue(manager.is_running)

    def test_fixed_2_4_still_maps_to_its_own_winrt_enum(self):
        self.verify_band.return_value = "2.4"
        manager = HotspotManager()
        manager.create_hotspot("LiteWifi-Test", "TestPass123", USB_ID, "2.4")
        tethering = FakeTetheringManager.instances[0]
        self.assertEqual(tethering.access_point.band, TetheringWiFiBand.TWO_POINT_FOUR_GIGAHERTZ)
        self.assertEqual(self.prepare_driver.call_args_list, [call(USB_ID, "2.4")])
        self.assertEqual(manager.band, "2.4")
        self.assertEqual(manager.effective_band, "2.4")
        self.assertIsNone(manager.fallback_from)

    def test_invalid_band_is_rejected_before_touching_the_adapter(self):
        manager = HotspotManager()
        with self.assertRaisesRegex(HotspotError, "不支持的热点频段"):
            manager.create_hotspot("LiteWifi-Test", "TestPass123", USB_ID, "6")
        self.assertEqual(FakeTetheringManager.created, [])
        self.assertFalse(manager.is_running)

    def test_silent_ics_dns_failure_restarts_sharedaccess_and_uses_new_manager(self):
        self.probe.side_effect = [False, True]
        self.verify_band.return_value = "5"
        manager = HotspotManager()
        manager.create_hotspot("LiteWifi-Test", "TestPass123", USB_ID, "5")

        self.assertEqual(self.probe.call_count, 2)
        self.restart_ics.assert_called_once_with()
        self.assertEqual(len(FakeTetheringManager.created), 2)
        first, second = FakeTetheringManager.instances
        self.assertEqual([op[0] for op in first.operations], ["configure", "start", "stop"])
        self.assertEqual(first.tethering_operational_state, TetheringOperationalState.OFF)
        self.assertEqual([op[0] for op in second.operations], ["configure", "start"])
        self.assertEqual(second.tethering_operational_state, TetheringOperationalState.ON)
        self.assertEqual(second.access_point.ssid, "LiteWifi-Test")
        self.assertEqual(second.access_point.passphrase, "TestPass123")
        self.assertEqual(second.access_point.band, TetheringWiFiBand.FIVE_GIGAHERTZ)
        self.assertIs(manager._tethering_manager, second)
        self.assertTrue(manager.is_running)
        self.assertTrue(manager.dns_repaired)
        self.assertEqual(manager.band, "5")

    def test_dns_repair_reapplies_driver_band_before_restarting_sharedaccess(self):
        # 真机回归：老 MediaTek 驱动在 ICS 重置后的第二次启动会退回 2.4 GHz。
        # 修复 DNS 时必须重新按请求频段准备驱动，并让新管理器使用新枚举的网卡。
        self.probe.side_effect = [False, True]
        self.prepare_driver.side_effect = [
            DriverBandPolicy(True, True, 1, 2),
            DriverBandPolicy(True, True, 2, 2),
        ]
        first_fresh = wifi_adapter(USB_ID)
        second_fresh = wifi_adapter(USB_ID)
        self.wait_adapter.side_effect = [first_fresh, second_fresh]
        self.verify_band.return_value = "5"
        manager = HotspotManager()
        manager.create_hotspot("LiteWifi-Test", "TestPass123", USB_ID, "5")

        self.assertEqual(len(FakeTetheringManager.created), 2)
        # 启动前准备频段后用第一份新对象；DNS 修复再次重载后用第二份新对象。
        self.assertIs(FakeTetheringManager.created[0][1], first_fresh.network_adapter)
        self.assertIs(FakeTetheringManager.created[1][1], second_fresh.network_adapter)
        self.assertEqual(self.prepare_driver.call_count, 2)
        for call in self.prepare_driver.call_args_list:
            self.assertEqual(call.args, (USB_ID, "5"))
        self.assertEqual(self.wait_adapter.call_count, 2)
        self.restart_ics.assert_called_once_with()
        self.assertEqual(self.verify_band.call_args.args, ("LiteWifi-Test", INTEL_ID))
        self.assertTrue(manager.is_running)
        self.assertTrue(manager.dns_repaired)
        self.assertEqual(manager.actual_band, "5")
        self.assertTrue(manager.driver_mode_changed)

    def test_failed_driver_reprepare_during_dns_repair_leaves_no_hotspot(self):
        self.probe.side_effect = [False]
        self.prepare_driver.side_effect = [DriverBandPolicy(), HotspotError("重新准备频段失败")]
        manager = HotspotManager()
        with self.assertRaisesRegex(HotspotError, "重新准备频段失败"):
            manager.create_hotspot("LiteWifi-Test", "TestPass123", USB_ID, "5")

        self.assertEqual(len(FakeTetheringManager.created), 1)
        first = FakeTetheringManager.instances[0]
        self.assertEqual([op[0] for op in first.operations], ["configure", "start", "stop"])
        self.assertEqual(first.tethering_operational_state, TetheringOperationalState.OFF)
        self.restart_ics.assert_not_called()
        self.assertFalse(manager.is_running)
        self.assertIsNone(manager._tethering_manager)

    def test_dns_still_broken_after_repair_is_reported_and_hotspot_is_cleaned_up(self):
        self.probe.side_effect = [False, False]
        manager = HotspotManager()
        with self.assertRaisesRegex(HotspotError, "DNS 代理仍无法解析"):
            manager.create_hotspot("LiteWifi-Test", "TestPass123", USB_ID, "5")

        self.assertEqual(len(FakeTetheringManager.created), 2)
        second = FakeTetheringManager.instances[1]
        self.assertEqual([op[0] for op in second.operations], ["configure", "start", "stop"])
        self.assertEqual(second.tethering_operational_state, TetheringOperationalState.OFF)
        self.assertFalse(manager.is_running)
        self.assertIsNone(manager._tethering_manager)
        self.assertIsNone(manager.adapter_id)
        self.assertIsNone(manager.band)
        self.assertFalse(manager.dns_repaired)

    def test_failed_ics_service_restart_does_not_leave_running_hotspot(self):
        self.probe.side_effect = [False]
        self.restart_ics.side_effect = HotspotError("重置失败")
        manager = HotspotManager()
        with self.assertRaisesRegex(HotspotError, "重置失败"):
            manager.create_hotspot("LiteWifi-Test", "TestPass123", USB_ID, "5")

        self.assertEqual(len(FakeTetheringManager.created), 1)
        self.assertEqual(
            FakeTetheringManager.instances[0].tethering_operational_state,
            TetheringOperationalState.OFF,
        )
        self.assertFalse(manager.is_running)
        self.assertIsNone(manager._tethering_manager)

    def test_without_selection_skips_uplink_and_uses_other_wifi_adapter(self):
        # Wi-Fi 枚举把上行网卡排在前面，自动选择仍必须跳过它。
        self.runtime.WiFiAdapter = SimpleNamespace(
            find_all_adapters_async=lambda: FakeOperation([self.intel_adapter, self.usb_adapter])
        )
        manager = HotspotManager()
        manager.create_hotspot("LiteWifi-Test", "TestPass123")
        _profile, adapter = FakeTetheringManager.created[0]
        self.assertIs(adapter, self.usb_adapter.network_adapter)
        self.assertEqual(manager.adapter_id, USB_ID)

    def test_without_second_wifi_adapter_refuses_auto_selection(self):
        self.runtime.WiFiAdapter = SimpleNamespace(
            find_all_adapters_async=lambda: FakeOperation([self.intel_adapter])
        )
        manager = HotspotManager()
        with self.assertRaisesRegex(HotspotError, "唯一可用的 Wi-Fi 网卡"):
            manager.create_hotspot("LiteWifi-Test", "TestPass123")
        self.assertEqual(FakeTetheringManager.created, [])
        self.assertFalse(manager.is_running)

    def test_current_uplink_adapter_cannot_be_selected_as_hotspot(self):
        manager = HotspotManager()
        with self.assertRaisesRegex(HotspotError, "正在提供互联网"):
            manager.create_hotspot("LiteWifi-Test", "TestPass123", INTEL_ID)
        self.assertEqual(FakeTetheringManager.created, [])
        self.assertFalse(manager.is_running)

    def test_unknown_adapter_is_rejected(self):
        manager = HotspotManager()
        with self.assertRaisesRegex(HotspotError, "所选 Wi-Fi 网卡已不存在"):
            manager.create_hotspot("LiteWifi-Test", "TestPass123", str(uuid.uuid4()))
        self.assertEqual(FakeTetheringManager.created, [])
        self.assertFalse(manager.is_running)

    def test_driver_mode_is_changed_then_fresh_adapter_and_actual_band_are_used(self):
        self.prepare_driver.return_value = DriverBandPolicy(True, True, 1, 2)
        fresh = wifi_adapter(USB_ID)
        self.wait_adapter.return_value = fresh
        self.verify_band.return_value = "5"
        manager = HotspotManager()
        manager.create_hotspot("LiteWifi-Test", "TestPass123", USB_ID, "5")

        self.prepare_driver.assert_called_once_with(USB_ID, "5")
        self.wait_adapter.assert_called_once_with(self.runtime, USB_ID)
        self.assertIs(FakeTetheringManager.created[0][1], fresh.network_adapter)
        self.verify_band.assert_called_once_with("LiteWifi-Test", INTEL_ID)
        self.assertEqual(manager.actual_band, "5")
        self.assertTrue(manager.driver_mode_changed)
        self.assertTrue(manager.is_running)

    def test_actual_24ghz_beacon_rejects_requested_5ghz_and_stops_hotspot(self):
        self.verify_band.return_value = "2.4"
        manager = HotspotManager()
        with self.assertRaisesRegex(HotspotError, "独立扫描实测为 2.4 GHz"):
            manager.create_hotspot("LiteWifi-Test", "TestPass123", USB_ID, "5")

        tethering = FakeTetheringManager.instances[0]
        self.assertEqual(tethering.tethering_operational_state, TetheringOperationalState.OFF)
        self.assertEqual([op[0] for op in tethering.operations], ["configure", "start", "stop"])
        self.assertFalse(manager.is_running)
        self.assertIsNone(manager.actual_band)

    def test_actual_5ghz_beacon_rejects_requested_24ghz(self):
        self.verify_band.return_value = "5"
        manager = HotspotManager()
        with self.assertRaisesRegex(HotspotError, "请求的频段是 2.4 GHz，但独立扫描实测为 5 GHz"):
            manager.create_hotspot("LiteWifi-Test", "TestPass123", USB_ID, "2.4")
        self.assertFalse(manager.is_running)

    def test_fixed_band_fails_if_no_beacon_is_observed_and_stops_hotspot(self):
        self.verify_band.return_value = None
        manager = HotspotManager()
        with self.assertRaisesRegex(HotspotError, "没有扫描到该热点，无法确认实际频段"):
            manager.create_hotspot("LiteWifi-Test", "TestPass123", USB_ID, "5")

        tethering = FakeTetheringManager.instances[0]
        self.assertEqual(tethering.tethering_operational_state, TetheringOperationalState.OFF)
        self.assertEqual([op[0] for op in tethering.operations], ["configure", "start", "stop"])
        self.assertFalse(manager.is_running)
        self.assertIsNone(manager.actual_band)

    def test_preferred_band_falls_back_when_5ghz_start_is_rejected(self):
        FakeTetheringManager.start_statuses = [
            TetheringOperationStatus.WI_FI_DEVICE_OFF,
            TetheringOperationStatus.SUCCESS,
        ]
        self.verify_band.return_value = "2.4"
        manager = HotspotManager()
        manager.create_hotspot("LiteWifi-Test", "TestPass123", USB_ID, "auto")

        self.assertEqual(len(FakeTetheringManager.created), 2)
        first, second = FakeTetheringManager.instances
        self.assertEqual(first.access_point.band, TetheringWiFiBand.FIVE_GIGAHERTZ)
        self.assertEqual([op[0] for op in first.operations], ["configure", "start"])
        self.assertEqual(first.tethering_operational_state, TetheringOperationalState.OFF)
        self.assertEqual(second.access_point.band, TetheringWiFiBand.TWO_POINT_FOUR_GIGAHERTZ)
        self.assertEqual([op[0] for op in second.operations], ["configure", "start"])
        self.assertEqual(second.tethering_operational_state, TetheringOperationalState.ON)
        self.assertEqual(self.prepare_driver.call_args_list, [call(USB_ID, "5"), call(USB_ID, "2.4")])
        self.assertEqual(self.verify_band.call_args_list, [call("LiteWifi-Test", INTEL_ID)])
        self.assertIs(manager._tethering_manager, second)
        self.assertEqual(manager.band, "auto")
        self.assertEqual(manager.effective_band, "2.4")
        self.assertEqual(manager.actual_band, "2.4")
        self.assertEqual(manager.fallback_from, "5")
        self.assertIn("Wi-Fi 网卡未开启", manager.fallback_reason)
        self.assertTrue(manager.is_running)

    def test_preferred_band_falls_back_when_5ghz_beacon_is_actually_2_4ghz(self):
        self.verify_band.side_effect = ["2.4", "2.4"]
        manager = HotspotManager()
        manager.create_hotspot("LiteWifi-Test", "TestPass123", USB_ID, "auto")

        self.assertEqual(len(FakeTetheringManager.created), 2)
        first, second = FakeTetheringManager.instances
        self.assertEqual([op[0] for op in first.operations], ["configure", "start", "stop"])
        self.assertEqual(first.tethering_operational_state, TetheringOperationalState.OFF)
        self.assertEqual(second.access_point.band, TetheringWiFiBand.TWO_POINT_FOUR_GIGAHERTZ)
        self.assertEqual([op[0] for op in second.operations], ["configure", "start"])
        self.assertEqual(second.tethering_operational_state, TetheringOperationalState.ON)
        self.assertEqual(self.probe.call_count, 2)
        self.assertEqual(self.prepare_driver.call_args_list, [call(USB_ID, "5"), call(USB_ID, "2.4")])
        self.assertIs(manager._tethering_manager, second)
        self.assertEqual(manager.effective_band, "2.4")
        self.assertEqual(manager.actual_band, "2.4")
        self.assertEqual(manager.fallback_from, "5")
        self.assertIn("请求的频段是 5 GHz，但独立扫描实测为 2.4 GHz", manager.fallback_reason)
        self.assertTrue(manager.is_running)

    def test_preferred_band_falls_back_when_5ghz_beacon_cannot_be_observed(self):
        self.verify_band.side_effect = [None, "2.4"]
        manager = HotspotManager()
        manager.create_hotspot("LiteWifi-Test", "TestPass123", USB_ID, "auto")

        self.assertEqual(len(FakeTetheringManager.created), 2)
        first = FakeTetheringManager.instances[0]
        self.assertEqual(first.tethering_operational_state, TetheringOperationalState.OFF)
        self.assertEqual(manager.effective_band, "2.4")
        self.assertEqual(manager.actual_band, "2.4")
        self.assertEqual(manager.fallback_from, "5")
        self.assertIn("没有扫描到该热点，无法确认实际频段", manager.fallback_reason)
        self.assertTrue(manager.is_running)

    def test_preferred_band_reports_both_failures_without_leaving_hotspot_running(self):
        self.verify_band.side_effect = ["2.4", "5"]
        manager = HotspotManager()
        with self.assertRaises(HotspotError) as caught:
            manager.create_hotspot("LiteWifi-Test", "TestPass123", USB_ID, "auto")

        message = str(caught.exception)
        self.assertIn("5 GHz 优先启动失败，且回退到 2.4 GHz 也未成功", message)
        self.assertIn("5 GHz：请求的频段是 5 GHz，但独立扫描实测为 2.4 GHz", message)
        self.assertIn("2.4 GHz：请求的频段是 2.4 GHz，但独立扫描实测为 5 GHz", message)
        self.assertEqual(len(FakeTetheringManager.created), 2)
        for tethering in FakeTetheringManager.instances:
            self.assertEqual([op[0] for op in tethering.operations], ["configure", "start", "stop"])
            self.assertEqual(tethering.tethering_operational_state, TetheringOperationalState.OFF)
        self.assertEqual(self.probe.call_count, 2)
        self.assertFalse(manager.is_running)
        for attribute in (
            "_tethering_manager", "adapter_id", "ssid", "passphrase", "band", "effective_band",
            "actual_band", "fallback_from", "fallback_reason",
        ):
            self.assertIsNone(getattr(manager, attribute), attribute)

    def test_preferred_band_falls_back_when_5ghz_driver_preparation_fails(self):
        self.prepare_driver.side_effect = [HotspotError("调整驱动需要管理员权限"), DriverBandPolicy()]
        self.verify_band.return_value = "2.4"
        manager = HotspotManager()
        manager.create_hotspot("LiteWifi-Test", "TestPass123", USB_ID, "auto")

        self.assertEqual(len(FakeTetheringManager.created), 1)
        tethering = FakeTetheringManager.instances[0]
        self.assertEqual(tethering.access_point.band, TetheringWiFiBand.TWO_POINT_FOUR_GIGAHERTZ)
        self.assertEqual(self.prepare_driver.call_args_list, [call(USB_ID, "5"), call(USB_ID, "2.4")])
        self.assertEqual(manager.effective_band, "2.4")
        self.assertEqual(manager.fallback_from, "5")
        self.assertIn("管理员权限", manager.fallback_reason)
        self.assertFalse(manager.driver_mode_changed)
        self.assertTrue(manager.is_running)

    def test_preferred_band_falls_back_after_dns_repair_still_fails(self):
        self.probe.side_effect = [False, False, True]
        self.verify_band.return_value = "2.4"
        manager = HotspotManager()
        manager.create_hotspot("LiteWifi-Test", "TestPass123", USB_ID, "auto")

        self.assertEqual(len(FakeTetheringManager.created), 3)
        first, repaired, fallback = FakeTetheringManager.instances
        self.assertEqual([op[0] for op in first.operations], ["configure", "start", "stop"])
        self.assertEqual([op[0] for op in repaired.operations], ["configure", "start", "stop"])
        self.assertEqual([op[0] for op in fallback.operations], ["configure", "start"])
        self.assertEqual(self.restart_ics.call_count, 1)
        self.assertIs(manager._tethering_manager, fallback)
        self.assertEqual(manager.effective_band, "2.4")
        self.assertEqual(manager.fallback_from, "5")
        self.assertIn("DNS 代理仍无法解析", manager.fallback_reason)
        self.assertFalse(manager.dns_repaired)
        self.assertTrue(manager.is_running)

    def test_dns_repair_and_driver_change_flags_accumulate_across_fallback(self):
        self.probe.side_effect = [False, True, True]
        self.prepare_driver.side_effect = [
            DriverBandPolicy(True, True, 1, 2),
            DriverBandPolicy(True, True, 2, 2),
            DriverBandPolicy(True, True, 2, 1),
        ]
        first_fresh, second_fresh, third_fresh = wifi_adapter(USB_ID), wifi_adapter(USB_ID), wifi_adapter(USB_ID)
        self.wait_adapter.side_effect = [first_fresh, second_fresh, third_fresh]
        self.verify_band.side_effect = ["2.4", "2.4"]
        manager = HotspotManager()
        manager.create_hotspot("LiteWifi-Test", "TestPass123", USB_ID, "auto")

        self.assertEqual(len(FakeTetheringManager.created), 3)
        self.assertEqual(
            [adapter for _profile, adapter in FakeTetheringManager.created],
            [first_fresh.network_adapter, second_fresh.network_adapter, third_fresh.network_adapter],
        )
        self.assertEqual(self.wait_adapter.call_count, 3)
        self.assertEqual(self.prepare_driver.call_args_list, [call(USB_ID, "5"), call(USB_ID, "5"), call(USB_ID, "2.4")])
        self.restart_ics.assert_called_once_with()
        self.assertIs(manager._tethering_manager, FakeTetheringManager.instances[2])
        self.assertEqual(manager.effective_band, "2.4")
        self.assertEqual(manager.actual_band, "2.4")
        self.assertEqual(manager.fallback_from, "5")
        self.assertTrue(manager.dns_repaired)
        self.assertTrue(manager.driver_mode_changed)
        self.assertTrue(manager.is_running)

    def test_separate_ssids_follow_the_band_that_wins(self):
        self.verify_band.side_effect = ["2.4", "2.4"]
        manager = HotspotManager()
        manager.create_hotspot(
            "LiteWifi-5G", "TestPass123", USB_ID, "auto", ssid_24="LiteWifi-2G"
        )

        first, second = FakeTetheringManager.instances
        self.assertEqual(first.access_point.band, TetheringWiFiBand.FIVE_GIGAHERTZ)
        self.assertEqual(first.access_point.ssid, "LiteWifi-5G")
        self.assertEqual(second.access_point.band, TetheringWiFiBand.TWO_POINT_FOUR_GIGAHERTZ)
        self.assertEqual(second.access_point.ssid, "LiteWifi-2G")
        self.assertEqual(self.verify_band.call_args_list, [
            call("LiteWifi-5G", INTEL_ID), call("LiteWifi-2G", INTEL_ID),
        ])
        self.assertEqual(manager.ssid, "LiteWifi-2G")
        self.assertEqual(manager.fallback_from, "5")
        self.assertTrue(manager.is_running)

    def test_fixed_2_4_uses_the_24ghz_ssid_and_never_falls_back(self):
        self.verify_band.return_value = "2.4"
        manager = HotspotManager()
        manager.create_hotspot(
            "LiteWifi-5G", "TestPass123", USB_ID, "2.4", ssid_24="LiteWifi-2G"
        )
        self.assertEqual(len(FakeTetheringManager.created), 1)
        tethering = FakeTetheringManager.instances[0]
        self.assertEqual(tethering.access_point.ssid, "LiteWifi-2G")
        self.assertEqual(self.verify_band.call_args_list, [call("LiteWifi-2G", INTEL_ID)])
        self.assertEqual(manager.ssid, "LiteWifi-2G")
        self.assertEqual(manager.band, "2.4")
        self.assertEqual(manager.effective_band, "2.4")
        self.assertIsNone(manager.fallback_from)

    def test_invalid_24ghz_ssid_is_rejected_before_touching_adapter(self):
        for bad_ssid in ("", "   ", "x" * 33):
            with self.subTest(length=len(bad_ssid)):
                manager = HotspotManager()
                with self.assertRaisesRegex(HotspotError, "热点名称"):
                    manager.create_hotspot(
                        "LiteWifi-Test", "TestPass123", USB_ID, "auto", ssid_24=bad_ssid
                    )
        self.assertEqual(FakeTetheringManager.created, [])
        self.assertFalse(manager.is_running)

    def test_stop_clears_preferred_band_fallback_metadata(self):
        self.verify_band.side_effect = ["2.4", "2.4"]
        manager = HotspotManager()
        manager.create_hotspot("LiteWifi-Test", "TestPass123", USB_ID, "auto")
        self.assertEqual(manager.fallback_from, "5")
        manager.stop_hotspot()
        self.assertEqual(
            FakeTetheringManager.instances[1].tethering_operational_state,
            TetheringOperationalState.OFF,
        )
        for attribute in ("effective_band", "fallback_from", "fallback_reason", "actual_band", "band"):
            self.assertIsNone(getattr(manager, attribute), attribute)
        self.assertFalse(manager.is_running)

    def test_only_one_wifi_adapter_means_no_independent_band_claim(self):
        self.runtime.WiFiAdapter = SimpleNamespace(
            find_all_adapters_async=lambda: FakeOperation([self.usb_adapter])
        )
        manager = HotspotManager()
        manager.create_hotspot("LiteWifi-Test", "TestPass123", USB_ID, "5")
        self.verify_band.assert_not_called()
        self.assertIsNone(manager.actual_band)
        self.assertTrue(manager.is_running)

    def test_failed_start_is_reported_and_not_marked_running(self):
        FakeTetheringManager.next_start_status = TetheringOperationStatus.WI_FI_DEVICE_OFF
        manager = HotspotManager()
        with self.assertRaisesRegex(HotspotError, "Wi-Fi 网卡未开启"):
            manager.create_hotspot("LiteWifi-Test", "TestPass123", USB_ID)
        tethering = FakeTetheringManager.instances[0]
        self.assertEqual(tethering.tethering_operational_state, TetheringOperationalState.OFF)
        self.assertFalse(manager.is_running)
        self.assertIsNone(manager._tethering_manager)
        self.assertIsNone(manager.adapter_id)

    def test_unavailable_capability_is_reported_before_creating_manager(self):
        FakeTetheringManager.capability = TetheringCapability.DISABLED_BY_HARDWARE_LIMITATION
        manager = HotspotManager()
        with self.assertRaisesRegex(HotspotError, "不支持移动热点"):
            manager.create_hotspot("LiteWifi-Test", "TestPass123", USB_ID)
        self.assertEqual(FakeTetheringManager.created, [])
        self.assertFalse(manager.is_running)

    def test_stop_uses_same_manager_and_clears_state(self):
        manager = HotspotManager()
        manager.create_hotspot("LiteWifi-Test", "TestPass123", USB_ID)
        tethering = FakeTetheringManager.instances[0]
        manager.stop_hotspot()

        self.assertEqual(len(FakeTetheringManager.created), 1)
        self.assertEqual([op[0] for op in tethering.operations], ["configure", "start", "stop"])
        self.assertEqual(tethering.tethering_operational_state, TetheringOperationalState.OFF)
        self.assertFalse(manager.is_running)
        self.assertIsNone(manager._tethering_manager)
        self.assertIsNone(manager.adapter_id)
        self.assertIsNone(manager.ssid)
        self.assertIsNone(manager.passphrase)
        self.assertIsNone(manager.band)
        self.assertFalse(manager.dns_repaired)

        manager.stop_hotspot()  # 已停止时重复停止应是无副作用的空操作。
        self.assertEqual([op[0] for op in tethering.operations], ["configure", "start", "stop"])

    def test_stop_failure_keeps_manager_for_retry(self):
        manager = HotspotManager()
        manager.create_hotspot("LiteWifi-Test", "TestPass123", USB_ID)
        tethering = FakeTetheringManager.instances[0]
        FakeTetheringManager.next_stop_status = TetheringOperationStatus.WI_FI_DEVICE_OFF
        with self.assertRaisesRegex(HotspotError, "停止热点失败"):
            manager.stop_hotspot()
        self.assertTrue(manager.is_running)
        self.assertIs(manager._tethering_manager, tethering)
        self.assertEqual(tethering.tethering_operational_state, TetheringOperationalState.ON)

        FakeTetheringManager.next_stop_status = TetheringOperationStatus.SUCCESS
        manager.stop_hotspot()
        self.assertEqual(len(FakeTetheringManager.created), 1)
        self.assertFalse(manager.is_running)
        self.assertIsNone(manager._tethering_manager)


    def _accept_custom_mac_start(self, backup, observation):
        """准备自定义 MAC 启动成功所需的边界替身，返回三个上下文管理器。"""
        self.wait_adapter.return_value = self.usb_adapter
        return (
            patch.object(hotspot, "_prepare_driver_mac", return_value=backup),
            patch.object(hotspot, "_wait_for_adapter_physical_mac"),
            patch.object(hotspot, "_observe_actual_hotspot", return_value=observation),
        )

    def test_custom_mac_checks_physical_mac_and_observed_bssid_then_restores_on_stop(self):
        backup = hotspot._AdapterMacBackup(USB_ID, "0015", False)
        observation = SimpleNamespace(band="5", bssid="20:0D:B0:45:23:C3")
        p_prepare, p_confirm, p_observe = self._accept_custom_mac_start(backup, observation)
        with p_prepare as prepare, p_confirm as confirm, p_observe as observe:
            manager = HotspotManager()
            manager.create_hotspot(
                "LiteWifi-Test", "TestPass123", USB_ID, "5", custom_mac="20:0d-b045:23:c0"
            )
            prepare.assert_called_once_with(USB_ID, "20:0D:B0:45:23:C0")
            self.wait_adapter.assert_called_once_with(self.runtime, USB_ID)
            confirm.assert_called_once_with(USB_ID, "20:0D:B0:45:23:C0")
            observe.assert_called_once_with("LiteWifi-Test", INTEL_ID)
            self.verify_band.assert_not_called()
            self.assertIs(FakeTetheringManager.created[0][1], self.usb_adapter.network_adapter)
            self.assertTrue(manager.is_running)
            self.assertEqual(manager.custom_mac, "20:0D:B0:45:23:C0")
            self.assertEqual(manager.actual_bssid, "20:0D:B0:45:23:C3")
            self.assertEqual(manager.actual_band, "5")
            self.assertIs(manager._mac_backup, backup)
            tethering = FakeTetheringManager.instances[0]
            self.assertEqual(tethering.tethering_operational_state, TetheringOperationalState.ON)

            with patch.object(hotspot, "_restore_driver_mac") as restore:
                manager.stop_hotspot()
                restore.assert_called_once_with(backup)
            self.assertEqual(tethering.tethering_operational_state, TetheringOperationalState.OFF)
            self.assertFalse(manager.is_running)
            self.assertIsNone(manager._tethering_manager)
            self.assertIsNone(manager._mac_backup)
            self.assertIsNone(manager.custom_mac)
            self.assertIsNone(manager.actual_bssid)

    def test_custom_mac_fallback_keeps_mac_for_24ghz_then_reports_derived_bssid(self):
        backup = hotspot._AdapterMacBackup(USB_ID, "0015", False)
        observations = [
            SimpleNamespace(band="2.4", bssid="20:0D:B0:45:23:D2"),
            SimpleNamespace(band="2.4", bssid="20:0D:B0:45:23:C3"),
        ]
        self.wait_adapter.return_value = self.usb_adapter
        with patch.object(hotspot, "_prepare_driver_mac", return_value=backup) as prepare, \
             patch.object(hotspot, "_wait_for_adapter_physical_mac") as confirm, \
             patch.object(hotspot, "_observe_actual_hotspot", side_effect=observations) as observe, \
             patch.object(hotspot, "_restore_driver_mac") as restore:
            manager = HotspotManager()
            manager.create_hotspot(
                "LiteWifi-5", "TestPass123", USB_ID, "auto", ssid_24="LiteWifi-24",
                custom_mac="20:0D:B0:45:23:C0",
            )
            self.assertEqual([c.args for c in observe.call_args_list], [
                ("LiteWifi-5", INTEL_ID), ("LiteWifi-24", INTEL_ID),
            ])
            prepare.assert_called_once_with(USB_ID, "20:0D:B0:45:23:C0")
            confirm.assert_called_once_with(USB_ID, "20:0D:B0:45:23:C0")
            restore.assert_not_called()
            self.assertEqual(len(FakeTetheringManager.instances), 2)
            first, second = FakeTetheringManager.instances
            self.assertEqual(first.tethering_operational_state, TetheringOperationalState.OFF)
            self.assertEqual(second.tethering_operational_state, TetheringOperationalState.ON)
            self.assertIs(manager._tethering_manager, second)
            self.assertEqual(manager.band, "auto")
            self.assertEqual(manager.effective_band, "2.4")
            self.assertEqual(manager.actual_band, "2.4")
            self.assertEqual(manager.ssid, "LiteWifi-24")
            self.assertEqual(manager.actual_bssid, "20:0D:B0:45:23:C3")
            self.assertEqual(manager.fallback_from, "5")
            self.assertIn("实测热点 BSSID", manager.fallback_reason)
            self.assertIs(manager._mac_backup, backup)

            manager.stop_hotspot()
            restore.assert_called_once_with(backup)

    def test_custom_mac_wrong_observed_bssid_stops_hotspot_and_restores_original_driver_value(self):
        backup = hotspot._AdapterMacBackup(USB_ID, "0015", False)
        observation = SimpleNamespace(band="5", bssid="20:0D:B0:45:23:D9")
        p_prepare, p_confirm, p_observe = self._accept_custom_mac_start(backup, observation)
        with p_prepare, p_confirm, p_observe, patch.object(hotspot, "_restore_driver_mac") as restore:
            manager = HotspotManager()
            with self.assertRaisesRegex(HotspotError, "实测热点 BSSID 为 20:0D:B0:45:23:D9"):
                manager.create_hotspot("LiteWifi-Test", "TestPass123", USB_ID, "5", custom_mac="20:0D:B0:45:23:C0")
            restore.assert_called_once_with(backup)
            self.assertEqual(len(FakeTetheringManager.instances), 1)
            self.assertEqual(FakeTetheringManager.instances[0].tethering_operational_state,
                             TetheringOperationalState.OFF)
            self.assertFalse(manager.is_running)
            self.assertIsNone(manager._mac_backup)
            self.assertIsNone(manager.custom_mac)
            self.assertIsNone(manager.actual_bssid)

    def test_custom_mac_failure_before_tethering_restores_driver_and_keeps_original_error(self):
        backup = hotspot._AdapterMacBackup(USB_ID, "0015", False)
        self.wait_adapter.return_value = self.usb_adapter
        with patch.object(hotspot, "_prepare_driver_mac", return_value=backup), \
             patch.object(hotspot, "_wait_for_adapter_physical_mac", side_effect=HotspotError("驱动报告地址不符")), \
             patch.object(hotspot, "_restore_driver_mac") as restore:
            manager = HotspotManager()
            with self.assertRaisesRegex(HotspotError, "驱动报告地址不符"):
                manager.create_hotspot("LiteWifi-Test", "TestPass123", USB_ID, "5", custom_mac="20:0D:B0:45:23:C0")
            restore.assert_called_once_with(backup)
            self.assertEqual(FakeTetheringManager.created, [])
            self.assertFalse(manager.is_running)
            self.assertIsNone(manager._mac_backup)

    def test_custom_mac_failure_reports_restore_failure_and_retains_backup_for_retry(self):
        backup = hotspot._AdapterMacBackup(USB_ID, "0015", False)
        self.wait_adapter.return_value = self.usb_adapter
        with patch.object(hotspot, "_prepare_driver_mac", return_value=backup), \
             patch.object(hotspot, "_wait_for_adapter_physical_mac", side_effect=HotspotError("驱动报告地址不符")), \
             patch.object(hotspot, "_restore_driver_mac", side_effect=[HotspotError("还原驱动参数失败"), None]) as restore:
            manager = HotspotManager()
            with self.assertRaises(HotspotError) as caught:
                manager.create_hotspot("LiteWifi-Test", "TestPass123", USB_ID, "5", custom_mac="20:0D:B0:45:23:C0")
            self.assertIn("驱动报告地址不符", str(caught.exception))
            self.assertIn("还原驱动参数失败", str(caught.exception))
            # 启动失败且热点从未创建，但 MAC 参数尚未还原：保留备份并要求重试关闭。
            self.assertTrue(manager.is_running)
            self.assertTrue(manager.pending_cleanup)
            self.assertIsNone(manager._tethering_manager)
            self.assertIs(manager._mac_backup, backup)
            self.assertEqual(manager.custom_mac, "20:0D:B0:45:23:C0")
            self.assertIsNone(manager.actual_bssid)
            with self.assertRaisesRegex(HotspotError, "热点已经在运行"):
                manager.create_hotspot("LiteWifi-Test", "TestPass123", USB_ID, "5", custom_mac="20:0D:B0:45:23:C0")
            manager.stop_hotspot()
            self.assertEqual(restore.call_count, 2)
        self.assertFalse(manager.is_running)
        self.assertFalse(manager.pending_cleanup)
        self.assertIsNone(manager._mac_backup)
        self.assertIsNone(manager.custom_mac)
        self.assertIsNone(manager.adapter_id)
        self.assertEqual(FakeTetheringManager.created, [])

    def test_cleanup_failure_does_not_fallback_and_retains_manager_for_retry(self):
        manager = HotspotManager()
        real_stop = hotspot._stop_tethering_manager

        def flaky_stop(runtime, tethering, what):
            if what == "清理未完成的热点":
                raise HotspotError("模拟清理失败")
            return real_stop(runtime, tethering, what)

        # _verify_actual_band 在本测试夹具中返回 None：5 GHz 已启动但无法确认频段，
        # 应用必须尝试清理。清理也失败时不能继续 2.4 GHz，否则会丢失待清理对象。
        with patch.object(hotspot, "_stop_tethering_manager", side_effect=flaky_stop):
            with self.assertRaises(HotspotError) as caught:
                manager.create_hotspot("LiteWifi-Test", "TestPass123", USB_ID, "auto")
        self.assertIn("无法确认实际频段", str(caught.exception))
        self.assertIn("关闭未完成的热点失败", str(caught.exception))
        self.assertIn("模拟清理失败", str(caught.exception))
        self.assertEqual(len(FakeTetheringManager.created), 1)
        only = FakeTetheringManager.instances[0]
        self.assertEqual(only.tethering_operational_state, TetheringOperationalState.ON)
        self.assertTrue(manager.is_running)
        self.assertTrue(manager.pending_cleanup)
        self.assertIs(manager._tethering_manager, only)
        self.assertEqual(manager.adapter_id, USB_ID)
        self.assertEqual(manager.ssid, "LiteWifi-Test")
        self.assertEqual(manager.band, "auto")
        self.assertIsNone(manager.effective_band)
        self.assertIsNone(manager.actual_band)
        with self.assertRaisesRegex(HotspotError, "热点已经在运行"):
            manager.create_hotspot("LiteWifi-Test", "TestPass123", USB_ID, "auto")

        # 不再有清理故障时，重试关闭应停止原来的那个管理器并清除全部待办状态。
        manager.stop_hotspot()
        self.assertEqual(only.tethering_operational_state, TetheringOperationalState.OFF)
        self.assertFalse(manager.is_running)
        self.assertFalse(manager.pending_cleanup)
        self.assertIsNone(manager._tethering_manager)
        self.assertIsNone(manager.adapter_id)

    def test_cleanup_failure_with_custom_mac_keeps_backup_until_retry_stops_and_restores(self):
        backup = hotspot._AdapterMacBackup(USB_ID, "0015", False)
        observation = SimpleNamespace(band="2.4", bssid="20:0D:B0:45:23:C3")
        p_prepare, p_confirm, p_observe = self._accept_custom_mac_start(backup, observation)

        def flaky_stop(runtime, tethering, what):
            if what == "清理未完成的热点":
                raise HotspotError("模拟驱动忙，暂不能停止")
            if tethering.tethering_operational_state != runtime.TetheringOperationalState.OFF:
                result = hotspot._wait(tethering.stop_tethering_async())
                hotspot._check_result(result, what)
                hotspot._wait_for_state(tethering, runtime.TetheringOperationalState.OFF)

        with p_prepare, p_confirm, p_observe, \
             patch.object(hotspot, "_stop_tethering_manager", side_effect=flaky_stop), \
             patch.object(hotspot, "_restore_driver_mac") as restore:
            manager = HotspotManager()
            with self.assertRaises(HotspotError) as caught:
                manager.create_hotspot(
                    "LiteWifi-Test", "TestPass123", USB_ID, "5", custom_mac="20:0D:B0:45:23:C0"
                )
            self.assertIn("实测为 2.4 GHz", str(caught.exception))
            self.assertIn("关闭未完成的热点失败", str(caught.exception))
            restore.assert_not_called()  # 热点仍在运行，不能先还原并重启物理网卡。
            only = FakeTetheringManager.instances[0]
            self.assertEqual(only.tethering_operational_state, TetheringOperationalState.ON)
            self.assertTrue(manager.is_running)
            self.assertTrue(manager.pending_cleanup)
            self.assertIs(manager._tethering_manager, only)
            self.assertIs(manager._mac_backup, backup)
            self.assertEqual(manager.custom_mac, "20:0D:B0:45:23:C0")
            self.assertIsNone(manager.actual_bssid)

        with patch.object(hotspot, "_restore_driver_mac") as retry_restore:
            manager.stop_hotspot()
            retry_restore.assert_called_once_with(backup)
        self.assertEqual(only.tethering_operational_state, TetheringOperationalState.OFF)
        self.assertEqual(only.operations.count(("stop",)), 1)
        self.assertFalse(manager.is_running)
        self.assertFalse(manager.pending_cleanup)
        self.assertIsNone(manager._tethering_manager)
        self.assertIsNone(manager._mac_backup)
        self.assertIsNone(manager.custom_mac)

    def test_prepare_mac_rollback_failure_keeps_backup_and_retry_only_restores_driver(self):
        backup = hotspot._AdapterMacBackup(USB_ID, "0015", False)
        failure = HotspotError("已写入自定义 MAC，但重新加载热点网卡失败，且还原原驱动参数也失败")
        failure.pending_mac_backup = backup
        with patch.object(hotspot, "_prepare_driver_mac", side_effect=failure):
            manager = HotspotManager()
            with self.assertRaises(HotspotError) as caught:
                manager.create_hotspot("LiteWifi-Test", "TestPass123", USB_ID, "5", custom_mac="20:0D:B0:45:23:C0")
            self.assertIs(caught.exception, failure)
            self.assertTrue(manager.is_running)
            self.assertTrue(manager.pending_cleanup)
            self.assertIsNone(manager._tethering_manager)
            self.assertIs(manager._mac_backup, backup)
            self.assertEqual(FakeTetheringManager.created, [])
        with patch.object(hotspot, "_restore_driver_mac") as restore:
            manager.stop_hotspot()
            restore.assert_called_once_with(backup)
        self.assertFalse(manager.is_running)
        self.assertFalse(manager.pending_cleanup)
        self.assertIsNone(manager._mac_backup)

    def test_custom_mac_stop_restore_failure_retains_state_for_retry(self):
        backup = hotspot._AdapterMacBackup(USB_ID, "0015", False)
        observation = SimpleNamespace(band="5", bssid="20:0D:B0:45:23:C3")
        p_prepare, p_confirm, p_observe = self._accept_custom_mac_start(backup, observation)
        with p_prepare, p_confirm, p_observe:
            manager = HotspotManager()
            manager.create_hotspot("LiteWifi-Test", "TestPass123", USB_ID, "5", custom_mac="20:0D:B0:45:23:C0")
            tethering = FakeTetheringManager.instances[0]
            with patch.object(hotspot, "_restore_driver_mac", side_effect=[HotspotError("原 MAC 还原失败，请重试"), None]) as restore:
                with self.assertRaisesRegex(HotspotError, "原 MAC 还原失败"):
                    manager.stop_hotspot()
                self.assertEqual(tethering.tethering_operational_state, TetheringOperationalState.OFF)
                self.assertTrue(manager.is_running)
                self.assertIs(manager._tethering_manager, tethering)
                self.assertIs(manager._mac_backup, backup)
                self.assertEqual(manager.custom_mac, "20:0D:B0:45:23:C0")
                manager.stop_hotspot()
                self.assertEqual(restore.call_count, 2)
            self.assertFalse(manager.is_running)
            self.assertIsNone(manager._tethering_manager)
            self.assertIsNone(manager._mac_backup)
            self.assertEqual(tethering.operations.count(("stop",)), 1)

    def test_custom_mac_refuses_without_second_wifi_before_touching_driver(self):
        self.runtime.WiFiAdapter.find_all_adapters_async = lambda: FakeOperation([self.usb_adapter])
        with patch.object(hotspot, "_prepare_driver_mac") as prepare:
            manager = HotspotManager()
            with self.assertRaisesRegex(HotspotError, "另一张 Wi-Fi 网卡"):
                manager.create_hotspot("LiteWifi-Test", "TestPass123", USB_ID, "5", custom_mac="20:0D:B0:45:23:C0")
            prepare.assert_not_called()
        self.assertEqual(FakeTetheringManager.created, [])
        self.assertFalse(manager.is_running)

    def test_custom_mac_rejects_invalid_value_before_touching_hardware(self):
        with patch.object(hotspot, "_get_runtime") as get_runtime:
            with self.assertRaisesRegex(HotspotError, "MAC 地址格式无效"):
                HotspotManager().create_hotspot("LiteWifi-Test", "TestPass123", USB_ID, "5", custom_mac="not-a-mac")
            get_runtime.assert_not_called()

    def test_custom_mac_accepts_newly_derived_wfd_bssid_reported_by_windows(self):
        backup = hotspot._AdapterMacBackup(USB_ID, "0015", False)
        before = {guid: dict(info) for guid, info in self.friendly.items()}
        after = {guid: dict(info) for guid, info in self.friendly.items()}
        after[USB_ID]["mac_address"] = "02-1A-2B-3C-4D-5E"
        after[WFD3_ID]["mac_address"] = "02-1A-2B-3C-4D-58"
        after[WFD4_ID]["mac_address"] = "02-1A-2B-3C-4D-59"
        self.wait_adapter.return_value = self.usb_adapter
        observation = SimpleNamespace(band="5", bssid="02:1A:2B:3C:4D:59")
        with (
            patch.object(hotspot, "_query_net_adapters", side_effect=[before, after]) as snapshots,
            patch.object(hotspot, "_prepare_driver_mac", return_value=backup) as prepare,
            patch.object(hotspot, "_wait_for_adapter_physical_mac") as confirm,
            patch.object(hotspot, "_observe_actual_hotspot", return_value=observation) as observe,
            patch.object(hotspot, "_restore_driver_mac") as restore,
        ):
            manager = HotspotManager()
            manager.create_hotspot(
                "LiteWifi-Test", "TestPass123", USB_ID, "5", custom_mac="02:1a:2b:3c:4d:5e"
            )
            self.assertEqual(snapshots.call_count, 2)
            prepare.assert_called_once_with(USB_ID, "02:1A:2B:3C:4D:5E")
            confirm.assert_called_once_with(USB_ID, "02:1A:2B:3C:4D:5E")
            observe.assert_called_once_with("LiteWifi-Test", INTEL_ID)
            self.assertTrue(manager.is_running)
            self.assertEqual(manager.custom_mac, "02:1A:2B:3C:4D:5E")
            self.assertEqual(manager.actual_bssid, "02:1A:2B:3C:4D:59")
            self.assertIs(manager._mac_backup, backup)
            manager.stop_hotspot()
            restore.assert_called_once_with(backup)
            self.assertIsNone(manager.actual_bssid)
            self.assertIsNone(manager._mac_backup)

    def test_custom_mac_rejects_unchanged_old_wfd_address_after_physical_mac_changed(self):
        backup = hotspot._AdapterMacBackup(USB_ID, "0015", False)
        self.wait_adapter.return_value = self.usb_adapter
        observation = SimpleNamespace(band="5", bssid="20:0D:B0:45:23:C3")
        with (
            patch.object(hotspot, "_prepare_driver_mac", return_value=backup),
            patch.object(hotspot, "_wait_for_adapter_physical_mac"),
            patch.object(hotspot, "_observe_actual_hotspot", return_value=observation),
            patch.object(hotspot, "_restore_driver_mac") as restore,
        ):
            manager = HotspotManager()
            with self.assertRaisesRegex(HotspotError, "实测热点 BSSID 为 20:0D:B0:45:23:C3"):
                manager.create_hotspot(
                    "LiteWifi-Test", "TestPass123", USB_ID, "5", custom_mac="02:1a:2b:3c:4d:5e"
                )
            restore.assert_called_once_with(backup)
            self.assertEqual(FakeTetheringManager.instances[0].tethering_operational_state,
                             TetheringOperationalState.OFF)
            self.assertFalse(manager.is_running)
            self.assertIsNone(manager.actual_bssid)
            self.assertIsNone(manager._mac_backup)



class MacNormalizationTests(unittest.TestCase):
    def test_valid_mac_formats_are_normalized_for_hotspot_network_driver(self):
        for raw in ("02:1a:2b:3c:4d:5e", "02-1A-2B-3C-4D-5E", "021A2B3C4D5E", "  02:1a-2B:3c-4D:5e  "):
            with self.subTest(raw=raw):
                self.assertEqual(hotspot.normalize_mac_address(raw), "02:1A:2B:3C:4D:5E")

    def test_invalid_or_unsafe_mac_values_are_rejected(self):
        for raw in ("", "02:1A:2B", "02:1A:2B:3C:4D:5Z", "02:1A:2B:3C:4D:5E:6F", "00:00:00:00:00:00",
                    "FF:FF:FF:FF:FF:FF", "03:1A:2B:3C:4D:5E"):
            with self.subTest(raw=raw):
                with self.assertRaises(HotspotError):
                    hotspot.normalize_mac_address(raw)

    def test_wfd_addresses_are_collected_only_from_children_of_the_selected_adapter(self):
        adapters = {
            WFD3_ID: {"description": "Microsoft Wi-Fi Direct Virtual Adapter #3",
                      "mac_address": "20-0D-B0-45-23-C2", "parent_device_id": USB_PNP_ID},
            WFD4_ID: {"pnp_device_id": WFD4_PNP_ID, "description": "自定义本地化名称",
                      "mac_address": "20-0D-B0-45-23-C3", "parent_device_id": USB_PNP_ID},
            INTEL_WFD_ID: {"description": "Microsoft Wi-Fi Direct Virtual Adapter #2",
                          "mac_address": "4A-68-4A-FF-9C-18", "parent_device_id": INTEL_PNP_ID},
            USB_ID: {"description": "802.11ac Wireless LAN Card",
                     "mac_address": "20-0D-B0-45-23-C0", "parent_device_id": USB_PNP_ID},
            "ignored": {"description": "Microsoft Wi-Fi Direct Virtual Adapter #9", "parent_device_id": USB_PNP_ID},
        }
        self.assertEqual(
            hotspot._wifi_direct_adapter_macs(adapters, USB_PNP_ID),
            frozenset({"20:0D:B0:45:23:C2", "20:0D:B0:45:23:C3"}),
        )
        self.assertEqual(hotspot._wifi_direct_adapter_macs(adapters, ""), frozenset())

    def test_custom_mac_accepts_actual_58_59_derivation_but_rejects_stale_old_wfd_address(self):
        baseline = hotspot._HotspotMacBaseline(
            "20:0D:B0:45:23:C0", USB_PNP_ID,
            frozenset({"20:0D:B0:45:23:C2", "20:0D:B0:45:23:C3"}),
        )
        after = frozenset({"02:1A:2B:3C:4D:58", "02:1A:2B:3C:4D:59"})
        # 真机实测：写物理 5E 后系统 WFD 为 58 / 59，不是旧规则推算的 60 / 61。
        hotspot._check_observed_bssid("02:1A:2B:3C:4D:5E", "02:1A:2B:3C:4D:59", after, baseline)
        hotspot._check_observed_bssid("02:1A:2B:3C:4D:5E", "02:1a:2b:3c:4d:5e", frozenset(), baseline)
        # 旧 WFD 地址在设置后没有变化，即便仍由系统上报也不能据此宣称新 MAC 已生效。
        with self.assertRaisesRegex(HotspotError, "实测热点 BSSID"):
            hotspot._check_observed_bssid(
                "02:1A:2B:3C:4D:5E", "20:0D:B0:45:23:C3",
                frozenset({"20:0D:B0:45:23:C2", "20:0D:B0:45:23:C3"}), baseline,
            )
        with self.assertRaisesRegex(HotspotError, "实测热点 BSSID"):
            hotspot._check_observed_bssid("02:1A:2B:3C:4D:5E", "02:1A:2B:3C:4D:5A", after, baseline)
        # 要求填写的恰好是原物理地址时，默认派生出的原 WFD 地址仍应视为成功。
        hotspot._check_observed_bssid(
            "20:0D:B0:45:23:C0", "20:0D:B0:45:23:C3",
            frozenset({"20:0D:B0:45:23:C2", "20:0D:B0:45:23:C3"}), baseline,
        )


class DriverMacPolicyTests(unittest.TestCase):
    """模拟注册表与驱动边界；测试不读写真实 NetworkAddress，不重启真实网卡。"""

    def setUp(self):
        self.subkey = "0015"
        self.backup = hotspot._AdapterMacBackup(USB_ID, self.subkey, False)
        self.find = patch.object(hotspot, "_find_adapter_driver_subkey", return_value=self.subkey).start()
        self.read = patch.object(hotspot, "_read_network_address_backup", return_value=self.backup).start()
        self.write = patch.object(hotspot, "_set_network_address_value").start()
        self.delete = patch.object(hotspot, "_delete_network_address_value").start()
        self.restart = patch.object(hotspot, "_restart_net_adapter").start()
        for patcher in (self.find, self.read, self.write, self.delete, self.restart):
            self.addCleanup(patcher.stop)

    def test_prepare_backs_up_original_then_writes_raw_hex_sz_and_restarts(self):
        backup = hotspot._prepare_driver_mac(USB_ID, "02:1A:2B:3C:4D:5E")
        self.find.assert_called_once_with(USB_ID)
        self.read.assert_called_once_with(USB_ID, self.subkey)
        self.write.assert_called_once_with(self.subkey, 1, "021A2B3C4D5E")
        self.restart.assert_called_once_with(USB_ID)
        self.assertIs(backup, self.backup)

    def test_prepare_permission_error_is_actionable_and_does_not_restart(self):
        self.write.side_effect = PermissionError("access denied")
        with self.assertRaisesRegex(HotspotError, "管理员身份"):
            hotspot._prepare_driver_mac(USB_ID, "02:1A:2B:3C:4D:5E")
        self.restart.assert_not_called()
        self.delete.assert_not_called()

    def test_prepare_missing_driver_entry_does_not_write(self):
        self.find.return_value = None
        with self.assertRaisesRegex(HotspotError, "未找到所选热点网卡的驱动参数"):
            hotspot._prepare_driver_mac(USB_ID, "02:1A:2B:3C:4D:5E")
        self.read.assert_not_called()
        self.write.assert_not_called()

    def test_prepare_restart_failure_restores_original_and_explains(self):
        self.restart.side_effect = HotspotError("重启失败")
        with patch.object(hotspot, "_restore_driver_mac") as restore:
            with self.assertRaisesRegex(HotspotError, "已还原原驱动参数") as caught:
                hotspot._prepare_driver_mac(USB_ID, "02:1A:2B:3C:4D:5E")
            restore.assert_called_once_with(self.backup)
            self.assertFalse(hasattr(caught.exception, "pending_mac_backup"))

    def test_prepare_restart_and_restore_failure_returns_unrecovered_backup(self):
        self.restart.side_effect = HotspotError("重启失败")
        with patch.object(hotspot, "_restore_driver_mac", side_effect=HotspotError("还原也失败")) as restore:
            with self.assertRaisesRegex(HotspotError, "且还原原驱动参数也失败") as caught:
                hotspot._prepare_driver_mac(USB_ID, "02:1A:2B:3C:4D:5E")
            restore.assert_called_once_with(self.backup)
            self.assertIs(getattr(caught.exception, "pending_mac_backup", None), self.backup)
            self.assertIn("重启失败", str(caught.exception))
            self.assertIn("还原也失败", str(caught.exception))

    def test_restore_deletes_value_when_adapter_originally_had_no_network_address(self):
        hotspot._restore_driver_mac(self.backup)
        self.delete.assert_called_once_with(self.subkey)
        self.write.assert_not_called()
        self.restart.assert_called_once_with(USB_ID)

    def test_restore_writes_original_value_and_type_exactly(self):
        backup = hotspot._AdapterMacBackup(USB_ID, self.subkey, True, "AABBCCDDEEFF", 1)
        hotspot._restore_driver_mac(backup)
        self.write.assert_called_once_with(self.subkey, 1, "AABBCCDDEEFF")
        self.delete.assert_not_called()
        self.restart.assert_called_once_with(USB_ID)

    def test_restore_delete_failure_keeps_actionable_error_and_does_not_restart(self):
        self.delete.side_effect = PermissionError("denied")
        with self.assertRaisesRegex(HotspotError, "还原所选热点网卡原来的 MAC 驱动参数失败"):
            hotspot._restore_driver_mac(self.backup)
        self.restart.assert_not_called()

    def test_physical_mac_must_match_after_reload(self):
        friendly = {USB_ID: {"mac_address": "02-1A-2B-3C-4D-5E"}}
        with patch.object(hotspot, "_query_net_adapters", return_value=friendly):
            self.assertIsNone(hotspot._wait_for_adapter_physical_mac(USB_ID, "02:1A:2B:3C:4D:5E", timeout=0.05))

    def test_physical_mac_mismatch_reports_driver_did_not_apply(self):
        friendly = {USB_ID: {"mac_address": "DE-AD-BE-EF-00-01"}}
        with patch.object(hotspot, "_query_net_adapters", return_value=friendly):
            with self.assertRaisesRegex(HotspotError, "实际报告的物理 MAC 为 DE:AD:BE:EF:00:01"):
                hotspot._wait_for_adapter_physical_mac(USB_ID, "02:1A:2B:3C:4D:5E", timeout=0.01)


class DriverBandPolicyTests(unittest.TestCase):
    """不读写真实注册表：验证 ChannelMode 策略、失败恢复和权限错误。"""

    def setUp(self):
        self.entry = hotspot._ChannelModeEntry("0015", 1, 1)
        patchers = [
            patch.object(hotspot, "_find_channel_mode_entry", return_value=self.entry),
            patch.object(hotspot, "_write_channel_mode"),
            patch.object(hotspot, "_restart_net_adapter"),
        ]
        self.find, self.write, self.restart = [patcher.start() for patcher in patchers]
        for patcher in patchers:
            self.addCleanup(patcher.stop)

    def test_5ghz_from_dual_mode_writes_5g_only_and_restarts(self):
        policy = hotspot._prepare_driver_band(USB_ID, "5")
        self.assertEqual(policy, DriverBandPolicy(True, True, 1, 2))
        self.write.assert_called_once_with(self.entry, 2)
        self.restart.assert_called_once_with(USB_ID)

    def test_24ghz_returns_driver_to_dual_mode_and_restarts(self):
        entry = hotspot._ChannelModeEntry("0015", 2, 1)
        self.find.return_value = entry
        policy = hotspot._prepare_driver_band(USB_ID, "2.4")
        self.assertEqual(policy, DriverBandPolicy(True, True, 2, 1))
        self.write.assert_called_once_with(entry, 1)
        self.restart.assert_called_once_with(USB_ID)

    def test_fixed_band_reloads_driver_even_when_registry_value_already_matches(self):
        # 真机回归：注册表已是 5G Only，但上一次运行后驱动实际仍发 2.4 GHz。
        # 值相同时仍须重启所选网卡让驱动重新应用；不能只信注册表。
        cases = (("5", 2, 2), ("2.4", 1, 1), ("5", 2, 2), ("2.4", 1, 1))
        for key, mode, desired in cases:
            with self.subTest(key=key, mode=mode):
                self.find.return_value = hotspot._ChannelModeEntry("0015", mode, 1)
                self.write.reset_mock()
                self.restart.reset_mock()
                policy = hotspot._prepare_driver_band(USB_ID, key)
                self.assertEqual(policy, DriverBandPolicy(True, True, mode, desired))
                self.write.assert_not_called()
                self.restart.assert_called_once_with(USB_ID)

    def test_none_and_retired_auto_key_leave_driver_untouched(self):
        # auto 现在由管理器拆成 5 GHz 和 2.4 GHz 两次固定频段尝试，不再直接传给驱动。
        for key in (None, "auto"):
            with self.subTest(key=key):
                self.find.reset_mock()
                self.assertEqual(hotspot._prepare_driver_band(USB_ID, key), DriverBandPolicy())
                self.find.assert_not_called()
                self.write.assert_not_called()
                self.restart.assert_not_called()

    def test_adapter_without_channel_mode_is_left_untouched(self):
        self.find.return_value = None
        self.assertEqual(hotspot._prepare_driver_band(USB_ID, "5"), DriverBandPolicy())
        self.write.assert_not_called()
        self.restart.assert_not_called()

    def test_permission_error_is_actionable_and_does_not_restart(self):
        self.write.side_effect = PermissionError("access denied")
        with self.assertRaisesRegex(HotspotError, "管理员权限"):
            hotspot._prepare_driver_band(USB_ID, "5")
        self.restart.assert_not_called()

    def test_restart_failure_restores_previous_driver_value(self):
        self.restart.side_effect = [HotspotError("重启失败"), None]
        with self.assertRaisesRegex(HotspotError, "已尝试恢复原驱动模式"):
            hotspot._prepare_driver_band(USB_ID, "5")
        self.assertEqual(self.write.call_args_list, [((self.entry, 2),), ((self.entry, 1),)])
        self.assertEqual(self.restart.call_count, 2)

    def test_restart_failure_with_matching_value_does_not_rewrite_or_retry(self):
        self.find.return_value = hotspot._ChannelModeEntry("0015", 2, 1)
        self.restart.side_effect = HotspotError("重启失败")
        with self.assertRaisesRegex(HotspotError, "已是所需值，但重新加载所选 Wi-Fi 网卡失败"):
            hotspot._prepare_driver_band(USB_ID, "5")
        self.write.assert_not_called()
        self.restart.assert_called_once_with(USB_ID)


class WifiBandTests(unittest.TestCase):
    class Clock:
        def __init__(self):
            self.now = 0.0

        def monotonic(self):
            return self.now

        def time_ns(self):
            return int((1700000000.0 + self.now) * 1_000_000_000)

        def sleep(self, seconds):
            self.now += seconds

    class FakeWlanApi:
        """假 WLAN 服务：缓存里新旧 BSS 并存，到 *ready_at* 才出现新信标。"""

        def __init__(self, module, clock, entries):
            self.module = module
            self.clock = clock
            self.entries = entries  # (中心频率 kHz, RSSI, 收到条目的模拟时刻)
            self.scan_count = 0
            self.query_count = 0
            self._buffers = []

        @staticmethod
        def _filetime(seconds):
            return int((1700000000.0 + seconds) * 10_000_000) + 116444736000000000

        def _make_list(self, items):
            module = self.module
            size = ctypes.sizeof(module._WLAN_BSS_LIST) + max(0, len(items) - 1) * ctypes.sizeof(module._WLAN_BSS_ENTRY)
            buffer = (ctypes.c_byte * size)()
            pointer = ctypes.cast(buffer, ctypes.POINTER(module._WLAN_BSS_LIST))
            pointer.contents.dwTotalSize = size
            pointer.contents.dwNumberOfItems = len(items)
            base = ctypes.addressof(pointer.contents.wlanBssEntries)
            for index, (frequency_khz, rssi, ready_at) in enumerate(items):
                entry = module._WLAN_BSS_ENTRY()
                entry.dot11Ssid = module._ssid_struct("KID")
                entry.dot11Bssid[:] = bytes.fromhex("200db04523c3")
                entry.lRssi = rssi
                entry.ullHostTimestamp = self._filetime(ready_at)
                entry.ulChCenterFrequency = frequency_khz
                ctypes.memmove(base + index * ctypes.sizeof(entry), ctypes.byref(entry), ctypes.sizeof(entry))
            self._buffers.append(buffer)
            return pointer

        def WlanOpenHandle(self, *_args):
            return 0

        def WlanCloseHandle(self, *_args):
            return 0

        def WlanScan(self, *_args):
            self.scan_count += 1
            return 0

        def WlanGetNetworkBssList(self, _handle, _interface, _ssid, _type, _secure, _reserved, out_pointer):
            self.query_count += 1
            available = [item for item in self.entries if item[2] <= self.clock.now + 1e-9]
            if not available:
                ctypes.cast(out_pointer, ctypes.POINTER(ctypes.c_void_p))[0] = 0
                return 232  # ERROR_NO_MORE_ITEMS
            ctypes.cast(out_pointer, ctypes.POINTER(ctypes.c_void_p))[0] = ctypes.cast(
                self._make_list(available), ctypes.c_void_p
            )
            return 0

        def WlanFreeMemory(self, _pointer):
            pass

    def test_center_frequency_maps_to_band(self):
        from core import wifi_band

        self.assertEqual(wifi_band.band_from_frequency(2462.0), "2.4")
        self.assertEqual(wifi_band.band_from_frequency(5180.0), "5")
        self.assertEqual(wifi_band.band_from_frequency(5955.0), "6")
        self.assertIsNone(wifi_band.band_from_frequency(0.0))
        self.assertEqual(wifi_band._WLAN_BSS_ENTRY.ulChCenterFrequency.offset, 92)

    def test_guid_and_utf8_ssid_use_native_layout(self):
        from core import wifi_band

        guid = wifi_band._guid(INTEL_ID)
        self.assertEqual(guid.Data1, 0x9CF46101)
        self.assertEqual(wifi_band.ctypes.sizeof(wifi_band._GUID), 16)
        ssid = wifi_band._ssid_struct("热点")
        self.assertEqual(ssid.uSSIDLength, 6)
        self.assertIsNone(wifi_band._ssid_struct("x" * 33))

    def _observe(self, entries, timeout):
        from core import wifi_band

        clock = self.Clock()
        api = self.FakeWlanApi(wifi_band, clock, entries)
        with patch.object(wifi_band, "time", clock), patch.object(wifi_band, "_api", return_value=api):
            result = wifi_band.observe_ssid(INTEL_ID, "KID", timeout=timeout, poll_interval=0.5, rescan_interval=1.0)
        return result, api, clock

    def test_stale_stronger_24ghz_cache_is_not_reported_as_current_band(self):
        # 真机回归：上一轮 2.4 GHz 的相同 SSID 条目仍在更强的缓存里；本次热点
        # 实际已是 5 GHz，但要到 t=5 才有新扫描条目。旧实现会立即误报 2.4 GHz。
        entries = [(2462000, -8, -30.0), (5180000, -35, 5.0)]
        result, api, clock = self._observe(entries, timeout=6.5)
        self.assertIsNotNone(result)
        self.assertEqual(result.band, "5")
        self.assertEqual(result.frequency_mhz, 5180.0)
        self.assertEqual(result.rssi, -35)
        self.assertEqual(result.bssid, "20:0d:b0:45:23:c3")
        self.assertEqual(result.host_timestamp, self.FakeWlanApi._filetime(5.0))
        self.assertGreaterEqual(clock.now, 5.0)
        self.assertGreaterEqual(api.scan_count, 5)
        self.assertLessEqual(clock.now, 6.5)

    def test_cached_beacon_only_is_never_accepted_as_fresh_observation(self):
        entries = [(2462000, -8, -30.0)]
        result, api, clock = self._observe(entries, timeout=2.0)
        self.assertIsNone(result)
        self.assertGreaterEqual(api.scan_count, 2)
        self.assertAlmostEqual(clock.now, 2.0, places=3)

    def test_beacon_received_during_this_observation_is_accepted(self):
        entries = [(2462000, -45, 0.25)]
        result, api, _clock = self._observe(entries, timeout=2.0)
        self.assertIsNotNone(result)
        self.assertEqual(result.band, "2.4")
        self.assertGreaterEqual(api.query_count, 1)


class DnsProbeTests(unittest.TestCase):
    """验证 DNS 健康检查会等待短暂不可用的代理，而不是立即误判为故障。"""

    class Clock:
        def __init__(self):
            self.now = 0.0

        def monotonic(self):
            return self.now

        def monotonic_ns(self):
            return int(self.now * 1_000_000_000)

        def sleep(self, seconds):
            self.now += seconds

    class Socket:
        def __init__(self, outcomes, clock):
            self.outcomes = list(outcomes)
            self.clock = clock
            self.timeout = None
            self.queries = 0

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def settimeout(self, timeout):
            self.timeout = timeout

        def sendto(self, query, address):
            self.query = query
            self.address = address
            self.queries += 1

        def recvfrom(self, _size):
            outcome = self.outcomes.pop(0)
            if outcome == "timeout":
                self.clock.now += self.timeout
                raise OSError("timed out")
            transaction_id = struct.unpack("!H", self.query[:2])[0]
            if outcome == "wrong_id":
                transaction_id = (transaction_id + 1) & 0xFFFF
                flags, answers = 0x8180, 1
            elif outcome == "server_error":
                flags, answers = 0x8183, 0
            else:
                flags, answers = 0x8180, 1
            header = struct.pack("!HHHHHH", transaction_id, flags, 1, answers, 0, 0)
            return header, ("192.168.137.1", 53)

    def _probe(self, outcomes):
        clock = self.Clock()
        sock = self.Socket(outcomes, clock)
        with patch.object(hotspot, "time", clock), patch.object(hotspot.socket, "socket", return_value=sock):
            result = hotspot._probe_ics_dns()
        return result, sock, clock

    def test_waits_for_slow_ics_dns_instead_of_false_alarm(self):
        result, sock, clock = self._probe(["timeout", "timeout", "ok"])
        self.assertTrue(result)
        self.assertEqual(sock.queries, 3)
        self.assertEqual(sock.address, ("192.168.137.1", 53))
        self.assertGreater(clock.now, 1.0)
        self.assertLessEqual(clock.now, hotspot._DNS_PROBE_WINDOW)

    def test_ignores_bad_transaction_or_rcode_then_accepts_valid_answer(self):
        result, sock, _clock = self._probe(["wrong_id", "server_error", "ok"])
        self.assertTrue(result)
        self.assertEqual(sock.queries, 3)

    def test_gives_up_at_bounded_window_and_never_waits_forever(self):
        result, sock, clock = self._probe(["timeout"] * 200)
        self.assertFalse(result)
        self.assertGreater(sock.queries, 1)
        self.assertAlmostEqual(clock.now, hotspot._DNS_PROBE_WINDOW, places=1)



class HotspotActivityTests(unittest.TestCase):
    """升级前只读状态探测：只有明确 OFF 才允许接管旧版。"""

    def setUp(self):
        FakeTetheringManager.reset()
        self.adapters = [wifi_adapter(USB_ID), wifi_adapter(INTEL_ID)]
        profile = SimpleNamespace(network_adapter=self.adapters[1].network_adapter)
        self.runtime = SimpleNamespace(
            AsyncStatus=AsyncStatus,
            WiFiAdapter=SimpleNamespace(
                find_all_adapters_async=lambda: FakeOperation(self.adapters)
            ),
            NetworkInformation=SimpleNamespace(get_internet_connection_profile=lambda: profile),
            NetworkOperatorTetheringManager=FakeTetheringManager,
            TetheringOperationalState=TetheringOperationalState,
        )
        patcher = patch.object(hotspot, "_runtime", self.runtime)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_returns_false_when_all_managers_are_explicitly_off(self):
        self.assertIs(hotspot.hotspot_is_active(), False)
        self.assertEqual(len(FakeTetheringManager.instances), 2)

    def test_returns_true_if_any_wifi_manager_is_on(self):
        active = SimpleNamespace(tethering_operational_state=TetheringOperationalState.ON)
        with patch.object(FakeTetheringManager, "create_from_connection_profile", side_effect=[FakeTetheringManager(None, None), active]):
            self.assertIs(hotspot.hotspot_is_active(), True)

    def test_unknown_or_missing_profile_is_never_reported_as_off(self):
        self.runtime.NetworkInformation.get_internet_connection_profile = lambda: None
        self.assertIsNone(hotspot.hotspot_is_active())
        self.runtime.NetworkInformation.get_internet_connection_profile = lambda: (_ for _ in ()).throw(RuntimeError("no access"))
        self.assertIsNone(hotspot.hotspot_is_active())

    def test_enumeration_error_is_unknown_so_old_instance_is_not_killed(self):
        with patch.object(hotspot, "_enumerate_wifi_adapters", side_effect=RuntimeError("no access")):
            self.assertIsNone(hotspot.hotspot_is_active())

    def test_empty_enumeration_is_unknown_not_off(self):
        self.runtime.WiFiAdapter.find_all_adapters_async = lambda: FakeOperation([])
        self.assertIsNone(hotspot.hotspot_is_active())

    def test_any_unreadable_manager_makes_state_unknown(self):
        off = FakeTetheringManager(None, None)
        with patch.object(FakeTetheringManager, "create_from_connection_profile", side_effect=[off, None]):
            self.assertIsNone(hotspot.hotspot_is_active())
        with patch.object(FakeTetheringManager, "create_from_connection_profile", return_value=None):
            self.assertIsNone(hotspot.hotspot_is_active())

if __name__ == "__main__":
    unittest.main()
