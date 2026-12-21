$ErrorActionPreference = 'Stop'
uv sync
if ($LASTEXITCODE) { exit $LASTEXITCODE }
pnpm install
if ($LASTEXITCODE) { exit $LASTEXITCODE }
uv run pytest -q
if ($LASTEXITCODE) { exit $LASTEXITCODE }
uv run ruff check .
if ($LASTEXITCODE) { exit $LASTEXITCODE }
pnpm -r build
if ($LASTEXITCODE) { exit $LASTEXITCODE }
pnpm --filter web test
if ($LASTEXITCODE) { exit $LASTEXITCODE }
pnpm --filter web test:acestep
if ($LASTEXITCODE) { exit $LASTEXITCODE }
pnpm --filter web test:acestep-fake
if ($LASTEXITCODE) { exit $LASTEXITCODE }
