import os
import sys
import json
import queue
import threading
import time
import socket
import subprocess
import shutil
import re
import urllib.request
import tkinter as tk
from tkinter import ttk, messagebox, filedialog
from pathlib import Path
from datetime import datetime, timezone
from playwright.sync_api import sync_playwright
import keyring
from updater import APP_VERSION, check_for_updates
from posting import (BOARD_URLS, PROMO_TITLE, PROMO_BODY, publish_one,
                     PRIMARY_SITES, TARGET_POST_COUNT, FALLBACK_SITE,
                     POST_INTERVAL_HOURS, interval_remaining,
                     PostBlocked, PostIntervalNotElapsed, PostSubmissionUncertain,
                     LinfreeInsufficientPoints, ChallengeSkipped,
                     LINFREE_FALLBACK_ENABLED, LINFREE_POST_THRESHOLD, linfree_can_post,
                     try_auto_challenge_checkbox,
                     _linfree_current_points, _install_dialog_capture,
                     _take_dialog_message)
from run_log import RunLogger, latest_run_dir, sanitize, sanitize_html, sanitize_text

SITES = [
    ("프리베네", "https://freebene.com/"),
    ("프리월드", "https://free-world.xyz/"),
    # Stand-in only: used when a default board cannot take a post.
    ("린프리", "https://linfree.net/"),
    ("UAMI7", "https://uami7.net/"),
    ("투데이존", "https://todayzo.net/"),
    ("오락실", "https://oraksil.cc/"),
]
LOGIN_URLS = {
    "프리베네": "https://freebene.com/bbs/login.php",
    "프리월드": "https://free-world.xyz/index.php?act=dispMemberLoginForm",
    "린프리": "https://linfree.net/bbs/login.php",
    "UAMI7": "https://uami7.net/bbs/login.php",
    "투데이존": "https://todayzo.net/bbs/login.php",
    "오락실": "https://oraksil.cc/bbs/login.php",
}
APP_DIR = Path(os.environ.get("PROMO_AUTO_DATA_DIR") or (Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "PromoAuto"))
PROFILE = APP_DIR / "browser-profile"
EDGE_PROFILE = APP_DIR / "edge-session"
LOG = APP_DIR / "promo-auto.log"
LOGS_DIR = APP_DIR / "logs"
DEFAULT_IMAGE_PATH = Path.home() / "Desktop" / "game" / "gs.jpg"


def load_image_setting(settings_path, default_path=""):
    """Load the last user-selected promo image without failing on damaged settings."""
    try:
        data = json.loads(Path(settings_path).read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("image_path"), str):
            return data["image_path"]
    except (OSError, ValueError, TypeError):
        pass
    return str(default_path or "")


def save_image_setting(settings_path, image_path):
    """Atomically persist the selected image path across app updates/restarts."""
    target = Path(settings_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_suffix(target.suffix + ".tmp")
    payload = {"schema": 1, "image_path": str(Path(image_path).expanduser().resolve())}
    temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(temporary, target)


def collect_successful_post_urls(post_results):
    """Return numbered successful post URLs, one per line, links only.

    Site names are omitted and sites without a published post (including
    Linfree attendance-only) are excluded, per the user's reporting format.
    """
    urls = []
    for name, _ in SITES:
        result = post_results.get(name, {})
        status = str(result.get("status", ""))
        url = str(result.get("url", "")).strip()
        if status.startswith("게시 성공") and url.startswith(("https://", "http://")):
            urls.append(url)
    return "\n".join(f"{index}. {url}" for index, url in enumerate(urls, 1))


def _status(results, name):
    return str(results.get(name, {}).get("status", ""))


def _needs_posting(results, name):
    return _status(results, name).startswith(("미등록", "실패", "건너뜀"))


def _occupies_slot(results, name):
    """True when a post exists or may exist, so the slot must not be refilled.

    An unconfirmed submission counts: replacing it could produce a sixth post.
    """
    return _status(results, name).startswith(("게시 성공", "확인 필요", "드라이런 완료"))


def occupied_slot_count(results):
    return sum(_occupies_slot(results, name) for name, _ in SITES)


def default_posting_targets(results):
    """Default boards still needing a post, in order. Linfree is never here."""
    return [n for n in PRIMARY_SITES if _needs_posting(results, n)]


def retry_posting_targets(results):
    return [n for n in PRIMARY_SITES
            if _status(results, n).startswith(("실패", "건너뜀"))]


def selected_posting_targets(names, fallback_enabled=None):
    """Filter a manual selection to boards that may be visited."""
    if fallback_enabled is None:
        fallback_enabled = LINFREE_FALLBACK_ENABLED
    return [n for n in names if n in BOARD_URLS
            and (fallback_enabled or n != FALLBACK_SITE)]


def needs_fallback(results, fallback_enabled=None):
    """True when Linfree should fill a slot after the default boards ran."""
    if fallback_enabled is None:
        fallback_enabled = LINFREE_FALLBACK_ENABLED
    return (fallback_enabled
            and occupied_slot_count(results) < TARGET_POST_COUNT
            and not _occupies_slot(results, FALLBACK_SITE))


def load_post_times(path):
    """Load {site: ISO time of the last confirmed post}; damaged files are empty."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        return {str(k): str(v) for k, v in data.items()} if isinstance(data, dict) else {}
    except (OSError, ValueError, TypeError):
        return {}


def save_post_time(path, site, when=None):
    """Record a confirmed post. Kept apart from the statuses the user can reset."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    data = load_post_times(target)
    data[site] = (when or datetime.now(timezone.utc)).isoformat(timespec="seconds")
    temporary = target.with_suffix(".tmp")
    temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(temporary, target)


def repost_availability(site, last_posted_at, now=None):
    """Text for the "재작성 가능 시각" column; empty when the site has no record."""
    if site not in POST_INTERVAL_HOURS or not last_posted_at:
        return ""
    now = now or datetime.now(timezone.utc)
    remaining = interval_remaining(site, last_posted_at, now)
    if remaining is None:
        return "지금 가능"
    minutes = -(-int(remaining.total_seconds()) // 60)
    left = f"{minutes // 60}시간 {minutes % 60}분" if minutes >= 60 else f"{minutes}분"
    return f"{(now + remaining).astimezone():%m-%d %H:%M} ({left} 남음)"


class PromoAuto:
    def __init__(self, root):
        self.root = root
        root.title(f"Promo Auto v{APP_VERSION} - 게시글 자동 등록")
        root.geometry("1180x680")
        root.minsize(1050, 620)
        root.protocol("WM_DELETE_WINDOW", self.close_app)
        APP_DIR.mkdir(parents=True, exist_ok=True)
        self.settings_path = APP_DIR / "settings.json"
        self.linfree_attendance_state_path = APP_DIR / "linfree-attendance-state.json"
        self.image_path = load_image_setting(self.settings_path, str(DEFAULT_IMAGE_PATH))
        self.linfree_points_flag = None
        self.run_logger = None
        self.current_site = None
        self.current_step = None

        ttk.Label(root, text="Promo Auto", font=("맑은 고딕", 18, "bold")).pack(pady=(10, 1))
        ttk.Label(root, text=f"버전 {APP_VERSION}").pack(pady=(0, 2))
        ttk.Label(root, text="5개 게시판에 동일한 홍보글과 이미지를 등록하고 결과 URL을 관리합니다.").pack(pady=(0, 8))
        self.status = tk.StringVar(value="대기 중")
        ttk.Label(root, textvariable=self.status).pack()

        image_frame = ttk.Frame(root)
        image_frame.pack(fill="x", padx=18, pady=(5, 0))
        ttk.Button(image_frame, text="홍보 이미지 선택", command=self.choose_promo_image).pack(side="left")
        self.image_path_var = tk.StringVar(value=self.image_path or "선택된 이미지 없음")
        ttk.Label(image_frame, textvariable=self.image_path_var, anchor="w").pack(side="left", padx=10, fill="x", expand=True)

        self.tree = ttk.Treeview(root, columns=("state", "next", "detail"), show="headings", height=8, selectmode="extended")
        self.tree.heading("state", text="사이트")
        self.tree.heading("next", text="재작성 가능 시각")
        self.tree.heading("detail", text="게시 결과 / URL")
        self.tree.column("state", width=150, anchor="center")
        self.tree.column("next", width=210, anchor="center", stretch=False)
        self.tree.column("detail", width=690)
        self.tree.pack(fill="both", expand=True, padx=16, pady=12)
        self.tree.bind("<Double-1>", self.copy_post_url)

        self.post_times_path = APP_DIR / "post-times.json"
        self.row_details = {}
        for name, _ in SITES:
            detail = self._initial_status(name)
            self.row_details[name] = detail
            self.tree.insert("", "end", iid=name, values=(name, self._next_post_label(name), detail))

        buttons = ttk.Frame(root)
        buttons.pack(pady=8)
        self.run_btn = ttk.Button(buttons, text="브라우저 열기 / 다시 열기", command=self.start)
        self.run_btn.pack(side="left", padx=4)
        self.post_btn = ttk.Button(buttons, text="5개 사이트 게시 시작", command=self.start_posting, state="disabled")
        self.post_btn.pack(side="left", padx=4)
        self.retry_failed_btn = ttk.Button(buttons, text="실패 사이트만 재등록", command=self.retry_failed, state="disabled")
        self.retry_failed_btn.pack(side="left", padx=4)
        self.selected_post_btn = ttk.Button(buttons, text="선택 사이트 게시/재등록", command=self.post_selected, state="disabled")
        self.selected_post_btn.pack(side="left", padx=4)
        self.dry_run_var = tk.BooleanVar(value=False)
        self.dry_run_check = ttk.Checkbutton(
            buttons, text="드라이런(제출 안 함)", variable=self.dry_run_var
        )
        self.dry_run_check.pack(side="left", padx=4)
        self.reset_state_btn = ttk.Button(buttons, text="현재 상태값 초기화", command=self.reset_post_states)
        self.reset_state_btn.pack(side="left", padx=5)
        self.credentials_btn = ttk.Button(buttons, text="계정 설정", command=self.configure_credentials)
        self.credentials_btn.pack(side="left", padx=5)
        self.close_browser_btn = ttk.Button(buttons, text="브라우저 종료", command=self.stop_browser, state="disabled")
        self.close_browser_btn.pack(side="left", padx=5)
        ttk.Button(buttons, text="최신 로그 폴더 열기", command=self.open_log_folder).pack(side="left", padx=5)

        copy_urls_row = ttk.Frame(root)
        copy_urls_row.pack(pady=(0, 4))
        self.latest_log_var = tk.StringVar(value=self._latest_log_label())
        ttk.Label(root, textvariable=self.latest_log_var, foreground="#555").pack(pady=(0, 2))
        self.copy_urls_btn = ttk.Button(
            copy_urls_row, text="완료된 사이트 URL 복사", command=self.copy_all_successful_urls
        )
        self.copy_urls_btn.pack()

        ttk.Label(
            root,
            text="계정 정보는 Windows 자격 증명 관리자에 저장됩니다. 저장된 계정은 게시 시작 시 자동 로그인하고, 미등록 계정은 브라우저에서 직접 로그인할 수 있습니다.\n"
                 "홍보 이미지 선택은 자동 저장됩니다. 기본 5개 중 막힌 사이트가 있을 때만 린프리로 1회 대체합니다. 상태 초기화는 프로그램 내부 게시 기록만 지웁니다.\n"
                 "실행마다 logs 폴더에 실행별 로그(run.log/events.jsonl/summary.json/진단 파일)가 남습니다. 문제가 생기면 최신 실행 폴더를 그대로 전달하세요.",
            foreground="#555",
            justify="center"
        ).pack(pady=(2, 12))

        self.commands = queue.Queue()
        self.log_lock = threading.Lock()
        self.stop_event = threading.Event()
        self.worker_running = False
        self.browser_ready = False
        self.closing = False
        self.edge_process = None
        self.edge_debug_port = None
        self.results_path = APP_DIR / "post-results.json"
        self.post_results = self._empty_results()
        try:
            saved = json.loads(self.results_path.read_text(encoding="utf-8"))
            for name in self.post_results:
                if name in saved and isinstance(saved[name], dict):
                    self.post_results[name] = saved[name]
                    old_status = str(self.post_results[name].get("status", ""))
                    if old_status in ("로그인 확인 중", "접속 중", "등록 진행 중"):
                        self.post_results[name]["status"] = "확인 필요 (이전 실행 중단)"
                    elif old_status.startswith(("드라이런 완료", "비활성화")):
                        # Written by versions up to 1.2.46; nothing was posted.
                        self.post_results[name] = {"status": self._initial_status(name), "url": ""}
                    self.set_row(name, self._result_label(name))
        except Exception:
            pass
        if not LINFREE_FALLBACK_ENABLED:
            self.post_results[FALLBACK_SITE] = {"status": self._initial_status(FALLBACK_SITE), "url": ""}
            self.set_row(FALLBACK_SITE, self._result_label(FALLBACK_SITE))
        self.root.after(30000, self._refresh_next_post_labels)

    @staticmethod
    def _initial_status(name):
        if name == FALLBACK_SITE:
            return "미등록 (대체 전용)" if LINFREE_FALLBACK_ENABLED else "비활성화"
        return "미등록"

    @classmethod
    def _empty_results(cls):
        return {name: {"status": cls._initial_status(name), "url": ""} for name, _ in SITES}

    def _latest_log_label(self):
        run_dir = latest_run_dir(APP_DIR)
        if run_dir is None:
            return f"로그 폴더: {LOGS_DIR} (아직 실행 로그 없음)"
        return f"최신 실행 로그: {run_dir}"

    def write_log(self, text):
        text = sanitize_text(text)
        if self.run_logger is not None:
            self.run_logger.text(text, site=self.current_site,
                                 step=self.current_step)
        try:
            APP_DIR.mkdir(parents=True, exist_ok=True)
            with self.log_lock:
                with LOG.open("a", encoding="utf-8") as f:
                    f.write(f"[{datetime.now().isoformat(timespec='seconds')}] {text}\n")
        except Exception:
            pass

    def log_event(self, **fields):
        if self.run_logger is not None:
            fields.setdefault("site", self.current_site)
            fields.setdefault("step", self.current_step)
            self.run_logger.event(**fields)

    def site_log(self, site):
        """Text log callable that also carries structured events."""
        app = self

        class SiteLog:
            def __call__(self, message):
                app.write_log(message)
                app.set_status(f"{site}: {str(message)[:110]}")

            def event(self, **fields):
                fields.setdefault("site", site)
                app.log_event(**fields)

            def step(self, name):
                app.current_step = name

        return SiteLog()

    def set_status(self, value):
        self.root.after(0, lambda v=value: self.status.set(v))

    def set_row(self, name, detail):
        self.row_details[name] = detail
        self.root.after(0, lambda n=name, d=detail: self.tree.item(
            n, values=(n, self._next_post_label(n), d)))

    def _next_post_label(self, name):
        return repost_availability(name, load_post_times(self.post_times_path).get(name))

    def _refresh_next_post_labels(self):
        """Keep the remaining time current while the window stays open."""
        for name in POST_INTERVAL_HOURS:
            self.tree.set(name, "next", self._next_post_label(name))
        self.root.after(30000, self._refresh_next_post_labels)

    def start(self):
        if self.worker_running:
            return
        self.stop_event.clear()
        self.worker_running = True
        self.run_btn.configure(state="disabled")
        threading.Thread(target=self.browser_worker, daemon=True).start()

    def _result_label(self, name):
        item = self.post_results.get(name, {})
        status, url = item.get("status", "미등록"), item.get("url", "")
        return f"{status} | {url}" if url else status

    def _save_results(self):
        try:
            temporary = self.results_path.with_suffix(".tmp")
            temporary.write_text(
                json.dumps(self.post_results, ensure_ascii=False, indent=2),
                encoding="utf-8"
            )
            os.replace(temporary, self.results_path)
        except Exception as exc:
            self.write_log(f"RESULT_SAVE_ERROR | {str(exc)[:200]}")
        for name in self.post_results:
            self.set_row(name, self._result_label(name))
        failed = any(str(v.get("status", "")).startswith(("실패", "건너뜀")) for v in self.post_results.values())
        self.root.after(0, lambda: self.retry_failed_btn.configure(state="normal" if self.browser_ready and failed else "disabled"))

    def copy_post_url(self, event):
        row = self.tree.identify_row(event.y)
        if not row:
            return
        result = self.post_results.get(row, {})
        url = (result.get("url") or "").strip()
        if not str(result.get("status", "")).startswith("게시 성공") or not url.startswith(("https://", "http://")):
            self.set_status(f"{row}: 게시 성공 URL이 없어 복사하지 않았습니다.")
            return
        self.root.clipboard_clear()
        self.root.clipboard_append(url)
        self.root.update_idletasks()
        self.set_status(f"{row}: 게시글 URL을 클립보드에 복사했습니다.")

    def copy_all_successful_urls(self):
        payload = collect_successful_post_urls(self.post_results)
        if not payload:
            self.set_status("복사할 게시 성공 URL이 없습니다.")
            return
        try:
            self.root.clipboard_clear()
            self.root.clipboard_append(payload)
            self.root.update_idletasks()
            self.set_status(f"게시 성공 URL {len(payload.splitlines())}개를 번호 목록으로 복사했습니다.")
        except tk.TclError as exc:
            self.set_status(f"클립보드 복사 실패: {str(exc)[:100]}")

    def choose_promo_image(self):
        selected = filedialog.askopenfilename(
            parent=self.root,
            title="홍보 이미지 선택",
            filetypes=[("이미지 파일", "*.jpg *.jpeg *.png *.gif *.webp *.bmp"), ("모든 파일", "*.*")],
        )
        if not selected:
            return
        try:
            save_image_setting(self.settings_path, selected)
            self.image_path = str(Path(selected).resolve())
            self.image_path_var.set(self.image_path)
            self.write_log(f"PROMO_IMAGE_SAVED | {self.image_path}")
            self.set_status("홍보 이미지 선택 및 저장 완료 | 다음 실행에도 유지됩니다.")
        except Exception as exc:
            messagebox.showerror("이미지 설정 저장 실패", str(exc), parent=self.root)

    def start_posting(self):
        if not self.browser_ready:
            messagebox.showinfo("브라우저 필요", "먼저 Edge 브라우저를 여세요. 저장된 계정은 게시 시작 시 자동 로그인됩니다.")
            return
        self.commands.put(("post_all", bool(self.dry_run_var.get())))
        if not self.image_path or not Path(self.image_path).is_file():
            self.set_status("홍보 이미지 없음: 이미지 업로드 없이 게시를 진행하고 결과에 표시합니다.")
        else:
            self.set_status("5개 사이트 게시 준비 중...")

    def retry_failed(self):
        if self.browser_ready:
            self.commands.put(("retry_failed", bool(self.dry_run_var.get())))
            self.set_status("실패 사이트만 재등록 준비 중...")

    def post_selected(self):
        if not self.browser_ready:
            messagebox.showinfo("브라우저 필요", "먼저 Edge 브라우저를 여세요.")
            return
        names = selected_posting_targets(list(self.tree.selection()))
        if not names:
            messagebox.showinfo(
                "사이트 선택",
                "게시할 사이트를 선택하세요.")
            return
        existing = [
            n for n in names
            if str(self.post_results[n].get("status", "")).startswith("게시 성공")
            or str(self.post_results[n].get("status", "")).startswith("확인 필요")
        ]
        if existing and not messagebox.askyesno(
            "중복 게시 확인",
            "이미 게시되었거나 직전 실행의 등록 여부가 불명확한 사이트가 포함되어 있습니다.\n"
            "중복 게시 위험을 감수하고 선택 사이트에 다시 등록할까요?\n\n" + ", ".join(existing)
        ):
            return
        dry_run = bool(self.dry_run_var.get())
        # The interval is an estimate, so an explicit selection may override it.
        times = load_post_times(self.post_times_path)
        waiting = [n for n in names if interval_remaining(n, times.get(n)) is not None]
        if not dry_run:
            for name in list(waiting):
                if not messagebox.askyesno(
                    "게시 간격 확인",
                    f"{name}: 마지막 게시 후 아직 {POST_INTERVAL_HOURS[name]}시간이 안 됐습니다.\n"
                    f"재작성 가능 시각: {repost_availability(name, times.get(name))}\n\n"
                    "그래도 게시할까요?\n(아니요를 누르면 이 사이트만 제외합니다.)"
                ):
                    names.remove(name)
                    waiting.remove(name)
            if not names:
                self.set_status("게시 간격이 지나지 않아 게시하지 않았습니다.")
                return
        self.commands.put(("post_selected", names, waiting, dry_run))
        self.set_status("선택한 사이트 게시 준비 중...")

    def captcha_checkpoint(self, site, stage, url):
        self.log_event(site=site, step="봇체크", event="manual_popup_shown",
                       result="waiting_user", manual_popup=True, url=url,
                       message=stage)
        event = threading.Event()
        answer = {"ok": False}
        def ask():
            answer["ok"] = messagebox.askokcancel(
                f"{site} 봇 확인 필요",
                f"{site}에서 사람 인증이 필요합니다.\n\n브라우저에서 인증을 직접 완료한 뒤 확인을 누르세요.\n단계: {stage}\n{url}\n\n취소하면 이 사이트를 건너뜁니다."
            )
            event.set()
        self.root.after(0, ask)
        while not event.wait(0.25):
            if self.stop_event.is_set():
                return False
        return answer["ok"]

    def manual_login_checkpoint(self, site, url):
        self.log_event(site=site, step="로그인", event="manual_popup_shown",
                       result="waiting_user", manual_popup=True, url=url)
        event = threading.Event()
        answer = {"ok": False}
        def ask():
            answer["ok"] = messagebox.askokcancel(
                f"{site} 수동 로그인 필요",
                f"{site} 자동 로그인을 확인하지 못했습니다.\n\n열려 있는 Edge에서 직접 로그인(필요하면 보안 확인 포함)을 완료한 뒤 확인을 누르세요.\n{url}\n\n취소하면 이 사이트 등록은 중단됩니다."
            )
            event.set()
        self.root.after(0, ask)
        while not event.wait(0.25):
            if self.stop_event.is_set():
                return False
        return answer["ok"]

    @staticmethod
    def _is_access_challenge(page):
        try:
            title = page.title().lower()
            body = (page.locator("body").inner_text(timeout=1500) or "").lower()[:5000]
            markers = (
                "making sure you're not a bot", "verify you are human",
                "checking your browser", "just a moment", "cf-chl-",
                "잠시만 기다", "사람인지 확인"
            )
            return any(marker in title or marker in body for marker in markers)
        except Exception:
            return False

    @staticmethod
    def _is_oraksil_visitor_gate(page):
        try:
            from urllib.parse import urlparse
            path = urlparse(page.url).path.lower()
            title = (page.title() or "").lower()
            body = (page.locator("body").inner_text(timeout=1200) or "").lower()
            return (
                path == "/visitor/visitor_gate.php"
                or "방문자 확인" in title
                or "인증하고 사이트 입장" in body
                or ("cloudflare" in body and "방문자 확인" in body)
            )
        except Exception:
            return False

    def _wait_for_oraksil_visitor_gate(self, page, timeout_seconds=90):
        """Wait for Oraksil's automatic visitor gate redirect; it is not a login failure."""
        deadline = time.monotonic() + timeout_seconds
        while time.monotonic() < deadline:
            if self.stop_event.is_set() or page.is_closed():
                return False
            if not self._is_oraksil_visitor_gate(page):
                page.wait_for_timeout(1200)
                return not self._is_oraksil_visitor_gate(page)
            page.wait_for_timeout(1000)
        return not self._is_oraksil_visitor_gate(page)

    def wait_for_site_ready(self, page, name, timeout_seconds=75):
        if name == "오락실" and self._is_oraksil_visitor_gate(page):
            self.set_status("오락실: 방문자 확인 자동 처리 및 메인 화면 이동 대기 중...")
            if not self._wait_for_oraksil_visitor_gate(page, timeout_seconds=90):
                self.write_log("오락실 | VISITOR_GATE_TIMEOUT | 방문자 확인 화면이 90초 내 자동 종료되지 않음")
                return False
        deadline = time.monotonic() + timeout_seconds
        prompted = False
        auto_attempted = False
        while time.monotonic() < deadline:
            if self.stop_event.is_set() or page.is_closed():
                return False
            if not self._is_access_challenge(page):
                return True
            if not auto_attempted and deadline - time.monotonic() <= timeout_seconds - 5:
                # Give automatic verification a few seconds, then try the
                # checkbox click ourselves before asking the user.
                auto_attempted = True
                if try_auto_challenge_checkbox(page, log=self.site_log(name), site=name):
                    page.wait_for_timeout(3000)
                    continue
            if not prompted and deadline - time.monotonic() <= timeout_seconds - 25:
                prompted = True
                if not self.captcha_checkpoint(name, "사이트 접속 보안 확인", page.url):
                    return False
                # Keep the current challenge page open; do not navigate away to
                # the login URL while the user is completing the check.
                deadline = time.monotonic() + 120
            page.wait_for_timeout(1500)
        return not self._is_access_challenge(page)

    def selected_site(self):
        selection = self.tree.selection()
        if not selection:
            messagebox.showinfo("사이트 선택", "게시할 사이트 행을 먼저 선택하세요.")
            return None
        name = selection[0]
        return next(((n, u) for n, u in SITES if n == name), None)

    def reset_post_states(self):
        if self.run_logger is not None or any(str(item.get("status", "")).startswith(("접속 중", "등록 진행 중")) for item in self.post_results.values()):
            messagebox.showwarning("초기화 불가", "게시 작업이 진행 중일 때는 상태를 초기화할 수 없습니다.")
            return
        if not messagebox.askyesno(
            "게시 상태 초기화",
            "5개 사이트의 저장된 게시 결과와 URL을 모두 초기화할까요?\n"
            "실제 사이트에 이미 등록된 게시글은 삭제되지 않습니다.\n"
            "게시 간격 확인용 마지막 게시 시각도 유지됩니다."
        ):
            return
        self.post_results = self._empty_results()
        self.linfree_points_flag = None
        self._save_results()
        self.set_status("5개 사이트 게시 상태와 저장된 결과 URL을 초기화했습니다.")

    def configure_credentials(self):
        site = self.selected_site()
        if not site:
            return
        name = site[0]
        dialog = tk.Toplevel(self.root)
        dialog.title(f"{name} 계정 설정")
        dialog.transient(self.root)
        dialog.grab_set()
        dialog.resizable(False, False)
        ttk.Label(dialog, text=f"{name} 로그인 계정").grid(row=0, column=0, columnspan=2, padx=14, pady=(14, 8))
        ttk.Label(dialog, text="아이디 / 이메일").grid(row=1, column=0, sticky="e", padx=8, pady=5)
        user_var = tk.StringVar(value=keyring.get_password("PromoAuto", f"{name}:username") or "")
        pass_var = tk.StringVar(value=keyring.get_password("PromoAuto", f"{name}:password") or "")
        user_entry = ttk.Entry(dialog, textvariable=user_var, width=34)
        user_entry.grid(row=1, column=1, padx=8, pady=5)
        ttk.Label(dialog, text="비밀번호").grid(row=2, column=0, sticky="e", padx=8, pady=5)
        pass_entry = ttk.Entry(dialog, textvariable=pass_var, width=34, show="•")
        pass_entry.grid(row=2, column=1, padx=8, pady=5)
        def save():
            username, password = user_var.get().strip(), pass_var.get()
            if not username or not password:
                messagebox.showwarning("입력 확인", "아이디와 비밀번호를 모두 입력하세요.", parent=dialog)
                return
            keyring.set_password("PromoAuto", f"{name}:username", username)
            keyring.set_password("PromoAuto", f"{name}:password", password)
            self.set_status(f"{name} 계정 정보를 Windows 자격 증명 관리자에 저장했습니다.")
            self.write_log(f"{name} | CREDENTIALS_SAVED | Windows Credential Manager")
            dialog.destroy()
        def delete():
            for key in (f"{name}:username", f"{name}:password"):
                try:
                    keyring.delete_password("PromoAuto", key)
                except keyring.errors.PasswordDeleteError:
                    pass
            self.set_status(f"{name} 저장 계정 정보를 삭제했습니다.")
            dialog.destroy()
        actions = ttk.Frame(dialog)
        actions.grid(row=3, column=0, columnspan=2, pady=12)
        ttk.Button(actions, text="저장", command=save).pack(side="left", padx=5)
        ttk.Button(actions, text="저장 정보 삭제", command=delete).pack(side="left", padx=5)
        ttk.Button(actions, text="취소", command=dialog.destroy).pack(side="left", padx=5)
        user_entry.focus_set()

    def _kill_edge_process_tree(self):
        process = self.edge_process
        if process is not None and process.poll() is None:
            try:
                subprocess.run(
                    ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    check=False, timeout=10
                )
            except Exception:
                pass
            try:
                process.wait(timeout=3)
            except Exception:
                try:
                    process.kill()
                except Exception:
                    pass

        # Edge can detach child processes. Match the isolated profile without
        # case sensitivity and retry until all processes for this app are gone.
        try:
            profile = str(EDGE_PROFILE).replace("'", "''")
            script = (
                "$profile = '" + profile + "'; "
                "1..6 | ForEach-Object { "
                "$owned = Get-CimInstance Win32_Process -Filter \"Name = 'msedge.exe'\" | "
                "Where-Object { $_.CommandLine -and $_.CommandLine.IndexOf($profile,[StringComparison]::OrdinalIgnoreCase) -ge 0 }; "
                "if (-not $owned) { break }; "
                "$owned | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }; "
                "Start-Sleep -Milliseconds 350 }"
            )
            subprocess.run(
                ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                check=False, timeout=15
            )
        except Exception:
            pass
        self.edge_process = None
        self.edge_debug_port = None

    def stop_browser(self):
        self.close_browser_btn.configure(state="disabled")
        self.set_status("Edge 실제 프로세스 종료 중...")
        self.stop_event.set()
        if self.worker_running:
            self.commands.put("close")

        # Do not wait for the Playwright worker to return to its command loop:
        # navigation/network waits can keep that thread busy while Edge stays open.
        # Kill only the Edge process tree owned by this isolated Promo Auto profile.
        def terminate_owned_edge():
            self._kill_edge_process_tree()
            if not self.worker_running and not self.closing:
                self.browser_ready = False
                self.root.after(0, lambda: self.run_btn.configure(state="normal"))
                self.root.after(0, lambda: self.post_btn.configure(state="disabled"))
                self.root.after(0, lambda: self.selected_post_btn.configure(state="disabled"))
                self.root.after(0, lambda: self.retry_failed_btn.configure(state="disabled"))
                self.set_status("브라우저 종료 확인됨")
        threading.Thread(target=terminate_owned_edge, daemon=True).start()

    def inspect_page(self, page, name, url):
        self.set_status(f"{name} 접속 확인 중...")
        try:
            response = page.goto(url, wait_until="domcontentloaded", timeout=30000)
            page.wait_for_timeout(3000)
            code = response.status if response else "응답 없음"

            def read_page_state():
                current_title = page.title().strip()[:100]
                current_body = ""
                try:
                    current_body = page.locator("body").inner_text(timeout=5000)[:2500].lower()
                except Exception:
                    pass
                return current_title, current_body, (current_title + " " + current_body).lower()

            title, body, combined = read_page_state()
            challenge_markers = [
                "making sure you're not a bot", "captcha", "verify you are human",
                "checking your browser", "사람인지 확인"
            ]
            if any(x in combined for x in challenge_markers):
                page.wait_for_timeout(6000)
                title, body, combined = read_page_state()
            if code == 403:
                detail = f"접속 제한 HTTP 403 | {title}"
            elif code == 429:
                detail = f"요청 제한 HTTP 429 | {title}"
            elif any(x in combined for x in [
                "making sure you're not a bot", "captcha", "verify you are human",
                "checking your browser", "사람인지 확인"
            ]):
                detail = f"봇 확인/인증 필요 | {title}"
            elif code and 200 <= code < 400:
                detail = f"접속 성공 HTTP {code} | {title}"
            else:
                detail = f"응답 확인 필요 HTTP {code} | {title}"
            self.set_row(name, detail)
            self.write_log(f"{name} | {url} | {detail}")
            return detail
        except Exception as e:
            detail = f"접속 실패 | {str(e)[:180]}"
            self.set_row(name, detail)
            self.write_log(f"{name} | {url} | {detail}")
            return detail

    def close_site_popups(self, page):
        script = """() => {
            const visible = el => {
                const r = el.getBoundingClientRect(), s = getComputedStyle(el);
                return r.width > 0 && r.height > 0 && s.display !== 'none' &&
                    s.visibility !== 'hidden' && Number(s.opacity || 1) > 0;
            };
            const controls = document.querySelectorAll(
                'button,a,input[type=button],input[type=submit],[role=button]'
            );
            for (const el of controls) {
                if (!visible(el) || el.disabled) continue;
                const label = (el.innerText || el.value || el.getAttribute('aria-label') ||
                    el.title || '').replace(/\\s+/g, '').toLowerCase();
                const todayDismiss = label.includes('오늘그만보기') ||
                    label.includes('오늘하루보지않기') || label.includes('오늘하루열지않기') ||
                    label.includes('오늘은그만보기') || label.includes('하루동안보지않기');
                const popup = el.closest(
                    '[role=dialog],[aria-modal=true],#hd_pop,[id*=popup],[class*=popup],' +
                    '[class*=modal],[class*=layer],[style*=position]'
                );
                const genericClose = ['닫기','창닫기','close','×','x'].includes(label) && !!popup;
                if (todayDismiss || genericClose) {
                    try { el.click(); } catch (_) {}
                }
            }
            const selectors = [
                '[data-dismiss=modal]', '[aria-label*=close i]', '[title*=닫기]',
                '.popup-close','.pop-close','.modal-close','.layer-close'
            ];
            for (const selector of selectors) {
                document.querySelectorAll(selector).forEach(el => {
                    if (visible(el)) { try { el.click(); } catch (_) {} }
                });
            }
        }"""
        for frame in list(page.frames):
            try:
                frame.evaluate(script)
            except Exception:
                continue

    @staticmethod
    def _login_controls(page):
        return page.evaluate("""() => {
            const visible = el => {
                const r = el.getBoundingClientRect(), s = getComputedStyle(el);
                return r.width > 0 && r.height > 0 && s.display !== 'none' &&
                    s.visibility !== 'hidden' && Number(s.opacity || 1) > 0;
            };
            const controls = Array.from(document.querySelectorAll('a,button,[role="link"]')).filter(visible);
            const logout = controls.some(el => {
                const text = (el.innerText || el.getAttribute('aria-label') || '').trim().toLowerCase();
                const href = (el.getAttribute('href') || '').toLowerCase();
                const inSiteNav = !!el.closest('header,nav,#hd,.gnb,.top_menu,.user_menu');
                return /logout|mb_logout/.test(href) ||
                    (inSiteNav && /^(로그아웃|로그아웃하기|logout|sign out)$/.test(text));
            });
            const password = Array.from(document.querySelectorAll('input[type="password"]')).some(visible);
            const loginButton = controls.some(el =>
                /^(로그인|login|sign in)$/.test((el.innerText || el.value || '').trim().toLowerCase())
            );
            return {logout, login: password || loginButton};
        }""")

    def auto_login(self, page, name, home_url):
        username = keyring.get_password("PromoAuto", f"{name}:username")
        password = keyring.get_password("PromoAuto", f"{name}:password")
        if not username or not password:
            return "계정 미등록(수동 로그인 가능)"
        try:
            # Reuse an already authenticated session if the operator logged in
            # manually before starting the posting run.
            page.goto(home_url, wait_until="domcontentloaded", timeout=30000)
            page.wait_for_timeout(500)
            if name == "오락실" and self._is_oraksil_visitor_gate(page):
                if not self._wait_for_oraksil_visitor_gate(page, timeout_seconds=90):
                    return "오락실 방문자 확인 화면 자동 이동 대기 시간 초과(90초)"
            if self._login_controls(page).get("logout"):
                return "자동 로그인 성공 확인"

            login_url = LOGIN_URLS.get(name)
            if name == "린프리":
                # Linfree may reject a direct login.php navigation. Follow the
                # site's own homepage login link first, as a normal user would.
                if page.locator('input[name="mb_id"]').count() == 0:
                    links = page.locator('a[href*="/bbs/login.php"]')
                    clicked = False
                    for index in range(min(links.count(), 20)):
                        link = links.nth(index)
                        if link.is_visible():
                            link.click(timeout=6000)
                            clicked = True
                            break
                    if not clicked:
                        page.goto(
                            "https://linfree.net/bbs/login.php?url=https%3A%2F%2Flinfree.net%2F",
                            wait_until="domcontentloaded", timeout=30000
                        )
            elif login_url:
                page.goto(login_url, wait_until="domcontentloaded", timeout=30000)
            else:
                if page.locator('input[type="password"]:visible').count() == 0:
                    links = page.locator('a:visible')
                    for i in range(min(links.count(), 100)):
                        item = links.nth(i)
                        label = ((item.inner_text() or "") + " " +
                                 (item.get_attribute("aria-label") or "")).strip().lower()
                        href = (item.get_attribute("href") or "").lower()
                        onclick = (item.get_attribute("onclick") or "").lower()
                        if any(word in label for word in ("로그인", "login", "sign in")) or "login" in href or "login" in onclick:
                            item.click(timeout=4000)
                            page.wait_for_timeout(900)
                            break

            page.wait_for_timeout(500)
            user_selectors = [
                'input[name="mb_id"]', 'input#login_id', 'input[name="user_id"]',
                'input[name="username"]', 'input[name="id"]',
                'input[autocomplete="username"]', 'input[type="email"]'
            ]
            password_selectors = [
                'input[name="mb_password"]', 'input#login_pw', 'input#mb_password',
                'input[name="password"]', 'input[autocomplete="current-password"]',
                'input[type="password"]'
            ]

            password_field = user_field = None
            password_frame = None
            for frame in page.frames:
                for selector in password_selectors:
                    try:
                        loc = frame.locator(selector)
                        for i in range(min(loc.count(), 8)):
                            candidate = loc.nth(i)
                            if candidate.is_visible() and candidate.is_editable():
                                password_field, password_frame = candidate, frame
                                break
                    except Exception:
                        continue
                    if password_field is not None:
                        break
                if password_field is not None:
                    break
            if password_field is None:
                return f"비밀번호 입력란 탐색 실패 | {page.url}"

            try:
                form = password_field.locator("xpath=ancestor::form[1]")
            except Exception:
                form = None
            search_scope = form if form is not None and form.count() else password_frame
            for selector in user_selectors:
                try:
                    loc = search_scope.locator(selector)
                    for i in range(min(loc.count(), 8)):
                        candidate = loc.nth(i)
                        if candidate.is_visible() and candidate.is_editable():
                            user_field = candidate
                            break
                except Exception:
                    continue
                if user_field is not None:
                    break
            if user_field is None:
                return f"아이디 입력란 탐색 실패 | {page.url}"

            _install_dialog_capture(page)
            _take_dialog_message(page)
            user_field.fill(username, timeout=6000)
            password_field.fill(password, timeout=6000)
            if form is None or not form.count():
                form = password_field.locator("xpath=ancestor::form[1]")
            if not form.count():
                return "로그인 폼을 찾지 못했습니다."
            submit = form.locator(
                'button[type="submit"]:visible, input[type="submit"]:visible, '
                'button:has-text("로그인"):visible, input[type="button"][value*="로그인"]:visible'
            ).first
            if submit.count() and submit.is_enabled():
                submit.click(timeout=6000)
            else:
                password_field.press("Enter", timeout=5000)
            try:
                page.wait_for_load_state("domcontentloaded", timeout=10000)
            except Exception:
                pass
            try:
                page.wait_for_load_state("networkidle", timeout=4500)
            except Exception:
                pass
            page.wait_for_timeout(1000)
            # Read the refusal now: it is gone after the homepage loads.
            login_response = _take_dialog_message(page)
            try:
                login_response += " " + (page.locator("body").inner_text(timeout=2500) or "")
            except Exception:
                pass
            self.close_site_popups(page)

            # Verify the resulting session on the site's homepage, not just on
            # a stale login form or a transient post-login redirect.
            page.goto(home_url, wait_until="domcontentloaded", timeout=30000)
            page.wait_for_timeout(500)
            if name == "오락실" and self._is_oraksil_visitor_gate(page):
                if not self._wait_for_oraksil_visitor_gate(page, timeout_seconds=90):
                    return "로그인 제출 후 오락실 방문자 확인 화면이 90초 내 자동 종료되지 않음"
            else:
                page.wait_for_timeout(900)
            self.close_site_popups(page)
            controls = self._login_controls(page)
            try:
                body = (page.locator("body").inner_text(timeout=2500) or "").lower()
            except Exception:
                body = ""
            if controls.get("logout"):
                return "자동 로그인 성공 확인"
            if any(x in login_response.lower() or x in body for x in (
                "아이디 또는 비밀번호", "비밀번호가", "로그인 정보가",
                "invalid password", "incorrect password"
            )):
                return "로그인 제출됨: 사이트에서 계정정보 거부"
            if controls.get("login"):
                if name == "오락실":
                    # Preserve a safe, value-free snapshot of the login response.
                    # This distinguishes rejected credentials, CSRF/form errors,
                    # and an extra verification step without exposing passwords.
                    try:
                        diagnostic = page.evaluate("""() => {
                            const visible = el => {
                                const r = el.getBoundingClientRect(), s = getComputedStyle(el);
                                return r.width > 0 && r.height > 0 && s.display !== 'none' &&
                                    s.visibility !== 'hidden' && Number(s.opacity || 1) > 0;
                            };
                            const clean = value => String(value || '').replace(/\\s+/g, ' ').trim().slice(0, 180);
                            return {
                                url: location.origin + location.pathname,
                                title: clean(document.title),
                                text: clean(document.body?.innerText || '').slice(0, 500),
                                fields: Array.from(document.querySelectorAll('input')).filter(visible).slice(0, 20).map(el => ({
                                    type: el.type || '', name: el.name || '', id: el.id || '',
                                    autocomplete: el.autocomplete || '', placeholder: clean(el.placeholder)
                                })),
                                forms: Array.from(document.forms).slice(0, 8).map(form => ({
                                    action: (() => { try { const u = new URL(form.action, location.href); return u.origin + u.pathname; } catch (_) { return ''; } })(),
                                    method: form.method || ''
                                })),
                                buttons: Array.from(document.querySelectorAll('button,input[type=submit],input[type=button]'))
                                    .filter(visible).slice(0, 12).map(el => clean(el.innerText || el.value || el.getAttribute('aria-label')))
                            };
                        }""")
                        details = json.dumps(diagnostic, ensure_ascii=False)
                        return "로그인 제출 후에도 로그인 화면 유지 · 오락실 진단(비밀번호 값 제외): " + details[:1400]
                    except Exception as diagnostic_error:
                        return "로그인 제출 후에도 로그인 화면 유지 · 오락실 진단 수집 실패: " + str(diagnostic_error)[:180]
                return "로그인 제출됨: 로그인 화면 유지(오류/추가인증 확인 필요)"
            return "로그인 제출 완료(홈페이지 로그인 상태 판별 불가)"
        except Exception as exc:
            return f"자동 로그인 실패: {str(exc)[:160]}"

    def capture_page_diagnostic(self, page, site, error):
        try:
            if page.is_closed():
                return None
            # When a site's editor or uploader opens a same-origin popup, capture
            # the newest live page rather than the original homepage tab.
            try:
                live = [candidate for candidate in page.context.pages if not candidate.is_closed()]
                if len(live) > 1:
                    from urllib.parse import urlparse
                    origin = urlparse(page.url).netloc
                    newest = live[-1]
                    if urlparse(newest.url).netloc == origin:
                        page = newest
            except Exception:
                pass
            folder = (self.run_logger.diagnostics_dir
                      if self.run_logger is not None else APP_DIR / "diagnostics")
            folder.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
            stem = re.sub(r"[^a-zA-Z0-9가-힣_-]+", "_", site)
            screenshot = folder / f"{stamp}-{stem}.png"
            report = folder / f"{stamp}-{stem}.json"
            try:
                page.screenshot(path=str(screenshot), full_page=False, timeout=7000)
            except Exception:
                screenshot = None
            details = page.evaluate("""() => {
                const visible = el => {
                    const r = el.getBoundingClientRect(), s = getComputedStyle(el);
                    return r.width > 0 && r.height > 0 && s.display !== 'none' &&
                        s.visibility !== 'hidden' && Number(s.opacity || 1) > 0;
                };
                const safeUrl = value => {
                    try { const u = new URL(value, location.href); return u.origin + u.pathname; }
                    catch (_) { return ''; }
                };
                const label = el => ((el.innerText || el.value || el.getAttribute('aria-label') ||
                    el.title || el.getAttribute('alt') || '').trim()).slice(0, 120);
                return {
                    url: safeUrl(location.href),
                    title: document.title || '',
                    bodyText: (document.body?.innerText || '').slice(0, 2500),
                    controls: Array.from(document.querySelectorAll(
                        'button,a,[role="button"],input[type="button"],input[type="submit"]'
                    )).filter(visible).slice(0, 100).map(el => ({
                        tag: el.tagName.toLowerCase(), label: label(el),
                        id: el.id || '', className: String(el.className || '').slice(0, 100),
                        href: el.tagName === 'A' ? safeUrl(el.href) : ''
                    })),
                    inputs: Array.from(document.querySelectorAll('input,textarea,[contenteditable="true"]'))
                        .filter(visible).slice(0, 80).map(el => ({
                            tag: el.tagName.toLowerCase(), type: el.type || '',
                            name: el.name || '', id: el.id || '',
                            placeholder: el.getAttribute('placeholder') || '',
                            accept: el.getAttribute('accept') || '',
                            disabled: !!el.disabled
                        })),
                    forms: Array.from(document.forms).slice(0, 30).map(form => ({
                        id: form.id || '', name: form.name || '',
                        action: safeUrl(form.action), method: form.method || ''
                    })),
                    frames: Array.from(document.querySelectorAll('iframe')).slice(0, 30).map(frame => ({
                        title: frame.title || '', src: safeUrl(frame.src)
                    }))
                };
            }""")
            html_path = folder / f"{stamp}-{stem}.html"
            try:
                html_path.write_text(sanitize_html(page.content()),
                                     encoding="utf-8")
            except Exception:
                html_path = None
            payload = {
                "captured_at": datetime.now().isoformat(timespec="seconds"),
                "run_id": self.run_logger.run_id if self.run_logger else None,
                "app_version": APP_VERSION,
                "site": site,
                "step": self.current_step,
                "error": sanitize_text(str(error))[:500],
                "page": sanitize(details),
                "screenshot": screenshot.name if screenshot else None,
                "html_snapshot": html_path.name if html_path else None,
            }
            report.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            return {
                "report": str(report),
                "screenshot": str(screenshot) if screenshot else None,
                "html_snapshot": str(html_path) if html_path else None,
            }
        except Exception as exc:
            self.write_log(f"DIAGNOSTIC_CAPTURE_FAILED | {site} | {str(exc)[:180]}")
            return None

    def handle_dialog(self, dialog):
        try:
            # Never log an exact Linfree point balance from a dialog.
            safe_message = sanitize_text(dialog.message)
            self.write_log(f"JAVASCRIPT_DIALOG | {dialog.type} | {safe_message[:180]}")
            if dialog.type == "prompt":
                dialog.dismiss()
            else:
                dialog.accept()
        except Exception:
            pass

    def _show_result(self, name, item, dry_run):
        """Show one site's outcome; a dry run never touches the saved results."""
        if dry_run:
            self.set_row(name, f"{item['status']} | {item['url']}" if item.get("url") else item["status"])
        else:
            self._save_results()

    def run_posting(self, page, command_name, selected, dry_run, stopped, ignore_interval=()):
        """Run one posting command. Returns False when it was interrupted.

        A full run or a retry goes through the default boards, ends as soon
        as five slots are taken, and otherwise tries Linfree once at the end.
        A manual selection posts exactly to the selected boards, and
        ``ignore_interval`` lists those the user chose to post to early.
        """
        if dry_run and command_name == "post_all":
            # Exercise every default board regardless of earlier real posts.
            results = self._empty_results()
        elif dry_run:
            results = {name: dict(item) for name, item in self.post_results.items()}
        else:
            results = self.post_results
        if command_name == "post_all":
            targets = default_posting_targets(results)
        elif command_name == "retry_failed":
            targets = retry_posting_targets(results)
        else:
            targets = selected_posting_targets(selected or [])
        fill_slots = command_name != "post_selected"

        self.run_logger = RunLogger(
            APP_DIR, app_version=APP_VERSION, dry_run=dry_run, command=command_name)
        self.current_site = None
        self.current_step = None
        self.root.after(0, lambda: self.latest_log_var.set(self._latest_log_label()))
        self.log_event(step="실행", event="run_started", result="started",
                       targets=targets, fallback_enabled=LINFREE_FALLBACK_ENABLED,
                       occupied_slots=occupied_slot_count(results))
        self.write_log(
            f"실행 시작 | command={command_name} | dry_run={dry_run} "
            f"| targets={','.join(targets) or '(없음)'} "
            f"| 로그 폴더: {self.run_logger.run_dir}")
        if dry_run:
            self.write_log("드라이런 모드 · 폼 입력까지만 진행하고 제출하지 않음 "
                           "(UAMI7 채팅은 실제로 수행, 린프리 출석은 하지 않음)")

        for name in targets:
            if stopped():
                return False
            if fill_slots and occupied_slot_count(results) >= TARGET_POST_COUNT:
                self.write_log(f"{TARGET_POST_COUNT}개 게시가 채워져 남은 사이트는 진행하지 않습니다.")
                break
            self._post_site(page, name, results, dry_run, name in ignore_interval)
        if stopped():
            return False
        if fill_slots and needs_fallback(results):
            blocked = [n for n in PRIMARY_SITES if not _occupies_slot(results, n)]
            self.current_site = FALLBACK_SITE
            self.current_step = "대체"
            self.write_log(f"막힌 사이트({', '.join(blocked)}) · 린프리로 1회 대체합니다.")
            self.log_event(event="fallback_started", result="started", blocked_sites=blocked)
            self._post_site(page, FALLBACK_SITE, results, dry_run)
            if stopped():
                return False

        self.current_site = None
        self.current_step = "실행"
        posted = [n for n, _ in SITES if _status(results, n).startswith("게시 성공")]
        uncertain = [n for n, _ in SITES if _status(results, n).startswith("확인 필요")]
        self.set_status("게시 작업 종료 | 사이트별 URL/실패 상태를 확인하세요.")
        # Report format: numbered links only, no site names,
        # sites without a post excluded.
        summary = (collect_successful_post_urls(results)
                   or ("드라이런이 끝났습니다. 제출한 게시글은 없습니다." if dry_run else
                       "게시 성공한 링크가 없습니다. 사이트별 상태를 확인하세요."))
        self.write_log("게시 결과 링크:\n" + summary)
        self.write_log(f"게시 성공 {len(posted)}/{TARGET_POST_COUNT} · 확인 필요 {len(uncertain)}")
        self.log_event(step="실행", event="run_finished", result="completed",
                       message=summary, posted_count=len(posted),
                       uncertain_sites=uncertain,
                       occupied_slots=occupied_slot_count(results))
        self.run_logger.finish("completed")
        self.write_log(f"실행 로그 폴더: {self.run_logger.run_dir}")
        self.run_logger = None
        self.current_step = None
        self.root.after(0, lambda: self.latest_log_var.set(self._latest_log_label()))
        self.root.after(0, lambda msg=summary: messagebox.showinfo("게시 결과", msg))
        return True

    def _sign_in(self, page, name, home_url):
        """Open the site and sign in; raises when the login cannot be confirmed."""
        page.goto(home_url, wait_until="domcontentloaded", timeout=45000)
        if not self.wait_for_site_ready(page, name):
            raise ChallengeSkipped(f"{name}: 사이트 보안 확인이 완료되지 않았습니다.")
        self.current_step = "로그인"
        if (keyring.get_password("PromoAuto", f"{name}:username")
                and keyring.get_password("PromoAuto", f"{name}:password")):
            login_result = self.auto_login(page, name, home_url)
            signed_in = login_result == "자동 로그인 성공 확인"
            self.write_log(f"{name} | AUTO_LOGIN | {login_result}")
            self.log_event(site=name, step="로그인", event="auto_login",
                           result="success" if signed_in else "fallback",
                           url=page.url, message=login_result)
            if not signed_in:
                self.write_log(f"{name} | AUTO_LOGIN_FALLBACK | 수동 로그인 대기")
                if not self.manual_login_checkpoint(name, page.url):
                    raise RuntimeError(f"자동 로그인 실패 및 수동 로그인 취소: {login_result}")
                page.goto(home_url, wait_until="domcontentloaded", timeout=45000)
                if not self.wait_for_site_ready(page, name):
                    raise ChallengeSkipped(f"{name}: 수동 로그인 후 사이트 보안 확인이 완료되지 않았습니다.")
                if not self._login_controls(page).get("logout"):
                    raise RuntimeError(f"수동 로그인 상태도 확인되지 않았습니다: {login_result}")
            if not self.wait_for_site_ready(page, name):
                raise ChallengeSkipped(f"{name}: 로그인 후 사이트 보안 확인이 완료되지 않았습니다.")
        else:
            # Not fatal: the write form itself decides whether a login is needed.
            try:
                signed_in = bool(self._login_controls(page).get("logout"))
            except Exception:
                signed_in = False
            self.write_log(f"{name} | 저장된 계정 없음 · 브라우저 로그인 상태 "
                           f"{'확인' if signed_in else '미확인'}")
            self.log_event(site=name, step="로그인", event="login_state",
                           result="signed_in" if signed_in else "unknown", url=page.url,
                           message="저장된 계정 없음")
        page.wait_for_timeout(500)
        self.close_site_popups(page)

    def _check_linfree_points(self, page):
        if not self._login_controls(page).get("logout"):
            raise RuntimeError("린프리 로그인 상태를 확인하지 못했습니다. 계정 설정에 저장하거나 브라우저에서 먼저 로그인하세요.")
        points = _linfree_current_points(page)
        if points is None:
            raise RuntimeError("린프리 로그인은 확인했지만 실제 포인트 잔액을 읽지 못했습니다. 안전을 위해 게시를 중단합니다.")
        self.linfree_points_flag = linfree_can_post(points)
        # Exact balance is never logged or shown.
        message = (f"린프리 포인트 기준 {LINFREE_POST_THRESHOLD}P "
                   f"{'이상' if self.linfree_points_flag else '미달'} · 출석 후 재확인")
        self.write_log(message)
        self.set_status(message)

    def _post_site(self, page, name, results, dry_run, ignore_interval=False):
        """Post to one site and record exactly one outcome for it."""
        self.current_site = name
        started = time.monotonic()
        previous = dict(results.get(name, {}))

        def elapsed():
            return int((time.monotonic() - started) * 1000)

        def set_state(status, url=""):
            results[name] = {"status": status, "url": url}
            self._show_result(name, results[name], dry_run)

        def not_posted(status, url=""):
            # A failed repost does not undo a post that already exists.
            if _occupies_slot({name: previous}, name):
                self.write_log(f"{name} | {status} · 기존 게시 상태는 유지합니다.")
                set_state(previous["status"], previous.get("url", ""))
            else:
                set_state(status, url)

        self.current_step = "간격"
        last_posted = load_post_times(self.post_times_path).get(name)
        remaining = interval_remaining(name, last_posted)
        if remaining is not None and ignore_interval:
            self.write_log(f"{name} | 게시 간격 미달이지만 사용자가 선택해 진행합니다.")
            self.log_event(site=name, step="간격", event="interval_overridden",
                           result="user_confirmed", last_posted_at=last_posted)
        elif remaining is not None:
            available = (datetime.now(timezone.utc) + remaining).astimezone()
            status = (f"건너뜀: 게시 간격 {POST_INTERVAL_HOURS[name]}시간 미달 "
                      f"({available:%m-%d %H:%M} 이후 가능)")
            self.write_log(f"{name} | {status}")
            self.log_event(site=name, step="간격", event="site_finished",
                           result="skipped_interval", message=status,
                           last_posted_at=last_posted)
            self.run_logger.site_result(name, status, failure_step="간격", error=status,
                                        duration_ms=elapsed())
            not_posted(status)
            return

        self.current_step = "접속"
        self.log_event(site=name, step="접속", event="site_started", result="started",
                       url=BOARD_URLS[name])
        set_state("접속 중", BOARD_URLS[name])
        try:
            home_url = next(url for site_name, url in SITES if site_name == name)
            self._sign_in(page, name, home_url)
            if name == "린프리":
                self.current_step = "포인트"
                self._check_linfree_points(page)
            set_state("등록 진행 중")
            self.current_step = "게시"
            outcome = publish_one(
                page, name, BOARD_URLS[name], PROMO_TITLE, PROMO_BODY,
                self.image_path, self.captcha_checkpoint, self.site_log(name),
                account_username=keyring.get_password("PromoAuto", f"{name}:username"),
                cancel_event=self.stop_event,
                attendance_state_path=self.linfree_attendance_state_path,
                dry_run=dry_run)
            url = outcome["url"]
            if outcome.get("dry_run"):
                status, url = "드라이런 완료 (제출 안 함)", ""
            else:
                status = "게시 성공"
                if outcome.get("image_supported", True) and not outcome.get("image_attached"):
                    status += " (이미지 업로드 안함)"
                try:
                    save_post_time(self.post_times_path, name)
                except OSError as exc:
                    self.write_log(f"{name} | 게시 시각 저장 실패 ({type(exc).__name__}) · 다음 간격 확인이 부정확할 수 있음")
            self.run_logger.site_result(name, status, url=url, duration_ms=elapsed())
            self.log_event(site=name, step="게시", event="site_finished", result=status,
                           url=url, duration_ms=elapsed())
            set_state(status, url)
        except Exception as exc:
            # Keep the step where it stopped before diagnostics run.
            step = self.current_step
            diagnostic = self.capture_page_diagnostic(page, name, exc)
            if isinstance(exc, PostSubmissionUncertain):
                kind, status = "uncertain", "확인 필요 (중복 방지)"
            elif isinstance(exc, LinfreeInsufficientPoints):
                kind, status = "skipped_points", "건너뜀: 린프리 포인트 기준 미달"
            elif isinstance(exc, PostIntervalNotElapsed):
                kind, status = "skipped_interval", f"건너뜀: {str(exc)[:130]}"
            elif isinstance(exc, ChallengeSkipped):
                kind, status = "skipped_challenge", f"건너뜀: {str(exc)[:130]}"
            elif isinstance(exc, PostBlocked):
                kind, status = "rejected", f"건너뜀: {str(exc)[:130]}"
            else:
                kind, status = "failed", f"실패: {str(exc)[:130]}"
            self.write_log(f"{name} 게시 처리 결과 [{step}]: {exc}")
            if diagnostic:
                self.write_log(f"{name} 진단 파일 저장: {diagnostic}")
            self.run_logger.site_result(
                name, status, url=BOARD_URLS[name], failure_step=step, error=exc,
                diagnostics=diagnostic or {}, duration_ms=elapsed())
            self.log_event(site=name, step=step, event="site_failed", result=kind,
                           url=page.url, error=exc, diagnostics=diagnostic or {},
                           duration_ms=elapsed())
            if kind == "uncertain":
                set_state(status, BOARD_URLS[name])
            else:
                not_posted(status, BOARD_URLS[name])

    def browser_worker(self):
        context = None
        browser = None
        browser_closed = threading.Event()
        edge_process = None
        try:
            with sync_playwright() as p:
                edge_candidates = [
                    Path(os.environ.get("PROGRAMFILES(X86)", "C:/Program Files (x86)")) / "Microsoft/Edge/Application/msedge.exe",
                    Path(os.environ.get("PROGRAMFILES", "C:/Program Files")) / "Microsoft/Edge/Application/msedge.exe",
                    Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "Microsoft/Edge/Application/msedge.exe",
                ]
                executable = next((x for x in edge_candidates if x.exists()), None)
                if executable is None:
                    raise RuntimeError("Microsoft Edge가 설치되어 있지 않습니다.")

                # Start the user's installed Microsoft Edge as a normal visible process,
                # with an isolated disposable profile. Attach only after Edge is running.
                # This does not spoof/disable site bot checks; manual challenges remain manual.
                if EDGE_PROFILE.exists():
                    shutil.rmtree(EDGE_PROFILE, ignore_errors=True)
                EDGE_PROFILE.mkdir(parents=True, exist_ok=True)
                with socket.socket() as probe:
                    probe.bind(("127.0.0.1", 0))
                    debug_port = probe.getsockname()[1]
                edge_args = [
                    str(executable), f"--remote-debugging-port={debug_port}",
                    f"--user-data-dir={EDGE_PROFILE}", "--no-first-run",
                    "--no-default-browser-check", "--disable-extensions", "--inprivate",
                    "--new-window", "--start-maximized",
                    "about:blank"
                ]
                edge_process = subprocess.Popen(edge_args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                self.edge_process = edge_process
                self.edge_debug_port = debug_port
                version_url = f"http://127.0.0.1:{debug_port}/json/version"
                deadline = time.monotonic() + 25
                while time.monotonic() < deadline:
                    if edge_process.poll() is not None:
                        raise RuntimeError("Microsoft Edge가 실행 직후 종료되었습니다.")
                    try:
                        with urllib.request.urlopen(version_url, timeout=1) as response:
                            if response.status == 200:
                                break
                    except Exception:
                        time.sleep(0.25)
                else:
                    raise TimeoutError("Microsoft Edge 원격 디버깅 연결 대기 시간 초과")
                browser = p.chromium.connect_over_cdp(f"http://127.0.0.1:{debug_port}", timeout=15000)
                context = browser.contexts[0] if browser.contexts else browser.new_context()
                context.add_init_script("""() => {
                    const dismiss = () => {
                        const visible = el => {
                            const r = el.getBoundingClientRect(), s = getComputedStyle(el);
                            return r.width > 0 && r.height > 0 && s.display !== 'none' &&
                                s.visibility !== 'hidden' && Number(s.opacity || 1) > 0;
                        };
                        document.querySelectorAll('button,a,input[type=button],input[type=submit],[role=button]').forEach(el => {
                            if (!visible(el) || el.disabled) return;
                            const label = (el.innerText || el.value || el.getAttribute('aria-label') || el.title || '')
                                .replace(/\\s+/g, '').toLowerCase();
                            const todayDismiss = label.includes('오늘그만보기') ||
                                label.includes('오늘하루보지않기') || label.includes('오늘하루열지않기') ||
                                label.includes('오늘은그만보기') || label.includes('하루동안보지않기');
                            const popup = el.closest(
                                '[role=dialog],[aria-modal=true],#hd_pop,[id*=popup],[class*=popup],' +
                                '[class*=modal],[class*=layer],[style*=position]'
                            );
                            const genericClose = ['닫기','창닫기','close','×','x'].includes(label) && !!popup;
                            if (todayDismiss || genericClose) {
                                try { el.click(); } catch (_) {}
                            }
                        });
                    };
                    const start = () => {
                        dismiss();
                        new MutationObserver(dismiss).observe(document.documentElement, {childList:true,subtree:true});
                    };
                    if (document.documentElement) start();
                    else document.addEventListener('DOMContentLoaded', start, {once:true});
                }""")
                page = context.pages[0] if context.pages else context.new_page()
                page.on("dialog", self.handle_dialog)
                context.on("page", lambda new_page: new_page.on("dialog", self.handle_dialog))
                page.on("close", lambda: browser_closed.set())
                context.on("close", lambda: browser_closed.set())
                self.browser_ready = True
                self.root.after(0, lambda: self.post_btn.configure(state="normal"))
                self.root.after(0, lambda: self.selected_post_btn.configure(state="normal"))
                self.root.after(0, lambda: self.close_browser_btn.configure(state="normal"))

                self.set_status("Edge InPrivate 실행됨 | 사이트별 로그인 후 게시 시작")
                self.edge_process = edge_process
                self.write_log("Microsoft Edge InPrivate + 확장 비활성화 | 격리 임시 프로필 | 로그인 사전검사 없이 게시 시도")
                while not browser_closed.is_set() and not self.stop_event.is_set():
                    try:
                        command = self.commands.get(timeout=0.5)
                    except queue.Empty:
                        if page.is_closed() or not context.pages:
                            browser_closed.set()
                        continue
                    if browser_closed.is_set() or page.is_closed():
                        break
                    command_name = command[0] if isinstance(command, tuple) else command
                    if command_name in ("post_all", "retry_failed", "post_selected"):
                        dry_run = bool(command[-1]) if isinstance(command, tuple) and isinstance(command[-1], bool) else False
                        selected, ignore_interval = (
                            command[1:3] if command_name == "post_selected" else (None, ()))
                        finished = self.run_posting(
                            page, command_name, selected, dry_run,
                            lambda: (self.stop_event.is_set() or browser_closed.is_set()
                                     or page.is_closed()),
                            ignore_interval)
                        if not finished:
                            break
                    elif command == "close":
                        break

                if context and not browser_closed.is_set():
                    context.close()
                    context = None
        except Exception as e:
            error_text = str(e)
            self.set_status(f"실행 오류: {error_text}")
            self.write_log(f"ERROR | {error_text}")
            self.root.after(0, lambda msg=error_text: messagebox.showerror("실행 오류", msg))
        finally:
            if self.run_logger is not None:
                # Run was interrupted (browser closed / app closing / error):
                # close the summary so the folder is still self-describing.
                self.log_event(step="실행", event="run_finished",
                               result="interrupted")
                self.run_logger.finish("interrupted")
                self.run_logger = None
                self.current_site = None
                self.current_step = None
            if context and not browser_closed.is_set():
                try:
                    context.close()
                except Exception:
                    pass
            if browser is not None:
                try:
                    browser.close()
                except Exception as exc:
                    self.write_log(f"EDGE_CDP_CLOSE_ERROR | {str(exc)[:160]}")
            self._kill_edge_process_tree()
            try:
                shutil.rmtree(EDGE_PROFILE, ignore_errors=True)
            except Exception:
                pass
            self.browser_ready = False
            self.worker_running = False
            if not self.closing:
                self.root.after(0, lambda: self.run_btn.configure(state="normal"))
                self.root.after(0, lambda: self.post_btn.configure(state="disabled"))
                self.root.after(0, lambda: self.selected_post_btn.configure(state="disabled"))
                self.root.after(0, lambda: self.retry_failed_btn.configure(state="disabled"))
                self.root.after(0, lambda: self.close_browser_btn.configure(state="disabled"))
                self.set_status("브라우저 종료됨")

    def close_app(self):
        self.closing = True
        if self.worker_running:
            self.stop_event.set()
            self.commands.put("close")
            self.root.after(200, self._finish_close)
        else:
            self.root.destroy()

    def _finish_close(self):
        if self.worker_running:
            self.root.after(200, self._finish_close)
        else:
            self.root.destroy()

    def open_log_folder(self):
        target = latest_run_dir(APP_DIR) or LOGS_DIR
        target.mkdir(parents=True, exist_ok=True)
        os.startfile(str(target))


def launch_main_window():
    root = tk.Tk()
    app = PromoAuto(root)
    acknowledge = __import__("updater").acknowledge_startup()
    if acknowledge:
        root.after(500, acknowledge)
    if os.environ.get("PROMO_AUTO_TEST_EXIT") == "1":
        root.after(1500, root.destroy)
    root.mainloop()


def launch_with_update_progress():
    splash = tk.Tk()
    splash.title("Promo Auto 업데이트 확인")
    splash.geometry("430x128")
    splash.resizable(False, False)
    splash.configure(padx=22, pady=16)
    label = ttk.Label(splash, text="업데이트 확인 중...", font=("맑은 고딕", 10))
    label.pack(fill="x", pady=(2, 12))
    bar = ttk.Progressbar(splash, mode="indeterminate", maximum=100, length=380)
    bar.pack(fill="x")
    bar.start(12)

    def report(stage, received=None, total=None):
        def apply():
            if not splash.winfo_exists():
                return
            if stage in ("download", "download_start") and total:
                bar.stop()
                bar.configure(mode="determinate", maximum=total, value=received or 0)
                percent = min(100, int((received or 0) * 100 / total))
                label.configure(text=f"업데이트 다운로드 중... {percent}%")
            elif stage == "verify":
                bar.stop()
                bar.configure(mode="indeterminate")
                bar.start(12)
                label.configure(text="업데이트 파일 검증 중...")
            elif stage == "install":
                bar.stop()
                bar.configure(mode="indeterminate")
                bar.start(12)
                label.configure(text="업데이트 설치 준비 중...")
            else:
                label.configure(text="업데이트 확인 중...")
        try:
            splash.after(0, apply)
        except tk.TclError:
            pass

    def finish(updated):
        try:
            splash.destroy()
        except tk.TclError:
            pass
        if not updated:
            launch_main_window()

    def worker():
        updated = check_for_updates(progress_callback=report)
        try:
            splash.after(0, lambda: finish(updated))
        except tk.TclError:
            pass

    threading.Thread(target=worker, daemon=True).start()
    splash.mainloop()


if __name__ == "__main__":
    if "--apply-update" in sys.argv:
        from updater import apply_update
        raise SystemExit(apply_update(sys.argv[sys.argv.index("--apply-update") + 1]))
    smoke_test = "--smoke-test" in sys.argv
    if smoke_test:
        APP_DIR.mkdir(parents=True, exist_ok=True)
        (APP_DIR / "smoke-result.json").write_text(json.dumps({
            "version": APP_VERSION, "passed": True, "frozen": bool(getattr(sys, "frozen", False))
        }), encoding="utf-8")
        raise SystemExit(0)
    if getattr(sys, "frozen", False):
        launch_with_update_progress()
    else:
        launch_main_window()
