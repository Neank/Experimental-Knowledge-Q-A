@echo off
chcp 65001 >nul
setlocal
title 一键启动 · 三个服务

rem 一键拉起三个进程，并按顺序等健康检查。
rem
rem 顺序：MinerU(8001) → LightRAG(9621) → 主程序(8000)
rem 超时只告警、不退出——服务慢一点不该拦着人用已有知识库。

cd /d "%~dp0"

rem 系统工具走绝对路径，免得 PATH 里别的同名程序（比如 Git 自带的 GNU timeout）顶掉它
set "CURL=%SystemRoot%\System32\curl.exe"
if not exist "%CURL%" set "CURL=curl"
set "PING=%SystemRoot%\System32\ping.exe"

"%CURL%" --version >nul 2>&1
if errorlevel 1 (
    set "NO_CURL=1"
    echo [警告] 找不到 curl.exe，将跳过就绪等待，请稍候自行打开页面。
)

echo == 1/3 MinerU 解析服务 (8001) ==
start "MinerU 8001" cmd /k start-mineru.cmd
call :wait_health "http://127.0.0.1:8001/v1/health" "MinerU" 120

echo == 2/3 LightRAG 图谱服务 (9621) ==
start "LightRAG 9621" cmd /k start-lightrag.cmd
call :wait_health "http://127.0.0.1:9621/health" "LightRAG" 90

echo == 3/3 主程序 (8000) ==
start "主程序 8000" cmd /k start-app.cmd
call :wait_health "http://127.0.0.1:8000/api/system/health" "主程序" 60
if errorlevel 1 (
    echo.
    echo 主程序没起来，看那个窗口里的报错；常见原因：.env 缺项、8000 被占用。
    pause
    exit /b 1
)

echo.
echo 全部就绪，打开 http://127.0.0.1:8000
start "" http://127.0.0.1:8000
echo 三个服务各占一个窗口，关掉窗口服务就停了。
echo 按任意键关闭本窗口（不影响那三个服务）。
pause >nul
endlocal
exit /b 0

rem ---------------------------------------------------------------------------
rem 等健康检查：%1=URL  %2=名称  %3=超时秒数
rem ---------------------------------------------------------------------------
:wait_health
set "WH_URL=%~1"
set "WH_NAME=%~2"
set "WH_SECS=%~3"
set /a WH_WAITED=0
<nul set /p "=等待 %WH_NAME% 就绪 ..."
if defined NO_CURL (
    echo  跳过（无 curl）
    exit /b 0
)
:wh_loop
"%CURL%" -s -f -o nul --max-time 3 "%WH_URL%" >nul 2>&1
if not errorlevel 1 (
    echo  就绪
    exit /b 0
)
if %WH_WAITED% geq %WH_SECS% (
    echo  超时
    exit /b 1
)
"%PING%" -n 4 127.0.0.1 >nul
set /a WH_WAITED+=3
goto :wh_loop
