@echo off
python "%~dp0fake_grok.py" %*
if errorlevel 9009 py -3 "%~dp0fake_grok.py" %*
exit /b %ERRORLEVEL%
