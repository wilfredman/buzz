$ErrorActionPreference = 'Stop'
try {
    $key = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Run'
    $command = (Get-ItemProperty -LiteralPath $key -ErrorAction Stop).'Buzz Service Supervisor'
    if (-not $command) {
        throw "No Buzz Service Supervisor startup entry was found. Configure the services first."
    }
    if ($command -notmatch '^(?:"(?<target>[^"]+)"|(?<target>\S+))(?:\s+(?<arguments>.*))?$') {
        throw "The Buzz Service Supervisor startup command could not be parsed."
    }
    $target = $Matches.target
    $arguments = $Matches.arguments
    if (-not (Test-Path -LiteralPath $target -PathType Leaf)) {
        throw "The Buzz Service Supervisor launcher was not found: $target"
    }
    Start-Process -FilePath $target -ArgumentList $arguments -ErrorAction Stop
}
catch {
    Add-Type -AssemblyName PresentationFramework
    [System.Windows.MessageBox]::Show("Buzz services could not start. $_", "Buzz services") | Out-Null
    exit 1
}
