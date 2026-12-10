@echo off
chcp 65001 >nul
setlocal
title MinerU 解析服务 (8001)

rem 启动 MinerU 解析服务（127.0.0.1:8001）
rem 用法：双击本文件，或在项目根目录执行 scripts\start-mineru.cmd
rem
rem 三代环境变量在这里钉死，不靠人记：
rem   MINERU_DEVICE_MODE=cpu / MINERU_TABLE_DEVICE=cpu  本机无 GPU，省掉 CUDA 探测
rem   MINERU_MODEL_SOURCE=modelscope                    国内源，比 HuggingFace 稳
rem
rem 档位在启动参数里一次定死 --tier flash：
rem   parse() 对 PDF 的默认档位是 standard（要跑 VLM），CPU 上会让 28 页报告跑几十分钟。
rem   定在服务端，主程序根本碰不到 standard，也就不存在"某处漏传档位"。

set "ROOT=%~dp0.."
for %%I in ("%ROOT%") do set "ROOT=%%~fI"
set "EXE=%ROOT%\services\mineru\venv\Scripts\mineru-kit.exe"

rem 服务会在当前目录下建 blobs\ 与 .mineru-service.lock，固定到项目根目录，位置可预期
cd /d "%ROOT%"

if not exist "%EXE%" (
    echo [错误] 找不到 %EXE%
    echo         请先在 services\mineru 下建 venv 并安装：
    echo           python -m venv venv
    echo           venv\Scripts\pip install mineru --index-url https://pypi.org/simple
    pause
    exit /b 1
)

set "MINERU_DEVICE_MODE=cpu"
set "MINERU_TABLE_DEVICE=cpu"
set "MINERU_MODEL_SOURCE=modelscope"

rem 模型没下齐就别启动，否则每份文档都要等到超时才报错
echo 检查解析模型 ...
"%EXE%" models verify --tier basic
if errorlevel 1 (
    echo [错误] 模型不齐，先执行：
    echo           "%EXE%" models download --tier basic -s modelscope
    pause
    exit /b 1
)

rem 只看 127.0.0.1:8001：本机 8001 上还挂着 Docker 的 0.0.0.0:8001 与 [::1]:8001，
rem 那两个不挡我们绑回环地址，也不该被当成"端口已被占用"。
set "BUSY="
for /f "tokens=2,5" %%A in ('%SystemRoot%\System32\netstat.exe -ano ^| %SystemRoot%\System32\findstr.exe "LISTENING"') do (
    if /i "%%A"=="127.0.0.1:8001" set "BUSY=%%B"
)
if not defined BUSY goto :port_free
echo [错误] 127.0.0.1:8001 已被占用（PID %BUSY%）。先在任务管理器里结束它，或改用 8011 并同步修改 .env 的 MINERU_API_URL。
pause
exit /b 1

:port_free
echo MinerU 启动中：http://127.0.0.1:8001  tier=flash  device=cpu
echo 首次解析会加载模型，第一份文档会慢一些。
"%EXE%" api-server --host 127.0.0.1 --port 8001 --tier flash --concurrency 1

echo.
echo MinerU 已退出（代码 %ERRORLEVEL%）。
endlocal
