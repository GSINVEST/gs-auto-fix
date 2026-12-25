# 把虛擬機內目前的測試映像存到主機，重建虛擬機時載入同一份。50-build-image.ps1 會自動執行；不需要管理員權限。
. (Join-Path $PSScriptRoot 'common.ps1')
$cfg = Get-CiConfig
$ssh = Get-CiSsh $cfg
$to = "ciadm@$($cfg.GuestIp)"
$dir = Join-Path $cfg.Root 'image'
New-Item -ItemType Directory -Force $dir | Out-Null
$tmp = Join-Path $dir 'runner.tar.new'
$id = "$(Invoke-Native ssh.exe ($ssh + @($to, 'jq -r .image_id /srv/gs-ci/image.json')))".Trim()
if ($id -notmatch '^sha256:[0-9a-f]{64}$') { throw '虛擬機內沒有可用的映像紀錄，請先執行 50-build-image.ps1。' }
try {
    $save = 'set -e; umask 077; u=$(id -u ci-run); cd /; d="sudo -u ci-run env XDG_RUNTIME_DIR=/run/user/$u DOCKER_HOST=unix:///run/user/$u/docker.sock docker"; ' +
            "test `"`$(`$d image inspect -f '{{.Id}}' gs-ci-runner:latest)`" = $id; `$d save gs-ci-runner:latest > ~/runner.tar; sha256sum ~/runner.tar | cut -d' ' -f1"
    # 指令含引號，走標準輸入，避免 Windows 改寫參數
    $OutputEncoding = [Text.Encoding]::ASCII
    $sum = "$($save | & ssh.exe @ssh $to "tr -d '\r' | bash")".Trim()
    if ($LASTEXITCODE -ne 0 -or $sum -notmatch '^[0-9a-f]{64}$') { throw '匯出映像失敗。' }
    Invoke-Native scp.exe ($ssh + @("${to}:runner.tar", $tmp)) | Out-Null
    if ((Get-FileHash $tmp -Algorithm SHA256).Hash -ne $sum) { throw '傳回來的映像檔雜湊不同。' }
    Move-Item $tmp (Join-Path $dir 'runner.tar') -Force
    Write-Utf8Lf (Join-Path $dir 'runner.txt') "$id $sum`n"
    '映像已存到主機。'
} finally {
    if (Test-Path $tmp) { Remove-Item $tmp }
    Invoke-Native ssh.exe ($ssh + @($to, 'rm -f runner.tar')) | Out-Null
}
