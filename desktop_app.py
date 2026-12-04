import os
import sys
import threading
import tkinter as tk
from tkinter import ttk, messagebox
from pathlib import Path
from datetime import datetime
from playwright.sync_api import sync_playwright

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
        root.geometry("720x510")
        root.minsize(640, 420)
        APP_DIR.mkdir(parents=True, exist_ok=True)
        ttk.Label(root, text="Promo Auto", font=("맑은 고딕", 18, "bold")).pack(pady=(14, 2))
        ttk.Label(root, text="내 PC 인터넷 회선으로 5개 사이트 접속을 확인합니다.").pack(pady=(0, 12))
        self.status = tk.StringVar(value="대기 중")
        ttk.Label(root, textvariable=self.status).pack()
        self.tree = ttk.Treeview(root, columns=("state", "detail"), show="headings", height=8)
        self.tree.heading("state", text="사이트")
        self.tree.heading("detail", text="접속 결과")
        self.tree.column("state", width=150, anchor="center")
        self.tree.column("detail", width=510)
        self.tree.pack(fill="both", expand=True, padx=16, pady=12)
        for name, _ in SITES:
            self.tree.insert("", "end", iid=name, values=(name, "검사 대기"))
        buttons = ttk.Frame(root)
        buttons.pack(pady=8)
        self.run_btn = ttk.Button(buttons, text="접속 테스트 시작", command=self.start)
        self.run_btn.pack(side="left", padx=5)
        ttk.Button(buttons, text="로그 폴더 열기", command=self.open_log_folder).pack(side="left", padx=5)
        ttk.Label(root, text="로그인/인증은 열린 브라우저에서 직접 진행하세요. 세션은 이 PC에만 저장됩니다.",
                  foreground="#555").pack(pady=(2, 12))
        self.busy = False

    def write_log(self, text):
        with LOG.open("a", encoding="utf-8") as f:
            f.write(f"[{datetime.now().isoformat(timespec='seconds')}] {text}\n")

    def set_row(self, name, detail):
        self.root.after(0, lambda: self.tree.item(name, values=(name, detail)))

    def start(self):
        if self.busy:
            return
        self.busy = True
        self.run_btn.configure(state="disabled")
        threading.Thread(target=self.check, daemon=True).start()

    def check(self):
        ok = 0
        self.root.after(0, lambda: self.status.set("브라우저 시작 중..."))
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
                for name, url in SITES:
                    self.root.after(0, lambda n=name: self.status.set(f"{n} 접속 확인 중..."))
                    try:
                        response = page.goto(url, wait_until="domcontentloaded", timeout=25000)
                        page.wait_for_timeout(1000)
                        code = response.status if response else "응답 없음"
                        title = page.title().strip()[:80]
                        body = ""
                        try:
                            body = page.locator("body").inner_text(timeout=2500)[:1500].lower()
                        except Exception:
                            pass
                        if code == 403:
                            detail = f"접속 제한 HTTP 403 | {title}"
                        elif code == 429:
                            detail = f"요청 제한 HTTP 429 | {title}"
                        elif any(x in (title + body).lower() for x in ["making sure you're not a bot", "captcha", "verify you are human", "사람인지 확인"]):
                            detail = f"봇 확인/인증 필요 | {title}"
                        elif code and 200 <= code < 400:
                            detail = f"접속 성공 HTTP {code} | {title}"
                            ok += 1
                        else:
                            detail = f"응답 확인 필요 HTTP {code} | {title}"
                        self.set_row(name, detail)
                        self.write_log(f"{name} | {url} | {detail}")
                    except Exception as e:
                        detail = f"접속 실패 | {str(e)[:180]}"
                        self.set_row(name, detail)
                        self.write_log(f"{name} | {url} | {detail}")
                self.root.after(0, lambda: self.status.set(f"검사 완료: {ok}/5 사이트 홈페이지 접속 성공"))
                self.write_log(f"검사 완료: {ok}/5")
                context.close()
        except Exception as e:
            error_text = str(e)
            self.root.after(0, lambda msg=error_text: self.status.set(f"실행 오류: {msg}"))
            self.write_log(f"ERROR | {error_text}")
            self.root.after(0, lambda msg=error_text: messagebox.showerror("실행 오류", msg))
        finally:
            self.busy = False
            self.root.after(0, lambda: self.run_btn.configure(state="normal"))

    def open_log_folder(self):
        os.startfile(str(APP_DIR))

if __name__ == "__main__":
    root = tk.Tk()
    app = PromoAuto(root)
    root.mainloop()
