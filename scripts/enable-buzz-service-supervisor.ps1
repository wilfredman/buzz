[CmdletBinding(SupportsShouldProcess = $true)]
param(
    [Parameter(Mandatory = $true)]
    [string]$ConfigPath
)

$ErrorActionPreference = 'Stop'
$config = (Resolve-Path -LiteralPath $ConfigPath).Path
$project = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..')).Path
$uv = Join-Path $env:USERPROFILE '.local\bin\uv.exe'
if (-not (Test-Path -LiteralPath $uv -PathType Leaf)) {
    $uvCommand = Get-Command uv.exe -ErrorAction Stop
    $uv = $uvCommand.Source
}

function Quote-PowerShell([string]$Value) {
    return "'" + $Value.Replace("'", "''") + "'"
}

$command = @"
`$ErrorActionPreference = 'Stop'
try {
    & $(Quote-PowerShell $uv) run --no-sync --directory $(Quote-PowerShell $project) pythonw -m buzz services --config $(Quote-PowerShell $config)
    if (`$LASTEXITCODE -ne 0) { throw "Buzz service supervisor exited with code `$LASTEXITCODE." }
} catch {
    Add-Type -AssemblyName PresentationFramework
    [System.Windows.MessageBox]::Show("Buzz service supervisor could not start. Check the Buzz log files. `$_", "Buzz services") | Out-Null
}
"@
$encoded = [Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes($command))
$powershell = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
$startupCommand = "`"$powershell`" -NoLogo -NoProfile -NonInteractive -WindowStyle Hidden -EncodedCommand $encoded"
$key = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Run'
$name = 'Buzz Service Supervisor'
$existing = (Get-ItemProperty -LiteralPath $key -ErrorAction Stop).$name
if ($existing -and $existing -ne $startupCommand) {
    throw "A different startup entry named '$name' already exists. It was not changed."
}
if ($PSCmdlet.ShouldProcess("current user's startup entry", "Enable Buzz service supervisor")) {
    New-ItemProperty -LiteralPath $key -Name $name -Value $startupCommand -PropertyType String -Force | Out-Null
    Write-Host "Enabled Buzz service supervisor at Windows sign-in."
    & (Join-Path $PSScriptRoot 'create-buzz-services-shortcut.ps1')
}
