@echo off
chcp 65001 >nul
title 运营商报备自动化助手

set "PY=C:\Users\Administrator\AppData\Local\Programs\Python\Python312\python.exe"
set "PROJ=G:\运营商报备自动化助手\yunyingxw-main"

if not exist "%PY%" (
    echo [错误] 找不到 Python 3.12: %PY%
    pause
    exit /b 1
)

cd /d "%PROJ%"
echo 服务启动中... 请勿关闭本窗口
echo 前台页面: http://127.0.0.1:8000/
echo 接口文档: http://127.0.0.1:8000/docs
echo.

"%PY%" run.py

echo.
echo 服务已停止。
pause
