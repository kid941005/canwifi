"""Offline regression tests for hotspot OS-boundary clients and startup decisions.

The tests use in-memory fake WinRT objects, a controllable clock, and mocked
subprocess/PyWinRT calls only. They never touch WinRT, PowerShell, the registry,
network adapters, network sockets/tasks or any real service.
"""

import json
import subprocess
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from core import hotspot
from core.hotspot import HotspotError


RUNTIME = SimpleNamespace(
    AsyncStatus=SimpleNamespace(
        STARTED="STARTED",
        COMPLETED="COMPLETED",
        CANCELED="CANCELED",
        ERROR="ERROR",
    ),
    TetheringOperationStatus=SimpleNamespace(
        SUCCESS="SUCCESS",
        ALREADY_ON="ALREADY_ON",
        WI_FI_DEVICE_OFF="WI_FI_DEVICE_OFF",
        OPERATION_IN_PROGRESS="OPERATION_IN_PROGRESS",
    ),
)


class FakeClock:
    """Stand-in for the time module: monotonic never really sleeps."""

    def __init__(self, start=100.0, on_sleep=None):
        self.now = start
        self.sleeps = []
        self._on_sleep = on_sleep

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds
        if self._on_sleep is not None:
            self._on_sleep(self)


class FakeOperation:
    def __init__(self, status, result=None, error_code=None, cancel_error=None):
        self.status = status
        self.error_code = error_code
        self._result = result
        self._cancel_error = cancel_error
        self.cancel_calls = 0
        self.result_calls = 0

    def cancel(self):
        self.cancel_calls += 1
        if self._cancel_error is not None:
            raise self._cancel_error

    def get_results(self):
        self.result_calls += 1
        return self._result


class FakeResult:
    def __init__(self, status, additional_error_message=None):
        self.status = status
        self.additional_error_message = additional_error_message


class FakeManager:
    def __init__(self, state):
        self.tethering_operational_state = state


class WaitOperationTests(unittest.TestCase):
    """core.hotspot._wait: async completion, failure propagation and timeout."""

    def setUp(self):
        patcher = patch.object(hotspot, "_runtime", RUNTIME)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_completed_operation_returns_results_without_sleeping_or_cancelling(self):
        sentinel = object()
        operation = FakeOperation("COMPLETED", result=sentinel, error_code=-1)
        clock = FakeClock()
        with patch.object(hotspot, "time", clock):
            result = hotspot._wait(operation, 5.0, "启动热点")
        self.assertIs(result, sentinel)
        self.assertEqual(operation.result_calls, 1)
        self.assertEqual(operation.cancel_calls, 0)
        self.assertEqual(clock.sleeps, [])

    def test_started_operation_is_polled_until_it_completes(self):
        sentinel = object()
        operation = FakeOperation("STARTED", result=sentinel)

        def finish(_clock):
            operation.status = "COMPLETED"

        clock = FakeClock(on_sleep=finish)
        with patch.object(hotspot, "time", clock):
            result = hotspot._wait(operation, 5.0, "读取 Wi-Fi 网卡")
        self.assertIs(result, sentinel)
        self.assertEqual(clock.sleeps, [0.05])
        self.assertEqual(operation.cancel_calls, 0)
        self.assertEqual(operation.result_calls, 1)

    def test_error_and_cancelled_operations_keep_the_error_code(self):
        for status, error_code in (("ERROR", -2147024891), ("CANCELED", 12345)):
            with self.subTest(status=status):
                operation = FakeOperation(status, result="must-not-be-returned", error_code=error_code)
                clock = FakeClock()
                with patch.object(hotspot, "time", clock):
                    with self.assertRaises(HotspotError) as raised:
                        hotspot._wait(operation, 5.0, "启动热点")
                self.assertEqual(str(raised.exception), f"启动热点失败（WinRT 异步错误 {error_code}）")
                self.assertEqual(operation.result_calls, 0)
                self.assertEqual(operation.cancel_calls, 0)
                self.assertEqual(clock.sleeps, [])

    def test_timeout_cancels_the_operation_and_reports_the_waited_task(self):
        operation = FakeOperation("STARTED")
        clock = FakeClock()
        with patch.object(hotspot, "time", clock):
            with self.assertRaises(HotspotError) as raised:
                hotspot._wait(operation, 0.11, "启动热点")
        self.assertEqual(str(raised.exception), "启动热点超时（0.11 秒），请稍后重试")
        self.assertEqual(operation.cancel_calls, 1)
        self.assertEqual(operation.result_calls, 0)
        self.assertEqual(clock.sleeps, [0.05, 0.05, 0.05])
        self.assertAlmostEqual(clock.now, 100.15)

    def test_timeout_still_raises_when_cancel_itself_fails(self):
        operation = FakeOperation("STARTED", cancel_error=RuntimeError("cancel failed"))
        clock = FakeClock()
        with patch.object(hotspot, "time", clock):
            with self.assertRaises(HotspotError) as raised:
                hotspot._wait(operation, 0.0, "停止热点")
        self.assertEqual(str(raised.exception), "停止热点超时（0 秒），请稍后重试")
        self.assertEqual(operation.cancel_calls, 1)
        self.assertEqual(clock.sleeps, [])


class WifiEnumerationTimeoutTests(unittest.TestCase):
    """core.hotspot._enumerate_wifi_adapters: a hung WinRT enumeration gets driver-reset guidance."""

    def test_enumeration_timeout_cancels_operation_and_mentions_usb_replug_or_reboot(self):
        operation = FakeOperation("STARTED")
        runtime = SimpleNamespace(
            AsyncStatus=RUNTIME.AsyncStatus,
            WiFiAdapter=SimpleNamespace(find_all_adapters_async=lambda: operation),
        )
        clock = FakeClock()
        with patch.object(hotspot, "_runtime", runtime), patch.object(hotspot, "time", clock):
            with self.assertRaises(HotspotError) as raised:
                hotspot._enumerate_wifi_adapters(runtime)
        message = str(raised.exception)
        self.assertEqual(type(raised.exception), HotspotError)
        self.assertIn("读取 Wi-Fi 网卡超时（10 秒）", message)
        self.assertIn("Wi-Fi 枚举没有响应", message)
        self.assertIn("拔插该 USB 无线网卡", message)
        self.assertIn("重启电脑", message)
        self.assertEqual(operation.cancel_calls, 1)
        self.assertEqual(operation.result_calls, 0)


class CheckTetheringResultTests(unittest.TestCase):
    """core.hotspot._check_result: only explicit success/ALREADY_ON-on-start pass."""

    def setUp(self):
        patcher = patch.object(hotspot, "_runtime", RUNTIME)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_success_returns_without_raising_for_any_action(self):
        for what in ("启动热点", "停止热点", "配置热点"):
            with self.subTest(what=what):
                self.assertIsNone(hotspot._check_result(FakeResult("SUCCESS", "ignored detail"), what))

    def test_already_on_is_accepted_only_when_starting(self):
        self.assertIsNone(hotspot._check_result(FakeResult("ALREADY_ON"), "启动热点"))
        with self.assertRaises(HotspotError) as raised:
            hotspot._check_result(FakeResult("ALREADY_ON", "detail from system"), "停止热点")
        self.assertEqual(str(raised.exception), "停止热点失败：ALREADY_ON（detail from system）")

    def test_other_statuses_are_reported_with_mapped_reason_and_optional_detail(self):
        cases = (
            ("启动热点", "WI_FI_DEVICE_OFF", "模拟网卡拒绝", "启动热点失败：Wi-Fi 网卡未开启（模拟网卡拒绝）"),
            ("启动热点", "WI_FI_DEVICE_OFF", "", "启动热点失败：Wi-Fi 网卡未开启"),
            ("停止热点", "OPERATION_IN_PROGRESS", None, "停止热点失败：另一个热点操作仍在进行中"),
            ("启动热点", "SOME_FUTURE_STATUS", "额外信息", "启动热点失败：SOME_FUTURE_STATUS（额外信息）"),
            ("停止热点", "SOME_FUTURE_STATUS", None, "停止热点失败：SOME_FUTURE_STATUS"),
        )
        for what, status, detail, expected in cases:
            with self.subTest(status=status, detail=detail, what=what):
                with self.assertRaises(HotspotError) as raised:
                    hotspot._check_result(FakeResult(status, detail), what)
                self.assertEqual(str(raised.exception), expected)


class WaitForTetheringStateTests(unittest.TestCase):
    """core.hotspot._wait_for_state: bounded polling with friendly terminal state."""

    def setUp(self):
        patcher = patch.object(hotspot, "_runtime", RUNTIME)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_returns_immediately_when_state_already_matches(self):
        manager = FakeManager("ON")
        clock = FakeClock(start=0.0)
        with patch.object(hotspot, "time", clock):
            result = hotspot._wait_for_state(manager, "ON", 5.0, "等待热点开启")
        self.assertIsNone(result)
        self.assertEqual(clock.sleeps, [])

    def test_returns_after_state_changes_during_polling(self):
        manager = FakeManager("IN_TRANSITION")

        def finish(_clock):
            manager.tethering_operational_state = "ON"

        clock = FakeClock(start=0.0, on_sleep=finish)
        with patch.object(hotspot, "time", clock):
            result = hotspot._wait_for_state(manager, "ON", 5.0, "等待热点开启")
        self.assertIsNone(result)
        self.assertEqual(clock.sleeps, [0.1])

    def test_timeout_reports_known_and_unknown_state_names(self):
        cases = (("OFF", "等待热点开启失败：热点状态为已关闭"), ("SOME_FUTURE_STATE", "等待热点开启失败：热点状态为SOME_FUTURE_STATE"))
        for state, expected in cases:
            with self.subTest(state=state):
                manager = FakeManager(state)
                clock = FakeClock(start=0.0)
                with patch.object(hotspot, "time", clock):
                    with self.assertRaises(HotspotError) as raised:
                        hotspot._wait_for_state(manager, "ON", 0.25, "等待热点开启")
                self.assertEqual(str(raised.exception), expected)
                self.assertEqual(clock.sleeps, [0.1, 0.1, 0.1])
                self.assertAlmostEqual(clock.now, 0.3)


class QueryNetAdaptersTests(unittest.TestCase):
    """core.hotspot._query_net_adapters parses PowerShell JSON without running it."""

    FIRST_GUID = "5D11F36C-DDDC-4D8F-AF37-3F3C8A1E35F4"
    SECOND_GUID = "150105A8-1EC1-4118-A468-12738C0E3718"
    PNP_PARENT = r"USB\VID_0E8D&PID_7961\5&2A81B7&0&10"
    PNP_WFD = r"{5d624f94-8850-40c3-a3fa-a4fd2080baf3}\vwifimp_wfd\6&30b02e43&0&13"

    def _adapter(self, name, description, guid, mac, pnp, parent):
        return {
            "Name": name,
            "Description": description,
            "Status": "Disconnected",
            "Guid": "{" + guid + "}",
            "MacAddress": mac,
            "PnpDeviceId": pnp,
            "ParentDeviceId": parent,
            "Extra": "must be ignored",
        }

    def _physical(self):
        return self._adapter(
            "WLAN 2",
            "MediaTek Wi-Fi 6 MT7921 Wireless LAN Card",
            self.FIRST_GUID,
            "20-0D-B0-45-23-C0",
            self.PNP_PARENT,
            "",
        )

    def _virtual(self):
        return self._adapter(
            "本地连接* 10",
            "Microsoft Wi-Fi Direct Virtual Adapter #3",
            self.SECOND_GUID,
            "20-0d-b0-45-23-c2",
            self.PNP_WFD,
            self.PNP_PARENT,
        )

    def _expected(self, source):
        return {
            "name": source["Name"],
            "description": source["Description"],
            "status": source["Status"],
            "mac_address": source["MacAddress"],
            "pnp_device_id": source["PnpDeviceId"],
            "parent_device_id": source["ParentDeviceId"],
        }

    def _invoke(self, *, stdout="", returncode=0, error=None):
        completed = SimpleNamespace(returncode=returncode, stdout=stdout, stderr="")
        if error is None:
            patcher = patch.object(hotspot.subprocess, "run", return_value=completed)
        else:
            patcher = patch.object(hotspot.subprocess, "run", side_effect=error)
        with patcher as run, patch.object(hotspot, "_query_native_net_adapters", return_value=None):
            result = hotspot._query_net_adapters()
        run.assert_called_once()
        args, kwargs = run.call_args
        self.assertIsInstance(args[0], list)
        self.assertEqual(args[0][0], "powershell.exe")
        self.assertIs(kwargs["check"], False)
        return result

    def test_array_output_is_parsed_into_lowercase_guid_mapping(self):
        payload = [self._physical(), self._virtual()]
        result = self._invoke(stdout=json.dumps(payload, ensure_ascii=False))
        self.assertEqual(
            result,
            {
                self.FIRST_GUID.lower(): self._expected(payload[0]),
                self.SECOND_GUID.lower(): self._expected(payload[1]),
            },
        )

    def test_single_object_output_is_treated_as_one_adapter(self):
        payload = self._physical()
        result = self._invoke(stdout=json.dumps(payload, ensure_ascii=False))
        self.assertEqual(result, {self.FIRST_GUID.lower(): self._expected(payload)})

    def test_empty_whitespace_and_empty_array_outputs_return_empty_mapping(self):
        for stdout in ("", "   \r\n\t", "[]", "  [ ]  "):
            with self.subTest(stdout=stdout):
                self.assertEqual(self._invoke(stdout=stdout), {})

    def test_nonzero_return_code_is_ignored_even_with_valid_json(self):
        stdout = json.dumps(self._physical(), ensure_ascii=False)
        self.assertEqual(self._invoke(stdout=stdout, returncode=1), {})

    def test_malformed_or_non_collection_json_returns_empty_mapping(self):
        for stdout in ("{not-json", "null", "123", '"text"', "{\"Guid\": "):
            with self.subTest(stdout=stdout):
                self.assertEqual(self._invoke(stdout=stdout), {})

    def test_entries_without_a_guid_are_skipped(self):
        payload = [
            {"Name": "missing guid"},
            {"Name": "empty guid", "Guid": ""},
            {"Name": "null guid", "Guid": None},
            "not-an-object",
            None,
            self._physical(),
        ]
        result = self._invoke(stdout=json.dumps(payload, ensure_ascii=False))
        self.assertEqual(result, {self.FIRST_GUID.lower(): self._expected(payload[-1])})

    def test_missing_optional_fields_become_empty_strings(self):
        result = self._invoke(stdout=json.dumps({"Guid": self.FIRST_GUID}))
        self.assertEqual(
            result,
            {
                self.FIRST_GUID.lower(): {
                    "name": "",
                    "description": "",
                    "status": "",
                    "mac_address": "",
                    "pnp_device_id": "",
                    "parent_device_id": "",
                }
            },
        )

    def test_subprocess_timeout_returns_empty_mapping(self):
        # Current production contract is fail-soft: helpers get {} instead of an exception.
        error = subprocess.TimeoutExpired(cmd=["powershell.exe"], timeout=8)
        self.assertEqual(self._invoke(error=error), {})

    def test_os_errors_return_empty_mapping(self):
        for error in (FileNotFoundError("powershell.exe"), PermissionError("powershell.exe")):
            with self.subTest(error=type(error).__name__):
                self.assertEqual(self._invoke(error=error), {})


if __name__ == "__main__":
    unittest.main()
