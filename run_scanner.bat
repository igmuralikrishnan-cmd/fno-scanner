@echo off
cd /d "%~dp0"
python -m pip install -q -r requirements.txt
python fno_scanner.py --open
pause
