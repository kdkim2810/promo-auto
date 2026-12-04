"""Exercise the real updater helper with separately packaged Windows EXEs."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from updater import digest, wait_pid


def main():
    original = Path(sys.argv[1]).resolve()
    candidate = Path(sys.argv[2]).resolve()
    results = []
    for mode in ("success", "probe-fail", "startup-fail", "corrupt"):
        with tempfile.TemporaryDirectory(prefix="promo updater 한글 ") as folder:
            root = Path(folder)
            data = root / "user data"
            data.mkdir()
            stage = data / "updates" / "update-test"
            stage.mkdir(parents=True)
            target = root / "renamed promo app.exe"
            shutil.copy2(original, target)
            shutil.copy2(original, stage / "helper.exe")
            shutil.copy2(candidate, stage / "candidate.exe")
            old_hash = digest(target)
            new_hash = digest(candidate)
            job = {
                "schema": 1, "target": str(target), "directory": str(data),
                "version": "99.0.0", "parent_pid": 0,
                "old_sha256": old_hash, "sha256": new_hash,
            }
            job_path = stage / "job.json"
            job_path.write_text(json.dumps(job), encoding="utf-8")
            if mode == "corrupt":
                (stage / "candidate.exe").write_bytes(b"not an executable")
            env = dict(os.environ)
            env.update(
                PROMO_AUTO_DATA_DIR=str(data),
                PROMO_AUTO_SKIP_UPDATE="1",
                PROMO_AUTO_TEST_EXIT="1",
                PROMO_UPDATE_FIXTURE_MODE=mode,
                PYINSTALLER_RESET_ENVIRONMENT="1",
            )
            helper = subprocess.Popen(
                [str(stage / "helper.exe"), "--apply-update", str(job_path)],
                env=env, cwd=str(stage),
            )
            code = helper.wait(timeout=160)
            state = json.loads((data / "update-state.json").read_text(encoding="utf-8"))
            if mode == "success":
                assert code == 0 and state["status"] == "updated", (mode, code, state)
                assert digest(target) == new_hash
            else:
                assert code == 1 and state["status"] == "failed", (mode, code, state)
                assert digest(target) == old_hash, mode
            if state.get("restart_pid"):
                wait_pid(state["restart_pid"], timeout=45)
            results.append({"scenario": mode, "passed": True})
            print("Windows updater scenario passed:", mode, flush=True)
    out = ROOT / "dist" / "updater-integration-verification.json"
    out.write_text(json.dumps({"passed": True, "scenarios": results}, indent=2), encoding="utf-8")


if __name__ == "__main__":
    main()
