@echo off

cd /d "%~dp0..\.."

echo Downloading API documentation...
curl -sf http://localhost:9090/api-docs.yaml -o openapi.yaml

if %errorlevel% equ 0 (
    echo [SUCCESS] openapi.yaml downloaded successfully!
) else (
    echo [ERROR] Failed to download file. Check if the server is running on http://localhost:9090
)