"""core.hotspot 的离线状态机测试：用假 WinRT 运行时替代真实网卡。"""

import ctypes
import unittest
import struct
import uuid
from enum import IntEnum
from types import SimpleNamespace
from unittest.mock import patch

from core import hotspot
from core.hotspot import DriverBandPolicy, HotspotError, HotspotManager


USB_ID = "5d11f36c-dddc-4d8f-af37-3f3c8a1e35f4"
INTEL_ID = "9cf46101-75ba-4520-913d-0b935f2b9408"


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

    @classmethod
    def reset(cls):
        cls.created = []
        cls.instances = []
        cls.capability = TetheringCapability.ENABLED
        cls.next_start_status = TetheringOperationStatus.SUCCESS
        cls.next_stop_status = TetheringOperationStatus.SUCCESS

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
        if self.next_start_status in (TetheringOperationStatus.SUCCESS, TetheringOperationStatus.ALREADY_ON):
            self.tethering_operational_state = TetheringOperationalState.ON
            return FakeOperation(FakeResult(self.next_start_status))
        return FakeOperation(FakeResult(self.next_start_status, "模拟网卡拒绝"))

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
            USB_ID: {"name": "WLAN 2", "description": "802.11ac Wireless LAN Card", "status": "Disconnected"},
            INTEL_ID: {"name": "WLAN", "description": "Intel(R) Wi-Fi 6 AX200 160MHz", "status": "Up"},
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
        invalid = [
            ("", "12345678"),
            ("   ", "12345678"),
            ("x" * 33, "12345678"),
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

    def test_auto_and_2_4_bands_map_to_their_enum_members(self):
        for value, expected in (
            ("auto", TetheringWiFiBand.AUTO),
            ("2.4", TetheringWiFiBand.TWO_POINT_FOUR_GIGAHERTZ),
        ):
            with self.subTest(value=value):
                FakeTetheringManager.reset()
                self.verify_band.return_value = "5" if value == "auto" else value
                manager = HotspotManager()
                manager.create_hotspot("LiteWifi-Test", "TestPass123", USB_ID, value)
                self.assertEqual(FakeTetheringManager.instances[0].access_point.band, expected)
                self.assertEqual(manager.band, value)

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

    def test_auto_band_may_finish_without_observing_a_beacon(self):
        self.verify_band.return_value = None
        manager = HotspotManager()
        manager.create_hotspot("LiteWifi-Test", "TestPass123", USB_ID, "auto")
        self.assertTrue(manager.is_running)
        self.assertIsNone(manager.actual_band)

    def test_auto_band_accepts_whatever_scanner_observed(self):
        self.verify_band.return_value = "5"
        manager = HotspotManager()
        manager.create_hotspot("LiteWifi-Test", "TestPass123", USB_ID, "auto")
        self.assertTrue(manager.is_running)
        self.assertEqual(manager.band, "auto")
        self.assertEqual(manager.actual_band, "5")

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

    def test_24ghz_and_auto_return_driver_to_dual_mode(self):
        for key in ("2.4", "auto"):
            with self.subTest(key=key):
                entry = hotspot._ChannelModeEntry("0015", 2, 1)
                self.find.return_value = entry
                self.write.reset_mock()
                self.restart.reset_mock()
                policy = hotspot._prepare_driver_band(USB_ID, key)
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

    def test_auto_with_dual_mode_already_enabled_needs_no_write_or_restart(self):
        self.find.return_value = hotspot._ChannelModeEntry("0015", 1, 1)
        policy = hotspot._prepare_driver_band(USB_ID, "auto")
        self.assertEqual(policy, DriverBandPolicy(True, False, 1, 1))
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

if __name__ == "__main__":
    unittest.main()
