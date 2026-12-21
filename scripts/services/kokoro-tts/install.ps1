#Requires -Version 5.1
[CmdletBinding()]
param(
    [switch]$DownloadWeights,
    [string]$ServicesRoot = $env:OPENMUSIC_SERVICES_ROOT
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

$here = $PSScriptRoot
. (Join-Path (Join-Path (Join-Path $here '..') 'common') 'ServicePaths.ps1')

$prevServicesRoot = $env:OPENMUSIC_SERVICES_ROOT
$prevNetInstall = $env:OPENMUSIC_ALLOW_NETWORK_DOWNLOAD
$netConsentFromSwitch = $false
if ($PSBoundParameters.ContainsKey('ServicesRoot') -and $ServicesRoot) {
    $env:OPENMUSIC_SERVICES_ROOT = $ServicesRoot
}
if ($DownloadWeights -and $env:OPENMUSIC_ALLOW_NETWORK_DOWNLOAD -ne '1') {
    $env:OPENMUSIC_ALLOW_NETWORK_DOWNLOAD = '1'
    $netConsentFromSwitch = $true
}

try {
    Assert-UvInstalled

    $runtime = Get-ServiceRuntimeRoot -ServiceName 'kokoro-tts'
    $manifestPath = Join-Path $here 'manifest.json'
    $manifest = Get-Content -LiteralPath $manifestPath -Raw | ConvertFrom-Json
    $null = New-Item -ItemType Directory -Force -Path $runtime

    $g2p = $manifest.g2p_model
    $g2pDir = Join-Path (Join-Path (Join-Path $runtime '.venv') 'Lib\site-packages') 'en_core_web_sm'
    if (-not (Test-Path -LiteralPath $g2pDir)) {
        if ($env:OPENMUSIC_ALLOW_NETWORK_DOWNLOAD -ne '1') {
            throw @"
First Kokoro install requires the pinned spaCy en_core_web_sm wheel (GitHub) and PyPI packages (torch, transformers, misaki, …).
Set OPENMUSIC_ALLOW_NETWORK_DOWNLOAD=1 in this shell, or pass -DownloadWeights, before any network install — then re-run install.ps1.
Wheel: $($g2p.wheel_url)
"@
        }
    }

    $venvPy = Get-ServiceVenvPython -ServiceName 'kokoro-tts'
    if (-not (Test-Path -LiteralPath $venvPy)) {
        Push-Location -LiteralPath $runtime
        try {
            uv venv .venv --python $manifest.python
            Assert-NativeExitCode -Step 'uv venv'
        } finally {
            Pop-Location
        }
    }

    $packages = @($manifest.pip_packages)
    & uv pip install --python $venvPy @packages
    Assert-NativeExitCode -Step 'uv pip install kokoro deps'

    if (-not (Test-Path -LiteralPath $g2pDir)) {
        & uv pip install --python $venvPy $g2p.wheel_url
        Assert-NativeExitCode -Step 'uv pip install en_core_web_sm wheel'
    }

    if (Test-Path -LiteralPath $g2pDir) {
        $commonDir = Join-Path (Join-Path $here '..') 'common'
        $prevOmCommon = $env:OM_VERIFY_COMMON
        $prevOmManifest = $env:OM_VERIFY_MANIFEST
        $prevOmRuntime = $env:OM_VERIFY_RUNTIME
        $env:OM_VERIFY_COMMON = $commonDir
        $env:OM_VERIFY_MANIFEST = $manifestPath
        $env:OM_VERIFY_RUNTIME = $runtime
        try {
            & $venvPy -c @"
import os, sys
from pathlib import Path
sys.path.insert(0, os.environ['OM_VERIFY_COMMON'])
from verify_manifest import load_manifest, verify_g2p_package
m = load_manifest(Path(os.environ['OM_VERIFY_MANIFEST']))
ok, errors = verify_g2p_package(Path(os.environ['OM_VERIFY_RUNTIME']), m)
if not ok:
    for line in errors:
        print(line, file=sys.stderr)
    raise SystemExit(1)
"@
            if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
        } finally {
            Restore-EnvVar -Name 'OM_VERIFY_COMMON' -Previous $prevOmCommon
            Restore-EnvVar -Name 'OM_VERIFY_MANIFEST' -Previous $prevOmManifest
            Restore-EnvVar -Name 'OM_VERIFY_RUNTIME' -Previous $prevOmRuntime
        }
    }

    if ($DownloadWeights) {
        & $venvPy (Join-Path $here 'download_weights.py')
        if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
        & $venvPy (Join-Path (Join-Path (Join-Path $here '..') 'common') 'verify_manifest.py') $manifestPath $runtime
        if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
    }

    Write-Host @"

Kokoro venv ready at: $runtime
Next: .\start.ps1  then  .\health.ps1
OpenMusic Studio env:
  OPENMUSIC_TTS_BACKEND=kokoro
  OPENMUSIC_KOKORO_URL=http://127.0.0.1:$($manifest.default_port)

Note: misaki[en] may pull GPLv3 espeak-ng loader into the untracked venv; the bundled
server stub never loads it (see docs/REAL-SERVICES.md). espeak-ng is not bundled in OpenMusic.
"@
} finally {
    Restore-EnvVar -Name 'OPENMUSIC_SERVICES_ROOT' -Previous $prevServicesRoot
    if ($netConsentFromSwitch) {
        Restore-EnvVar -Name 'OPENMUSIC_ALLOW_NETWORK_DOWNLOAD' -Previous $prevNetInstall
    }
}