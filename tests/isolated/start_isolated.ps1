# 启动隔离 ZERO MCP 实例（端口默认 18766，绝不使用 8766；Token 取自 $env:ZVFIX_TOKEN，不打印）
param([int]$Port = 18766, [string]$Name = 'manual', [switch]$NoLiveCopy, [int]$Seconds = 0)
$ErrorActionPreference = 'Stop'
if (-not $env:ZVFIX_TOKEN -or $env:ZVFIX_TOKEN.Length -lt 24) { throw '请先设置 $env:ZVFIX_TOKEN（至少 24 个字符）' }
if ($Port -eq 8766) { throw '隔离实例禁止使用生产端口 8766' }
$repo = Split-Path -Parent (Split-Path -Parent $PSScriptRoot)
$py = if ($env:ZVFIX_PYTHON) { $env:ZVFIX_PYTHON } else { Join-Path $env:TEMP 'zvfix_venv\Scripts\python.exe' }
if (-not (Test-Path $py)) { throw "找不到 Python：$py（需安装 mcp、pytest；可用 ZVFIX_PYTHON 指定）" }
$args2 = @((Join-Path $repo 'tests\python\start_isolated.py'), '--port', $Port, '--name', $Name)
if ($NoLiveCopy) { $args2 += '--no-live-copy' }
if ($Seconds -gt 0) { $args2 += @('--seconds', $Seconds) }
& $py @args2
