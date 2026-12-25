# 共用函式。由其他腳本以 . 載入。
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

function Get-CiConfig {
    $c = Import-PowerShellDataFile (Join-Path $PSScriptRoot 'config.psd1')
    $local = Join-Path $PSScriptRoot 'config.local.psd1'
    if (Test-Path $local) {
        $o = Import-PowerShellDataFile $local
        foreach ($k in $o.Keys) {
            if (-not $c.ContainsKey($k)) { throw "config.local.psd1 有不認得的鍵：$k" }
            $c[$k] = $o[$k]
        }
    }
    $c
}

function Assert-Admin {
    $p = [Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()
    if (-not $p.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
        throw '請用「以系統管理員身分執行」的 PowerShell 執行這支腳本。'
    }
}

function Invoke-Native {
    # 執行外部程式；回傳輸出，非 0 結束碼就中止。
    param([Parameter(Mandatory)][string]$File, [string[]]$Arguments = @())
    $old = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'   # Windows PowerShell 5.1 會把 stderr 當成錯誤
    try { $out = & $File @Arguments 2>&1 | ForEach-Object { "$_" } } finally { $ErrorActionPreference = $old }
    if ($LASTEXITCODE -ne 0) { throw "$File 失敗（$LASTEXITCODE）：$($out | Select-Object -Last 5 | Out-String)" }
    $out
}

function Get-VerifiedFile {
    param([string]$Url, [string]$Path, [string]$Sha256)
    if ((Test-Path $Path) -and (Get-FileHash $Path -Algorithm SHA256).Hash -eq $Sha256) { return }
    $tmp = "$Path.part"
    Invoke-Native curl.exe @('-fsSL', '--retry', '3', '-o', $tmp, $Url) | Out-Null
    $h = (Get-FileHash $tmp -Algorithm SHA256).Hash
    if ($h -ne $Sha256) { Remove-Item $tmp; throw "雜湊不符，已刪除下載檔：$Url" }
    Move-Item $tmp $Path -Force
}

function ConvertTo-UInt32Ip([string]$Ip) {
    $b = ([Net.IPAddress]$Ip).GetAddressBytes(); [Array]::Reverse($b); [BitConverter]::ToUInt32($b, 0)
}

function Test-PrefixOverlap([string]$A, [string]$B) {
    $x = $A -split '/'; $y = $B -split '/'
    $n = [Math]::Min([int]$x[1], [int]$y[1])
    if ($n -eq 0) { return $true }
    $shift = 32 - $n
    ([uint64](ConvertTo-UInt32Ip $x[0]) -shr $shift) -eq ([uint64](ConvertTo-UInt32Ip $y[0]) -shr $shift)
}

# 30 建立資料夾時會留下標記；沒有標記的資料夾不是這套腳本建的，一律不刪。
$OwnedMarker = '.created-by-gs-local-ci'
function Assert-OwnedDir([string]$Path) {
    if ((Test-Path -LiteralPath $Path) -and -not (Test-Path -LiteralPath (Join-Path $Path $OwnedMarker))) {
        throw "資料夾 $Path 不是這套腳本建立的，不會刪除。請檢查 config.local.psd1 的 Root。"
    }
}

# 自動配發 MAC 的起點若已被佔用（Windows 內建的 Default Switch 會用第一個），建立交換器會失敗。
# 回傳應改用的起點；沒有衝突時回傳 $null。
function Get-FreeMacMinimum([string]$Min, [string]$Max, [string[]]$Used) {
    $lo = [Convert]::ToInt64($Min, 16); $hi = [Convert]::ToInt64($Max, 16)
    $hit = @($Used | Where-Object { $_ } | ForEach-Object { [Convert]::ToInt64(($_ -replace '[-:]', ''), 16) } | Where-Object { $_ -ge $lo -and $_ -le $hi } | Sort-Object)
    if (-not $hit.Count) { return $null }
    if ($hit[-1] -ge $hi) { throw 'Hyper-V 的 MAC 配發範圍已用到最後一個，請先檢查。' }
    '{0:X12}' -f ($hit[-1] + 1)
}

# 建立時記下虛擬機、交換器與 NAT 的識別；移除時只認這份紀錄，不靠名稱。
function Get-OwnedRecord([string]$Root) {
    $r = @{ vm = ''; switch = ''; nat = '' }
    $p = Join-Path $Root 'vm\owned.txt'
    if (Test-Path -LiteralPath $p) {
        foreach ($l in [IO.File]::ReadAllLines($p)) { $k, $v = $l -split '=', 2; if ($r.ContainsKey($k)) { $r[$k] = $v } }
    }
    $r
}
function Add-OwnedRecord([string]$Root, [string]$Kind, [string]$Value) {
    [IO.File]::AppendAllText((Join-Path $Root 'vm\owned.txt'), "$Kind=$Value`n")
}
function Assert-OwnedId([string]$What, [string]$Actual, [string]$Recorded) {
    if (-not $Recorded -or $Actual -ne $Recorded) {
        throw "$What 不在這套腳本的建立紀錄裡，不會動它。請在 config.local.psd1 換一個名稱。"
    }
}

# 只留目前使用者、系統與管理員；磁碟映像若能被其他帳號修改，虛擬機從一開始就不可信。
function Set-PrivateAcl([string]$Path) {
    $me = [Security.Principal.WindowsIdentity]::GetCurrent().User.Value
    Invoke-Native icacls.exe @($Path, '/inheritance:r', '/grant:r', "*${me}:(OI)(CI)F", '*S-1-5-18:(OI)(CI)F', '*S-1-5-32-544:(OI)(CI)F') | Out-Null
}

function Write-Utf8Lf([string]$Path, [string]$Text) {
    [IO.File]::WriteAllText($Path, ($Text -replace "`r`n", "`n"), (New-Object Text.UTF8Encoding($false)))
}

# 連線中斷時對方不一定會通知（例如虛擬機的防火牆擋掉），所以每 15 秒確認一次，2 分鐘沒有回應就結束。
function Get-CiSsh($Cfg) {
    @('-o', 'ServerAliveInterval=15', '-o', 'ServerAliveCountMax=8', '-i', (Join-Path $Cfg.Root 'keys\ciadm'), '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=10', '-o', 'StrictHostKeyChecking=yes',
      '-o', "UserKnownHostsFile=$(Join-Path $Cfg.Root 'keys\known_hosts')")
}

# 虛擬機內 /etc/gs-ci/config.toml 的內容。JSON 的字串與陣列同時也是合法的 TOML。
function Get-GuestSettings($Cfg) {
    "repo = $(ConvertTo-Json ([string]$Cfg.Repo) -Compress)"
    "blocked_targets = $(ConvertTo-Json ([string[]]$Cfg.BlockedTargets) -Compress)"
}

# cloud-init 的三個種子檔。
function Write-SeedFiles($Cfg, [string]$Dir) {
    $g = Join-Path $PSScriptRoot 'guest'
    $pub = [IO.File]::ReadAllText((Join-Path $Cfg.Root 'keys\ciadm.pub')).Trim()
    Write-Utf8Lf (Join-Path $Dir 'user-data') ([IO.File]::ReadAllText((Join-Path $g 'user-data')).Replace('@@SSH_PUBKEY@@', $pub))
    Write-Utf8Lf (Join-Path $Dir 'network-config') ([IO.File]::ReadAllText((Join-Path $g 'network-config')).Replace('@@GUEST_IP@@', "$($Cfg.GuestIp)/24").Replace('@@HOST_IP@@', $Cfg.HostIp).Replace('@@DNS@@', ($Cfg.Dns -join ', ')))
    Write-Utf8Lf (Join-Path $Dir 'meta-data') "instance-id: gs-ci-$(Get-Date -Format yyyyMMddHHmmss)`nlocal-hostname: gs-ci`n"
}

# 把資料夾做成光碟映像。光碟在虛擬機內是唯讀的，而且建立時不需要管理員權限。
function New-SeedIso([string]$Dir, [string]$Path) {
    if (-not ('GsCi.Iso' -as [type])) {
        Add-Type -TypeDefinition @'
using System; using System.IO; using System.Runtime.InteropServices.ComTypes;
namespace GsCi { public static class Iso {
  public static void Save(object stream, string path) {
    var s = (IStream)stream; var buf = new byte[1 << 16];
    IntPtr n = System.Runtime.InteropServices.Marshal.AllocHGlobal(4);
    try { using (var f = File.Create(path)) while (true) {
      s.Read(buf, buf.Length, n); int k = System.Runtime.InteropServices.Marshal.ReadInt32(n);
      if (k == 0) break; f.Write(buf, 0, k); } }
    finally { System.Runtime.InteropServices.Marshal.FreeHGlobal(n); }
  } } }
'@
    }
    $i = New-Object -ComObject IMAPI2FS.MsftFileSystemImage
    $i.FileSystemsToCreate = 3   # ISO9660 與 Joliet；後者才能保留檔名
    $i.VolumeName = 'CIDATA'
    $i.Root.AddTree($Dir, $false)
    [GsCi.Iso]::Save($i.CreateResultImage().ImageStream, $Path)
}
