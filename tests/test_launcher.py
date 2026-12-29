"""升级启动路径的离线测试：不结束真实进程，只验证身份筛选与安全边界。"""

import unittest
from unittest.mock import patch

from core import launcher
from core.launcher import LegacyProcess


class AccessDenied(Exception):
    winerror = 5


class LegacyDiscoveryTests(unittest.TestCase):
    def test_only_known_published_old_names_from_other_paths_are_selected(self):
        pids = [101, 102, 103, 104, 105, 106]
        paths = {
            101: r"D:\LiteWifi\dist\WiFi热点管理工具-5GHz修复版.exe",
            102: r"D:\new\WiFi热点管理工具-5GHz修复版-v3.exe",
            103: r"D:\LiteWifi\dist\WiFi热点管理工具-5GHz修复版-v2.exe",
            104: r"D:\other\unrelated.exe",
            105: r"D:\LiteWifi\dist\WiFi热点管理工具.exe",
            106: r"",
        }
        with patch.object(launcher.win32process, "EnumProcesses", return_value=pids), \
             patch.object(launcher, "_query_image_path", side_effect=lambda pid: paths[pid]):
            found = launcher.find_legacy_instances(paths[102])
        self.assertEqual([p.pid for p in found], [101, 103, 105])
        self.assertEqual(found[0].path, paths[101])

    def test_v3_is_detected_as_a_released_old_name_for_120(self):
        current = r"D:\LiteWifi\dist\WiFi热点管理工具-1.2.0.exe"
        with patch.object(launcher.win32process, "EnumProcesses", return_value=[301]), \
             patch.object(launcher, "_query_image_path", return_value=r"D:\LiteWifi\dist\WiFi热点管理工具-5GHz修复版-v3.exe"):
            found = launcher.find_legacy_instances(current)
        self.assertEqual([p.pid for p in found], [301])

    def test_v12_is_detected_as_released_old_name_for_130(self):
        current = r"D:\LiteWifi\dist\WiFi热点管理工具-1.3.0.exe"
        with patch.object(launcher.win32process, "EnumProcesses", return_value=[302]), \
             patch.object(launcher, "_query_image_path", return_value=r"D:\LiteWifi\dist\WiFi热点管理工具-1.2.0.exe"):
            found = launcher.find_legacy_instances(current)
        self.assertEqual([p.pid for p in found], [302])

    def test_v13_is_detected_as_released_old_name_for_140(self):
        current = r"D:\LiteWifi\dist\WiFi热点管理工具-1.4.0.exe"
        with patch.object(launcher.win32process, "EnumProcesses", return_value=[303]), \
             patch.object(launcher, "_query_image_path", return_value=r"D:\LiteWifi\dist\WiFi热点管理工具-1.3.0.exe"):
            found = launcher.find_legacy_instances(current)
        self.assertEqual([p.pid for p in found], [303])

    def test_v14_is_detected_as_released_old_name_for_150(self):
        current = r"D:\LiteWifi\dist\WiFi热点管理工具-1.5.0.exe"
        with patch.object(launcher.win32process, "EnumProcesses", return_value=[304]), \
             patch.object(launcher, "_query_image_path", return_value=r"D:\LiteWifi\dist\WiFi热点管理工具-1.4.0.exe"):
            found = launcher.find_legacy_instances(current)
        self.assertEqual([p.pid for p in found], [304])

    def test_v15_is_detected_as_released_old_name_for_160(self):
        current = r"D:\LiteWifi\dist\WiFi热点管理工具-1.6.0.exe"
        with patch.object(launcher.win32process, "EnumProcesses", return_value=[305]), \
             patch.object(launcher, "_query_image_path", return_value=r"D:\LiteWifi\dist\WiFi热点管理工具-1.5.0.exe"):
            found = launcher.find_legacy_instances(current)
        self.assertEqual([p.pid for p in found], [305])


    def test_v16_is_detected_as_a_released_old_name_for_170(self):
        current = r"D:\LiteWifi\dist\WiFi热点管理工具-1.7.0.exe"
        with patch.object(launcher.win32process, "EnumProcesses", return_value=[306]), \
             patch.object(launcher, "_query_image_path", return_value=r"D:\LiteWifi\dist\WiFi热点管理工具-1.6.0.exe"):
            found = launcher.find_legacy_instances(current)
        self.assertEqual([p.pid for p in found], [306])

    def test_v17_is_detected_as_a_released_old_name_for_171(self):
        current = r"D:\LiteWifi\dist\WiFi热点管理工具-1.7.1.exe"
        with patch.object(launcher.win32process, "EnumProcesses", return_value=[307]), \
             patch.object(launcher, "_query_image_path", return_value=r"D:\LiteWifi\dist\WiFi热点管理工具-1.7.0.exe"):
            found = launcher.find_legacy_instances(current)
        self.assertEqual([p.pid for p in found], [307])

    def test_previous_nonbranded_171_candidate_is_replaced_by_canwifi_171(self):
        current = r"D:\canwifi\canwifi-1.7.1.exe"
        with patch.object(launcher.win32process, "EnumProcesses", return_value=[308]), \
             patch.object(launcher, "_query_image_path", return_value=r"D:\LiteWifi\dist\WiFi热点管理工具-1.7.1.exe"):
            found = launcher.find_legacy_instances(current)
        self.assertEqual([p.pid for p in found], [308])

    def test_previous_canwifi_171_is_detected_as_an_old_release_for_172(self):
        current = r"D:\canwifi\canwifi-1.7.2.exe"
        with patch.object(launcher.win32process, "EnumProcesses", return_value=[309]), \
             patch.object(launcher, "_query_image_path", return_value=r"D:\canwifi\canwifi-1.7.1.exe"):
            found = launcher.find_legacy_instances(current)
        self.assertEqual([p.pid for p in found], [309])

    def test_previous_canwifi_173_is_detected_as_an_old_release_for_174(self):
        current = r"D:\canwifi\canwifi-1.7.4.exe"
        with patch.object(launcher.win32process, "EnumProcesses", return_value=[310]), \
             patch.object(launcher, "_query_image_path", return_value=r"D:\canwifi\canwifi-1.7.3.exe"):
            found = launcher.find_legacy_instances(current)
        self.assertEqual([p.pid for p in found], [310])

    def test_previous_canwifi_174_is_detected_as_an_old_release_for_175(self):
        current = r"D:\canwifi\canwifi-1.7.5.exe"
        with patch.object(launcher.win32process, "EnumProcesses", return_value=[311]), \
             patch.object(launcher, "_query_image_path", return_value=r"D:\canwifi\canwifi-1.7.4.exe"):
            found = launcher.find_legacy_instances(current)
        self.assertEqual([p.pid for p in found], [311])

    def test_previous_canwifi_175_is_detected_as_an_old_release_for_176(self):
        current = r"D:\canwifi\canwifi-1.7.6.exe"
        with patch.object(launcher.win32process, "EnumProcesses", return_value=[312]), \
             patch.object(launcher, "_query_image_path", return_value=r"D:\canwifi\canwifi-1.7.5.exe"):
            found = launcher.find_legacy_instances(current)
        self.assertEqual([p.pid for p in found], [312])

    def test_previous_canwifi_176_is_detected_as_an_old_release_for_177(self):
        current = r"D:\canwifi\canwifi-1.7.7.exe"
        with patch.object(launcher.win32process, "EnumProcesses", return_value=[313]), \
             patch.object(launcher, "_query_image_path", return_value=r"D:\canwifi\canwifi-1.7.6.exe"):
            found = launcher.find_legacy_instances(current)
        self.assertEqual([p.pid for p in found], [313])

    def test_previous_canwifi_177_is_detected_as_an_old_release_for_178(self):
        current = r"D:\canwifi\canwifi-1.7.8.exe"
        with patch.object(launcher.win32process, "EnumProcesses", return_value=[314]), \
             patch.object(launcher, "_query_image_path", return_value=r"D:\canwifi\canwifi-1.7.7.exe"):
            found = launcher.find_legacy_instances(current)
        self.assertEqual([p.pid for p in found], [314])

    def test_previous_canwifi_178_is_detected_as_an_old_release_for_179(self):
        current = r"D:\canwifi\canwifi-1.7.9.exe"
        with patch.object(launcher.win32process, "EnumProcesses", return_value=[315]), \
             patch.object(launcher, "_query_image_path", return_value=r"D:\canwifi\canwifi-1.7.8.exe"):
            found = launcher.find_legacy_instances(current)
        self.assertEqual([p.pid for p in found], [315])

    def test_previous_canwifi_179_is_detected_as_an_old_release_for_1710(self):
        current = r"D:\canwifi\canwifi-1.7.10.exe"
        with patch.object(launcher.win32process, "EnumProcesses", return_value=[316]), \
             patch.object(launcher, "_query_image_path", return_value=r"D:\canwifi\canwifi-1.7.9.exe"):
            found = launcher.find_legacy_instances(current)
        self.assertEqual([p.pid for p in found], [316])

    def test_previous_canwifi_1710_is_detected_as_an_old_release_for_1711(self):
        current = r"D:\canwifi\canwifi-1.7.11.exe"
        with patch.object(launcher.win32process, "EnumProcesses", return_value=[317]), \
             patch.object(launcher, "_query_image_path", return_value=r"D:\canwifi\canwifi-1.7.10.exe"):
            found = launcher.find_legacy_instances(current)
        self.assertEqual([p.pid for p in found], [317])

    def test_previous_canwifi_1711_is_detected_as_an_old_release_for_1712(self):
        current = r"D:\canwifi\canwifi-1.7.12.exe"
        with patch.object(launcher.win32process, "EnumProcesses", return_value=[318]), \
             patch.object(launcher, "_query_image_path", return_value=r"D:\canwifi\canwifi-1.7.11.exe"):
            found = launcher.find_legacy_instances(current)
        self.assertEqual([p.pid for p in found], [318])

    def test_previous_canwifi_1712_is_detected_as_an_old_release_for_1713(self):
        current = r"D:\canwifi\canwifi-1.7.13.exe"
        with patch.object(launcher.win32process, "EnumProcesses", return_value=[319]), \
             patch.object(launcher, "_query_image_path", return_value=r"D:\canwifi\canwifi-1.7.12.exe"):
            found = launcher.find_legacy_instances(current)
        self.assertEqual([p.pid for p in found], [319])

    def test_previous_canwifi_1713_is_detected_as_an_old_release_for_1714(self):
        current = r"D:\canwifi\canwifi-1.7.14.exe"
        with patch.object(launcher.win32process, "EnumProcesses", return_value=[320]), \
             patch.object(launcher, "_query_image_path", return_value=r"D:\canwifi\canwifi-1.7.13.exe"):
            found = launcher.find_legacy_instances(current)
        self.assertEqual([p.pid for p in found], [320])

    def test_previous_canwifi_1714_is_detected_as_an_old_release_for_180(self):
        current = r"D:\canwifi\canwifi-1.8.0.exe"
        with patch.object(launcher.win32process, "EnumProcesses", return_value=[321]), \
             patch.object(launcher, "_query_image_path", return_value=r"D:\canwifi\canwifi-1.7.14.exe"):
            found = launcher.find_legacy_instances(current)
        self.assertEqual([p.pid for p in found], [321])

    def test_previous_canwifi_180_is_detected_as_an_old_release_for_181(self):
        current = r"D:\canwifi\canwifi-1.8.1.exe"
        with patch.object(launcher.win32process, "EnumProcesses", return_value=[322]), \
             patch.object(launcher, "_query_image_path", return_value=r"D:\canwifi\canwifi-1.8.0.exe"):
            found = launcher.find_legacy_instances(current)
        self.assertEqual([p.pid for p in found], [322])

    def test_current_executable_is_never_treated_as_old_even_if_user_renamed_it(self):
        current = r"D:\LiteWifi\dist\WiFi热点管理工具-5GHz修复版.exe"
        with patch.object(launcher.win32process, "EnumProcesses", return_value=[201, 202]), \
             patch.object(launcher, "_query_image_path", side_effect=[current, r"D:\LiteWifi\dist\WiFi热点管理工具.exe"]):
            found = launcher.find_legacy_instances(current)
        self.assertEqual([p.pid for p in found], [202])

    def test_previous_canwifi_181_is_detected_as_an_old_release_for_182_onedir(self):
        current = r"D:\Program Files\canwifi\canwifi.exe"
        with patch.object(launcher.win32process, "EnumProcesses", return_value=[323]), \
             patch.object(launcher, "_query_image_path", return_value=r"D:\canwifi\canwifi-1.8.1.exe"):
            found = launcher.find_legacy_instances(current)
        self.assertEqual([p.pid for p in found], [323])

    def test_enumeration_failure_is_fail_safe(self):
        with patch.object(launcher.win32process, "EnumProcesses", side_effect=OSError("denied")):
            self.assertEqual(launcher.find_legacy_instances(r"D:\v3.exe"), ())


class SafeTerminationTests(unittest.TestCase):
    def test_terminates_verified_pid_and_waits_for_exit(self):
        handle = object()
        with patch.object(launcher.win32api, "OpenProcess", return_value=handle) as opened, \
             patch.object(launcher.win32api, "TerminateProcess") as terminated, \
             patch.object(launcher.win32event, "WaitForSingleObject", return_value=launcher.win32event.WAIT_OBJECT_0) as waited, \
             patch.object(launcher.win32api, "CloseHandle") as closed:
            self.assertTrue(launcher.terminate_process(4242, timeout=2.0))
        opened.assert_called_once_with(launcher._TERMINATE_ACCESS, False, 4242)
        terminated.assert_called_once_with(handle, 1)
        self.assertEqual(waited.call_args.args[0], handle)
        self.assertGreaterEqual(waited.call_args.args[1], 0)
        closed.assert_called_once_with(handle)

    def test_access_denied_is_reported_not_retried(self):
        with patch.object(launcher.win32api, "OpenProcess", side_effect=AccessDenied()):
            self.assertFalse(launcher.terminate_process(4242))

    def test_already_exited_process_counts_as_gone(self):
        error = AccessDenied()
        error.winerror = 87
        with patch.object(launcher.win32api, "OpenProcess", side_effect=error):
            self.assertTrue(launcher.terminate_process(4242))

    def test_all_old_processes_must_be_confirmed_gone(self):
        items = (LegacyProcess(1, "a"), LegacyProcess(2, "b"))
        with patch.object(launcher, "terminate_process", return_value=True) as term:
            self.assertTrue(launcher.terminate_legacy_instances(items, timeout=5.0))
            self.assertEqual([call.args[0] for call in term.call_args_list], [1, 2])
        with patch.object(launcher, "terminate_process", side_effect=[True, False]):
            self.assertFalse(launcher.terminate_legacy_instances(items, timeout=5.0))
        with patch.object(launcher, "terminate_process") as term:
            self.assertTrue(launcher.terminate_legacy_instances(()))
            term.assert_not_called()


if __name__ == "__main__":
    unittest.main()
