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

function Test-MossNetworkInstallRequired {
    param([string]$Runtime)
    $clone = Join-Path $Runtime 'MOSS-TTS'
    $venvPy = Join-Path (Join-Path (Join-Path $Runtime '.venv') 'Scripts') 'python.exe'
    if (-not (Test-Path -LiteralPath (Join-Path $clone '.git'))) {
        return $true
    }
    if (-not (Test-Path -LiteralPath $venvPy)) {
        return $true
    }
    return $false
}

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
    Assert-GitInstalled

    $runtime = Get-ServiceRuntimeRoot -ServiceName 'moss-sfx'
    $manifestPath = Join-Path $here 'manifest.json'
    $manifest = Get-Content -LiteralPath $manifestPath -Raw | ConvertFrom-Json

    $networkInstallRequired = Test-MossNetworkInstallRequired -Runtime $runtime
    if ($networkInstallRequired -and $env:OPENMUSIC_ALLOW_NETWORK_DOWNLOAD -ne '1') {
        throw @"
First MOSS install requires a pinned git checkout (MOSS-TTS), a uv-isolated venv, and CUDA/PyPI packages.
Set OPENMUSIC_ALLOW_NETWORK_DOWNLOAD=1 in this shell, or pass -DownloadWeights, before any network install — then re-run install.ps1.
Repo: $($manifest.code_repo) @ $($manifest.code_revision)
"@
    }

    $null = New-Item -ItemType Directory -Force -Path $runtime
    $clone = Join-Path $runtime 'MOSS-TTS'

    if (-not (Test-Path -LiteralPath (Join-Path $clone '.git'))) {
        Write-Host "Cloning $($manifest.code_repo) at $($manifest.code_revision)"
        git clone $manifest.code_repo $clone
        Assert-NativeExitCode -Step 'git clone'
        git -C $clone checkout $manifest.code_revision
        Assert-NativeExitCode -Step 'git checkout'
    } else {
        $head = git -C $clone rev-parse HEAD
        Assert-NativeExitCode -Step 'git rev-parse'
        if ($head -ne $manifest.code_revision) {
            throw "MOSS-TTS clone at $head; expected pinned $($manifest.code_revision). Remove $clone and re-run install.ps1"
        }
    }

    $py = $manifest.python
    $venvPy = Get-ServiceVenvPython -ServiceName 'moss-sfx'
    if (-not (Test-Path -LiteralPath $venvPy)) {
        Write-Host "Creating venv (Python $py)"
        Push-Location -LiteralPath $runtime
        try {
            uv venv .venv --python $py
            Assert-NativeExitCode -Step 'uv venv'
        } finally {
            Pop-Location
        }
    }

    $pkgDir = Join-Path $clone 'moss_soundeffect_v2'
    if (-not (Test-Path -LiteralPath $pkgDir)) {
        throw "Expected package directory not found: $pkgDir"
    }

    Write-Host "Installing moss_soundeffect_v2 into isolated venv (CUDA wheels; no torchcodec on Windows)."
    $torchPins = @($manifest.torch_pins | ForEach-Object { $_ })
    $pipArgs = @(
        'pip', 'install', '--python', $venvPy,
        '--torch-backend', 'cu128',
        '-e', $pkgDir
    ) + $torchPins

    Push-Location -LiteralPath $runtime
    try {
        & uv @pipArgs
        Assert-NativeExitCode -Step 'uv pip install moss_soundeffect_v2'
        $extra = @($manifest.extra_pip_packages)
        if ($extra.Count -gt 0) {
            & uv pip install --python $venvPy @extra
            Assert-NativeExitCode -Step 'uv pip install extras'
        }
    } finally {
        Pop-Location
    }

    if ($DownloadWeights) {
        $prevNet = $env:OPENMUSIC_ALLOW_NETWORK_DOWNLOAD
        $env:OPENMUSIC_ALLOW_NETWORK_DOWNLOAD = '1'
        try {
            & $venvPy (Join-Path $here 'download_weights.py')
            if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
            & $venvPy (Join-Path (Join-Path (Join-Path $here '..') 'common') 'verify_manifest.py') $manifestPath $runtime
            if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
        } finally {
            Restore-EnvVar -Name 'OPENMUSIC_ALLOW_NETWORK_DOWNLOAD' -Previous $prevNet
        }
    }

    Write-Host @"

MOSS venv ready at: $runtime
Next steps:
  1. If you skipped -DownloadWeights, re-run: install.ps1 -DownloadWeights
  2. Start:  .\start.ps1
  3. Health: .\health.ps1
  4. Point OpenMusic Studio:
       OPENMUSIC_SFX_BACKEND=moss
       OPENMUSIC_MOSS_URL=http://127.0.0.1:$($manifest.default_port)

Blocker: requires an NVIDIA GPU with working CUDA 12.8 PyTorch wheels (~12 GB VRAM class).
Stock from_pretrained may OOM on <=16 GB system RAM; this wrapper uses the Phase 5 lean loader.
"@
} finally {
    Restore-EnvVar -Name 'OPENMUSIC_SERVICES_ROOT' -Previous $prevServicesRoot
    if ($netConsentFromSwitch) {
        Restore-EnvVar -Name 'OPENMUSIC_ALLOW_NETWORK_DOWNLOAD' -Previous $prevNetInstall
    }
}