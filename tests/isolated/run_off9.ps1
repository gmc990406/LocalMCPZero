# OFF-9 baseline runner (batch 0). Zero-cost: isolated env under real %TEMP%, no live DB copy,
# port range 18800+, real grok.exe blocked by tests\isolated\guard\sitecustomize.py.
param([string]$Label = "off9", [string]$Python = "")
$ErrorActionPreference = "Continue"
$T = [Environment]::GetEnvironmentVariable("TEMP", "User"); if (-not $T) { $T = "$env:LOCALAPPDATA\Temp" }
$Z = Split-Path (Split-Path $PSScriptRoot -Parent) -Parent
if (-not $Python) { $Python = if ($env:ZVFIX_PYTHON) { $env:ZVFIX_PYTHON } else { "$T\zvfix_venv\Scripts\python.exe" } }
$T = [Environment]::ExpandEnvironmentVariables($T)
$env:TEMP = $T; $env:TMP = $T; $env:TMPDIR = $T   # ZERO shells set TMPDIR to their session temp; pytest tmp_path must stay in the real %TEMP%
$env:ZVFIX_ENV_ROOT = "$T\zvfix_env_lo"; $env:ZVFIX_NO_LIVE_COPY = "1"; $env:ZVFIX_PORT_START = "18800"
$env:PYTHONPATH = "$Z\tests\isolated\guard"; $env:ZLO_GROK_GUARD_LOG = "$T\zvfix_env_lo_$Label.guard.log"
# ZERO MCP shells inject ZERO_DATA_ROOT etc. = production ZERO-Data; strip them (and MCP_*) before anything starts
Get-ChildItem Env: | Where-Object { $_.Name -like "MCP_*" -or $_.Name -like "ZERO_*" -or ($_.Name -notin @("TEMP", "TMP", "TMPDIR") -and $_.Value -like "*net9.0-windows\ZERO-Data*") } | ForEach-Object { Remove-Item "Env:$($_.Name)" }
$env:ZERO_TEST_ARTIFACTS = "$T\zvfix_env_lo_artifacts"   # test-process only; zvfix_env strips ZERO_* from the isolated server env
$cfg = "$env:USERPROFILE\.grok\config.toml"
$h0 = if (Test-Path $cfg) { (Get-FileHash $cfg).Hash.Substring(0, 12) } else { "absent" }
Set-Location $Z
$files = Get-ChildItem tests\python\test_*liantiao*.py | ForEach-Object { "tests/python/" + $_.Name }
$t0 = Get-Date
& $Python -m pytest @files -p no:cacheprovider -q -rfEs --junitxml "$T\zvfix_env_lo_$Label.xml" 2>&1
"elapsed_s=" + [int]((Get-Date) - $t0).TotalSeconds
$h1 = if (Test-Path $cfg) { (Get-FileHash $cfg).Hash.Substring(0, 12) } else { "absent" }
"user_grok_config_sha12 $h0 -> $h1"
if (Test-Path $env:ZLO_GROK_GUARD_LOG) { "guard_blocks=" + (Get-Content $env:ZLO_GROK_GUARD_LOG).Count } else { "guard_blocks=0" }
"OFF9_DONE"
