@echo off
rem Starts QUALIA Studio and immediately begins the unattended overnight design batch
rem on every photo in the "inbox" folder. Leave ComfyUI running and go to bed.
cd /d "%~dp0"
call "%~dp0START_QUALIA_STUDIO.bat" --night-shift
