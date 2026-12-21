# Build the web app (pnpm). Safe with paths that contain spaces.
$ErrorActionPreference = 'Stop'

$RepoRoot = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..')).Path
Set-Location -LiteralPath $RepoRoot

Write-Host "Building web (pnpm --filter web build) in $RepoRoot"
pnpm --filter web build
if ($LASTEXITCODE) {
    exit $LASTEXITCODE
}

Write-Host "Web build complete."
