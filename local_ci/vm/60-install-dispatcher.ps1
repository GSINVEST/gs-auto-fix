# T4：把自動觸發服務裝進虛擬機。可重複執行；不啟用服務，不覆蓋既有的設定與 token。不需要管理員權限。
. (Join-Path $PSScriptRoot 'common.ps1')
$cfg = Get-CiConfig
if ($cfg.Repo -notmatch '^[\w.-]+/[\w.-]+$') { throw '請在 config.local.psd1 設定 Repo（組織/repo）。' }
if (-not $cfg.BlockedTargets.Count) { throw '請在 config.local.psd1 設定 BlockedTargets，否則啟動探測無法證明內網有被擋下。' }
$ssh = Get-CiSsh $cfg
$to = "ciadm@$($cfg.GuestIp)"
$src = Split-Path $PSScriptRoot
Invoke-Native ssh.exe ($ssh + @($to, 'sudo rm -rf gsci-install && mkdir -m 700 -p gsci-install/gsci')) | Out-Null
$py = @(Get-ChildItem (Join-Path $src 'gsci') -Filter *.py | ForEach-Object FullName)
Invoke-Native scp.exe ($ssh + $py + "${to}:gsci-install/gsci/") | Out-Null
$guest = @('install-dispatcher.sh', 'gsci-exec', 'gsci-dispatcher.service', 'gsci.sudoers', 'local-ci' | ForEach-Object { Join-Path $PSScriptRoot "guest\$_" })
Invoke-Native scp.exe ($ssh + $guest + "${to}:gsci-install/") | Out-Null
# 設定走標準輸入，內網位址不進程序清單。
$OutputEncoding = [Text.Encoding]::ASCII
Get-GuestSettings $cfg | & ssh.exe @ssh $to 'sudo bash gsci-install/install-dispatcher.sh'
exit $LASTEXITCODE
