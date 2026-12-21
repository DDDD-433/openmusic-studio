#Requires -Version 5.1
<#
.SYNOPSIS
  Safe Windows smoke test for the packaged OpenMusic Studio desktop executable.

.DESCRIPTION
  Isolates APPDATA, LOCALAPPDATA, and OPENMUSIC_DATA_DIR under a unique temp sandbox.
  Launches the packaged exe, waits for a main window, reads the sidecar port file,
  checks GET /api/health, then stops only the launched process tree.

  Use -SelfTest to exercise sandbox/path/stale-port/health helpers without a real build.
  Real packaged-exe smoke is deferred until Terra merges/builds produce the binary.
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory = $false)]
    [string]$ExePath,

    [int]$TimeoutSec = 90,

    [int]$HealthPollMs = 500,

    [switch]$SelfTest
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

if (-not $PSBoundParameters.ContainsKey('ExePath')) {
    $ExePath = Join-Path (Split-Path -Parent $PSScriptRoot) 'dist\win-unpacked\OpenMusic Studio.exe'
}

$script:Report = [System.Collections.Generic.List[string]]::new()
$script:Deferred = [System.Collections.Generic.List[string]]::new()
$script:SandboxRoot = $null
$script:LaunchedPid = $null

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
    # Windows often keeps Chromium LevelDB/journal files locked briefly after process exit.
    return [bool](
        $msg -match 'being used by another process' -or
        $msg -match 'Access is denied' -or
        $msg -match 'cannot access the file' -or
        $msg -match 'The process cannot access' -or
        $msg -match 'used by another process'
    )
}

function Remove-SandboxTree {
    param(
        [Parameter(Mandatory = $true)][string]$Root,
        [Parameter(Mandatory = $true)][string]$Target,
        [int]$Retries = 10,
        [int]$DelayMs = 200
    )
    $safe = Assert-PathInsideRoot -Root $Root -Target $Target
    $attempt = 0
    while ($true) {
        if (-not (Test-Path -LiteralPath $safe)) { return }
        try {
            Remove-Item -LiteralPath $safe -Recurse -Force -ErrorAction Stop
            return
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
    $root = Join-Path $env:TEMP "oms-qa-desktop-$id"
    $appData = Join-Path $root 'AppData\Roaming'
    $localAppData = Join-Path $root 'AppData\Local'
    $dataDir = Join-Path $root 'OpenMusicData'
    # Start-IsolatedExe sets OPENMUSIC_DATA_DIR=$dataDir, so the app writes port.txt there.
    $portFile = Resolve-OpenMusicPortFile -DataDir $dataDir -AppData $appData
    $logs = Split-Path -Parent $portFile
    New-Item -ItemType Directory -Force -Path $appData, $localAppData, $dataDir, $logs | Out-Null
    $script:SandboxRoot = $root
    [pscustomobject]@{
        Root         = $root
        AppData      = $appData
        LocalAppData = $localAppData
        DataDir      = $dataDir
        PortFile     = $portFile
    }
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

function Test-HealthEndpoint {
    param([Parameter(Mandatory = $true)][int]$Port)
    $uri = "http://127.0.0.1:$Port/api/health"
    # HttpWebRequest with Proxy=$null avoids PS 5.1 IE-proxy failures on loopback.
    $request = [System.Net.HttpWebRequest]::Create($uri)
    $request.Method = 'GET'
    $request.Proxy = $null
    # In acestep mode /api/health probes ACE-Step first (~2-3 s on Windows when it is not running).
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

function Get-FreeLoopbackPort {
    $tcp = New-Object System.Net.Sockets.TcpListener ([System.Net.IPAddress]::Loopback, 0)
    $tcp.Start()
    try {
        return [int]$tcp.LocalEndpoint.Port
    }
    finally {
        $tcp.Stop()
    }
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

function Clear-StalePortFile {
    param(
        [Parameter(Mandatory = $true)][string]$Root,
        [Parameter(Mandatory = $true)][string]$PortFile
    )
    $state = Get-SidecarPortState -PortFile $PortFile
    if (-not $state.Exists) { return $state }
    if ($state.Stale) {
        Write-Report "Removing stale port file ($($state.Reason)): $PortFile"
        Assert-PathInsideRoot -Root $Root -Target $PortFile | Out-Null
        Remove-Item -LiteralPath $PortFile -Force -ErrorAction Stop
        return (Get-SidecarPortState -PortFile $PortFile)
    }
    throw "Port file already has a healthy listener on port $($state.Port); refusing to disturb a running app."
}

function Start-IsolatedExe {
    param(
        [Parameter(Mandatory = $true)][string]$FilePath,
        [Parameter(Mandatory = $true)]$Sandbox,
        [string]$Arguments = '',
        [switch]$Hidden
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
        $windowStyle = if ($Hidden) { 'Hidden' } else { 'Normal' }
        $startArgs = @{
            FilePath     = $FilePath
            PassThru     = $true
            WindowStyle  = $windowStyle
            ErrorAction  = 'Stop'
        }
        if ($Arguments) { $startArgs.ArgumentList = $Arguments }
        $proc = Start-Process @startArgs
        if ($null -eq $proc) { throw "Start-Process returned null for '$FilePath'." }
        $script:LaunchedPid = [int]$proc.Id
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

function Wait-MainWindow {
    param(
        [Parameter(Mandatory = $true)][System.Diagnostics.Process]$Process,
        [Parameter(Mandatory = $true)][int]$TimeoutSec
    )
    $deadline = (Get-Date).AddSeconds($TimeoutSec)
    while ((Get-Date) -lt $deadline) {
        $Process.Refresh()
        if ($Process.HasExited) {
            throw "Process pid=$($Process.Id) exited early with code $($Process.ExitCode)."
        }
        if ($Process.MainWindowHandle -ne [IntPtr]::Zero) {
            Write-Report "Main window detected for pid=$($Process.Id) title='$($Process.MainWindowTitle)'."
            return
        }
        Start-Sleep -Milliseconds 250
    }
    throw "No main window within ${TimeoutSec}s for pid=$($Process.Id)."
}

function Wait-HealthySidecar {
    param(
        [Parameter(Mandatory = $true)][string]$PortFile,
        [Parameter(Mandatory = $true)][int]$TimeoutSec,
        [Parameter(Mandatory = $true)][int]$PollMs
    )
    $deadline = (Get-Date).AddSeconds($TimeoutSec)
    $last = $null
    while ((Get-Date) -lt $deadline) {
        $last = Get-SidecarPortState -PortFile $PortFile
        if ($last.Exists -and -not $last.Stale) {
            Write-Report "Sidecar health ok on port $($last.Port)."
            return $last
        }
        Start-Sleep -Milliseconds $PollMs
    }
    $detail = if ($null -ne $last) { "$($last.Reason)" } else { 'unknown' }
    throw "Timed out waiting for healthy sidecar port file '$PortFile' ($detail)."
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

function Invoke-PathSafetySelfTest {
    param([Parameter(Mandatory = $true)]$Sandbox)
    $outside = Join-Path $env:TEMP "oms-qa-should-not-delete-$([guid]::NewGuid().ToString('N'))"
    New-Item -ItemType Directory -Force -Path $outside | Out-Null
    try {
        $failed = $false
        try {
            Remove-SandboxTree -Root $Sandbox.Root -Target $outside
            $failed = $true
        }
        catch {
            Write-Report "Path guard blocked out-of-sandbox delete (expected)."
        }
        if ($failed) { throw 'Path guard failed to block out-of-sandbox delete.' }
        if (-not (Test-Path -LiteralPath $outside)) {
            throw 'Out-of-sandbox path was deleted; aborting.'
        }
    }
    finally {
        Remove-Item -LiteralPath $outside -Force -ErrorAction SilentlyContinue
    }
}

function Invoke-StalePortSelfTest {
    param([Parameter(Mandatory = $true)]$Sandbox)
    Set-Content -LiteralPath $Sandbox.PortFile -Value '59999' -Encoding ASCII
    $state = Get-SidecarPortState -PortFile $Sandbox.PortFile
    if (-not $state.Stale) { throw 'Expected stale port detection for unused port 59999.' }
    $null = Clear-StalePortFile -Root $Sandbox.Root -PortFile $Sandbox.PortFile
    if (Test-Path -LiteralPath $Sandbox.PortFile) {
        throw 'Stale port file was not removed.'
    }
    Write-Report 'Stale port file detection/cleanup ok.'
}

function Invoke-FakeHealthSelfTest {
    param([Parameter(Mandatory = $true)]$Sandbox)
    $port = Get-FreeLoopbackPort
    $portFile = $Sandbox.PortFile
    $stopFile = Join-Path $Sandbox.Root 'fake-health.stop'
    $errFile = Join-Path $Sandbox.Root 'fake-health.err'
    foreach ($sentinel in @($stopFile, $errFile)) {
        if (Test-Path -LiteralPath $sentinel) {
            Assert-PathInsideRoot -Root $Sandbox.Root -Target $sentinel | Out-Null
            Remove-Item -LiteralPath $sentinel -Force -ErrorAction SilentlyContinue
        }
    }

    # Write helper under sandbox and launch with -File so JSON quotes are not stripped by -Command.
    $helperPath = Join-Path $Sandbox.Root 'fake-health-listener.ps1'
    Assert-PathInsideRoot -Root $Sandbox.Root -Target $helperPath | Out-Null
    $helperLines = @(
        'param(',
        '  [Parameter(Mandatory = $true)][int]$Port,',
        '  [Parameter(Mandatory = $true)][string]$PortFile,',
        '  [Parameter(Mandatory = $true)][string]$StopFile,',
        '  [Parameter(Mandatory = $true)][string]$ErrFile,',
        '  [int]$ListenTimeoutSec = 45',
        ')',
        '$ErrorActionPreference = ''Stop''',
        'try {',
        '  $listener = New-Object System.Net.HttpListener',
        '  $listener.Prefixes.Add("http://127.0.0.1:$Port/")',
        '  $listener.Start()',
        '  Set-Content -LiteralPath $PortFile -Value "$Port" -Encoding ASCII',
        '  $deadline = (Get-Date).AddSeconds($ListenTimeoutSec)',
        '  while (((Get-Date) -lt $deadline) -and -not (Test-Path -LiteralPath $StopFile)) {',
        '    $iar = $listener.BeginGetContext($null, $null)',
        '    while (-not $iar.IsCompleted -and ((Get-Date) -lt $deadline) -and -not (Test-Path -LiteralPath $StopFile)) {',
        '      Start-Sleep -Milliseconds 50',
        '    }',
        '    if (-not $iar.IsCompleted) { break }',
        '    $ctx = $listener.EndGetContext($iar)',
        '    if ($ctx.Request.Url.AbsolutePath -eq ''/api/health'') {',
        '      $body = ''{"status":"ok","version":"1.0.0","backends":{"music":"mock"}}''',
        '      $buf = [System.Text.Encoding]::UTF8.GetBytes($body)',
        '      $ctx.Response.StatusCode = 200',
        '      $ctx.Response.ContentType = ''application/json''',
        '      $ctx.Response.ContentLength64 = $buf.Length',
        '      $ctx.Response.OutputStream.Write($buf, 0, $buf.Length)',
        '    } else {',
        '      $ctx.Response.StatusCode = 404',
        '    }',
        '    $ctx.Response.Close()',
        '  }',
        '  if ($listener.IsListening) { $listener.Stop() }',
        '  $listener.Close()',
        '} catch {',
        '  Set-Content -LiteralPath $ErrFile -Value $_.Exception.Message -Encoding UTF8',
        '  exit 1',
        '}'
    )
    Set-Content -LiteralPath $helperPath -Value $helperLines -Encoding ASCII

    $proc = Start-Process -FilePath 'powershell.exe' `
        -ArgumentList @(
            '-NoProfile',
            '-File', $helperPath,
            '-Port', "$port",
            '-PortFile', $portFile,
            '-StopFile', $stopFile,
            '-ErrFile', $errFile,
            '-ListenTimeoutSec', '45'
        ) `
        -PassThru -WindowStyle Hidden
    if ($null -eq $proc) { throw 'Failed to start fake health listener process.' }
    $script:LaunchedPid = [int]$proc.Id

    try {
        $readyDeadline = (Get-Date).AddSeconds(15)
        while ((Get-Date) -lt $readyDeadline) {
            $proc.Refresh()
            if (Test-Path -LiteralPath $errFile) {
                throw "Fake health listener failed: $((Get-Content -LiteralPath $errFile -Raw).Trim())"
            }
            if ($proc.HasExited) {
                $detail = if (Test-Path -LiteralPath $errFile) {
                    (Get-Content -LiteralPath $errFile -Raw).Trim()
                } else {
                    "exit $($proc.ExitCode)"
                }
                throw "Fake health listener exited early: $detail"
            }
            if (Test-Path -LiteralPath $portFile) { break }
            Start-Sleep -Milliseconds 100
        }
        if (-not (Test-Path -LiteralPath $portFile)) {
            throw 'Fake health listener did not write port file within 15s.'
        }

        $state = Wait-HealthySidecar -PortFile $portFile -TimeoutSec 15 -PollMs 200
        if ($state.Port -ne $port) { throw "Unexpected port $($state.Port)" }
        Write-Report 'Fake /api/health listener self-test ok.'
    }
    finally {
        Assert-PathInsideRoot -Root $Sandbox.Root -Target $stopFile | Out-Null
        Set-Content -LiteralPath $stopFile -Value '1' -Encoding ASCII
        $stopDeadline = (Get-Date).AddSeconds(5)
        while ((Get-Date) -lt $stopDeadline) {
            $proc.Refresh()
            if ($proc.HasExited) { break }
            Start-Sleep -Milliseconds 100
        }
        $proc.Refresh()
        if (-not $proc.HasExited) {
            Stop-OwnedProcessTree -ProcessId $proc.Id
        }
        $script:LaunchedPid = $null
        # Helper/stop/err files live under sandbox; outer SelfTest finally removes the sandbox tree.
    }
}

function Invoke-ProcessTreeSelfTest {
    $child = Start-Process -FilePath 'powershell.exe' -ArgumentList @('-NoProfile', '-Command', 'Start-Sleep -Seconds 30') -PassThru -WindowStyle Hidden
    try {
        $script:LaunchedPid = [int]$child.Id
        Start-Sleep -Milliseconds 300
        Stop-OwnedProcessTree -ProcessId $child.Id
        $still = Get-Process -Id $child.Id -ErrorAction SilentlyContinue
        if ($null -ne $still) { throw "Failed to stop owned test process pid=$($child.Id)" }
        Write-Report 'Owned process-tree cleanup self-test ok.'
    }
    finally {
        if (-not $child.HasExited) {
            Stop-Process -Id $child.Id -Force -ErrorAction SilentlyContinue
        }
        $script:LaunchedPid = $null
    }
}

function Invoke-SandboxCleanupRetrySelfTest {
    param([Parameter(Mandatory = $true)]$Sandbox)
    $dir = Join-Path $Sandbox.Root 'lock-retry-test'
    Assert-PathInsideRoot -Root $Sandbox.Root -Target $dir | Out-Null
    New-Item -ItemType Directory -Force -Path $dir | Out-Null
    $lockFile = Join-Path $dir 'journal.baj'
    Set-Content -LiteralPath $lockFile -Value 'lock-probe' -Encoding ASCII

    $holdMs = 600
    $helperPath = Join-Path $Sandbox.Root 'hold-journal-lock.ps1'
    Assert-PathInsideRoot -Root $Sandbox.Root -Target $helperPath | Out-Null
    $helperLines = @(
        'param(',
        '  [Parameter(Mandatory = $true)][string]$Path,',
        '  [Parameter(Mandatory = $true)][int]$HoldMs',
        ')',
        '$ErrorActionPreference = ''Stop''',
        '$fs = [System.IO.File]::Open($Path, [System.IO.FileMode]::Open, [System.IO.FileAccess]::Read, [System.IO.FileShare]::None)',
        'try { Start-Sleep -Milliseconds $HoldMs } finally { $fs.Close() }'
    )
    Set-Content -LiteralPath $helperPath -Value $helperLines -Encoding ASCII

    $locker = Start-Process -FilePath 'powershell.exe' `
        -ArgumentList @('-NoProfile', '-File', $helperPath, '-Path', $lockFile, '-HoldMs', "$holdMs") `
        -PassThru -WindowStyle Hidden
    if ($null -eq $locker) { throw 'Failed to start journal lock holder process.' }
    try {
        Start-Sleep -Milliseconds 150
        $locker.Refresh()
        if ($locker.HasExited) {
            throw "Journal lock holder exited early with code $($locker.ExitCode)."
        }
        # Bounded retries should outlast the brief exclusive lock, then remove only this subtree.
        Remove-SandboxTree -Root $Sandbox.Root -Target $dir -Retries 15 -DelayMs 100
        if (Test-Path -LiteralPath $dir) {
            throw 'Sandbox lock-retry cleanup left the locked subtree behind.'
        }
        Write-Report 'Sandbox transient-lock retry cleanup self-test ok.'
    }
    finally {
        $locker.Refresh()
        if (-not $locker.HasExited) {
            Stop-Process -Id $locker.Id -Force -ErrorAction SilentlyContinue
            Wait-OwnedProcessesExit -ProcessIds @([int]$locker.Id) -TimeoutSec 5
        }
        if (Test-Path -LiteralPath $dir) {
            Remove-SandboxTree -Root $Sandbox.Root -Target $dir -Retries 15 -DelayMs 100
        }
        if (Test-Path -LiteralPath $helperPath) {
            Assert-PathInsideRoot -Root $Sandbox.Root -Target $helperPath | Out-Null
            Remove-Item -LiteralPath $helperPath -Force -ErrorAction SilentlyContinue
        }
    }
}

function Invoke-SelfTest {
    Write-Report 'Running smoke-desktop -SelfTest (no packaged binary required).'
    $sandbox = New-QaSandbox
    try {
        Invoke-PathSafetySelfTest -Sandbox $sandbox
        Invoke-PortFileLocationSelfTest -Sandbox $sandbox
        Invoke-StalePortSelfTest -Sandbox $sandbox
        Invoke-FakeHealthSelfTest -Sandbox $sandbox
        Invoke-ProcessTreeSelfTest
        Invoke-SandboxCleanupRetrySelfTest -Sandbox $sandbox
        Write-Deferred 'Real packaged exe launch/window/health smoke awaits Terra merge/build artifacts.'
        Write-Report 'SELFTEST PASSED'
        return 0
    }
    finally {
        if ($script:SandboxRoot) {
            Remove-SandboxTree -Root $script:SandboxRoot -Target $script:SandboxRoot
            $script:SandboxRoot = $null
        }
    }
}

function Invoke-DesktopSmoke {
    if (-not (Test-Path -LiteralPath $ExePath)) {
        throw "Desktop executable not found: $ExePath"
    }
    $exeFull = [System.IO.Path]::GetFullPath($ExePath)
    Write-Report "Using desktop exe: $exeFull"
    $sandbox = New-QaSandbox
    $proc = $null
    try {
        $null = Clear-StalePortFile -Root $sandbox.Root -PortFile $sandbox.PortFile
        Write-Report "Sandbox APPDATA=$($sandbox.AppData)"
        Write-Report "Sandbox LOCALAPPDATA=$($sandbox.LocalAppData)"
        Write-Report "Sandbox OPENMUSIC_DATA_DIR=$($sandbox.DataDir)"

        $proc = Start-IsolatedExe -FilePath $exeFull -Sandbox $sandbox
        Write-Report "Launched pid=$($proc.Id)"
        Wait-MainWindow -Process $proc -TimeoutSec $TimeoutSec
        $null = Wait-HealthySidecar -PortFile $sandbox.PortFile -TimeoutSec $TimeoutSec -PollMs $HealthPollMs
        Write-Report 'Desktop smoke checks passed.'
        return 0
    }
    finally {
        if ($null -ne $script:LaunchedPid) {
            Stop-OwnedProcessTree -ProcessId $script:LaunchedPid
            $script:LaunchedPid = $null
        }
        elseif ($null -ne $proc -and -not $proc.HasExited) {
            Stop-OwnedProcessTree -ProcessId $proc.Id
        }
        if ($script:SandboxRoot) {
            Remove-SandboxTree -Root $script:SandboxRoot -Target $script:SandboxRoot
            $script:SandboxRoot = $null
        }
    }
}

function Show-Summary {
    param([int]$ExitCode)
    Write-Host ''
    Write-Host '=== smoke-desktop summary ==='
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
        $exitCode = Invoke-DesktopSmoke
    }
}
catch {
    Write-Host "FAIL: $($_.Exception.Message)" -ForegroundColor Red
    $exitCode = 1
}
finally {
    if ($null -ne $script:LaunchedPid) {
        try { Stop-OwnedProcessTree -ProcessId $script:LaunchedPid } catch { }
        $script:LaunchedPid = $null
    }
    if ($script:SandboxRoot) {
        try {
            Remove-SandboxTree -Root $script:SandboxRoot -Target $script:SandboxRoot
            $script:SandboxRoot = $null
        }
        catch {
            Write-Host "FAIL: sandbox cleanup: $($_.Exception.Message)" -ForegroundColor Red
            if ($exitCode -eq 0) { $exitCode = 1 }
        }
    }
    Show-Summary -ExitCode $exitCode
}

exit $exitCode
