@echo off
cd /d "%~dp0"
REM Genera dist\TakeMyNotes\ (la app en una carpeta, sin consola) y el instalador. Usa .venv
REM para no contaminar el Python del sistema.
REM --onedir y no --onefile (17/12): el de un archivo se descomprime entero en cada arranque y
REM los antivirus lo miran con más sospecha; Inno Setup empaqueta la carpeta igual.
if not exist .venv\Scripts\python.exe (
  python -m venv .venv || goto :err
)
.venv\Scripts\python -m pip install -r requirements.txt pyinstaller==6.21.0 || goto :err
REM pystray._win32 a mano: congelado, PyInstaller no lo detecta y el icono de la bandeja no sale
.venv\Scripts\python -m PyInstaller --onedir --noconfirm --noconsole --name TakeMyNotes --icon ui\icon.ico ^
  --add-data "ui;ui" --collect-all webview --hidden-import pystray._win32 takemynotes.py || goto :err
echo.
echo Listo: dist\TakeMyNotes\TakeMyNotes.exe
REM la versión sale de takemynotes.py (VERSION): una sola, la del CHANGELOG
set "VER="
for /f %%V in ('.venv\Scripts\python -c "import takemynotes;print(takemynotes.VERSION)"') do set "VER=%%V"
if not defined VER (echo No se pudo leer VERSION de takemynotes.py & goto :err)
echo (La API key se pone dentro de la app, en Configuracion.)

REM Instalador con carpeta en el menu Inicio (installer.iss). Opcional: solo si esta Inno Setup 6
REM (https://jrsoftware.org/isdl.php, o: winget install JRSoftware.InnoSetup).
set "ISCC="
for %%P in ("%ProgramFiles(x86)%\Inno Setup 6\ISCC.exe" "%ProgramFiles%\Inno Setup 6\ISCC.exe" ^
            "%LOCALAPPDATA%\Programs\Inno Setup 6\ISCC.exe") do if exist %%P set "ISCC=%%~P"
if defined ISCC (
  "%ISCC%" /Q /DAppVersion=%VER% installer.iss || goto :err
  echo Instalador: dist\TakeMyNotes-Setup-*.exe
) else (
  echo Sin Inno Setup 6: no se genera el instalador, solo el .exe.
)
pause
exit /b 0

:err
echo.
echo FALLO el build. Revisa el error de arriba.
pause
exit /b 1
