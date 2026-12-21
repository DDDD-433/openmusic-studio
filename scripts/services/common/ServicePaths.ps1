# Shared helpers for MOSS / Kokoro local service scripts.
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

function Get-OpenMusicServicesBase {
    if ($env:OPENMUSIC_SERVICES_ROOT) {
        $raw = $env:OPENMUSIC_SERVICES_ROOT
        if (-not (Test-Path -LiteralPath $raw)) {
            $null = New-Item -ItemType Directory -Force -Path $raw
        }
        return (Resolve-Path -LiteralPath $raw).Path
    }
    return (Join-Path (Join-Path $PSScriptRoot '..') '_runtime')
}

function Get-ServiceRuntimeRoot {
    param([Parameter(Mandatory)][string]$ServiceName)
    return Join-Path (Get-OpenMusicServicesBase) $ServiceName
}

function Get-ServiceVenvPython {
    param([Parameter(Mandatory)][string]$ServiceName)
    $root = Get-ServiceRuntimeRoot -ServiceName $ServiceName
    return Join-Path (Join-Path (Join-Path $root '.venv') 'Scripts') 'python.exe'
}

function Assert-NativeExitCode {
    param(
        [Parameter(Mandatory)][string]$Step
    )
    if ($LASTEXITCODE -ne 0) {
        throw "$Step failed with exit code $LASTEXITCODE"
    }
}

function Assert-UvInstalled {
    $uv = Get-Command uv -ErrorAction SilentlyContinue
    if (-not $uv) {
        throw @"
uv is required but was not found on PATH.
Install from https://docs.astral.sh/uv/getting-started/installation/
Then restart PowerShell and re-run this script.
"@
    }
}

function Assert-GitInstalled {
    $git = Get-Command git -ErrorAction SilentlyContinue
    if (-not $git) {
        throw "git is required but was not found on PATH."
    }
}

function Restore-EnvVar {
    param(
        [Parameter(Mandatory)][string]$Name,
        $Previous
    )
    if ($null -eq $Previous) {
        Remove-Item -Path "Env:$Name" -ErrorAction SilentlyContinue
    } else {
        Set-Item -Path "Env:$Name" -Value $Previous
    }
}