"""Download MOSS-SoundEffect-v2.0 weights (user-triggered only).

Requires: moss-sfx venv with huggingface_hub installed (install.ps1).
Sets HF_HOME under the service runtime and never sends implicit HF tokens.
"""
import json
import os
import sys
from pathlib import Path

_COMMON = Path(__file__).resolve().parent.parent / "common"
if str(_COMMON) not in sys.path:
    sys.path.insert(0, str(_COMMON))

from runtime_paths import hf_home, service_root  # noqa: E402
from service_env import pin_hf_runtime  # noqa: E402

_REPO = "OpenMOSS-Team/MOSS-SoundEffect-v2.0"
_REVISION = "e35df4d82fbe87fcd5d14e5d100e349c0c3c076d"


def main() -> int:
    if os.environ.get("OPENMUSIC_ALLOW_NETWORK_DOWNLOAD") != "1":
        print(
            "Refusing download: set OPENMUSIC_ALLOW_NETWORK_DOWNLOAD=1 to acknowledge "
            "~10+ GiB Hugging Face traffic (Apache-2.0, anonymous token=False).",
            file=sys.stderr,
        )
        return 2

    service_root("moss-sfx")
    pin_hf_runtime(hf_home("moss-sfx"), offline=False)

    from huggingface_hub import snapshot_download
    from huggingface_hub.utils import build_hf_headers

    headers = build_hf_headers(token=False)
    print("HF_HOME", hf_home("moss-sfx"))
    print("headers", json.dumps(headers, sort_keys=True))
    if any(k.lower() == "authorization" for k in headers):
        print("authorization header present; aborting", file=sys.stderr)
        return 3

    path = snapshot_download(repo_id=_REPO, revision=_REVISION, token=False, max_workers=4)
    print("SNAPSHOT_PATH", path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())