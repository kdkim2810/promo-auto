import json
import re
import socket
import ssl
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.request import Request, urlopen
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]
SITES = json.loads((ROOT / "sites.json").read_text(encoding="utf-8"))
STATE_DIR = ROOT / "session_states"
STATE_DIR.mkdir(exist_ok=True)
RESULTS = []
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "ko-KR,ko;q=0.9,en-US;q=0.8,en;q=0.7",
}
LOGIN_IN = ["로그아웃", "logout", "마이페이지", "정보수정", "회원정보수정"]
LOGIN_OUT = ["로그인", "login", "회원가입"]
CHALLENGE_MARKERS = [
    "making sure you're not a bot",
    "verify you are human",
    "checking your browser",
    "cf-chl-",
    "captcha",
    "사람인지 확인",
    "자동화된 요청",
    "보안 확인을 진행",
]
MAX_ATTEMPTS = 2
MIN_RENDER_WAIT_MS = 3000
CHALLENGE_RECHECK_WAIT_MS = 6000


def probe_network(url):
    parsed = urlparse(url)
    host = parsed.hostname
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    out = {"dns": False, "tcp": False, "http": None}
    try:
        socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        out["dns"] = True
    except Exception as exc:
        out["dns_error"] = str(exc)[:250]
        return out
    try:
        with socket.create_connection((host, port), timeout=3):
            out["tcp"] = True
    except Exception as exc:
        out["tcp_error"] = str(exc)[:250]
    try:
        req = Request(url, headers=HEADERS, method="GET")
        with urlopen(req, timeout=5, context=ssl.create_default_context()) as res:
            out["http"] = res.status
            out["http_final_url"] = res.geturl()
    except HTTPError as exc:
        out["http"] = exc.code
        out["http_final_url"] = exc.geturl()
        out["http_error"] = str(exc)[:250]
    except (URLError, TimeoutError, ssl.SSLError, OSError) as exc:
        out["http_error"] = str(exc)[:350]
    return out


def check_site(browser, site):
    item = {
        "name": site["name"],
        "url": site["url"],
        "checked_at": datetime.now(timezone.utc).isoformat(),
        "network_probe": probe_network(site["url"]),
    }
    state_file = STATE_DIR / (re.sub(r"[^a-z0-9]+", "_", site["name"].lower()) + ".json")
    kwargs = {
        "ignore_https_errors": True,
        "user_agent": HEADERS["User-Agent"],
        "locale": "ko-KR",
    }
    if state_file.exists():
        kwargs["storage_state"] = str(state_file)

    for attempt in range(1, MAX_ATTEMPTS + 1):
        context = None
        try:
            context = browser.new_context(**kwargs)
            page = context.new_page()
            response = page.goto(site["url"], wait_until="domcontentloaded", timeout=20000)
            # Do not classify an intermediate anti-bot/loading page immediately.
            page.wait_for_timeout(MIN_RENDER_WAIT_MS)
            status = response.status if response else None

            def read_page_state():
                title = page.title()
                try:
                    text = page.locator("body").inner_text(timeout=5000)
                except Exception:
                    text = ""
                searchable_text = (title + "\\n" + text + "\\n" + page.url).lower()
                return title, text, searchable_text

            title, body, searchable = read_page_state()
            if any(marker in searchable for marker in CHALLENGE_MARKERS):
                page.wait_for_timeout(CHALLENGE_RECHECK_WAIT_MS)
                title, body, searchable = read_page_state()

            item["browser_status"] = status
            item["final_url"] = page.url
            item["title"] = title

            if any(marker in searchable for marker in CHALLENGE_MARKERS):
                item["access_status"] = "봇 확인 화면(추가 인증 필요)"
                item["login_status"] = "판별 불가"
                item["result"] = "CHALLENGE"
            elif status == 403:
                item["access_status"] = "접속 제한(HTTP 403)"
                item["login_status"] = "판별 불가"
                item["result"] = "BLOCKED"
            elif status == 429:
                item["access_status"] = "요청 제한(HTTP 429)"
                item["login_status"] = "판별 불가"
                item["result"] = "BLOCKED"
            elif status is not None and 200 <= status < 400:
                if any(marker.lower() in body.lower() for marker in LOGIN_IN):
                    item["login_status"] = "로그인 상태로 보이는 표시 감지"
                elif any(marker.lower() in body.lower() for marker in LOGIN_OUT):
                    item["login_status"] = "로그인 여부 미확인(로그인 링크 노출)"
                else:
                    item["login_status"] = "판별 불가"
                item["access_status"] = "성공"
                item["result"] = "OK"
            else:
                item["access_status"] = "HTTP 응답 오류"
                item["login_status"] = "판별 불가"
                item["result"] = "FAIL"
            item["attempt"] = attempt
        except Exception as exc:
            item.update(
                access_status="브라우저 접속 실패",
                login_status="미확인",
                browser_error=str(exc)[:700],
                result="FAIL",
                attempt=attempt,
            )
        finally:
            if context:
                try:
                    context.close()
                except Exception:
                    pass

        print(json.dumps(item, ensure_ascii=False), flush=True)
        if item["result"] == "OK":
            break
        if attempt < MAX_ATTEMPTS:
            time.sleep(2)

    return item


def main():
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        for site in SITES:
            if site.get("enabled") is False:
                # Disabled sites (currently Linfree) are not visited at all.
                RESULTS.append({
                    "name": site["name"], "url": site["url"],
                    "result": "DISABLED",
                    "access_status": "비활성화 (점검 생략)",
                })
                continue
            RESULTS.append(check_site(browser, site))
        browser.close()

    payload = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "sites": RESULTS,
    }
    (ROOT / "test_results.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    passed = sum(site["result"] == "OK" for site in RESULTS)
    blocked = sum(site["result"] in ("BLOCKED", "CHALLENGE") for site in RESULTS)
    failed = sum(site["result"] == "FAIL" for site in RESULTS)
    print(
        f"SUMMARY: {passed}/{len(RESULTS)} accessible; "
        f"{blocked} blocked/challenge (environment-dependent); {failed} actual failures"
    )
    # Hosted CI egress may be blocked by a site's anti-bot policy (e.g. HTTP 403).
    # Preserve that result in the artifact, but fail only on genuine network/browser errors.
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
