@echo off
setlocal

:: =================================================================================
:: Script de Build para Versão GUI (pywebview) do Catálogo de Peças
:: =================================================================================

set APP_NAME=CatalogoDePecas
if "%APP_VERSION%"=="" (
    for /f "usebackq delims=" %%i in (`git describe --tags --abbrev^=0 2^>nul`) do set APP_VERSION=%%i
)
if "%APP_VERSION%"=="" (
    set APP_VERSION=2.2.8
)
set ENTRY_SCRIPT=run_gui.py
set ICON_FILE=static\favicon.ico
set INNO_SCRIPT=instalador_gui.iss

echo.
echo [BUILD GUI] Iniciando build da versao desktop (pywebview)...
echo [BUILD GUI] Versao: %APP_VERSION%
echo.

pushd "%~dp0"

:: Detecta Python: preferimos .venv, depois executavel real do Python, depois py -3 do Windows, depois python no PATH
set "PY_CMD=python"
set "PY_ARGS="
if exist ".venv\Scripts\python.exe" (
    set "PY_CMD=.venv\Scripts\python.exe"
    set "PY_ARGS="
)
if "%PY_CMD%"=="python" (
    if exist "%LOCALAPPDATA%\Programs\Python\Python310\python.exe" (
        set "PY_CMD=%LOCALAPPDATA%\Programs\Python\Python310\python.exe"
    )
    if exist "C:\Program Files\Python310\python.exe" (
        set "PY_CMD=C:\Program Files\Python310\python.exe"
    )
    if exist "C:\Users\%USERNAME%\AppData\Local\Programs\Python\Python310\python.exe" (
        set "PY_CMD=C:\Users\%USERNAME%\AppData\Local\Programs\Python\Python310\python.exe"
    )
)
if "%PY_CMD%"=="python" (
    where py >nul 2>&1
    if not errorlevel 1 (
        set "PY_CMD=py"
        set "PY_ARGS=-3"
    )
)

echo [INFO] Usando Python: %PY_CMD% %PY_ARGS%

:: Instala dependências de build se necessário
echo [1/4] Verificando dependencias...
"%PY_CMD%" %PY_ARGS% -m pip show pywebview >nul 2>&1
if errorlevel 1 (
    echo [INFO] Instalando pywebview...
    "%PY_CMD%" %PY_ARGS% -m pip install pywebview
)

"%PY_CMD%" %PY_ARGS% -m pip show pyinstaller >nul 2>&1
if errorlevel 1 (
    echo [INFO] Instalando PyInstaller...
    "%PY_CMD%" %PY_ARGS% -m pip install pyinstaller
)

:: Limpeza
echo [2/4] Limpando builds anteriores...
if exist "build" rmdir /s /q "build"
if exist "dist" rmdir /s /q "dist"
if exist "Output" rmdir /s /q "Output"
if exist "run_gui.spec" del "run_gui.spec"

:: Gera version.json
echo {"version":"%APP_VERSION%"} > version.json

:: Build com PyInstaller
echo [3/4] Empacotando com PyInstaller (modo GUI)...

set "PY_INSTALLER_ADDDATA=templates;templates;static;static;version.json;."

:: Opcionalmente inclui DB
set "INCLUDE_DB=%INCLUDE_DB%"
if "%INCLUDE_DB%"=="1" (
    echo [INFO] INCLUDE_DB=1 detectado. Copiando banco de dados...
    "%PY_CMD%" %PY_ARGS% scripts\copy_db.py
    if exist "data\catalogo.db" (
        set "PY_INSTALLER_ADDDATA=%PY_INSTALLER_ADDDATA%;data;data"
    )
)

:: Chama PyInstaller com configurações otimizadas para GUI
call "%PY_CMD%" %PY_ARGS% -m PyInstaller --noconfirm ^
    --onefile ^
    --windowed ^
    --name "CatalogoDePecas" ^
    --icon="%ICON_FILE%" ^
    --add-data "templates;templates" ^
    --add-data "static;static" ^
    --add-data "version.json;." ^
    --hidden-import=webview ^
    --hidden-import=waitress ^
    --hidden-import=flask ^
    --collect-all=webview ^
    %ENTRY_SCRIPT%

if errorlevel 1 (
    echo.
    echo [ERRO] PyInstaller falhou!
    goto:end
)

echo [4/4] Build concluído com sucesso!
echo.
echo Executavel gerado: dist\CatalogoDePecas.exe
echo.
echo Para testar: .\dist\CatalogoDePecas.exe
echo.

:end
popd
pause
