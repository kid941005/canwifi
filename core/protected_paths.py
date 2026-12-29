"""受保护的安装目录、状态目录与 ACL 判定（仅 Windows）。

安装目录必须位于管理员保护路径：目录本身及所有可写 ACE 的受托者只能是
SYSTEM / Administrators / TrustedInstaller 等受信任主体；普通用户、
Authenticated Users、Everyone、Users 等不得拥有写入、改 ACL 或删除权限。
未知或不完整的安全描述符按“不受保护”处理（fail closed）。
"""

from __future__ import annotations

import ctypes
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

PROTECTED_INSTALL_MESSAGE = (
    "canwifi 必须从受保护的管理员安装目录运行（默认 C:\\Program Files\\canwifi）。"
    "当前程序所在目录允许普通用户或其他不受信任的主体写入，继续运行可能让高权限进程加载被替换的程序或原生助手。"
    "请使用安装包重新安装到受保护目录，不要从下载目录或桌面直接运行。"
)

_TRUSTED_WRITERS = frozenset({
    "S-1-5-18",  # SYSTEM
    "S-1-5-32-544",  # Administrators
    "S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464",  # TrustedInstaller
})
# CREATOR OWNER 仅以继承形式出现在受保护目录上：子对象的新所有者由系统分配。
_TRUSTED_INHERIT_WRITERS = frozenset({"S-1-3-0"})

# 写入、追加、删除、改权限、改所有者等可导致代码替换或权限提升的访问位。
_WRITE_MASK = (
    0x00000002  # FILE_WRITE_DATA / FILE_ADD_FILE
    | 0x00000004  # FILE_APPEND_DATA / FILE_ADD_SUBDIRECTORY
    | 0x00000010  # FILE_WRITE_EA
    | 0x00000040  # FILE_DELETE_CHILD
    | 0x00000100  # FILE_WRITE_ATTRIBUTES
    | 0x00010000  # DELETE
    | 0x00040000  # WRITE_DAC
    | 0x00080000  # WRITE_OWNER
    | 0x01000000  # ACCESS_SYSTEM_SECURITY
    | 0x02000000  # MAXIMUM_ALLOWED
    | 0x10000000  # GENERIC_ALL
    | 0x40000000  # GENERIC_WRITE
)
_CSIDL_PROGRAM_FILES = 0x26
_CSIDL_COMMON_APPDATA = 0x23
_STATE_LEAF_NAMES = frozenset({"recovery", "autostart"})
_ACL_READ = 0x00020000  # READ_CONTROL


class ProtectedPathError(RuntimeError):
    """安装/状态目录不满足保护要求，消息不含任何 SID 或路径细节。"""


@dataclass(frozen=True)
class DirectorySecurity:
    owner_sid: str
    aces: tuple  # (ace_type, ace_flags, access_mask, sid)


@dataclass(frozen=True)
class ProtectionAssessment:
    protected: bool
    reasons: tuple


def _known_folder(csidl: int) -> Path:
    """通过 Known Folder API 取系统目录，不信任可被改写的环境变量。"""
    buffer = ctypes.create_unicode_buffer(260)
    result = ctypes.windll.shell32.SHGetFolderPathW(None, csidl, None, 0, buffer)
    if result != 0 or not buffer.value:
        raise ProtectedPathError("无法获取 Windows 受保护系统目录。")
    return Path(buffer.value)


def program_files_dir() -> Path:
    return _known_folder(_CSIDL_PROGRAM_FILES)


def common_app_data_dir() -> Path:
    return _known_folder(_CSIDL_COMMON_APPDATA)


def default_install_dir() -> Path:
    return program_files_dir() / "canwifi"


def state_root_dir() -> Path:
    return common_app_data_dir() / "canwifi" / "state"


def _has_reparse_point(path: str) -> bool:
    try:
        attrs = ctypes.windll.kernel32.GetFileAttributesW(str(path))
    except Exception:
        return True
    if attrs == 0xFFFFFFFF:
        return False
    return bool(attrs & 0x400)  # FILE_ATTRIBUTE_REPARSE_POINT


def _read_security(path: str) -> DirectorySecurity:
    import win32security

    descriptor = win32security.GetFileSecurity(
        str(path), win32security.DACL_SECURITY_INFORMATION | win32security.OWNER_SECURITY_INFORMATION
    )
    owner = win32security.ConvertSidToStringSid(descriptor.GetSecurityDescriptorOwner())
    dacl = descriptor.GetSecurityDescriptorDacl()
    aces = []
    if dacl is not None:
        for index in range(dacl.GetAceCount()):
            (ace_type, ace_flags), mask, sid = dacl.GetAce(index)
            aces.append((int(ace_type), int(ace_flags), int(mask), win32security.ConvertSidToStringSid(sid)))
    return DirectorySecurity(owner_sid=str(owner), aces=tuple(aces))


def assess_directory_security(security: Optional[DirectorySecurity]) -> ProtectionAssessment:
    """纯判定：给出受保护结论与原因代码；未知安全描述符不视为受保护。"""
    if security is None:
        return ProtectionAssessment(False, ("security_unavailable",))
    reasons = []
    if security.owner_sid not in _TRUSTED_WRITERS:
        reasons.append("owner_untrusted")
    for ace_type, ace_flags, mask, sid in security.aces:
        if ace_type != 0:  # 只评估 ACCESS_ALLOWED；拒绝 ACE 不会授予写权限
            continue
        if not ((mask & 0xFFFFFFFF) & _WRITE_MASK):
            continue
        if sid in _TRUSTED_WRITERS:
            continue
        if sid in _TRUSTED_INHERIT_WRITERS and (ace_flags & 0x0A):  # INHERIT_ONLY_ACE|INHERITED_ACE
            continue
        reasons.append("untrusted_writer")
        break
    return ProtectionAssessment(not reasons, tuple(reasons))


def assess_directory_protection(path: os.PathLike | str) -> ProtectionAssessment:
    """读取目录安全描述符并判定；不跟随重解析点，不修改任何 ACL。"""
    text = os.fspath(path)
    if not os.path.lexists(text):
        return ProtectionAssessment(False, ("missing",))
    if _has_reparse_point(text) or os.path.islink(text):
        return ProtectionAssessment(False, ("reparse_point",))
    if not os.path.isdir(text):
        return ProtectionAssessment(False, ("not_directory",))
    try:
        security = _read_security(text)
    except Exception:
        return ProtectionAssessment(False, ("security_unavailable",))
    return assess_directory_security(security)


def ensure_protected_install_directory(path: os.PathLike | str) -> Path:
    """打包版启动与原生助手执行前的强制门禁；不满足即抛出。"""
    resolved = Path(path)
    assessment = assess_directory_protection(resolved)
    if not assessment.protected:
        raise ProtectedPathError(PROTECTED_INSTALL_MESSAGE)
    return resolved


def _apply_private_security(path: str) -> None:
    """新建状态目录：所有者 Administrators，DACL 仅 SYSTEM 与 Administrators 完全控制。"""
    import win32con
    import win32security

    administrators = win32security.ConvertStringSidToSid("S-1-5-32-544")
    system = win32security.ConvertStringSidToSid("S-1-5-18")
    acl = win32security.ACL()
    flags = win32security.SUB_CONTAINERS_AND_OBJECTS_INHERIT
    acl.AddAccessAllowedAceEx(win32security.ACL_REVISION, flags, win32con.GENERIC_ALL, administrators)
    acl.AddAccessAllowedAceEx(win32security.ACL_REVISION, flags, win32con.GENERIC_ALL, system)
    info = (
        win32security.DACL_SECURITY_INFORMATION
        | win32security.PROTECTED_DACL_SECURITY_INFORMATION
        | win32security.OWNER_SECURITY_INFORMATION
    )
    win32security.SetNamedSecurityInfo(str(path), win32security.SE_FILE_OBJECT, info, administrators, None, acl, None)


def _ensure_private_directory(path: Path) -> Path:
    """逐级创建受保护状态目录；已有目录若已不受保护则拒绝继续，不静默改宽/修复。"""
    if os.path.lexists(path):
        assessment = assess_directory_protection(path)
        if not assessment.protected:
            raise ProtectedPathError("canwifi 的受保护状态目录不安全或无法验证，已停止写入恢复记录或自启定义。")
        return path
    try:
        os.mkdir(path)
        _apply_private_security(str(path))
    except ProtectedPathError:
        raise
    except Exception as exc:
        # 新建后设置 ACL 失败时，目录仍带继承的普通用户写权限；尝试移除这个
        # 仅由本次创建的空目录，避免残留一个以后永远无法通过校验的目录。
        try:
            os.rmdir(path)
        except OSError:
            pass
        raise ProtectedPathError("无法创建仅管理员可写的 canwifi 状态目录。请确认以管理员身份运行。") from exc
    assessment = assess_directory_protection(path)
    if not assessment.protected:
        try:
            os.rmdir(path)
        except OSError:
            pass
        raise ProtectedPathError("新建的 canwifi 状态目录未通过安全校验，已停止写入恢复记录或自启定义。")
    return path


def ensure_state_subdirectory(name: str) -> Path:
    """返回受保护的 ProgramData\\canwifi\\state\\<name> 子目录，按需创建。"""
    if name not in _STATE_LEAF_NAMES:
        raise ProtectedPathError("未知的 canwifi 状态目录。")
    base = common_app_data_dir()
    if assess_directory_protection(base).protected is not True and not os.path.isdir(base):
        raise ProtectedPathError("Windows 公共应用数据目录不可用。")
    root = base / "canwifi" / "state"
    _ensure_private_directory(base / "canwifi")
    _ensure_private_directory(root)
    return _ensure_private_directory(root / name)
