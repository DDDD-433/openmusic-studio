# OpenMusic Studio

A local-first music workstation. The default mock mode synthesizes a WAV without model weights or a GPU. ACE-Step mode connects to a separately installed local server for real generation. No account, cloud service or telemetry is used.

## Windows 1.0.0 build

The Windows x64 release includes an unsigned installer and portable executable. The November 24, 2026 live QA run used the unpacked build with a separately running local ACE-Step server. It generated a 15-second track, verified playback and WAV export, switched takes, and checked that the project persisted after relaunch. The default mock backend does not run the music model. The live QA result does not cover every model or the installer workflow. macOS and Linux release builds have not been verified.

See the [release notes](docs/RELEASE-1.0.0.md) and [QA report](docs/QA-1.0.0.md) for build provenance and limits.

## Try it on Windows without a GPU or model download

From PowerShell, with Git, Python 3.11–3.12, `uv`, Node.js 22, and pnpm 10.15.1:

```powershell
git clone https://github.com/DDDD-433/openmusic-studio.git
cd openmusic-studio
uv sync --frozen
pnpm install --frozen-lockfile --ignore-scripts
$env:OPENMUSIC_MUSIC_BACKEND = 'mock'
$env:OPENMUSIC_DATA_DIR = Join-Path ([IO.Path]::GetTempPath()) ("openmusic-demo-" + [guid]::NewGuid())
pnpm dev
```

Open the Vite URL printed in the terminal (usually `http://127.0.0.1:5173`). The API must be able to bind to `127.0.0.1:8000` first. If either port is already in use, stop the conflicting development server only if it is yours, then retry.

1. On an empty workspace, choose **Create demo project**. This creates a local project and loads an editable prompt for one 10-second instrumental take. It does not start generation.
2. Edit the prompt if you want, then select **Generate song**.
3. Play **Version 1**. Select **New version**, switch back to the original, and choose **Export → WAV**.

This is a workflow demo: mock mode writes a synthetic WAV, not a real AI-generated song. Its data directory is separate from any existing OpenMusic work. Initial dependency installation uses the network; the mock workflow does not need a model server. For a real track, install [the separate local ACE-Step backend](docs/ACE-STEP.md) and enable it explicitly. Desktop packaging is separate; see [the release notes](docs/RELEASE-1.0.0.md).

### Reproduce the smoke check

```powershell
uv run --frozen pytest -q apps/api/tests/test_api.py::test_loop_export_and_versions
pnpm --filter web build
pnpm --filter web exec playwright install chromium
pnpm --filter web exec playwright test smoke.spec.ts --grep "local mock" --workers=1
```

The browser test starts its own servers, so first stop `pnpm dev` if you ran it above. The Windows source checkout was tested with Node 22 and Python 3.12: the API test, web build, and browser flow for generating, playing, switching versions, and exporting a WAV passed. These checks did not rerun real ACE-Step or exercise the Windows installer.

## Verify

```sh
uv run pytest -q
uv run ruff check .
pnpm -r build
pnpm --filter web test
pnpm --filter web test:acestep
pnpm --filter web test:acestep-fake
```

The Playwright smoke test starts both servers using an isolated `storage/playwright` directory and requires a locally installed Playwright Chromium browser. Stop any existing servers on ports 5173 and 8000 before running the browser tests; the fake-server test also uses port 18081. The registry is metadata, not installed models. Some model license snapshots are incomplete. Verify each snapshot against its exact checkpoint before distributing weights; the app rejects incomplete snapshots where acceptance is required.

## ACE-Step

To connect a separately installed local ACE-Step server, see [ACE-Step setup](docs/ACE-STEP.md). Select `OPENMUSIC_MUSIC_BACKEND=acestep` explicitly; there is no automatic mock fallback.
