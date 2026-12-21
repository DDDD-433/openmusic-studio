import json
import os
import pathlib
import sys
import time

args = sys.argv[1:]
log = os.environ.get("OPENMUSIC_VIDEO_SHIM_LOG")
if log:
    with open(log, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(args) + "\n")
if os.environ.get("OPENMUSIC_VIDEO_SHIM_FAIL") == "1":
    sys.stderr.write("shim exploded\n")
    sys.stderr.flush()
    sys.exit(1)
target = pathlib.Path(args[-1])
target.parent.mkdir(parents=True, exist_ok=True)
seconds = float(os.environ.get("OPENMUSIC_VIDEO_SHIM_SECONDS", "0.2"))
steps = max(1, int(seconds / 0.05))
for index in range(steps):
    print(f"out_time_us={min((index + 1) * 50000, 1000000)}", flush=True)
    time.sleep(0.05)
target.write_bytes(b"SHIMVIDEO")