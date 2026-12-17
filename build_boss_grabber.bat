@echo off
chcp 65001 >nul
REM ============================================================
REM  Boss 直聘岗位抓取助手 - 一键打包脚本
REM  产物：桌面 BossGrabber\  目录（BossGrabber.exe + ms-playwright 浏览器）
REM  说明：构建在临时目录进行，避免受控文件夹拦截；浏览器随包分发。
REM ============================================================
setlocal EnableDelayedExpansion

set "WORK=%~dp0"
if "%WORK:~-1%"=="\" set "WORK=%WORK:~0,-1%"
set "PY=python"
set "BUILD=%TEMP%\boss_grabber_build_%RANDOM%%RANDOM%"

echo [1/5] 准备构建目录: %BUILD%
mkdir "%BUILD%" 2>nul
xcopy /E /I /Y "%WORK%\BossGrabber" "%BUILD%\BossGrabber" >nul
copy /Y "%WORK%\BossGrabber\main.py" "%BUILD%\main.py" >nul
if errorlevel 1 ( echo 复制源码失败 & pause & exit /b 1 )

echo [2/5] 安装/更新依赖 playwright openpyxl pyinstaller
%PY% -m pip install --upgrade pip >nul 2>&1
%PY% -m pip install playwright openpyxl pyinstaller
if errorlevel 1 ( echo 依赖安装失败 & pause & exit /b 1 )

echo [3/5] 下载 Firefox 浏览器到构建目录
set "PLAYWRIGHT_BROWSERS_PATH=%BUILD%\ms-playwright"
%PY% -m playwright install firefox
if errorlevel 1 ( echo 浏览器下载失败，请检查网络 & pause & exit /b 1 )

echo [4/5] PyInstaller 打包
cd /d "%BUILD%"
%PY% -m PyInstaller --noconfirm --clean --onefile --windowed ^
  --name BossGrabber ^
  --collect-all playwright ^
  --paths "%BUILD%" ^
  main.py
if errorlevel 1 ( echo 打包失败 & pause & exit /b 1 )

echo [5/5] 组装浏览器到产物并复制到桌面
xcopy /E /I /Y "%BUILD%\ms-playwright" "%BUILD%\dist\ms-playwright" >nul

set "DEST=%USERPROFILE%\Desktop\BossGrabber"
if exist "%DEST%" rmdir /S /Q "%DEST%"
xcopy /E /I /Y "%BUILD%\dist" "%DEST%" >nul

echo.
echo ============================================================
echo  打包完成！
echo  产物目录: %DEST%
echo  运行 %DEST%\BossGrabber.exe 即可（首次会在数据目录建立登录态）
echo ============================================================
pause
endlocal
