# Restart ONLY the ShanSeeker collector (shanseeker.py), then verify it came back. Used after the bell to load new
# collector code (2026-12-02: half-day MOC window 429ab6b + Opportunity Scanner strike detail 1b7b41e before 08:45).
# Other ShanSeeker processes are left alone. On failure it sends a Telegram alarm through moc_telegram.send().
$dir = "C:\Users\Shan\Desktop\Claude Projects\ShanSeeker"
$py  = "C:\Users\Shan\AppData\Local\Programs\Python\Python313\python.exe"
$log = "$dir\data\logs\restart_collector.log"
function Log($m) { Add-Content -Path $log -Value ((Get-Date -Format "yyyy-MM-dd HH:mm:ss") + " " + $m) }
function Alarm($m) {
  $env:MOC_ALARM = $m
  & $py -c "import os,sys; sys.path.insert(0, r'$dir'); import moc_telegram as t; t.send(os.environ['MOC_ALARM'])"
}
# Never during a session: the task catches up after a missed run, so a late start must not land in market hours.
$now = Get-Date
if ($now.DayOfWeek -notin 'Saturday','Sunday' -and $now.TimeOfDay -ge [TimeSpan]'08:30' -and $now.TimeOfDay -lt [TimeSpan]'16:20') {
  Log "skipped: started at $($now.ToString('HH:mm')), inside 08:30-16:20 on a weekday"
  exit 0
}
$pat = '(^|[\\/" ])shanseeker\.py'
$old = @(Get-CimInstance Win32_Process -Filter "Name='python.exe'" | Where-Object { $_.CommandLine -and $_.CommandLine -match $pat })
Log ("stopping collector pid(s): " + (($old | ForEach-Object { $_.ProcessId }) -join ","))
$old | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
Start-Sleep -Seconds 5
& powershell.exe -NoProfile -ExecutionPolicy Bypass -File "$dir\start_hidden.ps1"
Start-Sleep -Seconds 60
$new = @(Get-CimInstance Win32_Process -Filter "Name='python.exe'" | Where-Object { $_.CommandLine -and $_.CommandLine -match $pat })
$age = ((Get-Date) - (Get-Item "$dir\data\logs\collector.log").LastWriteTime).TotalSeconds
if ($new.Count -eq 1 -and $age -lt 120) {
  Log ("ok: collector pid " + $new[0].ProcessId + ", collector.log written " + [int]$age + " s ago")
} else {
  Log ("PROBLEM: " + $new.Count + " collector(s), collector.log age " + [int]$age + " s")
  Alarm ("ShanSeeker collector restart problem: " + $new.Count + " collector process(es) running, log age " + [int]$age + " s. See data/logs/restart_collector.log")
}
