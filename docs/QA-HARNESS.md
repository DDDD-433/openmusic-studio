# QA Harness — Desktop & NSIS installer (T-106)

Windows smoke automation for the packaged desktop app and NSIS installer. Scripts are native PowerShell only, isolate user data under a unique temp sandbox, and return nonzero on failure.

## Scope

| Script | Purpose |
|---|---|
| `scripts/smoke-desktop.ps1` | Launch packaged desktop exe, check main window, sidecar port + `/api/health`, owned process-tree cleanup |
| `scripts/smoke-installer.ps1` | Per-user silent NSIS install/uninstall to a temp path with spaces; verify exe + data persistence; optional portable probe |

Related but **out of scope** for T-106: `scripts/smoke-sidecar.ps1` (T-102).

## Safety rules

- Sandbox root: `%TEMP%\oms-qa-desktop-<guid>` or `%TEMP%\oms-qa-installer-<guid>`
- Child processes inherit overridden `APPDATA`, `LOCALAPPDATA`, and `OPENMUSIC_DATA_DIR` pointing inside that sandbox
- Recursive delete/move runs only after the target absolute path is verified to stay under the sandbox root
- Only the launched process tree is stopped; unrelated apps are never terminated by name
- Real user `%APPDATA%\OpenMusicStudio` is never used as a cleanup target
- Stale `port.txt` (present but no healthy listener) is removed inside the sandbox only; a healthy pre-existing listener aborts instead of disturbing a running app
- Installer smoke does not request elevation; UAC/elevation failures are reported as blockers

## Assumed interfaces

- Desktop / installed exe: packaged `OpenMusicStudio.exe` (override with `-ExePath` / install layout discovery)
- Sidecar port file: `%APPDATA%\OpenMusicStudio\logs\port.txt` (sandbox `APPDATA`)
- Health: `GET http://127.0.0.1:<port>/api/health` → JSON `status: "ok"`
- NSIS installer default: `dist/OpenMusicStudio-Setup-0.1.0.exe`
- Portable default: `dist/OpenMusicStudio-0.1.0-portable.exe`
- Silent install: `/S /D=<dir>` (`/D=` last, unquoted path; dir contains spaces)
- Silent uninstall: `Uninstall.exe /S`

## Commands

Parser check (no launch):

```powershell
$errors = $null
$null = [System.Management.Automation.Language.Parser]::ParseFile(
  "$PWD\scripts\smoke-desktop.ps1", [ref]$null, [ref]$errors)
if ($errors) { $errors; exit 1 }
$null = [System.Management.Automation.Language.Parser]::ParseFile(
  "$PWD\scripts\smoke-installer.ps1", [ref]$null, [ref]$errors)
if ($errors) { $errors; exit 1 }
```

Self-tests without build artifacts:

```powershell
powershell -NoProfile -File .\scripts\smoke-desktop.ps1 -SelfTest
powershell -NoProfile -File .\scripts\smoke-installer.ps1 -SelfTest
```

Real smoke (after Terra merges/builds produce binaries):

```powershell
powershell -NoProfile -File .\scripts\smoke-desktop.ps1 -ExePath .\dist\OpenMusicStudio.exe
powershell -NoProfile -File .\scripts\smoke-installer.ps1
powershell -NoProfile -File .\scripts\smoke-installer.ps1 -SkipPortable
```

## Tested vs deferred

**Tested by `-SelfTest` now**

- PowerShell parseability of both scripts
- Sandbox creation and path-guard refusal for out-of-sandbox delete/move
- Stale `port.txt` detection/cleanup (desktop)
- Fake `/api/health` listener + port-file polling (desktop)
- Owned process-tree stop (desktop)
- NSIS silent argument construction for paths with spaces
- UAC status reporting (admin / EnableLUA notes)
- Fake install layout discovery + data-dir persistence marker (installer)

**Deferred until artifacts exist**

- Real packaged exe main-window + live sidecar health smoke
- Real per-user NSIS silent install/uninstall
- Real portable package launch
- End-to-end install → data persist → uninstall against `dist/OpenMusicStudio-Setup-0.1.0.exe`

Missing binaries in non-`-SelfTest` mode fail nonzero (no hypothetical success).

## Exit behavior

- `0` — all executed checks passed
- nonzero — failure, missing required binary (non-selftest), health/window timeout, unsafe path attempt, or UAC/elevation block

Each script prints a summary of what was actually tested and what was deferred.
