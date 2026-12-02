@echo off
chcp 65001 >nul
setlocal
title 主程序 (8000)

rem 启动主程序（127.0.0.1:8000）
rem 两个服务没起时也能启动：解析和建图会置灰，已有知识库照常问答。

set "ROOT=%~dp0.."
for %%I in ("%ROOT%") do set "ROOT=%%~fI"
set "PY=%ROOT%\.venv\Scripts\python.exe"

if not exist "%PY%" (
    echo [错误] 找不到 %PY%，请先执行：
    echo           python -m venv .venv
    echo           .venv\Scripts\pip install -r requirements.txt --index-url https://pypi.org/simple
    pause
    exit /b 1
)

if not exist "%ROOT%\.env" (
    echo [错误] 缺少 .env，请从 .env.example 复制一份并填密钥。
    pause
    exit /b 1
)

set "BUSY="
for /f "tokens=2,5" %%A in ('%SystemRoot%\System32\netstat.exe -ano ^| %SystemRoot%\System32\findstr.exe "LISTENING"') do (
    if /i "%%A"=="127.0.0.1:8000" set "BUSY=%%B"
)
if not defined BUSY goto :port_free
echo [错误] 127.0.0.1:8000 已被占用（PID %BUSY%），先运行 scripts\stop-all.bat 或换 APP_PORT。
pause
exit /b 1

:port_free
cd /d "%ROOT%"
echo 主程序启动中：http://127.0.0.1:8000
"%PY%" -m app.main

echo.
echo 主程序已退出（代码 %ERRORLEVEL%）。
endlocal
