"""core.hotspot 的离线状态机测试：用假 WinRT 运行时替代真实网卡。"""

import ctypes
import json
import os
import unittest
import struct
import subprocess
import tempfile
import threading
import uuid
from enum import IntEnum
from types import SimpleNamespace
from contextlib import ExitStack
from unittest.mock import call, patch

from core import hosted_network, hotspot, netprobe, recovery
from core.hotspot import (
    DriverBandPolicy,
    HighImpactAction,
    HighImpactRecoveryAuthorization,
    HotspotError,
    HotspotLifecycleState,
    HotspotManager,
    ObservedBandMismatch,
    VerificationState,
)
from core.netprobe import AdapterInventory, Ipv4InterfaceAddress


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

def healthy_inventory(adapters):
    """Wrap a fixture snapshot with schema-2 PnP health for every adapter."""
    inventory = AdapterInventory(adapters)
    inventory.health = {
        guid: {"pnp_present": True, "pnp_problem": 0} for guid in adapters
    }
    return inventory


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
    # 测试夹具通过该钩子同步 WFD 接口状态；生产代码不依赖此替身字段。
    status_hook = None

    @classmethod
    def reset(cls):
        cls.created = []
        cls.instances = []
        cls.capability = TetheringCapability.ENABLED
        cls.next_start_status = TetheringOperationStatus.SUCCESS
        cls.next_stop_status = TetheringOperationStatus.SUCCESS
        cls.start_statuses = []
        cls.status_hook = None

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
            if type(self).status_hook is not None:
                type(self).status_hook(self.adapter, True)
            return FakeOperation(FakeResult(status))
        return FakeOperation(FakeResult(status, "模拟网卡拒绝"))

    def stop_tethering_async(self):
        self.operations.append(("stop",))
        if self.next_stop_status == TetheringOperationStatus.SUCCESS:
            self.tethering_operational_state = TetheringOperationalState.OFF
            if type(self).status_hook is not None:
                type(self).status_hook(self.adapter, False)
        return FakeOperation(FakeResult(self.next_stop_status))

    def get_tethering_clients(self):
        return self.clients


def wifi_adapter(guid):
    return SimpleNamespace(network_adapter=SimpleNamespace(network_adapter_id=uuid.UUID(guid)))


class HotspotManagerTests(unittest.TestCase):
    def setUp(self):
        # 恢复记录测试全部写入临时目录，绝不触碰当前用户的真实恢复记录。
        self.recovery_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.recovery_dir.cleanup)
        self.recovery_path = os.path.join(self.recovery_dir.name, "recovery", "records.json")
        recovery_path_patcher = patch.object(hotspot, "_recovery_records_path", return_value=self.recovery_path)
        recovery_path_patcher.start()
        self.addCleanup(recovery_path_patcher.stop)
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
                # 热点启动成功后的正常状态：所选 USB 的 WFD 为 Up；错绑测试显式恢复 Down。
                "status": "Disconnected", "mac_address": "4A-68-4A-FF-9C-18",
                "pnp_device_id": r"{5d624f94-8850-40c3-a3fa-a4fd2080baf3}\vwifimp_wfd\7&intel&0&1",
                "parent_device_id": INTEL_PNP_ID,
            },
        }
        self.wrong_binding_on_start = False

        def sync_wfd(adapter, active):
            adapter_guid = str(getattr(adapter, "network_adapter_id", "")).lower()
            target = {USB_ID: WFD4_ID, INTEL_ID: INTEL_WFD_ID}.get(adapter_guid)
            if target is None:
                return
            if active:
                if adapter_guid == USB_ID and self.wrong_binding_on_start:
                    # 模拟 Windows 把 WinRT 请求错绑到上行 Intel 的 WFD 接口。
                    self.friendly[INTEL_WFD_ID]["status"] = "Up"
                    self.friendly[WFD4_ID]["status"] = "Disconnected"
                    return
                # 测试显式布置另一张 WFD 活动（错绑/外部）时不覆盖现场。
                others_active = any(
                    guid != target and self.friendly[guid]["status"] == "Up"
                    for guid in (WFD4_ID, INTEL_WFD_ID)
                )
                if not others_active:
                    self.friendly[target]["status"] = "Up"
            else:
                self.friendly[target]["status"] = "Disconnected"

        FakeTetheringManager.status_hook = sync_wfd
        self.probe_patcher = patch.object(hotspot, "_probe_ics_dns", return_value=True)
        self.restart_ics_patcher = patch.object(hotspot, "_restart_ics_service")
        self.probe = self.probe_patcher.start()
        self.restart_ics = self.restart_ics_patcher.start()
        self.addCleanup(self.probe_patcher.stop)
        self.addCleanup(self.restart_ics_patcher.stop)
        # 网卡驱动注册表/重启与真实无线扫描独立测试；状态机测试显式替换这些边界。
        self.real_prepare_driver_band = hotspot._prepare_driver_band
        self.prepare_driver_patcher = patch.object(
            hotspot, "_prepare_driver_band", return_value=DriverBandPolicy()
        )
        # 独立扫描在单测中由可控边界返回；固定频段默认得到与请求一致的实测结果。
        self.verify_band_patcher = patch.object(hotspot, "_verify_actual_band", return_value="5")
        # 共享状态由只读观察端口返回；读回逻辑本身在 HostedNetworkTests 单测。
        self.observe_sharing_patcher = patch.object(
            hotspot, "_observe_hotspot_sharing", return_value=VerificationState.CONFIRMED
        )
        self.wait_adapter_patcher = patch.object(hotspot, "_wait_for_wifi_adapter")
        self.prepare_driver = self.prepare_driver_patcher.start()
        self.verify_band = self.verify_band_patcher.start()
        self.observe_sharing = self.observe_sharing_patcher.start()
        self.wait_adapter = self.wait_adapter_patcher.start()
        for patcher in (self.prepare_driver_patcher, self.verify_band_patcher, self.observe_sharing_patcher, self.wait_adapter_patcher):
            self.addCleanup(patcher.stop)
        for patcher in (
            patch.object(hotspot, "_runtime", self.runtime),
            patch.object(hotspot, "_query_net_adapters", return_value=self.friendly),
            # 状态机测试不等待真实轮询；等待窗口由 HotspotBindingTests 用假时钟单独验证。
            patch.object(hotspot, "_HOTSPOT_BINDING_WAIT_TIMEOUT", 0.0),
            patch.object(hotspot, "_SHARE_CONFIRM_TIMEOUT", 0.0),
            patch.object(hotspot, "_SHARE_CONFIRM_POLL_INTERVAL", 0.0),
            patch.object(hotspot, "_STOP_CONFIRM_SETTLE_TIMEOUT", 0.0),
            patch.object(hotspot, "_STOP_CONFIRM_INTERVAL", 0.0),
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
        self.probe.assert_not_called()
        self.restart_ics.assert_not_called()

    def test_first_start_does_not_reset_ics_before_a_dns_failure(self):
        self.friendly[WFD4_ID]["status"] = "Disconnected"
        self.verify_band.return_value = "5"
        manager = HotspotManager()
        with patch.object(hotspot, "_ics_service_is_running", return_value=True) as service:
            manager.create_hotspot("LiteWifi-Test", "TestPass123", USB_ID, "5")

        # 首次启动不为尚未发生的 DNS 故障固定等待 5 秒，也不触碰共享服务。
        service.assert_not_called()
        self.restart_ics.assert_not_called()
        self.probe.assert_not_called()
        self.assertEqual(len(FakeTetheringManager.created), 1)
        self.assertFalse(manager.ics_preflight_repaired)
        self.assertFalse(manager._ics_repair_pending)
        self.assertTrue(manager.is_running)

    def test_failed_background_dns_probe_resets_only_with_explicit_authorization(self):
        self.friendly[WFD4_ID]["status"] = "Disconnected"
        self.verify_band.return_value = "5"
        manager = HotspotManager()
        manager.create_hotspot("LiteWifi-Test", "TestPass123", USB_ID, "5")
        self.restart_ics.assert_not_called()
        manager.stop_hotspot()

        self.probe.return_value = False
        self.assertFalse(manager.probe_gateway_dns())
        self.assertTrue(manager._ics_repair_pending)
        self.assertFalse(manager._ics_preflight_done)
        self.assertFalse(manager.is_running)

        # 仅有失败探测还不够：普通启动绝不自动重置 SharedAccess。
        manager.create_hotspot("LiteWifi-Test", "TestPass123", USB_ID, "5")
        self.restart_ics.assert_not_called()
        self.assertTrue(manager._ics_repair_pending)
        self.assertFalse(manager.ics_preflight_repaired)
        self.assertEqual(len(FakeTetheringManager.created), 2)
        self.assertTrue(manager.is_running)
        manager.stop_hotspot()

        # 用户单独给出一次性授权后，才在下一次主动启动前重置一次，且先于创建管理器。
        reset_seen = []
        def reset_ics():
            reset_seen.append(len(FakeTetheringManager.created))
        self.restart_ics.side_effect = reset_ics
        authorization = HighImpactRecoveryAuthorization(HighImpactAction.RESET_SHARED_ACCESS)
        manager.create_hotspot(
            "LiteWifi-Test", "TestPass123", USB_ID, "5", recovery_authorization=authorization
        )

        self.assertEqual(reset_seen, [2])
        self.assertTrue(authorization.consumed)
        self.restart_ics.assert_called_once_with()
        self.assertTrue(manager.ics_preflight_repaired)
        self.assertFalse(manager._ics_repair_pending)
        self.assertTrue(manager._ics_preflight_done)
        self.assertEqual(self.probe.call_count, 1)  # 仅显式后台探测；启动本身不探测。
        self.assertEqual(len(FakeTetheringManager.created), 3)
        self.assertTrue(manager.is_running)

    def test_cancelled_or_successful_probe_does_not_schedule_repair(self):
        manager = HotspotManager()
        cancelled = threading.Event()
        cancelled.set()
        self.probe.return_value = False
        self.assertFalse(manager.probe_gateway_dns(cancelled))
        self.assertFalse(manager._ics_repair_pending)
        self.assertFalse(manager._ics_preflight_done)

        self.probe.return_value = True
        self.assertTrue(manager.probe_gateway_dns())
        self.assertFalse(manager._ics_repair_pending)
        manager._ics_repair_pending = True
        self.assertTrue(manager.probe_gateway_dns())
        self.assertFalse(manager._ics_repair_pending)

    def test_scheduled_repair_never_touches_ics_while_another_hotspot_interface_is_active(self):
        self.verify_band.return_value = "5"
        manager = HotspotManager()
        manager._ics_repair_pending = True
        with patch.object(hotspot, "_ics_service_is_running", return_value=True) as service:
            manager.create_hotspot("LiteWifi-Test", "TestPass123", USB_ID, "5")

        # 默认夹具中 WFD4 已 Up：不能把一个正在工作的共享服务当成残留进程重置。
        service.assert_not_called()
        self.restart_ics.assert_not_called()
        self.assertFalse(manager.ics_preflight_repaired)
        self.assertFalse(manager._ics_preflight_done)
        self.assertTrue(manager._ics_repair_pending)
        self.assertTrue(manager.is_running)

    def test_existing_hosted_hotspot_conflicts_before_any_ics_repair(self):
        self.friendly[WFD4_ID]["status"] = "Disconnected"
        self.friendly["0a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"] = {
            "name": "本地连接* 16", "description": "Microsoft Hosted Network Virtual Adapter",
            "status": "Up", "mac_address": "20-0D-B0-45-23-C4",
            "pnp_device_id": r"{5d624f94-8850-40c3-a3fa-a4fd2080baf3}\vwifimp_sap\7&usb&0&1",
            "parent_device_id": USB_PNP_ID,
        }
        manager = HotspotManager()
        manager._ics_repair_pending = True
        authorization = HighImpactRecoveryAuthorization(HighImpactAction.RESET_SHARED_ACCESS)
        with self.assertRaisesRegex(hotspot.ExternalHotspotConflict, "已有热点"):
            manager.create_hotspot(
                "LiteWifi-Test", "TestPass123", USB_ID, "2.4", recovery_authorization=authorization
            )

        self.restart_ics.assert_not_called()
        self.assertFalse(authorization.consumed)
        self.assertEqual(FakeTetheringManager.created, [])
        self.assertFalse(manager.ics_preflight_repaired)
        self.assertFalse(manager._ics_preflight_done)
        self.assertTrue(manager._ics_repair_pending)

    def test_authorized_ics_reset_requires_snapshot_failed_probe_and_fresh_token(self):
        manager = HotspotManager()
        manager._ics_repair_pending = True
        trace = SimpleNamespace(note=lambda *args: None, lap=lambda *args: None)
        token = HighImpactRecoveryAuthorization(HighImpactAction.RESET_SHARED_ACCESS)

        # 快照为空时不能确认没有活动热点，授权不消耗、服务不触碰。
        manager._reset_shared_access_with_authorization({}, token, trace)
        self.restart_ics.assert_not_called()
        self.assertFalse(token.consumed)
        self.assertFalse(manager._ics_preflight_done)
        self.assertTrue(manager._ics_repair_pending)

        # 动作不匹配的授权不执行、不消耗。
        wrong = HighImpactRecoveryAuthorization(HighImpactAction.RESTART_WLAN_SERVICE)
        manager._reset_shared_access_with_authorization(dict(self.friendly), wrong, trace)
        self.restart_ics.assert_not_called()
        self.assertFalse(wrong.consumed)

        # 没有失败探测待处理时，即便有有效授权也不重置。
        manager._ics_repair_pending = False
        manager._reset_shared_access_with_authorization(dict(self.friendly), token, trace)
        self.restart_ics.assert_not_called()
        self.assertFalse(token.consumed)

        # 满足全部前提时只重置一次；已消耗授权不可跨新故障复用。
        manager._ics_repair_pending = True
        manager._reset_shared_access_with_authorization(dict(self.friendly), token, trace)
        self.assertEqual(self.restart_ics.call_count, 1)
        self.assertTrue(token.consumed)
        self.assertTrue(manager.ics_preflight_repaired)
        self.assertFalse(manager._ics_repair_pending)
        self.assertTrue(manager._ics_preflight_done)

        manager._ics_repair_pending = True
        manager._ics_preflight_done = False
        with self.assertRaisesRegex(hotspot.HighImpactRecoveryRequired, "已经使用过"):
            manager._reset_shared_access_with_authorization(dict(self.friendly), token, trace)
        self.assertEqual(self.restart_ics.call_count, 1)

    def test_scheduled_repair_does_not_run_for_legacy_hosted_network_path(self):
        manager = HotspotManager()
        manager._ics_repair_pending = True
        with patch.object(hotspot, "_is_legacy_only_adapter", return_value=True), \
                patch.object(HotspotManager, "_create_legacy_hotspot") as legacy, \
                patch.object(hotspot, "_ics_service_is_running", return_value=True) as service:
            manager.create_hotspot("LiteWifi-Test", "TestPass123", USB_ID, "2.4")
        legacy.assert_called_once()
        service.assert_not_called()
        self.restart_ics.assert_not_called()
        self.assertFalse(manager.ics_preflight_repaired)
        self.assertTrue(manager._ics_repair_pending)

    def test_authorized_ics_reset_failure_is_reported_and_needs_fresh_probe_and_token(self):
        self.friendly[WFD4_ID]["status"] = "Disconnected"
        self.restart_ics.side_effect = HotspotError("预检失败")
        self.verify_band.return_value = "5"
        manager = HotspotManager()
        manager._ics_repair_pending = True
        first = HighImpactRecoveryAuthorization(HighImpactAction.RESET_SHARED_ACCESS)
        with self.assertRaisesRegex(HotspotError, "已获授权重置.*预检失败.*热点未启动"):
            manager.create_hotspot(
                "LiteWifi-Test", "TestPass123", USB_ID, "5", recovery_authorization=first
            )

        self.restart_ics.assert_called_once_with()
        self.assertTrue(first.consumed)
        self.probe.assert_not_called()
        self.assertEqual(FakeTetheringManager.created, [])
        self.assertFalse(manager.ics_preflight_repaired)
        self.assertTrue(manager._ics_repair_pending)
        self.assertTrue(manager._ics_preflight_done)
        self.assertFalse(manager.is_running)

        # 同一轮失败后的下一次启动不重复重置，也不能把失败伪装成成功。
        manager.create_hotspot("LiteWifi-Test", "TestPass123", USB_ID, "5", recovery_authorization=first)
        self.assertEqual(self.restart_ics.call_count, 1)
        self.assertTrue(manager.is_running)
        manager.stop_hotspot()

        # 新授权在尚未出现新的失败探测前同样不执行、不消耗。
        second = HighImpactRecoveryAuthorization(HighImpactAction.RESET_SHARED_ACCESS)
        manager.create_hotspot("LiteWifi-Test", "TestPass123", USB_ID, "5", recovery_authorization=second)
        self.assertEqual(self.restart_ics.call_count, 1)
        self.assertFalse(second.consumed)
        manager.stop_hotspot()

        # 只有后台探测再次失败后，新授权才允许再重置一次。
        self.probe.return_value = False
        self.assertFalse(manager.probe_gateway_dns())
        self.assertFalse(manager._ics_preflight_done)
        self.restart_ics.side_effect = None
        manager.create_hotspot("LiteWifi-Test", "TestPass123", USB_ID, "5", recovery_authorization=second)
        self.assertEqual(self.restart_ics.call_count, 2)
        self.assertTrue(second.consumed)
        self.assertTrue(manager.ics_preflight_repaired)
        self.assertFalse(manager._ics_repair_pending)
        self.assertTrue(manager.is_running)

    def test_successful_start_writes_privacy_safe_stage_timing(self):
        self.friendly[WFD4_ID]["status"] = "Disconnected"
        self.verify_band.return_value = "5"
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "logs", "startup.jsonl")
            manager = HotspotManager(trace_path=path)
            with patch.object(hotspot, "_ics_service_is_running", return_value=True):
                manager.create_hotspot("Trace-Secret-SSID", "TraceSecretPass987", USB_ID, "auto")
            with open(path, encoding="utf-8") as stream:
                lines = stream.readlines()

        self.assertEqual(len(lines), 1)
        record = json.loads(lines[0])
        self.assertEqual(record["outcome"], "success")
        self.assertEqual(record["version"], hotspot.APP_VERSION)
        self.assertGreaterEqual(record["total_ms"], 0)
        self.assertEqual(
            [entry["stage"] for entry in record["stages"]],
            [
                "preflight_checks", "5:prepare_band", "5:create_manager",
                "5:configure_and_start", "5:verify_binding", "5:verify_actual_band",
                "5:verify_sharing",
            ],
        )
        self.assertTrue(all(isinstance(entry["ms"], (int, float)) and entry["ms"] >= 0 for entry in record["stages"]))
        self.assertEqual(record["band_requested"], "auto")
        self.assertEqual(record["effective_band"], "5")
        self.assertNotIn("ics_preflight_reset", record)
        self.assertFalse(manager.ics_preflight_repaired)
        self.assertEqual(record["band_reload_retries"], 0)
        self.assertEqual(record["dns_probe"], "background")
        self.assertEqual(record["band_verification"], "confirmed")
        self.assertFalse(record["driver_mode_changed"])
        self.assertFalse(record["fallback"])
        for secret in ("Trace-Secret-SSID", "TraceSecretPass987", USB_ID):
            self.assertNotIn(secret, lines[0])

    def test_trace_marks_unverified_scan_without_treating_it_as_failure(self):
        self.verify_band.return_value = None
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "startup.jsonl")
            manager = HotspotManager(trace_path=path)
            manager.create_hotspot("Trace-Secret-SSID", "TraceSecretPass987", USB_ID, "auto")
            with open(path, encoding="utf-8") as stream:
                raw = stream.read()
        record = json.loads(raw)
        self.assertEqual(record["outcome"], "success")
        self.assertEqual(record["band_verification"], "unverified")
        self.assertEqual(record["binding_verification"], "confirmed")
        self.assertEqual(record["sharing_verification"], "confirmed")
        self.assertFalse(record["fallback"])
        self.assertEqual(record["effective_band"], "5")
        self.assertEqual(manager.effective_band, "5")
        self.assertIsNone(manager.actual_band)
        self.assertIs(manager.binding_state, VerificationState.CONFIRMED)
        self.assertIs(manager.sharing_state, VerificationState.CONFIRMED)
        self.assertIs(manager.band_state, VerificationState.UNCONFIRMED)
        self.assertEqual(self.verify_band.call_count, 1)
        self.assertEqual(self.prepare_driver.call_args_list, [call(USB_ID, "5")])
        self.assertTrue(manager.is_running)
        for secret in ("Trace-Secret-SSID", "TraceSecretPass987", USB_ID):
            self.assertNotIn(secret, raw)

    def test_failed_start_trace_records_stage_and_type_without_error_text(self):
        # 固定 5 GHz 但独立扫描发现实际是 2.4 GHz，触发失败与清理。
        self.verify_band.return_value = "2.4"
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "startup.jsonl")
            manager = HotspotManager(trace_path=path)
            with self.assertRaises(HotspotError):
                manager.create_hotspot("Trace-Secret-SSID", "TraceSecretPass987", USB_ID, "5")
            with open(path, encoding="utf-8") as stream:
                raw = stream.read()

        record = json.loads(raw)
        self.assertEqual(record["outcome"], "failed")
        self.assertEqual(record["error_type"], "ObservedBandMismatch")
        stages = [entry["stage"] for entry in record["stages"]]
        self.assertIn("5:verify_actual_band", stages)
        self.assertIn("5:cleanup_failed_attempt", stages)
        self.assertNotIn("5:dns_probe", stages)
        self.assertNotIn("5:restart_ics_service", stages)
        self.probe.assert_not_called()
        self.restart_ics.assert_not_called()
        for secret in ("Trace-Secret-SSID", "TraceSecretPass987", "Trace-Secret-Error-123", USB_ID):
            self.assertNotIn(secret, raw)

    def test_unwritable_trace_destination_never_blocks_startup(self):
        self.verify_band.return_value = "5"
        with tempfile.TemporaryDirectory() as tmp:
            manager = HotspotManager(trace_path=tmp)  # 路径实际是目录，追加必然失败。
            manager.create_hotspot("LiteWifi-Test", "TestPass123", USB_ID, "5")
        self.assertTrue(manager.is_running)

    def test_selected_band_is_configured_without_waiting_for_dns(self):
        self.verify_band.return_value = "5"
        manager = HotspotManager()
        manager.create_hotspot("LiteWifi-Test", "TestPass123", USB_ID, "5")

        tethering = FakeTetheringManager.instances[0]
        self.assertEqual(tethering.access_point.band, TetheringWiFiBand.FIVE_GIGAHERTZ)
        self.assertEqual(tethering.access_point.ssid, "LiteWifi-Test")
        self.assertEqual(manager.band, "5")
        self.assertTrue(manager.is_running)
        self.assertFalse(hasattr(manager, "dns_repaired"))
        self.probe.assert_not_called()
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

    def test_gateway_dns_probe_delegates_with_cancel_event_and_is_read_only(self):
        self.verify_band.return_value = "5"
        manager = HotspotManager()
        manager.create_hotspot("LiteWifi-Test", "TestPass123", USB_ID, "5")
        self.probe.reset_mock()
        self.probe.return_value = False
        cancel_event = threading.Event()
        tethering = FakeTetheringManager.instances[0]

        self.assertFalse(manager.probe_gateway_dns(cancel_event))

        self.probe.assert_called_once_with(cancel_event)
        self.assertTrue(manager.is_running)
        self.assertIs(manager._tethering_manager, tethering)
        self.assertEqual([op[0] for op in tethering.operations], ["configure", "start"])
        self.assertEqual(tethering.tethering_operational_state, TetheringOperationalState.ON)
        self.restart_ics.assert_not_called()

    def test_failed_background_dns_probe_after_fallback_keeps_running_hotspot(self):
        self.verify_band.side_effect = ["2.4", "2.4"]
        manager = HotspotManager()
        manager.create_hotspot("LiteWifi-Test", "TestPass123", USB_ID, "auto")
        self.assertEqual(len(FakeTetheringManager.created), 2)
        self.probe.reset_mock()
        self.probe.return_value = False

        self.assertFalse(manager.probe_gateway_dns())

        self.probe.assert_called_once_with(None)
        self.assertTrue(manager.is_running)
        self.assertEqual(manager.effective_band, "2.4")
        self.assertEqual(manager.actual_band, "2.4")
        self.assertEqual(len(FakeTetheringManager.created), 2)
        second = FakeTetheringManager.instances[1]
        self.assertEqual([op[0] for op in second.operations], ["configure", "start"])
        self.assertEqual(second.tethering_operational_state, TetheringOperationalState.ON)
        self.restart_ics.assert_not_called()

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

    def test_matching_driver_mode_reuses_adapter_without_reload_wait(self):
        self.prepare_driver.return_value = DriverBandPolicy(True, False, 2, 2)
        self.verify_band.return_value = "5"
        manager = HotspotManager()
        manager.create_hotspot("LiteWifi-Test", "TestPass123", USB_ID, "5")

        self.prepare_driver.assert_called_once_with(USB_ID, "5")
        self.wait_adapter.assert_not_called()
        self.assertIs(FakeTetheringManager.created[0][1], self.usb_adapter.network_adapter)
        self.verify_band.assert_called_once_with("LiteWifi-Test", INTEL_ID)
        self.assertFalse(manager.driver_mode_changed)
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

    def test_fixed_band_without_observed_beacon_fails_and_cleans_up(self):
        self.verify_band.return_value = None
        manager = HotspotManager()
        with self.assertRaisesRegex(HotspotError, "无法确认热点实际频段"):
            manager.create_hotspot("LiteWifi-Test", "TestPass123", USB_ID, "5")

        tethering = FakeTetheringManager.instances[0]
        self.assertEqual(len(FakeTetheringManager.created), 1)
        self.assertEqual([op[0] for op in tethering.operations], ["configure", "start", "stop"])
        self.assertEqual(tethering.tethering_operational_state, TetheringOperationalState.OFF)
        self.assertFalse(manager.is_running)
        self.assertEqual(manager.lifecycle_state, hotspot.HotspotLifecycleState.STOPPED)
        self.assertIsNone(manager.effective_band)
        self.assertIsNone(manager.actual_band)
        self.assertIsNone(manager.band_state)
        self.assertIsNone(manager.binding_state)
        self.assertIsNone(manager.sharing_state)
        self.assertIsNone(manager.fallback_from)
        self.assertIsNone(manager.fallback_reason)
        self.assertEqual(self.prepare_driver.call_args_list, [call(USB_ID, "5")])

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
        self.assertEqual(self.prepare_driver.call_args_list, [call(USB_ID, "5"), call(USB_ID, "2.4")])
        self.assertIs(manager._tethering_manager, second)
        self.assertEqual(manager.effective_band, "2.4")
        self.assertEqual(manager.actual_band, "2.4")
        self.assertEqual(manager.fallback_from, "5")
        self.assertIn("请求的频段是 5 GHz，但独立扫描实测为 2.4 GHz", manager.fallback_reason)
        self.assertTrue(manager.is_running)

    def test_preferred_band_keeps_5ghz_when_beacon_cannot_be_observed(self):
        self.verify_band.return_value = None
        manager = HotspotManager()
        manager.create_hotspot("LiteWifi-Test", "TestPass123", USB_ID, "auto")

        self.assertEqual(len(FakeTetheringManager.created), 1)
        first = FakeTetheringManager.instances[0]
        self.assertEqual(first.access_point.band, TetheringWiFiBand.FIVE_GIGAHERTZ)
        self.assertEqual([op[0] for op in first.operations], ["configure", "start"])
        self.assertEqual(first.tethering_operational_state, TetheringOperationalState.ON)
        self.assertEqual(manager.effective_band, "5")
        self.assertIsNone(manager.actual_band)
        self.assertIsNone(manager.fallback_from)
        self.assertIsNone(manager.fallback_reason)
        self.assertEqual(self.prepare_driver.call_args_list, [call(USB_ID, "5")])
        self.assertEqual(self.verify_band.call_args_list, [call("LiteWifi-Test", INTEL_ID)])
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

    def test_driver_mode_changes_accumulate_across_band_fallback(self):
        self.prepare_driver.side_effect = [
            DriverBandPolicy(True, True, 1, 2),
            DriverBandPolicy(True, True, 2, 1),
        ]
        first_fresh, second_fresh = wifi_adapter(USB_ID), wifi_adapter(USB_ID)
        self.wait_adapter.side_effect = [first_fresh, second_fresh]
        self.verify_band.side_effect = ["2.4", "2.4"]
        manager = HotspotManager()
        manager.create_hotspot("LiteWifi-Test", "TestPass123", USB_ID, "auto")

        self.assertEqual(len(FakeTetheringManager.created), 2)
        self.assertEqual(
            [adapter for _profile, adapter in FakeTetheringManager.created],
            [first_fresh.network_adapter, second_fresh.network_adapter],
        )
        self.assertEqual(self.wait_adapter.call_count, 2)
        self.assertEqual(self.prepare_driver.call_args_list, [call(USB_ID, "5"), call(USB_ID, "2.4")])
        self.probe.assert_not_called()
        self.restart_ics.assert_not_called()
        self.assertIs(manager._tethering_manager, FakeTetheringManager.instances[1])
        self.assertEqual(manager.effective_band, "2.4")
        self.assertEqual(manager.actual_band, "2.4")
        self.assertEqual(manager.fallback_from, "5")
        self.assertTrue(manager.driver_mode_changed)
        self.assertTrue(manager.is_running)

    def test_5ghz_mismatch_with_matching_driver_mode_reloads_once_and_retries_same_band(self):
        # 复现 1.7.9：ChannelMode 已是 5GHz，驱动未重载；首次实测错频后只重载一次并重试同频段。
        self.prepare_driver.side_effect = [
            DriverBandPolicy(True, False, 2, 2),
            DriverBandPolicy(True, True, 2, 2),
            DriverBandPolicy(True, False, 2, 2),
        ]
        fresh = wifi_adapter(USB_ID)
        self.wait_adapter.return_value = fresh
        self.verify_band.side_effect = ["2.4", "5"]
        manager = HotspotManager()
        manager.create_hotspot("LiteWifi-Test", "TestPass123", USB_ID, "auto")

        self.assertEqual(self.prepare_driver.call_args_list, [
            call(USB_ID, "5"), call(USB_ID, "5", force_reload=True), call(USB_ID, "5"),
        ])
        self.wait_adapter.assert_called_once_with(self.runtime, USB_ID)
        self.assertEqual(self.verify_band.call_args_list, [
            call("LiteWifi-Test", INTEL_ID), call("LiteWifi-Test", INTEL_ID),
        ])
        self.assertEqual(len(FakeTetheringManager.created), 2)
        first, second = FakeTetheringManager.created
        self.assertIs(first[1], self.usb_adapter.network_adapter)
        self.assertIs(second[1], fresh.network_adapter)
        first_manager, second_manager = FakeTetheringManager.instances
        self.assertEqual([op[0] for op in first_manager.operations], ["configure", "start", "stop"])
        self.assertEqual(first_manager.tethering_operational_state, TetheringOperationalState.OFF)
        self.assertEqual([op[0] for op in second_manager.operations], ["configure", "start"])
        self.assertEqual(second_manager.tethering_operational_state, TetheringOperationalState.ON)
        self.assertIs(manager._tethering_manager, second_manager)
        self.assertEqual(manager.effective_band, "5")
        self.assertEqual(manager.actual_band, "5")
        self.assertIsNone(manager.fallback_from)
        self.assertIsNone(manager.fallback_reason)
        self.assertTrue(manager.driver_mode_changed)
        self.assertTrue(manager.is_running)
        self.probe.assert_not_called()
        self.restart_ics.assert_not_called()

    def test_5ghz_mismatch_retry_still_wrong_falls_back_to_24ghz(self):
        self.prepare_driver.side_effect = [
            DriverBandPolicy(True, False, 2, 2),
            DriverBandPolicy(True, True, 2, 2),
            DriverBandPolicy(True, False, 2, 2),
            DriverBandPolicy(True, True, 2, 1),
        ]
        fresh5, fresh24 = wifi_adapter(USB_ID), wifi_adapter(USB_ID)
        self.wait_adapter.side_effect = [fresh5, fresh24]
        self.verify_band.side_effect = ["2.4", "2.4", "2.4"]
        manager = HotspotManager()
        manager.create_hotspot("LiteWifi-Test", "TestPass123", USB_ID, "auto")

        self.assertEqual(self.prepare_driver.call_args_list, [
            call(USB_ID, "5"), call(USB_ID, "5", force_reload=True), call(USB_ID, "5"), call(USB_ID, "2.4"),
        ])
        self.assertEqual(self.wait_adapter.call_args_list, [
            call(self.runtime, USB_ID), call(self.runtime, USB_ID),
        ])
        self.assertEqual(len(FakeTetheringManager.created), 3)
        self.assertEqual(
            [adapter for _profile, adapter in FakeTetheringManager.created],
            [self.usb_adapter.network_adapter, fresh5.network_adapter, fresh24.network_adapter],
        )
        self.assertEqual(self.verify_band.call_args_list, [call("LiteWifi-Test", INTEL_ID)] * 3)
        for tethering in FakeTetheringManager.instances[:2]:
            self.assertEqual([op[0] for op in tethering.operations], ["configure", "start", "stop"])
            self.assertEqual(tethering.tethering_operational_state, TetheringOperationalState.OFF)
        last = FakeTetheringManager.instances[2]
        self.assertEqual([op[0] for op in last.operations], ["configure", "start"])
        self.assertEqual(last.tethering_operational_state, TetheringOperationalState.ON)
        self.assertEqual(manager.effective_band, "2.4")
        self.assertEqual(manager.actual_band, "2.4")
        self.assertEqual(manager.fallback_from, "5")
        self.assertIn("请求的频段是 5 GHz，但独立扫描实测为 2.4 GHz", manager.fallback_reason)
        self.assertTrue(manager.driver_mode_changed)
        self.assertTrue(manager.is_running)

    def test_fixed_5ghz_mismatch_retries_once_then_raises_if_still_wrong(self):
        self.prepare_driver.side_effect = [
            DriverBandPolicy(True, False, 2, 2),
            DriverBandPolicy(True, True, 2, 2),
            DriverBandPolicy(True, False, 2, 2),
        ]
        self.wait_adapter.return_value = wifi_adapter(USB_ID)
        self.verify_band.side_effect = ["2.4", "2.4"]
        manager = HotspotManager()
        with self.assertRaisesRegex(ObservedBandMismatch, "独立扫描实测为 2.4 GHz"):
            manager.create_hotspot("LiteWifi-Test", "TestPass123", USB_ID, "5")

        self.assertEqual(len(FakeTetheringManager.created), 2)
        self.assertEqual(self.wait_adapter.call_count, 1)
        self.assertEqual(self.prepare_driver.call_count, 3)
        self.assertEqual(self.verify_band.call_count, 2)
        for tethering in FakeTetheringManager.instances:
            self.assertEqual([op[0] for op in tethering.operations], ["configure", "start", "stop"])
            self.assertEqual(tethering.tethering_operational_state, TetheringOperationalState.OFF)
        self.assertFalse(manager.is_running)

    def test_retry_trace_records_reload_and_retry_stages_without_fallback(self):
        self.prepare_driver.side_effect = [
            DriverBandPolicy(True, False, 2, 2),
            DriverBandPolicy(True, True, 2, 2),
            DriverBandPolicy(True, False, 2, 2),
        ]
        self.wait_adapter.return_value = wifi_adapter(USB_ID)
        self.verify_band.side_effect = ["2.4", "5"]
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "startup.jsonl")
            manager = HotspotManager(trace_path=path)
            manager.create_hotspot("Trace-Secret-SSID", "TraceSecretPass987", USB_ID, "5")
            with open(path, encoding="utf-8") as stream:
                raw = stream.read()
        record = json.loads(raw)
        self.assertEqual(record["outcome"], "success")
        self.assertEqual([entry["stage"] for entry in record["stages"]], [
            "preflight_checks",
            "5:prepare_band", "5:create_manager", "5:configure_and_start",
            "5:verify_binding", "5:verify_actual_band", "5:cleanup_failed_attempt",
            "5:reload_driver",
            "5:retry:prepare_band", "5:retry:create_manager", "5:retry:configure_and_start",
            "5:retry:verify_binding", "5:retry:verify_actual_band", "5:retry:verify_sharing",
        ])
        self.assertEqual(record["band_reload_retries"], 1)
        self.assertTrue(record["driver_mode_changed"])
        self.assertFalse(record["fallback"])
        self.assertEqual(record["effective_band"], "5")
        self.assertEqual(record["band_verification"], "confirmed")
        for secret in ("Trace-Secret-SSID", "TraceSecretPass987", USB_ID):
            self.assertNotIn(secret, raw)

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

    def test_fixed_band_without_second_scanner_cannot_claim_success(self):
        self.runtime.WiFiAdapter = SimpleNamespace(
            find_all_adapters_async=lambda: FakeOperation([self.usb_adapter])
        )
        manager = HotspotManager()
        with self.assertRaisesRegex(HotspotError, "无法确认热点实际频段"):
            manager.create_hotspot("LiteWifi-Test", "TestPass123", USB_ID, "5")
        self.verify_band.assert_not_called()
        self.assertIsNone(manager.actual_band)
        self.assertIsNone(manager.band_state)
        self.assertFalse(manager.is_running)
        self.assertEqual(manager.lifecycle_state, hotspot.HotspotLifecycleState.STOPPED)
        self.assertEqual(FakeTetheringManager.instances[0].tethering_operational_state, TetheringOperationalState.OFF)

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

    def test_stop_error_is_success_only_after_two_native_snapshots_show_wfd_stopped(self):
        manager = HotspotManager()
        manager.create_hotspot("LiteWifi-Test", "TestPass123", USB_ID)
        tethering = FakeTetheringManager.instances[0]
        error_operation = FakeOperation()
        error_operation.status = AsyncStatus.ERROR
        error_operation.error_code = -2147023436
        with patch.object(tethering, "stop_tethering_async", return_value=error_operation):
            # WinRT 管理器仍误报 ON，但其 WFD 子接口已不承载热点；必须连续两次确认。
            self.friendly[WFD4_ID]["status"] = "Disconnected"
            with patch.object(hotspot, "_query_net_adapters", side_effect=[self.friendly, self.friendly]) as snapshots:
                manager.stop_hotspot()
        self.assertEqual(snapshots.call_count, 2)
        self.assertEqual(tethering.tethering_operational_state, TetheringOperationalState.ON)
        self.assertTrue(manager.stop_used_fallback)
        self.assertFalse(manager.is_running)
        self.assertIsNone(manager._tethering_manager)
        self.assertIsNone(manager.adapter_id)

    def test_stop_error_accepts_late_off_state_without_native_probe(self):
        manager = HotspotManager()
        manager.create_hotspot("LiteWifi-Test", "TestPass123", USB_ID)
        tethering = FakeTetheringManager.instances[0]
        error_operation = FakeOperation()
        error_operation.status = AsyncStatus.ERROR
        error_operation.error_code = -2147023436

        def error_but_off():
            tethering.tethering_operational_state = TetheringOperationalState.OFF
            return error_operation

        with patch.object(tethering, "stop_tethering_async", side_effect=error_but_off), \
             patch.object(hotspot, "_query_net_adapters", return_value=self.friendly) as snapshots:
            manager.stop_hotspot()
        snapshots.assert_not_called()
        self.assertTrue(manager.stop_used_fallback)
        self.assertFalse(manager.is_running)

    def test_stop_error_with_active_or_unverifiable_snapshot_keeps_manager_for_retry(self):
        manager = HotspotManager()
        manager.create_hotspot("LiteWifi-Test", "TestPass123", USB_ID)
        tethering = FakeTetheringManager.instances[0]
        error_operation = FakeOperation()
        error_operation.status = AsyncStatus.ERROR
        error_operation.error_code = -2147023436
        missing_wfd = {key: value for key, value in self.friendly.items() if key not in (WFD3_ID, WFD4_ID)}
        unknown_wfd = {key: dict(value) for key, value in self.friendly.items()}
        unknown_wfd[WFD4_ID]["status"] = "Unknown"
        cases = [
            ("wfd-still-up", patch.object(hotspot, "_query_net_adapters", return_value=self.friendly)),
            ("wfd-missing", patch.object(hotspot, "_query_net_adapters", return_value=missing_wfd)),
            ("wfd-unknown", patch.object(hotspot, "_query_net_adapters", return_value=unknown_wfd)),
            ("probe-error", patch.object(hotspot, "_query_net_adapters", side_effect=OSError("snapshot failed"))),
        ]
        with patch.object(tethering, "stop_tethering_async", return_value=error_operation):
            for name, snapshot_patch in cases:
                with self.subTest(name=name), snapshot_patch:
                    with self.assertRaisesRegex(HotspotError, "-2147023436"):
                        manager.stop_hotspot()
                    self.assertTrue(manager.is_running)
                    self.assertIs(manager._tethering_manager, tethering)
                    self.assertFalse(manager.stop_used_fallback)
                    self.assertEqual(tethering.tethering_operational_state, TetheringOperationalState.ON)

    def test_stop_error_requires_both_snapshots_to_confirm_off(self):
        manager = HotspotManager()
        manager.create_hotspot("LiteWifi-Test", "TestPass123", USB_ID)
        tethering = FakeTetheringManager.instances[0]
        error_operation = FakeOperation()
        error_operation.status = AsyncStatus.ERROR
        error_operation.error_code = -2147023436
        stopped = {key: dict(value) for key, value in self.friendly.items()}
        stopped[WFD4_ID]["status"] = "Disconnected"
        with patch.object(tethering, "stop_tethering_async", return_value=error_operation), \
             patch.object(hotspot, "_query_net_adapters", side_effect=[stopped, self.friendly]) as snapshots:
            with self.assertRaisesRegex(HotspotError, "-2147023436"):
                manager.stop_hotspot()
        self.assertEqual(snapshots.call_count, 2)
        self.assertTrue(manager.is_running)
        self.assertIs(manager._tethering_manager, tethering)
        self.assertFalse(manager.stop_used_fallback)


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

        def flaky_stop(runtime, tethering, what, adapter_guid=None):
            if what == "清理未完成的热点":
                raise HotspotError("模拟清理失败")
            return real_stop(runtime, tethering, what)

        # 5 GHz 启动后绑定核验失败，应用必须尝试清理。清理也失败时不能继续
        # 2.4 GHz，否则会丢失待清理对象。（扫描无结论不再算启动失败。）
        with patch.object(hotspot, "_wait_for_active_hotspot_binding",
                          side_effect=HotspotError("模拟绑定校验失败")), \
             patch.object(hotspot, "_stop_tethering_manager", side_effect=flaky_stop):
            with self.assertRaises(HotspotError) as caught:
                manager.create_hotspot("LiteWifi-Test", "TestPass123", USB_ID, "auto")
        self.assertIn("模拟绑定校验失败", str(caught.exception))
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

    def test_start_timeout_cleanup_error_keeps_manager_and_explains_driver_reset(self):
        manager = HotspotManager()
        hanging = FakeOperation()
        hanging.status = AsyncStatus.STARTED

        def start_hangs(self_manager):
            self_manager.operations.append(("start",))
            # 真实驱动卡住时管理器状态仍报告 ON，停止接口随后也无响应。
            self_manager.tethering_operational_state = TetheringOperationalState.ON
            FakeTetheringManager.status_hook(self_manager.adapter, True)
            return hanging

        FakeTetheringManager.next_stop_status = TetheringOperationStatus.WI_FI_DEVICE_OFF
        with patch.object(hotspot, "_START_TIMEOUT", 0.0), \
             patch.object(FakeTetheringManager, "start_tethering_async", start_hangs):
            with self.assertRaises(HotspotError) as caught:
                manager.create_hotspot("LiteWifi-Test", "TestPass123", USB_ID, "5")
        message = str(caught.exception)
        self.assertTrue(hanging.canceled)
        self.assertIn("启动热点超时（0 秒）", message)
        self.assertIn("关闭未完成的热点失败", message)
        self.assertIn("重新插拔该 USB 无线网卡或重启电脑", message)
        self.assertIn("待清理状态不会保留", message)
        only = FakeTetheringManager.instances[0]
        self.assertEqual(only.tethering_operational_state, TetheringOperationalState.ON)
        self.assertTrue(manager.is_running)
        self.assertTrue(manager.pending_cleanup)
        self.assertTrue(manager.pending_cleanup_after_start_timeout)
        self.assertIs(manager._tethering_manager, only)
        self.assertEqual(manager.adapter_id, USB_ID)
        with self.assertRaisesRegex(HotspotError, "热点已经在运行"):
            manager.create_hotspot("LiteWifi-Test", "TestPass123", USB_ID, "5")
        # 用户在驱动恢复后重试关闭：成功清理并清除超时待清理标记。
        FakeTetheringManager.next_stop_status = TetheringOperationStatus.SUCCESS
        manager.stop_hotspot()
        self.assertEqual(only.tethering_operational_state, TetheringOperationalState.OFF)
        self.assertFalse(manager.is_running)
        self.assertFalse(manager.pending_cleanup)
        self.assertFalse(manager.pending_cleanup_after_start_timeout)
        self.assertIsNone(manager._tethering_manager)

    def test_start_timeout_stop_error_with_native_snapshot_off_clears_state_with_hint(self):
        manager = HotspotManager()
        hanging = FakeOperation()
        hanging.status = AsyncStatus.STARTED

        def start_hangs(self_manager):
            self_manager.operations.append(("start",))
            self_manager.tethering_operational_state = TetheringOperationalState.ON
            return hanging

        error_operation = FakeOperation()
        error_operation.status = AsyncStatus.ERROR
        error_operation.error_code = -2147023436
        # 停止接口报超时，但所选网卡的残留 WFD 子接口均已不活动：清理可确认成功。
        self.friendly[WFD4_ID]["status"] = "Disconnected"
        created = []

        def make_manager(profile, adapter):
            instance = FakeTetheringManager(profile, adapter)
            created.append(instance)
            instance.stop_tethering_async = lambda: (instance.operations.append(("stop",)) or error_operation)
            return instance

        with patch.object(hotspot, "_START_TIMEOUT", 0.0), \
             patch.object(FakeTetheringManager, "start_tethering_async", start_hangs), \
             patch.object(FakeTetheringManager, "create_from_connection_profile", side_effect=make_manager), \
             patch.object(hotspot, "_query_net_adapters", side_effect=lambda: self.friendly) as snapshots:
            with self.assertRaises(hotspot.TetheringStartTimeout) as caught:
                manager.create_hotspot("LiteWifi-Test", "TestPass123", USB_ID, "5")
        message = str(caught.exception)
        self.assertIn("启动热点超时（0 秒）", message)
        self.assertIn("驱动没有响应或被 Windows 重置", message)
        self.assertIn("重新插拔 USB 无线网卡或重启电脑", message)
        self.assertNotIn("关闭未完成的热点失败", message)
        # 一次是启动前的旧式适配器探测，另外两次是停止接口报错后的连续原生快照。
        self.assertEqual(snapshots.call_count, 3)
        self.assertEqual(
            created[0].operations,
            [("configure", "LiteWifi-Test", "TestPass123"), ("start",), ("stop",)],
        )
        self.assertFalse(manager.is_running)
        self.assertFalse(manager.pending_cleanup)
        self.assertFalse(manager.pending_cleanup_after_start_timeout)
        self.assertIsNone(manager._tethering_manager)

    def test_cleanup_failure_with_custom_mac_keeps_backup_until_retry_stops_and_restores(self):
        backup = hotspot._AdapterMacBackup(USB_ID, "0015", False)
        observation = SimpleNamespace(band="2.4", bssid="20:0D:B0:45:23:C3")
        p_prepare, p_confirm, p_observe = self._accept_custom_mac_start(backup, observation)

        def flaky_stop(runtime, tethering, what, adapter_guid=None):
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
        after[WFD4_ID]["status"] = "Up"
        self.wait_adapter.return_value = self.usb_adapter
        observation = SimpleNamespace(band="5", bssid="02:1A:2B:3C:4D:59")
        with (
            # 1 旧式承载能力识别（有 WFD 子卡，不走旧式）；2 基线捕获；3 启动后的实际 WFD 归属检查（应看到新 BSSID 所属 USB）；4 MAC 观测。
            patch.object(hotspot, "_query_net_adapters", side_effect=[before, before, after, after]) as snapshots,
            patch.object(hotspot, "_prepare_driver_mac", return_value=backup) as prepare,
            patch.object(hotspot, "_wait_for_adapter_physical_mac") as confirm,
            patch.object(hotspot, "_observe_actual_hotspot", return_value=observation) as observe,
            patch.object(hotspot, "_restore_driver_mac") as restore,
        ):
            manager = HotspotManager()
            manager.create_hotspot(
                "LiteWifi-Test", "TestPass123", USB_ID, "5", custom_mac="02:1a:2b:3c:4d:5e"
            )
            self.assertEqual(snapshots.call_count, 4)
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



    def test_windows_wrong_adapter_binding_is_rejected_before_dns_and_scan(self):
        self.wrong_binding_on_start = True
        manager = HotspotManager()
        with self.assertRaises(HotspotError) as caught:
            manager.create_hotspot("LiteWifi-Test", "TestPass123", USB_ID, "5")
        message = str(caught.exception)
        for part in ("并不属于所选", "WLAN 2（802.11ac Wireless LAN Card）", "本地连接* 10",
                     "WLAN（Intel(R) Wi-Fi 6 AX200 160MHz）", "另一张网卡", "官方驱动"):
            self.assertIn(part, message)
        # 错绑必须在 DNS 探测和 15 秒信标扫描之前被发现。
        self.probe.assert_not_called()
        self.verify_band.assert_not_called()
        tethering = FakeTetheringManager.instances[0]
        self.assertEqual(tethering.tethering_operational_state, TetheringOperationalState.OFF)
        self.assertEqual([op[0] for op in tethering.operations], ["configure", "start", "stop"])
        self.assertFalse(manager.is_running)
        self.assertIsNone(manager._tethering_manager)

    def test_preferred_band_reports_wrong_adapter_for_both_attempts_not_scan_timeout(self):
        self.wrong_binding_on_start = True
        manager = HotspotManager()
        with self.assertRaises(HotspotError) as caught:
            manager.create_hotspot("LiteWifi-Test", "TestPass123", USB_ID, "auto")
        message = str(caught.exception)
        self.assertIn("5 GHz 优先启动失败，且回退到 2.4 GHz 也未成功", message)
        self.assertEqual(message.count("实际承载热点的虚拟接口并不属于所选"), 2)
        self.assertNotIn("15 秒内没有扫描到", message)
        self.assertNotIn("请求的频段", message)
        self.assertEqual(len(FakeTetheringManager.instances), 2)
        for tethering in FakeTetheringManager.instances:
            self.assertEqual(tethering.tethering_operational_state, TetheringOperationalState.OFF)
            self.assertEqual([op[0] for op in tethering.operations], ["configure", "start", "stop"])
        self.probe.assert_not_called()
        self.verify_band.assert_not_called()
        self.assertFalse(manager.is_running)
        self.assertFalse(manager.pending_cleanup)

    def test_selected_usb_wfd_ownership_passes_and_reaches_independent_scan(self):
        self.verify_band.return_value = "5"
        manager = HotspotManager()
        manager.create_hotspot("LiteWifi-Test", "TestPass123", USB_ID, "5")
        self.probe.assert_not_called()
        self.verify_band.assert_called_once_with("LiteWifi-Test", INTEL_ID)
        self.assertTrue(manager.is_running)

    def test_legacy_route_uses_hosted_network_for_selected_usb_adapter(self):
        manager = HotspotManager()
        legacy_detector = lambda guid, *args, **kwargs: guid == USB_ID
        with (
            patch.object(hotspot, "_is_legacy_only_adapter", side_effect=legacy_detector),
            patch.object(hosted_network, "restart_wlan_service", side_effect=hosted_network.HostedNetworkError("模拟服务重启失败")),
            patch.object(manager, "_create_legacy_hotspot") as launch,
        ):
            manager.create_hotspot(
                "LiteWifi-Test", "TestPass123", USB_ID, "2.4", ssid_24="LiteWifi-2.4"
            )
            launch.assert_called_once()
            args = launch.call_args.args
            self.assertIs(args[0], self.runtime)
            self.assertIs(args[1], self.profile)
            self.assertEqual(set(args[2]), {USB_ID, INTEL_ID})
            self.assertIs(args[3], self.friendly)
            self.assertEqual(args[4:11], (
                USB_ID, INTEL_ID, INTEL_ID, "LiteWifi-Test", "LiteWifi-2.4", "2.4", "TestPass123"
            ))
        self.assertEqual(FakeTetheringManager.created, [])
        self.assertFalse(manager.is_running)

    def test_legacy_route_rejects_custom_mac_before_disabling_adapters(self):
        manager = HotspotManager()
        legacy_detector = lambda guid, *args, **kwargs: guid == USB_ID
        with (
            patch.object(hotspot, "_is_legacy_only_adapter", side_effect=legacy_detector),
            patch.object(hosted_network, "restart_wlan_service", side_effect=hosted_network.HostedNetworkError("模拟服务重启失败")),
            patch.object(manager, "_create_legacy_hotspot") as launch,
            patch.object(hosted_network, "disable_adapter") as disable,
        ):
            with self.assertRaisesRegex(HotspotError, "暂不支持自定义热点 MAC"):
                manager.create_hotspot(
                    "LiteWifi-Test", "TestPass123", USB_ID, "2.4",
                    custom_mac="02:1a:2b:3c:4d:5e",
                )
            launch.assert_not_called()
            disable.assert_not_called()
        self.assertFalse(manager.is_running)


    def test_missing_usb_wfd_for_5ghz_with_explicit_authorization_restarts_once_then_uses_winrt(self):
        missing_friendly = {key: value for key, value in self.friendly.items() if key not in (WFD3_ID, WFD4_ID)}
        with (
            patch.object(hotspot, "_query_net_adapters", side_effect=lambda: healthy_inventory(dict(missing_friendly))),
            patch.object(hotspot, "_is_legacy_only_adapter", return_value=True),
            patch.object(hosted_network, "restart_wlan_service") as restart,
        ):
            def restore_children():
                missing_friendly[WFD3_ID] = self.friendly[WFD3_ID]
                missing_friendly[WFD4_ID] = self.friendly[WFD4_ID]
            restart.side_effect = restore_children
            self.wait_adapter.return_value = self.usb_adapter
            self.verify_band.return_value = "5"
            manager = HotspotManager()
            authorization = HighImpactRecoveryAuthorization(HighImpactAction.RESTART_WLAN_SERVICE)
            manager.create_hotspot(
                "LiteWifi-Test", "TestPass123", USB_ID, "5", recovery_authorization=authorization
            )
        restart.assert_called_once_with()
        self.assertTrue(authorization.consumed)
        self.wait_adapter.assert_called_once()
        self.assertEqual(FakeTetheringManager.created[0][1], self.usb_adapter.network_adapter)
        self.assertEqual(FakeTetheringManager.instances[0].access_point.band, TetheringWiFiBand.FIVE_GIGAHERTZ)
        self.assertTrue(manager.is_running)
        self.assertFalse(manager.legacy_mode)
        self.verify_band.assert_called_once_with("LiteWifi-Test", INTEL_ID)

    def test_authorized_wlan_restart_failure_is_reported_without_legacy_fallback(self):
        missing_friendly = {key: value for key, value in self.friendly.items() if key not in (WFD3_ID, WFD4_ID)}
        manager = HotspotManager()
        authorization = HighImpactRecoveryAuthorization(HighImpactAction.RESTART_WLAN_SERVICE)
        with (
            patch.object(hotspot, "_query_net_adapters", return_value=healthy_inventory(missing_friendly)),
            patch.object(hotspot, "_is_legacy_only_adapter", return_value=True),
            patch.object(hosted_network, "restart_wlan_service", side_effect=hosted_network.HostedNetworkError("模拟服务重启失败")) as restart,
            patch.object(manager, "_create_legacy_hotspot") as launch,
        ):
            with self.assertRaisesRegex(HotspotError, "已获授权重启.*模拟服务重启失败"):
                manager.create_hotspot(
                    "LiteWifi-Test", "TestPass123", USB_ID, "auto", ssid_24="LiteWifi-2.4",
                    recovery_authorization=authorization,
                )
        restart.assert_called_once_with()
        self.assertTrue(authorization.consumed)
        launch.assert_not_called()
        self.assertEqual(FakeTetheringManager.created, [])
        self.assertFalse(manager.is_running)

    def test_fixed_2_4_legacy_does_not_restart_wlan_service(self):
        missing_friendly = {key: value for key, value in self.friendly.items() if key not in (WFD3_ID, WFD4_ID)}
        manager = HotspotManager()
        with (
            patch.object(hotspot, "_query_net_adapters", return_value=missing_friendly),
            patch.object(hotspot, "_is_legacy_only_adapter", return_value=True),
            patch.object(hosted_network, "restart_wlan_service") as restart,
            patch.object(manager, "_create_legacy_hotspot") as launch,
        ):
            manager.create_hotspot("LiteWifi-Test", "TestPass123", USB_ID, "2.4")
        restart.assert_not_called()
        launch.assert_called_once()

    def test_wfd_child_check_matches_only_same_physical_parent(self):
        self.assertTrue(hotspot._adapter_has_wifi_direct_child(USB_ID, self.friendly))
        self.assertFalse(hotspot._adapter_has_wifi_direct_child(INTEL_ID, {USB_ID: self.friendly[USB_ID]}))
        self.assertFalse(hotspot._adapter_has_wifi_direct_child(USB_ID, {USB_ID: self.friendly[USB_ID], "other": self.friendly[INTEL_WFD_ID]}))

    def test_lifecycle_transitions_are_explicit_and_reject_invalid_edges(self):
        manager = HotspotManager()
        self.assertEqual(manager.lifecycle.state, hotspot.HotspotLifecycleState.STOPPED)
        self.assertFalse(manager.lifecycle.active)
        with self.assertRaisesRegex(RuntimeError, "stopped -> running"):
            manager._transition(hotspot.HotspotLifecycleState.RUNNING)
        manager._transition(hotspot.HotspotLifecycleState.STARTING)
        self.assertFalse(manager.is_running)
        manager._transition(hotspot.HotspotLifecycleState.RUNNING)
        with self.assertRaisesRegex(RuntimeError, "running -> starting"):
            manager._transition(hotspot.HotspotLifecycleState.STARTING)
        manager._transition(hotspot.HotspotLifecycleState.STOPPING)
        manager._transition(hotspot.HotspotLifecycleState.CLEANUP_PENDING, after_start_timeout=True)
        self.assertTrue(manager.lifecycle.cleanup_pending)
        self.assertTrue(manager.lifecycle.cleanup_after_start_timeout)
        manager._transition(hotspot.HotspotLifecycleState.STOPPING)
        manager._transition(hotspot.HotspotLifecycleState.STOPPED)
        self.assertFalse(manager.lifecycle.active)
        self.assertFalse(manager.lifecycle.cleanup_after_start_timeout)

    def test_create_failure_without_cleanup_need_returns_to_stopped(self):
        self.prepare_driver.side_effect = HotspotError("注入驱动准备失败")
        manager = HotspotManager()
        with self.assertRaisesRegex(HotspotError, "注入驱动准备失败"):
            manager.create_hotspot("LiteWifi-Test", "TestPass123", USB_ID, "5")
        self.assertEqual(manager.lifecycle.state, hotspot.HotspotLifecycleState.STOPPED)
        self.assertFalse(manager.is_running)
        self.assertFalse(manager.pending_cleanup)
        self.assertEqual(FakeTetheringManager.created, [])

    def test_stop_failure_enters_cleanup_pending_and_retry_returns_stopped(self):
        self.verify_band.return_value = "5"
        manager = HotspotManager()
        manager.create_hotspot("LiteWifi-Test", "TestPass123", USB_ID, "5")
        self.assertEqual(manager.lifecycle.state, hotspot.HotspotLifecycleState.RUNNING)
        with patch.object(hotspot, "_stop_tethering_manager", side_effect=HotspotError("注入停止失败")):
            with self.assertRaisesRegex(HotspotError, "注入停止失败"):
                manager.stop_hotspot()
        self.assertEqual(manager.lifecycle.state, hotspot.HotspotLifecycleState.CLEANUP_PENDING)
        self.assertTrue(manager.is_running)
        self.assertTrue(manager.pending_cleanup)
        self.assertFalse(manager.pending_cleanup_after_start_timeout)
        self.assertIsNotNone(manager._tethering_manager)
        with patch.object(hotspot, "_stop_tethering_manager", return_value=False):
            manager.stop_hotspot()
        self.assertEqual(manager.lifecycle.state, hotspot.HotspotLifecycleState.STOPPED)
        self.assertFalse(manager.is_running)
        self.assertFalse(manager.pending_cleanup)
        self.assertIsNone(manager._tethering_manager)

    def test_startup_trace_records_health_gate_reason_budget_and_state_without_secrets(self):
        friendly = {guid: dict(info) for guid, info in self.friendly.items()}
        friendly[USB_ID]["mac_address"] = "00-00-00-00-00-00"
        entry = hotspot._ChannelModeEntry("0015", 1, 1)
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "startup.jsonl")
            manager = HotspotManager(trace_path=path)
            with ExitStack() as stack:
                stack.enter_context(patch.object(hotspot, "_prepare_driver_band", self.real_prepare_driver_band))
                stack.enter_context(patch.object(hotspot, "_query_net_adapters", return_value=healthy_inventory(friendly)))
                stack.enter_context(patch.object(hotspot, "_find_channel_mode_entry", return_value=entry))
                stack.enter_context(patch.object(hotspot, "_write_channel_mode"))
                stack.enter_context(patch.object(hotspot, "_restart_net_adapter"))
                with self.assertRaises(hotspot.DriverHealthBlocked):
                    manager.create_hotspot("Trace-Secret-SSID", "TraceSecretPass987", USB_ID, "5")
            with open(path, encoding="utf-8") as stream:
                raw = stream.read()
        record = json.loads(raw)
        self.assertEqual(record["outcome"], "failed")
        self.assertEqual(record["error_type"], "DriverHealthBlocked")
        self.assertEqual(record["driver_repair_used"], 0)
        self.assertEqual(record["driver_repair_actions"], [])
        self.assertEqual(record["driver_health_reasons"], ["mac_zero"])
        self.assertEqual(record["lifecycle_state"], "stopped")
        self.assertEqual(manager.lifecycle_state, hotspot.HotspotLifecycleState.STOPPED)
        for secret in ("Trace-Secret-SSID", "TraceSecretPass987", USB_ID):
            self.assertNotIn(secret, raw)

    def test_repair_gate_blocks_unhealthy_adapter_before_any_write_or_restart(self):
        friendly = {guid: dict(info) for guid, info in self.friendly.items()}
        friendly[USB_ID]["mac_address"] = "00-00-00-00-00-00"
        entry = hotspot._ChannelModeEntry("0015", 1, 1)
        manager = HotspotManager()
        with ExitStack() as stack:
            stack.enter_context(patch.object(hotspot, "_prepare_driver_band", self.real_prepare_driver_band))
            stack.enter_context(patch.object(hotspot, "_query_net_adapters", return_value=healthy_inventory(friendly)))
            stack.enter_context(patch.object(hotspot, "_find_channel_mode_entry", return_value=entry))
            write = stack.enter_context(patch.object(hotspot, "_write_channel_mode"))
            restart = stack.enter_context(patch.object(hotspot, "_restart_net_adapter"))
            with self.assertRaises(hotspot.DriverHealthBlocked) as caught:
                manager.create_hotspot("LiteWifi-Test", "TestPass123", USB_ID, "5")
        self.assertIn("mac_zero", str(caught.exception))
        self.assertIn("停止自动改写频段或重启网卡", str(caught.exception))
        write.assert_not_called()
        restart.assert_not_called()
        self.assertEqual(manager.driver_repair_budget.used, 0)
        self.assertEqual(manager.driver_repair_budget.actions, [])
        self.assertFalse(manager.is_running)
        self.assertEqual(FakeTetheringManager.created, [])

    def test_matching_driver_mode_never_runs_repair_health_gate(self):
        entry = hotspot._ChannelModeEntry("0015", 2, 1)
        manager = HotspotManager()
        with ExitStack() as stack:
            stack.enter_context(patch.object(hotspot, "_prepare_driver_band", self.real_prepare_driver_band))
            stack.enter_context(patch.object(hotspot, "_find_channel_mode_entry", return_value=entry))
            health = stack.enter_context(patch.object(hotspot, "_assess_driver_health"))
            write = stack.enter_context(patch.object(hotspot, "_write_channel_mode"))
            restart = stack.enter_context(patch.object(hotspot, "_restart_net_adapter"))
            manager.create_hotspot("LiteWifi-Test", "TestPass123", USB_ID, "5")
        health.assert_not_called()
        write.assert_not_called()
        restart.assert_not_called()
        self.assertEqual(manager.driver_repair_budget.used, 0)
        self.assertFalse(manager.driver_mode_changed)
        self.assertTrue(manager.is_running)

    def test_healthy_mismatch_uses_single_gated_repair_and_counts_budget(self):
        entry = hotspot._ChannelModeEntry("0015", 1, 1)
        fresh = wifi_adapter(USB_ID)
        self.wait_adapter.return_value = fresh
        manager = HotspotManager()
        with ExitStack() as stack:
            stack.enter_context(patch.object(hotspot, "_prepare_driver_band", self.real_prepare_driver_band))
            stack.enter_context(patch.object(hotspot, "_query_net_adapters", return_value=healthy_inventory(self.friendly)))
            stack.enter_context(patch.object(hotspot, "_find_channel_mode_entry", return_value=entry))
            stack.enter_context(patch.object(hotspot, "_assess_driver_health", wraps=hotspot._assess_driver_health))
            write = stack.enter_context(patch.object(hotspot, "_write_channel_mode"))
            restart = stack.enter_context(patch.object(hotspot, "_restart_net_adapter"))
            manager.create_hotspot("LiteWifi-Test", "TestPass123", USB_ID, "5")
        write.assert_called_once_with(entry, 2)
        restart.assert_called_once_with(USB_ID)
        self.wait_adapter.assert_called_once_with(self.runtime, USB_ID)
        self.assertEqual(manager.driver_repair_budget.used, 1)
        self.assertEqual(manager.driver_repair_budget.actions, ["write_and_reload"])
        self.assertTrue(manager.driver_mode_changed)
        self.assertIs(FakeTetheringManager.created[0][1], fresh.network_adapter)
        self.assertTrue(manager.is_running)

    def test_second_automatic_reload_is_denied_after_budget_spent(self):
        entry = hotspot._ChannelModeEntry("0015", 2, 1)
        fresh = wifi_adapter(USB_ID)
        self.wait_adapter.return_value = fresh
        self.verify_band.side_effect = ["2.4", "2.4"]
        manager = HotspotManager()
        with ExitStack() as stack:
            stack.enter_context(patch.object(hotspot, "_prepare_driver_band", self.real_prepare_driver_band))
            stack.enter_context(patch.object(hotspot, "_query_net_adapters", return_value=healthy_inventory(self.friendly)))
            stack.enter_context(patch.object(hotspot, "_find_channel_mode_entry", return_value=entry))
            write = stack.enter_context(patch.object(hotspot, "_write_channel_mode"))
            restart = stack.enter_context(patch.object(hotspot, "_restart_net_adapter"))
            with self.assertRaises(HotspotError) as caught:
                manager.create_hotspot("LiteWifi-Test", "TestPass123", USB_ID, "auto")
        message = str(caught.exception)
        self.assertIn("本次启动已经执行过一次受控驱动修复", message)
        self.assertIn("5 GHz 优先启动失败", message)
        write.assert_not_called()
        restart.assert_called_once_with(USB_ID)
        self.assertEqual(manager.driver_repair_budget.used, 1)
        self.assertEqual(manager.driver_repair_budget.actions, ["reload_only"])
        self.assertEqual(self.verify_band.call_count, 2)
        self.assertFalse(manager.is_running)

    def test_gated_restart_failure_restores_value_without_second_restart(self):
        entry = hotspot._ChannelModeEntry("0015", 1, 1)
        manager = HotspotManager()
        with ExitStack() as stack:
            stack.enter_context(patch.object(hotspot, "_prepare_driver_band", self.real_prepare_driver_band))
            stack.enter_context(patch.object(hotspot, "_query_net_adapters", return_value=healthy_inventory(self.friendly)))
            stack.enter_context(patch.object(hotspot, "_find_channel_mode_entry", return_value=entry))
            stack.enter_context(patch.object(hotspot, "_write_channel_mode"))
            restart = stack.enter_context(patch.object(hotspot, "_restart_net_adapter", side_effect=HotspotError("重启失败")))
            with self.assertRaisesRegex(HotspotError, "未再次自动重启网卡") as caught:
                manager.create_hotspot("LiteWifi-Test", "TestPass123", USB_ID, "5")
            write = hotspot._write_channel_mode
        self.assertIn("重启失败", str(caught.exception))
        self.assertEqual(write.call_count, 2)
        restart.assert_called_once_with(USB_ID)
        self.assertEqual(manager.driver_repair_budget.used, 1)
        self.assertFalse(manager.is_running)
        records = recovery.RecoveryRecordStore(self.recovery_path).load()
        self.assertEqual(len(records), 1)
        self.assertEqual((records[0].original_value, records[0].intended_value), (1, 2))
        self.assertIn("恢复记录已保留", str(caught.exception))

    def test_health_assessment_rejects_each_missing_or_broken_signal(self):
        def assess(change=None):
            entries = {guid: dict(info) for guid, info in self.friendly.items()}
            if change:
                change(entries)
            inventory = healthy_inventory(entries)
            return hotspot._assess_driver_health(USB_ID, inventory)
        self.assertTrue(assess().healthy)
        self.assertEqual(assess(lambda e: e[USB_ID].update(status="Unknown")).reasons, ("adapter_status_unknown",))
        self.assertIn("mac_missing", assess(lambda e: e[USB_ID].update(mac_address="")).reasons)
        self.assertIn("mac_zero", assess(lambda e: e[USB_ID].update(mac_address="00-00-00-00-00-00")).reasons)
        self.assertIn("mac_invalid", assess(lambda e: e[USB_ID].update(mac_address="not-a-mac")).reasons)
        self.assertIn("pnp_identity_missing", assess(lambda e: e[USB_ID].update(pnp_device_id="")).reasons)
        self.assertIn("wfd_child_missing", assess(lambda e: (e.pop(WFD3_ID), e.pop(WFD4_ID))).reasons)
        self.assertFalse(hotspot._assess_driver_health(USB_ID, {}).healthy)
        self.assertEqual(hotspot._assess_driver_health(USB_ID, None).reasons, ("network_snapshot_unavailable",))
        self.assertEqual(hotspot._assess_driver_health(USB_ID, {WFD4_ID: self.friendly[WFD4_ID]}).reasons, ("adapter_missing",))
        # A plain dict is the legacy schema-1 / PowerShell fallback snapshot: it has no
        # trustworthy PnP health metadata and must not be used to authorize repair.
        fallback = {guid: dict(info) for guid, info in self.friendly.items()}
        self.assertIn("pnp_health_unavailable", hotspot._assess_driver_health(USB_ID, fallback).reasons)
        detailed = healthy_inventory(self.friendly)
        detailed.health[USB_ID] = {"pnp_problem": 28, "pnp_present": True}
        self.assertIn("pnp_problem_28", hotspot._assess_driver_health(USB_ID, detailed).reasons)
        absent = healthy_inventory(self.friendly)
        absent.health[USB_ID] = {"pnp_present": False, "pnp_problem": None}
        self.assertIn("pnp_not_present", hotspot._assess_driver_health(USB_ID, absent).reasons)
        missing_field = healthy_inventory(self.friendly)
        missing_field.health[USB_ID] = {"pnp_present": True}
        self.assertIn("pnp_health_unavailable", hotspot._assess_driver_health(USB_ID, missing_field).reasons)

    def test_repair_gate_rejects_fallback_snapshot_without_pnp_health_metadata(self):
        entry = hotspot._ChannelModeEntry("0015", 1, 1)
        manager = HotspotManager()
        with ExitStack() as stack:
            stack.enter_context(patch.object(hotspot, "_prepare_driver_band", self.real_prepare_driver_band))
            stack.enter_context(patch.object(hotspot, "_find_channel_mode_entry", return_value=entry))
            write = stack.enter_context(patch.object(hotspot, "_write_channel_mode"))
            restart = stack.enter_context(patch.object(hotspot, "_restart_net_adapter"))
            with self.assertRaises(hotspot.DriverHealthBlocked) as caught:
                manager.create_hotspot("LiteWifi-Test", "TestPass123", USB_ID, "5")
        self.assertIn("pnp_health_unavailable", str(caught.exception))
        write.assert_not_called()
        restart.assert_not_called()
        self.assertEqual(manager.driver_repair_budget.used, 0)
        self.assertFalse(manager.is_running)

    def test_l13_m0_missing_wfd_does_not_restart_wlan_service_without_authorization(self):
        missing = {guid: info for guid, info in self.friendly.items() if guid not in (WFD3_ID, WFD4_ID)}
        manager = HotspotManager()
        with ExitStack() as stack:
            stack.enter_context(patch.object(hotspot, "_query_net_adapters", return_value=missing))
            stack.enter_context(patch.object(hotspot, "_is_legacy_only_adapter", return_value=True))
            restart = stack.enter_context(patch.object(hosted_network, "restart_wlan_service"))
            legacy = stack.enter_context(patch.object(manager, "_create_legacy_hotspot"))
            with self.assertRaises(HotspotError) as caught:
                manager.create_hotspot("LiteWifi-Test", "TestPass123", USB_ID, "auto")
        restart.assert_not_called()
        legacy.assert_not_called()
        self.assertIn("授权", str(caught.exception))
        self.assertFalse(manager.is_running)
        self.assertEqual(manager.lifecycle_state, hotspot.HotspotLifecycleState.STOPPED)
        self.assertEqual(FakeTetheringManager.created, [])

    def test_l13_m0_dns_failure_does_not_trigger_automatic_ics_reset_on_next_start(self):
        self.friendly[WFD4_ID]["status"] = "Disconnected"
        self.verify_band.return_value = "5"
        manager = HotspotManager()
        manager._ics_repair_pending = True
        manager._ics_preflight_done = False
        with patch.object(hotspot, "_ics_service_is_running", return_value=True) as service_check:
            try:
                manager.create_hotspot("LiteWifi-Test", "TestPass123", USB_ID, "5")
            except HotspotError:
                # M2 may reject an unverified endpoint; either way the start reached
                # the WinRT control path without resetting SharedAccess.
                pass
        self.restart_ics.assert_not_called()
        service_check.assert_not_called()
        self.assertFalse(manager.ics_preflight_repaired)
        self.assertEqual(len(FakeTetheringManager.created), 1)

    def test_l13_m0_existing_active_hotspot_is_reported_not_taken_over(self):
        self.friendly[WFD4_ID]["status"] = "Up"
        manager = HotspotManager()
        with patch.object(hosted_network, "stop_hosted_network") as stop_legacy:
            with self.assertRaisesRegex(HotspotError, "外部|已有.*热点"):
                manager.create_hotspot("LiteWifi-Test", "TestPass123", USB_ID, "5")
        self.assertEqual(FakeTetheringManager.created, [])
        self.assertEqual(FakeTetheringManager.instances, [])
        stop_legacy.assert_not_called()
        self.assertFalse(manager.is_running)
        self.assertEqual(manager.lifecycle_state, hotspot.HotspotLifecycleState.STOPPED)

    def test_l13_m1_unknown_adapter_snapshot_blocks_before_any_start_action(self):
        manager = HotspotManager()
        with patch.object(hotspot, "_query_net_adapters", return_value={}), \
             patch.object(hosted_network, "stop_hosted_network") as stop_legacy:
            with self.assertRaisesRegex(HotspotError, "无法读取网络适配器状态|无法确认"):
                manager.create_hotspot("LiteWifi-Test", "TestPass123", USB_ID, "5")
        self.assertEqual(FakeTetheringManager.created, [])
        stop_legacy.assert_not_called()
        self.assertFalse(manager.is_running)
        self.assertEqual(manager.lifecycle_state, hotspot.HotspotLifecycleState.STOPPED)

    def test_l13_m0_unverified_active_endpoint_never_becomes_running(self):
        self.friendly[WFD4_ID]["status"] = "Disconnected"
        self.verify_band.return_value = None
        manager = HotspotManager()
        with self.assertRaisesRegex(HotspotError, "无法确认|未能确认|未确认|没有.*活动"):
            manager.create_hotspot("LiteWifi-Test", "TestPass123", USB_ID, "5")
        self.assertFalse(manager.is_running)
        self.assertEqual(manager.lifecycle_state, hotspot.HotspotLifecycleState.STOPPED)
        self.assertIsNone(manager.adapter_id)

    def test_confirmed_start_records_all_three_verification_states_and_trace(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "startup.jsonl")
            manager = HotspotManager(trace_path=path)
            manager.create_hotspot("LiteWifi-Test", "TestPass123", USB_ID, "5")
            with open(path, encoding="utf-8") as stream:
                raw = stream.read()
        self.assertTrue(manager.is_running)
        self.assertIs(manager.binding_state, VerificationState.CONFIRMED)
        self.assertIs(manager.sharing_state, VerificationState.CONFIRMED)
        self.assertIs(manager.band_state, VerificationState.CONFIRMED)
        self.assertEqual(manager.actual_band, "5")
        self.verify_band.assert_called_once()
        self.observe_sharing.assert_called_once()
        record = json.loads(raw)
        self.assertEqual(record["outcome"], "success")
        self.assertEqual(record["binding_verification"], "confirmed")
        self.assertEqual(record["sharing_verification"], "confirmed")
        self.assertEqual(record["band_verification"], "confirmed")
        stages = [entry["stage"] for entry in record["stages"]]
        self.assertIn("5:verify_binding", stages)
        self.assertIn("5:verify_actual_band", stages)
        self.assertIn("5:verify_sharing", stages)
        for secret in ("LiteWifi-Test", "TestPass123", USB_ID):
            self.assertNotIn(secret, raw)

    def test_auto_band_without_measurement_is_running_but_only_band_is_unconfirmed(self):
        self.verify_band.return_value = None
        manager = HotspotManager()
        manager.create_hotspot("LiteWifi-Test", "TestPass123", USB_ID, "auto")
        self.assertTrue(manager.is_running)
        self.assertIs(manager.binding_state, VerificationState.CONFIRMED)
        self.assertIs(manager.sharing_state, VerificationState.CONFIRMED)
        self.assertIs(manager.band_state, VerificationState.UNCONFIRMED)
        self.assertEqual(manager.effective_band, "5")
        self.assertIsNone(manager.actual_band)
        self.verify_band.assert_called_once()
        self.observe_sharing.assert_called_once()

    def test_unconfirmed_sharing_fails_start_cleans_up_and_never_claims_success(self):
        self.observe_sharing.return_value = VerificationState.UNCONFIRMED
        manager = HotspotManager()
        with self.assertRaisesRegex(HotspotError, "未能确认互联网共享已生效"):
            manager.create_hotspot("LiteWifi-Test", "TestPass123", USB_ID, "5")
        self.assertFalse(manager.is_running)
        self.assertEqual(manager.lifecycle_state, hotspot.HotspotLifecycleState.STOPPED)
        self.assertIsNone(manager.binding_state)
        self.assertIsNone(manager.sharing_state)
        self.assertIsNone(manager.band_state)
        self.assertIsNone(manager.adapter_id)
        self.assertIsNone(manager.actual_band)
        self.assertEqual(len(FakeTetheringManager.created), 1)
        self.assertEqual(
            [op[0] for op in FakeTetheringManager.instances[0].operations],
            ["configure", "start", "stop"],
        )
        self.assertEqual(FakeTetheringManager.instances[0].tethering_operational_state, TetheringOperationalState.OFF)
        self.assertEqual(self.verify_band.call_count, 1)
        self.assertEqual(self.observe_sharing.call_count, 1)

    def test_measured_band_mismatch_fails_before_sharing_is_claimed_or_observed(self):
        self.verify_band.return_value = "2.4"
        manager = HotspotManager()
        with self.assertRaises(ObservedBandMismatch):
            manager.create_hotspot("LiteWifi-Test", "TestPass123", USB_ID, "5")
        self.observe_sharing.assert_not_called()
        self.assertFalse(manager.is_running)
        self.assertEqual(manager.lifecycle_state, hotspot.HotspotLifecycleState.STOPPED)
        self.assertIsNone(manager.binding_state)
        self.assertIsNone(manager.sharing_state)
        self.assertIsNone(manager.band_state)
        self.assertEqual(FakeTetheringManager.instances[0].tethering_operational_state, TetheringOperationalState.OFF)

    def test_unknown_wfd_parent_fails_binding_cleans_up_and_skips_scan_and_sharing(self):
        original_hook = FakeTetheringManager.status_hook
        def forget_parent_on_start(adapter, active):
            original_hook(adapter, active)
            if active and str(adapter.network_adapter_id).lower() == USB_ID:
                self.friendly[WFD4_ID]["parent_device_id"] = ""
        FakeTetheringManager.status_hook = forget_parent_on_start
        manager = HotspotManager()
        with self.assertRaisesRegex(HotspotError, "无法确认热点实际绑定"):
            manager.create_hotspot("LiteWifi-Test", "TestPass123", USB_ID, "5")
        self.assertEqual(
            [op[0] for op in FakeTetheringManager.instances[0].operations],
            ["configure", "start", "stop"],
        )
        self.assertEqual(FakeTetheringManager.instances[0].tethering_operational_state, TetheringOperationalState.OFF)
        self.verify_band.assert_not_called()
        self.observe_sharing.assert_not_called()
        self.assertFalse(manager.is_running)
        self.assertEqual(manager.lifecycle_state, hotspot.HotspotLifecycleState.STOPPED)
        self.assertIsNone(manager.binding_state)
        self.assertIsNone(manager.sharing_state)
        self.assertIsNone(manager.band_state)

    def test_fixed_2_4_without_measurement_fails_cleans_up_and_skips_sharing(self):
        self.verify_band.return_value = None
        manager = HotspotManager()
        with self.assertRaisesRegex(HotspotError, "无法确认热点实际频段"):
            manager.create_hotspot("LiteWifi-Test", "TestPass123", USB_ID, "2.4")
        self.verify_band.assert_called_once()
        self.observe_sharing.assert_not_called()
        self.assertEqual(
            [op[0] for op in FakeTetheringManager.instances[0].operations],
            ["configure", "start", "stop"],
        )
        self.assertEqual(FakeTetheringManager.instances[0].tethering_operational_state, TetheringOperationalState.OFF)
        self.assertFalse(manager.is_running)
        self.assertEqual(manager.lifecycle_state, hotspot.HotspotLifecycleState.STOPPED)
        self.assertIsNone(manager.binding_state)
        self.assertIsNone(manager.sharing_state)
        self.assertIsNone(manager.band_state)

    def test_stopping_confirmed_hotspot_clears_all_verification_states(self):
        manager = HotspotManager()
        manager.create_hotspot("LiteWifi-Test", "TestPass123", USB_ID, "5")
        self.assertIsNotNone(manager.binding_state)
        self.assertIsNotNone(manager.sharing_state)
        self.assertIsNotNone(manager.band_state)
        manager.stop_hotspot()
        self.assertFalse(manager.is_running)
        self.assertEqual(manager.lifecycle_state, hotspot.HotspotLifecycleState.STOPPED)
        self.assertIsNone(manager.binding_state)
        self.assertIsNone(manager.sharing_state)
        self.assertIsNone(manager.band_state)

    def test_l13_m0_failed_driver_rollback_is_not_reported_as_restored(self):
        entry = hotspot._ChannelModeEntry("0015", 1, 1)
        manager = HotspotManager()
        with ExitStack() as stack:
            stack.enter_context(patch.object(hotspot, "_prepare_driver_band", self.real_prepare_driver_band))
            stack.enter_context(patch.object(hotspot, "_query_net_adapters", return_value=healthy_inventory(self.friendly)))
            stack.enter_context(patch.object(hotspot, "_find_channel_mode_entry", return_value=entry))
            write = stack.enter_context(patch.object(hotspot, "_write_channel_mode", side_effect=[None, OSError("拒绝写入")]))
            restart = stack.enter_context(patch.object(hotspot, "_restart_net_adapter", side_effect=HotspotError("重启失败")))
            with self.assertRaises(HotspotError) as caught:
                manager.create_hotspot("LiteWifi-Test", "TestPass123", USB_ID, "5")
        message = str(caught.exception)
        self.assertNotIn("已写回原驱动模式值", message)
        self.assertRegex(message, "未.*写回|写回.*失败|恢复.*失败|尚未恢复|未能恢复")
        self.assertEqual(write.call_count, 2)
        restart.assert_called_once_with(USB_ID)
        self.assertEqual(manager.driver_repair_budget.used, 1)
        self.assertFalse(manager.is_running)

    def test_l13_m0_fixed_band_requires_actual_measurement(self):
        for requested in ("5", "2.4"):
            with self.subTest(requested=requested):
                with self.assertRaisesRegex(HotspotError, "无法确认|未能确认|未确认|无法验证|未能验证|没有.*扫描|无法.*实测|未能.*实测"):
                    hotspot._check_observed_band(requested, None)


    def _pending_recovery_record(self, **overrides):
        values = {
            "kind": recovery.KIND_CHANNEL_MODE, "adapter_guid": USB_ID, "registry_subkey": "0015",
            "original_exists": True, "original_value": 1, "original_value_type": 1,
            "intended_value": 2, "intended_value_type": 1,
        }
        values.update(overrides)
        record = recovery.new_recovery_record(**values)
        recovery.RecoveryRecordStore(self.recovery_path).upsert(record)
        return record

    def test_l13_m3_corrupt_recovery_record_blocks_start_before_any_device_action(self):
        os.makedirs(os.path.dirname(self.recovery_path), exist_ok=True)
        with open(self.recovery_path, "w", encoding="utf-8") as stream:
            stream.write("{broken")
        manager = HotspotManager()
        with patch.object(hotspot, "_write_channel_mode") as write, patch.object(hotspot, "_restart_net_adapter") as restart:
            with self.assertRaisesRegex(HotspotError, "无法读取未完成的驱动恢复记录"):
                manager.create_hotspot("LiteWifi-Test", "TestPass123", USB_ID, "5")
        write.assert_not_called()
        restart.assert_not_called()
        self.assertEqual(FakeTetheringManager.created, [])
        self.assertEqual(manager.lifecycle_state, hotspot.HotspotLifecycleState.STOPPED)
        with open(self.recovery_path, encoding="utf-8") as stream:
            self.assertEqual(stream.read(), "{broken")

    def test_l13_m3_pending_channel_mode_is_restored_before_start_and_record_resolved(self):
        record = self._pending_recovery_record()
        manager = HotspotManager()
        laps = []
        trace = SimpleNamespace(lap=lambda name: laps.append(name))
        current = hotspot._ChannelModeEntry("0015", 2, 1)
        original = hotspot._ChannelModeEntry("0015", 1, 1)
        with patch.object(hotspot, "_find_channel_mode_entry", side_effect=[current, original]) as find, \
                patch.object(hotspot, "_write_channel_mode") as write, \
                patch.object(hotspot, "_restart_net_adapter") as restart:
            restored = manager._recover_pending_driver_records(
                USB_ID, healthy_inventory(self.friendly), trace
            )
        self.assertTrue(restored)
        self.assertEqual(find.call_count, 2)
        write.assert_called_once_with(current, 1)
        restart.assert_called_once_with(USB_ID)
        self.assertEqual(recovery.RecoveryRecordStore(self.recovery_path).load(), ())
        self.assertEqual(laps, ["recover_driver_record"])
        self.assertNotIn("TestPass123", str(record.to_dict()))

    def test_l13_m3_mismatched_channel_mode_keeps_record_and_never_overwrites(self):
        record = self._pending_recovery_record()
        manager = HotspotManager()
        trace = SimpleNamespace(lap=lambda name: None)
        unexpected = hotspot._ChannelModeEntry("0015", 3, 1)
        with patch.object(hotspot, "_find_channel_mode_entry", return_value=unexpected), \
                patch.object(hotspot, "_write_channel_mode") as write, \
                patch.object(hotspot, "_restart_net_adapter") as restart:
            with self.assertRaisesRegex(HotspotError, "不一致"):
                manager._recover_pending_driver_records(USB_ID, healthy_inventory(self.friendly), trace)
        write.assert_not_called()
        restart.assert_not_called()
        self.assertEqual(recovery.RecoveryRecordStore(self.recovery_path).load(), (record,))

    def test_l13_m3_unhealthy_adapter_does_not_auto_recover_pending_driver_record(self):
        record = self._pending_recovery_record()
        self.friendly[USB_ID]["mac_address"] = "00-00-00-00-00-00"
        manager = HotspotManager()
        trace = SimpleNamespace(lap=lambda name: None)
        with patch.object(hotspot, "_find_channel_mode_entry") as find, \
                patch.object(hotspot, "_write_channel_mode") as write, \
                patch.object(hotspot, "_restart_net_adapter") as restart:
            with self.assertRaisesRegex(HotspotError, "不适合自动恢复"):
                manager._recover_pending_driver_records(USB_ID, healthy_inventory(self.friendly), trace)
        find.assert_not_called()
        write.assert_not_called()
        restart.assert_not_called()
        self.assertEqual(recovery.RecoveryRecordStore(self.recovery_path).load(), (record,))

    def test_l13_m3_pending_network_address_is_removed_and_reloaded_to_restore(self):
        record = self._pending_recovery_record(
            kind=recovery.KIND_NETWORK_ADDRESS,
            original_exists=False, original_value=None, original_value_type=None,
            intended_value="021A2B3C4D5E",
        )
        manager = HotspotManager()
        laps = []
        trace = SimpleNamespace(lap=lambda name: laps.append(name))
        written = hotspot._AdapterMacBackup(USB_ID, "0015", True, "021A2B3C4D5E", 1)
        original = hotspot._AdapterMacBackup(USB_ID, "0015", False)
        with patch.object(hotspot, "_find_adapter_driver_subkey", return_value="0015"), \
                patch.object(hotspot, "_read_network_address_backup", side_effect=[written, original]) as read, \
                patch.object(hotspot, "_delete_network_address_value") as delete, \
                patch.object(hotspot, "_restart_net_adapter") as restart:
            restored = manager._recover_pending_driver_records(
                USB_ID, healthy_inventory(self.friendly), trace
            )
        self.assertTrue(restored)
        self.assertEqual(read.call_count, 2)
        delete.assert_called_once_with("0015")
        restart.assert_called_once_with(USB_ID)
        self.assertEqual(recovery.RecoveryRecordStore(self.recovery_path).load(), ())
        self.assertEqual(laps, ["recover_driver_record"])
        self.assertEqual(record.kind, recovery.KIND_NETWORK_ADDRESS)

    def test_l13_m3_pending_channel_mode_with_original_value_still_reloads_before_resolving(self):
        record = self._pending_recovery_record()
        manager = HotspotManager()
        laps = []
        trace = SimpleNamespace(lap=lambda name: laps.append(name))
        original = hotspot._ChannelModeEntry("0015", 1, 1)
        with patch.object(hotspot, "_find_channel_mode_entry", return_value=original), \
                patch.object(hotspot, "_write_channel_mode") as write, \
                patch.object(hotspot, "_restart_net_adapter") as restart:
            restored = manager._recover_pending_driver_records(
                USB_ID, healthy_inventory(self.friendly), trace
            )
        self.assertTrue(restored)
        write.assert_not_called()
        restart.assert_called_once_with(USB_ID)
        self.assertEqual(recovery.RecoveryRecordStore(self.recovery_path).load(), ())
        self.assertEqual(laps, ["recover_driver_record"])
        self.assertEqual(record.kind, recovery.KIND_CHANNEL_MODE)

    def test_l13_m3_pending_channel_mode_reload_failure_keeps_record(self):
        record = self._pending_recovery_record()
        manager = HotspotManager()
        trace = SimpleNamespace(lap=lambda name: None)
        original = hotspot._ChannelModeEntry("0015", 1, 1)
        with patch.object(hotspot, "_find_channel_mode_entry", return_value=original), \
                patch.object(hotspot, "_write_channel_mode") as write, \
                patch.object(hotspot, "_restart_net_adapter", side_effect=HotspotError("重启失败")) as restart:
            with self.assertRaises(HotspotError) as caught:
                manager._recover_pending_driver_records(USB_ID, healthy_inventory(self.friendly), trace)
        self.assertIn("重新加载网卡失败", str(caught.exception))
        self.assertIn("恢复记录已保留", str(caught.exception))
        write.assert_not_called()
        restart.assert_called_once_with(USB_ID)
        self.assertEqual(recovery.RecoveryRecordStore(self.recovery_path).load(), (record,))

    def test_l13_m3_pending_network_address_with_original_value_still_reloads_before_resolving(self):
        record = self._pending_recovery_record(
            kind=recovery.KIND_NETWORK_ADDRESS,
            original_exists=False, original_value=None, original_value_type=None,
            intended_value="021A2B3C4D5E",
        )
        manager = HotspotManager()
        laps = []
        trace = SimpleNamespace(lap=lambda name: laps.append(name))
        original = hotspot._AdapterMacBackup(USB_ID, "0015", False)
        with patch.object(hotspot, "_find_adapter_driver_subkey", return_value="0015"), \
                patch.object(hotspot, "_read_network_address_backup", return_value=original) as read, \
                patch.object(hotspot, "_delete_network_address_value") as delete, \
                patch.object(hotspot, "_restart_net_adapter") as restart:
            restored = manager._recover_pending_driver_records(
                USB_ID, healthy_inventory(self.friendly), trace
            )
        self.assertTrue(restored)
        read.assert_called_once_with(USB_ID, "0015")
        delete.assert_not_called()
        restart.assert_called_once_with(USB_ID)
        self.assertEqual(recovery.RecoveryRecordStore(self.recovery_path).load(), ())
        self.assertEqual(laps, ["recover_driver_record"])
        self.assertEqual(record.kind, recovery.KIND_NETWORK_ADDRESS)

    def test_l13_m3_pending_network_address_reload_failure_keeps_record(self):
        record = self._pending_recovery_record(
            kind=recovery.KIND_NETWORK_ADDRESS,
            original_exists=False, original_value=None, original_value_type=None,
            intended_value="021A2B3C4D5E",
        )
        manager = HotspotManager()
        trace = SimpleNamespace(lap=lambda name: None)
        original = hotspot._AdapterMacBackup(USB_ID, "0015", False)
        with patch.object(hotspot, "_find_adapter_driver_subkey", return_value="0015"), \
                patch.object(hotspot, "_read_network_address_backup", return_value=original), \
                patch.object(hotspot, "_delete_network_address_value") as delete, \
                patch.object(hotspot, "_restart_net_adapter", side_effect=HotspotError("重启失败")) as restart:
            with self.assertRaises(HotspotError) as caught:
                manager._recover_pending_driver_records(USB_ID, healthy_inventory(self.friendly), trace)
        self.assertIn("重新加载网卡失败", str(caught.exception))
        self.assertIn("恢复记录已保留", str(caught.exception))
        delete.assert_not_called()
        restart.assert_called_once_with(USB_ID)
        self.assertEqual(recovery.RecoveryRecordStore(self.recovery_path).load(), (record,))


class LegacyHotspotTests(unittest.TestCase):
    HOSTED_ID = "0a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"
    SSID = "LegacyHotspot"
    SSID_24 = "LegacyHotspot-2.4"
    PASSPHRASE = "LegacyPass123"

    def setUp(self):
        self.manager = HotspotManager()
        self.profile = SimpleNamespace(
            network_adapter=SimpleNamespace(network_adapter_id=uuid.UUID(INTEL_ID))
        )
        self.runtime = SimpleNamespace(
            NetworkInformation=SimpleNamespace(get_internet_connection_profile=lambda: self.profile)
        )
        self.available = {USB_ID: object(), INTEL_ID: object()}
        self.friendly = {
            USB_ID: {"name": "WLAN 2", "description": "802.11ac Wireless LAN Card", "status": "Disconnected"},
            INTEL_ID: {"name": "WLAN", "description": "Intel(R) Wi-Fi 6 AX200 160MHz", "status": "Up"},
        }
        self.events = []
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(patch.object(hotspot, "_LEGACY_HOSTED_NETWORK_ENABLED", True))
        self.recovery_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.recovery_dir.cleanup)
        self.stack.enter_context(patch.object(
            hotspot, "_recovery_records_path", return_value=os.path.join(self.recovery_dir.name, "records.json"),
        ))

        def patch_attr(target, name, **kwargs):
            return self.stack.enter_context(patch.object(target, name, **kwargs))

        def record(name, result=None):
            def action(*args):
                self.events.append((name,) + args)
                return result
            return action

        patch_attr(hotspot, "_query_net_adapters", return_value=self.friendly)
        patch_attr(hotspot, "_hosted_virtual_adapter_guid", return_value=None)
        patch_attr(hotspot, "_wait_for_hosted_virtual_adapter", return_value=self.HOSTED_ID)
        patch_attr(hotspot, "_wait_for_hosted_virtual_adapter_stopped", return_value=None)
        patch_attr(hotspot, "_wait_for_legacy_uplink")
        self.verify = patch_attr(hotspot, "_verify_actual_band", return_value="2.4")
        self.disable = patch_attr(hosted_network, "disable_adapter", side_effect=record("disable"))
        self.enable = patch_attr(hosted_network, "enable_adapter", side_effect=record("enable"))
        self.set_hosted = patch_attr(hosted_network, "set_hosted_network", side_effect=record("set"))
        self.start_hosted = patch_attr(hosted_network, "start_hosted_network", side_effect=record("start"))
        self.stop_hosted = patch_attr(hosted_network, "stop_hosted_network", return_value=0)
        self.bind = patch_attr(hosted_network, "bind_ics", side_effect=record("bind"))
        self.unbind = patch_attr(hosted_network, "unbind_ics")

    def _launch(self, band_key="auto", alt_ssid=SSID_24):
        return self.manager._create_legacy_hotspot(
            self.runtime, self.profile, self.available, self.friendly,
            USB_ID, INTEL_ID, INTEL_ID, self.SSID, alt_ssid, band_key, self.PASSPHRASE,
        )

    def test_start_binds_ics_and_stop_releases_it_in_order(self):
        self._launch()
        self.assertEqual(self.events, [
            ("disable", INTEL_ID),
            ("set", self.SSID_24, self.PASSPHRASE),
            ("start",),
            ("enable", INTEL_ID),
            ("bind", INTEL_ID, self.HOSTED_ID),
        ])
        self.disable.assert_called_once_with(INTEL_ID)
        self.enable.assert_called_once_with(INTEL_ID)
        self.verify.assert_called_once_with(self.SSID_24, INTEL_ID)
        self.assertTrue(self.manager.is_running)
        self.assertTrue(self.manager.legacy_mode)
        self.assertIs(self.manager.binding_state, VerificationState.UNCONFIRMED)
        self.assertIs(self.manager.sharing_state, VerificationState.CONFIRMED)
        self.assertIs(self.manager.band_state, VerificationState.CONFIRMED)
        self.assertEqual(self.manager.ssid, self.SSID_24)
        self.assertEqual(self.manager.effective_band, "2.4")
        self.assertEqual(self.manager.actual_band, "2.4")
        self.assertIsNone(self.manager.fallback_from)
        self.assertEqual(self.manager._legacy_session.hosted_adapter_id, self.HOSTED_ID)
        self.assertTrue(self.manager._legacy_session.ics_bound)
        self.assertEqual(self.manager._legacy_session.disabled_adapters, ())

        self.manager.stop_hotspot()
        self.unbind.assert_called_once_with([self.HOSTED_ID, INTEL_ID])
        self.stop_hosted.assert_called_once_with()
        self.assertFalse(self.manager.is_running)
        self.assertFalse(self.manager.legacy_mode)
        self.assertIsNone(self.manager._legacy_session)
        self.assertIsNone(self.manager.adapter_id)
        self.assertIsNone(self.manager.ssid)
        self.assertIsNone(self.manager.band)
        self.assertIsNone(self.manager.actual_band)
        self.assertIsNone(self.manager.effective_band)
        self.assertIsNone(self.manager.binding_state)
        self.assertIsNone(self.manager.sharing_state)
        self.assertIsNone(self.manager.band_state)

    def test_legacy_auto_without_beacon_is_running_with_unconfirmed_band_only(self):
        self.verify.return_value = None
        self._launch(band_key="auto")
        self.assertTrue(self.manager.is_running)
        self.assertIs(self.manager.binding_state, VerificationState.UNCONFIRMED)
        self.assertIs(self.manager.sharing_state, VerificationState.CONFIRMED)
        self.assertIs(self.manager.band_state, VerificationState.UNCONFIRMED)
        self.assertEqual(self.manager.effective_band, "2.4")
        self.assertIsNone(self.manager.actual_band)
        self.verify.assert_called_once_with(self.SSID_24, INTEL_ID)

    def test_legacy_fixed_2_4_without_beacon_fails_and_cleans_up(self):
        self.verify.return_value = None
        with self.assertRaisesRegex(HotspotError, "无法确认热点实际频段"):
            self._launch(band_key="2.4")
        self.verify.assert_called_once_with(self.SSID_24, INTEL_ID)
        self.unbind.assert_called_once_with([self.HOSTED_ID, INTEL_ID])
        self.stop_hosted.assert_called_once_with()
        self.enable.assert_called_once_with(INTEL_ID)
        self.assertFalse(self.manager.is_running)
        self.assertFalse(self.manager.pending_cleanup)
        # 私有方法由公共入口驱动时负责回到 STOPPED；这里只核对资源已释放。
        self.assertIsNone(self.manager.binding_state)
        self.assertIsNone(self.manager.sharing_state)
        self.assertIsNone(self.manager.band_state)
        self.assertIsNone(self.manager._legacy_session)

    def _use_public_legacy_runtime(self):
        self.runtime = SimpleNamespace(
            AsyncStatus=AsyncStatus,
            TetheringCapability=TetheringCapability,
            NetworkInformation=SimpleNamespace(get_internet_connection_profile=lambda: self.profile),
            NetworkOperatorTetheringManager=SimpleNamespace(
                get_tethering_capability_from_connection_profile=lambda profile: TetheringCapability.ENABLED
            ),
            WiFiAdapter=SimpleNamespace(
                find_all_adapters_async=lambda: FakeOperation([wifi_adapter(USB_ID), wifi_adapter(INTEL_ID)])
            ),
        )
        self.stack.enter_context(patch.object(hotspot, "_runtime", self.runtime))
        self.stack.enter_context(patch.object(hotspot, "_is_legacy_only_adapter", return_value=True))

    def test_public_legacy_fixed_2_4_without_beacon_ends_stopped_and_releases_resources(self):
        self._use_public_legacy_runtime()
        self.verify.return_value = None
        with self.assertRaisesRegex(HotspotError, "无法确认热点实际频段"):
            self.manager.create_hotspot(
                self.SSID, self.PASSPHRASE, USB_ID, "2.4", ssid_24=self.SSID_24
            )
        self.verify.assert_called_once_with(self.SSID_24, INTEL_ID)
        self.unbind.assert_called_once_with([self.HOSTED_ID, INTEL_ID])
        self.stop_hosted.assert_called_once_with()
        self.enable.assert_called_once_with(INTEL_ID)
        self.assertFalse(self.manager.is_running)
        self.assertFalse(self.manager.pending_cleanup)
        self.assertEqual(self.manager.lifecycle_state, hotspot.HotspotLifecycleState.STOPPED)
        self.assertIsNone(self.manager.binding_state)
        self.assertIsNone(self.manager.sharing_state)
        self.assertIsNone(self.manager.band_state)
        self.assertIsNone(self.manager._legacy_session)

    def test_public_legacy_start_trace_reports_binding_unconfirmed_and_measured_band(self):
        self._use_public_legacy_runtime()
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "startup.jsonl")
            self.manager = HotspotManager(trace_path=path)
            self.manager.create_hotspot(
                self.SSID, self.PASSPHRASE, USB_ID, "2.4", ssid_24=self.SSID_24
            )
            with open(path, encoding="utf-8") as stream:
                raw = stream.read()
        self.assertTrue(self.manager.is_running)
        self.assertTrue(self.manager.legacy_mode)
        self.assertIs(self.manager.binding_state, VerificationState.UNCONFIRMED)
        self.assertIs(self.manager.sharing_state, VerificationState.CONFIRMED)
        self.assertIs(self.manager.band_state, VerificationState.CONFIRMED)
        record = json.loads(raw)
        self.assertEqual(record["outcome"], "success")
        self.assertEqual(record["mode"], "legacy")
        self.assertEqual(record["binding_verification"], "unconfirmed")
        self.assertEqual(record["sharing_verification"], "confirmed")
        self.assertEqual(record["band_verification"], "confirmed")
        for secret in (self.SSID, self.SSID_24, self.PASSPHRASE, USB_ID):
            self.assertNotIn(secret, raw)

    def test_fixed_5ghz_is_rejected_without_touching_hardware(self):
        with self.assertRaisesRegex(HotspotError, "只支持 2.4 GHz"):
            self._launch(band_key="5")
        self.assertEqual(self.events, [])
        self.verify.assert_not_called()
        self.assertFalse(self.manager.is_running)

    def test_unset_band_uses_primary_ssid(self):
        self._launch(band_key=None)
        self.assertEqual(self.manager.ssid, self.SSID)
        self.verify.assert_called_once_with(self.SSID, INTEL_ID)

    def test_configuration_failure_stops_before_start_and_restores_uplink(self):
        self.set_hosted.side_effect = hosted_network.HostedNetworkError("模拟配置失败")
        with self.assertRaisesRegex(HotspotError, "模拟配置失败"):
            self._launch()
        self.start_hosted.assert_not_called()
        self.enable.assert_called_once_with(INTEL_ID)
        self.stop_hosted.assert_not_called()
        self.assertFalse(self.manager.is_running)
        self.assertFalse(self.manager.pending_cleanup)
        self.assertIsNone(self.manager._legacy_session)

    def test_failed_bind_is_rolled_back_by_unbinding_and_stopping(self):
        self.bind.side_effect = hosted_network.HostedNetworkError("模拟拒绝绑定")
        with self.assertRaisesRegex(HotspotError, "模拟拒绝绑定"):
            self._launch()
        self.unbind.assert_called_once_with([self.HOSTED_ID, INTEL_ID])
        self.stop_hosted.assert_called_once()
        self.enable.assert_called_once_with(INTEL_ID)
        self.assertFalse(self.manager.is_running)
        self.assertIsNone(self.manager._legacy_session)

    def test_failed_restore_keeps_retry_state_and_second_close_cleans_remaining(self):
        self.start_hosted.side_effect = hosted_network.HostedNetworkError("模拟启动失败")
        self.enable.side_effect = [
            hosted_network.HostedNetworkError("模拟恢复网卡失败"), None,
        ]
        with self.assertRaisesRegex(HotspotError, r"模拟启动失败[\s\S]*此外[\s\S]*关闭热点"):
            self._launch()
        self.assertTrue(self.manager.is_running)
        self.assertTrue(self.manager.pending_cleanup)
        self.assertTrue(self.manager.legacy_mode)
        self.assertEqual(self.manager._legacy_session.disabled_adapters, (INTEL_ID,))
        # start 抛错后清理已确认承载网络停止，只剩网卡恢复失败需要重试。
        self.assertFalse(self.manager._legacy_session.hosted_running)
        self.assertFalse(self.manager._legacy_session.ics_bound)
        self.enable.assert_called_once_with(INTEL_ID)
        self.stop_hosted.assert_called_once()

        self.manager.stop_hotspot()
        self.assertEqual(self.enable.call_count, 2)
        self.assertEqual(self.stop_hosted.call_count, 1)
        self.assertFalse(self.manager.is_running)
        self.assertFalse(self.manager.pending_cleanup)
        self.assertFalse(self.manager.legacy_mode)
        self.assertIsNone(self.manager._legacy_session)


    def test_l13_m0_existing_legacy_hosted_hotspot_is_not_stopped(self):
        with patch.object(hotspot, "_hosted_virtual_adapter_guid", return_value="existing-hosted"):
            with self.assertRaisesRegex(HotspotError, "旧式|外部|已有"):
                self._launch()
        self.stop_hosted.assert_not_called()
        self.assertEqual(self.events, [])
        self.assertFalse(self.manager.is_running)

    def test_l13_m0_legacy_cleanup_exception_keeps_cleanup_pending(self):
        self.bind.side_effect = hosted_network.HostedNetworkError("模拟绑定失败")
        self.stop_hosted.side_effect = hosted_network.HostedNetworkError("模拟停止失败")
        with self.assertRaises(Exception) as caught:
            self._launch()
        self.assertIn("请再点击一次“关闭热点”", str(caught.exception))
        self.assertTrue(self.manager.pending_cleanup)
        self.assertEqual(self.manager.lifecycle_state, hotspot.HotspotLifecycleState.CLEANUP_PENDING)
        self.assertTrue(self.manager.legacy_mode)
        self.assertIsNotNone(self.manager._legacy_session)


    def test_l13_m3_legacy_stop_failure_can_retry_cleanup_and_finish_stopped(self):
        self.bind.side_effect = hosted_network.HostedNetworkError("模拟绑定失败")
        self.stop_hosted.side_effect = [hosted_network.HostedNetworkError("模拟停止失败"), 0]
        with self.assertRaisesRegex(Exception, "请再点击一次“关闭热点”"):
            self._launch()
        self.assertEqual(self.manager.lifecycle_state, hotspot.HotspotLifecycleState.CLEANUP_PENDING)
        self.assertTrue(self.manager.pending_cleanup)
        self.assertTrue(self.manager.legacy_mode)
        self.stop_hosted.assert_called_once_with()
        self.enable.assert_called_once_with(INTEL_ID)

        self.manager.stop_hotspot()
        self.assertEqual(self.stop_hosted.call_count, 2)
        self.assertEqual(self.enable.call_count, 1)
        self.assertFalse(self.manager.is_running)
        self.assertFalse(self.manager.pending_cleanup)
        self.assertFalse(self.manager.legacy_mode)
        self.assertIsNone(self.manager._legacy_session)
        self.assertEqual(self.manager.lifecycle_state, hotspot.HotspotLifecycleState.STOPPED)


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


class LegacyHostedDisabledByDefaultTests(unittest.TestCase):
    def test_default_is_disabled_and_launch_refuses_before_any_system_action(self):
        self.assertFalse(hotspot._LEGACY_HOSTED_NETWORK_ENABLED)
        manager = HotspotManager()
        with patch.object(hotspot, "_query_net_adapters") as query, \
             patch.object(hosted_network, "set_hosted_network") as configure, \
             patch.object(hosted_network, "bind_ics") as bind, \
             patch.object(hosted_network, "disable_adapter") as disable:
            with self.assertRaisesRegex(HotspotError, "旧式承载网络兼容模式默认停用"):
                manager._create_legacy_hotspot(
                    None, None, {}, {}, USB_ID, INTEL_ID, None, "Legacy", None, "2.4", "LegacyPass123",
                )
        query.assert_not_called()
        configure.assert_not_called()
        bind.assert_not_called()
        disable.assert_not_called()
        self.assertEqual(manager.lifecycle_state, HotspotLifecycleState.STOPPED)
        self.assertFalse(manager.is_running)
        self.assertFalse(manager.legacy_mode)


class DriverMacPolicyTests(unittest.TestCase):
    """模拟注册表与驱动边界；测试不读写真实 NetworkAddress，不重启真实网卡。"""

    def setUp(self):
        self.recovery_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.recovery_dir.cleanup)
        self.recovery_path = os.path.join(self.recovery_dir.name, "records.json")
        recovery_path_patcher = patch.object(hotspot, "_recovery_records_path", return_value=self.recovery_path)
        recovery_path_patcher.start()
        self.addCleanup(recovery_path_patcher.stop)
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
        self.read.return_value = backup
        hotspot._restore_driver_mac(backup)
        self.write.assert_called_once_with(self.subkey, 1, "AABBCCDDEEFF")
        self.delete.assert_not_called()
        self.restart.assert_called_once_with(USB_ID)

    def test_restore_delete_failure_keeps_actionable_error_and_does_not_restart(self):
        self.delete.side_effect = PermissionError("denied")
        with self.assertRaisesRegex(HotspotError, "还原所选热点网卡原来的 MAC 驱动参数失败"):
            hotspot._restore_driver_mac(self.backup)
        self.restart.assert_not_called()

    def test_l13_m3_mac_change_refuses_to_write_when_recovery_record_cannot_be_saved(self):
        with open(os.path.join(self.recovery_dir.name, "records.json"), "w", encoding="utf-8") as stream:
            stream.write("{broken")
        with self.assertRaisesRegex(HotspotError, "无法在修改网卡驱动参数前安全保存恢复记录"):
            hotspot._prepare_driver_mac(USB_ID, "02:1A:2B:3C:4D:5E")
        self.write.assert_not_called()
        self.delete.assert_not_called()
        self.restart.assert_not_called()

    def test_l13_m3_mac_record_is_on_disk_before_restart_and_removed_only_after_restore(self):
        observed = {}
        def restart_hook(guid):
            observed["records"] = recovery.RecoveryRecordStore(self.recovery_path).load()
        self.restart.side_effect = restart_hook
        backup = hotspot._prepare_driver_mac(USB_ID, "02:1A:2B:3C:4D:5E")
        records = observed["records"]
        self.assertEqual(len(records), 1)
        record = records[0]
        self.assertEqual(record.kind, recovery.KIND_NETWORK_ADDRESS)
        self.assertFalse(record.original_exists)
        self.assertEqual(record.intended_value, "021A2B3C4D5E")
        self.assertEqual(record.intended_value_type, 1)
        self.assertEqual(recovery.RecoveryRecordStore(self.recovery_path).load(), (record,))

        self.restart.side_effect = None
        self.read.return_value = backup
        hotspot._restore_driver_mac(backup)
        self.delete.assert_called_once_with(self.subkey)
        self.assertEqual(recovery.RecoveryRecordStore(self.recovery_path).load(), ())

    def test_l13_m3_mac_restore_readback_mismatch_keeps_record(self):
        backup = hotspot._prepare_driver_mac(USB_ID, "02:1A:2B:3C:4D:5E")
        record = recovery.RecoveryRecordStore(self.recovery_path).load()[0]
        self.restart.reset_mock()
        self.read.return_value = hotspot._AdapterMacBackup(USB_ID, self.subkey, True, "DEADBEEFCAFE", 1)
        with self.assertRaisesRegex(HotspotError, "回读校验未通过[\\s\\S]*恢复记录已保留"):
            hotspot._restore_driver_mac(backup)
        self.restart.assert_not_called()
        self.assertEqual(recovery.RecoveryRecordStore(self.recovery_path).load(), (record,))

    def test_l13_m3_mac_restore_reload_failure_keeps_record(self):
        backup = hotspot._prepare_driver_mac(USB_ID, "02:1A:2B:3C:4D:5E")
        record = recovery.RecoveryRecordStore(self.recovery_path).load()[0]
        self.read.return_value = backup
        self.restart.side_effect = HotspotError("重启失败")
        with self.assertRaisesRegex(HotspotError, "恢复记录已保留"):
            hotspot._restore_driver_mac(backup)
        self.assertEqual(recovery.RecoveryRecordStore(self.recovery_path).load(), (record,))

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
        self.recovery_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.recovery_dir.cleanup)
        self.recovery_path = os.path.join(self.recovery_dir.name, "records.json")
        recovery_path_patcher = patch.object(hotspot, "_recovery_records_path", return_value=self.recovery_path)
        recovery_path_patcher.start()
        self.addCleanup(recovery_path_patcher.stop)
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

    def test_fixed_band_with_matching_mode_does_not_write_or_restart(self):
        # 值已正确时，反复启动也不应写入注册表或重启网卡，避免无谓断网和驱动重置。
        cases = (("5", 2), ("2.4", 1), ("5", 2), ("2.4", 1))
        for key, mode in cases:
            for attempt in range(2):
                with self.subTest(key=key, mode=mode, attempt=attempt):
                    self.find.return_value = hotspot._ChannelModeEntry("0015", mode, 1)
                    self.write.reset_mock()
                    self.restart.reset_mock()
                    policy = hotspot._prepare_driver_band(USB_ID, key)
                    self.assertEqual(policy, DriverBandPolicy(True, False, mode, mode))
                    self.write.assert_not_called()
                    self.restart.assert_not_called()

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

    def test_force_reload_with_matching_mode_restarts_without_writing(self):
        entry = hotspot._ChannelModeEntry("0015", 2, 1)
        self.find.return_value = entry
        policy = hotspot._prepare_driver_band(USB_ID, "5", force_reload=True)
        self.assertEqual(policy, DriverBandPolicy(True, True, 2, 2))
        self.write.assert_not_called()
        self.restart.assert_called_once_with(USB_ID)

    def test_force_reload_without_channel_mode_or_band_is_noop(self):
        for key, entry in (("5", None), (None, self.entry), ("auto", self.entry)):
            with self.subTest(key=key, entry=entry):
                self.find.return_value = entry
                self.find.reset_mock()
                self.write.reset_mock()
                self.restart.reset_mock()
                self.assertEqual(
                    hotspot._prepare_driver_band(USB_ID, key, force_reload=True), DriverBandPolicy()
                )
                if key is None or key == "auto":
                    self.find.assert_not_called()
                self.write.assert_not_called()
                self.restart.assert_not_called()

    def test_force_reload_failure_propagates_without_writing(self):
        entry = hotspot._ChannelModeEntry("0015", 2, 1)
        self.find.return_value = entry
        self.restart.side_effect = HotspotError("重新加载失败")
        with self.assertRaisesRegex(HotspotError, "重新加载失败"):
            hotspot._prepare_driver_band(USB_ID, "5", force_reload=True)
        self.write.assert_not_called()
        self.restart.assert_called_once_with(USB_ID)

    def test_restart_failure_restores_previous_driver_value(self):
        self.restart.side_effect = [HotspotError("重启失败"), None]
        with self.assertRaisesRegex(HotspotError, "已尝试恢复原驱动模式"):
            hotspot._prepare_driver_band(USB_ID, "5")
        self.assertEqual(self.write.call_args_list, [((self.entry, 2),), ((self.entry, 1),)])
        self.assertEqual(self.restart.call_count, 2)
        self.assertEqual(recovery.RecoveryRecordStore(self.recovery_path).load(), ())

    def test_l13_m3_band_change_refuses_to_write_when_recovery_record_cannot_be_saved(self):
        path = os.path.join(self.recovery_dir.name, "records.json")
        with open(path, "w", encoding="utf-8") as stream:
            stream.write("{broken")
        with self.assertRaisesRegex(HotspotError, "无法在修改网卡驱动参数前安全保存恢复记录"):
            hotspot._prepare_driver_band(USB_ID, "5")
        self.write.assert_not_called()
        self.restart.assert_not_called()
        with open(path, encoding="utf-8") as stream:
            self.assertEqual(stream.read(), "{broken")

    def test_l13_m3_band_record_is_on_disk_before_restart_and_retained_for_caller_to_resolve(self):
        observed = {}
        def restart_hook(guid):
            observed["records"] = recovery.RecoveryRecordStore(self.recovery_path).load()
        self.restart.side_effect = restart_hook
        policy = hotspot._prepare_driver_band(USB_ID, "5")
        records = observed["records"]
        self.assertEqual(len(records), 1)
        record = records[0]
        self.assertEqual(record.kind, recovery.KIND_CHANNEL_MODE)
        self.assertTrue(record.original_exists)
        self.assertEqual((record.original_value, record.original_value_type), (1, 1))
        self.assertEqual((record.intended_value, record.intended_value_type), (2, 1))
        self.assertEqual(record.registry_subkey, "0015")
        self.assertEqual(policy.recovery_id, record.id)
        self.assertTrue(policy.changed)
        self.write.assert_called_once_with(self.entry, 2)
        self.restart.assert_called_once_with(USB_ID)
        # 记录由启动成功后的协调路径解决；单次修复函数不得提前删除恢复凭据。
        self.assertEqual(recovery.RecoveryRecordStore(self.recovery_path).load(), (record,))

    def test_l13_m3_band_write_failure_keeps_record_and_does_not_restart(self):
        self.write.side_effect = PermissionError("access denied")
        with self.assertRaisesRegex(HotspotError, "恢复记录已保留"):
            hotspot._prepare_driver_band(USB_ID, "5")
        self.restart.assert_not_called()
        records = recovery.RecoveryRecordStore(self.recovery_path).load()
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0].kind, recovery.KIND_CHANNEL_MODE)
        self.assertEqual(records[0].intended_value, 2)


class ChannelModePropertyWriterTests(unittest.TestCase):
    """ChannelMode 必须经 Windows 高级属性接口写入；仅改注册表不会让老驱动切换频段。"""

    def setUp(self):
        self.entry = hotspot._ChannelModeEntry("0015", 1, 1, USB_ID)

    def test_writer_uses_adapter_property_cmdlet_by_guid_without_restart(self):
        completed = SimpleNamespace(returncode=0, stdout="", stderr="")
        with patch.object(hotspot.subprocess, "run", return_value=completed) as run:
            hotspot._write_channel_mode(self.entry, 2)
        args, kwargs = run.call_args
        command = args[0]
        script = command[-1]
        self.assertEqual(command[0], "powershell.exe")
        self.assertIn("$wanted = '{" + USB_ID + "}'", script)
        self.assertIn("[string]$_.InterfaceGuid -eq $wanted", script)
        self.assertIn("Set-NetAdapterAdvancedProperty -Name $adapter.Name -RegistryKeyword 'ChannelMode' -RegistryValue 2 -NoRestart", script)
        self.assertNotIn("Restart-NetAdapter", script)
        self.assertNotIn("Set-ItemProperty", script)
        self.assertNotIn("winreg", script)
        self.assertTrue(kwargs["capture_output"])
        self.assertEqual(kwargs["timeout"], 20)

    def test_writer_refuses_missing_or_invalid_adapter_identity(self):
        for guid in (None, "", "not-a-guid"):
            with self.subTest(guid=guid):
                entry = hotspot._ChannelModeEntry("0015", 1, 1, guid)
                with patch.object(hotspot.subprocess, "run") as run:
                    with self.assertRaisesRegex(OSError, "缺少网卡标识"):
                        hotspot._write_channel_mode(entry, 2)
                run.assert_not_called()

    def test_writer_rejects_unknown_mode_without_running_powershell(self):
        with patch.object(hotspot.subprocess, "run") as run:
            with self.assertRaisesRegex(OSError, "不支持的 ChannelMode"):
                hotspot._write_channel_mode(self.entry, 3)
        run.assert_not_called()

    def test_writer_reports_cmdlet_rejection_and_timeout_as_oserror(self):
        rejected = SimpleNamespace(returncode=42, stdout="", stderr="")
        with patch.object(hotspot.subprocess, "run", return_value=rejected):
            with self.assertRaisesRegex(OSError, "错误码 42"):
                hotspot._write_channel_mode(self.entry, 2)
        with patch.object(hotspot.subprocess, "run", side_effect=subprocess.TimeoutExpired("powershell.exe", 20)):
            with self.assertRaisesRegex(OSError, "系统调用未完成"):
                hotspot._write_channel_mode(self.entry, 2)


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

    def test_background_window_covers_a_slow_first_client_dns_ready_after_20s(self):
        result, sock, clock = self._probe(["timeout"] * 25 + ["ok"])
        self.assertTrue(result)
        self.assertEqual(sock.queries, 26)
        self.assertGreater(clock.now, 20.0)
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
    def test_preset_cancel_event_returns_false_without_touching_socket_or_clock(self):
        cancel_event = threading.Event()
        cancel_event.set()
        with patch.object(hotspot, "time") as clock, patch.object(hotspot.socket, "socket") as socket_factory:
            self.assertFalse(hotspot._probe_ics_dns(cancel_event))
        socket_factory.assert_not_called()
        clock.sleep.assert_not_called()
        clock.monotonic.assert_not_called()

    def test_cancel_during_wait_stops_retries_and_uses_event_wait(self):
        clock = self.Clock()
        sock = self.Socket(["timeout"], clock)

        class CancelOnWait:
            def __init__(self):
                self.waited = []

            def is_set(self):
                return False

            def wait(self, seconds):
                self.waited.append(seconds)
                return True

        cancel_event = CancelOnWait()
        with patch.object(hotspot, "time", clock), patch.object(hotspot.socket, "socket", return_value=sock):
            self.assertFalse(hotspot._probe_ics_dns(cancel_event))

        self.assertEqual(cancel_event.waited, [hotspot._DNS_PROBE_RETRY_INTERVAL])
        self.assertEqual(sock.queries, 1)
        self.assertLess(clock.now, hotspot._DNS_PROBE_WINDOW)




class IcsServiceStateTests(unittest.TestCase):
    """只读的 sc.exe 查询只把明确的 RUNNING 状态当作可预检，不修改服务。"""

    def _query(self, stdout=b"", returncode=0):
        completed = SimpleNamespace(returncode=returncode, stdout=stdout)
        with patch.object(hotspot.subprocess, "run", return_value=completed) as run:
            return hotspot._ics_service_is_running(), run

    def test_running_state_queries_sharedaccess_with_bounded_timeout(self):
        result, run = self._query(b"\r\nSERVICE_NAME: SharedAccess\r\n        STATE : 4 RUNNING\r\n")
        self.assertTrue(result)
        args = run.call_args.args[0]
        self.assertEqual(args[1:], ["query", "SharedAccess"])
        self.assertTrue(args[0].lower().endswith("system32\\sc.exe"))
        self.assertTrue(run.call_args.kwargs["capture_output"])
        self.assertEqual(run.call_args.kwargs["timeout"], 3)
        self.assertFalse(run.call_args.kwargs["check"])

    def test_pending_or_stopped_states_are_not_running(self):
        for state in (1, 2, 3):
            with self.subTest(state=state):
                result, _run = self._query(f"        STATE : {state} STOP_PENDING\r\n".encode("ascii"))
                self.assertFalse(result)

    def test_query_failure_or_nonzero_exit_is_conservative(self):
        result, _run = self._query(b"STATE : 4 RUNNING", returncode=5)
        self.assertFalse(result)
        with patch.object(hotspot.subprocess, "run", side_effect=OSError("missing")):
            self.assertFalse(hotspot._ics_service_is_running())
        with patch.object(hotspot.subprocess, "run", side_effect=hotspot.subprocess.TimeoutExpired("sc.exe", 3)):
            self.assertFalse(hotspot._ics_service_is_running())

    def test_missing_or_malformed_state_is_not_running(self):
        for stdout in (b"", None, b"STATE : RUNNING", b"STATE : 40 RUNNING", b"no state here"):
            with self.subTest(stdout=stdout):
                result, _run = self._query(stdout)
                self.assertFalse(result)

class VerificationContractTests(unittest.TestCase):
    """M2：频段与共享观测三态，只用可控时间与只读替身验证。"""

    def test_observed_band_truth_table_keeps_preferences_and_hard_constraints_apart(self):
        for requested, observed, allowed, expected in (
            ("5", "5", False, VerificationState.CONFIRMED),
            ("2.4", "2.4", False, VerificationState.CONFIRMED),
            ("auto", "5", False, VerificationState.CONFIRMED),
            ("auto", "2.4", False, VerificationState.CONFIRMED),
            ("auto", None, False, VerificationState.UNCONFIRMED),
            ("auto", "6", False, VerificationState.UNCONFIRMED),
            (None, "5", False, VerificationState.CONFIRMED),
            ("5", None, True, VerificationState.UNCONFIRMED),
            ("2.4", None, True, VerificationState.UNCONFIRMED),
        ):
            with self.subTest(requested=requested, observed=observed, allowed=allowed):
                self.assertIs(
                    hotspot._check_observed_band(requested, observed, allow_unmeasured=allowed),
                    expected,
                )
        for requested, observed, allowed in (
            ("5", None, False), ("2.4", None, False),
        ):
            with self.subTest(fixed_without_measurement=requested, allowed=allowed):
                with self.assertRaisesRegex(HotspotError, "无法确认热点实际频段"):
                    hotspot._check_observed_band(requested, observed, allow_unmeasured=allowed)
        for requested, observed in (("5", "2.4"), ("2.4", "5"), ("5", "6")):
            with self.subTest(mismatch=(requested, observed)):
                with self.assertRaises(ObservedBandMismatch):
                    hotspot._check_observed_band(requested, observed, allow_unmeasured=True)

    def test_sharing_observer_requires_private_ics_gateway_and_usable_uplink_address(self):
        gateway = Ipv4InterfaceAddress("192.168.137.1", 24)
        uplink = Ipv4InterfaceAddress("192.168.13.32", 24)
        cases = [
            ("confirmed", (gateway,), (uplink,), VerificationState.CONFIRMED),
            ("private_wrong_address", (Ipv4InterfaceAddress("192.168.137.2", 24),), (uplink,), VerificationState.UNCONFIRMED),
            ("private_wrong_prefix", (Ipv4InterfaceAddress("192.168.137.1", 16),), (uplink,), VerificationState.UNCONFIRMED),
            ("private_only_apipa", (Ipv4InterfaceAddress("169.254.39.225", 16),), (uplink,), VerificationState.UNCONFIRMED),
            ("private_missing", (), (uplink,), VerificationState.UNCONFIRMED),
            ("uplink_only_apipa", (gateway,), (Ipv4InterfaceAddress("169.254.1.2", 16),), VerificationState.UNCONFIRMED),
            ("uplink_unspecified", (gateway,), (Ipv4InterfaceAddress("0.0.0.0", 0),), VerificationState.UNCONFIRMED),
            ("uplink_missing", (gateway,), (), VerificationState.UNCONFIRMED),
        ]
        for label, private_addresses, uplink_addresses, expected in cases:
            with self.subTest(case=label):
                def lookup(guid):
                    self.assertIn(guid, (INTEL_ID, USB_ID))
                    return private_addresses if guid == USB_ID else uplink_addresses
                with patch.object(netprobe, "read_ipv4_addresses", side_effect=lookup) as read:
                    state = hotspot._observe_hotspot_sharing(INTEL_ID.upper(), "{" + USB_ID + "}")
                self.assertIs(state, expected)
                self.assertEqual(read.call_args_list, [call(USB_ID), call(INTEL_ID)])
        with patch.object(netprobe, "read_ipv4_addresses", side_effect=OSError("IP Helper 不可用")):
            self.assertIs(hotspot._observe_hotspot_sharing(INTEL_ID, USB_ID), VerificationState.UNCONFIRMED)
        for bad_guid in ("", "not-a-guid", None):
            with self.subTest(bad_guid=bad_guid), patch.object(netprobe, "read_ipv4_addresses") as read:
                self.assertIs(hotspot._observe_hotspot_sharing(INTEL_ID, bad_guid), VerificationState.UNCONFIRMED)
                read.assert_not_called()

    def test_sharing_observer_accepts_live_gateway_even_when_legacy_hnetcfg_flags_are_false(self):
        """真机回归：WinRT 热点活跃时 HNetCfg 仍全为 false，但 WFD 已拿到 ICS 网关。"""
        gateway = Ipv4InterfaceAddress("192.168.137.1", 24)
        uplink = Ipv4InterfaceAddress("192.168.13.32", 24)
        legacy_rows = {
            INTEL_ID: {"enabled": False, "type": 0},
            USB_ID: {"enabled": False, "type": 0},
        }
        with (
            patch.object(hosted_network, "read_ics_sharing", return_value=legacy_rows) as legacy,
            patch.object(netprobe, "read_ipv4_addresses", side_effect=[(gateway,), (uplink,)]),
        ):
            state = hotspot._observe_hotspot_sharing(INTEL_ID, USB_ID)
        self.assertIs(state, VerificationState.CONFIRMED)
        legacy.assert_not_called()

    def test_sharing_confirmation_polls_with_bounded_fake_clock_until_confirmed(self):
        class FakeClock:
            def __init__(self):
                self.now = 100.0
                self.sleeps = []
            def monotonic(self):
                return self.now
            def sleep(self, seconds):
                self.sleeps.append(seconds)
                self.now += seconds
        clock = FakeClock()
        observations = [VerificationState.UNCONFIRMED, VerificationState.CONFIRMED]
        with (
            patch.object(hotspot.time, "monotonic", side_effect=clock.monotonic),
            patch.object(hotspot.time, "sleep", side_effect=clock.sleep),
            patch.object(hotspot, "_SHARE_CONFIRM_TIMEOUT", 1.0),
            patch.object(hotspot, "_SHARE_CONFIRM_POLL_INTERVAL", 0.25),
            patch.object(hotspot, "_observe_hotspot_sharing", side_effect=observations) as observe,
        ):
            state = HotspotManager()._confirm_hotspot_sharing(INTEL_ID, USB_ID)
        self.assertIs(state, VerificationState.CONFIRMED)
        self.assertEqual(observe.call_count, 2)
        self.assertEqual(clock.sleeps, [0.25])
        self.assertAlmostEqual(clock.now, 100.25)

    def test_sharing_confirmation_fails_when_window_expires_without_confirmation(self):
        class FakeClock:
            def __init__(self):
                self.now = 100.0
                self.sleeps = []
            def monotonic(self):
                return self.now
            def sleep(self, seconds):
                self.sleeps.append(seconds)
                self.now += seconds
        clock = FakeClock()
        with (
            patch.object(hotspot.time, "monotonic", side_effect=clock.monotonic),
            patch.object(hotspot.time, "sleep", side_effect=clock.sleep),
            patch.object(hotspot, "_SHARE_CONFIRM_TIMEOUT", 0.3),
            patch.object(hotspot, "_SHARE_CONFIRM_POLL_INTERVAL", 0.2),
            patch.object(hotspot, "_observe_hotspot_sharing", return_value=VerificationState.UNCONFIRMED) as observe,
        ):
            with self.assertRaisesRegex(HotspotError, "未能确认互联网共享已生效"):
                HotspotManager()._confirm_hotspot_sharing(INTEL_ID, USB_ID)
        self.assertEqual(observe.call_count, 3)
        self.assertEqual(len(clock.sleeps), 2)
        self.assertAlmostEqual(clock.sleeps[0], 0.2)
        self.assertAlmostEqual(clock.sleeps[1], 0.1)
        self.assertAlmostEqual(clock.now, 100.3)


class HotspotBindingTests(unittest.TestCase):
    """按系统报告的 Wi-Fi Direct 父设备识别 WinRT 返回成功但绑到另一张网卡的情况。"""

    def _adapters(self):
        return {
            USB_ID: {
                "name": "WLAN 2", "description": "802.11ac Wireless LAN Card", "status": "Disconnected",
                "mac_address": "20-0D-B0-45-23-C0", "pnp_device_id": USB_PNP_ID, "parent_device_id": "",
            },
            INTEL_ID: {
                "name": "WLAN", "description": "Intel Wi-Fi", "status": "Up",
                "mac_address": "48-68-4A-FF-9C-18", "pnp_device_id": INTEL_PNP_ID, "parent_device_id": "",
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

    def test_rejects_hotspot_bound_to_uplink_adapter_wfd(self):
        adapters = self._adapters()
        with self.assertRaises(HotspotError) as caught:
            hotspot._check_active_hotspot_binding(USB_ID, adapters)
        message = str(caught.exception)
        self.assertIn("Windows 报告热点已开启，但实际承载热点的虚拟接口并不属于所选的", message)
        self.assertIn("本地连接* 10（Microsoft Wi-Fi Direct Virtual Adapter #2）", message)
        self.assertIn("WLAN（Intel Wi-Fi）", message)
        self.assertIn("另一张网卡", message)
        self.assertIn("官方驱动", message)

    def test_accepts_active_wfd_whose_parent_is_selected_adapter(self):
        adapters = self._adapters()
        adapters[WFD4_ID]["status"] = "Up"
        adapters[INTEL_WFD_ID]["status"] = "Disconnected"
        hotspot._check_active_hotspot_binding(USB_ID, adapters)
        # 即使另一张卡上还有遗留的活动 WFD，只要所选卡自己的 WFD 正在承载就接受。
        adapters[INTEL_WFD_ID]["status"] = "Up"
        hotspot._check_active_hotspot_binding(USB_ID, adapters)

    def test_unknown_or_missing_parent_relationships_cannot_confirm_binding(self):
        adapters = self._adapters()
        adapters[INTEL_WFD_ID]["parent_device_id"] = ""
        with self.assertRaisesRegex(HotspotError, "无法确认"):
            hotspot._check_active_hotspot_binding(USB_ID, adapters)
        adapters = self._adapters()
        with self.assertRaisesRegex(HotspotError, "无法确认"):
            hotspot._check_active_hotspot_binding(USB_ID, {INTEL_ID: adapters[INTEL_ID], INTEL_WFD_ID: adapters[INTEL_WFD_ID]})
        adapters[INTEL_ID]["pnp_device_id"] = ""
        with self.assertRaisesRegex(HotspotError, "无法确认"):
            hotspot._check_active_hotspot_binding(INTEL_ID, adapters)
        with self.assertRaisesRegex(HotspotError, "无法确认"):
            hotspot._check_active_hotspot_binding(USB_ID, {})
        with patch.object(hotspot, "_query_net_adapters", return_value={}):
            with self.assertRaisesRegex(HotspotError, "无法确认"):
                hotspot._check_active_hotspot_binding(USB_ID)

    def test_no_active_wfd_cannot_confirm_binding(self):
        adapters = self._adapters()
        adapters[INTEL_WFD_ID]["status"] = "Disconnected"
        with self.assertRaisesRegex(HotspotError, "无法确认"):
            hotspot._check_active_hotspot_binding(USB_ID, adapters)

    def test_multiple_foreign_wfds_are_all_identified_in_error(self):
        adapters = self._adapters()
        adapters[WFD3_ID] = {
            "name": "本地连接* 11", "description": "Microsoft Wi-Fi Direct Virtual Adapter #3",
            "status": "Up", "mac_address": "48-68-4A-FF-9C-19",
            "pnp_device_id": r"{5d624f94-8850-40c3-a3fa-a4fd2080baf3}\vwifimp_wfd\7&intel&0&2",
            "parent_device_id": INTEL_PNP_ID,
        }
        with self.assertRaises(HotspotError) as caught:
            hotspot._check_active_hotspot_binding(USB_ID, adapters)
        self.assertIn("本地连接* 10", str(caught.exception))
        self.assertIn("本地连接* 11", str(caught.exception))


    class Clock:
        def __init__(self):
            self.now = 0.0

        def monotonic(self):
            return self.now

        def sleep(self, seconds):
            self.now += seconds

    def test_wait_accepts_when_selected_wfd_becomes_active_during_confirmation(self):
        first = self._adapters()
        first[WFD4_ID]["status"] = "Disconnected"
        second = self._adapters()
        second[WFD4_ID]["status"] = "Up"
        second[INTEL_WFD_ID]["status"] = "Disconnected"
        clock = self.Clock()
        with (
            patch.object(hotspot, "_query_net_adapters", side_effect=[first, second]) as query,
            patch.object(hotspot.time, "monotonic", side_effect=clock.monotonic),
            patch.object(hotspot.time, "sleep", side_effect=clock.sleep),
        ):
            hotspot._wait_for_active_hotspot_binding(USB_ID)
        self.assertEqual(query.call_count, 2)
        self.assertGreater(clock.now, 0.0)
        self.assertLess(clock.now, hotspot._HOTSPOT_BINDING_WAIT_TIMEOUT)

    def test_wait_rejects_only_after_foreign_binding_persists_for_whole_window(self):
        adapters = self._adapters()
        adapters[WFD4_ID]["status"] = "Disconnected"
        clock = self.Clock()
        with (
            patch.object(hotspot, "_query_net_adapters", return_value=adapters) as query,
            patch.object(hotspot.time, "monotonic", side_effect=clock.monotonic),
            patch.object(hotspot.time, "sleep", side_effect=clock.sleep),
        ):
            with self.assertRaises(HotspotError) as caught:
                hotspot._wait_for_active_hotspot_binding(USB_ID)
        self.assertIn("并不属于所选", str(caught.exception))
        self.assertGreaterEqual(query.call_count, 2)
        self.assertAlmostEqual(clock.now, hotspot._HOTSPOT_BINDING_WAIT_TIMEOUT, places=3)

    def test_wait_cannot_confirm_when_no_wfd_is_active_by_deadline(self):
        adapters = self._adapters()
        adapters[WFD4_ID]["status"] = "Disconnected"
        adapters[INTEL_WFD_ID]["status"] = "Disconnected"
        clock = self.Clock()
        with (
            patch.object(hotspot, "_query_net_adapters", return_value=adapters) as query,
            patch.object(hotspot.time, "monotonic", side_effect=clock.monotonic),
            patch.object(hotspot.time, "sleep", side_effect=clock.sleep),
        ):
            with self.assertRaisesRegex(HotspotError, "无法确认"):
                hotspot._wait_for_active_hotspot_binding(USB_ID)
        self.assertGreaterEqual(query.call_count, 2)
        self.assertAlmostEqual(clock.now, hotspot._HOTSPOT_BINDING_WAIT_TIMEOUT, places=3)

    def test_wait_returns_immediately_when_selected_wfd_is_already_active(self):
        adapters = self._adapters()
        adapters[WFD4_ID]["status"] = "Up"
        adapters[INTEL_WFD_ID]["status"] = "Disconnected"
        clock = self.Clock()
        with (
            patch.object(hotspot, "_query_net_adapters", return_value=adapters) as query,
            patch.object(hotspot.time, "monotonic", side_effect=clock.monotonic),
            patch.object(hotspot.time, "sleep", side_effect=clock.sleep),
        ):
            hotspot._wait_for_active_hotspot_binding(USB_ID)
        self.assertEqual(query.call_count, 1)
        self.assertEqual(clock.now, 0.0)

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
