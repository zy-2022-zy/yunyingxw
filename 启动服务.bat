@echo off
chcp 65001 >nul
title 运营商报备自动化助手

set "PY=python"
if defined CONDA_PREFIX if exist "%CONDA_PREFIX%\python.exe" set "PY=%CONDA_PREFIX%\python.exe"
if "%PY%"=="python" if exist "%USERPROFILE%\anaconda3\envs\yunyingxw\python.exe" set "PY=%USERPROFILE%\anaconda3\envs\yunyingxw\python.exe"

"%PY%" -c "import fastapi, uvicorn, playwright, xlrd" >nul 2>&1
if errorlevel 1 (
    echo [错误] 请激活项目 Python 环境并安装 requirements.txt 中的依赖。
    pause
    exit /b 1
)

cd /d "%~dp0"
echo 服务启动中... 请勿关闭本窗口
echo 前台页面: http://127.0.0.1:8000/
echo 接口文档: http://127.0.0.1:8000/docs
echo.

"%PY%" run.py

echo.
echo 服务已停止。
pause
