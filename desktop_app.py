import os
import sys
import queue
import threading
import tkinter as tk
from tkinter import ttk, messagebox
from pathlib import Path
from datetime import datetime
from playwright.sync_api import sync_playwright
import keyring
from updater import check_for_updates

SITES = [
    ("프리베네", "https://freebene.com/"),
    ("UAMI7", "https://uami7.net/"),
    ("린프리", "https://linfree.net/"),
    ("투데이존", "https://todayzo.net/"),
    ("오락실", "https://oraksil.cc/"),
]
LOGIN_URLS = {
    "프리베네": "https://freebene.com/bbs/login.php",
    "린프리": "https://linfree.net/bbs/login.php",
    "투데이존": "https://todayzo.net/bbs/login.php",
    "오락실": "https://oraksil.cc/bbs/login.php",
}
APP_DIR = Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "PromoAuto"
PROFILE = APP_DIR / "browser-profile"
LOG = APP_DIR / "promo-auto.log"


class PromoAuto:
    def __init__(self, root):
        self.root = root
        root.title("Promo Auto - 접속 및 로그인 테스트")
        root.geometry("820x610")
        root.minsize(740, 560)
        root.protocol("WM_DELETE_WINDOW", self.close_app)
        APP_DIR.mkdir(parents=True, exist_ok=True)

        ttk.Label(root, text="Promo Auto", font=("맑은 고딕", 18, "bold")).pack(pady=(14, 2))
        ttk.Label(root, text="내 PC 인터넷 회선으로 5개 사이트 접속을 확인합니다.").pack(pady=(0, 12))
        self.status = tk.StringVar(value="대기 중")
        ttk.Label(root, textvariable=self.status).pack()

        self.tree = ttk.Treeview(root, columns=("state", "detail"), show="headings", height=8)
        self.tree.heading("state", text="사이트")
        self.tree.heading("detail", text="접속 결과")
        self.tree.column("state", width=150, anchor="center")
        self.tree.column("detail", width=560)
        self.tree.pack(fill="both", expand=True, padx=16, pady=12)

        self.row_details = {}
        for name, _ in SITES:
            self.row_details[name] = "검사 대기"
            self.tree.insert("", "end", iid=name, values=(name, "검사 대기"))

        buttons = ttk.Frame(root)
        buttons.pack(pady=8)
        self.run_btn = ttk.Button(buttons, text="접속 테스트 시작", command=self.start)
        self.run_btn.pack(side="left", padx=5)
        self.retry_btn = ttk.Button(buttons, text="린프리 재검사", command=self.retry_linfree, state="disabled")
        self.retry_btn.pack(side="left", padx=5)
        self.login_btn = ttk.Button(buttons, text="선택 사이트 로그인", command=self.open_selected_login, state="disabled")
        self.login_btn.pack(side="left", padx=5)
        self.verify_login_btn = ttk.Button(buttons, text="로그인 상태 확인", command=self.verify_selected_login, state="disabled")
        self.verify_login_btn.pack(side="left", padx=5)
        self.credentials_btn = ttk.Button(buttons, text="계정 설정", command=self.configure_credentials)
        self.credentials_btn.pack(side="left", padx=5)
        self.close_browser_btn = ttk.Button(buttons, text="브라우저 종료", command=self.stop_browser, state="disabled")
        self.close_browser_btn.pack(side="left", padx=5)
        ttk.Button(buttons, text="로그 폴더 열기", command=self.open_log_folder).pack(side="left", padx=5)

        ttk.Label(
            root,
            text="사이트 행을 선택하고 '선택 사이트 로그인'을 누른 뒤 브라우저에서 직접 로그인하세요.\n"
                 "계정 설정에 정보를 저장하면 자동 로그인을 시도합니다. 저장 정보는 Windows 자격 증명 관리자에 보관됩니다.\n"
                 "로그인 세션도 이 PC에 저장되며, CAPTCHA·추가 인증은 직접 처리해야 합니다.",
            foreground="#555",
            justify="center"
        ).pack(pady=(2, 12))

        self.commands = queue.Queue()
        self.worker_running = False
        self.browser_ready = False
        self.closing = False

    def write_log(self, text):
        with LOG.open("a", encoding="utf-8") as f:
            f.write(f"[{datetime.now().isoformat(timespec='seconds')}] {text}\n")

    def set_status(self, value):
        self.root.after(0, lambda v=value: self.status.set(v))

    def set_row(self, name, detail):
        self.row_details[name] = detail
        self.root.after(0, lambda n=name, d=detail: self.tree.item(n, values=(n, d)))

    def start(self):
        if self.worker_running:
            return
        self.worker_running = True
        self.run_btn.configure(state="disabled")
        threading.Thread(target=self.browser_worker, daemon=True).start()

    def retry_linfree(self):
        if self.browser_ready:
            self.retry_btn.configure(state="disabled")
            self.commands.put("retry_linfree")
            self.set_status("린프리 재검사 중...")

    def selected_site(self):
        selection = self.tree.selection()
        if not selection:
            messagebox.showinfo("사이트 선택", "로그인 테스트할 사이트 행을 먼저 선택하세요.")
            return None
        name = selection[0]
        return next(((n, u) for n, u in SITES if n == name), None)

    def open_selected_login(self):
        site = self.selected_site()
        if site and self.browser_ready:
            self.commands.put(("open_login", site[0], site[1]))
            self.set_status(f"{site[0]} 로그인 페이지 여는 중...")

    def verify_selected_login(self):
        site = self.selected_site()
        if site and self.browser_ready:
            self.commands.put(("verify_login", site[0], site[1]))
            self.set_status(f"{site[0]} 로그인 상태 확인 중...")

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

    def stop_browser(self):
        if self.worker_running:
            self.retry_btn.configure(state="disabled")
            self.close_browser_btn.configure(state="disabled")
            self.commands.put("close")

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
        try:
            page.evaluate("""() => {
                const selectors = [
                  '[aria-label="닫기"]', '[aria-label="close" i]', '[title="닫기"]',
                  '.popup-close', '.pop-close', '.modal-close', '.btn-close',
                  '.close', '.layer-close', '.today-close'
                ];
                for (const selector of selectors) {
                  document.querySelectorAll(selector).forEach(el => {
                    if (el && el.getClientRects().length) el.click();
                  });
                }
                const labels = ['닫기', '창닫기', '오늘 하루 보지 않기', '오늘 하루 열지 않기', 'close'];
                document.querySelectorAll('button, a, input[type=button], input[type=submit]').forEach(el => {
                  const text = ((el.innerText || el.value || el.getAttribute('aria-label') || '')).trim().toLowerCase();
                  if (labels.includes(text) && el.getClientRects().length) el.click();
                });
            }""")
        except Exception:
            pass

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
                page.wait_for_timeout(800)
                if page.locator('input[type="password"]:visible').count() == 0:
                    links = page.locator('a:visible')
                    for i in range(min(links.count(), 80)):
                        item = links.nth(i)
                        label = ((item.inner_text() or "") + " " + (item.get_attribute("aria-label") or "")).strip().lower()
                        href = (item.get_attribute("href") or "").lower()
                        if any(word in label for word in ("로그인", "login", "sign in")) or "login" in href:
                            item.click(timeout=3000)
                            page.wait_for_load_state("domcontentloaded", timeout=10000)
                            break

            page.wait_for_timeout(700)
            user_selectors = [
                'form[name="flogin"] input[name="mb_id"]:visible',
                'form input[name="mb_id"]:visible', 'input#login_id:visible',
                'input[name="username"]:visible', 'input[autocomplete="username"]:visible',
                'input[type="email"]:visible',
            ]
            password_selectors = [
                'form[name="flogin"] input[name="mb_password"]:visible',
                'form input[name="mb_password"]:visible', 'input#login_pw:visible',
                'input#mb_password:visible', 'input[type="password"]:visible',
            ]
            user_field = password_field = None
            for selector in user_selectors:
                candidate = page.locator(selector).first
                if candidate.count():
                    user_field = candidate
                    break
            for selector in password_selectors:
                candidate = page.locator(selector).first
                if candidate.count():
                    password_field = candidate
                    break
            if user_field is None or password_field is None:
                for frame in page.frames:
                    if user_field is None:
                        for selector in user_selectors:
                            candidate = frame.locator(selector).first
                            if candidate.count():
                                user_field = candidate
                                break
                    if password_field is None:
                        for selector in password_selectors:
                            candidate = frame.locator(selector).first
                            if candidate.count():
                                password_field = candidate
                                break
            if user_field is None:
                return f"아이디 입력란 탐색 실패 | {page.url}"
            if password_field is None:
                return f"비밀번호 입력란 탐색 실패 | {page.url}"

            user_field.fill(username, timeout=5000)
            password_field.fill(password, timeout=5000)
            form = user_field.locator("xpath=ancestor::form[1]")
            submit = form.locator('button[type="submit"]:visible, input[type="submit"]:visible').first
            if submit.count():
                submit.click(timeout=5000)
            else:
                form.evaluate("(form) => form.requestSubmit()")
            try:
                page.wait_for_load_state("domcontentloaded", timeout=10000)
            except Exception:
                pass
            page.wait_for_timeout(1800)
            self.close_site_popups(page)
            body = page.locator("body").inner_text(timeout=5000).lower()
            if any(x in body for x in ("로그아웃", "logout", "sign out")):
                return "자동 로그인 성공 확인"
            if any(x in body for x in ("아이디 또는 비밀번호", "비밀번호가", "로그인 정보가", "invalid password", "incorrect password")):
                return "로그인 제출됨: 사이트에서 계정정보 거부"
            if page.locator('input[type="password"]:visible').count():
                return "로그인 제출됨: 로그인 화면 유지(오류/추가인증 확인 필요)"
            return "로그인 제출 완료(상태 확인 필요)"
        except Exception as exc:
            return f"자동 로그인 실패: {str(exc)[:160]}"

    def inspect_login_state(self, page, name, url):
        try:
            page.wait_for_timeout(1000)
            title = page.title().strip()[:100]
            body = page.locator("body").inner_text(timeout=5000)[:10000].lower()
            logout_markers = ["로그아웃", "로그아웃하기", "logout", "sign out"]
            login_markers = ["로그인", "login", "sign in", "회원가입"]
            logged_in = any(marker in body for marker in logout_markers)
            logged_out = any(marker in body for marker in login_markers)
            if logged_in:
                result = "로그인 확인됨"
            elif logged_out:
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

    def browser_worker(self):
        context = None
        try:
            with sync_playwright() as p:
                edge_candidates = [
                    Path(os.environ.get("PROGRAMFILES(X86)", "C:/Program Files (x86)")) / "Microsoft/Edge/Application/msedge.exe",
                    Path(os.environ.get("PROGRAMFILES", "C:/Program Files")) / "Microsoft/Edge/Application/msedge.exe",
                ]
                chrome_candidates = [
                    Path(os.environ.get("PROGRAMFILES", "C:/Program Files")) / "Google/Chrome/Application/chrome.exe",
                    Path(os.environ.get("PROGRAMFILES(X86)", "C:/Program Files (x86)")) / "Google/Chrome/Application/chrome.exe",
                ]
                executable = next((x for x in edge_candidates + chrome_candidates if x.exists()), None)
                if executable is None:
                    raise RuntimeError("Microsoft Edge 또는 Google Chrome을 찾을 수 없습니다.")

                context = p.chromium.launch_persistent_context(
                    str(PROFILE), executable_path=str(executable), headless=False,
                    viewport={"width": 1365, "height": 900}, locale="ko-KR",
                    args=["--start-maximized"]
                )
                page = context.pages[0] if context.pages else context.new_page()
                page.on("dialog", lambda dialog: dialog.accept() if dialog.type == "alert" else dialog.dismiss())
                self.browser_ready = True
                self.root.after(0, lambda: self.retry_btn.configure(state="normal"))
                self.root.after(0, lambda: self.close_browser_btn.configure(state="normal"))
                self.root.after(0, lambda: self.login_btn.configure(state="normal"))
                self.root.after(0, lambda: self.verify_login_btn.configure(state="normal"))

                successes = 0
                for name, url in SITES:
                    detail = self.inspect_page(page, name, url)
                    self.close_site_popups(page)
                    if detail.startswith("접속 성공"):
                        successes += 1

                # Leave the browser on Linfree for the user's normal human verification.
                page.goto("https://linfree.net/", wait_until="domcontentloaded", timeout=30000)
                self.set_status(f"초기 검사 완료: {successes}/5 성공 | 브라우저에서 인증 후 재검사 가능")
                self.write_log(f"초기 검사 완료: {successes}/5")

                while True:
                    command = self.commands.get()
                    if isinstance(command, tuple) and command[0] == "open_login":
                        _, name, url = command
                        try:
                            page.goto(url, wait_until="domcontentloaded", timeout=30000)
                            page.wait_for_timeout(500)
                            self.close_site_popups(page)
                            auto_result = self.auto_login(page, name, url)
                            self.set_status(f"{name}: {auto_result}")
                            self.write_log(f"{name} | LOGIN_PAGE_OPENED | {url} | {auto_result}")
                        except Exception as exc:
                            self.set_status(f"{name} 로그인 페이지 열기 실패: {str(exc)[:160]}")
                    elif isinstance(command, tuple) and command[0] == "verify_login":
                        _, name, url = command
                        self.close_site_popups(page)
                        self.inspect_login_state(page, name, url)
                    elif command == "retry_linfree":
                        detail = self.inspect_page(page, "린프리", "https://linfree.net/")
                        if detail.startswith("접속 성공"):
                            self.set_status("린프리 재검사 성공")
                        else:
                            self.set_status(f"린프리 재검사 결과: {detail}")
                        self.root.after(0, lambda: self.retry_btn.configure(state="normal"))
                    elif command == "close":
                        break

                context.close()
                context = None
        except Exception as e:
            error_text = str(e)
            self.set_status(f"실행 오류: {error_text}")
            self.write_log(f"ERROR | {error_text}")
            self.root.after(0, lambda msg=error_text: messagebox.showerror("실행 오류", msg))
        finally:
            if context:
                try:
                    context.close()
                except Exception:
                    pass
            self.browser_ready = False
            self.worker_running = False
            if not self.closing:
                self.root.after(0, lambda: self.run_btn.configure(state="normal"))
                self.root.after(0, lambda: self.retry_btn.configure(state="disabled"))
                self.root.after(0, lambda: self.close_browser_btn.configure(state="disabled"))
                self.root.after(0, lambda: self.login_btn.configure(state="disabled"))
                self.root.after(0, lambda: self.verify_login_btn.configure(state="disabled"))
                self.set_status("브라우저 종료됨")

    def close_app(self):
        self.closing = True
        if self.worker_running:
            self.commands.put("close")
            self.root.after(500, self.root.destroy)
        else:
            self.root.destroy()

    def open_log_folder(self):
        os.startfile(str(APP_DIR))


if __name__ == "__main__":
    if check_for_updates():
        raise SystemExit(0)
    root = tk.Tk()
    app = PromoAuto(root)
    root.mainloop()
