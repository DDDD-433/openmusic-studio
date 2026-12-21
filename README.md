# OpenMusic Studio

A local-first music workstation. The default mock mode synthesizes a WAV without model weights or a GPU. ACE-Step mode connects to a separately installed local server for real generation. No account, cloud service or telemetry is used.

## Windows 1.0.0 build

The Windows x64 release includes an unsigned installer and portable executable. The November 24, 2026 live QA run used the unpacked build with a separately running local ACE-Step server. It generated a 15-second track, verified playback and WAV export, switched takes, and checked that the project persisted after relaunch. The default mock backend does not run the music model. The live QA result does not cover every model or the installer workflow. macOS and Linux release builds have not been verified.

See the [release notes](docs/RELEASE-1.0.0.md) and [QA report](docs/QA-1.0.0.md) for build provenance and limits.

## Requirements

Python 3.11–3.12, `uv`, Node.js 20+, and pnpm. FFmpeg is optional and is not needed for WAV export.

## Run

```sh
uv sync
pnpm install
pnpm dev
```

Open the local Vite URL printed in the terminal. The API listens on `127.0.0.1:8000`; Vite proxies `/api` locally. Data defaults to the platform-specific OpenMusicStudio user data directory; set `OPENMUSIC_DATA_DIR` to choose another directory.

## Verify

```sh
uv run pytest -q
uv run ruff check .
pnpm -r build
pnpm --filter web test
pnpm --filter web test:acestep
pnpm --filter web test:acestep-fake
```

The Playwright smoke test starts both servers using an isolated `storage/playwright` directory and requires a locally installed Playwright Chromium browser. Stop any existing servers on ports 5173 and 8000 before running the browser tests; the fake-server test also uses port 18081. The registry is metadata, not installed models. The eight license snapshot files are marked placeholders, not full upstream licenses. Replace and verify them against the exact checkpoints before shipping weights; incomplete snapshots cannot be accepted.

## ACE-Step

To connect a separately installed local ACE-Step server, see [ACE-Step setup](docs/ACE-STEP.md). Select `OPENMUSIC_MUSIC_BACKEND=acestep` explicitly; there is no automatic mock fallback.
