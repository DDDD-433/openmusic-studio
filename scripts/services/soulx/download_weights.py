"""User-invoked SoulX-Singer weights + offline NLTK lexicon downloader."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

from service_utils import (  # noqa: E402
    hf_home,
    load_manifest,
    nltk_data_dir,
    pin_hf_runtime,
    service_root,
    verify_manifest,
)

_MANIFEST = _HERE / "manifest.json"


def check_network_consent() -> bool:
    return os.environ.get("OPENMUSIC_ALLOW_NETWORK_DOWNLOAD") == "1"


def main() -> int:
    if not check_network_consent():
        print(
            "Refusing download: set OPENMUSIC_ALLOW_NETWORK_DOWNLOAD=1 to acknowledge "
            "fetching pinned SoulX-Singer Apache-2.0 weights (model.pt + config.yaml, "
            "~2.65 GiB, token=False) and offline NLTK G2P lexicons.",
            file=sys.stderr,
        )
        return 2

    manifest = load_manifest(_MANIFEST)
    root = service_root()
    pin_hf_runtime(hf_home(), offline=False)

    from huggingface_hub import hf_hub_download
    from huggingface_hub.utils import build_hf_headers

    headers = build_hf_headers(token=False)
    print("headers", json.dumps(headers, sort_keys=True))
    if any(key.lower() == "authorization" for key in headers):
        print("authorization header present; aborting", file=sys.stderr)
        return 3

    repo_id = manifest["repo_id"]
    revision = manifest["revision"]
    downloaded: list[str] = []
    for entry in manifest["files"]:
        rel = entry["path"]
        path = hf_hub_download(
            repo_id,
            rel,
            revision=revision,
            token=False,
        )
        downloaded.append(path)
        print(f"file {rel} -> {path}")

    import nltk

    nltk_dir = nltk_data_dir()
    nltk_dir.mkdir(parents=True, exist_ok=True)
    for corpus in manifest.get("nltk_corpora", []):
        ok = nltk.download(corpus, download_dir=str(nltk_dir), quiet=True)
        if not ok:
            print(f"failed to fetch NLTK resource: {corpus}", file=sys.stderr)
            return 4
        print(f"nltk {corpus} -> {nltk_dir}")

    ok, errors = verify_manifest(root, manifest)
    if not ok:
        for line in errors:
            print(line, file=sys.stderr)
        return 1

    print("DOWNLOAD_OK", len(downloaded), "files verified")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
