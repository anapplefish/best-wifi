@echo off
setlocal
where py >nul 2>nul
if not errorlevel 1 goto use_py
python "%~dp0best_wifi.py" %*
goto done

:use_py
py -3 "%~dp0best_wifi.py" %*

:done
exit /b %errorlevel%
