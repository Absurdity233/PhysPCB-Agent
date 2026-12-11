@echo off
chcp 65001 >nul
title PhysPCB-Agent（铜场智修）本地可视化工作台
cd /d "%~dp0"

if exist ".venv\Scripts\physpcb.exe" (
    echo [PhysPCB-Agent] 正在启动本地中文可视化工作台 (http://127.0.0.1:8765) ...
    ".venv\Scripts\physpcb.exe" ui --port 8765
) else (
    echo [PhysPCB-Agent] 使用系统 Python 启动本地中文可视化工作台 (http://127.0.0.1:8765) ...
    python -m physpcb.cli ui --port 8765
)
pause
