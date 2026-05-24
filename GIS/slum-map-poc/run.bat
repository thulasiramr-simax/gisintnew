@echo off
REM ===== Indira Nagara - Raichur 3D GIS Viewer =====
REM Double-click this file to start the viewer.

cd /d "%~dp0backend"

echo.
echo   Starting Indira Nagara 3D GIS Viewer...
echo.
echo   When it says "Application startup complete", open this in your browser:
echo.
echo       http://127.0.0.1:8000/
echo.
echo   Leave this window open while using the viewer.
echo   Press Ctrl+C here to stop the server.
echo.

".venv\Scripts\python.exe" -m uvicorn main:app --port 8000

echo.
echo   Server stopped.
pause
