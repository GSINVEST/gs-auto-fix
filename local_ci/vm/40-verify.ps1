# T0-2 隔離檢查。加 -HostOnly 只檢查主機端規則與測試目標，不連進虛擬機。任何一項失敗就以非 0 結束。需要能讀取 keys 資料夾的帳號；不需要管理員權限。
param([switch]$HostOnly)
. (Join-Path $PSScriptRoot 'common.ps1')
$cfg = Get-CiConfig
$ssh = @('-o', 'StrictHostKeyChecking=accept-new') + (Get-CiSsh $cfg)   # 第一次連線時記下主機金鑰；同一個選項以先出現的為準
$to = "ciadm@$($cfg.GuestIp)"

if (-not $cfg.BlockedTargets.Count) { throw '請在 config.local.psd1 設定 BlockedTargets，否則無法證明內網有被擋下。' }
function Test-Port([string]$Address, [int]$Port, [int]$Ms) {
    $c = New-Object Net.Sockets.TcpClient
    try { $c.ConnectAsync($Address, $Port).Wait($Ms) } catch { $false } finally { $c.Dispose() }
}
# 目標必須從主機連得到，否則「虛擬機連不到」不能證明任何事。
function Assert-TargetsUp([string[]]$Targets) {
    foreach ($t in $Targets) {
        $h, $p = $t -split ':'
        if (-not (Test-Port $h $p 3000)) { throw '有一個測試目標從主機就連不到，這項檢查會失去意義。請確認 BlockedTargets 都是目前有回應的服務。' }
    }
}

# --- 主機端實際生效的規則：直接讀出來比對，不靠連線結果推測 ---
$alias = "vEthernet ($($cfg.SwitchName))"
$nic = @(Get-VMNetworkAdapter -VMName $cfg.VmName)
if ($nic.Count -ne 1 -or $nic[0].SwitchName -ne $cfg.SwitchName) { throw '虛擬機的網路卡數量或交換器不符。' }
$want = @('10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16', '100.64.0.0/10', '169.254.0.0/16', '::/0' | ForEach-Object { "Outbound Deny $_" }) + "Outbound Allow $($cfg.HostIp)"
$have = @(Get-VMNetworkAdapterAcl -VMName $cfg.VmName | ForEach-Object { "$($_.Direction) $($_.Action) $($_.RemoteAddress)" -replace '/32$', '' })
if (Compare-Object $want $have) { throw '虛擬交換器的封鎖規則和預期不同。' }
$rule = Get-NetFirewallRule -Name 'gs-ci-block-guest-to-host' -ErrorAction SilentlyContinue
if (-not $rule -or "$($rule.Enabled) $($rule.Action) $($rule.Direction) $($rule.Profile)" -ne 'True Block Inbound Any' -or
    ($rule | Get-NetFirewallInterfaceFilter).InterfaceAlias -ne $alias) { throw '禁止虛擬機連到主機的防火牆規則不存在、已停用或內容不符。' }
if (@(Get-NetFirewallProfile | Where-Object { "$($_.Enabled)" -ne 'True' }).Count) { throw 'Windows 防火牆有設定檔已關閉，上述規則不會生效。' }
'PASS 主機端規則與預期相同'

# 主機本身也要測，包含 WSL 與 Default Switch 那幾個介面的位址。
$listen = @(Get-NetTCPConnection -State Listen)
$targets = @($cfg.BlockedTargets)
foreach ($ip in Get-NetIPAddress -AddressFamily IPv4 | Where-Object { $_.InterfaceAlias -like 'vEthernet*' }) {
    $max = if ($ip.IPAddress -eq $cfg.HostIp) { 3 } else { 1 }
    $found = @($listen | Where-Object { $_.LocalAddress -in '0.0.0.0', '::', $ip.IPAddress } | ForEach-Object LocalPort | Sort-Object -Unique |
        Where-Object { Test-Port $ip.IPAddress $_ 500 } | Select-Object -First $max)
    if (-not $found.Count) { throw "$($ip.InterfaceAlias) 上找不到可用來測試的監聽埠，無法證明虛擬機連不到它。" }
    $targets += $found | ForEach-Object { "$($ip.IPAddress):$_" }
}
Assert-TargetsUp $targets
if ($HostOnly) { exit 0 }

# 等虛擬機開好（最多 5 分鐘），再等初始化結束（最多 20 分鐘）。
$until = (Get-Date).AddMinutes(5)
while ($true) {
    $c = New-Object Net.Sockets.TcpClient
    try { $up = $c.ConnectAsync($cfg.GuestIp, 22).Wait(3000) } catch { $up = $false } finally { $c.Dispose() }
    if ($up) { break }
    if ((Get-Date) -gt $until) { throw '虛擬機 5 分鐘內沒有開放 SSH。請用 Hyper-V 管理員查看它的畫面，這不代表隔離檢查失敗。' }
    Start-Sleep -Seconds 3
}
# 每次用新的短連線詢問：初始化途中會載入防火牆，載入前就建立的連線會中斷。
$until = (Get-Date).AddMinutes(20)
while ($true) {
    $last = ''
    try { $last = "$(Invoke-Native ssh.exe ($ssh + @($to, 's=$(cloud-init status); if sudo test -f /var/lib/gs-ci/bootstrap.done; then echo ready; else echo "$s"; fi')))" } catch { $last = $_.Exception.Message }
    if ($last -match '(?m)\bready\s*$') { break }
    if ($last -match 'status: (done|error|disabled)' -or (Get-Date) -gt $until) {
        throw "虛擬機初始化沒有完成，隔離檢查尚未執行。原因請看虛擬機內的 /var/log/cloud-init-output.log。$last"
    }
    Start-Sleep -Seconds 5
}
Invoke-Native scp.exe ($ssh + @((Join-Path $PSScriptRoot 'guest\verify.sh'), (Join-Path $cfg.Root 'dl\act.tar.gz'), "${to}:")) | Out-Null
$a = @('/home/ciadm/verify.sh', '--cpu', $cfg.Cpu, '--mem-gb', $cfg.MemoryGB, '--disk-gb', $cfg.DiskGB, '--image', $cfg.ProbeImage, '--act-sha256', $cfg.ActSha256)
$OutputEncoding = [Text.Encoding]::ASCII   # 預設編碼會在管線開頭加 BOM
$targets | & ssh.exe @ssh $to ('sudo bash ' + ($a -join ' '))
$code = $LASTEXITCODE
# 測試期間目標若停了，「連不到」就不算數。
Assert-TargetsUp $targets
exit $code
