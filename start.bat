@echo off
chcp 65001 >nul
setlocal enabledelayedexpansion
title Knowledge Brain 一键启动
cd /d "%~dp0"

echo ==============================================
echo   知识大脑 Knowledge Brain - 一键启动
echo ==============================================

set "NEO4J_BIN=D:\neo4j-gllm\bin\neo4j.bat"

REM ---------- 1. 检查 / 启动 Neo4j (7688) ----------
echo [1/3] 检查 Neo4j ...
powershell -NoProfile -Command "$c=New-Object Net.Sockets.TcpClient;try{$c.Connect('127.0.0.1',7688);$c.Close();exit 0}catch{exit 1}"
if !errorlevel!==0 (
  echo   Neo4j 已运行 OK
) else (
  if not exist "%NEO4J_BIN%" goto no_neo4j
  echo   Neo4j 未运行，尝试自动启动 ...
  call "%NEO4J_BIN%" start
  echo   等待 Neo4j 就绪（最多 120 秒）...
  set /a N=0
  :wait_neo4j
  set /a N+=1
  if !N! GEQ 60 (
    echo   [X] Neo4j 启动超时，请手动启动 Neo4j 后重试
    goto fail
  )
  timeout /t 2 /nobreak >nul
  powershell -NoProfile -Command "$c=New-Object Net.Sockets.TcpClient;try{$c.Connect('127.0.0.1',7688);$c.Close();exit 0}catch{exit 1}"
  if !errorlevel! NEQ 0 goto wait_neo4j
  echo   Neo4j 已就绪 OK
)
goto neo4j_done

:no_neo4j
echo   [X] 未找到 Neo4j 启动脚本: %NEO4J_BIN%
echo       请手动启动 Neo4j 后重新运行本脚本
goto fail

:neo4j_done

REM ---------- 2. 检查 / 启动 MySQL (3306) ----------
echo [2/3] 检查 MySQL ...
powershell -NoProfile -Command "$c=New-Object Net.Sockets.TcpClient;try{$c.Connect('127.0.0.1',3306);$c.Close();exit 0}catch{exit 1}"
if !errorlevel!==0 (
  echo   MySQL 已运行 OK
) else (
  echo   MySQL 未运行，尝试启动服务 mysql ...
  net start mysql >nul 2>&1
  timeout /t 3 /nobreak >nul
  powershell -NoProfile -Command "$c=New-Object Net.Sockets.TcpClient;try{$c.Connect('127.0.0.1',3306);$c.Close();exit 0}catch{exit 1}"
  if !errorlevel! NEQ 0 (
    echo   [X] MySQL 启动失败，请手动启动 MySQL 服务后重试
    goto fail
  )
  echo   MySQL 已就绪 OK
)

REM ---------- 3. 启动 Web 服务 ----------
echo [3/3] 启动 Knowledge Brain 服务 ...
echo   前端: http://localhost:8000/brain
echo ==============================================
cd /d "%~dp0scripts"
REM clora 环境含 CUDA 版 torch（GPU 矩阵计算/归一化），本地 MinerU 回退也走 GPU
set "PYTHON_EXE=D:\ProgramData\anaconda3\envs\clora\python.exe"
if not exist "%PYTHON_EXE%" set "PYTHON_EXE=python"
"%PYTHON_EXE%" -X utf8 -m uvicorn main:app --host 0.0.0.0 --port 8000

echo.
echo 服务已退出。按任意键关闭窗口...
pause >nul
exit /b 0

:fail
echo.
echo ==============================================
echo   [X] 启动前置依赖失败，请检查上方提示后重试
echo ==============================================
pause
exit /b 1
