$ErrorActionPreference = 'Stop'

$installers = @(Get-ChildItem -Path 'dist' -Filter 'Buzz*-windows.exe' -File)
if ($installers.Count -ne 1) {
    throw "Expected one Windows installer, found $($installers.Count)"
}

$installDir = Join-Path $env:RUNNER_TEMP 'buzz-installer-smoke'
$installLog = Join-Path $env:RUNNER_TEMP 'buzz-installer-smoke.log'
if (Test-Path -LiteralPath $installDir) {
    throw "Smoke test destination already exists: $installDir"
}

function Invoke-SmokeProcess {
    param(
        [string] $FilePath,
        [string[]] $Arguments,
        [int] $TimeoutSeconds
    )

    $process = Start-Process -FilePath $FilePath -ArgumentList $Arguments -PassThru
    if (-not $process.WaitForExit($TimeoutSeconds * 1000)) {
        $process.Kill()
        $process.WaitForExit()
        throw "$FilePath timed out after $TimeoutSeconds seconds"
    }
    if ($process.ExitCode -ne 0) {
        throw "$FilePath exited with code $($process.ExitCode)"
    }
}

try {
    Invoke-SmokeProcess -FilePath $installers[0].FullName -Arguments @(
        '/VERYSILENT', '/SUPPRESSMSGBOXES', '/NORESTART', '/SP-', '/CURRENTUSER',
        "/DIR=`"$installDir`"", "/LOG=`"$installLog`""
    ) -TimeoutSeconds 900

    foreach ($file in @('Buzz.exe', 'caddy.exe', 'Caddy-LICENSE.txt')) {
        if (-not (Test-Path -LiteralPath (Join-Path $installDir $file) -PathType Leaf)) {
            throw "Installed application is missing $file"
        }
    }

    Invoke-SmokeProcess -FilePath (Join-Path $installDir 'caddy.exe') `
        -Arguments @('version') -TimeoutSeconds 60
    # Qt otherwise displays --help in a modal message box for a windowed executable.
    $env:QT_COMMAND_LINE_PARSER_NO_GUI_MESSAGE_BOXES = '1'
    Invoke-SmokeProcess -FilePath (Join-Path $installDir 'Buzz.exe') `
        -Arguments @('--help') -TimeoutSeconds 180
}
catch {
    if (Test-Path -LiteralPath $installLog -PathType Leaf) {
        Get-Content -LiteralPath $installLog
    }
    throw
}
