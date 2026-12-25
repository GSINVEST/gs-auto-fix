# 記錄或比對主機現況（唯讀）。重開機前跑一次，重開機後加 -Compare 再跑一次。
param([switch]$Compare, [string]$Path)
. (Join-Path $PSScriptRoot 'common.ps1')
$cfg = Get-CiConfig
if (-not $Path) { $Path = Join-Path $cfg.Root 'baseline.json' }

function Get-HostState {
    $wsl = @((& wsl.exe -l -v) -replace "`0", '' | Select-Object -Skip 1 | Where-Object { $_.Trim() } | ForEach-Object {
        $f = ($_ -replace '^\s*\*', '').Trim() -split '\s+'; "$($f[0]) $($f[1])" })
    $ports = @(Get-NetTCPConnection -State Listen | Where-Object { $_.LocalPort -lt 49152 } | ForEach-Object {
        $n = (Get-Process -Id $_.OwningProcess -ErrorAction SilentlyContinue).ProcessName
        "$($_.LocalPort) $n" } | Sort-Object -Unique)
    $svc = @(Get-Service | Where-Object { $_.Status -eq 'Running' -and $_.StartType -eq 'Automatic' } | ForEach-Object Name | Sort-Object)
    [pscustomobject]@{ time = (Get-Date -Format s); wsl = $wsl; ports = $ports; services = $svc }
}

$now = Get-HostState
if (-not $Compare) {
    New-Item -ItemType Directory -Force (Split-Path $Path) | Out-Null
    Write-Utf8Lf $Path ($now | ConvertTo-Json -Depth 4)
    "已記錄：WSL $($now.wsl.Count) 個、監聽埠 $($now.ports.Count) 個、自動服務 $($now.services.Count) 個 → $Path"
    return
}
$old = [IO.File]::ReadAllText($Path) | ConvertFrom-Json
$bad = 0
foreach ($k in 'wsl', 'ports', 'services') {
    $missing = @($old.$k | Where-Object { $_ -notin $now.$k })
    if ($missing.Count) { $bad += $missing.Count; "重開機後少了（$k）："; $missing | ForEach-Object { "  - $_" } }
    else { "$k：與重開機前一致" }
}
if ($bad) { "共 $bad 項不同。程式可能只是還沒手動打開，請逐項確認。"; exit 1 }
