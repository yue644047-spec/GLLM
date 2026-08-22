@echo off
chcp 65001 >nul
title 知识大脑 · 桌面客户端
cd /d "%~dp0.."

set "PYTHON_EXE=D:\ProgramData\anaconda3\envs\clora\python.exe"
if not exist "%PYTHON_EXE%" set "PYTHON_EXE=python"

REM ---- 首次运行自动安装桌面客户端依赖 ----
"%PYTHON_EXE%" -c "import webview, clr" >nul 2>&1
if errorlevel 1 (
  echo 首次运行：正在安装桌面客户端依赖 pywebview / pythonnet ...
  "%PYTHON_EXE%" -m pip install pywebview pythonnet --no-input
  echo.
)

"%PYTHON_EXE%" -X utf8 desktop\client.py %*

echo.
echo 客户端已退出。
pause
