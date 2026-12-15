param(
    [switch]$WhatIf
)

$uv = "$env:USERPROFILE\.local\bin\uv.exe"
$projectDirectory = "C:\cygwin64\home\Wilfred\Projects\buzz"
$credentials = "C:\Users\Wilfred\Documents\credentials.json"
$gmailToken = "C:\Users\Wilfred\Documents\gmail-token.json"
$pubsubCredentials = "C:\Users\Wilfred\Documents\pubsub-service-account.json"
$outputDirectory = "C:\Users\Wilfred\Downloads"
$projectId = "plucky-mile-517222-g5"
$caddy = "C:\Users\Wilfred\Downloads\caddy.exe"
$caddyFile = "C:\Users\Wilfred\Downloads\Caddyfile"

$listenerArguments = @(
    "run",
    "--no-sync",
    "python",
    "-m",
    "buzz",
    "gmail-listen",
    "--credentials",
    $credentials,
    "--token",
    $gmailToken,
    "--project-id",
    $projectId,
    "--topic",
    "buzz-gmail",
    "--subscription",
    "buzz-gmail-transcripts",
    "--pubsub-credentials",
    $pubsubCredentials,
    "--output-directory",
    $outputDirectory,
    "--model-size",
    "small"
)

$webArguments = @(
    "run",
    "--no-sync",
    "python",
    "-m",
    "buzz",
    "web",
    "--directory",
    $outputDirectory,
    "--source-directory",
    $outputDirectory,
    "--port",
    "8000"
)

if (-not (Test-Path $uv)) {
    throw "uv.exe was not found at $uv"
}
if (-not (Test-Path $caddy)) {
    throw "Caddy was not found at $caddy"
}
if (-not (Test-Path $caddyFile)) {
    throw "Caddyfile was not found at $caddyFile"
}
if (-not (Test-Path $projectDirectory)) {
    throw "Buzz project directory was not found at $projectDirectory"
}

if ($WhatIf) {
    Write-Host "Would start Gmail listener:"
    Write-Host "$uv $($listenerArguments -join ' ')"
    Write-Host "Would start transcript server:"
    Write-Host "$uv $($webArguments -join ' ')"
    Write-Host "Would start HTTPS proxy:"
    Write-Host "$caddy run --config $caddyFile"
    exit 0
}

if (-not $env:BUZZ_WEB_USERNAME) {
    $env:BUZZ_WEB_USERNAME = Read-Host "Web username"
}
if (-not $env:BUZZ_WEB_PASSWORD) {
    $securePassword = Read-Host "Web password" -AsSecureString
    $passwordPointer = [Runtime.InteropServices.Marshal]::SecureStringToBSTR(
        $securePassword
    )
    try {
        $env:BUZZ_WEB_PASSWORD = [Runtime.InteropServices.Marshal]::PtrToStringBSTR(
            $passwordPointer
        )
    }
    finally {
        [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($passwordPointer)
    }
}

Push-Location $projectDirectory
try {
    $storePasswordScript = "import os; from buzz.store.keyring_store import set_secret; set_secret('buzz.web.password', os.environ['BUZZ_WEB_PASSWORD'])"
    & $uv run --no-sync python -c $storePasswordScript
    Remove-Item Env:BUZZ_WEB_PASSWORD -ErrorAction SilentlyContinue

    Start-Process -FilePath $uv -ArgumentList $listenerArguments -WorkingDirectory $projectDirectory
    Start-Process -FilePath $uv -ArgumentList $webArguments -WorkingDirectory $projectDirectory
    Start-Process -FilePath $caddy -ArgumentList @(
        "run",
        "--config",
        $caddyFile
    ) -WorkingDirectory "C:\Users\Wilfred\Downloads"
}
finally {
    Pop-Location
}

Write-Host "Started the Gmail listener, Waitress server, and HTTPS proxy."
