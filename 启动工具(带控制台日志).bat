@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo 正在启动选择题快速识图工具（带日志输出窗口，关闭此窗口或按 Alt+Shift+Q 即可退出）...
python "%~dp0quiz_helper.py"
pause
