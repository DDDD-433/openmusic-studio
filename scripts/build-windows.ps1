# Full Windows desktop package: web + API sidecar + Electron Builder (NSIS + portable).
# Exact artifacts:
#   dist/OpenMusicStudio-Setup-1.0.0.exe
#   dist/OpenMusicStudio-1.0.0-portable.exe
# Cleanup is constrained to validated paths under this repo only.
$ErrorActionPreference = 'Stop'

$RepoRoot = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..')).Path
Set-Location -LiteralPath $RepoRoot

function Assert-UnderRepo {
    param([Parameter(Mandatory = $true)][string]$Path)
    $full = [System.IO.Path]::GetFullPath($Path)
    $root = [System.IO.Path]::GetFullPath($RepoRoot)
    $rootPrefix = if ($root.EndsWith([System.IO.Path]::DirectorySeparatorChar)) { $root } else { $root + [System.IO.Path]::DirectorySeparatorChar }
    if (-not ($full.Equals($root, [System.StringComparison]::OrdinalIgnoreCase) -or
              $full.StartsWith($rootPrefix, [System.StringComparison]::OrdinalIgnoreCase))) {
        throw "Refusing to touch path outside workspace: $Path"
    }
}

function Clear-RepoGenerated {
    param([Parameter(Mandatory = $true)][string]$Path)
    Assert-UnderRepo -Path $Path
    if (Test-Path -LiteralPath $Path) {
        Remove-Item -LiteralPath $Path -Recurse -Force
    }
}

$DesktopDir = Join-Path $RepoRoot 'apps\desktop'
$DesktopPkg = Join-Path $DesktopDir 'package.json'
$Config = Join-Path $RepoRoot 'electron-builder.yml'
$DistDir = Join-Path $RepoRoot 'dist'

if (-not (Test-Path -LiteralPath $Config)) {
    Write-Error "Missing electron-builder.yml at repo root."
    exit 1
}

if (-not (Test-Path -LiteralPath $DesktopPkg)) {
    Write-Error @"
Missing apps/desktop/package.json (supplied by T103).
Cannot run Electron Builder until the desktop shell branch/worktree is available.
"@
    exit 1
}

Write-Host "=== 1/3 build-web ==="
& (Join-Path $PSScriptRoot 'build-web.ps1')
if ($LASTEXITCODE) { exit $LASTEXITCODE }

Write-Host "=== 2/3 build-api ==="
& (Join-Path $PSScriptRoot 'build-api.ps1')
if ($LASTEXITCODE) { exit $LASTEXITCODE }

$Sidecar = Join-Path $RepoRoot 'dist-api\openmusic-api.exe'
if (-not (Test-Path -LiteralPath $Sidecar)) {
    Write-Error "API sidecar missing after build-api: $Sidecar"
    exit 1
}

Write-Host "=== 3/3 electron-builder (win nsis + portable) ==="
Clear-RepoGenerated -Path $DistDir
New-Item -ItemType Directory -Path $DistDir -Force | Out-Null

# Prefer the desktop package's local electron-builder to avoid env / workspace conflicts.
# Do not set global ELECTRON_* overrides that could clash with pnpm dev.
$savedElectronBuilderCache = $env:ELECTRON_BUILDER_CACHE
$savedCSCIdentity = $env:CSC_IDENTITY_AUTO_DISCOVERY
try {
    # Skip code-signing prompts in local/CI unsigned builds.
    $env:CSC_IDENTITY_AUTO_DISCOVERY = 'false'

    Push-Location -LiteralPath $DesktopDir
    try {
        # Force product version 1.0.0 so artifact names match acceptance targets.
        # The override MUST be a quoted string: PowerShell tokenizes a bareword
        # like -c.extraMetadata.version=1.0.0 as parameter "-c" plus a separate
        # ".extraMetadata.version=1.0.0" argument, which electron-builder then
        # opens as a config path (ENOENT). Quoted array elements are passed intact.
        $ElectronBuilderArgs = @(
            'exec', 'electron-builder',
            '--config', $Config,
            '--win', '--x64',
            '-c.extraMetadata.version=1.0.0'
        )
        & pnpm @ElectronBuilderArgs
        if ($LASTEXITCODE) { exit $LASTEXITCODE }
    }
    finally {
        Pop-Location
    }
}
finally {
    if ($null -eq $savedElectronBuilderCache) {
        Remove-Item Env:ELECTRON_BUILDER_CACHE -ErrorAction SilentlyContinue
    }
    else {
        $env:ELECTRON_BUILDER_CACHE = $savedElectronBuilderCache
    }
    if ($null -eq $savedCSCIdentity) {
        Remove-Item Env:CSC_IDENTITY_AUTO_DISCOVERY -ErrorAction SilentlyContinue
    }
    else {
        $env:CSC_IDENTITY_AUTO_DISCOVERY = $savedCSCIdentity
    }
}

$Setup = Join-Path $DistDir 'OpenMusicStudio-Setup-1.0.0.exe'
$Portable = Join-Path $DistDir 'OpenMusicStudio-1.0.0-portable.exe'

$missing = @()
if (-not (Test-Path -LiteralPath $Setup)) { $missing += $Setup }
if (-not (Test-Path -LiteralPath $Portable)) { $missing += $Portable }

if ($missing.Count -gt 0) {
    Write-Error @"
Electron Builder finished but expected artifacts were not found:
$($missing -join "`n")
Check electron-builder.yml per-target artifactName and apps/desktop package version (1.0.0).
"@
    exit 1
}

Write-Host "Windows build complete:"
Write-Host "  $Setup"
Write-Host "  $Portable"
