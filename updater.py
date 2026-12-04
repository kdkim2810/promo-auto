"""Promo Auto one-file updater, ported from the proven WowInvenSearch updater."""
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from urllib.parse import urlsplit
from urllib.request import Request, build_opener, HTTPRedirectHandler

APP_VERSION = "1.2.3"
REPOSITORY = "kdkim2810/WowInvenSearch-releases"
RELEASES_API = f"https://api.github.com/repos/{REPOSITORY}/releases?per_page=30"
APP_DIR = Path(os.environ.get("PROMO_AUTO_DATA_DIR") or (Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "PromoAuto"))
UPDATE_DIR = APP_DIR / "updates"
MAX_EXE_BYTES = 150 * 1024 * 1024


def version_tuple(value):
    if not isinstance(value, str) or not re.fullmatch(r"\d{1,5}\.\d{1,5}\.\d{1,5}", value):
        raise ValueError("Invalid release version")
    return tuple(map(int, value.split(".")))


def digest(path):
    h = hashlib.sha256()
    with open(path, "rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


class SafeRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        parsed = urlsplit(newurl)
        host = parsed.hostname or ""
        if parsed.scheme != "https" or not (
            host == "github.com" or host.endswith(".githubusercontent.com")
        ):
            raise ValueError("Unexpected update redirect")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def open_url(url, timeout=12):
    if urlsplit(url).scheme != "https":
        raise ValueError("Update requires HTTPS")
    request = Request(url, headers={
        "User-Agent": "PromoAuto-Updater/" + APP_VERSION,
        "Accept": "application/vnd.github+json",
        "Cache-Control": "no-cache",
    })
    return build_opener(SafeRedirect()).open(request, timeout=timeout)


def latest_promo_release(releases):
    candidates = []
    for item in releases:
        tag = str(item.get("tag_name", ""))
        version = tag.removeprefix("promo-v")
        if tag.startswith("promo-v") and re.fullmatch(r"\d+\.\d+\.\d+", version):
            candidates.append((version_tuple(version), version, item))
    return max(candidates, key=lambda x: x[0])[1:] if candidates else None


def validate_manifest(raw, version):
    expected_url = f"https://github.com/{REPOSITORY}/releases/download/promo-v{version}/promo-auto.exe"
    if not isinstance(raw, dict) or raw.get("schema") != 1 or raw.get("channel") != "stable":
        raise ValueError("Invalid update manifest")
    if raw.get("kind") != "onefile" or raw.get("version") != version:
        raise ValueError("Manifest version/package mismatch")
    if raw.get("url") != expected_url:
        raise ValueError("Unexpected update URL")
    sha = raw.get("sha256")
    if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{64}", sha):
        raise ValueError("Invalid update SHA-256")
    size = raw.get("size")
    if type(size) is not int or not 1024 <= size <= MAX_EXE_BYTES:
        raise ValueError("Invalid update size")
    return dict(raw)


def download(manifest, destination, cancel=None, progress_callback=None):
    destination = Path(destination)
    part = destination.with_suffix(".part")
    received = 0
    h = hashlib.sha256()
    deadline = time.monotonic() + 180
    try:
        with open_url(manifest["url"], timeout=20) as response, part.open("wb") as out:
            while True:
                if cancel is not None and cancel.is_set():
                    raise InterruptedError("Update cancelled")
                if time.monotonic() > deadline:
                    raise TimeoutError("Update download timed out")
                block = response.read(128 * 1024)
                if not block:
                    break
                received += len(block)
                if received > manifest["size"]:
                    raise ValueError("Update exceeds advertised size")
                h.update(block)
                out.write(block)
                if progress_callback:
                    progress_callback("download", received, manifest["size"])
            out.flush()
            os.fsync(out.fileno())
        if received != manifest["size"] or h.hexdigest() != manifest["sha256"]:
            raise ValueError("Update is incomplete or SHA-256 does not match")
        with part.open("rb") as f:
            if f.read(2) != b"MZ":
                raise ValueError("Downloaded file is not a Windows executable")
        os.replace(part, destination)
    finally:
        part.unlink(missing_ok=True)
    return destination


def child_env(directory, **extra):
    env = os.environ.copy()
    env.update(
        PYINSTALLER_RESET_ENVIRONMENT="1",
        PROMO_AUTO_DATA_DIR=str(directory),
        PROMO_AUTO_SKIP_UPDATE="1",
    )
    env.pop("PROMO_AUTO_UPDATE_ACK", None)
    env.update(extra)
    return env


def start_process(exe, args=(), env=None):
    return subprocess.Popen(
        [str(exe), *args], env=env, cwd=str(Path(exe).parent), close_fds=True,
        creationflags=0x08000000 if os.name == "nt" else 0,
    )


def wait_pid(pid, timeout=45):
    if not pid:
        return
    if pid == os.getpid():
        raise ValueError("Updater cannot wait for itself")
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes
        api = ctypes.WinDLL("kernel32", use_last_error=True)
        api.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        api.OpenProcess.restype = wintypes.HANDLE
        api.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        api.WaitForSingleObject.restype = wintypes.DWORD
        api.CloseHandle.argtypes = [wintypes.HANDLE]
        handle = api.OpenProcess(0x00100000, False, pid)
        if not handle:
            if ctypes.get_last_error() == 87:
                return
            raise OSError(ctypes.get_last_error(), "Cannot wait for old process")
        try:
            if api.WaitForSingleObject(handle, int(timeout * 1000)) != 0:
                raise TimeoutError("Previous application did not exit")
        finally:
            api.CloseHandle(handle)


def replace_with_retry(source, target, timeout=30):
    deadline = time.monotonic() + timeout
    while True:
        try:
            os.replace(source, target)
            return
        except PermissionError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.2)


def stop_child(process):
    if process.poll() is not None:
        return
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/PID", str(process.pid), "/T", "/F"],
            capture_output=True, timeout=15, creationflags=0x08000000,
        )
    else:
        process.terminate()
    process.wait(timeout=15)


def probe(exe, version):
    with tempfile.TemporaryDirectory(prefix="promo-update-probe-") as folder:
        process = start_process(exe, ["--smoke-test"], child_env(folder))
        try:
            code = process.wait(timeout=60)
            if code != 0:
                raise RuntimeError(f"New executable startup check failed ({code})")
        except subprocess.TimeoutExpired:
            stop_child(process)
            raise RuntimeError("New executable startup check timed out")
        report = json.loads((Path(folder) / "smoke-result.json").read_text(encoding="utf-8"))
        if report.get("version") != version or not report.get("passed") or not report.get("frozen"):
            raise RuntimeError("New executable smoke-test report is invalid")


def launch_and_wait(target, directory, staging, version):
    ack = staging / "ready.json"
    ack.unlink(missing_ok=True)
    process = start_process(
        target, env=child_env(directory, PROMO_AUTO_UPDATE_ACK=str(ack))
    )
    deadline = time.monotonic() + 60
    try:
        while time.monotonic() < deadline:
            if ack.exists():
                try:
                    ready = json.loads(ack.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    ready = {}
                if ready.get("ready") is True and ready.get("version") == version:
                    return process
            if process.poll() is not None:
                raise RuntimeError("Updated application exited before startup acknowledgement")
            time.sleep(0.1)
        raise TimeoutError("Updated application did not acknowledge startup")
    except BaseException:
        stop_child(process)
        raise


def prepare_update(target, progress_callback=None):
    if progress_callback:
        progress_callback("checking", None, None)
    releases = json.loads(open_url(RELEASES_API, timeout=12).read().decode("utf-8"))
    selected = latest_promo_release(releases)
    if not selected:
        return None
    version, release = selected
    if version_tuple(version) <= version_tuple(APP_VERSION):
        return None
    asset = next((x for x in release.get("assets", []) if x.get("name") == "update.json"), None)
    if not asset:
        return None
    if progress_callback:
        progress_callback("manifest", None, None)
    raw = json.loads(open_url(asset["browser_download_url"], timeout=12).read().decode("utf-8"))
    manifest = validate_manifest(raw, version)
    state_path = APP_DIR / "update-state.json"
    try:
        previous_state = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        previous_state = {}
    if previous_state.get("failed_version") == version:
        return None

    target = Path(target).resolve()
    if not target.is_file() or target.suffix.lower() != ".exe":
        raise ValueError("Automatic replacement supports a Windows one-file EXE only")
    with tempfile.NamedTemporaryFile(prefix=".promo-write-", dir=target.parent):
        pass
    UPDATE_DIR.mkdir(parents=True, exist_ok=True)
    for old in UPDATE_DIR.glob("update-*"):
        if old.is_dir() and time.time() - old.stat().st_mtime > 86400:
            shutil.rmtree(old, ignore_errors=True)
    staging = Path(tempfile.mkdtemp(prefix="update-", dir=UPDATE_DIR))
    try:
        if progress_callback:
            progress_callback("download_start", 0, manifest["size"])
        download(manifest, staging / "candidate.exe", progress_callback=progress_callback)
        if progress_callback:
            progress_callback("verify", None, None)
        shutil.copy2(target, staging / "helper.exe")
        job = {
            "schema": 1, "target": str(target), "directory": str(APP_DIR.resolve()),
            "version": version, "sha256": manifest["sha256"],
            "old_sha256": digest(target), "parent_pid": os.getpid(),
        }
        job_path = staging / "job.json"
        job_path.write_text(json.dumps(job, ensure_ascii=False), encoding="utf-8")
        return job_path
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise


def apply_update(job_path):
    """Run from a copy of the currently installed one-file EXE after its parent exits."""
    job_path = Path(job_path).resolve()
    staging = job_path.parent
    job = json.loads(job_path.read_text(encoding="utf-8"))
    if job.get("schema") != 1:
        raise ValueError("Invalid update job")
    target = Path(job["target"]).resolve()
    directory = Path(job["directory"]).resolve()
    candidate = staging / "candidate.exe"
    backup = staging / "previous.exe"
    replacement = target.with_name("." + target.name + "." + staging.name + ".new")
    if target.suffix.lower() != ".exe" or target == Path(sys.executable).resolve():
        raise ValueError("Invalid update target")
    version_tuple(job["version"])
    replaced = False
    try:
        wait_pid(job["parent_pid"])
        if digest(target) != job["old_sha256"]:
            raise RuntimeError("Installed EXE changed during update")
        if digest(candidate) != job["sha256"]:
            raise ValueError("Downloaded EXE changed before installation")
        probe(candidate, job["version"])
        shutil.copy2(target, backup)
        shutil.copy2(candidate, replacement)
        if digest(replacement) != job["sha256"]:
            raise ValueError("Staged replacement hash mismatch")
        replace_with_retry(replacement, target)
        replaced = True
        running = launch_and_wait(target, directory, staging, job["version"])
        try:
            (directory / "update-state.json").write_text(json.dumps({
                "status": "updated", "version": job["version"], "failed_version": None,
                "restart_pid": running.pid, "updated_at": time.time(),
            }), encoding="utf-8")
        except OSError:
            logging.exception("Could not persist update status")
        return 0
    except Exception as error:
        logging.exception("Promo Auto update failed")
        if replaced:
            if digest(target) != job["sha256"]:
                raise RuntimeError("Installed EXE changed; rollback safely refused") from error
            shutil.copy2(backup, replacement)
            if digest(replacement) != job["old_sha256"]:
                raise RuntimeError("Backup hash mismatch") from error
            replace_with_retry(replacement, target)
        state = {
            "status": "failed", "failed_version": job["version"],
            "reason": str(error), "updated_at": time.time(),
        }
        state_path = directory / "update-state.json"
        state_path.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        if target.exists() and digest(target) == job["old_sha256"]:
            try:
                restarted = start_process(target, env=child_env(directory))
                state["restart_pid"] = restarted.pid
                state_path.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
            except Exception:
                logging.exception("Could not restart previous Promo Auto version")
        return 1
    finally:
        replacement.unlink(missing_ok=True)


def check_for_updates(progress_callback=None):
    if not getattr(sys, "frozen", False) or not sys.platform.startswith("win"):
        return False
    if os.environ.get("PROMO_AUTO_SKIP_UPDATE") == "1":
        return False
    try:
        job = prepare_update(sys.executable, progress_callback=progress_callback)
        if not job:
            return False
        if progress_callback:
            progress_callback("install", None, None)
        start_process(job.parent / "helper.exe", ["--apply-update", str(job)], child_env(APP_DIR))
        return True
    except Exception:
        logging.exception("Automatic update check skipped; keeping current version")
        return False


def acknowledge_startup():
    ack = os.environ.pop("PROMO_AUTO_UPDATE_ACK", None)
    if ack:
        def ready():
            try:
                Path(ack).write_text(json.dumps({"version": APP_VERSION, "ready": True}), encoding="utf-8")
            except OSError:
                logging.exception("Could not acknowledge updated startup")
        return ready
    return None
