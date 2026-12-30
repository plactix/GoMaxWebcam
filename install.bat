@echo off
rem Double-click to install GoMaxWebcam. Finds Python and runs install.py.
setlocal
for %%P in ("py -3" "python" "python3") do (
    %%~P -c "import sys" >nul 2>&1 && (
        %%~P "%~dp0install.py" %*
        goto :done
    )
)
echo.
echo Python was not found. Get Python 3.12, 3.13 or 3.14 from
echo https://www.python.org/downloads/ and tick "Add python.exe to PATH"
echo in its installer. Then run this file again.
:done
echo.
pause
