"""
driver.py -- The virtual camera driver that makes the picture selectable in
Zoom, Teams, OBS and other apps.

Windows needs a small DirectShow component (Unity Capture, bundled with this
app) registered once with administrator rights. install() does that when the
user asks for it; nothing here runs on its own.
"""

from __future__ import annotations

import logging
import os
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

log = logging.getLogger("gomaxwebcam.driver")

DEVICE_NAME = "GoMaxWebcam"
UNITY_CAPTURE_CLSID_PREFIX = "{5C2CD55C-92AD-4999-8666-912BD3E700"
DLL_NAMES = ("UnityCaptureFilter64.dll", "UnityCaptureFilter32.dll")
NETWORK_CLASS = "{4d36e972-e325-11ce-bfc1-08002be10318}"
DIRECTSHOW_VIDEO_INPUTS = r"CLSID\{860BB310-5D01-11d0-BD3B-00A0C911CE86}\Instance"


def bundled_dlls() -> list[Path]:
    """The driver files shipped with the app, or [] when they are missing."""
    package = Path(__file__).resolve().parent
    # Installed package, or a source checkout
    roots = [package / "UnityCapture", package.parents[1] / "UnityCapture"]
    frozen_root = getattr(sys, "_MEIPASS", None)
    if frozen_root:
        roots.insert(0, Path(frozen_root) / "UnityCapture")
    for root in roots:
        for folder in (root, root / "Install"):
            paths = [folder / name for name in DLL_NAMES]
            if all(path.is_file() for path in paths):
                return paths
    return []


@dataclass(frozen=True)
class VideoDevice:
    """A DirectShow camera as other apps see it."""

    name: str
    clsid: str
    #: False when its files are gone: it is listed, but no app can use it.
    usable: bool
    bits: int  # Which apps see it: 64 or 32 bit

    @property
    def is_unity_capture(self) -> bool:
        return self.clsid.upper().startswith(UNITY_CAPTURE_CLSID_PREFIX)


def video_devices() -> list[VideoDevice]:
    """The DirectShow cameras registered in Windows (read-only)."""
    if sys.platform != "win32":
        return []
    import winreg
    devices: list[VideoDevice] = []
    for bits, view in ((64, winreg.KEY_WOW64_64KEY), (32, winreg.KEY_WOW64_32KEY)):
        access = winreg.KEY_READ | view
        try:
            with winreg.OpenKey(
                winreg.HKEY_CLASSES_ROOT, DIRECTSHOW_VIDEO_INPUTS, 0, access,
            ) as instances:
                for index in range(winreg.QueryInfoKey(instances)[0]):
                    with winreg.OpenKey(instances, winreg.EnumKey(instances, index)) as entry:
                        try:
                            name = str(winreg.QueryValueEx(entry, "FriendlyName")[0])
                            clsid = str(winreg.QueryValueEx(entry, "CLSID")[0])
                        except OSError:
                            continue
                    devices.append(VideoDevice(name, clsid, _files_exist(clsid, access), bits))
        except OSError:
            continue
    return devices


def _files_exist(clsid: str, access: int) -> bool:
    import winreg
    try:
        with winreg.OpenKey(
            winreg.HKEY_CLASSES_ROOT, rf"CLSID\{clsid}\InprocServer32", 0, access,
        ) as key:
            return Path(os.path.expandvars(winreg.QueryValue(key, None)).strip('"')).is_file()
    except OSError:
        return False


def unity_capture_devices() -> Optional[list[VideoDevice]]:
    """Unity Capture cameras 64-bit apps list, or None when unknown."""
    if sys.platform != "win32":
        return None
    try:
        return [d for d in video_devices() if d.is_unity_capture and d.bits == 64]
    except Exception as exc:
        log.debug("Listing cameras failed: %s", exc)
        return None


def usb_network_driver(vendor_id: int, product_id: int) -> str:
    """Name of the Windows driver behind the camera's USB network link."""
    if sys.platform != "win32":
        return ""
    import winreg
    prefix = f"VID_{vendor_id:04X}&PID_{product_id:04X}"
    found: set[str] = set()
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Enum\USB") as usb:
            for index in range(winreg.QueryInfoKey(usb)[0]):
                name = winreg.EnumKey(usb, index)
                if not name.upper().startswith(prefix):
                    continue
                with winreg.OpenKey(usb, name) as device:
                    for sub in range(winreg.QueryInfoKey(device)[0]):
                        with winreg.OpenKey(device, winreg.EnumKey(device, sub)) as instance:
                            try:
                                if winreg.QueryValueEx(instance, "ClassGUID")[0].lower() == NETWORK_CLASS:
                                    found.add(str(winreg.QueryValueEx(instance, "Service")[0]))
                            except OSError:
                                continue
    except OSError:
        pass
    return "/".join(sorted(found))


def can_install() -> bool:
    return sys.platform == "win32" and bool(bundled_dlls())


def install_script(sources: list[Path], target: Path) -> str:
    """PowerShell that copies the driver to ``target`` and registers it.

    The target is under Program Files because Windows loads the files into
    every program that uses a camera; ordinary programs must not be able to
    replace them there.
    """
    def quote(path: Path) -> str:
        return "'" + str(path).replace("'", "''") + "'"

    lines = [
        "$ErrorActionPreference = 'Stop'",
        f"New-Item -ItemType Directory -Force -Path {quote(target)} | Out-Null",
    ]
    for source in sources:
        installed = target / source.name
        lines += [
            f"Copy-Item -Force -LiteralPath {quote(source)} -Destination {quote(installed)}",
            "$p = Start-Process regsvr32.exe -Wait -PassThru -ArgumentList "
            f"'/s', '/i:UnityCaptureName={DEVICE_NAME}', ('\"' + {quote(installed)} + '\"')",
            "if ($p.ExitCode -ne 0) { exit $p.ExitCode }",
        ]
    lines.append("exit 0")
    return "\n".join(lines)


def install() -> Optional[str]:
    """Register the bundled driver. Windows asks the user for permission first.

    Returns None on success, otherwise a message for the user.
    """
    sources = bundled_dlls()
    if sys.platform != "win32" or not sources:
        return "The virtual camera files are missing from this copy of GoMaxWebcam."

    target = Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "GoMaxWebcam" / "VirtualCamera"
    exit_code = _run_elevated(install_script(sources, target))
    if exit_code == 0:
        log.info("Virtual camera driver registered as '%s'", DEVICE_NAME)
        return None
    log.warning("Virtual camera driver registration failed (exit code %s)", exit_code)
    if exit_code is None:
        return "Windows did not get permission to install the virtual camera. Try again and choose Yes."
    return "The virtual camera could not be installed. Close Zoom, Teams and other video apps, then try again."


def _run_elevated(script: str) -> Optional[int]:
    """Run a PowerShell script as administrator. None if permission was refused."""
    import base64
    encoded = base64.b64encode(script.encode("utf-16-le")).decode()
    outer = (
        "try { $p = Start-Process powershell.exe -Verb RunAs -WindowStyle Hidden -Wait -PassThru "
        f"-ArgumentList '-NoProfile','-EncodedCommand','{encoded}'; exit $p.ExitCode }} "
        "catch { exit 1223 }"
    )
    try:
        result = subprocess.run(
            ["powershell.exe", "-NoProfile", "-Command", outer],
            capture_output=True, timeout=180,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return None if result.returncode == 1223 else result.returncode
