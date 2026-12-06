@echo off
chcp 65001 >nul
cd /d "%~dp0"
title 淘宝竞品监控 AI Agent
echo ============================================
echo   淘宝竞品监控 AI Agent · Web 看板
echo   启动后浏览器访问  http://localhost:8501
echo   关闭本窗口即停止服务
echo ============================================
echo.
".venv\Scripts\python.exe" -m streamlit run web_app.py
echo.
echo 服务已停止。
pause

@echo off
chcp 65001 >nul
cd /d "%~dp0"
title 竞品监控调度器
echo 调度器运行中：每 10 分钟检查采集超时，每天 18:00 出日报。
echo 本窗口必须保持打开，关掉就不跑了。
echo.
".venv\Scripts\python.exe" scheduler.py
pause