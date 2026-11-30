@echo off
chcp 65001 >nul
setlocal

:: Переходим в папку самого скрипта (важно при запуске от администратора или из ярлыка)
cd /d "%~dp0"
set "SRC_DIR=%cd%"
set "INSTALL_DIR=%LOCALAPPDATA%\IntroPrepender"
set "BUILD_DIR=%INSTALL_DIR%\_build"

echo ========================================================
echo   Автосборка IntroPrepender.exe (один файл + FFmpeg)
echo ========================================================
echo.

if not exist "%INSTALL_DIR%" mkdir "%INSTALL_DIR%"
if not exist "%BUILD_DIR%" mkdir "%BUILD_DIR%"
if not exist "%BUILD_DIR%\bin" mkdir "%BUILD_DIR%\bin"
if errorlevel 1 (
    echo [ОШИБКА] Не удалось создать рабочую папку "%BUILD_DIR%".
    pause
    exit /b 1
)

:: 1. Поиск настоящего Python 3.10+ (обходим заглушку Microsoft Store)
set "PY_CMD="
call :find_python
if not "%PY_CMD%"=="" goto :python_ready

echo Настоящий Python 3.10+ не найден. Устанавливаем Python 3.12 через winget...
where winget >nul 2>nul
if errorlevel 1 (
    echo [ОШИБКА] Не найдены ни Python 3.10+, ни winget.
    echo Установите Python 3.10+ вручную с https://www.python.org/downloads/
    pause
    exit /b 1
)
winget install -e --id Python.Python.3.12 --scope user --accept-package-agreements --accept-source-agreements
if errorlevel 1 (
    echo [ОШИБКА] Не удалось установить Python автоматически.
    pause
    exit /b 1
)

call :find_python
if "%PY_CMD%"=="" (
    for %%P in (
        "%LOCALAPPDATA%\Programs\Python\Python312\python.exe"
        "%LOCALAPPDATA%\Programs\Python\Python313\python.exe"
        "%ProgramFiles%\Python312\python.exe"
        "%ProgramFiles%\Python313\python.exe"
    ) do (
        if exist %%P (
            set "PY_CMD=%%P"
            goto :python_ready
        )
    )
)
if "%PY_CMD%"=="" (
    echo Python установлен, но не найден автоматически. Закройте окно и запустите build_exe.bat ещё раз.
    pause
    exit /b 0
)

:python_ready
echo Найден Python: %PY_CMD%

:: 2. Автозагрузка FFmpeg + проверка SHA-256 через Python (без экранирования PowerShell)
if exist "%BUILD_DIR%\bin\ffmpeg.exe" if exist "%BUILD_DIR%\bin\ffprobe.exe" goto :ffmpeg_ready

echo.
echo [1/4] Скачивание официальной сборки FFmpeg (gyan.dev) с проверкой SHA-256...
%PY_CMD% -c "import os, sys; from pathlib import Path; sys.path.insert(0, os.environ['SRC_DIR']); from core.ffmpeg_processor import download_ffmpeg_windows; download_ffmpeg_windows(Path(os.environ['BUILD_DIR']) / 'bin', log=print)"
if errorlevel 1 (
    echo [ОШИБКА] Не удалось скачать или распаковать FFmpeg.
    pause
    exit /b 1
)

:ffmpeg_ready
:: 3. Виртуальное окружение и зависимости (в %BUILD_DIR%\.venv — работает даже из Program Files)
echo.
echo [2/4] Подготовка Python-окружения и зависимостей...
if not exist "%BUILD_DIR%\.venv\Scripts\python.exe" (
    %PY_CMD% -m venv "%BUILD_DIR%\.venv"
    if errorlevel 1 (
        echo [ОШИБКА] Не удалось создать виртуальное окружение.
        pause
        exit /b 1
    )
)
set "VENV_PY=%BUILD_DIR%\.venv\Scripts\python.exe"
"%VENV_PY%" -m pip install --upgrade pip >nul
"%VENV_PY%" -m pip install -r "%SRC_DIR%\requirements.txt"
if errorlevel 1 (
    echo [ОШИБКА] Не удалось установить зависимости из requirements.txt.
    pause
    exit /b 1
)

:: 4. Сборка одного .exe с вшитыми ffmpeg.exe, ffprobe.exe и темами CustomTkinter
echo.
echo [3/4] Сборка автономного IntroPrepender.exe...
"%VENV_PY%" -m PyInstaller --noconfirm --clean --onefile --windowed ^
    --name "IntroPrepender" ^
    --distpath "%BUILD_DIR%\dist" ^
    --workpath "%BUILD_DIR%\work" ^
    --specpath "%BUILD_DIR%" ^
    --collect-data customtkinter ^
    --add-binary "%BUILD_DIR%\bin\ffmpeg.exe;bin" ^
    --add-binary "%BUILD_DIR%\bin\ffprobe.exe;bin" ^
    "%SRC_DIR%\app.py"

if errorlevel 1 (
    echo.
    echo [ОШИБКА] Сборка завершилась с ошибкой.
    pause
    exit /b 1
)

:: 5. Установка в %LOCALAPPDATA%\IntroPrepender и создание ярлыка на Рабочем столе
echo.
echo [4/4] Установка в "%INSTALL_DIR%" и создание ярлыка на Рабочем столе...
if not exist "%BUILD_DIR%\dist\IntroPrepender.exe" (
    echo [ОШИБКА] Файл "%BUILD_DIR%\dist\IntroPrepender.exe" не был создан.
    pause
    exit /b 1
)
copy /Y "%BUILD_DIR%\dist\IntroPrepender.exe" "%INSTALL_DIR%\IntroPrepender.exe" >nul
if errorlevel 1 (
    echo [ОШИБКА] Не удалось скопировать IntroPrepender.exe в "%INSTALL_DIR%".
    echo Возможно, приложение сейчас запущено — закройте IntroPrepender и повторите запуск build_exe.bat.
    pause
    exit /b 1
)

powershell -NoProfile -ExecutionPolicy Bypass -Command ^
  "$ErrorActionPreference = 'Stop'; " ^
  "$desktop = [Environment]::GetFolderPath('Desktop'); " ^
  "$lnkPath = Join-Path $desktop 'IntroPrepender.lnk'; " ^
  "$exePath = Join-Path $env:LOCALAPPDATA 'IntroPrepender\IntroPrepender.exe'; " ^
  "$wsh = New-Object -ComObject WScript.Shell; " ^
  "$sc = $wsh.CreateShortcut($lnkPath); " ^
  "$sc.TargetPath = $exePath; " ^
  "$sc.WorkingDirectory = Split-Path -Parent $exePath; " ^
  "$sc.Description = 'IntroPrepender — Авто-интро для видео'; " ^
  "$sc.Save(); " ^
  "Write-Host ('Ярлык создан: ' + $lnkPath)"

echo.
echo ========================================================
echo   Готово! Приложение установлено в:
echo   %INSTALL_DIR%\IntroPrepender.exe
echo   Ярлык IntroPrepender создан на Рабочем столе.
echo   Временную папку с исходниками теперь можно удалить.
echo ========================================================
explorer /select,"%INSTALL_DIR%\IntroPrepender.exe"
pause
exit /b 0

:find_python
py -3 -c "import sys; assert sys.version_info >= (3, 10)" >nul 2>nul
if not errorlevel 1 (
    set "PY_CMD=py -3"
    exit /b 0
)
python -c "import sys; assert sys.version_info >= (3, 10)" >nul 2>nul
if not errorlevel 1 (
    set "PY_CMD=python"
    exit /b 0
)
exit /b 0
