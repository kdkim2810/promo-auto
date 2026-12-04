import hashlib
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import Request, build_opener, HTTPRedirectHandler

APP_VERSION = "1.0.0"
REPOSITORY = "kdkim2810/WowInvenSearch-releases"
LATEST_RELEASE_API = f"https://api.github.com/repos/{REPOSITORY}/releases?per_page=30"
APP_DIR = Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "PromoAuto"
UPDATE_DIR = APP_DIR / "update"



class SafeRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        parsed = urlsplit(newurl)
        host = parsed.hostname or ""
        if parsed.scheme != "https" or not (
            host == "github.com" or host.endswith(".githubusercontent.com")
        ):
            raise ValueError("허용되지 않은 업데이트 다운로드 주소입니다.")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _open_url(url, timeout):
    if urlsplit(url).scheme != "https":
        raise ValueError("업데이트는 HTTPS만 허용합니다.")
    request = Request(
        url,
        headers={"User-Agent": "PromoAuto-Updater", "Accept": "application/vnd.github+json"},
    )
    return build_opener(SafeRedirect()).open(request, timeout=timeout)


def _version_tuple(value):
    try:
        return tuple(int(part) for part in value.strip().lstrip("v").split("."))
    except (AttributeError, TypeError, ValueError):
        return (0,)


def _latest_promo_release(releases):
    candidates = []
    for item in releases:
        tag = str(item.get("tag_name", ""))
        version = tag.removeprefix("promo-v")
        if tag.startswith("promo-v") and re.fullmatch(r"\d+\.\d+\.\d+", version):
            candidates.append((_version_tuple(version), version, item))
    return max(candidates, key=lambda entry: entry[0])[1:] if candidates else None


def _read_url(url, timeout=12):
    with _open_url(url, timeout) as response:
        return response.read()


def _download_verified(url, expected_sha256, expected_size, destination):
    digest = hashlib.sha256()
    size = 0
    with _open_url(url, 60) as response, open(destination, "wb") as output:
        while True:
            chunk = response.read(1024 * 1024)
            if not chunk:
                break
            output.write(chunk)
            digest.update(chunk)
            size += len(chunk)
    if size != int(expected_size) or digest.hexdigest().lower() != expected_sha256.lower():
        destination.unlink(missing_ok=True)
        raise ValueError("업데이트 파일 크기 또는 SHA-256 검증에 실패했습니다.")
    with open(destination, "rb") as executable:
        if executable.read(2) != b"MZ":
            destination.unlink(missing_ok=True)
            raise ValueError("다운로드 파일이 Windows 실행파일이 아닙니다.")
    return destination


def _start_windows_swap(new_file):
    current_exe = Path(sys.executable).resolve()
    backup = current_exe.with_name(current_exe.stem + ".previous.exe")
    script = UPDATE_DIR / "apply-update.ps1"
    log_file = UPDATE_DIR / "update.log"
    script.write_text(
        r"""
param([int]$OldPid, [string]$CurrentExe, [string]$NewExe, [string]$BackupExe, [string]$LogFile, [string]$HealthFile)
$ErrorActionPreference = 'Stop'
function Test-PythonStartup([string]$Exe, [string]$Marker) {
    Remove-Item -LiteralPath $Marker -Force -ErrorAction SilentlyContinue
    $p = Start-Process -FilePath $Exe -ArgumentList @('--promo-update-healthcheck', $Marker) -PassThru
    $deadline = (Get-Date).AddSeconds(30)
    while ((Get-Date) -lt $deadline) {
        if (Test-Path -LiteralPath $Marker) { return $true }
        if ($p.HasExited -and $p.ExitCode -ne 0) { throw "Python startup healthcheck exited with code $($p.ExitCode)." }
        Start-Sleep -Milliseconds 250
    }
    throw 'Python startup healthcheck timed out; the executable may not be able to load its Python DLL.'
}
try {
    # Validate the downloaded executable BEFORE touching the working installation.
    Test-PythonStartup $NewExe ($HealthFile + '.staged')
    if ($OldPid -gt 0) { Wait-Process -Id $OldPid -ErrorAction SilentlyContinue }
    Start-Sleep -Milliseconds 700
    if (Test-Path -LiteralPath $BackupExe) { Remove-Item -LiteralPath $BackupExe -Force }
    Copy-Item -LiteralPath $CurrentExe -Destination $BackupExe -Force
    Move-Item -LiteralPath $NewExe -Destination $CurrentExe -Force
    # Validate again at the final install path. Keep the old binary until this succeeds.
    Test-PythonStartup $CurrentExe $HealthFile
    Start-Process -FilePath $CurrentExe
    Remove-Item -LiteralPath $BackupExe -Force -ErrorAction SilentlyContinue
    Add-Content -LiteralPath $LogFile -Value '다운로드 파일 및 설치 경로 Python 시작 검증 성공; 업데이트 완료'
} catch {
    Add-Content -LiteralPath $LogFile -Value ('업데이트 실패: ' + $_.Exception.Message)
    if (Test-Path -LiteralPath $BackupExe) {
        if (Test-Path -LiteralPath $CurrentExe) { Remove-Item -LiteralPath $CurrentExe -Force }
        Move-Item -LiteralPath $BackupExe -Destination $CurrentExe -Force
        Start-Process -FilePath $CurrentExe
        Add-Content -LiteralPath $LogFile -Value '이전 버전으로 롤백 완료'
    }
}
finally {
    Remove-Item -LiteralPath ($HealthFile + '.staged') -Force -ErrorAction SilentlyContinue
    Remove-Item -LiteralPath $HealthFile -Force -ErrorAction SilentlyContinue
}
""".strip(),
        encoding="utf-8",
    )
    health_file = UPDATE_DIR / f"startup-{os.getpid()}-{int(time.time())}.ok"
    args = [
        "powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass",
        "-WindowStyle", "Hidden", "-File", str(script),
        "-OldPid", str(os.getpid()),
        "-CurrentExe", str(current_exe),
        "-NewExe", str(new_file),
        "-BackupExe", str(backup),
        "-LogFile", str(log_file),
        "-HealthFile", str(health_file),
    ]
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    subprocess.Popen(args, creationflags=creationflags, close_fds=True)


def check_for_updates():
    """Return True when this process has handed off to the Windows updater."""
    if not getattr(sys, "frozen", False) or not sys.platform.startswith("win"):
        return False
    try:
        releases = json.loads(_read_url(LATEST_RELEASE_API, timeout=8).decode("utf-8"))
        selected = _latest_promo_release(releases)
        if not selected:
            return False
        release_version, release = selected
        asset = next(
            (item for item in release.get("assets", []) if item.get("name") == "update.json"),
            None,
        )
        if not asset:
            return False
        manifest = json.loads(_read_url(asset["browser_download_url"], timeout=8).decode("utf-8"))
        latest = str(manifest.get("version", "")).strip()
        if not latest or latest != release_version or _version_tuple(latest) <= _version_tuple(APP_VERSION):
            return False

        expected_url = f"https://github.com/{REPOSITORY}/releases/download/promo-v{latest}/promo-auto.exe"
        url = manifest.get("url")
        sha256 = manifest.get("sha256")
        size = manifest.get("size")
        if (
            manifest.get("schema") != 1
            or manifest.get("channel") != "stable"
            or manifest.get("kind") != "onefile"
            or url != expected_url
            or not isinstance(sha256, str)
            or len(sha256) != 64
            or any(ch not in "0123456789abcdef" for ch in sha256.lower())
            or type(size) is not int
            or not 1024 <= size <= 150 * 1024 * 1024
        ):
            raise ValueError("업데이트 정보 검증에 실패했습니다.")

        UPDATE_DIR.mkdir(parents=True, exist_ok=True)
        staged = UPDATE_DIR / "promo-auto-new.exe"
        _download_verified(url, sha256, size, staged)
        _start_windows_swap(staged)
        return True
    except Exception as exc:
        try:
            UPDATE_DIR.mkdir(parents=True, exist_ok=True)
            with (UPDATE_DIR / "update.log").open("a", encoding="utf-8") as log:
                log.write(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] 자동 업데이트 건너뜀: {exc}\n")
        except Exception:
            pass
        return False
