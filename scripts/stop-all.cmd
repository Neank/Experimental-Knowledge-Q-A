@echo off
chcp 65001 >nul
setlocal
title 停止服务

rem 停掉三个进程：先按端口找监听者，再核对进程名，只杀本项目的 python / lightrag / mineru。
rem 用法：双击本文件，或在项目根目录执行 scripts\stop-all.cmd
rem 本机 8001 上还有 Docker（com.docker.backend、wslrelay）在听 0.0.0.0 / [::1]，
rem 所以既限定 127.0.0.1，也限制进程名，避免误伤别的服务。

rem 系统工具走绝对路径，免得 PATH 里的同名程序顶掉它
set "NETSTAT=%SystemRoot%\System32\netstat.exe"
set "FINDSTR=%SystemRoot%\System32\findstr.exe"
set "TASKLIST=%SystemRoot%\System32\tasklist.exe"
set "TASKKILL=%SystemRoot%\System32\taskkill.exe"

call :kill_port 8000 "主程序"
call :kill_port 8001 "MinerU"
call :kill_port 9621 "LightRAG"

echo.
echo 完成。剩下那三个命令行窗口可以直接关掉。
pause >nul
endlocal
exit /b 0

rem ---------------------------------------------------------------------------
rem 按端口找监听者：%1=端口  %2=名称
rem ---------------------------------------------------------------------------
:kill_port
set "PORT=%~1"
set "LABEL=%~2"
set "FOUND="
for /f "tokens=2,5" %%A in ('%NETSTAT% -ano ^| %FINDSTR% "LISTENING"') do (
    if /i "%%A"=="127.0.0.1:%PORT%" (
        set "FOUND=1"
        call :kill_pid %%B "%~2" %~1
    )
)
if not defined FOUND echo   [--] %LABEL% (%PORT%) 未在运行
exit /b 0

rem ---------------------------------------------------------------------------
rem 核对进程名再杀：%1=PID  %2=名称  %3=端口
rem ---------------------------------------------------------------------------
:kill_pid
set "TPID=%~1"
set "TLABEL=%~2"
set "TPORT=%~3"
set "TIMG="
for /f "tokens=1 delims=," %%N in ('%TASKLIST% /FI "PID eq %TPID%" /FO CSV /NH') do set "TIMG=%%~N"
if /i "%TIMG%"=="python.exe" goto :do_kill
if /i "%TIMG%"=="pythonw.exe" goto :do_kill
if /i "%TIMG%"=="lightrag-server.exe" goto :do_kill
if /i "%TIMG%"=="mineru-kit.exe" goto :do_kill
echo   [!] 跳过 %TLABEL% (%TPORT%) PID %TPID%：占用者是 %TIMG%，不是本项目进程
exit /b 0

:do_kill
rem 注意：echo 里的半角括号在 if(...) 块里会提前闭合代码块，所以这里用标签跳转，不写 if(...)
%TASKKILL% /F /PID %TPID% >nul 2>&1
if errorlevel 1 goto :kill_fail
echo   [ok] 停止 %TLABEL% (%TPORT%) PID %TPID%
exit /b 0

:kill_fail
echo   [x] 停止 %TLABEL% (%TPORT%) PID %TPID% 失败，可能需要管理员权限
exit /b 0
