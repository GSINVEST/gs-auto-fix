# 用全新的系統磁碟重建虛擬機，保留佇列、token、結果與 log。不需要管理員權限（要在 Hyper-V Administrators 群組）。
# 換磁碟前失敗：恢復原狀。換磁碟後失敗：換回舊磁碟並維持暫停。不重試，也不放寬檢查。
# -Scheduled：給排程用；自動觸發服務沒有啟用時直接略過。
param([switch]$Scheduled, [int]$WaitMinutes = 120)
. (Join-Path $PSScriptRoot 'common.ps1')
$cfg = Get-CiConfig
$vm = $cfg.VmName
$ssh = Get-CiSsh $cfg
$to = "ciadm@$($cfg.GuestIp)"
$dir = Join-Path $cfg.Root 'vm'
$hosts = Join-Path $cfg.Root 'keys\known_hosts'
$stamp = Get-Date -Format yyyyMMddHHmmss
$disk = Join-Path $dir "os-$stamp.vhdx"
$iso = Join-Path $dir "seed-$stamp.iso"
$box = Join-Path $cfg.Root "rebuild-$stamp"
$pending = Join-Path $dir 'rebuild.pending'   # 換磁碟期間才存在；腳本被強制結束時，下次靠它換回舊磁碟
$OutputEncoding = [Text.Encoding]::ASCII
try { [Console]::OutputEncoding = New-Object Text.UTF8Encoding($false) } catch { }

$logDir = Join-Path $cfg.Root 'logs'
New-Item -ItemType Directory -Force $logDir | Out-Null
$logFile = Join-Path $logDir "rebuild-$stamp.log"
function Say([string]$Text) {
    $l = "$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') $Text"
    $l
    [IO.File]::AppendAllText($logFile, "$l`r`n", (New-Object Text.UTF8Encoding($false)))
}
function Invoke-Guest([string]$Command) { Invoke-Native ssh.exe ($ssh + @($to, $Command)) }
function Send-Guest([string[]]$Files, [string]$Dest) { Invoke-Native scp.exe ($ssh + $Files + "${to}:$Dest") | Out-Null }
function Invoke-Script([string]$Path, [string[]]$Arguments = @()) {
    $exe = (Get-Process -Id $PID).Path
    Invoke-Native $exe (@('-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', $Path) + $Arguments)
}
function Wait-Guest([int]$Minutes) {
    $until = (Get-Date).AddMinutes($Minutes)
    while ($true) {
        try { Invoke-Guest 'true' | Out-Null; return } catch { if ((Get-Date) -gt $until) { throw } }
        Start-Sleep -Seconds 3
    }
}

# 換系統磁碟與種子（vhdx 或 iso）。重做一次結果相同。
function Set-VmDisk([string]$System, [string]$Seed) {
    Get-VMHardDiskDrive -VMName $vm | Where-Object { $_.ControllerNumber -ne 0 -or $_.ControllerLocation -ne 0 } | Remove-VMHardDiskDrive
    Get-VMDvdDrive -VMName $vm | Remove-VMDvdDrive
    Get-VMHardDiskDrive -VMName $vm | Set-VMHardDiskDrive -Path $System
    # 光碟機用另一個位置：同一個位置先後放光碟機和硬碟，Hyper-V 指令會因為暫存的舊物件而出錯。
    if ($Seed -like '*.iso') { Add-VMDvdDrive -VMName $vm -ControllerNumber 0 -ControllerLocation 2 -Path $Seed }
    else { Add-VMHardDiskDrive -VMName $vm -ControllerType SCSI -ControllerNumber 0 -ControllerLocation 1 -Path $Seed }
    Set-VMFirmware -VMName $vm -FirstBootDevice (Get-VMHardDiskDrive -VMName $vm -ControllerNumber 0 -ControllerLocation 0)
}
function Restore-OldDisk {
    $p = [IO.File]::ReadAllLines($pending)
    if ($p.Count -ne 4 -or @($p | Where-Object { (Split-Path $_) -ne $dir }).Count -or -not (Test-Path $p[0]) -or -not (Test-Path $p[1])) { throw "無法辨識 $pending 的內容。" }
    if ((Get-VM -Name $vm).State -ne 'Off') { Stop-VM -Name $vm -TurnOff -Force }
    Set-VmDisk $p[0] $p[1]
    if (Test-Path "$hosts.prev") { Copy-Item "$hosts.prev" $hosts -Force }
    Start-VM -Name $vm
    Wait-Guest 5
    Invoke-Guest "sudo rm -rf /home/ciadm/rebuild" | Out-Null
    foreach ($f in $p[2], $p[3]) { if (Test-Path $f) { Remove-Item $f } }
    Remove-Item $pending
    Say '已換回舊磁碟，並維持暫停。確認原因後，在虛擬機執行 local-ci resume。'
}

# 同時只能有一個重建。檔案由系統在程式結束時釋放。
$lock = [IO.File]::Open((Join-Path $cfg.Root 'rebuild.lock'), 'OpenOrCreate', 'ReadWrite', 'None')
$m = '/home/ciadm/migrate.sh'
$held = $frozen = $false
$code = 0
$was = @{}
try {
    # --- 條件：全部符合才開始改動 ---
    Get-ChildItem $cfg.Root -Directory | Where-Object { $_.Name -match '^rebuild-\d{14}$' } | Remove-Item -Recurse -Force   # 上次被強制結束留下的匯出檔
    Assert-OwnedDir $dir
    $v = Get-VM -Name $vm
    Assert-OwnedId "虛擬機 $vm" $v.Id (Get-OwnedRecord $cfg.Root).vm
    if (Test-Path $pending) { throw '上一次重建中途被強制結束，先換回舊磁碟，這次不重建。' }
    if ($v.State -ne 'Running') { throw '虛擬機沒有在執行。' }
    Send-Guest @((Join-Path $PSScriptRoot 'guest\migrate.sh')) ''
    foreach ($l in Invoke-Guest "sudo bash $m state") { $k, $x = $l -split '=', 2; $was[$k] = $x }
    if ($was.hold -notin 'true', 'false') { throw '讀不到虛擬機的狀態。請先用 60-install-dispatcher.ps1 安裝目前的版本。' }
    if ($Scheduled -and $was.enabled -ne 'enabled') { Say '自動觸發服務沒有啟用，略過這次重建。'; return }

    $base = Join-Path $cfg.Root 'dl\base.vhdx'
    if ((Get-FileHash $base -Algorithm SHA256).Hash -ne [IO.File]::ReadAllText("$base.sha256").Trim()) { throw '系統映像和轉檔時的雜湊不同，不使用。' }
    $tar = Join-Path $cfg.Root 'image\runner.tar'
    if (-not (Test-Path "$($cfg.Root)\image\runner.txt")) { throw '主機上沒有測試映像，請先執行 55-save-image.ps1。' }
    $id, $sum = [IO.File]::ReadAllText("$($cfg.Root)\image\runner.txt").Trim() -split ' '
    if ((Get-FileHash $tar -Algorithm SHA256).Hash -ne $sum) { throw '測試映像檔的雜湊不同，不使用。' }
    if ("$(Invoke-Guest 'jq -r .image_id /srv/gs-ci/image.json')".Trim() -ne $id) { throw '虛擬機正在用的測試映像和主機存的不同，請先執行 55-save-image.ps1。' }
    if ((Get-PSDrive ($cfg.Root.Substring(0, 1))).Free -lt 60GB) { throw '主機磁碟剩餘不到 60 GB。' }
    Get-GuestSettings $cfg | & ssh.exe @ssh $to "tr -d '\r' | sudo bash $m same-config"
    if ($LASTEXITCODE -ne 0) { throw '虛擬機內的 config.toml 和 config.local.psd1 不同，重建會遺失差異，請先改成一致。' }
    Invoke-Script (Join-Path $PSScriptRoot '40-verify.ps1') @('-HostOnly') | Out-Null
    Say '條件符合。'

    # --- 新磁碟與種子 ---
    Convert-VHD -Path $base -DestinationPath $disk -VHDType Dynamic
    Resize-VHD -Path $disk -SizeBytes ($cfg.DiskGB * 1GB)
    New-Item -ItemType Directory $box | Out-Null
    New-Item -ItemType Directory "$box\seed" | Out-Null
    Write-SeedFiles $cfg "$box\seed"
    New-SeedIso "$box\seed" $iso

    # --- 停下來並匯出 ---
    $held = $true
    Invoke-Guest 'local-ci hold' | Out-Null
    Say '已暫停，等執行中的工作結束。'
    $until = (Get-Date).AddMinutes($WaitMinutes)
    Start-Sleep -Seconds 5   # 暫停前剛接下的工作要一點時間才看得到
    while ("$(Invoke-Guest "sudo bash $m busy")".Trim() -ne 'no') {
        if ((Get-Date) -gt $until) { throw "等了 $WaitMinutes 分鐘還有工作在執行。" }
        Start-Sleep -Seconds 15
    }
    $frozen = $true
    Invoke-Guest "sudo bash $m freeze" | Out-Null
    $before = "$(Invoke-Guest "sudo bash $m export")".Trim()
    Invoke-Native scp.exe ($ssh + @("${to}:rebuild/ctl.tar", "${to}:rebuild/run.tar", "${to}:rebuild/token", $box)) | Out-Null
    Invoke-Guest "sudo bash $m clean" | Out-Null
    Say "已匯出：$before"

    # --- 換磁碟 ---
    $oldDisk = (Get-VMHardDiskDrive -VMName $vm -ControllerType SCSI -ControllerNumber 0 -ControllerLocation 0).Path
    $seeds = @(Get-VMHardDiskDrive -VMName $vm | Where-Object { $_.Path -ne $oldDisk } | ForEach-Object Path) + @(Get-VMDvdDrive -VMName $vm | ForEach-Object Path)
    if ($seeds.Count -ne 1 -or -not $seeds[0] -or @($oldDisk, $seeds[0] | Where-Object { (Split-Path $_) -ne $dir }).Count) { throw '虛擬機的磁碟配置和預期不同。' }
    $oldSeedPath = $seeds[0]
    Copy-Item $hosts "$hosts.prev" -Force
    Write-Utf8Lf $pending "$oldDisk`n$oldSeedPath`n$disk`n$iso`n"
    Stop-VM -Name $vm -Force
    Set-VmDisk $disk $iso
    Remove-Item $hosts   # 新系統有新的主機金鑰；40-verify.ps1 會記下它
    Start-VM -Name $vm
    Say '已換上新磁碟，等初始化並執行隔離檢查。'
    $r = Invoke-Script (Join-Path $PSScriptRoot '40-verify.ps1')   # 有任何一項失敗就會丟出錯誤
    Say "隔離檢查通過（$(@($r | Where-Object { $_ -like 'PASS*' }).Count) 項）。"

    # --- 映像、程式、資料 ---
    $img = Join-Path (Split-Path $PSScriptRoot) 'image'
    Invoke-Guest 'mkdir -p image' | Out-Null
    Send-Guest @((Join-Path $img 'Dockerfile'), (Join-Path $img 'build.sh'), $tar) 'image/'
    Invoke-Guest "sudo bash image/build.sh --load image/runner.tar $id && rm -f image/runner.tar" | Out-Null
    Say '測試映像已載入，和重建前相同。'
    Invoke-Script (Join-Path $PSScriptRoot '60-install-dispatcher.ps1') | Out-Null
    Send-Guest @((Join-Path $PSScriptRoot 'guest\migrate.sh')) ''
    Invoke-Guest 'mkdir -m 700 rebuild' | Out-Null
    Send-Guest @("$box\ctl.tar", "$box\run.tar", "$box\token") 'rebuild/'
    $after = "$(Invoke-Guest "sudo bash $m import")".Trim()
    Invoke-Guest "sudo bash $m clean" | Out-Null
    if ($after -ne $before) { throw "匯入後的資料和匯出時不同：$after" }
    Say '資料已匯入，數量相同。'

    if ($cfg.AfterRebuild) {
        # 監控台不影響測試結果，失敗只提醒。
        try { Invoke-Script $cfg.AfterRebuild | Out-Null; Say '重建後的附加腳本完成。' }
        catch { $code = 3; Say "附加腳本失敗，請另外處理：$($_.Exception.Message)" }
    }
    if ($was.enabled -eq 'enabled') { Invoke-Guest 'sudo systemctl enable gsci-dispatcher' | Out-Null }
    # 到這裡新磁碟就算數；之後佇列會往前走，不能再換回舊的。
    Remove-Item $pending
    if ($was.enabled -eq 'enabled') { Invoke-Guest 'sudo systemctl start gsci-dispatcher' | Out-Null }
    Invoke-Guest 'local-ci release' | Out-Null
    $held = $frozen = $false

    # 只留剛換下來的這一份舊磁碟。
    try { Get-ChildItem $dir -File | Where-Object { $_.Name -match '^(os|seed)(-\d{14})?\.(vhdx|iso)$' -and $_.FullName -notin $disk, $iso, $oldDisk, $oldSeedPath } | Remove-Item }
    catch { Say "更早的舊磁碟沒有刪掉：$($_.Exception.Message)" }
    Say '重建完成。'
} catch {
    $code = 1
    Say "失敗：$($_.Exception.Message)"
    try {
        if (Test-Path $pending) { Restore-OldDisk }
        elseif ($held -and (Get-VMHardDiskDrive -VMName $vm -ControllerNumber 0 -ControllerLocation 0).Path -eq $disk) {
            Say '新磁碟已經可用，但服務沒有啟動。請在虛擬機檢查 gsci-dispatcher，再執行 local-ci release。'
        } else {
            if ($held) {
                Invoke-Guest "sudo bash $m clean" | Out-Null
                if ($frozen) { Invoke-Guest "sudo bash $m thaw" | Out-Null }
                Invoke-Guest 'local-ci release' | Out-Null
            }
            foreach ($f in $disk, $iso) { if (Test-Path $f) { Remove-Item $f } }
            Say '沒有換磁碟，已恢復原狀。'
        }
    } catch { $code = 2; Say "還原沒有完成，請人工處理：$($_.Exception.Message)" }
} finally {
    if (Test-Path $box) { Remove-Item $box -Recurse -Force }
    # 還沒換回舊磁碟時要留著，下次執行才連得進去。
    if ((Test-Path "$hosts.prev") -and (Test-Path $hosts) -and -not (Test-Path $pending)) { Remove-Item "$hosts.prev" }
    $lock.Dispose()
}
exit $code
