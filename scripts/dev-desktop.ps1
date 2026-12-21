# Start Vite + API + Electron together for desktop development.
# Both OPENMUSIC_WEB_URL and OPENMUSIC_API_URL must be the same Vite loopback
# origin (single-origin). Vite's /api proxy (apps/web/vite.config.ts) forwards
# to the local FastAPI upstream; Electron loads the Vite origin (HMR included).
# Owns all three processes and tears them down on exit / Ctrl+C.
# Coordinates with T103 apps/desktop via OPENMUSIC_WEB_URL / OPENMUSIC_API_URL.
# Does not modify or replace `pnpm dev` (scripts/dev.mjs remains unchanged).
$ErrorActionPreference = 'Stop'

$RepoRoot = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..')).Path
$DesktopDir = Join-Path $RepoRoot 'apps\desktop'
$DesktopPkg = Join-Path $DesktopDir 'package.json'
$DesktopMain = Join-Path $DesktopDir 'main.cjs'

if (-not (Test-Path -LiteralPath $DesktopPkg)) {
    Write-Error @"
Missing apps/desktop/package.json (supplied by T103).
Cannot start desktop dev until the Electron shell is available.
"@
    exit 1
}

if (-not (Test-Path -LiteralPath $DesktopMain)) {
    Write-Error "Missing apps/desktop/main.cjs (supplied by T103)."
    exit 1
}

# Electron-facing defaults: one Vite loopback origin for WEB and API.
# Must match apps/desktop/main.cjs resolveDevelopmentUrls same-origin rule.
# Upstream FastAPI (Vite /api proxy target in apps/web/vite.config.ts) is separate.
if ([string]::IsNullOrWhiteSpace($env:OPENMUSIC_WEB_URL)) {
    $env:OPENMUSIC_WEB_URL = 'http://127.0.0.1:5173'
}
if ([string]::IsNullOrWhiteSpace($env:OPENMUSIC_API_URL)) {
    $env:OPENMUSIC_API_URL = 'http://127.0.0.1:5173'
}

# Must stay aligned with apps/web/vite.config.ts server.proxy['/api'].target.
$ApiUpstreamHost = '127.0.0.1'
$ApiUpstreamPort = 8000

# PIDs owned by this script only (never kill unrelated processes).
$script:OwnedPids = [System.Collections.Generic.List[int]]::new()

function Assert-LoopbackUri {
    param(
        [Parameter(Mandatory = $true)][string]$Url,
        [Parameter(Mandatory = $true)][string]$Label
    )

    $uri = $null
    try {
        $uri = [Uri]$Url
    }
    catch {
        throw "$Label is not a valid URL: $Url"
    }

    if (-not $uri.IsAbsoluteUri) {
        throw "$Label must be an absolute URL; got '$Url'"
    }
    if ($uri.Scheme -notin @('http', 'https')) {
        throw "$Label must use http or https; got '$($uri.Scheme)'"
    }

    $hostName = $uri.DnsSafeHost
    $allowed = @('127.0.0.1', 'localhost', '::1')
    if ($hostName -notin $allowed) {
        throw "$Label must be loopback-only (127.0.0.1, localhost, or ::1); got '$hostName'"
    }

    return $uri
}

function Get-HttpOrigin {
    param([Parameter(Mandatory = $true)][Uri]$Uri)
    # Authority includes host and effective port (matches browser/Electron origin form).
    return $Uri.GetLeftPart([System.UriPartial]::Authority)
}

function Test-TcpListening {
    param(
        [Parameter(Mandatory = $true)][string]$HostName,
        [Parameter(Mandatory = $true)][int]$Port
    )

    $client = $null
    try {
        $client = New-Object System.Net.Sockets.TcpClient
        $client.Connect($HostName, $Port)
        return $true
    }
    catch {
        return $false
    }
    finally {
        if ($null -ne $client) {
            $client.Dispose()
        }
    }
}

function Assert-PortFree {
    param(
        [Parameter(Mandatory = $true)][string]$HostName,
        [Parameter(Mandatory = $true)][int]$Port,
        [Parameter(Mandatory = $true)][string]$Label
    )

    if (Test-TcpListening -HostName $HostName -Port $Port) {
        throw "$Label port ${HostName}:${Port} is already in use. Refusing to start or attach to an unrelated server."
    }
}

function Resolve-UvPath {
    $cmd = Get-Command -Name 'uv' -ErrorAction SilentlyContinue
    if ($null -eq $cmd) {
        throw "Required command not found on PATH: uv"
    }
    return $cmd.Source
}

function Resolve-PnpmCmdPath {
    # Prefer pnpm.cmd for cmd.exe launches; never hand pnpm.ps1 to cmd.exe.
    $direct = Get-Command -Name 'pnpm.cmd' -ErrorAction SilentlyContinue
    if ($null -ne $direct -and $direct.Source) {
        return $direct.Source
    }

    $all = @(Get-Command -Name 'pnpm' -All -ErrorAction SilentlyContinue)
    foreach ($entry in $all) {
        if ($entry.Source -and ($entry.Source -match '\.cmd$')) {
            return $entry.Source
        }
    }
    foreach ($entry in $all) {
        if ($entry.Source -and ($entry.Source -match '\.ps1$')) {
            $sibling = [System.IO.Path]::ChangeExtension($entry.Source, '.cmd')
            if (Test-Path -LiteralPath $sibling) {
                return $sibling
            }
        }
    }

    throw "pnpm.cmd not found on PATH (required for cmd.exe launch; pnpm.ps1 is not used)."
}

function Start-OwnedProcess {
    param(
        [Parameter(Mandatory = $true)][string]$FilePath,
        [Parameter(Mandatory = $true)][string[]]$ArgumentList,
        [Parameter(Mandatory = $true)][string]$WorkingDirectory,
        [Parameter(Mandatory = $true)][string]$Label
    )

    Write-Host "Starting $Label..."
    $argString = ($ArgumentList | ForEach-Object {
            if ($_ -match '[\s"]') { '"' + ($_ -replace '"', '\"') + '"' } else { $_ }
        }) -join ' '

    $proc = Start-Process -FilePath 'cmd.exe' `
        -ArgumentList @('/d', '/c', "`"$FilePath`" $argString") `
        -WorkingDirectory $WorkingDirectory `
        -PassThru `
        -WindowStyle Hidden

    if ($null -eq $proc) {
        throw "Failed to start $Label"
    }
    $script:OwnedPids.Add([int]$proc.Id) | Out-Null
    return $proc
}

function Stop-OwnedProcesses {
    # Kill only PIDs we started (and their child trees via /T on those roots).
    # taskkill stderr ("process not found") must not terminate cleanup under Stop.
    foreach ($ownedPid in @($script:OwnedPids)) {
        if ($ownedPid -le 0) { continue }
        try {
            cmd.exe /d /c "taskkill.exe /PID $ownedPid /T /F >nul 2>&1" | Out-Null
        }
        catch {
            # Process may already have exited.
        }
    }
    $script:OwnedPids.Clear()
}

function Wait-OwnedTcpPort {
    param(
        [Parameter(Mandatory = $true)][string]$HostName,
        [Parameter(Mandatory = $true)][int]$Port,
        [Parameter(Mandatory = $true)][string]$Label,
        [int]$TimeoutSec = 90
    )

    $deadline = (Get-Date).AddSeconds($TimeoutSec)
    while ((Get-Date) -lt $deadline) {
        if (Test-TcpListening -HostName $HostName -Port $Port) {
            Write-Host "$Label ready on ${HostName}:${Port}"
            return
        }
        Start-Sleep -Milliseconds 300
    }
    throw "Timed out waiting for $Label at ${HostName}:${Port}"
}

$WebUri = Assert-LoopbackUri -Url $env:OPENMUSIC_WEB_URL -Label 'OPENMUSIC_WEB_URL'
$ApiUri = Assert-LoopbackUri -Url $env:OPENMUSIC_API_URL -Label 'OPENMUSIC_API_URL'
$WebOrigin = Get-HttpOrigin -Uri $WebUri
$ApiOrigin = Get-HttpOrigin -Uri $ApiUri
if ($WebOrigin -ne $ApiOrigin) {
    throw @"
OPENMUSIC_WEB_URL and OPENMUSIC_API_URL must share one Vite loopback origin (same-origin).
Vite proxies /api to FastAPI at ${ApiUpstreamHost}:${ApiUpstreamPort}; do not point WEB at Vite and API at FastAPI directly.
Got web='$WebOrigin' api='$ApiOrigin'.
"@
}

$ViteHost = $WebUri.DnsSafeHost
# Uri.Port is the effective port (explicit or scheme default).
$VitePort = $WebUri.Port

if (($ViteHost -eq $ApiUpstreamHost -or ($ViteHost -in @('localhost', '::1') -and $ApiUpstreamHost -eq '127.0.0.1')) `
        -and ($VitePort -eq $ApiUpstreamPort)) {
    throw @"
OPENMUSIC_WEB_URL / OPENMUSIC_API_URL ($WebOrigin) collide with the Vite /api upstream ${ApiUpstreamHost}:${ApiUpstreamPort}.
Point both desktop URLs at the Vite origin (default http://127.0.0.1:5173), not the FastAPI listen address.
"@
}

try {
    Set-Location -LiteralPath $RepoRoot

    # Refuse occupied ports up front so we never attach to an unrelated server.
    Assert-PortFree -HostName $ApiUpstreamHost -Port $ApiUpstreamPort -Label 'API upstream (Vite /api proxy target)'
    Assert-PortFree -HostName $ViteHost -Port $VitePort -Label 'Vite'

    $uv = Resolve-UvPath
    $pnpm = Resolve-PnpmCmdPath

    $apiProc = Start-OwnedProcess -FilePath $uv -ArgumentList @(
        'run', 'uvicorn', 'openmusic.main:app',
        '--host', $ApiUpstreamHost, '--port', "$ApiUpstreamPort"
    ) -WorkingDirectory $RepoRoot -Label 'API (uvicorn)'

    $webProc = Start-OwnedProcess -FilePath $pnpm -ArgumentList @(
        '--filter', 'web', 'dev', '--host', $ViteHost, '--port', "$VitePort"
    ) -WorkingDirectory $RepoRoot -Label 'Vite (web)'

    Wait-OwnedTcpPort -HostName $ApiUpstreamHost -Port $ApiUpstreamPort -Label 'API'
    Wait-OwnedTcpPort -HostName $ViteHost -Port $VitePort -Label 'Vite'

    Write-Host "Desktop dev: same-origin Vite UI+API=$WebOrigin (proxies /api -> http://${ApiUpstreamHost}:${ApiUpstreamPort})"
    Write-Host "Launching Electron (T103). Ctrl+C stops API + Vite + Electron."

    # Electron inherits OPENMUSIC_* from this process for the T103 shell.
    $electronProc = Start-OwnedProcess -FilePath $pnpm -ArgumentList @(
        'exec', 'electron', '.'
    ) -WorkingDirectory $DesktopDir -Label 'Electron'

    Wait-Process -Id $electronProc.Id
    $code = 0
    if (-not $electronProc.HasExited) {
        $electronProc.Refresh()
    }
    if ($null -ne $electronProc.ExitCode) {
        $code = [int]$electronProc.ExitCode
    }

    if (-not $apiProc.HasExited) { $apiProc.Refresh() }
    if (-not $webProc.HasExited) { $webProc.Refresh() }
    if ($apiProc.HasExited -and $apiProc.ExitCode -ne 0 -and $code -eq 0) {
        $code = [int]$apiProc.ExitCode
    }
    if ($webProc.HasExited -and $webProc.ExitCode -ne 0 -and $code -eq 0) {
        $code = [int]$webProc.ExitCode
    }

    exit $code
}
finally {
    Write-Host "Stopping owned desktop-dev processes..."
    Stop-OwnedProcesses
}
