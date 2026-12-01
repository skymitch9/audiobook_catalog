@echo off
rem Daily job for the machine that keeps STEPS 8 to 11 after the audiobook pipeline
rem has moved to another one (Task Scheduler: "AudiobookEstateSteps"). The two
rem settings live HERE and nowhere else: not in .env, not in the user environment.
rem In this form (quotes around the whole assignment) a space cannot get into the
rem name or the value. Log: output_files\estate_steps.log.
cd /d "%~dp0.."
set "PYTHONIOENCODING=utf-8"
set "ESTATE_STEPS=9,10,11"
set "DRIVE_PARITY=home"
set "LOG=output_files\estate_steps.log"
echo ================= %date% %time% ================= >> "%LOG%"
git pull --ff-only >> "%LOG%" 2>&1
if errorlevel 1 (
  echo [REFUSED] git pull --ff-only failed: old code and an old catalogue are not used. Nothing done. >> "%LOG%"
  exit /b 3
)
python scripts\run_estate_steps.py >> "%LOG%" 2>&1
exit /b %errorlevel%
