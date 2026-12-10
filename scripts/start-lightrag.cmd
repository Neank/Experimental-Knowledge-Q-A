@echo off
chcp 65001 >nul
setlocal
title LightRAG 图谱服务 (9621)

rem 启动 LightRAG 图谱服务（127.0.0.1:9621）
rem 用法：双击本文件，或在项目根目录执行 scripts\start-lightrag.cmd

set "ROOT=%~dp0.."
for %%I in ("%ROOT%") do set "ROOT=%%~fI"
set "SVC=%ROOT%\services\lightrag"
set "EXE=%SVC%\venv\Scripts\lightrag-server.exe"

if not exist "%EXE%" (
    echo [错误] 找不到 %EXE%
    echo         请先安装：
    echo           python -m venv services\lightrag\venv
    echo           services\lightrag\venv\Scripts\pip install "lightrag-hku[api]==1.5.8" --index-url https://pypi.org/simple
    pause
    exit /b 1
)

rem 只看 127.0.0.1:9621，避免把别的绑定在通配地址上的服务当成占用
set "BUSY="
for /f "tokens=2,5" %%A in ('%SystemRoot%\System32\netstat.exe -ano ^| %SystemRoot%\System32\findstr.exe "LISTENING"') do (
    if /i "%%A"=="127.0.0.1:9621" set "BUSY=%%B"
)
if not defined BUSY goto :port_free
echo [错误] 127.0.0.1:9621 已被占用（PID %BUSY%）。先在任务管理器里结束它，或改 services\lightrag\.env 与本项目 .env 里的端口。
pause
exit /b 1

:port_free
rem 配置在同目录 .env 里，lightrag-server 会自动读取当前工作目录的 .env
cd /d "%SVC%"

rem tiktoken 编码表已离线缓存在项目内，避免首次运行去连不通的 Azure 域名（见 .env 里的 TIKTOKEN_CACHE_DIR）
if exist "%ROOT%\data\tiktoken_cache" set "TIKTOKEN_CACHE_DIR=%ROOT%\data\tiktoken_cache"

echo LightRAG 启动中，端口 9621 ...
"%EXE%" --host 127.0.0.1 --port 9621

echo.
echo LightRAG 已退出（代码 %ERRORLEVEL%）。
endlocal
