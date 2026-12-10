@echo off
rem Эмулятор терминала «Электроника 15ИЭ-00-013» — интерактивный сеанс (Windows).
rem Конфигурация: ie15.conf рядом с этим файлом; аргументы — как у ./ie15.
setlocal
cd /d "%~dp0"

rem Python 3.10+ (python.org) или py-лаунчер; для ssh:// нужен ещё paramiko
rem (pip install paramiko). Явный --line/--port перекрывает ie15.conf.
set "PY=py"
where py >nul 2>nul
if errorlevel 1 (
  set "PY=python"
  where python >nul 2>nul
  if errorlevel 1 (
    echo Python 3.10+ не найден — установите с https://www.python.org/downloads/
    echo затем запустите этот файл снова.
    pause
    exit /b 1
  )
)

rem Кириллица: UTF-8 для файлов и консоли; VT-режим консоли (ANSI/стрелки)
rem эмулятор включает сам (см. ie15emu/rawterm.py).
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
chcp 65001 >nul

%PY% -m ie15emu --seconds 0 %*
if errorlevel 1 pause
endlocal
