# 啟用 Hyper-V。需要管理員權限。不會自動重開機。
. (Join-Path $PSScriptRoot 'common.ps1')
Assert-Admin
$cfg = Get-CiConfig
$f = Get-WindowsOptionalFeature -Online -FeatureName Microsoft-Hyper-V-All
if ($f.State -eq 'Enabled') {
    # 功能狀態會在重開機前就顯示 Enabled，要看管理服務是否存在。
    if (Get-Service vmms -ErrorAction SilentlyContinue) { 'Hyper-V 已可使用。' } else { 'Hyper-V 已登記啟用，但還需要重開機才能使用。' }
    return
}
if (-not (Test-Path (Join-Path $cfg.Root 'baseline.json'))) { throw '請先執行 00-baseline.ps1，重開機後才有東西可以比對。' }
$r = Enable-WindowsOptionalFeature -Online -FeatureName Microsoft-Hyper-V-All -All -NoRestart
if ($r.RestartNeeded) { '已設定完成。請存檔後自行重開機；重開後執行 00-baseline.ps1 -Compare。' } else { 'Hyper-V 已可使用。' }
