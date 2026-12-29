"""Shared test doubles: a windowless app and an offline six-board simulator."""
import os
import queue
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

import desktop_app
import posting



def _find_browser():
    """Installed Edge on Windows (the app's real browser), else local Chromium."""
    candidates = [Path("/opt/pw-browsers/chromium")]
    if os.name == "nt":
        candidates = [Path(os.environ[key]) / "Microsoft/Edge/Application/msedge.exe"
                      for key in ("PROGRAMFILES(X86)", "PROGRAMFILES") if os.environ.get(key)]
    return next((str(path) for path in candidates if path.exists()), None)


BROWSER = _find_browser()
# Simulated waits run this many times faster; hosted Windows needs more slack.
SPEED = 8 if os.name == "nt" else 20


class FakeRoot:
    def after(self, delay, callback=None):
        return None


def make_app(tmp):
    """Build a PromoAuto without opening a window."""
    app = desktop_app.PromoAuto.__new__(desktop_app.PromoAuto)
    tmp = Path(tmp)
    app.root = FakeRoot()
    app.results_path = tmp / "post-results.json"
    app.linfree_attendance_state_path = tmp / "linfree-attendance-state.json"
    app.image_path = ""
    app.linfree_points_flag = None
    app.run_logger = None
    app.current_site = app.current_step = None
    app.log_lock = threading.Lock()
    app.stop_event = threading.Event()
    app.commands = queue.Queue()
    app.browser_ready = True
    app.post_results = app._empty_results()
    app.rows = {}
    app.set_row = lambda name, detail: app.rows.__setitem__(name, detail)
    app.set_status = lambda value: None
    app.prompts = []
    app.manual_login_checkpoint = lambda site, url: False
    return app


@contextmanager
def app_environment(tmp, credentials=None):
    """Redirect app files to ``tmp`` and credentials to a plain dict."""
    credentials = credentials or {}
    with patch.object(desktop_app, "APP_DIR", Path(tmp)), \
         patch.object(desktop_app, "LOG", Path(tmp) / "promo-auto.log"), \
         patch.object(desktop_app.keyring, "get_password",
                      side_effect=lambda service, key: credentials.get(key)):
        yield


class FastTime:
    """Monotonic clock running SPEED times faster than real time."""
    _base = time.monotonic()

    @classmethod
    def monotonic(cls):
        return cls._base + (time.monotonic() - cls._base) * SPEED

    sleep = staticmethod(lambda seconds: time.sleep(seconds / SPEED))


class SiteSimulator:
    """Answers every browser request in-process; nothing reaches the network."""

    def __init__(self):
        self.password = "correct-password"
        self.logged_in = set()
        self.captcha = {}          # host -> accepted code
        self.silent_captcha = False  # return to the form without any message
        self.reject = {}           # host -> alert text on submit
        self.write_alert = {}      # host -> alert text instead of the form
        self.points = 300
        self.attended = False
        self.attendance_posts = 0
        self.posts = []            # (host, submitted code)
        self.published = []

    @staticmethod
    def _html(body, title="site"):
        return f"<html><head><meta charset=utf-8><title>{title}</title></head><body>{body}</body></html>"

    def handle(self, route):
        request = route.request
        url = urlparse(request.url)
        host = (url.hostname or "").removeprefix("www.")
        if request.resource_type != "document":
            return route.fulfill(status=204, body="")
        form = parse_qs(request.post_data or "") if request.method == "POST" else {}
        body = self.respond(host, url, form, request.method)
        route.fulfill(status=200, content_type="text/html; charset=utf-8", body=body)

    def respond(self, host, url, form, method):
        path = url.path + "?" + url.query
        if "logincheck" in path:
            if form.get("mb_password") == [self.password]:
                self.logged_in.add(host)
                return self._html("<script>location.replace('/')</script>")
            return self._html(self._login_form("아이디 또는 비밀번호가 틀립니다."))
        if "login.php" in path or "dispMemberLoginForm" in path:
            return self._html(self._login_form(""))
        if "bo_table=attendance" in path:
            return self._html(
                '<header><a href="/bbs/logout.php">로그아웃</a></header>출석 게시판'
                + ("<p>오늘 출석이 완료되었습니다</p>" if self.attended else
                   '<form id="fwrite" method="post" action="/bbs/write_update.php">'
                   '<button id="btn_submit" type="submit">출석</button></form>'))
        if "write_update.php" in path and host == "linfree.net" and "wr_subject" not in form:
            self.attended = True
            self.attendance_posts += 1
            self.points += 100
            return self._html("출석")
        if method == "POST":
            return self._submit(host, form)
        if "wr_id=" in path:
            return self._html(f"<h1>{posting.PROMO_TITLE}</h1>", "post")
        if "write" in path.lower():
            alert = self.write_alert.get(host)
            if host == "linfree.net" and not self.attended:
                alert = "출석 후 글쓰기가 가능합니다. 작성 불가"
            if alert:
                return self._html(f"<script>alert('{alert}')</script>")
            return self._write_form(host)
        header = ('<header><a href="/bbs/logout.php">로그아웃</a></header>'
                  if host in self.logged_in else
                  '<header><a href="/bbs/login.php">로그인</a></header>')
        points = f"MP(Member Point) {self.points}" if host == "linfree.net" else ""
        write = "/etc_freeserver/write" if host == "linfree.net" else "/bbs/write.php"
        return self._html(f'{header}{points}<a class="btn_write" href="{write}">글쓰기</a>', "board")

    @staticmethod
    def _login_form(message):
        return (f'{message}<form name="flogin" method="post" action="/logincheck">'
                '<input name="mb_id"><input type="password" name="mb_password">'
                '<button type="submit">로그인</button></form>')

    def _write_form(self, host):
        captcha = ('자동등록방지 <input name="captcha_key">' if host in self.captcha else "")
        return self._html(
            '<form method="post" action="/bbs/write_update.php">'
            '<input name="wr_subject"><textarea name="wr_content"></textarea>'
            f'{captcha}<button id="btn_submit" type="submit">작성완료</button></form>', "write")

    def _submit(self, host, form):
        code = form.get("captcha_key", [""])[0]
        self.posts.append((host, code))
        if host in self.captcha and code != self.captcha[host]:
            if self.silent_captcha:
                return self._write_form(host)
            return self._html("<script>alert('자동등록방지 숫자가 틀렸습니다.');history.back()</script>")
        if host in self.reject:
            return self._html(f"<script>alert('{self.reject[host]}');history.back()</script>")
        self.published.append(host)
        return self._html("<script>location.replace('/bbs/board.php?bo_table=etc&wr_id=1')</script>")
