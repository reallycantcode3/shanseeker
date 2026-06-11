# Creates desktop shortcuts for ShanSeeker
$Desktop = [Environment]::GetFolderPath('Desktop')
$Root = 'C:\Users\Shan\Desktop\Claude Projects\ShanSeeker'
$Shell = New-Object -ComObject WScript.Shell

# Shortcut 1: Full launch (shanseeker + flow + web UI)
$S1 = $Shell.CreateShortcut("$Desktop\ShanSeeker.lnk")
$S1.TargetPath = "$Root\launch.bat"
$S1.WorkingDirectory = $Root
$S1.Description = 'Launch ShanSeeker (GEX + Flow analysis)'
$S1.IconLocation = 'C:\Windows\System32\imageres.dll,109'
$S1.Save()
Write-Output "Created: $Desktop\ShanSeeker.lnk"

# Shortcut 2: Just open the UI (assumes server is running, or starts just the UI)
$S2 = $Shell.CreateShortcut("$Desktop\Open ShanSeeker UI.lnk")
$S2.TargetPath = "$Root\open_ui.bat"
$S2.WorkingDirectory = $Root
$S2.Description = 'Open ShanSeeker dashboard'
$S2.IconLocation = 'C:\Windows\System32\imageres.dll,137'
$S2.Save()
Write-Output "Created: $Desktop\Open ShanSeeker UI.lnk"
