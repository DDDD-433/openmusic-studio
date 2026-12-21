# PyInstaller spec: one-file Windows API sidecar. Run from repository root.
# The generated build folder and executable never contain model weights.
from pathlib import Path

from PyInstaller.utils.hooks import collect_submodules

root = Path(SPECPATH).resolve().parent
web = root / "apps" / "web" / "dist"
models = root / "models"
entry = root / "apps" / "api" / "src" / "openmusic" / "__main__.py"
if not web.joinpath("index.html").is_file():
    raise SystemExit("Web build missing. Run scripts/build-web.ps1 before building the sidecar.")
if not entry.is_file():
    raise SystemExit("Backend entry point missing: apps/api/src/openmusic/__main__.py")
if not models.joinpath("registry.json").is_file():
    raise SystemExit("Model registry is missing.")

hiddenimports = []
for package in ("uvicorn", "sqlmodel", "pydantic", "platformdirs"):
    hiddenimports.extend(collect_submodules(package))

analysis = Analysis(
    [str(entry)],
    pathex=[str(root / "apps" / "api" / "src")],
    binaries=[],
    datas=[(str(web), "web"), (str(models / "registry.json"), "models")]
    + [(str(path), "models/licenses") for path in (models / "licenses").glob("*.txt")]
    + (
        [(str(models / "licenses" / "licenses.json"), "models/licenses")]
        if (models / "licenses" / "licenses.json").is_file()
        else []
    ),
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[
        "pytest", "_pytest", "ruff", "pyinstaller", "PyInstaller",
        "setuptools", "pygments",
        "pydantic.v1._hypothesis_plugin", "platformdirs.pytest_plugin",
        "torch", "torchaudio", "torchvision", "tensorflow", "numpy", "scipy",
        "matplotlib", "pandas", "IPython", "jupyter", "notebook", "tkinter",
        "uvicorn.workers", "gunicorn", "uvloop", "httptools",
    ],
    noarchive=False,
)
# Trim unused opentelemetry dist-info metadata (<200 KB) per PERF-DEBLOAT-REVIEW.md.
analysis.datas = [d for d in analysis.datas if "opentelemetry" not in d[0].lower()]
pyz = PYZ(analysis.pure)
exe = EXE(
    pyz,
    analysis.scripts,
    analysis.binaries,
    analysis.datas,
    [],
    name="openmusic-api",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
)
