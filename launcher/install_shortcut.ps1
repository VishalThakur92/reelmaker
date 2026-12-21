# Make the "Reelmaker Studio" shortcut (icon launcher/reelmaker.ico) on the Desktop and in the
# Start menu. It runs launcher/studio_launcher.ps1, which always starts the latest Studio.
# Pin it to the taskbar: right-click the Start-menu entry (or the Desktop icon) > Pin to taskbar.
# Windows 11 has no supported way for a script to pin, so that one click is yours.
#
#   powershell -NoProfile -ExecutionPolicy Bypass -File launcher\install_shortcut.ps1
$Repo = Split-Path -Parent $PSScriptRoot
$Launcher = Join-Path $PSScriptRoot "studio_launcher.ps1"
$Icon = Join-Path $PSScriptRoot "reelmaker.ico"
$Ps = Join-Path $env:SystemRoot "System32\WindowsPowerShell\v1.0\powershell.exe"

$places = @(
    [Environment]::GetFolderPath("Desktop"),
    (Join-Path ([Environment]::GetFolderPath("Programs")) "")
)
$shell = New-Object -ComObject WScript.Shell
foreach ($dir in $places) {
    $path = Join-Path $dir "Reelmaker Studio.lnk"
    $lnk = $shell.CreateShortcut($path)
    $lnk.TargetPath = $Ps
    $lnk.Arguments = "-NoProfile -ExecutionPolicy Bypass -WindowStyle Minimized -File `"$Launcher`""
    $lnk.WorkingDirectory = $Repo
    $lnk.IconLocation = "$Icon,0"
    $lnk.Description = "Reelmaker Studio: always the latest version"
    $lnk.WindowStyle = 7
    $lnk.Save()
    Write-Host "made $path"
}
