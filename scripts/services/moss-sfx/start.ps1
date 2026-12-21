#Requires -Version 5.1
param(
    [string]$ServicesRoot = $env:OPENMUSIC_SERVICES_ROOT
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

$here = $PSScriptRoot
. (Join-Path (Join-Path (Join-Path $here '..') 'common') 'ServicePaths.ps1')

$prevServicesRoot = $env:OPENMUSIC_SERVICES_ROOT
$prevDynamo = $env:TORCHDYNAMO_DISABLE
$prevPort = $env:MOSS_SFX_PORT

if ($PSBoundParameters.ContainsKey('ServicesRoot') -and $ServicesRoot) {
    $env:OPENMUSIC_SERVICES_ROOT = $ServicesRoot
}

try {
    $venvPy = Get-ServiceVenvPython -ServiceName 'moss-sfx'
    if (-not (Test-Path -LiteralPath $venvPy)) {
        throw "Venv missing. Run install.ps1 first."
    }

    $env:TORCHDYNAMO_DISABLE = '1'
    $manifest = Get-Content -LiteralPath (Join-Path $here 'manifest.json') -Raw | ConvertFrom-Json
    if (-not $env:MOSS_SFX_PORT) { $env:MOSS_SFX_PORT = "$($manifest.default_port)" }

    Write-Host "Starting MOSS loopback on 127.0.0.1:$($env:MOSS_SFX_PORT) (Ctrl+C to stop)"
    & $venvPy (Join-Path $here 'moss_sfx_server.py')
    exit $LASTEXITCODE
} finally {
    Restore-EnvVar -Name 'OPENMUSIC_SERVICES_ROOT' -Previous $prevServicesRoot
    Restore-EnvVar -Name 'TORCHDYNAMO_DISABLE' -Previous $prevDynamo
    Restore-EnvVar -Name 'MOSS_SFX_PORT' -Previous $prevPort
}