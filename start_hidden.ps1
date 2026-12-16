# Start ShanSeeker's five processes hidden, only those not already running (safe to run twice).
# Used by the logon task ShanSeeker_Start_OnLogon (added 2026-12-02 after an 08:25 reboot left everything down).
# When unsure it SKIPS: a missing process shows on /health, a duplicate collector double-hits the Bullflow key.
# 2026-12-15: after a Fast Startup boot the task was killed (0xC000013A) before starting anything, most likely
# a hung WMI process query. Now: WMI query has a timeout + retries, port check uses netstat (no WMI),
# every step is logged to data\logs\start_hidden.log.
$dir = "C:\Users\Shan\Desktop\Claude Projects\ShanSeeker"
$py  = "C:\Users\Shan\AppData\Local\Programs\Python\Python313\python.exe"
$L   = "$dir\data\logs"
$log = "$L\start_hidden.log"
$tag = (Get-Date -Format "MMdd") + "s" + (Get-Date -Format "HHmm")
function Write-Step($m) { Add-Content -Path $log -Value ((Get-Date -Format "yyyy-MM-dd HH:mm:ss") + " " + $m) }
Write-Step "start (pid $PID)"

# Command lines of running python processes. Retry: right after boot/resume WMI can hang or fail.
$running = $null
for ($i = 1; $i -le 6 -and $null -eq $running; $i++) {
  try {
    $running = @(Get-CimInstance Win32_Process -Filter "Name='python.exe' or Name='pythonw.exe'" `
                   -OperationTimeoutSec 20 -ErrorAction Stop | ForEach-Object { $_.CommandLine } | Where-Object { $_ })
    Write-Step "process query ok (try $i): $($running.Count) python processes"
  } catch {
    Write-Step "process query failed (try $i): $($_.Exception.Message)"
    $running = $null
    Start-Sleep -Seconds 15
  }
}
if ($null -eq $running) { Write-Step "process query never worked; starting nothing (duplicate risk)"; exit 1 }

$port5001 = [bool](netstat -ano -p TCP | Select-String -Pattern ':5001\s+\S+\s+LISTENING')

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
  if (@($running | Where-Object { $_ -match $pattern }).Count -gt 0) { Write-Step "$($j[0]) already running"; continue }
  if ($j[0] -eq "web" -and $port5001) { Write-Step "web: port 5001 already listening"; continue }
  $script = "$dir\" + $j[1]
  try {
    Start-Process -FilePath $py -ArgumentList ('"' + $script + '"') -WorkingDirectory $dir -WindowStyle Hidden `
      -RedirectStandardOutput "$L\$($j[0])_$tag.out" -RedirectStandardError "$L\$($j[0])_$tag.err" -ErrorAction Stop
    Write-Step "$($j[0]) started"
  } catch {
    Write-Step "$($j[0]) start FAILED: $($_.Exception.Message)"
  }
  Start-Sleep -Seconds 2
}
Write-Step "done"
