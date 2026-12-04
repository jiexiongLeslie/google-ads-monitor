@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo ================================
echo  SUNLU 广告监测服务启动中...
echo  本机访问: http://localhost:8899/
echo  局域网访问: http://本机IP:8899/
echo  关闭此窗口即停止服务
echo ================================
python monitor_server.py
pause
