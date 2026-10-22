@echo off
cd /d "%~dp0"
set "PYPATH="

REM ===== 1. 定位 Python：优先项目内置便携 Python，无则用系统 Python =====
set "PORTABLE=%~dp0runtime\py\python.exe"
if exist "%PORTABLE%" (
    echo %PORTABLE% > "%~dp0backend\py_path.txt"
) else (
    py -3.12 -c "import sys;print(sys.executable)" > "%~dp0backend\py_path.txt" 2>nul
    if not exist "%~dp0backend\py_path.txt" py -3 -c "import sys;print(sys.executable)" > "%~dp0backend\py_path.txt" 2>nul
    if not exist "%~dp0backend\py_path.txt" python -c "import sys;print(sys.executable)" > "%~dp0backend\py_path.txt" 2>nul
)
if not exist "%~dp0backend\py_path.txt" (
    echo [错误] 未检测到可用的 Python。
    echo 项目内置便携 Python 缺失，且系统也未安装 Python 3.9+。
    echo 请重新复制完整项目文件夹（应包含 runtime\py 目录），或安装 Python 3.9+。
    pause
    exit /b 1
)
set /p PYPATH=<"%~dp0backend\py_path.txt"

REM ===== 2. 安装依赖 =====
"%PYPATH%" -c "import fastapi,uvicorn,openpyxl,multipart" >nul 2>&1
if errorlevel 1 (
    "%PYPATH%" -m pip install -r requirements.txt --quiet
    if errorlevel 1 (
        echo [错误] 依赖安装失败，请检查网络连接。
        pause
        exit /b 1
    )
)

REM ===== 3. 后台静默启动（WMI 独立进程）=====
start "" wscript.exe "%~dp0backend\run_hidden_wmi.vbs"