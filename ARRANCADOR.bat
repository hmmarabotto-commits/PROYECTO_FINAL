@echo off
title HM SOLUCIONES - ACTUALIZADOR
color 0b
echo --------------------------------------------------
echo   ACTUALIZANDO MOTORES DE DESCARGA...
echo --------------------------------------------------

:: 1. Intentar instalar dependencias en silencio
python -m pip install flask yt-dlp requests --quiet

:: 2. Limpiar base de datos si tiene nombre viejo
if exist gustos ren gustos base_datos.json

:: 3. Abrir el navegador automáticamente
start http://localhost:8080

:: Forzar actualizacion de yt-dlp (CRITICO PARA QUE FUNCIONE HOY)
python -m pip install --upgrade yt-dlp flask requests --quiet

echo.
echo [OK] Todo actualizado. Iniciando servidor...
echo.
python app.py
pause