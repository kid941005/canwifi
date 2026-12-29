"""开机自启的任务定义、状态解析和 schtasks 调用测试（全部使用假命令，不改系统）。"""

import os
import shutil
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
from types import SimpleNamespace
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


class FakeTaskScheduler:
    """Small offline model of the three schtasks operations used by autostart."""

    def __init__(self, *, task_xml=None, listed_names=None, query_error=None,
                 list_error=None, delete_error=None, create_error=None,
                 delete_removes_task=True):
        self.task_xml = task_xml
        self._listed_names = listed_names
        self.query_error = query_error
        self.list_error = list_error
        self.delete_error = delete_error
        self.create_error = create_error
        self.delete_removes_task = delete_removes_task
        self.calls = []

    @property
    def listed_names(self):
        if self._listed_names is not None:
            return list(self._listed_names)
        return [autostart.TASK_NAME] if self.task_xml is not None else []

    def __call__(self, args, timeout=20.0):
        args = list(args)
        self.calls.append(args)
        if args[:1] == ["/Query"] and "/XML" in args:
            if self.query_error is not None:
                return self.query_error
            if self.task_xml is not None:
                return _result(0, text=self.task_xml)
            return _result(1, stderr=b"ERROR: The system cannot find the file specified.")
        if args == ["/Query", "/FO", "CSV", "/NH"]:
            if self.list_error is not None:
                return self.list_error
            lines = ['"' + name.replace('"', '""') + '","N/A","Ready"'
                     for name in self.listed_names]
            payload = "\r\n".join(lines)
            if payload:
                payload += "\r\n"
            return _result(0, stdout=payload.encode("utf-8"))
        if args[:1] == ["/Delete"]:
            if self.delete_error is not None:
                return self.delete_error
            if self.delete_removes_task:
                self.task_xml = None
            return _result(0, text="SUCCESS")
        if args[:1] == ["/Create"]:
            if self.create_error is not None:
                return self.create_error
            return _result(0, text="SUCCESS")
        raise AssertionError(args)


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
    def setUp(self):
        self.xml_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.xml_dir.cleanup)
        xml_dir_patch = patch.object(autostart, "_autostart_xml_directory", return_value=self.xml_dir.name)
        xml_dir_patch.start()
        self.addCleanup(xml_dir_patch.stop)
        target_patch = patch.object(autostart, "_validate_autostart_target", return_value=None)
        target_patch.start()
        self.addCleanup(target_patch.stop)

    @patch.object(autostart, "TASK_NAME", "LiteWifi Autostart UnitTest")
    def test_missing_task_is_reported_as_not_installed(self):
        fake = FakeTaskScheduler(
            query_error=_result(1, stderr=b"ERROR: The system cannot find the file specified."),
            listed_names=[r"\Microsoft\Windows\ScheduledTask",
                          r"\Other\LiteWifi Autostart UnitTest"],
        )
        with patch.object(autostart, "_run", side_effect=fake):
            status = autostart.get_autostart_status(TARGET)
        self.assertFalse(status.installed or status.enabled or status.is_active)
        self.assertEqual(fake.calls, [
            ["/Query", "/TN", autostart.TASK_NAME, "/XML", "ONE"],
            ["/Query", "/FO", "CSV", "/NH"],
        ])

    def test_task_listing_match_is_exact_and_ignores_subfolders_or_prefixes(self):
        name = "LiteWifi Autostart Listing Test"
        others = (
            '"\\Other\\' + name + '","N/A","Ready"\r\n'
            '"' + name + ' Old","N/A","Ready"\r\n'
            '"\\Other,' + name + '","N/A","Ready"\r\n'
        ).encode("utf-8")
        self.assertFalse(autostart._task_list_contains(others, name))
        root = ('"\\' + name + '","N/A","Ready"\r\n').encode("utf-8")
        self.assertTrue(autostart._task_list_contains(root, name))
        no_leading_slash = ('"' + name + '","N/A","Ready"\r\n').encode("utf-8")
        self.assertTrue(autostart._task_list_contains(no_leading_slash, name))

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
                self.assertEqual(os.path.dirname(seen_path), self.xml_dir.name, "任务 XML 只能写入受保护的状态目录")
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
        replies = iter([_result(0, text="SUCCESS"), _result(1), _result(0)])
        with patch.object(autostart, "_run", side_effect=lambda args, timeout=20.0: next(replies)) as run:
            status = autostart.set_autostart(False, TARGET)
        self.assertFalse(status.installed)
        self.assertEqual(run.call_args_list[0].args[0], ["/Delete", "/TN", autostart.TASK_NAME, "/F"])
        self.assertEqual(run.call_args_list[1].args[0], ["/Query", "/TN", autostart.TASK_NAME, "/XML", "ONE"])
        self.assertEqual(run.call_args_list[2].args[0], ["/Query", "/FO", "CSV", "/NH"])

    @patch.object(autostart, "TASK_NAME", "LiteWifi Autostart UnitTest")
    def test_already_missing_task_is_idempotent_even_if_delete_says_not_found(self):
        fake = FakeTaskScheduler(
            delete_error=_result(1, stderr=b"ERROR: The system cannot find the file specified."),
        )
        with patch.object(autostart, "_run", side_effect=fake):
            status = autostart.set_autostart(False, TARGET)
        self.assertFalse(status.installed)
        query = ["/Query", "/TN", autostart.TASK_NAME, "/XML", "ONE"]
        listing = ["/Query", "/FO", "CSV", "/NH"]
        self.assertEqual(fake.calls, [
            ["/Delete", "/TN", autostart.TASK_NAME, "/F"],
            query, listing, query, listing,
        ])

    @patch.object(autostart, "TASK_NAME", "LiteWifi Autostart UnitTest")
    def test_delete_failure_that_leaves_task_present_is_reported(self):
        replies = iter([_result(1, stderr=b"ERROR: Access is denied."), _result(0, text=_xml())])
        with patch.object(autostart, "_run", side_effect=lambda args, timeout=20.0: next(replies)):
            with self.assertRaises(AutostartError) as caught:
                autostart.set_autostart(False, TARGET)
        self.assertIn("无法关闭开机自启", str(caught.exception))
        self.assertIn("Access is denied", str(caught.exception))

    @patch.object(autostart, "TASK_NAME", "LiteWifi Autostart UnitTest")
    def test_query_failure_without_a_successful_listing_raises_instead_of_uninstalled(self):
        fake = FakeTaskScheduler(
            query_error=_result(1, stderr=b"ERROR: Access is denied."),
            list_error=_result(1, stderr=b"ERROR: Access is denied."),
        )
        with patch.object(autostart, "_run", side_effect=fake):
            with self.assertRaises(AutostartError) as caught:
                autostart.get_autostart_status(TARGET)
        message = str(caught.exception)
        self.assertIn("无法确认开机自启任务的状态", message)
        self.assertIn("管理员", message)
        self.assertIn("任务查询返回", message)
        self.assertIn("任务列表返回", message)
        self.assertIn("Access is denied", message)
        self.assertEqual(len(fake.calls), 2)

    @patch.object(autostart, "TASK_NAME", "LiteWifi Autostart UnitTest")
    def test_query_failure_for_task_still_in_listing_raises_instead_of_uninstalled(self):
        fake = FakeTaskScheduler(
            task_xml=_xml(),
            query_error=_result(1, stderr=b"ERROR: Access is denied."),
        )
        with patch.object(autostart, "_run", side_effect=fake):
            with self.assertRaises(AutostartError) as caught:
                autostart.get_autostart_status(TARGET)
        message = str(caught.exception)
        self.assertIn("仍存在开机自启任务", message)
        self.assertIn("无法读取其定义", message)
        self.assertIn("Access is denied", message)

    @patch.object(autostart, "TASK_NAME", "LiteWifi Autostart UnitTest")
    def test_clean_listing_with_only_lookalike_names_confirms_not_installed(self):
        fake = FakeTaskScheduler(
            query_error=_result(1, stderr=b"ERROR: The system cannot find the file specified."),
            listed_names=[r"\Other\LiteWifi Autostart UnitTest",
                          r"\LiteWifi Autostart UnitTest Old",
                          r"\Microsoft\Windows\Defrag\ScheduledDefrag"],
        )
        with patch.object(autostart, "_run", side_effect=fake):
            status = autostart.get_autostart_status(TARGET)
        self.assertFalse(status.installed)
        self.assertEqual(len(fake.calls), 2)

    @patch.object(autostart, "TASK_NAME", "LiteWifi Autostart UnitTest")
    def test_delete_failure_and_failed_readback_raises_without_claiming_success(self):
        original = _xml()
        fake = FakeTaskScheduler(
            task_xml=original,
            delete_error=_result(1, stderr=b"ERROR: Access is denied."),
            query_error=_result(1, stderr=b"ERROR: Access is denied."),
            list_error=_result(1, stderr=b"ERROR: Access is denied."),
        )
        with patch.object(autostart, "_run", side_effect=fake):
            with self.assertRaises(AutostartError) as caught:
                autostart.set_autostart(False, TARGET)
        message = str(caught.exception)
        self.assertIn("无法关闭开机自启", message)
        self.assertIn("且无法确认系统任务是否仍然存在", message)
        self.assertIn("管理员", message)
        self.assertIn("删除返回", message)
        self.assertIn("状态回读失败", message)
        self.assertIn("Access is denied", message)
        self.assertEqual(fake.task_xml, original)
        self.assertEqual(len(fake.calls), 3)

    @patch.object(autostart, "TASK_NAME", "LiteWifi Autostart UnitTest")
    def test_delete_failure_with_task_listed_after_inaccessible_readback_raises(self):
        fake = FakeTaskScheduler(
            task_xml=_xml(),
            delete_error=_result(1, stderr=b"ERROR: Access is denied."),
            query_error=_result(1, stderr=b"ERROR: Access is denied."),
        )
        with patch.object(autostart, "_run", side_effect=fake):
            with self.assertRaises(AutostartError) as caught:
                autostart.set_autostart(False, TARGET)
        message = str(caught.exception)
        self.assertIn("无法关闭开机自启", message)
        self.assertIn("仍存在开机自启任务", message)
        self.assertIn("Access is denied", message)
        self.assertIsNotNone(fake.task_xml)

    @patch.object(autostart, "TASK_NAME", "LiteWifi Autostart UnitTest")
    def test_post_delete_readback_failure_is_not_reported_as_disabled(self):
        fake = FakeTaskScheduler(
            task_xml=_xml(),
            delete_removes_task=False,
            query_error=_result(1, stderr=b"ERROR: Access is denied."),
            list_error=_result(1, stderr=b"ERROR: Access is denied."),
        )
        with patch.object(autostart, "_run", side_effect=fake):
            with self.assertRaises(AutostartError) as caught:
                autostart.set_autostart(False, TARGET)
        message = str(caught.exception)
        self.assertIn("无法确认开机自启任务的状态", message)
        self.assertNotIn("已请求关闭开机自启", message)
        self.assertEqual(fake.calls[0], ["/Delete", "/TN", autostart.TASK_NAME, "/F"])
        self.assertEqual(len(fake.calls), 3)

    @patch.object(autostart, "TASK_NAME", "LiteWifi Autostart UnitTest")
    def test_disable_raises_when_delete_reports_success_but_task_remains(self):
        fake = FakeTaskScheduler(task_xml=_xml(), delete_removes_task=False)
        with patch.object(autostart, "_run", side_effect=fake):
            with self.assertRaises(AutostartError) as caught:
                autostart.set_autostart(False, TARGET)
        self.assertIn("已请求关闭开机自启，但系统任务仍存在", str(caught.exception))
        self.assertEqual(len(fake.calls), 2)

    @patch.object(autostart, "TASK_NAME", "LiteWifi Autostart UnitTest")
    @patch.object(autostart, "_current_user_name", return_value=USER)
    def test_enable_readback_failure_after_create_is_not_reported_active(self, _user):
        fake = FakeTaskScheduler(
            query_error=_result(1, stderr=b"ERROR: Access is denied."),
            list_error=_result(1, stderr=b"ERROR: Access is denied."),
        )
        with patch.object(autostart, "_run", side_effect=fake):
            with self.assertRaises(AutostartError) as caught:
                autostart.set_autostart(True, TARGET)
        message = str(caught.exception)
        self.assertIn("无法确认开机自启任务的状态", message)
        self.assertEqual(fake.calls[0][0], "/Create")
        self.assertEqual(len(fake.calls), 3)

    def test_missing_schtasks_has_readable_error(self):
        with patch.object(autostart.subprocess, "run", side_effect=FileNotFoundError("schtasks")):
            with self.assertRaises(AutostartError) as caught:
                autostart.get_autostart_status(TARGET)
        self.assertIn("找不到 Windows 任务计划程序", str(caught.exception))


class AutostartTargetSecurityTests(unittest.TestCase):
    def _target(self, arguments=""):
        directory = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, directory, True)
        executable = os.path.join(directory, "canwifi.exe")
        with open(executable, "wb") as stream:
            stream.write(b"MZ")
        return AutostartTarget(executable, arguments, directory), directory

    def test_only_argument_free_executable_in_protected_directory_is_accepted(self):
        target, directory = self._target()
        with patch.object(autostart, "assess_directory_protection", return_value=SimpleNamespace(protected=True)) as assess:
            autostart._validate_autostart_target(target)
        assess.assert_called_once()
        self.assertEqual(os.path.normcase(str(assess.call_args.args[0])), os.path.normcase(directory))

    def test_unprotected_directory_is_rejected_before_registration(self):
        target, _ = self._target()
        with patch.object(autostart, "assess_directory_protection", return_value=SimpleNamespace(protected=False)), \
             patch.object(autostart, "_run") as run, \
             patch.object(autostart, "_current_user_name", return_value=USER):
            with self.assertRaises(AutostartError) as caught:
                autostart.set_autostart(True, target)
        self.assertIn("未受保护", str(caught.exception))
        self.assertIn("便携目录可直接运行", str(caught.exception))
        self.assertIn("受保护目录", str(caught.exception))
        run.assert_not_called()

    def test_arguments_are_rejected_so_no_writable_script_can_be_scheduled(self):
        target, _ = self._target(arguments=r'"D:\writable\main.py"')
        with patch.object(autostart, "assess_directory_protection") as assess:
            with self.assertRaises(AutostartError) as caught:
                autostart._validate_autostart_target(target)
        self.assertIn("不能附加脚本或命令行参数", str(caught.exception))
        assess.assert_not_called()

    def test_relative_missing_or_reparse_target_is_rejected(self):
        with self.assertRaises(AutostartError):
            autostart._validate_autostart_target(AutostartTarget("canwifi.exe", "", ""))
        with tempfile.TemporaryDirectory() as directory:
            missing = AutostartTarget(os.path.join(directory, "missing.exe"), "", directory)
            with self.assertRaises(AutostartError):
                autostart._validate_autostart_target(missing)
            existing = os.path.join(directory, "canwifi.exe")
            with open(existing, "wb") as stream:
                stream.write(b"MZ")
            with patch.object(autostart, "_has_reparse_point", return_value=True), \
                 patch.object(autostart, "assess_directory_protection", return_value=SimpleNamespace(protected=True)):
                with self.assertRaises(AutostartError):
                    autostart._validate_autostart_target(AutostartTarget(existing, "", directory))

    def test_other_executable_name_is_rejected_even_in_protected_directory(self):
        directory = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, directory, True)
        other = os.path.join(directory, "other-tool.exe")
        with open(other, "wb") as stream:
            stream.write(b"MZ")
        with patch.object(autostart, "assess_directory_protection", return_value=SimpleNamespace(protected=True)):
            with self.assertRaises(AutostartError) as caught:
                autostart._validate_autostart_target(AutostartTarget(other, "", directory))
        self.assertIn("只能直接启动安装目录中的 canwifi.exe", str(caught.exception))

    def test_xml_directory_maps_protection_failure_to_autostart_error(self):
        from core.protected_paths import ProtectedPathError

        with patch.object(autostart, "ensure_state_subdirectory", side_effect=ProtectedPathError("拒绝不安全目录")):
            with self.assertRaises(AutostartError) as caught:
                autostart._autostart_xml_directory()
        self.assertIn("拒绝不安全目录", str(caught.exception))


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
