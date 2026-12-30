"""Delete GoMaxWebcam's settings, saved Wi-Fi details and logs. Quit the app first.

Usage: python reset.py
"""

import shutil

from gomaxwebcam import paths


def main() -> None:
    folders = {paths.config_dir(), paths.log_dir(), paths.runtime_dir()}
    existing = sorted(folder for folder in folders if folder.is_dir())
    if not existing:
        print("Nothing to delete.")
        return
    print("This deletes:", *existing, sep="\n  ")
    if input("Continue? [y/N] ").strip().lower() not in ("y", "yes"):
        return
    for folder in existing:
        try:
            shutil.rmtree(folder)
        except FileNotFoundError:
            pass  # Was inside a folder already deleted
        except OSError as exc:
            print(f"Could not delete {folder}: {exc}. Is GoMaxWebcam still running?")
    print("Done. GoMaxWebcam starts with fresh settings next time.")


if __name__ == "__main__":
    main()
