# Windows sidecar build

The API sidecar is built by PyInstaller from `packaging/openmusic-api.spec` after the web app is built. Run these commands in the repository root after the shared PyInstaller dependency and T-101 backend entry point have been integrated:

```powershell
uv sync
pnpm --filter web build
uv run pyinstaller --noconfirm --clean --distpath dist-api --workpath build/pyinstaller packaging/openmusic-api.spec
powershell -ExecutionPolicy Bypass -File scripts/smoke-sidecar.ps1
```

The one-file, no-console executable is `dist-api/openmusic-api.exe`. The spec includes the built web app and the existing registry plus license placeholder files. These are metadata; model weights, ACE-Step's environment, and unrelated developer tools are not included. The app resolves its writable data under the normal user data directory, not in the extracted bundle. Python and Electron packaging are platform-specific: rebuilding a sidecar for macOS requires running the corresponding PyInstaller build on macOS.

The smoke script starts a separate process with a unique temporary data directory and a free loopback port. It checks health, the web entry point, the registry, and an SPA deep link, then stops that process tree. It does not contact ACE-Step or download anything. The complete packaged and installer tests are separate release checks.
