# Start ShanSeeker's five processes hidden, only those not already running (safe to run twice).
# Used by the logon task ShanSeeker_Start_OnLogon (added 2026-12-02 after an 08:25 reboot left everything down).
# When unsure it SKIPS: a missing process shows on /health, a duplicate collector double-hits the Bullflow key.
$dir = "C:\Users\Shan\Desktop\Claude Projects\ShanSeeker"
$py  = "C:\Users\Shan\AppData\Local\Programs\Python\Python313\python.exe"
$L   = "$dir\data\logs"
$tag = (Get-Date -Format "MMdd") + "s" + (Get-Date -Format "HHmm")
$running = @(Get-CimInstance Win32_Process -Filter "Name='python.exe' or Name='pythonw.exe'" | ForEach-Object { $_.CommandLine } | Where-Object { $_ })
# name, script, regex that finds it however it was launched (absolute path, or "python shanseeker.py" from the folder)
$jobs = @(
  @("collector", "shanseeker.py",    '(^|[\\/" ])shanseeker\.py'),
  @("flow",      "flow_stream.py",   '(^|[\\/" ])flow_stream\.py'),
  @("web",       "web\app.py",       'web[\\/]app\.py'),
  @("push",      "public_push.py",   '(^|[\\/" ])public_push\.py'),
  @("mirror",    "public_mirror.py", '(^|[\\/" ])public_mirror\.py')
)
foreach ($j in $jobs) {
  $pattern = $j[2]
  if (-not $pattern) { continue }
  if (@($running | Where-Object { $_ -match $pattern }).Count -gt 0) { continue }
  if ($j[0] -eq "web" -and (Get-NetTCPConnection -LocalPort 5001 -State Listen -ErrorAction SilentlyContinue)) { continue }
  $script = "$dir\" + $j[1]
  Start-Process -FilePath $py -ArgumentList ('"' + $script + '"') -WorkingDirectory $dir -WindowStyle Hidden `
    -RedirectStandardOutput "$L\$($j[0])_$tag.out" -RedirectStandardError "$L\$($j[0])_$tag.err"
  Start-Sleep -Seconds 2
}
