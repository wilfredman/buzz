param(
    [switch]$WhatIf
)

$caddy = "C:\Users\Wilfred\Downloads\caddy.exe"
$caddyFile = "C:\Users\Wilfred\Downloads\Caddyfile"

if (-not (Test-Path $caddy)) {
    throw "Caddy was not found at $caddy"
}
if (-not (Test-Path $caddyFile)) {
    throw "Caddyfile was not found at $caddyFile"
}

if ($WhatIf) {
    Write-Host "Would start Caddy with $caddyFile"
    exit 0
}

Start-Process -FilePath $caddy -ArgumentList @(
    "run",
    "--config",
    $caddyFile
) -WorkingDirectory "C:\Users\Wilfred\Downloads"

Write-Host "Started HTTPS reverse proxy at https://localhost:8443"
