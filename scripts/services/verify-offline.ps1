#Requires -Version 5.1
<#
.SYNOPSIS
  Offline checks: PowerShell parse + Python syntax + manifest JSON (no network/GPU).
#>
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

$root = $PSScriptRoot
$errors = 0

function Test-Ps1Syntax {
    param([string]$Path)
    $tokens = $null
    $parseErrors = $null
    [void][System.Management.Automation.Language.Parser]::ParseFile($Path, [ref]$tokens, [ref]$parseErrors)
    if ($parseErrors.Count -gt 0) {
        foreach ($e in $parseErrors) { Write-Host "PS1 $($e.ErrorId): $($e.Message) ($Path)" }
        return $false
    }
    return $true
}

Get-ChildItem -Path $root -Recurse -Filter '*.ps1' | ForEach-Object {
    if (-not (Test-Ps1Syntax $_.FullName)) { $script:errors++ }
}

$py = Get-Command python -ErrorAction SilentlyContinue
if (-not $py) {
    Write-Host "python not on PATH; offline tests are required (install Python or use repo uv)." -ForegroundColor Red
    $errors++
} else {
    & python (Join-Path (Join-Path $root 'tests') 'test_offline.py') -v
    if ($LASTEXITCODE -ne 0) { $errors++ }
}

if ($errors -gt 0) { exit 1 }
Write-Host "VERIFY_OFFLINE_OK"
exit 0