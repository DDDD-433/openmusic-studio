"""Check the local ACE-Step API without downloading or starting anything."""

import asyncio
import os
from pathlib import Path

from openmusic.backends.acestep import AcestepBackend


async def main() -> int:
    url = os.environ.get("ACESTEP_API_URL", "http://127.0.0.1:8001")
    try:
        backend = AcestepBackend(Path("unused.wav"), url)
        if await backend.is_available():
            print(f"ACE-Step API is available at {url}")
            return 0
    except (ValueError, RuntimeError) as exc:
        print(f"Invalid ACE-Step configuration: {exc}")
        return 1
    print(f"ACE-Step API is unavailable at {url}.")
    print("Install and run ACE-Step separately: https://github.com/ace-step/ACE-Step-1.5")
    print("From the ACE-Step checkout: uv sync, then uv run acestep-api")
    print("ACE-Step may download model weights on first launch; this check downloads nothing.")
    return 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
