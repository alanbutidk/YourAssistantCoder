"""
YourAssistantCoder (yac) - osinfo.py
One line naming the OS, build and shell, so agents never have to probe for it.
"""

import functools
import platform
import subprocess


def _windows() -> str:
    build = platform.version()  # e.g. 10.0.26100
    try:
        import winreg

        key = r"SOFTWARE\Microsoft\Windows NT\CurrentVersion"
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, key) as k:
            build += f".{winreg.QueryValueEx(k, 'UBR')[0]}"
    except (ImportError, OSError):
        pass
    return f"Windows {platform.release()} (build {build})"


def _linux() -> str:
    try:
        rel = platform.freedesktop_os_release()
    except OSError:
        rel = {}
    name = rel.get("PRETTY_NAME", "Linux")
    build = f", build {rel['BUILD_ID']}" if rel.get("BUILD_ID") else ""
    return f"{name} (kernel {platform.release()}{build})"


def _macos() -> str:
    try:
        build = subprocess.run(
            ["sw_vers", "-buildVersion"], capture_output=True, text=True, timeout=5
        ).stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        build = ""
    return f"macOS {platform.mac_ver()[0]}" + (f" (build {build})" if build else "")


@functools.lru_cache(maxsize=None)
def local_os() -> str:
    system = platform.system()
    if system == "Windows":
        name, shell = _windows(), "cmd.exe"
    else:
        name = {"Linux": _linux, "Darwin": _macos}.get(system, platform.platform)()
        shell = "/bin/sh"
    return f"{name}, {platform.machine()}, shell: {shell}"
