"""用 Windows DPAPI 保护保存在本机设置里的热点密码。"""

from __future__ import annotations

import base64
import sys


SECRET_PREFIX = "dpapi:"


class SecretStoreError(RuntimeError):
    """当前用户无法加密或解密已保存的凭据。"""


def protect_secret(value: str) -> str:
    """返回带前缀的 DPAPI 密文；空字符串保持为空。绝不回退为明文。"""
    if not value:
        return ""
    if sys.platform != "win32":
        raise SecretStoreError("热点密码加密依赖 Windows DPAPI，当前系统不受支持。")
    try:
        import win32crypt
    except ImportError as exc:
        raise SecretStoreError("缺少 Windows 凭据保护组件，无法安全保存热点密码。") from exc
    try:
        protected = win32crypt.CryptProtectData(value.encode("utf-8"), "canwifi hotspot password", None, None, None, 0)
    except Exception as exc:
        raise SecretStoreError("无法用 Windows DPAPI 加密热点密码，本次未覆盖已保存的密码。") from exc
    return SECRET_PREFIX + base64.b64encode(protected).decode("ascii")


def is_protected_secret(stored: str) -> bool:
    return isinstance(stored, str) and stored.startswith(SECRET_PREFIX)


def unprotect_secret(stored: str) -> str:
    """解密 DPAPI 值；返回旧版本遗留的明文值以便迁移。损坏密文会明确报错。"""
    if not stored:
        return ""
    if not is_protected_secret(stored):
        return stored  # 迁移 1.7.1 及更早版本保存在 QSettings 中的明文。
    if sys.platform != "win32":
        raise SecretStoreError("无法解密已保存的热点密码：需要 Windows DPAPI。请重新输入密码。")
    try:
        import win32crypt
    except ImportError as exc:
        raise SecretStoreError("缺少 Windows 凭据保护组件，无法读取已保存的热点密码。请重新输入密码。") from exc
    try:
        payload = stored[len(SECRET_PREFIX):].encode("ascii")
        protected = base64.b64decode(payload, validate=True)
        data = win32crypt.CryptUnprotectData(protected, None, None, None, 0)[1]
        return data.decode("utf-8")
    except Exception as exc:
        raise SecretStoreError("无法解密已保存的热点密码：它可能由其他 Windows 用户或计算机加密，或已损坏。请重新输入热点密码。") from exc
