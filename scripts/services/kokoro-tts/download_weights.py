"""Download Kokoro-82M weights and default voices (user-triggered only)."""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

_COMMON = Path(__file__).resolve().parent.parent / "common"
if str(_COMMON) not in sys.path:
    sys.path.insert(0, str(_COMMON))

from runtime_paths import hf_home, service_root  # noqa: E402
from service_env import apply_misaki_espeak_stub, pin_hf_runtime, pin_hf_snapshot_ref  # noqa: E402

_SERVICE = "kokoro-tts"
_REPO = "hexgrad/Kokoro-82M"
_REVISION = "f3ff3571791e39611d31c381e3a41a3af07b4987"
_VOICES = ("af_heart", "af_bella", "am_adam")
_MANIFEST = Path(__file__).resolve().parent / "manifest.json"
_WEIGHT_FILES = (
    "config.json",
    "kokoro-v1_0.pth",
    *(f"voices/{v}.pt" for v in _VOICES),
)


def main() -> int:
    if os.environ.get("OPENMUSIC_ALLOW_NETWORK_DOWNLOAD") != "1":
        print(
            "Refusing download: set OPENMUSIC_ALLOW_NETWORK_DOWNLOAD=1 to acknowledge "
            "Hugging Face + optional pinned spaCy wheel traffic "
            "(Apache-2.0 / MIT models, anonymous token=False).",
            file=sys.stderr,
        )
        return 2

    root = service_root(_SERVICE)
    pin_hf_runtime(hf_home(_SERVICE), offline=False)

    from huggingface_hub import hf_hub_download
    from huggingface_hub.utils import build_hf_headers

    headers = build_hf_headers(token=False)
    print("headers", json.dumps(headers, sort_keys=True))
    if any(k.lower() == "authorization" for k in headers):
        print("authorization header present; aborting", file=sys.stderr)
        return 3

    manifest = json.loads(_MANIFEST.read_text(encoding="utf-8"))
    g2p = manifest.get("g2p_model") or {}
    wheel = g2p.get("wheel_url")
    if wheel:
        print(
            "NOTE: en_core_web_sm must already be installed via install.ps1 "
            f"({wheel}); this script does not fetch it."
        )

    apply_misaki_espeak_stub()

    paths = []
    for rel in _WEIGHT_FILES:
        path = hf_hub_download(
            _REPO,
            rel,
            revision=_REVISION,
            token=False,
        )
        paths.append(path)
        print(f"file {rel} -> {path}")

    pin_hf_snapshot_ref(_REPO, _REVISION)

    from verify_manifest import load_manifest, verify_g2p_package, verify_tree

    m = load_manifest(_MANIFEST)
    ok, errors = verify_tree(root, m)
    g2p_ok, g2p_errors = verify_g2p_package(root, m)
    if not ok or not g2p_ok:
        for line in errors + g2p_errors:
            print(line, file=sys.stderr)
        return 1

    print("DOWNLOAD_OK", len(paths), "files")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())