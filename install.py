#!/usr/bin/env python3
"""
GoMaxWebcam installer. Installs (or updates) the app from this folder and
creates a shortcut. Needs no administrator rights.

    python install.py              install or update
    python install.py --uninstall  remove the app, shortcuts and settings
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
OLDEST, NEWEST = (3, 12), (3, 14)


def run_pip(*args: str) -> bool:
    return subprocess.run([sys.executable, "-m", "pip", *args]).returncode == 0


def windows_folder(name: str) -> Path | None:
    """A user folder such as Desktop, wherever OneDrive may have moved it."""
    result = subprocess.run(
        ["powershell", "-NoProfile", "-Command", f"[Environment]::GetFolderPath('{name}')"],
        capture_output=True, text=True,
    )
    path = result.stdout.strip()
    return Path(path) if path and Path(path).is_dir() else None


def shortcut_paths() -> list[Path]:
    if sys.platform == "win32":
        folders = [windows_folder("Desktop"), windows_folder("Programs")]
        return [folder / "GoMaxWebcam.lnk" for folder in folders if folder]
    if sys.platform == "darwin":
        return [Path.home() / "Desktop" / "GoMaxWebcam.command"]
    return [Path.home() / ".local/share/applications/gomaxwebcam.desktop"]


def create_shortcut(path: Path) -> None:
    if sys.platform == "win32":
        pythonw = Path(sys.executable).with_name("pythonw.exe")
        target = pythonw if pythonw.is_file() else Path(sys.executable)
        # Paths go in as environment variables, so quotes in them cannot break the script
        script = (
            "$s = (New-Object -ComObject WScript.Shell).CreateShortcut($env:GMW_LINK);"
            "$s.TargetPath = $env:GMW_TARGET; $s.Arguments = '-m gomaxwebcam';"
            "$s.Description = 'Use a GoPro as a webcam'; $s.Save()"
        )
        subprocess.run(
            ["powershell", "-NoProfile", "-Command", script], check=True,
            env={**os.environ, "GMW_LINK": str(path), "GMW_TARGET": str(target)},
        )
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    if sys.platform == "darwin":
        text = f'#!/bin/bash\n"{sys.executable}" -m gomaxwebcam\n'
    else:
        text = (
            "[Desktop Entry]\nType=Application\nName=GoMaxWebcam\n"
            "Comment=Use a GoPro as a webcam\n"
            f'Exec="{sys.executable}" -m gomaxwebcam\nCategories=AudioVideo;Video;\n'
        )
    path.write_text(text, encoding="utf-8")
    path.chmod(0o755)


def install() -> int:
    if not OLDEST <= sys.version_info[:2] <= NEWEST:
        print(f"GoMaxWebcam needs Python 3.12, 3.13 or 3.14. This is {sys.version.split()[0]}.")
        print("Get it from https://www.python.org/downloads/ and run this again.")
        return 1
    print("Installing GoMaxWebcam. This takes a minute.")
    if not run_pip("install", "--upgrade", str(HERE)):
        print("\nThe installation failed. The messages above say why.")
        if sys.platform.startswith("linux"):
            print("If it says 'externally managed environment', follow the Linux steps in docs/INSTALL.md.")
        return 1

    created = []
    for path in shortcut_paths():
        try:
            create_shortcut(path)
            created.append(str(path))
        except (OSError, subprocess.CalledProcessError) as exc:
            print(f"Could not create the shortcut {path}: {exc}")
    print("\nGoMaxWebcam is installed.")
    if created:
        print("Start it with the GoMaxWebcam shortcut, or with:")
    else:
        print("Start it with:")
    print(f'  "{sys.executable}" -m gomaxwebcam')
    return 0


def uninstall() -> int:
    print("This removes GoMaxWebcam, its shortcuts and its settings.")
    try:
        if input("Continue? [y/N] ").strip().lower() not in ("y", "yes"):
            return 0
    except EOFError:
        return 0

    folders: set[Path] = set()
    try:
        from gomaxwebcam import autostart, paths
        folders = {paths.config_dir(), paths.log_dir(), paths.runtime_dir()}
        if autostart.is_supported():
            autostart.set_enabled(False)
    except ImportError:
        print("GoMaxWebcam is not installed for this Python; removing shortcuts only.")

    links = shortcut_paths()
    # Left by earlier installers
    links += [link.with_suffix(ending) for link in links for ending in (".bat", ".vbs")]
    for link in links:
        if link.is_file():
            link.unlink()
            print(f"Removed {link}")
    for folder in folders:
        if folder.is_dir():
            shutil.rmtree(folder, ignore_errors=True)
            print(f"Removed {folder}")
    run_pip("uninstall", "-y", "gomaxwebcam")
    if sys.platform == "win32":
        print("The virtual camera stays installed. docs/INSTALL.md says how to remove it.")
    return 0


if __name__ == "__main__":
    remove = any(arg in ("--uninstall", "uninstall") for arg in sys.argv[1:])
    sys.exit(uninstall() if remove else install())
