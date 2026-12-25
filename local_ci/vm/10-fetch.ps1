# 下載並驗證映像與 act，轉成 VHDX。不需要管理員權限，也不需要 Hyper-V。
. (Join-Path $PSScriptRoot 'common.ps1')
$cfg = Get-CiConfig
$dl = Join-Path $cfg.Root 'dl'
New-Item -ItemType Directory -Force $dl | Out-Null
Set-PrivateAcl $cfg.Root

Get-VerifiedFile $cfg.ActUrl (Join-Path $dl 'act.tar.gz') $cfg.ActSha256
$img = Join-Path $dl 'cloud.img'
Get-VerifiedFile $cfg.ImageUrl $img $cfg.ImageSha256

$vhdx = Join-Path $dl 'base.vhdx'
if (Test-Path $vhdx) { "已有 $vhdx，略過轉檔。"; return }
$wslDir = (Invoke-Native wsl.exe @('-d', $cfg.ConvertDistro, '--exec', 'wslpath', '-a', ($dl -replace '\\', '/')) | Select-Object -Last 1).Trim()
$sh = 'apt-get update -qq && apt-get install -y -qq --no-install-recommends qemu-utils >/dev/null && ' +
      'qemu-img convert -O vhdx -o subformat=dynamic /w/cloud.img /w/base.tmp.vhdx && qemu-img compare /w/cloud.img /w/base.tmp.vhdx'
Invoke-Native wsl.exe @('-d', $cfg.ConvertDistro, '--exec', 'docker', 'run', '--rm', '-e', 'DEBIAN_FRONTEND=noninteractive',
    '-v', "${wslDir}:/w", $cfg.ProbeImage, 'sh', '-c', $sh)
# Hyper-V 不接受 NTFS 的稀疏檔，先清掉這個屬性。
Invoke-Native fsutil.exe @('sparse', 'setflag', (Join-Path $dl 'base.tmp.vhdx'), '0') | Out-Null
Move-Item (Join-Path $dl 'base.tmp.vhdx') $vhdx
Write-Utf8Lf "$vhdx.sha256" (Get-FileHash $vhdx -Algorithm SHA256).Hash
"完成：$vhdx"
