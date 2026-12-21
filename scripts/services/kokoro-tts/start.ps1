#Requires -Version 5.1
param(
    [string]$ServicesRoot = $env:OPENMUSIC_SERVICES_ROOT
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

$here = $PSScriptRoot
. (Join-Path (Join-Path (Join-Path $here '..') 'common') 'ServicePaths.ps1')

$prevServicesRoot = $env:OPENMUSIC_SERVICES_ROOT
$prevPort = $env:KOKORO_TTS_PORT

if ($PSBoundParameters.ContainsKey('ServicesRoot') -and $ServicesRoot) {
    $env:OPENMUSIC_SERVICES_ROOT = $ServicesRoot
}

try {
    $venvPy = Get-ServiceVenvPython -ServiceName 'kokoro-tts'
    if (-not (Test-Path -LiteralPath $venvPy)) {
        throw "Venv missing. Run install.ps1 first."
    }

    $manifest = Get-Content -LiteralPath (Join-Path $here 'manifest.json') -Raw | ConvertFrom-Json
    if (-not $env:KOKORO_TTS_PORT) { $env:KOKORO_TTS_PORT = "$($manifest.default_port)" }

    Write-Host "Starting Kokoro loopback on 127.0.0.1:$($env:KOKORO_TTS_PORT) (Ctrl+C to stop)"
    & $venvPy (Join-Path $here 'kokoro_tts_server.py')
    exit $LASTEXITCODE
} finally {
    Restore-EnvVar -Name 'OPENMUSIC_SERVICES_ROOT' -Previous $prevServicesRoot
    Restore-EnvVar -Name 'KOKORO_TTS_PORT' -Previous $prevPort
}