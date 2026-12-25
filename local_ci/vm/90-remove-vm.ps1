# 移除虛擬機與它的網路。需要管理員權限。預設保留下載檔與金鑰；不會關閉 Hyper-V。
param([switch]$Yes)
. (Join-Path $PSScriptRoot 'common.ps1')
Assert-Admin
$cfg = Get-CiConfig
if (-not $Yes) { "會刪除虛擬機 $($cfg.VmName) 與磁碟、交換器 $($cfg.SwitchName) 與 NAT。確定要做請加 -Yes。"; exit 2 }
$d = Join-Path $cfg.Root 'vm'
# 先確認都是這套腳本建的，再開始刪。只刪建立紀錄裡的識別碼，名稱相同但不在紀錄裡就中止。
Assert-OwnedDir $d
$own = Get-OwnedRecord $cfg.Root
$v = Get-VM -Name $cfg.VmName -ErrorAction SilentlyContinue
if ($v) { Assert-OwnedId "虛擬機 $($cfg.VmName)" $v.Id $own.vm }
$s = Get-VMSwitch -Name $cfg.SwitchName -ErrorAction SilentlyContinue
if ($s) { Assert-OwnedId "虛擬交換器 $($cfg.SwitchName)" $s.Id $own.switch }
if (Get-NetNat -Name $cfg.SwitchName -ErrorAction SilentlyContinue) { Assert-OwnedId "NAT $($cfg.SwitchName)" $cfg.SwitchName $own.nat }

if ($own.vm) {
    $v = Get-VM -Id $own.vm -ErrorAction SilentlyContinue
    if ($v) {
        $other = @($v | Get-VMHardDiskDrive | Where-Object { -not $_.Path.StartsWith("$d\", [StringComparison]::OrdinalIgnoreCase) })
        if ($other.Count) { throw "虛擬機用到 $d 以外的磁碟，不會刪除。請先卸下。" }
        if ($v.State -ne 'Off') { $v | Stop-VM -TurnOff -Force }
        $v | Remove-VM -Force
    }
}
if ($own.nat) { Get-NetNat -Name $own.nat -ErrorAction SilentlyContinue | Remove-NetNat -Confirm:$false }
Get-NetFirewallRule -Name 'gs-ci-block-guest-to-host' -ErrorAction SilentlyContinue | Remove-NetFirewallRule
if ($own.switch) { Get-VMSwitch -Id $own.switch -ErrorAction SilentlyContinue | Remove-VMSwitch -Force }
$rec = Join-Path $cfg.Root 'mac-pool.txt'
if (Test-Path $rec) {
    # 只有目前值仍是我們設定的才還原，避免蓋掉別人後來的調整。
    $old, $ours = ([IO.File]::ReadAllText($rec)).Trim() -split ' '
    if ((Get-VMHost).MacAddressMinimum -eq $ours) { Set-VMHost -MacAddressMinimum $old; Remove-Item $rec }
    else { "MAC 配發起點後來被改過，沒有還原。原值保留在 $rec。" }
}
if (Test-Path $d) { Remove-Item $d -Recurse -Force }
$k = Join-Path $cfg.Root 'keys\known_hosts'
if (Test-Path $k) { Remove-Item $k }
'已移除。'
