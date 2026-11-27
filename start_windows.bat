@echo off
chcp 65001 >nul
cd /d "%~dp0"
set PY=
where py >nul 2>nul && set PY=py
if not defined PY (where python >nul 2>nul && set PY=python)
if not defined PY (
  echo 没找到 Python。请先到 https://www.python.org/downloads/ 安装，安装时勾选 Add python.exe to PATH。
  pause
  exit /b
)
rem 第一次运行时自动安装 Pillow（让极简模式的圆环和图标更平滑），装不上也不影响使用
%PY% -c "import PIL" >nul 2>nul || (echo 正在安装 Pillow，只需一次… & %PY% -m pip install --user -q pillow)
where pyw >nul 2>nul && (start "" pyw "%~dp0quota_widget.py" & exit /b)
where pythonw >nul 2>nul && (start "" pythonw "%~dp0quota_widget.py" & exit /b)
start "" %PY% "%~dp0quota_widget.py"
