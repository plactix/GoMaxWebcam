# PyInstaller spec for the Windows build of GoMaxWebcam:
#
#     pip install . pyinstaller
#     pyinstaller gomaxwebcam.spec --noconfirm
#
# Result: dist/GoMaxWebcam/GoMaxWebcam.exe. The experimental Wi-Fi setup
# (open-gopro, bleak) is left out; it works when running from Python.

from PyInstaller.utils.hooks import collect_dynamic_libs, collect_submodules

a = Analysis(
    ['src/gomaxwebcam/__main__.py'],
    pathex=['src'],
    binaries=collect_dynamic_libs('pyvirtualcam'),
    datas=[
        ('src/gomaxwebcam/dashboard/static', 'gomaxwebcam/dashboard/static'),
        ('UnityCapture/*.dll', 'UnityCapture'),
        ('UnityCapture/LICENSE.txt', 'UnityCapture'),
        ('LICENSE', '.'),
    ],
    hiddenimports=[
        *collect_submodules('gomaxwebcam'),
        *collect_submodules('uvicorn'),
        'pyvirtualcam._native_windows_obs',
        'pyvirtualcam._native_windows_unity_capture',
        'keyring.backends.Windows',
        'pystray._win32',
    ],
    excludes=['tkinter', 'matplotlib', 'scipy', 'pandas', 'IPython', 'open_gopro', 'bleak', 'aiohttp', 'pytest'],
)
pyz = PYZ(a.pure)
exe = EXE(
    pyz, a.scripts, [], exclude_binaries=True, name='GoMaxWebcam',
    console=False, upx=False,  # Packed files are flagged by virus scanners
)
coll = COLLECT(exe, a.binaries, a.datas, name='GoMaxWebcam', upx=False)
