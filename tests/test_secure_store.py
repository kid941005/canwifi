"""Windows DPAPI 设置保护的回归测试；仅测试测试进程自身的数据。"""

import base64
import unittest
from unittest.mock import patch

from core.secure_store import (
    SECRET_PREFIX,
    SecretStoreError,
    is_protected_secret,
    protect_secret,
    unprotect_secret,
)


class SecureStoreTests(unittest.TestCase):
    def test_round_trip_uses_encrypted_prefixed_value(self):
        plain = "Pässwörd-123!"
        stored = protect_secret(plain)
        self.assertTrue(stored.startswith(SECRET_PREFIX))
        self.assertNotIn(plain, stored)
        self.assertTrue(is_protected_secret(stored))
        self.assertEqual(unprotect_secret(stored), plain)

    def test_different_calls_do_not_return_plaintext(self):
        stored = protect_secret("abcdefgh")
        self.assertGreater(len(stored), len("abcdefgh"))
        self.assertFalse(is_protected_secret("abcdefgh"))

    def test_empty_values_remain_empty(self):
        self.assertEqual(protect_secret(""), "")
        self.assertEqual(unprotect_secret(""), "")

    def test_legacy_plaintext_is_returned_for_migration(self):
        self.assertEqual(unprotect_secret("OldPlain123"), "OldPlain123")
        self.assertFalse(is_protected_secret("OldPlain123"))

    def test_malformed_ciphertext_raises_actionable_error_without_leaking_value(self):
        for bad in ("dpapi:%%%not-base64%%%", "dpapi:", "dpapi:" + base64.b64encode(b"garbage").decode()):
            with self.subTest(bad=bad[:20]):
                with self.assertRaises(SecretStoreError) as ctx:
                    unprotect_secret(bad)
                self.assertIn("无法解密", str(ctx.exception))
                self.assertIn("重新输入", str(ctx.exception))
                self.assertNotIn(bad, str(ctx.exception))

    def test_encrypt_failure_raises_instead_of_returning_plaintext(self):
        with patch("win32crypt.CryptProtectData", side_effect=OSError("模拟失败")):
            with self.assertRaises(SecretStoreError) as ctx:
                protect_secret("Secret123!")
        self.assertIn("无法用 Windows DPAPI 加密", str(ctx.exception))
        self.assertNotIn("Secret123!", str(ctx.exception))

    def test_decrypt_failure_is_wrapped_as_store_error(self):
        stored = protect_secret("Secret123!")
        with patch("win32crypt.CryptUnprotectData", side_effect=OSError("模拟失败")):
            with self.assertRaises(SecretStoreError) as ctx:
                unprotect_secret(stored)
        self.assertIn("可能由其他 Windows 用户或计算机加密", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
