@echo off
chcp 65001 >nul
cd /d "%~dp0"

if not exist "venv\Scripts\python.exe" (
    echo [Ошибка] Виртуальное окружение venv не найдено.
    pause
    exit /b 1
)

findstr /R /C:"^DISCORD_TOKEN=..*" ".env" >nul 2>&1
if errorlevel 1 (
    echo [Ошибка] В файле .env не заполнен DISCORD_TOKEN!
    echo Откройте файл .env, вставьте токен после знака = и сохраните файл.
    pause
    exit /b 1
)

echo Запуск музыкального Discord-бота...
"venv\Scripts\python.exe" bot.py
pause
