<#
.SYNOPSIS
  ZERO 联调：以无界面模式启动一次 Grok Build 任务，进程退出后（成功/失败/崩溃）一律发送完成通知。

.DESCRIPTION
  约定（记忆 #120 / #121）：
  - 必须设置代理环境变量，否则 grok 联网会卡住；
  - 命令等价于：'' | & grok.exe --prompt-file <TaskFile> --cwd <WorkDir> --output-format json --no-subagents --always-approve 2>&1
    这里用 System.Diagnostics.Process 启动：标准输入立即关闭（等价于 '' |），stdout 与 stderr 合并写入同一个输出文件（等价于 2>&1），
    同时能拿到 grok 进程 PID，且 CreateNoWindow，不弹窗、不抢焦点；
  - 输出保存到 %TEMP%\zlt_runs\<TaskId>_<yyyyMMdd-HHmmss>.json；
  - finally 中 POST 完成通知：task_id / exit_code / report_path / duration_sec / pid / output_path；
  - 通知地址、密钥只从「用户」环境变量 ZERO_GROK_WEBHOOK_URL / ZERO_GROK_WEBHOOK_KEY 读取，
    绝不打印、绝不写入任何文件；发送失败只显示 HTTP 状态码。

.EXAMPLE
  powershell -NoProfile -ExecutionPolicy Bypass -File tools\liantiao\run_grok_task.ps1 -TaskId T1 -TaskFile D:\x\T1.md -WorkDir $env:TEMP\zlt_T1
.EXAMPLE
  powershell -NoProfile -ExecutionPolicy Bypass -File tools\liantiao\run_grok_task.ps1 -SelfTest
#>
[CmdletBinding()]
param(
    [string]$TaskId = '',
    [string]$TaskFile = '',
    [string]$WorkDir = '',
    [switch]$SelfTest
)

Set-StrictMode -Version 2.0
$GrokExe = 'C:\Users\Administrator\.grok\bin\grok.exe'
$Proxy   = 'http://127.0.0.1:7890'

function Send-ZltNotice {
    param([Collections.IDictionary]$Payload, [switch]$SelfTest)
    # 只读「用户」级环境变量；值只保存在本函数的局部变量中
    $url = [Environment]::GetEnvironmentVariable('ZERO_GROK_WEBHOOK_URL', 'User')
    $key = [Environment]::GetEnvironmentVariable('ZERO_GROK_WEBHOOK_KEY', 'User')
    if ([string]::IsNullOrWhiteSpace($url) -or [string]::IsNullOrWhiteSpace($key)) {
        Write-Host '未设置用户环境变量 ZERO_GROK_WEBHOOK_URL / ZERO_GROK_WEBHOOK_KEY，已跳过完成通知（设置后需重新打开 PowerShell 窗口才生效）。'
        return
    }
    $json  = $Payload | ConvertTo-Json -Compress
    $body  = [Text.Encoding]::UTF8.GetBytes($json)
    $hdr   = @{ Authorization = "Bearer $key" }
    $ctype = 'application/json; charset=utf-8'
    $code  = 0
    try {
        if ($PSVersionTable.PSVersion.Major -ge 7) {
            $sc = 0
            $null = Invoke-RestMethod -Uri $url -Method Post -Headers $hdr -ContentType $ctype -Body $body `
                        -Proxy $Proxy -TimeoutSec 30 -StatusCodeVariable sc -ErrorAction Stop
            $code = [int]$sc
        } else {
            # Windows PowerShell 5.1 的 Invoke-RestMethod 拿不到状态码，改用 Invoke-WebRequest（同样显式走代理）
            $r = Invoke-WebRequest -Uri $url -Method Post -Headers $hdr -ContentType $ctype -Body $body `
                        -Proxy $Proxy -TimeoutSec 30 -UseBasicParsing -ErrorAction Stop
            $code = [int]$r.StatusCode
        }
        if ($SelfTest) { Write-Host ("自测通知已发送，HTTP {0}" -f $code) }
        else           { Write-Host ("完成通知已发送，HTTP {0}" -f $code) }
    } catch {
        # 只显示状态码：异常信息里可能带地址，不能打印
        $status = '无响应'
        try {
            $resp = $_.Exception.Response
            if ($null -ne $resp -and $null -ne $resp.StatusCode) { $status = [string][int]$resp.StatusCode }
        } catch { }
        Write-Host ("通知发送失败，HTTP {0}" -f $status)
    } finally {
        $url = $null; $key = $null; $hdr = $null
    }
}

# ---------------- 自测：不运行 grok，只发一条最小通知 ----------------
if ($SelfTest) {
    Send-ZltNotice -Payload ([ordered]@{ task_id = 'selftest'; exit_code = 0 }) -SelfTest
    exit 0
}

# ---------------- 参数检查 ----------------
if ([string]::IsNullOrWhiteSpace($TaskId) -or [string]::IsNullOrWhiteSpace($TaskFile) -or [string]::IsNullOrWhiteSpace($WorkDir)) {
    Write-Host '用法：run_grok_task.ps1 -TaskId <编号> -TaskFile <任务书路径> -WorkDir <工作目录>   或   run_grok_task.ps1 -SelfTest'
    exit 2
}
if ($TaskId -notmatch '^[A-Za-z0-9_.-]{1,64}$') { Write-Host "任务编号只能包含字母、数字、_ . -：$TaskId"; exit 2 }

$TaskFile   = [IO.Path]::GetFullPath($TaskFile)
$WorkDir    = [IO.Path]::GetFullPath($WorkDir)
$runDir     = Join-Path $env:TEMP 'zlt_runs'
$stamp      = Get-Date -Format 'yyyyMMdd-HHmmss'
$outputPath = Join-Path $runDir ("{0}_{1}.json" -f $TaskId, $stamp)
$reportPath = Join-Path $WorkDir ("docs\liantiao\reports\{0}.md" -f $TaskId)

$exitCode = -1
$grokPid  = 0
$sw       = [Diagnostics.Stopwatch]::StartNew()

try {
    New-Item -ItemType Directory -Force -Path $runDir | Out-Null
    if (-not (Test-Path -LiteralPath $GrokExe))  { throw "找不到 Grok Build：$GrokExe" }
    if (-not (Test-Path -LiteralPath $TaskFile)) { throw "找不到任务书：$TaskFile" }
    if (-not (Test-Path -LiteralPath $WorkDir))  { throw "找不到工作目录：$WorkDir" }

    # 代理（记忆 #120：不设会卡住）；子进程继承本进程环境
    $env:HTTPS_PROXY = $Proxy
    $env:HTTP_PROXY  = $Proxy
    $env:NO_PROXY    = 'localhost,127.0.0.1'

    $psi = New-Object Diagnostics.ProcessStartInfo
    $psi.FileName  = $GrokExe
    $psi.Arguments = ('--prompt-file "{0}" --cwd "{1}" --output-format json --no-subagents --always-approve' -f $TaskFile, $WorkDir)
    $psi.WorkingDirectory       = $WorkDir
    $psi.UseShellExecute        = $false
    $psi.CreateNoWindow         = $true
    $psi.RedirectStandardInput  = $true
    $psi.RedirectStandardOutput = $true
    $psi.RedirectStandardError  = $true
    $psi.StandardOutputEncoding = [Text.Encoding]::UTF8
    $psi.StandardErrorEncoding  = [Text.Encoding]::UTF8

    Write-Host ("[{0}] 启动 Grok Build：任务 {1}，工作目录 {2}" -f (Get-Date -Format 'HH:mm:ss'), $TaskId, $WorkDir)
    $p = [Diagnostics.Process]::Start($psi)
    $grokPid = $p.Id
    Write-Host ("grok PID={0}，输出文件 {1}" -f $grokPid, $outputPath)
    $p.StandardInput.Close()                       # 等价于 '' | ：不给交互输入
    $outTask = $p.StandardOutput.ReadToEndAsync()  # 两路同时读，避免缓冲区写满卡死
    $errTask = $p.StandardError.ReadToEndAsync()
    $p.WaitForExit()
    $exitCode = $p.ExitCode
    $text = $outTask.Result
    if ($errTask.Result) { $text += $errTask.Result }   # 等价于 2>&1
    [IO.File]::WriteAllText($outputPath, $text, (New-Object Text.UTF8Encoding($false)))
} catch {
    Write-Host ("运行失败：{0}" -f $_.Exception.Message)
    if (-not (Test-Path -LiteralPath $outputPath)) {
        try { [IO.File]::WriteAllText($outputPath, ("{{""wrapper_error"":{0}}}" -f ($_.Exception.Message | ConvertTo-Json)), (New-Object Text.UTF8Encoding($false))) } catch { }
    }
} finally {
    $sw.Stop()
    $duration = [int][Math]::Round($sw.Elapsed.TotalSeconds)
    Write-Host ("[{0}] 结束：退出码 {1}，用时 {2} 秒" -f (Get-Date -Format 'HH:mm:ss'), $exitCode, $duration)
    Send-ZltNotice -Payload ([ordered]@{
        task_id      = $TaskId
        exit_code    = $exitCode
        report_path  = $reportPath
        duration_sec = $duration
        pid          = $grokPid
        output_path  = $outputPath
    })
}
exit $exitCode
