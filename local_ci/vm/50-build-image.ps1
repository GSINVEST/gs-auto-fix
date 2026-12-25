# T1：在虛擬機內建立測試用映像。要先通過 40-verify.ps1。不需要管理員權限。
. (Join-Path $PSScriptRoot 'common.ps1')
$cfg = Get-CiConfig
$ssh = Get-CiSsh $cfg
$to = "ciadm@$($cfg.GuestIp)"
$src = Join-Path (Split-Path $PSScriptRoot) 'image'
Invoke-Native ssh.exe ($ssh + @($to, 'mkdir -p image')) | Out-Null
Invoke-Native scp.exe ($ssh + @((Join-Path $src 'Dockerfile'), (Join-Path $src 'build.sh'), "${to}:image/")) | Out-Null
& ssh.exe @ssh $to 'sudo bash image/build.sh'
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
& (Join-Path $PSScriptRoot '55-save-image.ps1')
