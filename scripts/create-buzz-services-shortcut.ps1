[CmdletBinding(SupportsShouldProcess = $true)]
param()

$ErrorActionPreference = 'Stop'
$key = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Run'
$name = 'Buzz Service Supervisor'
$command = (Get-ItemProperty -LiteralPath $key -ErrorAction Stop).$name
if (-not $command) {
    throw "No Buzz Service Supervisor startup entry was found. Configure the services first."
}
if ($command -notmatch '^(?:"(?<target>[^"]+)"|(?<target>\S+))(?:\s+(?<arguments>.*))?$') {
    throw "The Buzz Service Supervisor startup command could not be parsed."
}
if (-not (Test-Path -LiteralPath $Matches.target -PathType Leaf)) {
    throw "The Buzz Service Supervisor launcher was not found: $($Matches.target)"
}

$target = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
$launcher = Join-Path $PSScriptRoot 'start-buzz-registered-services.ps1'
$arguments = "-NoLogo -NoProfile -NonInteractive -WindowStyle Hidden -File `"$launcher`""
$programs = [Environment]::GetFolderPath('Programs')
if (-not $programs) {
    throw "The current user's Start menu folder could not be found."
}
$path = Join-Path $programs 'Start Buzz Transcript services.lnk'
$shell = New-Object -ComObject WScript.Shell
if (Test-Path -LiteralPath $path) {
    $existing = $shell.CreateShortcut($path)
    if ($existing.TargetPath -ne $target -or $existing.Arguments -ne $arguments) {
        throw "A different shortcut already exists at $path. It was not changed."
    }
    Write-Host "The Buzz services Start menu shortcut already exists."
    return
}
if ($PSCmdlet.ShouldProcess($path, 'Create Buzz services Start menu shortcut')) {
    $shortcut = $shell.CreateShortcut($path)
    $shortcut.TargetPath = $target
    $shortcut.Arguments = $arguments
    $shortcut.Description = 'Start the Buzz transcript services tray supervisor'
    $shortcut.Save()
    Write-Host "Created the Buzz services Start menu shortcut."
}
