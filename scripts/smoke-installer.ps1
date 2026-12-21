#Requires -Version 5.1
<#
.SYNOPSIS
  Safe Windows smoke test for the OpenMusic Studio NSIS installer and portable package.

.DESCRIPTION
  Performs a per-user silent install into a temp path that contains spaces, verifies the
  installed exe, checks data persistence under an isolated OPENMUSIC_DATA_DIR, then
  silently uninstalls. Never elevates. Isolates APPDATA/LOCALAPPDATA under a sandbox and
  refuses recursive deletes/moves outside that sandbox.

  On failure after a sandbox install attempt, runs the sandbox-local uninstaller (if
  present) before deleting the sandbox. If owned-process stop/wait, uninstall (including
  leftover installed exe), or sandbox delete fails, retains the sandbox and reports the
  cleanup error without hiding the original failure. Waits for owned processes to exit
  and retries transient Windows file locks on delete.

  Use -SelfTest without installer binaries to validate guards and argument construction.
#>
[CmdletBinding()]
param(
    [string]$InstallerPath,

    [string]$PortablePath,

    [string]$InstalledExeName = 'OpenMusic Studio.exe',

    [int]$TimeoutSec = 120,

    [switch]$SkipPortable,

    [switch]$SelfTest
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

$repoRoot = Split-Path -Parent $PSScriptRoot
if (-not $PSBoundParameters.ContainsKey('InstallerPath')) {
    $InstallerPath = Join-Path $repoRoot 'dist\OpenMusicStudio-Setup-1.0.0.exe'
}
if (-not $PSBoundParameters.ContainsKey('PortablePath')) {
    $PortablePath = Join-Path $repoRoot 'dist\OpenMusicStudio-1.0.0-portable.exe'
}

$script:Report = [System.Collections.Generic.List[string]]::new()
$script:Deferred = [System.Collections.Generic.List[string]]::new()
$script:SandboxRoot = $null
$script:ActiveSandbox = $null
$script:LaunchedPid = $null
$script:InstallAttempted = $false
$script:UninstallCompleted = $false
$script:RetainSandbox = $false
$script:CleanupFailure = $null

function Write-Report {
    param([string]$Message)
    $script:Report.Add($Message) | Out-Null
    Write-Host $Message
}

function Write-Deferred {
    param([string]$Message)
    $script:Deferred.Add($Message) | Out-Null
    Write-Warning "DEFERRED: $Message"
}

function Assert-PathInsideRoot {
    param(
        [Parameter(Mandatory = $true)][string]$Root,
        [Parameter(Mandatory = $true)][string]$Target
    )
    $rootFull = [System.IO.Path]::GetFullPath($Root).TrimEnd('\', '/')
    $targetFull = [System.IO.Path]::GetFullPath($Target)
    $prefix = $rootFull + [System.IO.Path]::DirectorySeparatorChar
    $ok = $targetFull.Equals($rootFull, [System.StringComparison]::OrdinalIgnoreCase) -or
        $targetFull.StartsWith($prefix, [System.StringComparison]::OrdinalIgnoreCase)
    if (-not $ok) {
        throw "Refusing filesystem operation on '$targetFull' outside sandbox '$rootFull'."
    }
    return $targetFull
}

function Test-TransientSandboxLockError {
    param([Parameter(Mandatory = $true)][System.Exception]$Exception)
    $msg = $Exception.Message
    if ([string]::IsNullOrEmpty($msg)) { return $false }
    # Windows/Electron often keep Chromium LevelDB/journal files locked briefly after
    # process exit. PS 5.1 Remove-Item -Recurse may also surface partial-delete leftovers
    # as "The directory is not empty" (still transient if a child was locked).
    return [bool](
        $msg -match 'being used by another process' -or
        $msg -match 'Access is denied' -or
        $msg -match 'cannot access the file' -or
        $msg -match 'The process cannot access' -or
        $msg -match 'used by another process' -or
        $msg -match 'directory is not empty' -or
        $msg -match 'The directory is not empty'
    )
}

function Remove-SandboxTree {
    param(
        [Parameter(Mandatory = $true)][string]$Root,
        [Parameter(Mandatory = $true)][string]$Target,
        # Chromium GPU/cache journals can stay locked several seconds after forced process stop.
        [int]$Retries = 20,
        [int]$DelayMs = 250
    )
    $safe = Assert-PathInsideRoot -Root $Root -Target $Target
    $attempt = 0
    while ($true) {
        if (-not (Test-Path -LiteralPath $safe)) { return }
        try {
            Remove-Item -LiteralPath $safe -Recurse -Force -ErrorAction Stop
            if (-not (Test-Path -LiteralPath $safe)) { return }
            throw ([System.IO.IOException]::new("The directory is not empty: '$safe'"))
        }
        catch {
            $attempt++
            $ex = $_.Exception
            if (-not (Test-TransientSandboxLockError -Exception $ex) -or $attempt -gt $Retries) {
                throw
            }
            Write-Report "Sandbox delete retry $attempt/$Retries after transient lock: $($ex.Message)"
            Start-Sleep -Milliseconds $DelayMs
        }
    }
}

function Move-SandboxItem {
    param(
        [Parameter(Mandatory = $true)][string]$Root,
        [Parameter(Mandatory = $true)][string]$Target,
        [Parameter(Mandatory = $true)][string]$Destination
    )
    $safeTarget = Assert-PathInsideRoot -Root $Root -Target $Target
    $safeDest = Assert-PathInsideRoot -Root $Root -Target $Destination
    Move-Item -LiteralPath $safeTarget -Destination $safeDest -Force -ErrorAction Stop
}

function Resolve-OpenMusicPortFile {
    # Mirrors apps/desktop/main.cjs defaultDataDirectory() on Windows: OPENMUSIC_DATA_DIR wins,
    # otherwise %APPDATA%\OpenMusicStudio. The desktop writes <data dir>\logs\port.txt.
    param(
        [AllowEmptyString()][AllowNull()][string]$DataDir,
        [Parameter(Mandatory = $true)][string]$AppData
    )
    $base = if (-not [string]::IsNullOrEmpty($DataDir)) {
        [System.IO.Path]::GetFullPath($DataDir)
    }
    else {
        Join-Path $AppData 'OpenMusicStudio'
    }
    return (Join-Path (Join-Path $base 'logs') 'port.txt')
}

function New-QaSandbox {
    $id = [guid]::NewGuid().ToString('N')
    $root = Join-Path $env:TEMP "oms-qa-installer-$id"
    $appData = Join-Path $root 'AppData\Roaming'
    $localAppData = Join-Path $root 'AppData\Local'
    $dataDir = Join-Path $root 'OpenMusicData'
    $installDir = Join-Path $root 'OMS Install Dir'
    # Start-IsolatedHiddenProcess sets OPENMUSIC_DATA_DIR=$dataDir, so the app writes port.txt there.
    $portFile = Resolve-OpenMusicPortFile -DataDir $dataDir -AppData $appData
    $logs = Split-Path -Parent $portFile
    New-Item -ItemType Directory -Force -Path $appData, $localAppData, $dataDir, $installDir, $logs | Out-Null
    $sandbox = [pscustomobject]@{
        Root         = $root
        AppData      = $appData
        LocalAppData = $localAppData
        DataDir      = $dataDir
        InstallDir   = $installDir
        PortFile     = $portFile
    }
    $script:SandboxRoot = $root
    $script:ActiveSandbox = $sandbox
    $script:RetainSandbox = $false
    $script:CleanupFailure = $null
    return $sandbox
}

function Test-IsAdministrator {
    $identity = [Security.Principal.WindowsIdentity]::GetCurrent()
    $principal = New-Object Security.Principal.WindowsPrincipal($identity)
    return $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
}

function Get-UacStatus {
    $uac = [pscustomobject]@{
        CurrentUserIsAdmin = Test-IsAdministrator
        ConsentPromptBehaviorAdmin = $null
        EnableLUA = $null
        Notes = @()
    }
    try {
        $key = 'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Policies\System'
        if (Test-Path -LiteralPath $key) {
            $uac.EnableLUA = (Get-ItemProperty -LiteralPath $key -Name EnableLUA -ErrorAction SilentlyContinue).EnableLUA
            $uac.ConsentPromptBehaviorAdmin = (Get-ItemProperty -LiteralPath $key -Name ConsentPromptBehaviorAdmin -ErrorAction SilentlyContinue).ConsentPromptBehaviorAdmin
        }
    }
    catch {
        $uac.Notes += "Unable to read UAC policy: $($_.Exception.Message)"
    }
    if ($uac.CurrentUserIsAdmin) {
        $uac.Notes += 'Session is elevated; per-user smoke prefers a non-admin shell.'
    }
    if ($uac.EnableLUA -eq 0) {
        $uac.Notes += 'EnableLUA=0 (UAC disabled) in this environment.'
    }
    return $uac
}

function Get-DescendantProcessIds {
    param([Parameter(Mandatory = $true)][int]$RootProcessId)
    # PID-reuse guard: only treat a process as a child if it was created at/after the parent
    # (same rule as scripts/qa-final-rows.ps1 OmsQaNative.Tree).
    $createdByPid = @{}
    $byParent = @{}
    foreach ($proc in Get-CimInstance -ClassName Win32_Process) {
        $procId = [int]$proc.ProcessId
        $ppid = [int]$proc.ParentProcessId
        $createdByPid[$procId] = $proc.CreationDate
        if (-not $byParent.ContainsKey($ppid)) {
            $byParent[$ppid] = [System.Collections.Generic.List[int]]::new()
        }
        $byParent[$ppid].Add($procId)
    }
    $result = [System.Collections.Generic.List[int]]::new()
    $queue = [System.Collections.Generic.Queue[int]]::new()
    $seen = @{}
    $queue.Enqueue($RootProcessId)
    while ($queue.Count -gt 0) {
        $current = $queue.Dequeue()
        if ($seen.ContainsKey($current)) { continue }
        $seen[$current] = $true
        $result.Add($current)
        if (-not $byParent.ContainsKey($current)) { continue }
        $parentCreated = $null
        if ($createdByPid.ContainsKey($current)) { $parentCreated = $createdByPid[$current] }
        foreach ($childPid in $byParent[$current]) {
            $childCreated = $null
            if ($createdByPid.ContainsKey($childPid)) { $childCreated = $createdByPid[$childPid] }
            if ($null -ne $childCreated -and $null -ne $parentCreated -and $childCreated -lt $parentCreated) {
                continue
            }
            $queue.Enqueue($childPid)
        }
    }
    return $result
}

function Test-MainWindowHandlePresent {
    param($Handle)
    if ($null -eq $Handle) { return $false }
    if ($Handle -is [IntPtr]) {
        return $Handle -ne [IntPtr]::Zero
    }
    try {
        return [int64]$Handle -ne 0
    }
    catch {
        return $false
    }
}

function Find-OwnedMainWindowProcess {
    <#
      Locate a real main window on the launched process or an owned descendant.
      Ownership is always validated against OwnedProcessIds (or Get-DescendantProcessIds).
      ProcessSnapshots may be injected for SelfTest; unrelated PIDs are ignored.
    #>
    param(
        [Parameter(Mandatory = $true)][int]$RootProcessId,
        [int[]]$OwnedProcessIds,
        [object[]]$ProcessSnapshots
    )
    if ($RootProcessId -le 0) { return $null }

    if ($PSBoundParameters.ContainsKey('OwnedProcessIds')) {
        $ownedIds = @($OwnedProcessIds | ForEach-Object { [int]$_ })
    }
    else {
        $ownedIds = @(Get-DescendantProcessIds -RootProcessId $RootProcessId)
    }
    if (@($ownedIds).Count -eq 0 -or ($ownedIds -notcontains $RootProcessId)) {
        $ownedIds = @($RootProcessId) + @($ownedIds)
    }
    $ownedSet = @{}
    foreach ($id in $ownedIds) {
        if ($id -gt 0) { $ownedSet[[int]$id] = $true }
    }

    $candidates = if ($PSBoundParameters.ContainsKey('ProcessSnapshots')) {
        @($ProcessSnapshots)
    }
    else {
        $live = [System.Collections.Generic.List[object]]::new()
        foreach ($id in $ownedSet.Keys) {
            $proc = Get-Process -Id $id -ErrorAction SilentlyContinue
            if ($null -eq $proc) { continue }
            $proc.Refresh()
            $live.Add($proc)
        }
        @($live)
    }

    foreach ($candidate in $candidates) {
        if ($null -eq $candidate) { continue }
        $idProp = $candidate.PSObject.Properties['Id']
        if ($null -eq $idProp) { continue }
        $id = [int]$idProp.Value
        if (-not $ownedSet.ContainsKey($id)) { continue }

        $exitedProp = $candidate.PSObject.Properties['HasExited']
        if ($null -ne $exitedProp -and [bool]$exitedProp.Value) { continue }

        $handleProp = $candidate.PSObject.Properties['MainWindowHandle']
        if ($null -eq $handleProp) { continue }
        $handle = $handleProp.Value
        if (-not (Test-MainWindowHandlePresent -Handle $handle)) { continue }

        $visibleProp = $candidate.PSObject.Properties['MainWindowVisible']
        if ($null -ne $visibleProp -and -not [bool]$visibleProp.Value) { continue }

        $name = $null
        $nameProp = $candidate.PSObject.Properties['ProcessName']
        if ($null -ne $nameProp) { $name = [string]$nameProp.Value }
        $title = $null
        $titleProp = $candidate.PSObject.Properties['MainWindowTitle']
        if ($null -ne $titleProp) { $title = [string]$titleProp.Value }

        return [pscustomobject]@{
            ProcessId         = $id
            ProcessName       = $name
            MainWindowHandle  = $handle
            MainWindowTitle   = $title
            IsRoot            = ($id -eq $RootProcessId)
        }
    }
    return $null
}

function Wait-OwnedProcessesExit {
    param(
        [Parameter(Mandatory = $true)][AllowEmptyCollection()][int[]]$ProcessIds,
        [int]$TimeoutSec = 15,
        [int]$PollMs = 100
    )
    $remaining = @(
        $ProcessIds |
            Where-Object { $_ -gt 0 -and $_ -ne $PID } |
            Select-Object -Unique
    )
    if ($remaining.Count -eq 0) { return }
    $deadline = (Get-Date).AddSeconds($TimeoutSec)
    while ((Get-Date) -lt $deadline) {
        $still = [System.Collections.Generic.List[int]]::new()
        foreach ($id in $remaining) {
            $proc = Get-Process -Id $id -ErrorAction SilentlyContinue
            if ($null -ne $proc) { $still.Add($id) }
        }
        if ($still.Count -eq 0) { return }
        $remaining = @($still)
        Start-Sleep -Milliseconds $PollMs
    }
    throw "Owned processes still running after ${TimeoutSec}s: $($remaining -join ', ')"
}

function Stop-OwnedProcessTree {
    param(
        [Parameter(Mandatory = $true)][int]$ProcessId,
        [int]$ExitTimeoutSec = 15
    )
    if ($ProcessId -le 0) { return }
    if ($ProcessId -eq $PID) {
        throw 'Refusing to stop the current PowerShell process.'
    }
    $ids = @(Get-DescendantProcessIds -RootProcessId $ProcessId | Sort-Object -Descending)
    foreach ($id in $ids) {
        if ($id -eq $PID) { continue }
        $proc = Get-Process -Id $id -ErrorAction SilentlyContinue
        if ($null -eq $proc) { continue }
        Write-Report "Stopping owned process pid=$id ($($proc.ProcessName))"
        Stop-Process -Id $id -Force -ErrorAction SilentlyContinue
    }
    Wait-OwnedProcessesExit -ProcessIds $ids -TimeoutSec $ExitTimeoutSec
}

function Start-IsolatedHiddenProcess {
    param(
        [Parameter(Mandatory = $true)][string]$FilePath,
        [Parameter(Mandatory = $true)]$Sandbox,
        [Parameter(Mandatory = $true)][AllowEmptyString()][string]$Arguments,
        [switch]$Wait,
        [int]$TimeoutSec = 120
    )
    $old = @{
        APPDATA            = $env:APPDATA
        LOCALAPPDATA       = $env:LOCALAPPDATA
        OPENMUSIC_DATA_DIR = $env:OPENMUSIC_DATA_DIR
    }
    try {
        $env:APPDATA = $Sandbox.AppData
        $env:LOCALAPPDATA = $Sandbox.LocalAppData
        $env:OPENMUSIC_DATA_DIR = $Sandbox.DataDir
        $startArgs = @{
            FilePath    = $FilePath
            PassThru    = $true
            WindowStyle = 'Hidden'
            ErrorAction = 'Stop'
        }
        if (-not [string]::IsNullOrWhiteSpace($Arguments)) {
            $startArgs.ArgumentList = $Arguments
        }
        $proc = Start-Process @startArgs
        if ($null -eq $proc) { throw "Start-Process returned null for '$FilePath'." }
        $script:LaunchedPid = [int]$proc.Id
        if ($Wait) {
            $finished = $proc.WaitForExit($TimeoutSec * 1000)
            if (-not $finished) {
                Stop-OwnedProcessTree -ProcessId $proc.Id
                $script:LaunchedPid = $null
                throw "Process '$FilePath' timed out after ${TimeoutSec}s."
            }
            $script:LaunchedPid = $null
            return $proc.ExitCode
        }
        return $proc
    }
    finally {
        $env:APPDATA = $old.APPDATA
        $env:LOCALAPPDATA = $old.LOCALAPPDATA
        if ($null -eq $old.OPENMUSIC_DATA_DIR) {
            Remove-Item Env:OPENMUSIC_DATA_DIR -ErrorAction SilentlyContinue
        }
        else {
            $env:OPENMUSIC_DATA_DIR = $old.OPENMUSIC_DATA_DIR
        }
    }
}

function Get-NsisSilentInstallArgs {
    param([Parameter(Mandatory = $true)][string]$InstallDir)
    # NSIS requires /D= as the last argument and does not accept quotes around the path.
    return "/S /D=$InstallDir"
}

function Get-NsisSilentUninstallArgs {
    return '/S'
}

function Find-InstalledExe {
    param(
        [Parameter(Mandatory = $true)][string]$InstallDir,
        [Parameter(Mandatory = $true)][string]$ExeName
    )
    $direct = Join-Path $InstallDir $ExeName
    if (Test-Path -LiteralPath $direct) { return [System.IO.Path]::GetFullPath($direct) }
    $match = Get-ChildItem -LiteralPath $InstallDir -Filter $ExeName -Recurse -File -ErrorAction SilentlyContinue |
        Select-Object -First 1
    if ($null -ne $match) { return $match.FullName }
    return $null
}

function Find-Uninstaller {
    param([Parameter(Mandatory = $true)][string]$InstallDir)
    $candidates = @(
        (Join-Path $InstallDir 'Uninstall.exe'),
        (Join-Path $InstallDir 'uninstall.exe')
    )
    foreach ($c in $candidates) {
        if (Test-Path -LiteralPath $c) { return [System.IO.Path]::GetFullPath($c) }
    }
    $match = Get-ChildItem -LiteralPath $InstallDir -Filter 'Uninstall*.exe' -Recurse -File -ErrorAction SilentlyContinue |
        Select-Object -First 1
    if ($null -ne $match) { return $match.FullName }
    return $null
}

function Wait-InstalledExeRemoval {
    param(
        [Parameter(Mandatory = $true)][string]$InstallDir,
        [Parameter(Mandatory = $true)][string]$ExeName,
        [int]$TimeoutSec = 15,
        [int]$PollMs = 200
    )
    if ($TimeoutSec -lt 0) { throw 'Exe removal timeout must not be negative.' }
    if ($PollMs -lt 1) { throw 'Exe removal poll interval must be positive.' }

    $deadline = (Get-Date).AddSeconds($TimeoutSec)
    while ($true) {
        $exe = Find-InstalledExe -InstallDir $InstallDir -ExeName $ExeName
        if (-not $exe) { return }
        if ((Get-Date) -ge $deadline) { break }
        $remainingMs = [Math]::Max(1, [int][Math]::Ceiling(($deadline - (Get-Date)).TotalMilliseconds))
        Start-Sleep -Milliseconds ([Math]::Min($PollMs, $remainingMs))
    }

    $exe = Find-InstalledExe -InstallDir $InstallDir -ExeName $ExeName
    if ($exe) {
        throw "Installed exe still present after waiting ${TimeoutSec}s for uninstall cleanup: $exe"
    }
}

function Test-HealthEndpoint {
    param([Parameter(Mandatory = $true)][int]$Port)
    $uri = "http://127.0.0.1:$Port/api/health"
    # HttpWebRequest with Proxy=$null avoids PS 5.1 proxy issues on loopback. The ACE-Step
    # backend probe can take several seconds before /api/health responds.
    $request = [System.Net.HttpWebRequest]::Create($uri)
    $request.Method = 'GET'
    $request.Proxy = $null
    $request.Timeout = 10000
    $request.ReadWriteTimeout = 10000
    try {
        $response = $request.GetResponse()
    }
    catch [System.Net.WebException] {
        throw "Health request failed: $($_.Exception.Message)"
    }
    try {
        $statusCode = [int]$response.StatusCode
        $reader = New-Object System.IO.StreamReader($response.GetResponseStream())
        try {
            $content = $reader.ReadToEnd()
        }
        finally {
            $reader.Close()
        }
    }
    finally {
        $response.Close()
    }
    if ($statusCode -ne 200) {
        throw "Health returned HTTP $statusCode"
    }
    $json = $content | ConvertFrom-Json
    if ($json.status -ne 'ok') {
        throw "Health status was '$($json.status)', expected 'ok'."
    }
    return $json
}

function Get-SidecarPortState {
    param([Parameter(Mandatory = $true)][string]$PortFile)
    if (-not (Test-Path -LiteralPath $PortFile)) {
        return [pscustomobject]@{ Exists = $false; Stale = $false; Port = $null; Reason = 'missing' }
    }
    $raw = (Get-Content -LiteralPath $PortFile -Raw -ErrorAction Stop).Trim()
    if ($raw -notmatch '^\d{1,5}$') {
        return [pscustomobject]@{ Exists = $true; Stale = $true; Port = $null; Reason = "invalid content: '$raw'" }
    }
    $port = [int]$raw
    if ($port -lt 1 -or $port -gt 65535) {
        return [pscustomobject]@{ Exists = $true; Stale = $true; Port = $port; Reason = 'port out of range' }
    }
    try {
        $null = Test-HealthEndpoint -Port $port
        return [pscustomobject]@{ Exists = $true; Stale = $false; Port = $port; Reason = 'healthy listener' }
    }
    catch {
        return [pscustomobject]@{ Exists = $true; Stale = $true; Port = $port; Reason = "no healthy listener: $($_.Exception.Message)" }
    }
}

function Invoke-InstalledExeProbe {
    param(
        [Parameter(Mandatory = $true)][string]$ExeFullPath,
        [Parameter(Mandatory = $true)]$Sandbox,
        [Parameter(Mandatory = $true)][int]$TimeoutSec
    )
    $marker = Join-Path $Sandbox.DataDir 'qa-persistence-marker.txt'
    Set-Content -LiteralPath $marker -Value "oms-qa $(Get-Date -Format o)" -Encoding UTF8

    $proc = Start-IsolatedHiddenProcess -FilePath $ExeFullPath -Sandbox $Sandbox -Arguments '' -Wait:$false
    try {
        $deadline = (Get-Date).AddSeconds([Math]::Min(30, $TimeoutSec))
        $sawProcess = $false
        $sawWindow = $false
        $windowOwner = $null
        $healthyApi = $false
        $portState = $null
        while ((Get-Date) -lt $deadline) {
            $proc.Refresh()
            if ($proc.HasExited) {
                throw "Installed exe exited early with code $($proc.ExitCode)."
            }
            $sawProcess = $true
            if (-not $sawWindow) {
                $windowOwner = Find-OwnedMainWindowProcess -RootProcessId ([int]$proc.Id)
                if ($null -ne $windowOwner) {
                    $sawWindow = $true
                }
            }
            if (-not $healthyApi) {
                $portState = Get-SidecarPortState -PortFile $Sandbox.PortFile
                if ($portState.Exists -and -not $portState.Stale) {
                    $healthyApi = $true
                }
            }
            if ($sawWindow -and $healthyApi) { break }
            Start-Sleep -Milliseconds 250
        }
        if (-not $sawProcess) {
            throw 'Installed exe did not stay alive long enough to probe.'
        }
        if (-not $sawWindow -or -not $healthyApi) {
            $windowState = if ($sawWindow) {
                "seen on owned pid=$($windowOwner.ProcessId) ($($windowOwner.ProcessName))"
            }
            else {
                'not seen on launched process or owned descendants'
            }
            $healthState = if ($healthyApi) { 'healthy' } else { 'not healthy' }
            $detail = if ($null -ne $portState) { $portState.Reason } else { 'port file was not created' }
            throw "Installed exe probe timed out before both requirements were met. Main window: $windowState; local API: $healthState; last health check: $detail."
        }
        if (-not (Test-Path -LiteralPath $marker)) {
            throw 'Data persistence marker disappeared while app was running.'
        }
        Write-Report ("Installed exe owned-window and local API probe ok: $ExeFullPath (window pid={0} name={1})" -f `
            $windowOwner.ProcessId, $windowOwner.ProcessName)
    }
    finally {
        if ($null -ne $script:LaunchedPid) {
            Stop-OwnedProcessTree -ProcessId $script:LaunchedPid
            $script:LaunchedPid = $null
        }
    }

    if (-not (Test-Path -LiteralPath $marker)) {
        throw 'Data persistence marker missing after process cleanup.'
    }
    Write-Report "Data persistence verified: $marker"
}

function Invoke-SilentInstall {
    param(
        [Parameter(Mandatory = $true)][string]$SetupPath,
        [Parameter(Mandatory = $true)]$Sandbox,
        [Parameter(Mandatory = $true)][int]$TimeoutSec
    )
    $script:InstallAttempted = $true
    $script:UninstallCompleted = $false
    $args = Get-NsisSilentInstallArgs -InstallDir $Sandbox.InstallDir
    Write-Report "Silent install: `"$SetupPath`" $args"
    try {
        $code = Start-IsolatedHiddenProcess -FilePath $SetupPath -Sandbox $Sandbox -Arguments $args -Wait -TimeoutSec $TimeoutSec
    }
    catch {
        $msg = $_.Exception.Message
        if ($msg -match 'canceled|cancelled|UAC|elevation|740|774') {
            throw "UAC/elevation blocked silent install: $msg"
        }
        throw
    }
    if ($code -ne 0) {
        if ($code -eq 740 -or $code -eq 1223) {
            throw "UAC/elevation blocked silent install (exit $code)."
        }
        throw "Silent install failed with exit code $code."
    }
    $exe = Find-InstalledExe -InstallDir $Sandbox.InstallDir -ExeName $InstalledExeName
    if (-not $exe) {
        throw "Installed executable '$InstalledExeName' not found under $($Sandbox.InstallDir)."
    }
    Write-Report "Found installed exe: $exe"
    return $exe
}

function Invoke-SilentUninstall {
    param(
        [Parameter(Mandatory = $true)]$Sandbox,
        [Parameter(Mandatory = $true)][int]$TimeoutSec,
        [int]$ExeRemovalTimeoutSec = 15,
        [int]$ExeRemovalPollMs = 200
    )
    $uninstaller = Find-Uninstaller -InstallDir $Sandbox.InstallDir
    if (-not $uninstaller) {
        throw "Uninstaller not found under $($Sandbox.InstallDir)."
    }
    Assert-PathInsideRoot -Root $Sandbox.Root -Target $uninstaller | Out-Null
    $args = Get-NsisSilentUninstallArgs
    Write-Report "Silent uninstall: `"$uninstaller`" $args"
    $code = Start-IsolatedHiddenProcess -FilePath $uninstaller -Sandbox $Sandbox -Arguments $args -Wait -TimeoutSec $TimeoutSec
    if ($code -ne 0) {
        if ($code -eq 740 -or $code -eq 1223) {
            throw "UAC/elevation blocked silent uninstall (exit $code)."
        }
        throw "Silent uninstall failed with exit code $code."
    }
    Wait-InstalledExeRemoval -InstallDir $Sandbox.InstallDir -ExeName $InstalledExeName `
        -TimeoutSec $ExeRemovalTimeoutSec -PollMs $ExeRemovalPollMs
    $script:UninstallCompleted = $true
    Write-Report 'Installed exe removed after uninstall.'
}

function Stop-SmokeOwnedProcesses {
    if ($null -ne $script:LaunchedPid) {
        try {
            Stop-OwnedProcessTree -ProcessId $script:LaunchedPid
            $script:LaunchedPid = $null
        }
        catch {
            # Retain sandbox: deleting while owned processes may still be running is unsafe
            # and would false-green after a probe/install failure.
            $script:CleanupFailure = "Owned process stop/wait failed: $($_.Exception.Message)"
            Write-Report $script:CleanupFailure
            $script:RetainSandbox = $true
        }
    }
}

function Complete-InstallerSmokeSandbox {
    param(
        [Parameter(Mandatory = $true)][bool]$HadFailure,
        [int]$TimeoutSec = 120,
        [int]$ExeRemovalTimeoutSec = 15,
        [int]$ExeRemovalPollMs = 200
    )
    Stop-SmokeOwnedProcesses

    if ($script:RetainSandbox) {
        if ($script:SandboxRoot) {
            Write-Report "Retaining sandbox (previous cleanup failure): $($script:SandboxRoot)"
        }
        return
    }
    if (-not $script:SandboxRoot) { return }

    $sandbox = $script:ActiveSandbox
    $needsFailureUninstall = $HadFailure -and $script:InstallAttempted -and -not $script:UninstallCompleted
    if ($needsFailureUninstall -and $null -ne $sandbox) {
        $uninstaller = Find-Uninstaller -InstallDir $sandbox.InstallDir
        if ($uninstaller) {
            try {
                Assert-PathInsideRoot -Root $sandbox.Root -Target $uninstaller | Out-Null
                Write-Report 'Failure cleanup: invoking sandbox-local uninstaller before sandbox delete.'
                Invoke-SilentUninstall -Sandbox $sandbox -TimeoutSec $TimeoutSec `
                    -ExeRemovalTimeoutSec $ExeRemovalTimeoutSec -ExeRemovalPollMs $ExeRemovalPollMs
            }
            catch {
                $script:CleanupFailure = "Failure-path uninstall failed: $($_.Exception.Message)"
                Write-Report $script:CleanupFailure
                $script:RetainSandbox = $true
                Write-Report "Retaining sandbox after uninstall failure: $($script:SandboxRoot)"
                return
            }
        }
        else {
            Write-Report 'Failure cleanup: no sandbox-local uninstaller found; proceeding to sandbox delete.'
        }
    }

    try {
        Remove-SandboxTree -Root $script:SandboxRoot -Target $script:SandboxRoot
        $script:SandboxRoot = $null
        $script:ActiveSandbox = $null
    }
    catch {
        $script:CleanupFailure = "Sandbox delete failed: $($_.Exception.Message)"
        Write-Report $script:CleanupFailure
        $script:RetainSandbox = $true
        Write-Report "Retaining sandbox after delete failure: $($script:SandboxRoot)"
    }
}

function Invoke-PortableSmoke {
    param(
        [Parameter(Mandatory = $true)][string]$PortableExe,
        [Parameter(Mandatory = $true)]$Sandbox,
        [Parameter(Mandatory = $true)][int]$TimeoutSec
    )
    if (-not (Test-Path -LiteralPath $PortableExe)) {
        Write-Deferred "Portable package not found: $PortableExe"
        return
    }
    $portableFull = [System.IO.Path]::GetFullPath($PortableExe)
    Write-Report "Portable smoke using: $portableFull"
    Invoke-InstalledExeProbe -ExeFullPath $portableFull -Sandbox $Sandbox -TimeoutSec $TimeoutSec
}

function Invoke-PathSafetySelfTest {
    param([Parameter(Mandatory = $true)]$Sandbox)
    $outside = Join-Path $env:TEMP "oms-qa-installer-outside-$([guid]::NewGuid().ToString('N'))"
    New-Item -ItemType Directory -Force -Path $outside | Out-Null
    try {
        $blocked = $false
        try {
            Remove-SandboxTree -Root $Sandbox.Root -Target $outside
        }
        catch {
            $blocked = $true
            Write-Report 'Path guard blocked out-of-sandbox delete (expected).'
        }
        if (-not $blocked) { throw 'Path guard failed to block out-of-sandbox delete.' }
        if (-not (Test-Path -LiteralPath $outside)) {
            throw 'Out-of-sandbox path was deleted; aborting.'
        }

        $blockedMove = $false
        $dest = Join-Path $outside 'moved'
        try {
            Move-SandboxItem -Root $Sandbox.Root -Target $Sandbox.DataDir -Destination $dest
        }
        catch {
            $blockedMove = $true
            Write-Report 'Path guard blocked out-of-sandbox move (expected).'
        }
        if (-not $blockedMove) { throw 'Path guard failed to block out-of-sandbox move.' }
    }
    finally {
        Remove-Item -LiteralPath $outside -Force -ErrorAction SilentlyContinue
    }
}

function Invoke-PortFileLocationSelfTest {
    param([Parameter(Mandatory = $true)]$Sandbox)
    $expected = Join-Path $Sandbox.DataDir 'logs\port.txt'
    if ($Sandbox.PortFile -ne $expected) {
        throw "Sandbox port file '$($Sandbox.PortFile)' must be under OPENMUSIC_DATA_DIR ('$expected')."
    }
    $legacy = Join-Path $Sandbox.AppData 'OpenMusicStudio\logs\port.txt'
    if ($Sandbox.PortFile -eq $legacy) {
        throw 'Sandbox port file must not use APPDATA when OPENMUSIC_DATA_DIR is set.'
    }
    if (-not (Test-Path -LiteralPath (Split-Path -Parent $Sandbox.PortFile))) {
        throw 'Sandbox port file directory was not created.'
    }
    $fallback = Resolve-OpenMusicPortFile -DataDir '' -AppData $Sandbox.AppData
    if ($fallback -ne $legacy) {
        throw "Fallback port file '$fallback' must be under APPDATA\OpenMusicStudio when OPENMUSIC_DATA_DIR is unset."
    }
    Write-Report "Port file resolves under OPENMUSIC_DATA_DIR: $($Sandbox.PortFile)"
}

function New-FakeUninstallerExe {
    param(
        [Parameter(Mandatory = $true)][string]$OutputPath,
        [Parameter(Mandatory = $true)][string]$MarkerPath,
        [int]$ExitCode = 0,
        [string]$DeletePath = $null,
        [int]$DeleteDelayMs = 0,
        [string]$DeferredDeleteScriptPath = $null,
        [string]$DeferredDeleteDonePath = $null,
        [string]$DeferredDeletePidPath = $null
    )
    $outputDir = Split-Path -Parent $OutputPath
    if (-not (Test-Path -LiteralPath $outputDir)) {
        New-Item -ItemType Directory -Force -Path $outputDir | Out-Null
    }
    $ns = 'OMSQA' + [guid]::NewGuid().ToString('N')
    $markerLiteral = $MarkerPath.Replace('\', '\\')
    $deleteStmt = ''
    if (-not [string]::IsNullOrEmpty($DeletePath)) {
        $deleteLiteral = $DeletePath.Replace('\', '\\')
        if ($DeleteDelayMs -gt 0) {
            if ([string]::IsNullOrEmpty($DeferredDeleteScriptPath) -or
                [string]::IsNullOrEmpty($DeferredDeleteDonePath) -or
                [string]::IsNullOrEmpty($DeferredDeletePidPath)) {
                throw 'Deferred deletion requires script, done-marker, and pid-marker paths.'
            }
            $deleteHelper = @'
param([string]$Target, [string]$DonePath, [int]$DelayMs)
Start-Sleep -Milliseconds $DelayMs
[System.IO.File]::Delete($Target)
[System.IO.File]::WriteAllText($DonePath, 'deleted')
'@
            Set-Content -LiteralPath $DeferredDeleteScriptPath -Value $deleteHelper -Encoding UTF8
            $scriptLiteral = $DeferredDeleteScriptPath.Replace('\', '\\').Replace('"', '\"')
            $doneLiteral = $DeferredDeleteDonePath.Replace('\', '\\').Replace('"', '\"')
            $pidLiteral = $DeferredDeletePidPath.Replace('\', '\\').Replace('"', '\"')
            $deleteStmt = @"
      var start = new ProcessStartInfo();
      start.FileName = "powershell.exe";
      start.Arguments = "-NoProfile -ExecutionPolicy Bypass -File " + (char)34 + "$scriptLiteral" + (char)34 + " -Target " + (char)34 + "$deleteLiteral" + (char)34 + " -DelayMs $DeleteDelayMs -DonePath " + (char)34 + "$doneLiteral" + (char)34;
      start.UseShellExecute = false;
      start.CreateNoWindow = true;
      using (var child = Process.Start(start)) {
        if (child == null) throw new IOException("Could not start deferred-delete helper.");
        File.WriteAllText("$pidLiteral", child.Id.ToString());
      }
"@
        }
        else {
            $deleteStmt = 'try { File.Delete("' + $deleteLiteral + '"); } catch { }'
        }
    }
    $code = @"
using System.Diagnostics;
using System.IO;
namespace $ns {
  public static class Uninstaller {
    public static int Main(string[] args) {
      File.WriteAllText("$markerLiteral", "ok");
      $deleteStmt
      return $ExitCode;
    }
  }
}
"@
    Add-Type -TypeDefinition $code -OutputAssembly $OutputPath -OutputType ConsoleApplication
}

function Invoke-TransientLockHelperSelfTest {
    $transient = [System.IO.IOException]::new('The process cannot access the file because it is being used by another process.')
    $accessDenied = [System.UnauthorizedAccessException]::new('Access is denied')
    $notEmpty = [System.IO.IOException]::new('The directory is not empty.')
    $other = [System.InvalidOperationException]::new('not a lock')
    if (-not (Test-TransientSandboxLockError -Exception $transient)) {
        throw 'Expected IO lock message to be treated as transient.'
    }
    if (-not (Test-TransientSandboxLockError -Exception $accessDenied)) {
        throw 'Expected Access is denied to be treated as transient.'
    }
    if (-not (Test-TransientSandboxLockError -Exception $notEmpty)) {
        throw 'Expected directory-is-not-empty (PS 5.1 partial delete) to be treated as transient.'
    }
    if (Test-TransientSandboxLockError -Exception $other) {
        throw 'Non-lock errors must not be treated as transient.'
    }
    Write-Report 'Transient sandbox lock detection ok.'
}

function Invoke-SandboxDeleteRetrySelfTest {
    # Chromium-style post-exit locks under a worktree-local scratch (no attribute mutation).
    $scratchParent = Join-Path $repoRoot 'build\local-temp'
    Assert-PathInsideRoot -Root $repoRoot -Target $scratchParent | Out-Null
    if (-not (Test-Path -LiteralPath $scratchParent)) {
        New-Item -ItemType Directory -Force -Path $scratchParent | Out-Null
    }
    $parentItem = Get-Item -LiteralPath $scratchParent -Force
    if (($parentItem.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0) {
        throw "Sandbox-delete retry test parent must not be a reparse point: $scratchParent"
    }

    # --- Delayed lock release: child process holds handle, foreground delete retries ---
    $lockRoot = Join-Path $scratchParent ('oms-qa-installer-delete-retry-' + [guid]::NewGuid().ToString('N'))
    Assert-PathInsideRoot -Root $repoRoot -Target $lockRoot | Out-Null
    New-Item -ItemType Directory -Force -Path $lockRoot | Out-Null
    $lockFile = Join-Path $lockRoot 'OpenMusicData\Cache\No_Vary_Search\journal.baj'
    New-Item -ItemType Directory -Force -Path (Split-Path -Parent $lockFile) | Out-Null
    Set-Content -LiteralPath $lockFile -Value 'lock-me' -Encoding ASCII
    $holderScript = Join-Path $scratchParent ('oms-qa-installer-hold-lock-' + [guid]::NewGuid().ToString('N') + '.ps1')
    $readyMarker = Join-Path $scratchParent ('oms-qa-installer-hold-ready-' + [guid]::NewGuid().ToString('N') + '.marker')
    $holder = @'
param([string]$Path, [int]$HoldMs, [string]$ReadyPath)
$stream = [System.IO.File]::Open($Path, [System.IO.FileMode]::Open, [System.IO.FileAccess]::Read, [System.IO.FileShare]::None)
try {
    [System.IO.File]::WriteAllText($ReadyPath, 'ready')
    Start-Sleep -Milliseconds $HoldMs
}
finally {
    $stream.Dispose()
}
'@
    Set-Content -LiteralPath $holderScript -Value $holder -Encoding UTF8
    $holderProc = $null
    try {
        $holderProc = Start-Process -FilePath 'powershell.exe' -ArgumentList @(
            '-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', $holderScript,
            '-Path', $lockFile, '-HoldMs', '1000', '-ReadyPath', $readyMarker
        ) -PassThru -WindowStyle Hidden
        $readyDeadline = (Get-Date).AddSeconds(10)
        while (-not (Test-Path -LiteralPath $readyMarker)) {
            if ((Get-Date) -ge $readyDeadline) {
                throw 'Lock holder process did not signal ready before timeout.'
            }
            if ($holderProc.HasExited) {
                throw "Lock holder process exited early with code $($holderProc.ExitCode)."
            }
            Start-Sleep -Milliseconds 50
        }
        $retriesBefore = @($script:Report | Where-Object { $_ -match 'Sandbox delete retry' }).Count
        $timer = [Diagnostics.Stopwatch]::StartNew()
        Remove-SandboxTree -Root $lockRoot -Target $lockRoot -Retries 20 -DelayMs 100
        $timer.Stop()
        $retriesAfter = @($script:Report | Where-Object { $_ -match 'Sandbox delete retry' }).Count
        if (Test-Path -LiteralPath $lockRoot) {
            throw 'Delayed-lock sandbox delete should remove the tree after the handle is released.'
        }
        if (($retriesAfter - $retriesBefore) -lt 1) {
            throw 'Delayed-lock sandbox delete should report at least one transient-lock retry.'
        }
        if ($timer.ElapsedMilliseconds -lt 400) {
            throw "Delayed-lock delete returned too quickly ($($timer.ElapsedMilliseconds) ms); lock retries may not have run."
        }
        Write-Report 'Sandbox delete retries through transient Chromium-style file locks.'
    }
    finally {
        if ($null -ne $holderProc -and -not $holderProc.HasExited) {
            try { Stop-Process -Id $holderProc.Id -Force -ErrorAction SilentlyContinue } catch { }
            try { $holderProc.WaitForExit(5000) | Out-Null } catch { }
        }
        if (Test-Path -LiteralPath $lockRoot) {
            Assert-PathInsideRoot -Root $lockRoot -Target $lockRoot | Out-Null
            Remove-SandboxTree -Root $lockRoot -Target $lockRoot -Retries 10 -DelayMs 100
        }
        if (Test-Path -LiteralPath $holderScript) {
            Assert-PathInsideRoot -Root $scratchParent -Target $holderScript | Out-Null
            Remove-Item -LiteralPath $holderScript -Force -ErrorAction SilentlyContinue
        }
        if (Test-Path -LiteralPath $readyMarker) {
            Assert-PathInsideRoot -Root $scratchParent -Target $readyMarker | Out-Null
            Remove-Item -LiteralPath $readyMarker -Force -ErrorAction SilentlyContinue
        }
    }

    # --- Persistent lock must fail bounded retries and leave the tree (no false-green) ---
    $persistRoot = Join-Path $scratchParent ('oms-qa-installer-delete-persist-' + [guid]::NewGuid().ToString('N'))
    Assert-PathInsideRoot -Root $repoRoot -Target $persistRoot | Out-Null
    New-Item -ItemType Directory -Force -Path $persistRoot | Out-Null
    $persistFile = Join-Path $persistRoot 'stuck.dat'
    Set-Content -LiteralPath $persistFile -Value 'stuck' -Encoding ASCII
    $persistStream = $null
    try {
        $persistStream = [System.IO.File]::Open(
            $persistFile,
            [System.IO.FileMode]::Open,
            [System.IO.FileAccess]::Read,
            [System.IO.FileShare]::None
        )
        $failed = $false
        try {
            Remove-SandboxTree -Root $persistRoot -Target $persistRoot -Retries 2 -DelayMs 50
        }
        catch {
            $failed = $true
            if (-not (Test-TransientSandboxLockError -Exception $_.Exception)) {
                throw "Persistent lock failure should be a transient-class lock error; got: $($_.Exception.Message)"
            }
        }
        if (-not $failed) {
            throw 'Persistent file lock must not allow sandbox delete to succeed.'
        }
        if (-not (Test-Path -LiteralPath $persistRoot)) {
            throw 'Persistent lock selftest must retain the scratch tree after failed delete.'
        }
        Write-Report 'Sandbox delete retains tree when file lock persists past retries.'
    }
    finally {
        if ($null -ne $persistStream) {
            try { $persistStream.Dispose() } catch { }
            $persistStream = $null
        }
        if (Test-Path -LiteralPath $persistRoot) {
            Assert-PathInsideRoot -Root $persistRoot -Target $persistRoot | Out-Null
            Remove-SandboxTree -Root $persistRoot -Target $persistRoot -Retries 10 -DelayMs 100
        }
    }
}

function Invoke-OwnedMainWindowSelfTest {
    # Pure injectable process data — no real GUI. Scratch stays under the worktree.
    $scratchParent = Join-Path $repoRoot 'build\local-temp'
    Assert-PathInsideRoot -Root $repoRoot -Target $scratchParent | Out-Null
    if (-not (Test-Path -LiteralPath $scratchParent)) {
        New-Item -ItemType Directory -Force -Path $scratchParent | Out-Null
    }
    $parentItem = Get-Item -LiteralPath $scratchParent -Force
    if (($parentItem.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0) {
        throw "Owned-window test parent must not be a reparse point: $scratchParent"
    }
    $scratchRoot = Join-Path $scratchParent ('oms-qa-installer-owned-window-' + [guid]::NewGuid().ToString('N'))
    Assert-PathInsideRoot -Root $repoRoot -Target $scratchRoot | Out-Null
    New-Item -ItemType Directory -Force -Path $scratchRoot | Out-Null
    try {
        $marker = Join-Path $scratchRoot 'owned-window.selftest'
        Set-Content -LiteralPath $marker -Value 'injectable-owned-window' -Encoding UTF8

        $parentId = 41001
        $childId = 41002
        $unrelatedId = 59999
        $ownedIds = @($parentId, $childId)

        # Portable-style: parent MainWindowHandle=0, Electron descendant owns the window.
        $descendantHit = Find-OwnedMainWindowProcess -RootProcessId $parentId -OwnedProcessIds $ownedIds -ProcessSnapshots @(
            [pscustomobject]@{ Id = $parentId; ProcessName = 'OpenMusicStudio-1.0.0-portable'; MainWindowHandle = [IntPtr]::Zero; HasExited = $false }
            [pscustomobject]@{ Id = $childId; ProcessName = 'OpenMusic Studio'; MainWindowHandle = [IntPtr]4242; MainWindowTitle = 'OpenMusic Studio'; HasExited = $false }
            [pscustomobject]@{ Id = $unrelatedId; ProcessName = 'UnrelatedApp'; MainWindowHandle = [IntPtr]9999; MainWindowTitle = 'Other'; HasExited = $false }
        )
        if ($null -eq $descendantHit) {
            throw 'Expected owned descendant main window to be selected when parent handle is zero.'
        }
        if ($descendantHit.ProcessId -ne $childId -or $descendantHit.IsRoot) {
            throw "Descendant window selection returned unexpected owner: pid=$($descendantHit.ProcessId)"
        }
        Write-Report 'Owned descendant main-window selection ok (parent handle zero).'

        # Direct Electron launch: root itself owns the visible main window.
        $rootHit = Find-OwnedMainWindowProcess -RootProcessId $childId -OwnedProcessIds @($childId) -ProcessSnapshots @(
            [pscustomobject]@{ Id = $childId; ProcessName = 'OpenMusic Studio'; MainWindowHandle = [IntPtr]7777; MainWindowTitle = 'OpenMusic Studio'; HasExited = $false }
            [pscustomobject]@{ Id = $unrelatedId; ProcessName = 'UnrelatedApp'; MainWindowHandle = [IntPtr]8888; HasExited = $false }
        )
        if ($null -eq $rootHit -or $rootHit.ProcessId -ne $childId -or -not $rootHit.IsRoot) {
            throw 'Expected root process main window to be selected when present.'
        }
        Write-Report 'Owned root main-window selection ok.'

        # Unrelated process with a window must never satisfy ownership.
        $unrelatedOnly = Find-OwnedMainWindowProcess -RootProcessId $parentId -OwnedProcessIds $ownedIds -ProcessSnapshots @(
            [pscustomobject]@{ Id = $parentId; ProcessName = 'OpenMusicStudio-1.0.0-portable'; MainWindowHandle = [IntPtr]::Zero; HasExited = $false }
            [pscustomobject]@{ Id = $childId; ProcessName = 'OpenMusic Studio'; MainWindowHandle = [IntPtr]::Zero; HasExited = $false }
            [pscustomobject]@{ Id = $unrelatedId; ProcessName = 'UnrelatedApp'; MainWindowHandle = [IntPtr]9999; HasExited = $false }
        )
        if ($null -ne $unrelatedOnly) {
            throw 'Unrelated process main window must not count as owned.'
        }
        Write-Report 'Unrelated main-window rejection ok.'

        # Invisible/owned handle must not false-green.
        $invisible = Find-OwnedMainWindowProcess -RootProcessId $parentId -OwnedProcessIds $ownedIds -ProcessSnapshots @(
            [pscustomobject]@{ Id = $parentId; ProcessName = 'OpenMusicStudio-1.0.0-portable'; MainWindowHandle = [IntPtr]::Zero; HasExited = $false }
            [pscustomobject]@{ Id = $childId; ProcessName = 'OpenMusic Studio'; MainWindowHandle = [IntPtr]4242; MainWindowVisible = $false; HasExited = $false }
        )
        if ($null -ne $invisible) {
            throw 'Non-visible owned main window must not satisfy the probe.'
        }
        Write-Report 'Non-visible owned main-window rejection ok.'

        if (-not (Test-Path -LiteralPath $marker)) {
            throw 'Owned-window selftest marker missing unexpectedly.'
        }
    }
    finally {
        if (Test-Path -LiteralPath $scratchRoot) {
            Assert-PathInsideRoot -Root $scratchRoot -Target $scratchRoot | Out-Null
            $scratchItem = Get-Item -LiteralPath $scratchRoot -Force
            if (($scratchItem.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0) {
                throw "Owned-window test scratch must not be a reparse point: $scratchRoot"
            }
            Remove-SandboxTree -Root $scratchRoot -Target $scratchRoot
        }
    }
}

function Invoke-FailureCleanupSelfTest {
    # Scratch stays under the repo worktree (not an arbitrary TEMP tree for this focused test).
    $scratchParent = Join-Path $repoRoot 'build\local-temp'
    Assert-PathInsideRoot -Root $repoRoot -Target $scratchParent | Out-Null
    if (-not (Test-Path -LiteralPath $scratchParent)) {
        New-Item -ItemType Directory -Force -Path $scratchParent | Out-Null
    }
    $parentItem = Get-Item -LiteralPath $scratchParent -Force
    if (($parentItem.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0) {
        throw "Failure-cleanup test parent must not be a reparse point: $scratchParent"
    }
    $scratchRoot = Join-Path $scratchParent ('oms-qa-installer-failure-cleanup-' + [guid]::NewGuid().ToString('N'))
    Assert-PathInsideRoot -Root $repoRoot -Target $scratchRoot | Out-Null
    New-Item -ItemType Directory -Force -Path $scratchRoot | Out-Null

    $okRoot = Join-Path $scratchRoot ('ok-' + [guid]::NewGuid().ToString('N'))
    $failRoot = Join-Path $scratchRoot ('fail-' + [guid]::NewGuid().ToString('N'))
    $saved = @{
        SandboxRoot        = $script:SandboxRoot
        ActiveSandbox      = $script:ActiveSandbox
        InstallAttempted   = $script:InstallAttempted
        UninstallCompleted = $script:UninstallCompleted
        RetainSandbox      = $script:RetainSandbox
        CleanupFailure     = $script:CleanupFailure
        LaunchedPid        = $script:LaunchedPid
    }
    try {
        # --- Success-path style failure cleanup: uninstall runs, then sandbox deletes ---
        $okAppData = Join-Path $okRoot 'AppData\Roaming'
        $okLocal = Join-Path $okRoot 'AppData\Local'
        $okData = Join-Path $okRoot 'OpenMusicData'
        $okInstall = Join-Path $okRoot 'OMS Install Dir'
        New-Item -ItemType Directory -Force -Path $okAppData, $okLocal, $okData, $okInstall | Out-Null
        $okSandbox = [pscustomobject]@{
            Root         = $okRoot
            AppData      = $okAppData
            LocalAppData = $okLocal
            DataDir      = $okData
            InstallDir   = $okInstall
            PortFile     = (Join-Path $okData 'logs\port.txt')
        }
        # Marker lives under scratchRoot but outside okRoot so it survives sandbox delete.
        $okMarker = Join-Path $scratchRoot 'ok-uninstalled.marker'
        $okUninstaller = Join-Path $okInstall 'Uninstall.exe'
        $okExe = Join-Path $okInstall $InstalledExeName
        Set-Content -LiteralPath $okExe -Value 'FAKE' -Encoding ASCII
        New-FakeUninstallerExe -OutputPath $okUninstaller -MarkerPath $okMarker -ExitCode 0 -DeletePath $okExe

        $emptyArgsExe = Join-Path $okInstall 'EmptyArgsProbe.exe'
        $emptyArgsMarker = Join-Path $scratchRoot 'empty-args.marker'
        New-FakeUninstallerExe -OutputPath $emptyArgsExe -MarkerPath $emptyArgsMarker -ExitCode 0
        $emptyArgsExitCode = Start-IsolatedHiddenProcess -FilePath $emptyArgsExe -Sandbox $okSandbox -Arguments '' -Wait -TimeoutSec 30
        if ($emptyArgsExitCode -ne 0 -or -not (Test-Path -LiteralPath $emptyArgsMarker)) {
            throw 'Isolated process launcher did not accept the explicit empty argument string.'
        }
        Write-Report 'Isolated process launcher accepts explicit empty arguments.'

        $script:SandboxRoot = $okRoot
        $script:ActiveSandbox = $okSandbox
        $script:InstallAttempted = $true
        $script:UninstallCompleted = $false
        $script:RetainSandbox = $false
        $script:CleanupFailure = $null
        Complete-InstallerSmokeSandbox -HadFailure:$true -TimeoutSec 60
        if (-not (Test-Path -LiteralPath $okMarker)) {
            throw 'Failure cleanup did not invoke sandbox-local uninstaller.'
        }
        if (Test-Path -LiteralPath $okRoot) {
            throw 'Failure cleanup should remove sandbox after successful uninstall.'
        }
        if ($script:RetainSandbox) { throw 'Sandbox should not be retained after successful failure-path uninstall.' }
        if ($script:CleanupFailure) { throw "Unexpected cleanup failure: $($script:CleanupFailure)" }
        Write-Report 'Failure cleanup uninstall-then-delete ok.'

        # --- Uninstaller exits before its asynchronous installed-exe deletion completes ---
        $delayedRoot = Join-Path $scratchRoot ('delayed-' + [guid]::NewGuid().ToString('N'))
        $delayedAppData = Join-Path $delayedRoot 'AppData\Roaming'
        $delayedLocal = Join-Path $delayedRoot 'AppData\Local'
        $delayedData = Join-Path $delayedRoot 'OpenMusicData'
        $delayedInstall = Join-Path $delayedRoot 'OMS Install Dir'
        New-Item -ItemType Directory -Force -Path $delayedAppData, $delayedLocal, $delayedData, $delayedInstall | Out-Null
        $delayedSandbox = [pscustomobject]@{
            Root         = $delayedRoot
            AppData      = $delayedAppData
            LocalAppData = $delayedLocal
            DataDir      = $delayedData
            InstallDir   = $delayedInstall
            PortFile     = (Join-Path $delayedData 'logs\port.txt')
        }
        $delayedMarker = Join-Path $scratchRoot 'delayed-uninstalled.marker'
        $delayedExe = Join-Path $delayedInstall $InstalledExeName
        $delayedDeleteScript = Join-Path $scratchRoot 'delayed-delete.ps1'
        $delayedDeleteDone = Join-Path $scratchRoot 'delayed-delete.done'
        $delayedDeletePid = Join-Path $scratchRoot 'delayed-delete.pid'
        Set-Content -LiteralPath $delayedExe -Value 'FAKE' -Encoding ASCII
        New-FakeUninstallerExe -OutputPath (Join-Path $delayedInstall 'Uninstall.exe') -MarkerPath $delayedMarker -ExitCode 0 -DeletePath $delayedExe -DeleteDelayMs 800 -DeferredDeleteScriptPath $delayedDeleteScript -DeferredDeleteDonePath $delayedDeleteDone -DeferredDeletePidPath $delayedDeletePid

        $script:SandboxRoot = $delayedRoot
        $script:ActiveSandbox = $delayedSandbox
        $script:InstallAttempted = $true
        $script:UninstallCompleted = $false
        $script:RetainSandbox = $false
        $script:CleanupFailure = $null
        $delayedTimer = [Diagnostics.Stopwatch]::StartNew()
        Complete-InstallerSmokeSandbox -HadFailure:$true -TimeoutSec 30 -ExeRemovalTimeoutSec 5 -ExeRemovalPollMs 100
        $delayedTimer.Stop()
        if ($delayedTimer.ElapsedMilliseconds -lt 600 -or $delayedTimer.ElapsedMilliseconds -ge 5000) {
            throw "Delayed installed-exe removal wait took an unexpected time: $($delayedTimer.ElapsedMilliseconds) ms."
        }
        if (Test-Path -LiteralPath $delayedRoot) {
            throw 'Sandbox should be deleted after delayed installed-exe removal completes.'
        }
        if ($script:RetainSandbox -or $script:CleanupFailure -or -not $script:UninstallCompleted) {
            throw 'Delayed removal should complete uninstall without retaining the sandbox.'
        }
        $deferredPid = [int](Get-Content -LiteralPath $delayedDeletePid -Raw)
        Wait-OwnedProcessesExit -ProcessIds @($deferredPid) -TimeoutSec 10
        if (-not (Test-Path -LiteralPath $delayedMarker) -or -not (Test-Path -LiteralPath $delayedDeleteDone)) {
            throw 'Delayed fake uninstaller did not finish deleting the installed exe.'
        }
        Write-Report 'Failure cleanup waits for delayed installed-exe removal before deleting sandbox.'

        # --- Uninstall failure retains sandbox and records cleanup error ---
        $failAppData = Join-Path $failRoot 'AppData\Roaming'
        $failLocal = Join-Path $failRoot 'AppData\Local'
        $failData = Join-Path $failRoot 'OpenMusicData'
        $failInstall = Join-Path $failRoot 'OMS Install Dir'
        New-Item -ItemType Directory -Force -Path $failAppData, $failLocal, $failData, $failInstall | Out-Null
        $failSandbox = [pscustomobject]@{
            Root         = $failRoot
            AppData      = $failAppData
            LocalAppData = $failLocal
            DataDir      = $failData
            InstallDir   = $failInstall
            PortFile     = (Join-Path $failData 'logs\port.txt')
        }
        $failMarker = Join-Path $scratchRoot 'fail-uninstalled.marker'
        $failUninstaller = Join-Path $failInstall 'Uninstall.exe'
        New-FakeUninstallerExe -OutputPath $failUninstaller -MarkerPath $failMarker -ExitCode 2
        Set-Content -LiteralPath (Join-Path $failInstall $InstalledExeName) -Value 'FAKE' -Encoding ASCII

        $script:SandboxRoot = $failRoot
        $script:ActiveSandbox = $failSandbox
        $script:InstallAttempted = $true
        $script:UninstallCompleted = $false
        $script:RetainSandbox = $false
        $script:CleanupFailure = $null
        Complete-InstallerSmokeSandbox -HadFailure:$true -TimeoutSec 60
        if (-not (Test-Path -LiteralPath $failRoot)) {
            throw 'Sandbox must be retained when failure-path uninstall fails.'
        }
        if (-not $script:RetainSandbox) { throw 'RetainSandbox should be set when uninstall fails.' }
        if (-not $script:CleanupFailure) { throw 'CleanupFailure should be reported when uninstall fails.' }
        if (-not (Test-Path -LiteralPath $failMarker)) {
            throw 'Failing fake uninstaller should still have been invoked.'
        }
        Write-Report 'Failure cleanup retains sandbox when uninstall fails.'

        # --- Remaining installed exe after uninstall exit 0 is uninstall failure ---
        $remainRoot = Join-Path $scratchRoot ('remain-' + [guid]::NewGuid().ToString('N'))
        $remainAppData = Join-Path $remainRoot 'AppData\Roaming'
        $remainLocal = Join-Path $remainRoot 'AppData\Local'
        $remainData = Join-Path $remainRoot 'OpenMusicData'
        $remainInstall = Join-Path $remainRoot 'OMS Install Dir'
        New-Item -ItemType Directory -Force -Path $remainAppData, $remainLocal, $remainData, $remainInstall | Out-Null
        $remainSandbox = [pscustomobject]@{
            Root         = $remainRoot
            AppData      = $remainAppData
            LocalAppData = $remainLocal
            DataDir      = $remainData
            InstallDir   = $remainInstall
            PortFile     = (Join-Path $remainData 'logs\port.txt')
        }
        $remainMarker = Join-Path $scratchRoot 'remain-uninstalled.marker'
        $remainUninstaller = Join-Path $remainInstall 'Uninstall.exe'
        $remainExe = Join-Path $remainInstall $InstalledExeName
        Set-Content -LiteralPath $remainExe -Value 'FAKE' -Encoding ASCII
        # Exit 0 but do not delete the installed exe — bounded wait must fail and retain the sandbox.
        New-FakeUninstallerExe -OutputPath $remainUninstaller -MarkerPath $remainMarker -ExitCode 0

        $script:SandboxRoot = $remainRoot
        $script:ActiveSandbox = $remainSandbox
        $script:InstallAttempted = $true
        $script:UninstallCompleted = $false
        $script:RetainSandbox = $false
        $script:CleanupFailure = $null
        $script:LaunchedPid = $null
        $remainTimer = [Diagnostics.Stopwatch]::StartNew()
        Complete-InstallerSmokeSandbox -HadFailure:$true -TimeoutSec 60 -ExeRemovalTimeoutSec 1 -ExeRemovalPollMs 100
        $remainTimer.Stop()
        if ($remainTimer.Elapsed.TotalSeconds -lt 0.9 -or $remainTimer.Elapsed.TotalSeconds -ge 5) {
            throw "Persistent installed-exe detection did not honor its bounded wait: $($remainTimer.Elapsed.TotalSeconds)s."
        }
        if (-not (Test-Path -LiteralPath $remainRoot)) {
            throw 'Sandbox must be retained when installed exe remains after uninstall.'
        }
        if (-not (Test-Path -LiteralPath $remainExe)) {
            throw 'Remaining-exe selftest fixture was deleted unexpectedly.'
        }
        if ($script:UninstallCompleted) {
            throw 'UninstallCompleted must stay false when installed exe remains.'
        }
        if (-not $script:RetainSandbox) { throw 'RetainSandbox should be set when installed exe remains.' }
        if (-not $script:CleanupFailure -or $script:CleanupFailure -notmatch 'still present') {
            throw "CleanupFailure should report remaining exe; got: $($script:CleanupFailure)"
        }
        if (-not (Test-Path -LiteralPath $remainMarker)) {
            throw 'Remaining-exe fake uninstaller should still have been invoked.'
        }
        Write-Report 'Failure cleanup retains sandbox when installed exe remains after uninstall.'

        # --- Owned process stop/wait failure retains sandbox (no false-green delete) ---
        $stopRoot = Join-Path $scratchRoot ('stop-' + [guid]::NewGuid().ToString('N'))
        $stopAppData = Join-Path $stopRoot 'AppData\Roaming'
        $stopLocal = Join-Path $stopRoot 'AppData\Local'
        $stopData = Join-Path $stopRoot 'OpenMusicData'
        $stopInstall = Join-Path $stopRoot 'OMS Install Dir'
        New-Item -ItemType Directory -Force -Path $stopAppData, $stopLocal, $stopData, $stopInstall | Out-Null
        $stopSandbox = [pscustomobject]@{
            Root         = $stopRoot
            AppData      = $stopAppData
            LocalAppData = $stopLocal
            DataDir      = $stopData
            InstallDir   = $stopInstall
            PortFile     = (Join-Path $stopData 'logs\port.txt')
        }
        $stopMarker = Join-Path $scratchRoot 'stop-uninstalled.marker'
        $stopUninstaller = Join-Path $stopInstall 'Uninstall.exe'
        Set-Content -LiteralPath (Join-Path $stopInstall $InstalledExeName) -Value 'FAKE' -Encoding ASCII
        New-FakeUninstallerExe -OutputPath $stopUninstaller -MarkerPath $stopMarker -ExitCode 0

        $script:SandboxRoot = $stopRoot
        $script:ActiveSandbox = $stopSandbox
        $script:InstallAttempted = $true
        $script:UninstallCompleted = $false
        $script:RetainSandbox = $false
        $script:CleanupFailure = $null
        # Stop-OwnedProcessTree refuses the current shell PID — models stop/wait failure.
        $script:LaunchedPid = $PID
        Complete-InstallerSmokeSandbox -HadFailure:$true -TimeoutSec 60
        if (-not (Test-Path -LiteralPath $stopRoot)) {
            throw 'Sandbox must be retained when owned process stop/wait fails.'
        }
        if (-not $script:RetainSandbox) { throw 'RetainSandbox should be set when process stop/wait fails.' }
        if (-not $script:CleanupFailure -or $script:CleanupFailure -notmatch 'stop/wait failed') {
            throw "CleanupFailure should report process stop/wait failure; got: $($script:CleanupFailure)"
        }
        if (Test-Path -LiteralPath $stopMarker) {
            throw 'Failure-path uninstall must not run after process stop/wait failure retained the sandbox.'
        }
        $script:LaunchedPid = $null
        Write-Report 'Failure cleanup retains sandbox when owned process stop/wait fails.'

        # Guard: uninstaller outside sandbox must be refused by path validation.
        $outside = Join-Path $scratchRoot 'outside-uninstaller'
        New-Item -ItemType Directory -Force -Path $outside | Out-Null
        $outsideUninstaller = Join-Path $outside 'Uninstall.exe'
        New-FakeUninstallerExe -OutputPath $outsideUninstaller -MarkerPath (Join-Path $outside 'x.marker') -ExitCode 0
        $blocked = $false
        try {
            Assert-PathInsideRoot -Root $failRoot -Target $outsideUninstaller | Out-Null
        }
        catch {
            $blocked = $true
        }
        if (-not $blocked) { throw 'Path guard failed to block out-of-sandbox uninstaller.' }
        Write-Report 'Out-of-sandbox uninstaller path blocked (expected).'
    }
    finally {
        if (Test-Path -LiteralPath $scratchRoot) {
            Assert-PathInsideRoot -Root $scratchRoot -Target $scratchRoot | Out-Null
            $scratchItem = Get-Item -LiteralPath $scratchRoot -Force
            if (($scratchItem.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0) {
                throw "Failure-cleanup test scratch must not be a reparse point: $scratchRoot"
            }
            Remove-SandboxTree -Root $scratchRoot -Target $scratchRoot
        }
        $script:SandboxRoot = $saved.SandboxRoot
        $script:ActiveSandbox = $saved.ActiveSandbox
        $script:InstallAttempted = $saved.InstallAttempted
        $script:UninstallCompleted = $saved.UninstallCompleted
        $script:RetainSandbox = $saved.RetainSandbox
        $script:CleanupFailure = $saved.CleanupFailure
        $script:LaunchedPid = $saved.LaunchedPid
    }
}

function Invoke-SelfTest {
    Write-Report 'Running smoke-installer -SelfTest (no NSIS binary required).'
    $uac = Get-UacStatus
    Write-Report ("UAC status: admin={0}; EnableLUA={1}; ConsentPromptBehaviorAdmin={2}" -f `
        $uac.CurrentUserIsAdmin, $uac.EnableLUA, $uac.ConsentPromptBehaviorAdmin)
    foreach ($note in $uac.Notes) { Write-Report "UAC note: $note" }

    $sandbox = New-QaSandbox
    $primaryError = $null
    try {
        if ($sandbox.InstallDir -notmatch ' ') {
            throw "Install dir must contain spaces for coverage: $($sandbox.InstallDir)"
        }
        Write-Report "Install dir with spaces: $($sandbox.InstallDir)"
        Invoke-PortFileLocationSelfTest -Sandbox $sandbox

        $installArgs = Get-NsisSilentInstallArgs -InstallDir $sandbox.InstallDir
        if ($installArgs -notmatch '/S') { throw 'Silent install args missing /S' }
        if ($installArgs -notlike "*/D=$($sandbox.InstallDir)") {
            throw "Silent install args missing /D= target: $installArgs"
        }
        Write-Report "NSIS silent install args ok: $installArgs"
        Write-Report ("NSIS silent uninstall args ok: {0}" -f (Get-NsisSilentUninstallArgs))

        Invoke-PathSafetySelfTest -Sandbox $sandbox
        Invoke-TransientLockHelperSelfTest
        Invoke-SandboxDeleteRetrySelfTest
        Invoke-OwnedMainWindowSelfTest

        # Simulate installed layout + persistence marker without a real installer.
        $fakeExe = Join-Path $sandbox.InstallDir $InstalledExeName
        Set-Content -LiteralPath $fakeExe -Value 'FAKE OMS EXE' -Encoding ASCII
        $fakeUninstall = Join-Path $sandbox.InstallDir 'Uninstall.exe'
        Set-Content -LiteralPath $fakeUninstall -Value 'FAKE UNINSTALLER' -Encoding ASCII
        $found = Find-InstalledExe -InstallDir $sandbox.InstallDir -ExeName $InstalledExeName
        if ($found -ne [System.IO.Path]::GetFullPath($fakeExe)) {
            throw "Find-InstalledExe failed: $found"
        }
        $marker = Join-Path $sandbox.DataDir 'qa-persistence-marker.txt'
        Set-Content -LiteralPath $marker -Value 'persist' -Encoding UTF8
        if (-not (Test-Path -LiteralPath $marker)) { throw 'Failed to create persistence marker.' }
        Write-Report 'Fake install layout + persistence marker ok.'

        Invoke-FailureCleanupSelfTest

        Write-Deferred 'Real NSIS silent install/uninstall and portable launch await Terra merge/build artifacts.'
        if (-not (Test-Path -LiteralPath $InstallerPath)) {
            Write-Deferred "Installer missing (expected pre-build): $InstallerPath"
        }
        if (-not (Test-Path -LiteralPath $PortablePath)) {
            Write-Deferred "Portable package missing (expected pre-build): $PortablePath"
        }
        Write-Report 'SELFTEST PASSED'
    }
    catch {
        $primaryError = $_
    }
    finally {
        # SelfTest does not perform a real install; only delete the TEMP QA sandbox.
        $script:InstallAttempted = $false
        $script:UninstallCompleted = $false
        if (-not $script:RetainSandbox -and $script:SandboxRoot) {
            try {
                Remove-SandboxTree -Root $script:SandboxRoot -Target $script:SandboxRoot
                $script:SandboxRoot = $null
                $script:ActiveSandbox = $null
            }
            catch {
                $script:CleanupFailure = "SelfTest sandbox delete failed: $($_.Exception.Message)"
                Write-Report $script:CleanupFailure
                $script:RetainSandbox = $true
            }
        }
    }
    if ($null -ne $primaryError) {
        throw $primaryError
    }
    if ($script:CleanupFailure) {
        throw $script:CleanupFailure
    }
    return 0
}

function Invoke-InstallerSmoke {
    $uac = Get-UacStatus
    Write-Report ("UAC status: admin={0}; EnableLUA={1}; ConsentPromptBehaviorAdmin={2}" -f `
        $uac.CurrentUserIsAdmin, $uac.EnableLUA, $uac.ConsentPromptBehaviorAdmin)
    foreach ($note in $uac.Notes) { Write-Report "UAC note: $note" }

    if (-not (Test-Path -LiteralPath $InstallerPath)) {
        throw "Installer not found: $InstallerPath"
    }
    $setupFull = [System.IO.Path]::GetFullPath($InstallerPath)
    $sandbox = New-QaSandbox
    $primaryError = $null
    try {
        if ($sandbox.InstallDir -notmatch ' ') {
            throw "Install dir must contain spaces: $($sandbox.InstallDir)"
        }
        $installedExe = Invoke-SilentInstall -SetupPath $setupFull -Sandbox $sandbox -TimeoutSec $TimeoutSec
        Invoke-InstalledExeProbe -ExeFullPath $installedExe -Sandbox $sandbox -TimeoutSec $TimeoutSec
        Invoke-SilentUninstall -Sandbox $sandbox -TimeoutSec $TimeoutSec

        if (-not $SkipPortable) {
            Invoke-PortableSmoke -PortableExe $PortablePath -Sandbox $sandbox -TimeoutSec $TimeoutSec
        }
        else {
            Write-Deferred 'Portable smoke skipped (-SkipPortable).'
        }

        Write-Report 'Installer smoke checks passed.'
    }
    catch {
        $primaryError = $_
    }
    finally {
        Complete-InstallerSmokeSandbox -HadFailure:($null -ne $primaryError) -TimeoutSec $TimeoutSec
    }
    if ($null -ne $primaryError) {
        if ($script:CleanupFailure) {
            Write-Report "Original error preserved; cleanup also failed: $($script:CleanupFailure)"
        }
        throw $primaryError
    }
    if ($script:CleanupFailure) {
        throw $script:CleanupFailure
    }
    return 0
}

function Show-Summary {
    param([int]$ExitCode)
    Write-Host ''
    Write-Host '=== smoke-installer summary ==='
    Write-Host "ExitCode: $ExitCode"
    Write-Host 'Tested:'
    foreach ($line in $script:Report) { Write-Host "  - $line" }
    Write-Host 'Deferred:'
    if ($script:Deferred.Count -eq 0) {
        Write-Host '  - (none)'
    }
    else {
        foreach ($line in $script:Deferred) { Write-Host "  - $line" }
    }
}

$exitCode = 1
try {
    if ($SelfTest) {
        $exitCode = Invoke-SelfTest
    }
    else {
        $exitCode = Invoke-InstallerSmoke
    }
}
catch {
    Write-Host "FAIL: $($_.Exception.Message)" -ForegroundColor Red
    if ($_.Exception.Message -match 'UAC|elevation|740|1223') {
        Write-Host 'BLOCKER: environment UAC/elevation prevented per-user silent install/uninstall.' -ForegroundColor Yellow
    }
    $exitCode = 1
}
finally {
    if ($null -ne $script:LaunchedPid) {
        try { Stop-OwnedProcessTree -ProcessId $script:LaunchedPid } catch { }
        $script:LaunchedPid = $null
    }
    if ($script:SandboxRoot -and -not $script:RetainSandbox) {
        try {
            Remove-SandboxTree -Root $script:SandboxRoot -Target $script:SandboxRoot
            $script:SandboxRoot = $null
            $script:ActiveSandbox = $null
        }
        catch {
            $msg = "Final sandbox delete failed: $($_.Exception.Message)"
            Write-Report $msg
            $script:RetainSandbox = $true
            if (-not $script:CleanupFailure) { $script:CleanupFailure = $msg }
            if ($exitCode -eq 0) { $exitCode = 1 }
        }
    }
    elseif ($script:RetainSandbox -and $script:SandboxRoot) {
        Write-Report "Sandbox retained at: $($script:SandboxRoot)"
        if ($exitCode -eq 0 -and $script:CleanupFailure) { $exitCode = 1 }
    }
    Show-Summary -ExitCode $exitCode
}

exit $exitCode
