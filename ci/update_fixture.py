"""Minimal independently packaged candidate used to test real Windows EXE replacement."""
import json
import os
from pathlib import Path
import sys
import time

VERSION = "99.0.0"
directory = Path(os.environ["PROMO_AUTO_DATA_DIR"])
directory.mkdir(parents=True, exist_ok=True)

if "--smoke-test" in sys.argv:
    if os.environ.get("PROMO_UPDATE_FIXTURE_MODE") == "probe-fail":
        raise SystemExit(1)
    (directory / "smoke-result.json").write_text(
        json.dumps({"version": VERSION, "passed": True, "frozen": bool(getattr(sys, "frozen", False))}),
        encoding="utf-8",
    )
    raise SystemExit(0)

if os.environ.get("PROMO_UPDATE_FIXTURE_MODE") == "startup-fail":
    raise SystemExit(1)

ack = os.environ.get("PROMO_AUTO_UPDATE_ACK")
if ack:
    Path(ack).write_text(json.dumps({"version": VERSION, "ready": True}), encoding="utf-8")
time.sleep(1)
