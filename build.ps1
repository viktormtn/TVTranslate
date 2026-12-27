# Сборка TVTranslate.exe в папку dist\TVTranslate
$ErrorActionPreference = 'Stop'
Set-Location $PSScriptRoot
$python = '.\.venv\Scripts\python.exe'
if (-not (Test-Path '.\ffmpeg\ffmpeg.exe')) { throw 'Нет папки ffmpeg с ffmpeg.exe и ffprobe.exe' }

$env:QT_QPA_PLATFORM = 'offscreen'
& $python -c "from PySide6.QtWidgets import QApplication; a = QApplication([]); from tvcast.app import app_icon; assert app_icon().pixmap(256, 256).save('icon.ico')"
if ($LASTEXITCODE) { throw 'Не удалось создать значок' }
Remove-Item Env:QT_QPA_PLATFORM

& $python -m PyInstaller --noconfirm --clean --windowed --name TVTranslate --icon icon.ico --log-level WARN main.py
if ($LASTEXITCODE) { throw 'PyInstaller завершился с ошибкой' }
Copy-Item .\ffmpeg .\dist\TVTranslate\ffmpeg -Recurse
'Готово: ' + (Resolve-Path '.\dist\TVTranslate\TVTranslate.exe')
