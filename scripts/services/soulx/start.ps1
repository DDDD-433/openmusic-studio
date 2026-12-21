#Requires -Version 5.1
param(
    [string]$ServicesRoot = $env:OPENMUSIC_SERVICES_ROOT
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

$here = $PSScriptRoot
$manifest = Get-Content -LiteralPath (Join-Path $here 'manifest.json') -Raw | ConvertFrom-Json

function Restore-Env([string]$Name, $Previous) {
    if ($null -eq $Previous) {
        Remove-Item -Path "Env:$Name" -ErrorAction SilentlyContinue
    } else {
        Set-Item -Path "Env:$Name" -Value $Previous
    }
}

$prevServicesRoot = $env:OPENMUSIC_SERVICES_ROOT
$prevPort = $env:SOULX_PORT
$prevDynamo = $env:TORCHDYNAMO_DISABLE
$prevOffline = $env:HF_HUB_OFFLINE
$prevNoToken = $env:HF_HUB_DISABLE_IMPLICIT_TOKEN

if ($PSBoundParameters.ContainsKey('ServicesRoot') -and $ServicesRoot) {
    $env:OPENMUSIC_SERVICES_ROOT = $ServicesRoot
}

try {
    $base = if ($env:OPENMUSIC_SERVICES_ROOT) {
        (Resolve-Path -LiteralPath $env:OPENMUSIC_SERVICES_ROOT).Path
    } else {
        Join-Path (Split-Path $here -Parent) '_runtime'
    }
    $runtime = Join-Path $base 'soulx'
    $venvPy = Join-Path (Join-Path (Join-Path $runtime '.venv') 'Scripts') 'python.exe'
    if (-not (Test-Path -LiteralPath $venvPy)) {
        throw "SoulX .venv missing at $venvPy. Run install.ps1 -DownloadWeights first."
    }

    if (-not $env:SOULX_PORT) { $env:SOULX_PORT = "$($manifest.default_port)" }
    $env:TORCHDYNAMO_DISABLE = '1'
    $env:HF_HUB_OFFLINE = '1'
    $env:HF_HUB_DISABLE_IMPLICIT_TOKEN = '1'

    Write-Host "Starting SoulX-Singer loopback service on 127.0.0.1:$($env:SOULX_PORT) (Ctrl+C to stop)"
    & $venvPy (Join-Path $here 'soulx_vocal_server.py')
    exit $LASTEXITCODE
} finally {
    Restore-Env 'OPENMUSIC_SERVICES_ROOT' $prevServicesRoot
    Restore-Env 'SOULX_PORT' $prevPort
    Restore-Env 'TORCHDYNAMO_DISABLE' $prevDynamo
    Restore-Env 'HF_HUB_OFFLINE' $prevOffline
    Restore-Env 'HF_HUB_DISABLE_IMPLICIT_TOKEN' $prevNoToken
}
