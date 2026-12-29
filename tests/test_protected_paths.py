"""受保护安装目录与管理员状态目录的判定和强制门禁测试（不改系统 ACL）。"""

import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from core import protected_paths
from core.protected_paths import (
    DirectorySecurity,
    ProtectedPathError,
    assess_directory_protection,
    assess_directory_security,
    ensure_protected_install_directory,
    ensure_state_subdirectory,
)


ADMIN = "S-1-5-32-544"
SYSTEM = "S-1-5-18"
USER = "S-1-5-21-1000"
FILE_WRITE = 0x00000002
GENERIC_WRITE = 0x40000000
GENERIC_READ = 0x80000000
ACCESS_ALLOWED = 0
ACCESS_DENIED = 1


def _security(*aces, owner=ADMIN):
    return DirectorySecurity(owner, tuple(aces))


class ProtectionDecisionTests(unittest.TestCase):
    def test_owner_and_writers_trusted_is_protected(self):
        security = _security((ACCESS_ALLOWED, 0, GENERIC_READ | 0x20, USER), owner=ADMIN)
        result = assess_directory_security(security)
        self.assertTrue(result.protected)
        self.assertEqual(result.reasons, ())

    def test_untrusted_owner_or_any_write_grant_is_not_protected(self):
        self.assertEqual(assess_directory_security(_security(owner=USER)).reasons, ("owner_untrusted",))
        for mask in (FILE_WRITE, GENERIC_WRITE, 0x00010000, 0x00040000, 0x00080000, 0x02000000):
            result = assess_directory_security(_security((ACCESS_ALLOWED, 0, mask, USER)))
            self.assertFalse(result.protected, hex(mask))
            self.assertEqual(result.reasons, ("untrusted_writer",))

    def test_deny_ace_does_not_grant_write(self):
        result = assess_directory_security(_security((ACCESS_DENIED, 0, GENERIC_WRITE, USER)))
        self.assertTrue(result.protected)

    def test_unknown_security_descriptor_is_never_trusted(self):
        self.assertEqual(assess_directory_security(None).reasons, ("security_unavailable",))

    def test_creator_owner_inherit_only_entry_is_allowed_but_explicit_write_is_not(self):
        allowed = _security((ACCESS_ALLOWED, 0x0A, GENERIC_WRITE, "S-1-3-0"))
        self.assertTrue(assess_directory_security(allowed).protected)
        explicit = _security((ACCESS_ALLOWED, 0, FILE_WRITE, "S-1-3-0"))
        self.assertFalse(assess_directory_security(explicit).protected)

    def test_missing_file_and_directory_are_not_protected(self):
        with tempfile.TemporaryDirectory() as directory:
            result = assess_directory_protection(directory)
            self.assertFalse(result.protected)
            self.assertTrue(set(result.reasons) & {"owner_untrusted", "untrusted_writer"}, result.reasons)
            missing = os.path.join(directory, "missing")
            self.assertEqual(assess_directory_protection(missing).reasons, ("missing",))
            file_path = os.path.join(directory, "file.bin")
            with open(file_path, "wb") as stream:
                stream.write(b"x")
            self.assertEqual(assess_directory_protection(file_path).reasons, ("not_directory",))


class ProtectedInstallGateTests(unittest.TestCase):
    def test_real_program_files_is_protected_and_default_install_is_under_it(self):
        program_files = protected_paths.program_files_dir()
        self.assertTrue(program_files.is_absolute())
        self.assertEqual(protected_paths.default_install_dir().parent, program_files)
        assessment = assess_directory_protection(program_files)
        self.assertTrue(assessment.protected, assessment.reasons)

    def test_temporary_user_writable_directory_is_rejected_by_gate(self):
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaises(ProtectedPathError) as caught:
                ensure_protected_install_directory(directory)
            self.assertIn("受保护", str(caught.exception))

    def test_gate_returns_path_only_after_protection_check_passes(self):
        with tempfile.TemporaryDirectory() as directory:
            with patch.object(protected_paths, "assess_directory_protection", return_value=SimpleNamespace(protected=True)):
                self.assertEqual(ensure_protected_install_directory(directory), Path(directory))

    def test_known_folder_failure_is_reported_not_defaulted(self):
        with patch.object(protected_paths.ctypes.windll.shell32, "SHGetFolderPathW", return_value=5):
            with self.assertRaises(ProtectedPathError):
                protected_paths._known_folder(0x26)


class StateDirectoryTests(unittest.TestCase):
    def test_unknown_state_leaf_is_rejected_before_touching_disk(self):
        with patch.object(protected_paths, "common_app_data_dir") as known:
            with self.assertRaises(ProtectedPathError):
                ensure_state_subdirectory("..\\evil")
        known.assert_not_called()

    def test_existing_unprotected_state_directory_is_refused_not_repaired(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "recovery"
            target.mkdir()
            with patch.object(protected_paths, "assess_directory_protection", return_value=SimpleNamespace(protected=False)):
                with self.assertRaises(ProtectedPathError) as caught:
                    protected_paths._ensure_private_directory(target)
            self.assertIn("不安全", str(caught.exception))
            self.assertTrue(target.is_dir())

    def test_creation_applies_private_acl_and_rechecks_before_use(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "autostart"
            with patch.object(protected_paths, "_apply_private_security") as apply, \
                 patch.object(protected_paths, "assess_directory_protection", return_value=SimpleNamespace(protected=True)) as assess:
                result = protected_paths._ensure_private_directory(target)
            self.assertEqual(result, target)
            self.assertTrue(target.is_dir())
            apply.assert_called_once_with(str(target))
            assess.assert_called_once_with(target)

    def test_new_directory_failing_post_creation_assessment_is_not_used(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "recovery"
            with patch.object(protected_paths, "_apply_private_security"), \
                 patch.object(protected_paths, "assess_directory_protection", return_value=SimpleNamespace(protected=False)):
                with self.assertRaises(ProtectedPathError) as caught:
                    protected_paths._ensure_private_directory(target)
            self.assertIn("未通过安全校验", str(caught.exception))
            self.assertFalse(target.exists(), "未通过校验的新建空目录不应残留")

    def test_creation_failure_is_wrapped_without_leaking_system_details(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "recovery"
            with patch.object(protected_paths, "_apply_private_security", side_effect=OSError("secret-detail")):
                with self.assertRaises(ProtectedPathError) as caught:
                    protected_paths._ensure_private_directory(target)
            self.assertNotIn("secret-detail", str(caught.exception))
            self.assertFalse(target.exists(), "ACL 设置失败后应尝试移除本次新建的空目录")


if __name__ == "__main__":
    unittest.main()
