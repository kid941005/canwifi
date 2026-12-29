"""旧式承载网络命令封装的离线测试；不执行真实的网卡或共享变更。"""

import subprocess
import json
import unittest
from unittest.mock import patch

from core import hosted_network as hn


def done(returncode=0, stdout=b"", stderr=b""):
    return subprocess.CompletedProcess([], returncode, stdout=stdout, stderr=stderr)


class HostedNetworkTests(unittest.TestCase):
    def test_supports_hosted_network_parses_english_and_chinese_yes(self):
        samples = [
            b"    Hosted network supported  : Yes\r\n",
            "    支持的承载网络             : 是\r\n".encode("utf-8"),
        ]
        for output in samples:
            with self.subTest(output=output), patch.object(hn, "_run", return_value=done(stdout=output)) as run:
                self.assertTrue(hn.supports_hosted_network("WLAN 2"))
                self.assertIn("interface=WLAN 2", run.call_args.args[0])

    def test_supports_hosted_network_rejects_no_bad_status_and_bad_input(self):
        for output, rc in [(b"Hosted network supported : No\r\n", 0), (b"Hosted network supported : Yes\r\n", 1), (b"", 0)]:
            with self.subTest(output=output, rc=rc), patch.object(hn, "_run", return_value=done(rc, output)):
                self.assertFalse(hn.supports_hosted_network("WLAN 2"))
        with patch.object(hn, "_run", side_effect=OSError("missing netsh")):
            self.assertFalse(hn.supports_hosted_network("WLAN 2"))
        for name in ("", "WLAN\n2", "WLAN 2\x00"):
            with self.subTest(name=name), patch.object(hn, "_run") as run:
                self.assertFalse(hn.supports_hosted_network(name))
                run.assert_not_called()

    def test_guid_is_strictly_normalized(self):
        self.assertEqual(hn._guid_braced("5D11F36C-DDDC-4D8F-AF37-3F3C8A1E35F4"), "{5d11f36c-dddc-4d8f-af37-3f3c8a1e35f4}")
        for value in ("{bad}", "WLAN 2", "", "00000000-0000-0000-0000-00000000000Z"):
            with self.subTest(value=value), self.assertRaises(hn.HostedNetworkError):
                hn._guid_braced(value)

    def test_set_hosted_network_uses_temporary_key_and_hides_failure_details(self):
        with patch.object(hn, "_run", return_value=done()) as run:
            hn.set_hosted_network("canwifi-Test", "TemporaryTestKey123")
        args = run.call_args.args[0]
        self.assertEqual(args[1:4], ["wlan", "set", "hostednetwork"])
        self.assertIn("mode=allow", args)
        self.assertIn("ssid=canwifi-Test", args)
        self.assertIn("key=" + "Temporary" + "TestKey123", args)
        with patch.object(hn, "_run", return_value=done(5, b"SECRET OUTPUT")), self.assertRaises(hn.HostedNetworkError) as ctx:
            hn.set_hosted_network("canwifi-Test", "TemporaryTestKey123")
        self.assertIn("5", str(ctx.exception))
        self.assertNotIn("TemporaryTestKey123", str(ctx.exception))
        self.assertNotIn("SECRET OUTPUT", str(ctx.exception))
        with patch.object(hn, "_run", side_effect=subprocess.TimeoutExpired("netsh", 20)), self.assertRaises(hn.HostedNetworkError):
            hn.set_hosted_network("canwifi-Test", "TemporaryTestKey123")

    def test_start_and_stop_hosted_network(self):
        with patch.object(hn, "_run", return_value=done()) as run:
            hn.start_hosted_network()
        self.assertEqual(run.call_args.args[0][1:], ["wlan", "start", "hostednetwork"])
        with patch.object(hn, "_run", return_value=done(3)), self.assertRaises(hn.HostedNetworkError) as ctx:
            hn.start_hosted_network()
        self.assertIn("3", str(ctx.exception))
        with patch.object(hn, "_run", return_value=done(2)) as run:
            self.assertEqual(hn.stop_hosted_network(), 2)
        self.assertEqual(run.call_args.args[0][1:], ["wlan", "stop", "hostednetwork"])
        with patch.object(hn, "_run", side_effect=OSError("missing netsh")):
            self.assertEqual(hn.stop_hosted_network(), -1)

    def test_disable_and_enable_adapter_target_exact_guid(self):
        guid = "9cf46101-75ba-4520-913d-0b935f2b9408"
        with patch.object(hn, "_run", return_value=done()) as run:
            hn.disable_adapter(guid)
        script = run.call_args.args[0][-1]
        self.assertIn("Disable-NetAdapter", script)
        self.assertIn("{9cf46101-75ba-4520-913d-0b935f2b9408}", script)
        self.assertIn("$a.Count -ne 1", script)
        with patch.object(hn, "_run", return_value=done()) as run:
            hn.enable_adapter(guid)
        script = run.call_args.args[0][-1]
        self.assertIn("Enable-NetAdapter", script)
        self.assertNotIn("Disable-NetAdapter", script)
        with patch.object(hn, "_run", return_value=done(41)), self.assertRaises(hn.HostedNetworkError) as ctx:
            hn.enable_adapter(guid)
        self.assertIn("41", str(ctx.exception))
        with patch.object(hn, "_run") as run, self.assertRaises(hn.HostedNetworkError):
            hn.disable_adapter("bad guid")
        run.assert_not_called()

    def test_bind_ics_configures_public_and_private_and_waits_for_gateway(self):
        public = "9cf46101-75ba-4520-913d-0b935f2b9408"
        private = "c0fbbcf2-14b6-4a26-bdfe-77bbae2f13d6"
        with patch.object(hn, "_run", return_value=done()) as run:
            hn.bind_ics(public, private)
        args = run.call_args.args[0]
        script = args[-1]
        self.assertIn("HNetCfg.HNetShare", script)
        self.assertIn("{" + public + "}", script)
        self.assertIn("{" + private + "}", script)
        self.assertIn("$publicSharing.EnableSharing(0)", script)
        self.assertIn("$privateSharing.EnableSharing(1)", script)
        self.assertIn("192.168.137.1", script)
        self.assertIn("AddSeconds(15)", script)
        # 旧版 DisableSharing 会留下 HomeNet WMI 标志；绑定时先只清理本次两端，再启用共享。
        self.assertIn("root/Microsoft/HomeNet", script)
        self.assertIn("HNet_ConnectionProperties", script)
        self.assertIn("$entry.IsIcsPrivate = $false", script)
        self.assertIn("$entry.IsIcsPublic = $false", script)
        self.assertIn("[void]$entry.Put()", script)
        self.assertIn("$stillBound.Count -gt 0", script)
        self.assertIn("$wanted = @($publicWanted, $privateWanted)", script)
        self.assertLess(script.index("$entry.Put()"), script.index("$publicSharing.EnableSharing(0)"))
        self.assertEqual(args[0], hn._system32(r"WindowsPowerShell\v1.0\powershell.exe"))
        self.assertEqual(run.call_args.args[1], 50)

    def test_bind_ics_maps_each_failure_code(self):
        public = "9cf46101-75ba-4520-913d-0b935f2b9408"
        private = "c0fbbcf2-14b6-4a26-bdfe-77bbae2f13d6"
        for code in (41, 42, 43, 44, 45, 46, 99):
            with self.subTest(code=code), patch.object(hn, "_run", return_value=done(code)), self.assertRaises(hn.HostedNetworkError) as ctx:
                hn.bind_ics(public, private)
            expected = {41: "找不到用于共享", 42: "公用共享未生效", 43: "专用共享未生效", 44: "Windows 拒绝", 45: "找不到 Hosted", 46: "超时", 99: "错误码 99"}
            self.assertIn(expected[code], str(ctx.exception))
        with patch.object(hn, "_run", return_value=done(46)), self.assertRaises(hn.HostedNetworkError) as ctx:
            hn.bind_ics(public, private)
        self.assertIn("192.168.137.1", str(ctx.exception))
        with patch.object(hn, "_run", side_effect=OSError("denied")), self.assertRaises(hn.HostedNetworkError):
            hn.bind_ics(public, private)
        with patch.object(hn, "_run") as run, self.assertRaises(hn.HostedNetworkError):
            hn.bind_ics(public, "not-a-guid")
        run.assert_not_called()

    def test_unbind_ics_only_touches_requested_guids(self):
        with patch.object(hn, "_run") as run:
            hn.unbind_ics([])
        run.assert_not_called()
        first = "9cf46101-75ba-4520-913d-0b935f2b9408"
        second = "c0fbbcf2-14b6-4a26-bdfe-77bbae2f13d6"
        with patch.object(hn, "_run", return_value=done()) as run:
            hn.unbind_ics([first, second])
        script = run.call_args.args[0][-1]
        self.assertIn("{" + first + "}", script)
        self.assertIn("{" + second + "}", script)
        self.assertIn("$wanted -notcontains", script)
        self.assertIn("DisableSharing()", script)
        # DisableSharing 返回成功仍可能留下 WMI 标志；同样只清理请求的 GUID。
        self.assertIn("root/Microsoft/HomeNet", script)
        self.assertIn("HNet_ConnectionProperties", script)
        self.assertIn("$entry.IsIcsPrivate = $false", script)
        self.assertIn("$entry.Put()", script)
        self.assertIn("$stillBound.Count -gt 0", script)
        self.assertNotIn("Set-CimInstance", script)
        self.assertLess(script.index("$sharing.DisableSharing()"), script.index("$entry.Put()"))
        with patch.object(hn, "_run", return_value=done(51)), self.assertRaises(hn.HostedNetworkError) as ctx:
            hn.unbind_ics([first])
        self.assertIn("51", str(ctx.exception))
        with patch.object(hn, "_run") as run, self.assertRaises(hn.HostedNetworkError):
            hn.unbind_ics(["bad guid"])
        run.assert_not_called()


    def test_home_net_cleanup_filters_exact_requested_guids(self):
        script = "\n".join(hn._clear_home_net_lines("$wanted"))
        self.assertIn("Get-WmiObject -Namespace 'root/Microsoft/HomeNet' -Class HNet_ConnectionProperties -ErrorAction Stop", script)
        self.assertIn("foreach ($guid in $wanted)", script)
        self.assertIn("[string]$entry.Connection -match [regex]::Escape($guid)", script)
        self.assertIn("$entry.IsIcsPrivate = $false", script)
        self.assertIn("$entry.IsIcsPublic = $false", script)
        self.assertIn("[void]$entry.Put()", script)
        self.assertIn("$stillBound.Count -gt 0", script)
        self.assertNotIn("Set-CimInstance", script)

    def test_unbind_ics_maps_home_net_cleanup_failure_to_retryable_error(self):
        guid = "c0fbbcf2-14b6-4a26-bdfe-77bbae2f13d6"
        with patch.object(hn, "_run", return_value=done(51)), self.assertRaises(hn.HostedNetworkError) as ctx:
            hn.unbind_ics([guid])
        self.assertIn("51", str(ctx.exception))
        self.assertIn("重试", str(ctx.exception))

    def test_restart_wlan_service_restarts_only_wlan_autoconfig_and_hides_output(self):
        powershell = hn._system32(r"WindowsPowerShell\v1.0\powershell.exe")
        with patch.object(hn, "_run", return_value=done(stdout=b"SECRET OUTPUT")) as run:
            hn.restart_wlan_service()
        args, kwargs = run.call_args
        self.assertEqual(args[0][0], powershell)
        self.assertIn("Restart-Service -Name WlanSvc -Force", args[0][-1])
        self.assertNotIn("Stop-Service", args[0][-1])
        self.assertNotIn("netsh", args[0][-1])
        self.assertEqual(args[1], 40)
        with patch.object(hn, "_run", return_value=done(5, b"SECRET OUTPUT")), self.assertRaises(hn.HostedNetworkError) as ctx:
            hn.restart_wlan_service()
        self.assertIn("5", str(ctx.exception))
        self.assertNotIn("SECRET OUTPUT", str(ctx.exception))
        with patch.object(hn, "_run", side_effect=OSError("denied")), self.assertRaisesRegex(hn.HostedNetworkError, "管理员身份"):
            hn.restart_wlan_service()

    def test_read_ics_sharing_is_read_only_and_normalizes_rows(self):
        public = "{9CF46101-75BA-4520-913D-0B935F2B9408}"
        private = "{42F8E1FD-925F-4380-BE50-7890D0862695}"
        rows = [
            {"guid": public, "enabled": True, "type": 0},
            {"guid": private, "enabled": True, "type": 1},
        ]
        with patch.object(hn, "_run", return_value=done(stdout=json.dumps(rows).encode("utf-8"))) as run:
            result = hn.read_ics_sharing(("9cf46101-75ba-4520-913d-0b935f2b9408", "42f8e1fd-925f-4380-be50-7890d0862695"))
        self.assertEqual(result, {
            "9cf46101-75ba-4520-913d-0b935f2b9408": {"enabled": True, "type": 0},
            "42f8e1fd-925f-4380-be50-7890d0862695": {"enabled": True, "type": 1},
        })
        args, kwargs = run.call_args
        script = args[0][-1]
        self.assertEqual(args[0][0], hn._system32(r"WindowsPowerShell\v1.0\powershell.exe"))
        self.assertEqual(args[1], 4)
        self.assertIn("HNetCfg.HNetShare", script)
        self.assertIn("SharingEnabled", script)
        self.assertIn("SharingConnectionType", script)
        for forbidden in ("EnableSharing", "DisableSharing", "Restart-Service", "Stop-Service"):
            self.assertNotIn(forbidden, script)
        with patch.object(hn, "_run", return_value=done(stdout=json.dumps(rows[0]).encode("utf-8"))) as run:
            single = hn.read_ics_sharing(("9cf46101-75ba-4520-913d-0b935f2b9408",))
        self.assertEqual(single, {"9cf46101-75ba-4520-913d-0b935f2b9408": {"enabled": True, "type": 0}})
        with patch.object(hn, "_run") as run:
            self.assertEqual(hn.read_ics_sharing(()), {})
        run.assert_not_called()

    def test_read_ics_sharing_failures_are_explicit_and_never_return_empty_as_unknown(self):
        guid = "9cf46101-75ba-4520-913d-0b935f2b9408"
        with patch.object(hn, "_run", return_value=done(5)), self.assertRaisesRegex(hn.HostedNetworkError, "无法确认共享关系"):
            hn.read_ics_sharing((guid,))
        with patch.object(hn, "_run", return_value=done(53)), self.assertRaisesRegex(hn.HostedNetworkError, "无法确认共享关系"):
            hn.read_ics_sharing((guid,))
        for exc in (OSError("missing"), subprocess.TimeoutExpired("powershell", 4)):
            with self.subTest(exc=type(exc).__name__), patch.object(hn, "_run", side_effect=exc), self.assertRaises(hn.HostedNetworkError):
                hn.read_ics_sharing((guid,))
        for stdout in (b"", b"not-json", b"{}", b"true"):
            with self.subTest(stdout=stdout), patch.object(hn, "_run", return_value=done(stdout=stdout)), self.assertRaises(hn.HostedNetworkError):
                hn.read_ics_sharing((guid,))

    def test_read_ics_sharing_rejects_missing_or_wrong_typed_fields(self):
        guid = "9cf46101-75ba-4520-913d-0b935f2b9408"
        invalid_rows = [
            {"guid": guid, "enabled": 1, "type": 0},
            {"guid": guid, "enabled": "true", "type": 0},
            {"guid": guid, "type": 0},
            {"guid": guid, "enabled": True},
            {"guid": guid, "enabled": True, "type": True},
            {"guid": guid, "enabled": True, "type": "0"},
            {"guid": guid, "enabled": True, "type": 0.0},
            {"guid": "not-a-guid", "enabled": True, "type": 0},
            {"enabled": True, "type": 0},
            "not-an-object",
        ]
        for row in invalid_rows:
            payload = json.dumps([row]).encode("utf-8")
            with self.subTest(row=row), patch.object(hn, "_run", return_value=done(stdout=payload)), self.assertRaises(hn.HostedNetworkError):
                hn.read_ics_sharing((guid,))


if __name__ == "__main__":
    unittest.main()
