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
from datetime import datetime
from playwright.sync_api import sync_playwright
import keyring
from updater import APP_VERSION, check_for_updates
from posting import BOARD_URLS, PROMO_TITLE, PROMO_BODY, publish_one, PostSubmissionUncertain

SITES = [
    ("프리베네", "https://freebene.com/"),
    ("프리월드", "https://free-world.xyz/"),
    ("린프리", "https://linfree.net/"),
    ("투데이존", "https://todayzo.net/"),
    ("오락실", "https://oraksil.cc/"),
]
LOGIN_URLS = {
    "프리베네": "https://freebene.com/bbs/login.php",
    "프리월드": "https://free-world.xyz/index.php?act=dispMemberLoginForm",
    "린프리": "https://linfree.net/bbs/login.php",
    "투데이존": "https://todayzo.net/bbs/login.php",
    "오락실": "https://oraksil.cc/bbs/login.php",
}
APP_DIR = Path(os.environ.get("PROMO_AUTO_DATA_DIR") or (Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "PromoAuto"))
PROFILE = APP_DIR / "browser-profile"
EDGE_PROFILE = APP_DIR / "edge-session"
LOG = APP_DIR / "promo-auto.log"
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

        self.tree = ttk.Treeview(root, columns=("state", "detail"), show="headings", height=8, selectmode="extended")
        self.tree.heading("state", text="사이트")
        self.tree.heading("detail", text="게시 결과 / URL")
        self.tree.column("state", width=150, anchor="center")
        self.tree.column("detail", width=900)
        self.tree.pack(fill="both", expand=True, padx=16, pady=12)
        self.tree.bind("<Double-1>", self.copy_post_url)

        self.row_details = {}
        for name, _ in SITES:
            self.row_details[name] = "미등록"
            self.tree.insert("", "end", iid=name, values=(name, "미등록"))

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
        self.reset_state_btn = ttk.Button(buttons, text="게시 상태 초기화", command=self.reset_post_states)
        self.reset_state_btn.pack(side="left", padx=5)
        self.credentials_btn = ttk.Button(buttons, text="계정 설정", command=self.configure_credentials)
        self.credentials_btn.pack(side="left", padx=5)
        self.close_browser_btn = ttk.Button(buttons, text="브라우저 종료", command=self.stop_browser, state="disabled")
        self.close_browser_btn.pack(side="left", padx=5)
        ttk.Button(buttons, text="로그 폴더 열기", command=self.open_log_folder).pack(side="left", padx=5)

        ttk.Label(
            root,
            text="계정 정보는 Windows 자격 증명 관리자에 저장됩니다. 브라우저 로그인 세션은 실행 종료 시 삭제되어 매번 새로 로그인해야 합니다.\n"
                 "홍보 이미지 선택은 자동 저장됩니다. CAPTCHA·추가 인증은 Edge에서 직접 처리하며, 게시 여부가 불명확하면 중복 방지를 위해 자동 재시도하지 않습니다.",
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
        self.post_results = {name: {"status": "미등록", "url": ""} for name, _ in SITES}
        try:
            saved = json.loads(self.results_path.read_text(encoding="utf-8"))
            for name in self.post_results:
                if name in saved and isinstance(saved[name], dict):
                    self.post_results[name] = saved[name]
                    old_status = str(self.post_results[name].get("status", ""))
                    if old_status in ("로그인 확인 중", "등록 진행 중"):
                        self.post_results[name]["status"] = "확인 필요 (이전 실행 중단)"
                    self.set_row(name, self._result_label(name))
        except Exception:
            pass
    def write_log(self, text):
        try:
            APP_DIR.mkdir(parents=True, exist_ok=True)
            with self.log_lock:
                with LOG.open("a", encoding="utf-8") as f:
                    f.write(f"[{datetime.now().isoformat(timespec='seconds')}] {text}\n")
        except Exception:
            pass

    def set_status(self, value):
        self.root.after(0, lambda v=value: self.status.set(v))

    def set_row(self, name, detail):
        self.row_details[name] = detail
        self.root.after(0, lambda n=name, d=detail: self.tree.item(n, values=(n, d)))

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
        failed = any(str(v.get("status", "")).startswith("실패") for v in self.post_results.values())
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
            messagebox.showinfo("브라우저 필요", "먼저 Edge 브라우저를 여세요. 사이트 로그인은 브라우저에서 직접 진행하면 됩니다.")
            return
        self.commands.put("post_all")
        if not self.image_path or not Path(self.image_path).is_file():
            self.set_status("홍보 이미지 없음: 이미지 업로드 없이 게시를 진행하고 결과에 표시합니다.")
        else:
            self.set_status("5개 사이트 게시 준비 중...")

    def retry_failed(self):
        if self.browser_ready:
            self.commands.put("retry_failed")
            self.set_status("실패 사이트만 재등록 준비 중...")

    def post_selected(self):
        if not self.browser_ready:
            messagebox.showinfo("브라우저 필요", "먼저 Edge 브라우저를 여세요.")
            return
        names = list(self.tree.selection())
        if not names:
            messagebox.showinfo("사이트 선택", "Ctrl 또는 Shift를 이용해 게시할 사이트를 선택하세요.")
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
        self.commands.put(("post_selected", names))
        self.set_status("선택한 사이트 게시 준비 중...")

    def captcha_checkpoint(self, site, stage, url):
        event = threading.Event()
        answer = {"ok": False}
        def ask():
            answer["ok"] = messagebox.askokcancel(
                f"{site} 봇 확인 필요",
                f"{site}에서 사람 인증이 필요합니다.\n\n브라우저에서 인증을 직접 완료한 뒤 확인을 누르세요.\n단계: {stage}\n{url}\n\n취소하면 이 사이트 등록은 중단됩니다."
            )
            event.set()
        self.root.after(0, ask)
        while not event.wait(0.25):
            if self.stop_event.is_set():
                return False
        return answer["ok"]

    def uami_greeting_checkpoint(self, page):
        # The homepage chat lives in an iframe. Prioritize the known main.chat
        # root inside each frame, then fall back to a chat-labelled container.
        page.goto("https://uami7.net/", wait_until="domcontentloaded", timeout=45000)
        self.close_site_popups(page)
        messages = ("11", "22", "33")
        finder = r"""() => {
            const visible = el => {
                if (!el || !el.getClientRects().length) return false;
                const s = getComputedStyle(el);
                return s.visibility !== 'hidden' && s.display !== 'none' && Number(s.opacity || 1) > 0;
            };
            const path = el => {
                const parts = [];
                let node = el;
                while (node && node.nodeType === 1 && parts.length < 9) {
                    if (node.id) { parts.unshift('#' + CSS.escape(node.id)); break; }
                    let n = 1, sib = node;
                    while ((sib = sib.previousElementSibling)) if (sib.tagName === node.tagName) n++;
                    parts.unshift(node.tagName.toLowerCase() + ':nth-of-type(' + n + ')');
                    node = node.parentElement;
                }
                return parts.join(' > ');
            };
            const chatRoot = document.querySelector('main.chat') ||
                document.querySelector('main[class~="chat"]') ||
                document.querySelector('[class~="chat"]');
            const candidates = Array.from((chatRoot || document).querySelectorAll(
                'textarea,input:not([type="hidden"]):not([type="password"]):not([type="submit"]):not([type="button"]),' +
                '[contenteditable="true"],[role="textbox"],[data-placeholder]'
            ));
            for (const el of candidates) {
                if (!visible(el) || el.disabled || el.readOnly) continue;
                const rect = el.getBoundingClientRect();
                // main.chat descendants are authoritative; iframe geometry may differ.
                if (!chatRoot && (rect.left > innerWidth * 0.58 || rect.width > innerWidth * 0.72)) continue;
                const hint = ((el.getAttribute('placeholder') || '') + ' ' +
                    (el.getAttribute('aria-label') || '') + ' ' +
                    (el.getAttribute('title') || '') + ' ' +
                    (el.getAttribute('data-placeholder') || '')).toLowerCase();
                let parent = el.parentElement, container = chatRoot || null;
                if (!container) for (let depth = 0; parent && depth < 10; depth++, parent = parent.parentElement) {
                    const meta = ((parent.id || '') + ' ' + (parent.className || '') + ' ' +
                        (parent.getAttribute('aria-label') || '')).toString().toLowerCase();
                    if (/(chat|talk|message|messenger|msg|채팅|대화|메시지)/i.test(meta) ||
                        /(chat|message|채팅|대화|메시지)/i.test(hint)) { container = parent; break; }
                }
                if (!container || !visible(container)) continue;
                const buttons = Array.from(container.querySelectorAll(
                    'button,a,[role="button"],input[type="button"],input[type="submit"]'
                ));
                let send = buttons.find(btn => visible(btn) &&
                    /(전송|보내기|send|입력|등록)/i.test(
                        ((btn.innerText || '') + ' ' + (btn.value || '') + ' ' +
                         (btn.getAttribute('aria-label') || '') + ' ' + (btn.title || '')).trim()
                    ));
                if (!send) {
                    const form = el.closest('form') || container.querySelector('form');
                    if (form) send = form.querySelector('button[type="submit"],input[type="submit"]');
                }
                const history = container.cloneNode(true);
                history.querySelectorAll('input,textarea,[contenteditable="true"],[role="textbox"]').forEach(node => node.remove());
                const existingText = history.innerText || '';
                return {
                    input: path(el), container: path(container),
                    send: send && visible(send) ? path(send) : null,
                    existingText,
                    hint, tag: el.tagName.toLowerCase()
                };
            }
            return null;
        }"""
        # Give delayed iframe/chat bootstrapping a reasonable chance before
        # reporting a missing input. Keep the browser on the homepage.
        chat_ready = False
        chat_deadline = time.monotonic() + 45
        while time.monotonic() < chat_deadline and not self.stop_event.is_set():
            for frame in page.frames:
                try:
                    if frame.locator("main.chat").count() or frame.locator("main[class~='chat']").count():
                        found = frame.evaluate(finder)
                        if found:
                            chat_ready = True
                            break
                except Exception:
                    pass
            if chat_ready:
                break
            page.wait_for_timeout(1000)
        if not chat_ready:
            frame_info = []
            for frame in page.frames:
                try:
                    frame_info.append({
                        "url": frame.url,
                        "chat": frame.locator("main.chat, main[class~='chat']").count(),
                        "text_inputs": frame.locator(
                            "textarea,input:not([type='hidden']):not([type='password']):not([type='submit']):not([type='button']),[contenteditable='true'],[role='textbox']"
                        ).count(),
                        "visible_inputs": frame.locator(
                            "textarea:visible,input:visible:not([type='hidden']):not([type='password']):not([type='submit']):not([type='button']),[contenteditable='true']:visible,[role='textbox']:visible"
                        ).count()
                    })
                except Exception:
                    pass
            self.write_log("UAMI7_CHAT_DIAGNOSTIC | " + json.dumps(frame_info, ensure_ascii=False))
        for index, message in enumerate(messages, 1):
            if self.stop_event.is_set():
                raise RuntimeError("UAMI7 채팅 단계가 사용자 요청으로 취소되었습니다.")
            target = None
            target_frame = None
            for frame in page.frames:
                try:
                    # The observed UAMI structure is main.chat inside an iframe.
                    # Search that root first; only then use the legacy heuristic.
                    roots = frame.locator("main.chat")
                    if roots.count():
                        found = frame.evaluate(finder)
                        if found:
                            target, target_frame = found, frame
                            break
                    found = frame.evaluate(finder)
                    if found:
                        target, target_frame = found, frame
                        break
                except Exception:
                    continue
            if not target:
                raise RuntimeError(
                    "UAMI7: 좌측 채팅 입력란을 찾지 못했습니다. 채팅창이 로드되지 않았거나 로그인 상태가 아닙니다."
                )
            field = target_frame.locator(target["input"]).first
            if not field.count() or not field.is_visible() or not field.is_editable():
                raise RuntimeError("UAMI7: 좌측 채팅 입력란은 찾았지만 입력할 수 없는 상태입니다.")
            before_count = (target.get("existingText") or "").count(message)
            field.fill(message, timeout=5000)
            if target.get("send"):
                send = target_frame.locator(target["send"]).first
                if not send.count() or not send.is_visible() or not send.is_enabled():
                    raise RuntimeError("UAMI7: 채팅 전송 버튼이 비활성 상태입니다.")
                send.click(timeout=5000)
            else:
                field.press("Enter", timeout=5000)

            # Wait for the chat widget to render the sent message. Never assume
            # that filling the textbox means the message was actually delivered.
            delivered = False
            deadline = time.monotonic() + 18
            while time.monotonic() < deadline:
                if self.stop_event.is_set():
                    raise RuntimeError("UAMI7 채팅 전송이 사용자 요청으로 취소되었습니다.")
                try:
                    for current_frame in page.frames:
                        try:
                            root = current_frame.locator("main.chat")
                            if root.count() and message in root.first.inner_text(timeout=1200):
                                delivered = True
                                target_frame = current_frame
                                break
                        except Exception:
                            continue
                    if delivered:
                        break
                except Exception:
                    pass
                page.wait_for_timeout(500)
            if not delivered:
                raise RuntimeError(
                    f"UAMI7: 채팅 {index}/3회 전송 후 화면 반영을 확인하지 못했습니다. 게시판으로 이동하지 않습니다."
                )
            self.write_log(f"UAMI7: 채팅 메시지 {index}/3 ({message}) 화면 반영 확인")
            try:
                page.wait_for_load_state("networkidle", timeout=5000)
            except Exception:
                pass
            page.wait_for_timeout(1800)
        self.write_log("UAMI7: 좌측 채팅 인사 3회 전송 및 화면 반영 확인 완료")

    def login_checkpoint(self, site, url):
        event = threading.Event()
        answer = {"ok": False}
        def ask():
            answer["ok"] = messagebox.askokcancel(
                f"{site} 로그인 필요",
                f"{site} 로그인이 필요합니다.\n\n브라우저에서 로그인을 완료한 뒤 확인을 누르세요.\n{url}\n\n취소하면 이 사이트만 실패 처리하고 다음 사이트로 이동합니다."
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

    def wait_for_site_ready(self, page, name, timeout_seconds=75):
        deadline = time.monotonic() + timeout_seconds
        prompted = False
        while time.monotonic() < deadline:
            if self.stop_event.is_set() or page.is_closed():
                return False
            if not self._is_access_challenge(page):
                return True
            if not prompted and deadline - time.monotonic() <= timeout_seconds - 25:
                prompted = True
                if not self.captcha_checkpoint(name, "사이트 접속 보안 확인", page.url):
                    return False
                # Keep the current challenge page open; do not navigate away to
                # the login URL while the user is completing the check.
                deadline = time.monotonic() + 120
            page.wait_for_timeout(1500)
        return not self._is_access_challenge(page)

    def ensure_site_login(self, page, name, home_url):
        # No login-state detection loop. Open the site, try saved credentials once,
        # then hand control to the user only if the login form still needs attention.
        page.goto(home_url, wait_until="domcontentloaded", timeout=45000)
        if not self.wait_for_site_ready(page, name):
            return False
        page.wait_for_timeout(700)
        self.close_site_popups(page)
        auto_result = self.auto_login(page, name, home_url)
        self.write_log(f"{name} 자동 로그인 시도 결과: {auto_result}")
        if "로그인 완료" in str(auto_result) or "로그인 성공" in str(auto_result):
            return True
        login_url = LOGIN_URLS.get(name, home_url)
        page.goto(login_url, wait_until="domcontentloaded", timeout=45000)
        if not self.wait_for_site_ready(page, name):
            return False
        page.wait_for_timeout(500)
        self.close_site_popups(page)
        if not self.login_checkpoint(name, login_url):
            self.set_status(f"{name}: 사용자가 로그인을 취소했습니다.")
            return False
        # User confirmed the login action. Proceed to the board and let the
        # server response to the write form determine whether the session is valid.
        page.goto(home_url, wait_until="domcontentloaded", timeout=30000)
        page.wait_for_timeout(700)
        self.close_site_popups(page)
        return True

    def selected_site(self):
        selection = self.tree.selection()
        if not selection:
            messagebox.showinfo("사이트 선택", "게시할 사이트 행을 먼저 선택하세요.")
            return None
        name = selection[0]
        return next(((n, u) for n, u in SITES if n == name), None)

    def reset_post_states(self):
        if any(str(item.get("status", "")).startswith("등록 진행 중") for item in self.post_results.values()):
            messagebox.showwarning("초기화 불가", "게시 작업이 진행 중일 때는 상태를 초기화할 수 없습니다.")
            return
        if not messagebox.askyesno(
            "게시 상태 초기화",
            "5개 사이트의 저장된 게시 결과와 URL을 모두 초기화할까요?\n"
            "실제 사이트에 이미 등록된 게시글은 삭제되지 않습니다."
        ):
            return
        self.post_results = {name: {"status": "미등록", "url": ""} for name, _ in SITES}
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
            login_url = LOGIN_URLS.get(name)
            if login_url:
                page.goto(login_url, wait_until="domcontentloaded", timeout=30000)
            else:
                page.goto(home_url, wait_until="domcontentloaded", timeout=30000)
                page.wait_for_timeout(700)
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
            self.close_site_popups(page)

            # Verify the resulting session on the site's homepage, not just on
            # a stale login form or a transient post-login redirect.
            page.goto(home_url, wait_until="domcontentloaded", timeout=30000)
            page.wait_for_timeout(900)
            self.close_site_popups(page)
            controls = self._login_controls(page)
            try:
                body = (page.locator("body").inner_text(timeout=2500) or "").lower()
            except Exception:
                body = ""
            if controls.get("logout"):
                return "자동 로그인 성공 확인"
            if any(x in body for x in (
                "아이디 또는 비밀번호", "비밀번호가", "로그인 정보가",
                "invalid password", "incorrect password"
            )):
                return "로그인 제출됨: 사이트에서 계정정보 거부"
            if controls.get("login"):
                return "로그인 제출됨: 로그인 화면 유지(오류/추가인증 확인 필요)"
            return "로그인 제출 완료(홈페이지 로그인 상태 판별 불가)"
        except Exception as exc:
            return f"자동 로그인 실패: {str(exc)[:160]}"

    def inspect_login_state(self, page, name, url):
        try:
            page.wait_for_timeout(1000)
            title = page.title().strip()[:100]
            controls = self._login_controls(page)
            if controls.get("logout"):
                result = "로그인 확인됨"
            elif controls.get("login"):
                result = "로그아웃 상태(로그인 필요)"
            else:
                result = "판별 불가(페이지 표시 확인 필요)"
            access_detail = self.row_details.get(name, "접속 상태 미확인")
            self.set_row(name, f"{access_detail} | {result}")
            self.set_status(f"{name}: {result}")
            self.write_log(f"{name} | LOGIN_CHECK | {result} | title={title}")
            return result
        except Exception as exc:
            result = f"로그인 상태 확인 실패 | {str(exc)[:150]}"
            self.set_status(f"{name}: {result}")
            self.write_log(f"{name} | LOGIN_CHECK | {result}")
            return result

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
            folder = APP_DIR / "diagnostics"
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
            payload = {
                "captured_at": datetime.now().isoformat(timespec="seconds"),
                "site": site,
                "error": str(error)[:500],
                "page": details,
                "screenshot": screenshot.name if screenshot else None
            }
            report.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            return str(report)
        except Exception as exc:
            self.write_log(f"DIAGNOSTIC_CAPTURE_FAILED | {site} | {str(exc)[:180]}")
            return None

    def handle_dialog(self, dialog):
        try:
            self.write_log(f"JAVASCRIPT_DIALOG | {dialog.type} | {str(dialog.message)[:180]}")
            if dialog.type == "prompt":
                dialog.dismiss()
            else:
                dialog.accept()
        except Exception:
            pass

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

                self.set_status("Edge InPrivate 실행됨 | 확장 비활성화 | 신규 로그인")
                self.edge_process = edge_process
                self.write_log("Microsoft Edge InPrivate + 확장 비활성화 | 격리 임시 프로필 | 매 실행 시 신규 로그인")
                while not browser_closed.is_set() and not self.stop_event.is_set():
                    try:
                        command = self.commands.get(timeout=0.5)
                    except queue.Empty:
                        if page.is_closed() or not context.pages:
                            browser_closed.set()
                        continue
                    if browser_closed.is_set() or page.is_closed():
                        break
                    if command in ("post_all", "retry_failed") or (isinstance(command, tuple) and command[0] == "post_selected"):
                        if command == "post_all":
                            targets = [n for n, _ in SITES if self.post_results[n].get("status") == "미등록" or str(self.post_results[n].get("status", "")).startswith("실패")]
                        elif command == "retry_failed":
                            targets = [n for n, _ in SITES if str(self.post_results[n].get("status", "")).startswith("실패")]
                        else:
                            targets = [n for n in command[1] if n in BOARD_URLS]
                        for name in targets:
                            if self.stop_event.is_set() or browser_closed.is_set() or page.is_closed():
                                break
                            self.post_results[name] = {"status": "로그인 확인 중", "url": BOARD_URLS[name]}
                            self._save_results()
                            try:
                                home_url = next(url for site_name, url in SITES if site_name == name)
                                if not self.ensure_site_login(page, name, home_url):
                                    raise RuntimeError("로그인 확인 실패 또는 사용자 로그인 취소")
                                if name == "UAMI7":
                                    self.set_status("UAMI7: 채팅 3회 전송 및 화면 반영 대기 중...")
                                    self.uami_greeting_checkpoint(page)
                                self.post_results[name] = {"status": "등록 진행 중", "url": ""}
                                self._save_results()
                                def site_progress(message, site_name=name):
                                    self.write_log(message)
                                    self.set_status(f"{site_name}: {message[:110]}")
                                publish_result = publish_one(
                                    page, name, BOARD_URLS[name], PROMO_TITLE, PROMO_BODY,
                                    self.image_path, self.captcha_checkpoint, site_progress,
                                    account_username=keyring.get_password("PromoAuto", f"{name}:username"),
                                    cancel_event=self.stop_event,
                                    attendance_state_path=self.linfree_attendance_state_path
                                )
                                result_url = publish_result["url"]
                                image_attached = bool(publish_result.get("image_attached"))
                                result_status = "게시 성공" if image_attached else "게시 성공 (이미지 업로드 안함)"
                                self.post_results[name] = {"status": result_status, "url": result_url}
                            except Exception as exc:
                                diagnostic = self.capture_page_diagnostic(page, name, exc)
                                if isinstance(exc, PostSubmissionUncertain) or "등록 여부를 확인하지 못했습니다" in str(exc):
                                    self.post_results[name] = {"status": "확인 필요 (중복 방지)", "url": BOARD_URLS[name]}
                                else:
                                    self.post_results[name] = {"status": f"실패: {str(exc)[:130]}", "url": BOARD_URLS[name]}
                                self.write_log(f"{name} 게시 처리 결과: {exc}")
                                if diagnostic:
                                    self.write_log(f"{name} 진단 파일 저장: {diagnostic}")
                            self._save_results()
                        if self.stop_event.is_set() or self.closing:
                            break
                        self.set_status("게시 작업 종료 | 사이트별 URL/실패 상태를 확인하세요.")
                        summary = []
                        for idx, (site_name, _) in enumerate(SITES, 1):
                            result = self.post_results[site_name]
                            summary.append(f"{idx}. {site_name}: {result.get('status', '미등록')} | {result.get('url') or BOARD_URLS[site_name]}")
                        self.root.after(0, lambda msg="\n".join(summary): messagebox.showinfo("5개 사이트 게시 결과", msg))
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
                self.root.after(0, lambda: self.verify_login_btn.configure(state="disabled"))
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
        os.startfile(str(APP_DIR))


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
