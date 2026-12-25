"""Windows 系统能力：开机自启、启动免打扰与单实例互斥锁。"""

from __future__ import annotations

import ctypes
import os
import shutil
import subprocess
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_NAME = "VocabularyReminderTk"
MUTEX_NAME = r"Local\VocabularyReminderTk"
BOOT_QUIET_SECONDS = 300
ERROR_ALREADY_EXISTS = 183


def _startup_script_path() -> Path:
    return PROJECT_ROOT / "背单词.pyw"


def _desktop_launcher() -> Path:
    """同目录的 pythonw.exe 优先，缺失时退回当前解释器。"""

    pythonw = Path(sys.executable).with_name("pythonw.exe")
    return pythonw if pythonw.exists() else Path(sys.executable)


def boot_quiet_left() -> float:
    """返回开机后剩余的前 5 分钟免打扰秒数；非 Windows 返回 0。"""

    if sys.platform != "win32":
        return 0.0
    ticks = ctypes.windll.kernel32.GetTickCount64
    ticks.restype = ctypes.c_ulonglong
    return max(0.0, BOOT_QUIET_SECONDS - ticks() / 1000)


def startup_command() -> str:
    """构造指向项目根入口的登录启动命令，优先使用 pythonw.exe 避免黑框。"""

    return subprocess.list2cmdline(
        [str(_desktop_launcher()), str(_startup_script_path()), "--login"]
    )


def _startup_command_is_ours(command: object) -> bool:
    if not isinstance(command, str):
        return False
    suffix = " " + subprocess.list2cmdline([str(_startup_script_path()), "--login"])
    if not command.casefold().endswith(suffix.casefold()):
        return False
    launcher_text = command[: -len(suffix)].strip().strip('"')
    launcher = Path(launcher_text)
    return (
        launcher.name.casefold() in ("python.exe", "pythonw.exe")
        and launcher.is_file()
    )


def startup_enabled() -> bool:
    """检查当前用户注册表中的登录启动项是否指向本项目入口。"""

    if sys.platform != "win32":
        return False
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
            command = winreg.QueryValueEx(key, RUN_NAME)[0]
    except OSError:
        return False
    return _startup_command_is_ours(command)


def set_startup(enabled: bool) -> None:
    """写入或移除当前用户的登录启动项。"""

    if sys.platform != "win32":
        raise OSError("Windows 登录自启动仅在 Windows 上可用")
    import winreg

    with winreg.CreateKeyEx(
        winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE
    ) as key:
        if enabled:
            winreg.SetValueEx(
                key, RUN_NAME, 0, winreg.REG_SZ, startup_command()
            )
        else:
            try:
                winreg.DeleteValue(key, RUN_NAME)
            except FileNotFoundError:
                pass


def _normalise_shortcut_name(shortcut_name: str) -> str:
    if not isinstance(shortcut_name, str):
        raise ValueError("快捷方式名称必须是字符串")
    name = shortcut_name.strip()
    if name.casefold().endswith(".lnk"):
        name = name[:-4].rstrip()
    invalid_chars = set('<>:"/\\|?*')
    if (
        not name
        or name in {".", ".."}
        or name.endswith(".")
        or any(character in invalid_chars or ord(character) < 32 for character in name)
        or len(name) > 120
    ):
        raise ValueError("快捷方式名称无效，不能包含路径分隔符或文件名非法字符")
    return name


def create_desktop_shortcut(shortcut_name: str = "词境") -> Path:
    """在当前用户桌面创建指向项目根入口的 ``.lnk`` 快捷方式。

    仅通过标准库调用 Windows PowerShell 的 ``WScript.Shell`` 完成创建；目标优先
    使用当前 Python 同目录的 ``pythonw.exe``，工作目录为项目根目录。
    """

    if sys.platform != "win32":
        raise OSError("创建桌面快捷方式仅支持 Windows")
    name = _normalise_shortcut_name(shortcut_name)
    powershell = shutil.which("powershell.exe") or shutil.which("powershell")
    if not powershell:
        raise OSError("未找到 Windows PowerShell，无法创建桌面快捷方式")

    script = "\n".join(
        [
            "$ErrorActionPreference = 'Stop'",
            "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8",
            "$desktop = [Environment]::GetFolderPath('Desktop')",
            "if ([string]::IsNullOrWhiteSpace($desktop)) { throw '无法定位当前用户桌面目录' }",
            "$lnk = Join-Path $desktop ($env:VOCAB_SHORTCUT_NAME + '.lnk')",
            "$shell = New-Object -ComObject WScript.Shell",
            "$shortcut = $shell.CreateShortcut($lnk)",
            "$shortcut.TargetPath = $env:VOCAB_SHORTCUT_TARGET",
            "$shortcut.Arguments = $env:VOCAB_SHORTCUT_ARGUMENTS",
            "$shortcut.WorkingDirectory = $env:VOCAB_SHORTCUT_WORKDIR",
            "$shortcut.Description = $env:VOCAB_SHORTCUT_DESCRIPTION",
            "$shortcut.Save()",
            "Write-Output $lnk",
        ]
    )
    env = os.environ.copy()
    env["VOCAB_SHORTCUT_NAME"] = name
    env["VOCAB_SHORTCUT_TARGET"] = str(_desktop_launcher())
    env["VOCAB_SHORTCUT_ARGUMENTS"] = subprocess.list2cmdline(
        [str(_startup_script_path())]
    )
    env["VOCAB_SHORTCUT_WORKDIR"] = str(PROJECT_ROOT)
    env["VOCAB_SHORTCUT_DESCRIPTION"] = "词境 · AI 英语词汇分级与语境记忆工作台"

    try:
        completed = subprocess.run(
            [
                powershell,
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-Command",
                script,
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            check=False,
        )
    except OSError as exc:
        raise OSError(f"无法启动 PowerShell 创建桌面快捷方式：{exc}") from exc
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout or "").strip()
        raise OSError(
            "创建桌面快捷方式失败：" + (detail[:500] or f"PowerShell 返回码 {completed.returncode}")
        )
    shortcut_path = (completed.stdout or "").strip().splitlines()
    if not shortcut_path:
        raise OSError("创建桌面快捷方式失败：PowerShell 未返回快捷方式路径")
    return Path(shortcut_path[-1].strip())


def acquire_single_instance_mutex() -> int | None:
    """获取 ``Local\\VocabularyReminderTk`` 互斥锁。

    成功时返回需要由调用方持有的句柄；已有实例时返回 ``None``。
    非 Windows 平台不创建互斥锁并返回 ``None``（调用方仅在 win32 使用）。
    """

    if sys.platform != "win32":
        return None

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    create_mutex = kernel32.CreateMutexW
    create_mutex.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_wchar_p]
    create_mutex.restype = ctypes.c_void_p
    close_handle = kernel32.CloseHandle
    close_handle.argtypes = [ctypes.c_void_p]
    close_handle.restype = ctypes.c_int

    ctypes.set_last_error(0)
    handle = create_mutex(None, False, MUTEX_NAME)
    last_error = ctypes.get_last_error()
    if not handle:
        raise ctypes.WinError(last_error)
    if last_error == ERROR_ALREADY_EXISTS:
        close_handle(handle)
        return None
    return int(handle)


def release_single_instance_mutex(handle: int | None) -> None:
    """释放 :func:`acquire_single_instance_mutex` 返回的句柄。"""

    if sys.platform != "win32" or not handle:
        return
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    close_handle = kernel32.CloseHandle
    close_handle.argtypes = [ctypes.c_void_p]
    close_handle.restype = ctypes.c_int
    close_handle(handle)
