"""Windows 登录自启：管理一个指向当前 canwifi 的当前用户任务计划。

自启只负责在用户登录后打开应用，不代替用户开启热点；热点仍由 Windows
移动热点接口按需启停。任务以 HighestAvailable 运行，因此打包版在登录自启
时无需再交互确认 UAC；任务定义包含关闭电池限制与取消 72 小时执行时限，
因为桌面热点工具需要常驻托盘。
"""

from __future__ import annotations

import csv
import io
import os
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from core.protected_paths import (
    ProtectedPathError,
    _has_reparse_point,
    assess_directory_protection,
    ensure_state_subdirectory,
)

try:
    import win32api
except ImportError:  # 模块只在 Windows 运行；缺失时在真正读写任务时给出可读提示。
    win32api = None


# 保留旧任务标识，避免从旧版升级后同时出现两条登录启动任务。
TASK_NAME = "LiteWifi Autostart"
LOGON_DELAY = "PT5S"
TASK_NS = "http://schemas.microsoft.com/windows/2004/02/mit/task"
TASK_DESCRIPTION = "登录 Windows 后自动启动 canwifi 热点管理工具（不自动开启热点）"

_SCHTASKS = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "schtasks.exe")
_COMMAND_TIMEOUT = 20.0
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


class AutostartError(RuntimeError):
    """开机自启操作失败，消息可直接展示给用户。"""


@dataclass(frozen=True)
class AutostartTarget:
    """任务计划应启动的程序；命令不带引号，参数字符串使用 Windows 引号规则。"""

    command: str
    arguments: str = ""
    working_directory: str = ""


@dataclass(frozen=True)
class AutostartStatus:
    """从真实任务计划读取的状态。active 才表示当前这个程序会随登录启动。"""

    installed: bool
    enabled: bool
    points_to_current: bool
    command: str = ""
    arguments: str = ""

    @property
    def is_active(self) -> bool:
        return self.installed and self.enabled and self.points_to_current


@dataclass(frozen=True)
class _ProcessResult:
    returncode: int
    stdout: bytes
    stderr: bytes


def _norm_path(path: str) -> str:
    return os.path.normcase(os.path.normpath(path.strip().strip(chr(34))))


def _current_user_name() -> str:
    """返回任务计划接受的本机或域账户名（DOMAIN\\user）。"""
    try:
        if win32api is None:
            raise RuntimeError("pywin32 is unavailable")
        name = str(win32api.GetUserNameEx(2) or "").strip()
        if name:
            return name
    except Exception:
        pass
    user = os.environ.get("USERNAME", "").strip()
    domain = os.environ.get("USERDOMAIN", "").strip()
    if not user:
        raise AutostartError("无法识别当前 Windows 用户，不能设置开机自启。")
    return f"{domain}\\{user}" if domain else user


def current_target() -> AutostartTarget:
    """当前正在运行的应用身份：打包版指向 EXE；源码运行指向同一解释器加 main.py。"""
    if getattr(sys, "frozen", False):
        executable = os.path.abspath(sys.executable)
        return AutostartTarget(executable, "", os.path.dirname(executable))
    script = os.path.abspath(os.path.join(os.path.dirname(__file__), os.pardir, "main.py"))
    interpreter = os.path.abspath(sys.executable)
    # 源码启动用 pythonw 避免登录时额外出现一个控制台；仍是这个虚拟环境的解释器。
    pythonw = os.path.join(os.path.dirname(interpreter), "pythonw.exe")
    if os.path.isfile(pythonw):
        interpreter = pythonw
    return AutostartTarget(interpreter, subprocess.list2cmdline([script]), os.path.dirname(script))


def _validate_autostart_target(target: AutostartTarget) -> None:
    """自启只允许启动受保护安装目录中的已安装可执行文件，且不能带参数。

    源码运行的解释器、脚本、参数以及用户目录/下载目录中的 exe 都可能被
    普通用户替换，注册为 HighestAvailable 登录任务等于持久化提权，必须拒绝。
    """
    if not isinstance(target, AutostartTarget):
        raise AutostartError("自启目标无效。")
    if not target.command or not os.path.isabs(target.command):
        raise AutostartError("自启程序路径必须是绝对路径。")
    if target.arguments:
        raise AutostartError("开机自启只能直接启动受保护安装目录中的 canwifi.exe，不能附加脚本或命令行参数。")
    command = Path(target.command)
    if not command.is_file() or _has_reparse_point(str(command)):
        raise AutostartError("自启程序必须是受保护安装目录中真实存在的 canwifi.exe。")
    if command.name.casefold() != "canwifi.exe":
        raise AutostartError("开机自启只能直接启动安装目录中的 canwifi.exe，不能指向其他程序或脚本。")
    assessment = assess_directory_protection(command.parent)
    if not assessment.protected:
        raise AutostartError(
            "不能为未受保护的位置注册管理员登录自启：程序必须位于受保护的管理员目录（默认 C:\\Program Files\\canwifi），"
            "且只能启动该目录中的 canwifi.exe。便携目录可直接运行；若要启用登录自启，请把整个程序目录移到受保护目录后再重新勾选。"
        )


def _autostart_xml_directory() -> str:
    """任务 XML 只写入管理员受保护的 ProgramData 状态目录，不使用用户临时目录。"""
    try:
        return str(ensure_state_subdirectory("autostart"))
    except ProtectedPathError as exc:
        raise AutostartError(f"无法准备受保护的开机自启配置目录：{exc}") from exc


def _tag(name: str) -> str:
    return f"{{{TASK_NS}}}{name}"


def _add(parent, name: str, text: Optional[str] = None, **attributes: str):
    node = ET.SubElement(parent, _tag(name), attributes)
    if text is not None:
        node.text = text
    return node


def build_task_xml(target: AutostartTarget, user: str) -> str:
    """构造登录触发的任务定义。保留显式设置，避免默认的电池/时长限制。"""
    if not target.command or not os.path.isabs(target.command):
        raise AutostartError("自启程序路径必须是绝对路径。")
    if not user:
        raise AutostartError("缺少当前 Windows 用户，不能设置登录自启。")
    ET.register_namespace("", TASK_NS)
    root = ET.Element(_tag("Task"), {"version": "1.2"})
    info = _add(root, "RegistrationInfo")
    _add(info, "Description", TASK_DESCRIPTION)
    _add(info, "URI", "\\" + TASK_NAME)

    triggers = _add(root, "Triggers")
    logon = _add(triggers, "LogonTrigger")
    _add(logon, "Enabled", "true")
    _add(logon, "UserId", user)
    _add(logon, "Delay", LOGON_DELAY)

    principals = _add(root, "Principals")
    principal = _add(principals, "Principal", id="Author")
    _add(principal, "UserId", user)
    _add(principal, "LogonType", "InteractiveToken")
    _add(principal, "RunLevel", "HighestAvailable")

    settings = _add(root, "Settings")
    _add(settings, "MultipleInstancesPolicy", "IgnoreNew")
    _add(settings, "DisallowStartIfOnBatteries", "false")
    _add(settings, "StopIfGoingOnBatteries", "false")
    _add(settings, "AllowHardTerminate", "true")
    _add(settings, "StartWhenAvailable", "false")
    _add(settings, "RunOnlyIfNetworkAvailable", "false")
    idle = _add(settings, "IdleSettings")
    _add(idle, "StopOnIdleEnd", "false")
    _add(idle, "RestartOnIdle", "false")
    _add(settings, "AllowStartOnDemand", "true")
    _add(settings, "Enabled", "true")
    _add(settings, "Hidden", "false")
    _add(settings, "RunOnlyIfIdle", "false")
    _add(settings, "WakeToRun", "false")
    _add(settings, "ExecutionTimeLimit", "PT0S")
    _add(settings, "Priority", "7")

    actions = _add(root, "Actions", Context="Author")
    execute = _add(actions, "Exec")
    _add(execute, "Command", target.command)
    if target.arguments:
        _add(execute, "Arguments", target.arguments)
    if target.working_directory:
        _add(execute, "WorkingDirectory", target.working_directory)
    xml = ET.tostring(root, encoding="unicode")
    return '<?xml version="1.0" encoding="UTF-16"?>\r\n' + xml


def _decode(data: bytes) -> str:
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        return data.decode("utf-16", errors="replace")
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return data.decode("mbcs", errors="replace")


def _detail(result: _ProcessResult) -> str:
    text = _decode(result.stderr or result.stdout)
    text = " ".join(text.split()).strip()
    if not text:
        return f"退出码 {result.returncode}"
    return text[:400]


def _run(args: list[str], timeout: float = _COMMAND_TIMEOUT) -> _ProcessResult:
    try:
        done = subprocess.run(
            [_SCHTASKS, *args], capture_output=True, timeout=timeout,
            creationflags=_NO_WINDOW, check=False,
        )
    except FileNotFoundError as exc:
        raise AutostartError("找不到 Windows 任务计划程序（schtasks.exe），无法设置开机自启。") from exc
    except subprocess.TimeoutExpired as exc:
        raise AutostartError("Windows 任务计划程序响应超时，请稍后重试。") from exc
    except OSError as exc:
        raise AutostartError(f"无法调用 Windows 任务计划程序：{exc}") from exc
    return _ProcessResult(int(done.returncode), done.stdout or b"", done.stderr or b"")


def parse_task_xml(xml_text: str, target: Optional[AutostartTarget] = None) -> AutostartStatus:
    """读取 schtasks 导出的定义；只报告实际启用的登录触发与动作。"""
    if not isinstance(xml_text, str):
        xml_text = _decode(xml_text)
    # schtasks /XML 的字节实际为当前控制台/UTF-8 编码，却可能声明 UTF-16。
    # 已在 _decode 处理真实 UTF-16 BOM；这里仅解析 Unicode 字符串，不受声明影响。
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError as exc:
        raise AutostartError("Windows 返回了无法解析的开机自启任务定义。") from exc
    if root.tag not in (_tag("Task"), "Task"):
        raise AutostartError("Windows 返回的任务定义不是预期的任务计划格式。")
    ns = {"t": TASK_NS}
    enabled_text = root.findtext("./t:Settings/t:Enabled", default="true", namespaces=ns)
    task_enabled = str(enabled_text).strip().lower() != "false"
    trigger = root.find("./t:Triggers/t:LogonTrigger", ns)
    trigger_enabled = trigger is not None and str(trigger.findtext("t:Enabled", default="true", namespaces=ns)).strip().lower() != "false"
    command_node = root.find("./t:Actions/t:Exec/t:Command", ns)
    command = (command_node.text or "").strip() if command_node is not None else ""
    arguments = (root.findtext("./t:Actions/t:Exec/t:Arguments", default="", namespaces=ns) or "").strip()
    points = command != ""
    if target is not None and command:
        points = (_norm_path(command) == _norm_path(target.command)
                  and arguments == target.arguments.strip())
    return AutostartStatus(
        installed=True,
        enabled=task_enabled and trigger_enabled and trigger is not None,
        points_to_current=points,
        command=command,
        arguments=arguments,
    )


def _task_list_contains(stdout: bytes, task_name: Optional[str] = None) -> bool:
    """Match an exact root task name in successful ``schtasks /Query /FO CSV /NH`` output."""
    if task_name is None:
        task_name = TASK_NAME
    wanted = task_name.lstrip("\\").casefold()
    rows = csv.reader(io.StringIO(_decode(stdout), newline=""))
    for row in rows:
        if not row:
            continue
        name = row[0].strip().lstrip("\\").casefold()
        if name == wanted:
            return True
    return False


def _missing_status_or_raise(query_result: _ProcessResult) -> AutostartStatus:
    """Return not-installed only after a clean, successful task-list readback proves absence.

    A failed by-name query alone is not proof: access denied, an unavailable Task
    Scheduler and a malformed task can all produce a non-zero exit code.  In those
    cases an error is surfaced instead of pretending autostart is disabled.
    """
    listing = _run(["/Query", "/FO", "CSV", "/NH"])
    listing_ok = (listing.returncode == 0
                  and not _decode(listing.stderr).strip())
    if not listing_ok:
        raise AutostartError(
            "无法确认开机自启任务的状态。请确认以管理员身份运行本工具，然后重试。"
            f" 任务查询返回：{_detail(query_result)}；任务列表返回：{_detail(listing)}"
        )
    if _task_list_contains(listing.stdout, TASK_NAME):
        raise AutostartError(
            "Windows 任务计划中仍存在开机自启任务，但无法读取其定义。"
            "请确认以管理员身份运行本工具，然后重试。"
            f" Windows 返回：{_detail(query_result)}"
        )
    # 按名称读取失败，但完整任务列表成功返回且不含目标：才可确认任务不存在。
    return AutostartStatus(False, False, False)


def get_autostart_status(target: Optional[AutostartTarget] = None) -> AutostartStatus:
    """查询真实任务；仅凭成功的任务列表确认不存在才返回未安装，其余失败抛异常。"""
    if target is None:
        target = current_target()
    result = _run(["/Query", "/TN", TASK_NAME, "/XML", "ONE"])
    if result.returncode != 0:
        return _missing_status_or_raise(result)
    return parse_task_xml(_decode(result.stdout), target)


def _remove_task() -> None:
    result = _run(["/Delete", "/TN", TASK_NAME, "/F"])
    if result.returncode != 0:
        # 可能已被用户/系统移除；只有回读可靠确认不存在才按幂等成功处理。
        try:
            still_installed = get_autostart_status().installed
        except AutostartError as exc:
            raise AutostartError(
                "无法关闭开机自启，且无法确认系统任务是否仍然存在。"
                "请确认以管理员身份运行本工具，然后重试。"
                f" 删除返回：{_detail(result)}；状态回读失败：{exc}"
            ) from exc
        if not still_installed:
            return
        raise AutostartError(
            "无法关闭开机自启。请确认以管理员身份运行本工具，然后重试。"
            f" Windows 返回：{_detail(result)}"
        )


def set_autostart(enabled: bool, target: Optional[AutostartTarget] = None) -> AutostartStatus:
    """启用/禁用开机自启，完成后重新读取系统任务并核对结果。"""
    if target is None:
        target = current_target()
    if not enabled:
        _remove_task()
        status = get_autostart_status(target)
        if status.installed:
            raise AutostartError("已请求关闭开机自启，但系统任务仍存在，请稍后重试。")
        return status

    _validate_autostart_target(target)
    xml_text = build_task_xml(target, _current_user_name())
    try:
        xml_directory = _autostart_xml_directory()
        fd, path = tempfile.mkstemp(prefix="canwifi-autostart-", suffix=".xml", dir=xml_directory)
    except (OSError, ProtectedPathError) as exc:
        raise AutostartError("无法在受保护的状态目录创建开机自启任务定义，请确认以管理员身份运行。") from exc
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(xml_text.encode("utf-16"))
        result = _run(["/Create", "/TN", TASK_NAME, "/XML", path, "/F"])
    finally:
        try:
            os.remove(path)
        except OSError:
            pass
    if result.returncode != 0:
        raise AutostartError(
            "无法开启开机自启。请确认以管理员身份运行本工具，然后重试。"
            f" Windows 返回：{_detail(result)}"
        )
    status = get_autostart_status(target)
    if not status.is_active:
        raise AutostartError("Windows 没有按预期启用登录自启任务，请重新打开本工具后再试。")
    return status
