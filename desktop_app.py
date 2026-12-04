import os
import sys
import queue
import threading
import tkinter as tk
from tkinter import ttk, messagebox
from pathlib import Path
from datetime import datetime
from playwright.sync_api import sync_playwright
from updater import check_for_updates

SITES = [
    ("프리베네", "https://freebene.com/"),
    ("UAMI7", "https://uami7.net/"),
    ("린프리", "https://linfree.net/"),
    ("투데이존", "https://todayzo.net/"),
    ("오락실", "https://oraksil.cc/"),
]
APP_DIR = Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "PromoAuto"
PROFILE = APP_DIR / "browser-profile"
LOG = APP_DIR / "promo-auto.log"


class PromoAuto:
    def __init__(self, root):
        self.root = root
        root.title("Promo Auto - 사이트 접속 확인")
        root.geometry("760x540")
        root.minsize(680, 470)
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

        for name, _ in SITES:
            self.tree.insert("", "end", iid=name, values=(name, "검사 대기"))

        buttons = ttk.Frame(root)
        buttons.pack(pady=8)
        self.run_btn = ttk.Button(buttons, text="접속 테스트 시작", command=self.start)
        self.run_btn.pack(side="left", padx=5)
        self.retry_btn = ttk.Button(buttons, text="린프리 인증 후 재검사", command=self.retry_linfree, state="disabled")
        self.retry_btn.pack(side="left", padx=5)
        self.close_browser_btn = ttk.Button(buttons, text="브라우저 종료", command=self.stop_browser, state="disabled")
        self.close_browser_btn.pack(side="left", padx=5)
        ttk.Button(buttons, text="로그 폴더 열기", command=self.open_log_folder).pack(side="left", padx=5)

        ttk.Label(
            root,
            text="브라우저를 닫지 않고 유지합니다. 린프리에서 직접 인증을 마친 뒤 '린프리 인증 후 재검사'를 누르세요.\n"
                 "로그인 세션은 이 PC에만 저장되며 저장소로 전송되지 않습니다.",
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
                self.browser_ready = True
                self.root.after(0, lambda: self.retry_btn.configure(state="normal"))
                self.root.after(0, lambda: self.close_browser_btn.configure(state="normal"))

                successes = 0
                for name, url in SITES:
                    detail = self.inspect_page(page, name, url)
                    if detail.startswith("접속 성공"):
                        successes += 1

                # Leave the browser on Linfree for the user's normal human verification.
                page.goto("https://linfree.net/", wait_until="domcontentloaded", timeout=30000)
                self.set_status(f"초기 검사 완료: {successes}/5 성공 | 브라우저에서 인증 후 재검사 가능")
                self.write_log(f"초기 검사 완료: {successes}/5")

                while True:
                    command = self.commands.get()
                    if command == "retry_linfree":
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
