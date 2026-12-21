# Build the frozen API sidecar with the pinned PyInstaller from the uv project env.
# Never downloads model weights. Expects T102 packaging/openmusic-api.spec.
# Output: dist-api/openmusic-api.exe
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

$Spec = Join-Path $RepoRoot 'packaging\openmusic-api.spec'
if (-not (Test-Path -LiteralPath $Spec)) {
    Write-Error @"
Missing packaging/openmusic-api.spec (supplied by T102).
Cannot build API sidecar until that branch/worktree is available.
"@
    exit 1
}

$DistApi = Join-Path $RepoRoot 'dist-api'
$WorkPath = Join-Path $RepoRoot 'build\pyinstaller'
# Keep PyInstaller's cache project-local; --clean must never touch the global user cache.
$PyInstallerCache = Join-Path $WorkPath 'pyinstaller-cache'

Clear-RepoGenerated -Path $DistApi
Clear-RepoGenerated -Path $WorkPath

New-Item -ItemType Directory -Path $DistApi -Force | Out-Null
New-Item -ItemType Directory -Path $WorkPath -Force | Out-Null
New-Item -ItemType Directory -Path $PyInstallerCache -Force | Out-Null

Write-Host "Building API sidecar with pinned uv PyInstaller (no weight downloads)..."
# Use project-pinned PyInstaller via `uv run pyinstaller` (not unpinned --with).
# Do not pass any flags that fetch models or weights.
$savedPyInstallerConfigDir = $env:PYINSTALLER_CONFIG_DIR
try {
    # Override any per-user PyInstaller cache for this build only.
    $env:PYINSTALLER_CONFIG_DIR = $PyInstallerCache
    & uv run pyinstaller `
        --noconfirm `
        --clean `
        --distpath $DistApi `
        --workpath $WorkPath `
        $Spec

    if ($LASTEXITCODE) {
        exit $LASTEXITCODE
    }
}
finally {
    if ($null -eq $savedPyInstallerConfigDir) {
        Remove-Item Env:PYINSTALLER_CONFIG_DIR -ErrorAction SilentlyContinue
    }
    else {
        $env:PYINSTALLER_CONFIG_DIR = $savedPyInstallerConfigDir
    }
}

$Exe = Join-Path $DistApi 'openmusic-api.exe'
if (-not (Test-Path -LiteralPath $Exe)) {
    # Some specs nest the exe under a subfolder; promote if found.
    $Found = Get-ChildItem -LiteralPath $DistApi -Filter 'openmusic-api.exe' -Recurse -ErrorAction SilentlyContinue |
        Select-Object -First 1
    if ($null -eq $Found) {
        Write-Error "Expected output missing: $Exe"
        exit 1
    }
    Copy-Item -LiteralPath $Found.FullName -Destination $Exe -Force
}

Write-Host "API sidecar built: $Exe"
