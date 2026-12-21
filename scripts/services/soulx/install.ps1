#Requires -Version 5.1
[CmdletBinding()]
param(
    [switch]$DownloadWeights,
    [string]$ServicesRoot = $env:OPENMUSIC_SERVICES_ROOT
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

$here = $PSScriptRoot
$manifestPath = Join-Path $here 'manifest.json'
$manifest = Get-Content -LiteralPath $manifestPath -Raw | ConvertFrom-Json

function Get-SoulxRuntimeRootPath {
    param([switch]$EnsureServicesBase)
    if ($env:OPENMUSIC_SERVICES_ROOT) {
        $base = $env:OPENMUSIC_SERVICES_ROOT
        if ($EnsureServicesBase -and -not (Test-Path -LiteralPath $base)) {
            $null = New-Item -ItemType Directory -Force -Path $base
        }
        if (Test-Path -LiteralPath $base) {
            $resolvedBase = (Resolve-Path -LiteralPath $base).Path
        } else {
            $resolvedBase = $base
        }
    } else {
        $resolvedBase = Join-Path (Split-Path $here -Parent) '_runtime'
    }
    return Join-Path $resolvedBase 'soulx'
}

function Test-SoulxNetworkInstallRequired {
    param([string]$Runtime)
    $clone = Join-Path $Runtime 'SoulX-Singer'
    $venvPy = Join-Path (Join-Path (Join-Path $Runtime '.venv') 'Scripts') 'python.exe'
    if (-not (Test-Path -LiteralPath (Join-Path $clone '.git'))) {
        return $true
    }
    if (-not (Test-Path -LiteralPath $venvPy)) {
        return $true
    }
    return $false
}

function Assert-Tool([string]$Name, [string]$Hint) {
    if (-not (Get-Command $Name -ErrorAction SilentlyContinue)) {
        throw "$Name is required but was not found on PATH. $Hint"
    }
}

function Assert-LastExit([string]$Step) {
    if ($LASTEXITCODE -ne 0) {
        throw "$Step failed with exit code $LASTEXITCODE"
    }
}

function Restore-Env([string]$Name, $Previous) {
    if ($null -eq $Previous) {
        Remove-Item -Path "Env:$Name" -ErrorAction SilentlyContinue
    } else {
        Set-Item -Path "Env:$Name" -Value $Previous
    }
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
    Assert-Tool 'uv' 'Install from https://docs.astral.sh/uv/getting-started/installation/'
    Assert-Tool 'git' 'Install Git for Windows and restart PowerShell.'

    $runtime = Get-SoulxRuntimeRootPath
    $networkInstallRequired = Test-SoulxNetworkInstallRequired -Runtime $runtime
    if ($networkInstallRequired) {
        if ($env:OPENMUSIC_ALLOW_NETWORK_DOWNLOAD -ne '1') {
            throw @"
First SoulX install requires a pinned git checkout (SoulX-Singer), a uv-isolated venv, and CUDA/PyPI packages.
Set OPENMUSIC_ALLOW_NETWORK_DOWNLOAD=1 in this shell, or pass -DownloadWeights, before any network install — then re-run install.ps1.
Repo: $($manifest.code_repo) @ $($manifest.code_revision)
"@
        }
    }

    $runtime = Get-SoulxRuntimeRootPath -EnsureServicesBase
    $null = New-Item -ItemType Directory -Force -Path $runtime

    $clone = Join-Path $runtime 'SoulX-Singer'
    if (-not (Test-Path -LiteralPath (Join-Path $clone '.git'))) {
        Write-Host "Cloning $($manifest.code_repo) at $($manifest.code_revision)"
        git clone $manifest.code_repo $clone
        Assert-LastExit 'git clone'
        git -C $clone checkout $manifest.code_revision
        Assert-LastExit 'git checkout'
    } else {
        $head = git -C $clone rev-parse HEAD
        Assert-LastExit 'git rev-parse'
        if ($head -ne $manifest.code_revision) {
            throw "SoulX-Singer clone at $head; expected pinned $($manifest.code_revision). Remove $clone and re-run install.ps1"
        }
    }

    $py = $manifest.python
    $venvDir = Join-Path $runtime '.venv'
    $venvPy = Join-Path (Join-Path $venvDir 'Scripts') 'python.exe'
    if (-not (Test-Path -LiteralPath $venvPy)) {
        Write-Host "Creating isolated venv (Python $py)"
        Push-Location -LiteralPath $runtime
        try {
            uv venv .venv --python $py
            Assert-LastExit 'uv venv'
        } finally {
            Pop-Location
        }

        $torchPins = @($manifest.torch_pins | ForEach-Object { $_ })
        $pipPackages = @($manifest.pip_packages | ForEach-Object { $_ })
        $noDepsPackages = @($manifest.no_deps_pip_packages | ForEach-Object { $_ })

        Write-Host "Installing CUDA PyTorch + permissive SoulX inference dependencies (excluding GPL/Preprocess stack)..."
        Push-Location -LiteralPath $runtime
        try {
            & uv pip install --python $venvPy --torch-backend cu128 @torchPins
            Assert-LastExit 'uv pip install torch/torchaudio'

            & uv pip install --python $venvPy @pipPackages
            Assert-LastExit 'uv pip install permissive inference packages'

            if ($noDepsPackages.Count -gt 0) {
                & uv pip install --python $venvPy --no-deps @noDepsPackages
                Assert-LastExit 'uv pip install --no-deps (excludes GPL distance)'
            }
        } finally {
            Pop-Location
        }
    }

    if ($DownloadWeights) {
        $prevNet = $env:OPENMUSIC_ALLOW_NETWORK_DOWNLOAD
        $prevDisableToken = $env:HF_HUB_DISABLE_IMPLICIT_TOKEN
        $env:OPENMUSIC_ALLOW_NETWORK_DOWNLOAD = '1'
        $env:HF_HUB_DISABLE_IMPLICIT_TOKEN = '1'
        try {
            & $venvPy (Join-Path $here 'download_weights.py')
            Assert-LastExit 'download_weights.py'
        } finally {
            Restore-Env 'OPENMUSIC_ALLOW_NETWORK_DOWNLOAD' $prevNet
            Restore-Env 'HF_HUB_DISABLE_IMPLICIT_TOKEN' $prevDisableToken
        }
    }

    Write-Host @"

SoulX-Singer isolated runtime ready at: $runtime
Next steps:
  1. If you skipped -DownloadWeights, fetch pinned Apache-2.0 weights + NLTK lexicons:
       .\install.ps1 -DownloadWeights
  2. Start local loopback service (127.0.0.1:$($manifest.default_port)):
       .\start.ps1
  3. Check readiness:
       .\health.ps1
  4. Remember: OpenMusic ships NO preset voices. Every request requires a
     user-provided, explicitly consented dry solo vocal WAV + transcript.
"@
} finally {
    Restore-Env 'OPENMUSIC_SERVICES_ROOT' $prevServicesRoot
    if ($netConsentFromSwitch) {
        Restore-Env 'OPENMUSIC_ALLOW_NETWORK_DOWNLOAD' $prevNetInstall
    }
}