"""Per-run diagnostic logging designed for handoff to an AI assistant.

Each posting run gets its own folder under ``<app_dir>/logs/`` containing:

- ``run.log``       human-readable, timestamped text log
- ``events.jsonl``  one structured JSON event per line
- ``summary.json``  run/site outcome summary (updated as the run progresses)
- ``diagnostics/``  failure screenshots, DOM summaries and sanitized HTML

The user can hand the whole run folder (or just these files) to Muse and
the failing site/step/selector/challenge can be identified immediately.

Sensitive values (passwords, cookies, tokens, exact point balances) are
masked here, in one place, before anything reaches disk. Callers must still
avoid logging credentials, but this module is the safety net and its masking
is unit-tested.
"""

import json
import re
import shutil
import threading
import traceback
import uuid
from datetime import datetime
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

MASK = "***"

_SENSITIVE_KEY = re.compile(
    r"(pass(word|wd)?|pwd|cookie|token|secret|authorization|auth|session|"
    r"credential|api[_-]?key|csrf|xsrf|otp|verification[_-]?code)",
    re.IGNORECASE,
)

# Query parameters whose values must never be logged.
_SENSITIVE_QUERY = re.compile(
    r"(pass|pwd|token|secret|auth|session|cookie|key|code|otp|csrf|sign)",
    re.IGNORECASE,
)

_TEXT_PATTERNS = (
    # Authorization header with scheme, before the generic key=value rule.
    (re.compile(r"(?i)(authorization\s*[:=]\s*)(?:Bearer|Basic)\s+\S+"),
     r"\1" + MASK),
    # key=value / key: value style secrets in free text.
    (re.compile(
        r"(?i)\b(password|passwd|pwd|cookie|set-cookie|authorization|token|"
        r"access[_-]?token|refresh[_-]?token|secret|api[_-]?key|session|"
        r"csrf|xsrf)\b(\s*[:=]\s*)(\S+)"),
     r"\1\2" + MASK),
    # Bearer tokens.
    (re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._\-+/=]+"), "Bearer " + MASK),
    # Exact point balances in the shapes the target sites use. The 210P
    # threshold itself is fine to log; a member balance is not.
    (re.compile(r"(MP\s*\(Member Point\)\s*)[\d,]+", re.IGNORECASE), r"\1" + MASK),
    (re.compile(r"(포인트\s*(?:잔액|보유)?\s*[:=]?\s*)[\d,]+(\s*P)?"), r"\1" + MASK + r"\2"),
    # Server alerts: "보유하신 포인트(50)가 없거나 모자라 글쓰기(-210)가 불가합니다".
    (re.compile(r"(포인트\s*\(\s*)[\d,]+"), r"\1" + MASK),
    (re.compile(r"(잔액\s*[:=]?\s*)[\d,]+"), r"\1" + MASK),
    (re.compile(r"(\()\d[\d,]*(\s*P\))"), r"\1" + MASK + r"\2"),
)


def sanitize_url(url):
    """Strip sensitive query parameter values from a URL for logging."""
    if not url:
        return ""
    try:
        parts = urlsplit(str(url))
    except ValueError:
        return sanitize_text(url)
    if not parts.query:
        return str(url)
    kept = [
        (key, MASK if _SENSITIVE_QUERY.search(key) else value)
        for key, value in parse_qsl(parts.query, keep_blank_values=True)
    ]
    return urlunsplit(parts._replace(query=urlencode(kept)))


def sanitize_text(text):
    if text is None:
        return ""
    result = str(text)
    for pattern, replacement in _TEXT_PATTERNS:
        result = pattern.sub(replacement, result)
    # URLs embedded in free text get their sensitive query values masked too.
    result = re.sub(
        r"https?://[^\s\"'<>]+",
        lambda match: sanitize_url(match.group(0)),
        result,
    )
    return result


def sanitize(value, _key=""):
    """Recursively mask sensitive values in dicts/lists/strings."""
    if _key and _SENSITIVE_KEY.search(str(_key)):
        return MASK
    if isinstance(value, dict):
        return {str(k): sanitize(v, str(k)) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [sanitize(item) for item in value]
    if isinstance(value, str):
        if value.startswith(("http://", "https://")):
            return sanitize_url(value)
        return sanitize_text(value)
    return value


def sanitize_html(html, limit=512 * 1024):
    """Make a page HTML snapshot safe to share.

    Removes scripts/styles, blanks every input/textarea value (hidden CSRF
    fields included), drops cookie/token-looking attributes and masks exact
    point balances. This is a best-effort diagnostic snapshot, not a full
    HTML parser.
    """
    if not html:
        return ""
    text = str(html)[: limit * 2]
    text = re.sub(r"(?is)<(script|style|noscript)\b[^>]*>.*?</\1>", "", text)
    # Blank form values: password/hidden/text inputs and textareas.
    text = re.sub(
        r"(?i)(<input\b[^>]*?\bvalue\s*=\s*)(\"[^\"]*\"|'[^']*')",
        r'\1""', text)
    text = re.sub(
        r"(?is)(<textarea\b[^>]*>).*?(</textarea>)", r"\1\2", text)
    # Drop attributes that commonly carry tokens.
    text = re.sub(
        r"(?i)\s(data-[a-z0-9_-]*(?:token|csrf|secret|auth)[a-z0-9_-]*|"
        r"nonce|integrity)\s*=\s*(\"[^\"]*\"|'[^']*')",
        "", text)
    text = sanitize_text(text)
    return text[:limit]


def prune_run_logs(logs_dir, keep=20):
    """Keep only the newest ``keep`` run folders; return removed names."""
    logs_dir = Path(logs_dir)
    if not logs_dir.is_dir():
        return []
    runs = sorted(
        (p for p in logs_dir.iterdir() if p.is_dir() and p.name.startswith("run-")),
        key=lambda p: p.name,
    )
    removed = []
    for old in runs[:-keep] if keep > 0 else runs:
        try:
            shutil.rmtree(old)
            removed.append(old.name)
        except OSError:
            pass
    return removed


class RunLogger:
    """One posting run's log folder. Thread-safe; never raises to callers."""

    def __init__(self, app_dir, app_version="", dry_run=False, command="",
                 keep_runs=20, now=None):
        self.app_dir = Path(app_dir)
        self.logs_dir = self.app_dir / "logs"
        stamp = (now or datetime.now()).strftime("%Y%m%d-%H%M%S")
        self.run_id = f"{stamp}-{uuid.uuid4().hex[:6]}"
        self.run_dir = self.logs_dir / f"run-{self.run_id}"
        self.diagnostics_dir = self.run_dir / "diagnostics"
        self.text_path = self.run_dir / "run.log"
        self.events_path = self.run_dir / "events.jsonl"
        self.summary_path = self.run_dir / "summary.json"
        self.app_version = str(app_version or "")
        self.dry_run = bool(dry_run)
        self.command = str(command or "")
        self._lock = threading.Lock()
        self._started = datetime.now()
        self.summary = {
            "run_id": self.run_id,
            "app_version": self.app_version,
            "command": self.command,
            "dry_run": self.dry_run,
            "started_at": self._started.isoformat(timespec="seconds"),
            "finished_at": None,
            "result": "running",
            "log_files": {
                "text": "run.log",
                "events": "events.jsonl",
                "summary": "summary.json",
                "diagnostics_dir": "diagnostics",
            },
            "sites": {},
        }
        try:
            self.diagnostics_dir.mkdir(parents=True, exist_ok=True)
            prune_run_logs(self.logs_dir, keep=keep_runs)
            self._write_summary()
            self._write_latest_pointer()
        except Exception:
            pass

    # -- internal helpers -------------------------------------------------
    def _write_latest_pointer(self):
        pointer = {
            "run_id": self.run_id,
            "run_dir": str(self.run_dir),
            "text_log": str(self.text_path),
            "events_log": str(self.events_path),
            "summary": str(self.summary_path),
            "updated_at": datetime.now().isoformat(timespec="seconds"),
        }
        (self.logs_dir / "latest.json").write_text(
            json.dumps(pointer, ensure_ascii=False, indent=2), encoding="utf-8")

    def _write_summary(self):
        temporary = self.summary_path.with_suffix(".tmp")
        temporary.write_text(
            json.dumps(sanitize(self.summary), ensure_ascii=False, indent=2),
            encoding="utf-8")
        temporary.replace(self.summary_path)

    def _append(self, path, line):
        with path.open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")

    # -- public API --------------------------------------------------------
    def text(self, message, site=None, step=None):
        """Append one human-readable line (also mirrored as an event)."""
        safe = sanitize_text(message)
        stamp = datetime.now().isoformat(timespec="seconds")
        prefix = f"[{stamp}]"
        if site:
            prefix += f" [{site}]"
        if step:
            prefix += f" [{step}]"
        try:
            with self._lock:
                self.run_dir.mkdir(parents=True, exist_ok=True)
                self._append(self.text_path, f"{prefix} {safe}")
        except Exception:
            pass
        return safe

    def event(self, site=None, step=None, event="message", result=None,
              duration_ms=None, url=None, title=None, selectors_tried=None,
              selector_used=None, challenge_kind=None, auto_attempt=None,
              manual_popup=None, error=None, message=None, **extra):
        """Append one structured JSONL event. All fields are sanitized."""
        record = {
            "timestamp": datetime.now().isoformat(timespec="milliseconds"),
            "run_id": self.run_id,
            "app_version": self.app_version,
            "dry_run": self.dry_run,
            "site": site,
            "step": step,
            "event": event,
            "result": result,
            "duration_ms": duration_ms,
            "url": sanitize_url(url) if url else None,
            "title": sanitize_text(title)[:200] if title else None,
            "selectors_tried": list(selectors_tried) if selectors_tried else None,
            "selector_used": selector_used,
            "challenge_kind": challenge_kind,
            "auto_attempt": auto_attempt,
            "manual_popup": manual_popup,
            "message": sanitize_text(message)[:1000] if message else None,
        }
        if error is not None:
            if isinstance(error, BaseException):
                record["error"] = {
                    "type": type(error).__name__,
                    "message": sanitize_text(str(error))[:1000],
                    "traceback": sanitize_text(
                        "".join(traceback.format_exception(
                            type(error), error, error.__traceback__)))[:4000],
                }
            else:
                record["error"] = {"type": None,
                                   "message": sanitize_text(str(error))[:1000]}
        else:
            record["error"] = None
        for key, value in extra.items():
            record[key] = value
        record = sanitize(record)
        try:
            with self._lock:
                self.run_dir.mkdir(parents=True, exist_ok=True)
                self._append(self.events_path,
                             json.dumps(record, ensure_ascii=False))
        except Exception:
            pass
        return record

    def site_result(self, site, status, url="", failure_step=None,
                    error=None, diagnostics=None, duration_ms=None):
        """Record/update one site's outcome in summary.json."""
        entry = {
            "status": sanitize_text(status),
            "url": sanitize_url(url) if url else "",
            "failure_step": failure_step,
            "error": sanitize_text(str(error))[:1000] if error else None,
            "diagnostics": diagnostics or {},
            "duration_ms": duration_ms,
            "updated_at": datetime.now().isoformat(timespec="seconds"),
        }
        try:
            with self._lock:
                self.summary["sites"][site] = entry
                self._write_summary()
        except Exception:
            pass
        return entry

    def finish(self, result="completed"):
        try:
            with self._lock:
                self.summary["finished_at"] = datetime.now().isoformat(
                    timespec="seconds")
                self.summary["result"] = result
                self.summary["duration_ms"] = int(
                    (datetime.now() - self._started).total_seconds() * 1000)
                self._write_summary()
                self._write_latest_pointer()
        except Exception:
            pass


def latest_run_dir(app_dir):
    """Return the most recent run folder Path, or None."""
    logs_dir = Path(app_dir) / "logs"
    pointer = logs_dir / "latest.json"
    try:
        data = json.loads(pointer.read_text(encoding="utf-8"))
        run_dir = Path(data["run_dir"])
        if run_dir.is_dir():
            return run_dir
    except Exception:
        pass
    if logs_dir.is_dir():
        runs = sorted(p for p in logs_dir.iterdir()
                      if p.is_dir() and p.name.startswith("run-"))
        if runs:
            return runs[-1]
    return None
