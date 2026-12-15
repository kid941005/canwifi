"""开机自启的任务定义、状态解析和 schtasks 调用测试（全部使用假命令，不改系统）。"""

import os
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
from unittest.mock import patch

from core import autostart
from core.autostart import (AutostartError, AutostartTarget, _ProcessResult,
                            build_task_xml, parse_task_xml)


USER = r"KID\19198"
TARGET = AutostartTarget(r"C:\Program Files\LiteWifi\WiFi热点管理工具.exe", "", r"C:\Program Files\LiteWifi")


def _xml(target=None, user=USER):
    return build_task_xml(target or TARGET, user)


def _result(code=0, stdout=b"", stderr=b"", text=None):
    if text is not None:
        stdout = text.encode("utf-8") if isinstance(text, str) else text
    return _ProcessResult(code, stdout, stderr)


class TaskDefinitionTests(unittest.TestCase):
    def test_logon_task_is_interactive_highest_and_not_auto_starting_hotspot(self):
        root = ET.fromstring(_xml())
        ns = {"t": autostart.TASK_NS}
        self.assertEqual(root.tag, f"{{{autostart.TASK_NS}}}Task")
        self.assertIn("不自动开启热点", root.findtext("./t:RegistrationInfo/t:Description", namespaces=ns))
        logon = root.find("./t:Triggers/t:LogonTrigger", ns)
        self.assertIsNotNone(logon)
        self.assertEqual(logon.findtext("t:Enabled", namespaces=ns), "true")
        self.assertEqual(logon.findtext("t:UserId", namespaces=ns), USER)
        self.assertEqual(logon.findtext("t:Delay", namespaces=ns), autostart.LOGON_DELAY)
        principal = root.find("./t:Principals/t:Principal", ns)
        self.assertEqual(principal.findtext("t:UserId", namespaces=ns), USER)
        self.assertEqual(principal.findtext("t:LogonType", namespaces=ns), "InteractiveToken")
        self.assertEqual(principal.findtext("t:RunLevel", namespaces=ns), "HighestAvailable")
        execute = root.find("./t:Actions/t:Exec", ns)
        self.assertEqual(execute.findtext("t:Command", namespaces=ns), TARGET.command)
        self.assertEqual(execute.findtext("t:WorkingDirectory", namespaces=ns), TARGET.working_directory)
        self.assertIsNone(execute.find("t:Arguments", ns))
        self.assertEqual(len(list(root.iterfind(".//t:Exec", ns))), 1)

    def test_task_stays_running_without_battery_or_72_hour_restrictions(self):
        root = ET.fromstring(_xml())
        ns = {"t": autostart.TASK_NS}
        settings = root.find("./t:Settings", ns)
        expected = {
            "MultipleInstancesPolicy": "IgnoreNew",
            "DisallowStartIfOnBatteries": "false",
            "StopIfGoingOnBatteries": "false",
            "StartWhenAvailable": "false",
            "RunOnlyIfNetworkAvailable": "false",
            "AllowStartOnDemand": "true",
            "RunOnlyIfIdle": "false",
            "Enabled": "true",
            "ExecutionTimeLimit": "PT0S",
        }
        for key, value in expected.items():
            self.assertEqual(settings.findtext(f"t:{key}", namespaces=ns), value, key)

    def test_special_characters_in_paths_are_escaped_and_roundtrip(self):
        target = AutostartTarget(r"C:\My Apps\A & B <热点>\LiteWifi.exe", r'"C:\Main Dir\main.py"', r"C:\My Apps\A & B <热点>")
        xml = _xml(target)
        self.assertNotIn("<热点>", xml)
        status = parse_task_xml(xml, target)
        self.assertTrue(status.installed and status.enabled and status.points_to_current)
        self.assertEqual(status.command, target.command)
        self.assertEqual(status.arguments, target.arguments)

    def test_current_target_is_found_and_is_case_insensitive(self):
        status = parse_task_xml(_xml(), AutostartTarget(TARGET.command.swapcase(), "", TARGET.working_directory))
        self.assertTrue(status.is_active)

    def test_other_command_or_arguments_are_not_reported_as_current(self):
        moved = autostart.parse_task_xml(_xml(), AutostartTarget(r"D:\Other\LiteWifi.exe"))
        self.assertTrue(moved.installed and moved.enabled)
        self.assertFalse(moved.points_to_current or moved.is_active)
        old_source = autostart.parse_task_xml(_xml(), AutostartTarget(TARGET.command, r'"D:\Other\main.py"'))
        self.assertFalse(old_source.points_to_current)

    def test_disabled_task_or_disabled_logon_trigger_is_not_active(self):
        ns = {"t": autostart.TASK_NS}
        root = ET.fromstring(_xml())
        root.find("./t:Settings/t:Enabled", ns).text = "false"
        with_trigger = ET.tostring(root, encoding="unicode")
        self.assertFalse(parse_task_xml(with_trigger, TARGET).enabled)
        root = ET.fromstring(_xml())
        root.find("./t:Triggers/t:LogonTrigger/t:Enabled", ns).text = "false"
        self.assertFalse(parse_task_xml(ET.tostring(root, encoding="unicode"), TARGET).enabled)
        root = ET.fromstring(_xml())
        triggers = root.find("./t:Triggers", ns)
        triggers.remove(triggers.find("t:LogonTrigger", ns))
        status = parse_task_xml(ET.tostring(root, encoding="unicode"), TARGET)
        self.assertFalse(status.enabled or status.is_active)

    def test_malformed_or_foreign_xml_is_rejected(self):
        with self.assertRaises(AutostartError):
            parse_task_xml("<Task>")
        with self.assertRaises(AutostartError):
            parse_task_xml("<NotATask />")

    def test_relative_program_or_empty_user_cannot_be_registered(self):
        with self.assertRaises(AutostartError):
            build_task_xml(AutostartTarget("LiteWifi.exe"), USER)
        with self.assertRaises(AutostartError):
            build_task_xml(TARGET, "")

    def test_schtasks_query_output_declares_utf16_while_bytes_are_utf8(self):
        # 本机 schtasks /XML 实测以 UTF-8 字节输出却声明 encoding="UTF-16"。
        raw = _xml().encode("utf-8")
        self.assertTrue(parse_task_xml(autostart._decode(raw), TARGET).is_active)


class SchtasksOperationTests(unittest.TestCase):
    @patch.object(autostart, "TASK_NAME", "LiteWifi Autostart UnitTest")
    def test_missing_task_is_reported_as_not_installed(self):
        with patch.object(autostart, "_run", return_value=_result(1)) as run:
            status = autostart.get_autostart_status(TARGET)
        self.assertFalse(status.installed or status.enabled or status.is_active)
        self.assertEqual(run.call_args.args[0], ["/Query", "/TN", autostart.TASK_NAME, "/XML", "ONE"])

    @patch.object(autostart, "TASK_NAME", "LiteWifi Autostart UnitTest")
    @patch.object(autostart, "_current_user_name", return_value=USER)
    def test_enable_registers_utf8_xml_then_verifies_actual_task(self, _user):
        xml = _xml()
        calls = []
        seen_path = None
        def fake_run(args, timeout=20.0):
            nonlocal seen_path
            calls.append(list(args))
            if args[0] == "/Create":
                self.assertEqual(args[1:5], ["/TN", autostart.TASK_NAME, "/XML", args[4]])
                self.assertEqual(args[5:], ["/F"])
                seen_path = args[4]
                with open(seen_path, "rb") as output:
                    content = output.read()
                self.assertTrue(content.startswith((b"\xff\xfe", b"\xfe\xff")), "任务 XML 必须是带 BOM 的 UTF-16")
                self.assertIn('encoding="UTF-16"', content.decode("utf-16"))
                self.assertEqual(parse_task_xml(content.decode("utf-16"), TARGET).is_active, True)
                return _result(0, text="SUCCESS")
            if args[0] == "/Query":
                return _result(0, text=xml)
            raise AssertionError(args)
        with patch.object(autostart, "_run", side_effect=fake_run):
            status = autostart.set_autostart(True, TARGET)
        self.assertTrue(status.is_active)
        self.assertEqual([call[0] for call in calls], ["/Create", "/Query"])
        self.assertIsNotNone(seen_path)
        self.assertFalse(os.path.exists(seen_path), "临时任务 XML 必须删除")

    @patch.object(autostart, "TASK_NAME", "LiteWifi Autostart UnitTest")
    @patch.object(autostart, "_current_user_name", return_value=USER)
    def test_denied_registration_explains_admin_and_removes_temp_xml(self, _user):
        seen_path = None
        def fake_run(args, timeout=20.0):
            nonlocal seen_path
            seen_path = args[4]
            return _result(1, stderr=b"ERROR: Access is denied.")
        with patch.object(autostart, "_run", side_effect=fake_run):
            with self.assertRaises(AutostartError) as caught:
                autostart.set_autostart(True, TARGET)
        self.assertIn("管理员", str(caught.exception))
        self.assertIn("Access is denied", str(caught.exception))
        self.assertFalse(os.path.exists(seen_path))

    @patch.object(autostart, "TASK_NAME", "LiteWifi Autostart UnitTest")
    @patch.object(autostart, "_current_user_name", return_value=USER)
    def test_create_success_alone_is_not_trusted_when_readback_still_disabled(self, _user):
        ns = {"t": autostart.TASK_NS}
        root = ET.fromstring(_xml())
        root.find("./t:Settings/t:Enabled", ns).text = "false"
        disabled_xml = ET.tostring(root, encoding="unicode")
        def fake_run(args, timeout=20.0):
            return _result(0, text="SUCCESS") if args[0] == "/Create" else _result(0, text=disabled_xml)
        with patch.object(autostart, "_run", side_effect=fake_run):
            with self.assertRaises(AutostartError) as caught:
                autostart.set_autostart(True, TARGET)
        self.assertIn("没有按预期启用", str(caught.exception))

    @patch.object(autostart, "TASK_NAME", "LiteWifi Autostart UnitTest")
    def test_disable_deletes_only_named_task_then_confirms_it_is_gone(self):
        replies = iter([_result(0, text="SUCCESS"), _result(1)])
        with patch.object(autostart, "_run", side_effect=lambda args, timeout=20.0: next(replies)) as run:
            status = autostart.set_autostart(False, TARGET)
        self.assertFalse(status.installed)
        self.assertEqual(run.call_args_list[0].args[0], ["/Delete", "/TN", autostart.TASK_NAME, "/F"])
        self.assertEqual(run.call_args_list[1].args[0], ["/Query", "/TN", autostart.TASK_NAME, "/XML", "ONE"])

    @patch.object(autostart, "TASK_NAME", "LiteWifi Autostart UnitTest")
    def test_already_missing_task_is_idempotent_even_if_delete_says_not_found(self):
        replies = iter([_result(1, stderr=b"not found"), _result(1), _result(1)])
        with patch.object(autostart, "_run", side_effect=lambda args, timeout=20.0: next(replies)):
            status = autostart.set_autostart(False, TARGET)
        self.assertFalse(status.installed)

    @patch.object(autostart, "TASK_NAME", "LiteWifi Autostart UnitTest")
    def test_delete_failure_that_leaves_task_present_is_reported(self):
        replies = iter([_result(1, stderr=b"ERROR: Access is denied."), _result(0, text=_xml())])
        with patch.object(autostart, "_run", side_effect=lambda args, timeout=20.0: next(replies)):
            with self.assertRaises(AutostartError) as caught:
                autostart.set_autostart(False, TARGET)
        self.assertIn("无法关闭开机自启", str(caught.exception))
        self.assertIn("Access is denied", str(caught.exception))

    def test_missing_schtasks_has_readable_error(self):
        with patch.object(autostart.subprocess, "run", side_effect=FileNotFoundError("schtasks")):
            with self.assertRaises(AutostartError) as caught:
                autostart.get_autostart_status(TARGET)
        self.assertIn("找不到 Windows 任务计划程序", str(caught.exception))


class CurrentTargetTests(unittest.TestCase):
    def test_frozen_executable_is_used_without_reinjecting_python_arguments(self):
        with patch.object(sys, "frozen", True, create=True), patch.object(sys, "executable", r"D:\Apps\LiteWifi\WiFi热点管理工具.exe"):
            target = autostart.current_target()
        self.assertEqual(target.command, r"D:\Apps\LiteWifi\WiFi热点管理工具.exe")
        self.assertEqual(target.arguments, "")
        self.assertEqual(target.working_directory, r"D:\Apps\LiteWifi")

    def test_source_launch_uses_venv_interpreter_and_absolute_main_script(self):
        repo_root = os.path.dirname(os.path.dirname(os.path.abspath(autostart.__file__)))
        fake_python = os.path.join(repo_root, ".venv", "Scripts", "python.exe")
        with patch.object(sys, "frozen", False, create=True), patch.object(sys, "executable", fake_python), \
             patch.object(autostart.os.path, "isfile", return_value=True):
            target = autostart.current_target()
        self.assertEqual(target.command, os.path.join(repo_root, ".venv", "Scripts", "pythonw.exe"))
        self.assertEqual(target.arguments, autostart.subprocess.list2cmdline([os.path.join(repo_root, "main.py")]))
        self.assertEqual(target.working_directory, repo_root)

    def test_fallback_username_contains_domain_when_enumeration_fails(self):
        with patch.object(autostart, "win32api", None), patch.dict(os.environ, {"USERDOMAIN": "PC", "USERNAME": "Alice"}):
            self.assertEqual(autostart._current_user_name(), r"PC\Alice")


if __name__ == "__main__":
    unittest.main()
