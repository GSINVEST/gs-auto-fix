# 建立虛擬機、專用 NAT 網路與封鎖規則。需要管理員權限。
# 任何一步失敗就中止；不會重試，也不會動到其他虛擬機、WSL 或既有網路。
. (Join-Path $PSScriptRoot 'common.ps1')
Assert-Admin
$cfg = Get-CiConfig
$vm = $cfg.VmName
$undo = '這通常是上次沒有建完留下的。確認不需要後，先執行 90-remove-vm.ps1 -Yes 再重建。'
$base = Join-Path $cfg.Root 'dl\base.vhdx'

# --- 事前檢查：全部通過才開始改動 ---
if (-not (Get-Command Get-VM -ErrorAction SilentlyContinue)) { throw 'Hyper-V 尚未啟用或還沒重開機。' }
$own = Get-OwnedRecord $cfg.Root
$old = Get-VM -Name $vm -ErrorAction SilentlyContinue
if ($old) { Assert-OwnedId "虛擬機 $vm" $old.Id $own.vm; throw "虛擬機 $vm 已存在。$undo" }
if (-not (Test-Path $base) -or -not (Test-Path "$base.sha256")) { throw '找不到映像或它的雜湊，請刪除 dl\base.vhdx 後重新執行 10-fetch.ps1。' }
$old = Get-VMSwitch -Name $cfg.SwitchName -ErrorAction SilentlyContinue
if ($old) { Assert-OwnedId "虛擬交換器 $($cfg.SwitchName)" $old.Id $own.switch; throw "虛擬交換器 $($cfg.SwitchName) 已存在。$undo" }
Assert-OwnedDir (Join-Path $cfg.Root 'vm')
if (Test-Path (Join-Path $cfg.Root 'vm')) { throw "資料夾 $(Join-Path $cfg.Root 'vm') 已存在。$undo" }
if (@(Get-NetNat -ErrorAction SilentlyContinue).Count) { throw '主機已有其他 NAT 設定，Windows 只保證支援一個。請先確認用途。' }
$hit = @(Get-NetRoute -AddressFamily IPv4 | Where-Object { $_.DestinationPrefix -ne '0.0.0.0/0' -and (Test-PrefixOverlap $_.DestinationPrefix $cfg.NatPrefix) })
if ($hit.Count) { throw "網段 $($cfg.NatPrefix) 和現有路由重疊，請在 config.local.psd1 改用別的網段。" }
$free = (Get-CimInstance Win32_OperatingSystem).FreePhysicalMemory / 1MB
if ($free -lt $cfg.MemoryGB + $cfg.HostReserveMemoryGB) { throw ('可用記憶體只有 {0:N0} GB，不足以開 {1} GB 的虛擬機。' -f $free, $cfg.MemoryGB) }

Set-PrivateAcl $cfg.Root
if ((Get-FileHash $base -Algorithm SHA256).Hash -ne [IO.File]::ReadAllText("$base.sha256").Trim()) { throw '映像和轉檔時的雜湊不同，不使用。請重新執行 10-fetch.ps1。' }

# --- 管理用金鑰：只有目前使用者讀得到 ---
$keyDir = Join-Path $cfg.Root 'keys'
$key = Join-Path $keyDir 'ciadm'
New-Item -ItemType Directory -Force $keyDir | Out-Null
$me = [Security.Principal.WindowsIdentity]::GetCurrent().User.Value
Invoke-Native icacls.exe @($keyDir, '/inheritance:r', '/grant:r', "*${me}:(OI)(CI)F", '*S-1-5-18:(OI)(CI)F') | Out-Null
if (-not (Test-Path $key)) {
    # 經由 cmd 傳空密碼，避免 PowerShell 5.1 與 7 對空字串參數的處理不同
    Invoke-Native cmd.exe @('/d', '/c', "ssh-keygen -q -t ed25519 -N `"`" -C gs-ci-admin -f $key") | Out-Null
}

# --- 磁碟 ---
$disk = Join-Path $cfg.Root 'vm\os.vhdx'
New-Item -ItemType Directory -Force (Split-Path $disk) | Out-Null
Write-Utf8Lf (Join-Path (Split-Path $disk) $OwnedMarker) "$vm`n"
Convert-VHD -Path $base -DestinationPath $disk -VHDType Dynamic
Resize-VHD -Path $disk -SizeBytes ($cfg.DiskGB * 1GB)

# --- cloud-init 種子磁碟（FAT，標籤 CIDATA）---
$seed = Join-Path $cfg.Root 'vm\seed.vhdx'
New-VHD -Path $seed -SizeBytes 64MB -Dynamic | Out-Null
$m = Mount-VHD -Path $seed -Passthru
try {
    $m | Initialize-Disk -PartitionStyle MBR
    $part = New-Partition -DiskNumber $m.Number -UseMaximumSize -AssignDriveLetter
    $part | Format-Volume -FileSystem FAT -NewFileSystemLabel 'CIDATA' -Confirm:$false | Out-Null
    $drv = "$($part.DriveLetter):\"
    Write-SeedFiles $cfg $drv
} finally { Dismount-VHD -Path $seed }

# --- 網路：內部交換器加 NAT ---
$h = Get-VMHost
$mac = Get-FreeMacMinimum $h.MacAddressMinimum $h.MacAddressMaximum @(Get-NetAdapter -IncludeHidden | ForEach-Object MacAddress)
if ($mac) {
    # 只移動之後配發的起點，不改既有網路卡；90-remove-vm.ps1 會還原。
    $rec = Join-Path $cfg.Root 'mac-pool.txt'
    # 重跑時保留最早的原值，只更新我們設定的值。
    $orig = if (Test-Path $rec) { ([IO.File]::ReadAllText($rec).Trim() -split ' ')[0] } else { $h.MacAddressMinimum }
    Write-Utf8Lf $rec "$orig $mac"
    Set-VMHost -MacAddressMinimum $mac
    "MAC 配發起點已有網路卡使用，改從 $mac 開始。"
}
$sw = New-VMSwitch -Name $cfg.SwitchName -SwitchType Internal
Add-OwnedRecord $cfg.Root 'switch' $sw.Id
$alias = "vEthernet ($($cfg.SwitchName))"
New-NetIPAddress -InterfaceAlias $alias -IPAddress $cfg.HostIp -PrefixLength 24 | Out-Null
New-NetNat -Name $cfg.SwitchName -InternalIPInterfaceAddressPrefix $cfg.NatPrefix | Out-Null
Add-OwnedRecord $cfg.Root 'nat' $cfg.SwitchName
# 虛擬機不得主動連到主機；主機連虛擬機的回應封包不受影響。
New-NetFirewallRule -Name 'gs-ci-block-guest-to-host' -DisplayName 'gs-ci：禁止虛擬機連到主機' -Direction Inbound -InterfaceAlias $alias -Action Block | Out-Null

# --- 虛擬機 ---
$new = New-VM -Name $vm -Generation 2 -MemoryStartupBytes ($cfg.MemoryGB * 1GB) -VHDPath $disk -SwitchName $cfg.SwitchName -Path (Join-Path $cfg.Root 'vm')
Add-OwnedRecord $cfg.Root 'vm' $new.Id
Set-VMMemory -VMName $vm -DynamicMemoryEnabled $false
Set-VMProcessor -VMName $vm -Count $cfg.Cpu -RelativeWeight 50
Set-VMFirmware -VMName $vm -EnableSecureBoot On -SecureBootTemplate MicrosoftUEFICertificateAuthority -FirstBootDevice (Get-VMHardDiskDrive -VMName $vm)
Add-VMHardDiskDrive -VMName $vm -Path $seed
Set-VM -Name $vm -AutomaticCheckpointsEnabled $false -CheckpointType Disabled -AutomaticStartAction Start -AutomaticStartDelay 60 -AutomaticStopAction ShutDown

# 交換器層的封鎖，由主機執行，虛擬機內改不掉。較長的前綴優先，所以只剩管理連線的回應能到主機。
foreach ($p in '10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16', '100.64.0.0/10', '169.254.0.0/16', '::/0') {
    Add-VMNetworkAdapterAcl -VMName $vm -RemoteIPAddress $p -Direction Outbound -Action Deny
}
Add-VMNetworkAdapterAcl -VMName $vm -RemoteIPAddress "$($cfg.HostIp)/32" -Direction Outbound -Action Allow

Start-VM -Name $vm
"虛擬機已啟動。初始化需要幾分鐘，完成後執行 40-verify.ps1。"
