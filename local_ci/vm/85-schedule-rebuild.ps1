# 每週日 05:00 重建虛擬機。-Remove 取消。以目前使用者執行，要登入中才會跑；不需要管理員權限。
param([switch]$Remove)
. (Join-Path $PSScriptRoot 'common.ps1')
$name = 'gs-ci-rebuild'
if ($Remove) { Unregister-ScheduledTask -TaskName $name -Confirm:$false; '已取消。'; return }
$ps = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
$a = New-ScheduledTaskAction -Execute $ps -Argument "-NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$(Join-Path $PSScriptRoot '80-rebuild.ps1')`" -Scheduled"
$t = New-ScheduledTaskTrigger -Weekly -DaysOfWeek Sunday -At '05:00'
$s = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Hours 4)
Register-ScheduledTask -TaskName $name -Action $a -Trigger $t -Settings $s -Description '重建本地 CI 的虛擬機；服務沒有啟用時會略過' -Force | Out-Null
"已排定，下一次：$((Get-ScheduledTaskInfo -TaskName $name).NextRunTime)"
