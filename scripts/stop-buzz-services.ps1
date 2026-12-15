param(
    [switch]$WhatIf
)

$processes = Get-CimInstance Win32_Process |
    Where-Object {
        $_.CommandLine -like "*gmail-listen*" -or
        $_.CommandLine -like "*buzz web*" -or
        $_.CommandLine -like "*caddy.exe*run*"
    } |
    Sort-Object ProcessId

if ($processes.Count -eq 0) {
    Write-Host "No Buzz listener or transcript server processes were found."
    exit 0
}

foreach ($process in $processes) {
    $processId = $process.ProcessId
    $commandLine = $process.CommandLine

    if ($WhatIf) {
        Write-Host "Would stop PID $processId`: $commandLine"
        continue
    }

    Write-Host "Stopping PID $processId..."
    Stop-Process -Id $processId -Force
}

$listener = Get-NetTCPConnection -LocalPort 8000 -State Listen -ErrorAction SilentlyContinue
if ($listener) {
    Write-Warning "Port 8000 is still in use."
}
else {
    Write-Host "Port 8000 is no longer listening."
}

$httpsListener = Get-NetTCPConnection -LocalPort 8443 -State Listen -ErrorAction SilentlyContinue
if ($httpsListener) {
    Write-Warning "Port 8443 is still in use."
}
else {
    Write-Host "Port 8443 is no longer listening."
}
