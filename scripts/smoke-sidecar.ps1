[CmdletBinding()]
param(
    [string] $Executable,
    [switch] $KeepData
)

$ErrorActionPreference = 'Stop'
# Windows PowerShell 5.1 leaves $PSScriptRoot empty in param defaults; resolve the default here.
if (-not $PSBoundParameters.ContainsKey('Executable')) {
    $scriptRoot = $PSScriptRoot
    if (-not $scriptRoot) { $scriptRoot = Split-Path -Parent $MyInvocation.MyCommand.Path }
    $Executable = Join-Path $scriptRoot '..\dist-api\openmusic-api.exe'
}
$resolvedExe = (Resolve-Path -LiteralPath $Executable -ErrorAction Stop).ProviderPath
if (-not (Test-Path -LiteralPath $resolvedExe -PathType Leaf)) {
    throw "Sidecar executable not found: $Executable"
}

# The reservation is released before launch; any collision results in a failed smoke run.
$listener = [System.Net.Sockets.TcpListener]::new([System.Net.IPAddress]::Loopback, 0)
try {
    $listener.Start()
    $port = $listener.LocalEndpoint.Port
} finally {
    $listener.Stop()
}
$tempRoot = [System.IO.Path]::GetFullPath([System.IO.Path]::GetTempPath())
$dataDir = [System.IO.Path]::GetFullPath(
    (Join-Path $tempRoot ('openmusic-sidecar-smoke-' + [guid]::NewGuid().ToString('N')))
)
if (-not $dataDir.StartsWith($tempRoot, [StringComparison]::OrdinalIgnoreCase) -or
    -not ([System.IO.Path]::GetFileName($dataDir) -like 'openmusic-sidecar-smoke-*')) {
    throw 'Refusing to use an unexpected temporary data directory.'
}
[void] [System.IO.Directory]::CreateDirectory($dataDir)
$envNames = @('OPENMUSIC_DATA_DIR', 'OPENMUSIC_MUSIC_BACKEND', 'OPENMUSIC_WEB_DIST')
$previous = @{}
foreach ($name in $envNames) {
    $previous[$name] = [Environment]::GetEnvironmentVariable($name, 'Process')
}
$process = $null
$passed = $false
$base = "http://127.0.0.1:$port"
try {
    [Environment]::SetEnvironmentVariable('OPENMUSIC_DATA_DIR', $dataDir, 'Process')
    [Environment]::SetEnvironmentVariable('OPENMUSIC_MUSIC_BACKEND', 'mock', 'Process')
    [Environment]::SetEnvironmentVariable('OPENMUSIC_WEB_DIST', $null, 'Process')
    $process = Start-Process -FilePath $resolvedExe -ArgumentList @('--host', '127.0.0.1', '--port', "$port") `
        -WindowStyle Hidden -PassThru

    $ready = $false
    $deadline = [DateTime]::UtcNow.AddSeconds(45)
    while ([DateTime]::UtcNow -lt $deadline) {
        $process.Refresh()
        if ($process.HasExited) { throw "Sidecar exited before health check. Logs: $dataDir\logs" }
        try {
            $health = Invoke-RestMethod -Uri "$base/api/health" -TimeoutSec 2
            if ($health.status -eq 'ok' -and $health.backends.music -eq 'mock') {
                $ready = $true
                break
            }
        } catch {
            # First launch can take time while the one-file bundle unpacks.
        }
        Start-Sleep -Milliseconds 250
    }
    if (-not $ready) { throw "Timed out waiting for the sidecar. Logs: $dataDir\logs" }

    $root = Invoke-WebRequest -Uri "$base/" -UseBasicParsing -TimeoutSec 5
    if ($root.StatusCode -ne 200 -or $root.Content -notmatch '<html') {
        throw 'Root did not serve the built web application.'
    }
    $deepLink = Invoke-WebRequest -Uri "$base/songs/smoke-deep-link" -UseBasicParsing -TimeoutSec 5
    if ($deepLink.StatusCode -ne 200 -or $deepLink.Content -ne $root.Content) {
        throw 'SPA deep link did not serve the same application entry point.'
    }
    $models = Invoke-RestMethod -Uri "$base/api/models" -TimeoutSec 5
    if (-not $models.items -or $models.total -lt 1) { throw 'Model registry is missing or empty.' }
    if (-not (Test-Path -LiteralPath (Join-Path $dataDir 'logs\api.log') -PathType Leaf)) {
        throw 'The packaged API did not create logs/api.log.'
    }
    Write-Host "PASS: sidecar health, UI, registry, SPA deep link, and API log on loopback port $port"
    $passed = $true
} finally {
    foreach ($name in $envNames) {
        [Environment]::SetEnvironmentVariable($name, $previous[$name], 'Process')
    }
    if ($process) {
        $process.Refresh()
        if (-not $process.HasExited) {
            # PyInstaller one-file mode runs a parent and child; stop only this launched tree.
            $killer = Start-Process -FilePath 'taskkill.exe' -ArgumentList @('/PID', "$($process.Id)", '/T', '/F') `
                -WindowStyle Hidden -PassThru -Wait
            if ($killer.ExitCode -ne 0) { Write-Warning "Could not stop sidecar process tree $($process.Id)." }
            [void] $process.WaitForExit(5000)
        }
    }
    if ($passed -and -not $KeepData) {
        $resolvedDataDir = (Resolve-Path -LiteralPath $dataDir -ErrorAction Stop).ProviderPath
        if (-not $resolvedDataDir.StartsWith($tempRoot, [StringComparison]::OrdinalIgnoreCase) -or
            -not ([System.IO.Path]::GetFileName($resolvedDataDir) -like 'openmusic-sidecar-smoke-*')) {
            throw 'Refusing to remove an unexpected temporary directory.'
        }
        Remove-Item -LiteralPath $resolvedDataDir -Recurse -Force
    } else {
        Write-Host "Smoke data retained: $dataDir"
    }
}
