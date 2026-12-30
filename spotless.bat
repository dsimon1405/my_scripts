@echo off
echo Running Spotless code formatting...

cd /d "%~dp0..\.."

call mvn spotless:apply

if %errorlevel% equ 0 (
    echo [SUCCESS] Code formatting completed successfully!
) else (
    echo [ERROR] Spotless formatting failed. Please check maven logs.
)