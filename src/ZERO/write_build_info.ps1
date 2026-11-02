# Generate Resources/zero_build_info.json. Git missing or failing must not fail the build.
param(
    [Parameter(Mandatory = $true)][string]$OutPath
)
$ErrorActionPreference = 'Continue'
$commit = 'unknown'
$dirty = $false
$repo = $PSScriptRoot
try {
    $git = Get-Command git -ErrorAction SilentlyContinue
    if ($git) {
        $rev = & git -C $repo rev-parse --short=12 HEAD 2>$null
        if ($LASTEXITCODE -eq 0 -and $rev) {
            $commit = (($rev | Select-Object -First 1).ToString().Trim())
            if (-not $commit) { $commit = 'unknown' }
        }
        $status = & git -C $repo status --porcelain 2>$null
        if ($LASTEXITCODE -eq 0) {
            $text = ($status | Out-String)
            $dirty = -not [string]::IsNullOrWhiteSpace($text)
        }
    }
} catch {
    $commit = 'unknown'
    $dirty = $false
}
$payload = [ordered]@{
    build_time = [DateTime]::UtcNow.ToString('yyyy-MM-ddTHH:mm:ssZ')
    git_commit = $commit
    git_dirty  = [bool]$dirty
}
try {
    $dir = Split-Path -Parent $OutPath
    if ($dir -and -not (Test-Path -LiteralPath $dir)) {
        New-Item -ItemType Directory -Path $dir | Out-Null
    }
    $json = $payload | ConvertTo-Json -Compress
    $utf8 = New-Object System.Text.UTF8Encoding $false
    [System.IO.File]::WriteAllText($OutPath, $json, $utf8)
} catch {
    # Caller may write a fallback. Do not fail the compile.
}
exit 0
