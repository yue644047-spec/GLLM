@echo off
chcp 65001 >nul
title 知识大脑 License 生成器
cd /d "%~dp0.."
set "PYTHON_EXE=D:\ProgramData\anaconda3\envs\clora\python.exe"
if not exist "%PYTHON_EXE%" set "PYTHON_EXE=python"
"%PYTHON_EXE%" -X utf8 license_tool\keygen_gui.py
pause
