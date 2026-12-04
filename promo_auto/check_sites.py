import json, re, socket, sys, time, ssl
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
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    "Accept-Language": "ko-KR,ko;q=0.9,en-US;q=0.8,en;q=0.7",
}
LOGIN_IN = ["로그아웃", "logout", "마이페이지", "정보수정", "회원정보수정"]
LOGIN_OUT = ["로그인", "login", "회원가입"]

def probe_network(url):
    parsed = urlparse(url)
    host, port = parsed.hostname, parsed.port or (443 if parsed.scheme == "https" else 80)
    out = {"dns": False, "tcp": False, "http": None, "http_error": None}
    try:
        socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        out["dns"] = True
    except Exception as e:
        out["dns_error"] = str(e)[:300]
        return out
    try:
        with socket.create_connection((host, port), timeout=12):
            out["tcp"] = True
    except Exception as e:
        out["tcp_error"] = str(e)[:300]
    try:
        req = Request(url, headers=HEADERS, method="GET")
        with urlopen(req, timeout=25, context=ssl.create_default_context()) as res:
            out["http"] = res.status
            out["http_final_url"] = res.geturl()
            out["http_bytes"] = len(res.read(4096))
    except HTTPError as e:
        out["http"] = e.code
        out["http_final_url"] = e.geturl()
        out["http_error"] = str(e)[:300]
    except (URLError, TimeoutError, ssl.SSLError, OSError) as e:
        out["http_error"] = str(e)[:500]
    return out

def check_site(browser, site):
    item = {"name": site["name"], "url": site["url"], "checked_at": datetime.now(timezone.utc).isoformat()}
    item["network_probe"] = probe_network(site["url"])
    context = None
    try:
        state_file = STATE_DIR / (re.sub(r"[^a-z0-9]+", "_", site["name"].lower()) + ".json")
        kwargs = {"ignore_https_errors": True, "user_agent": HEADERS["User-Agent"], "locale": "ko-KR"}
        if state_file.exists():
            kwargs["storage_state"] = str(state_file)
        context = browser.new_context(**kwargs)
        page = context.new_page()
        response = page.goto(site["url"], wait_until="domcontentloaded", timeout=60000)
        page.wait_for_timeout(2500)
        item["browser_status"] = response.status if response else None
        item["final_url"] = page.url
        item["title"] = page.title()
        body = page.locator("body").inner_text(timeout=15000)
        lower = body.lower()
        if any(x.lower() in lower for x in LOGIN_IN):
            item["login_status"] = "로그인 표시 감지"
        elif any(x.lower() in lower for x in LOGIN_OUT):
            item["login_status"] = "로그인 여부 미확인(로그인 링크 노출)"
        else:
            item["login_status"] = "판별 불가"
        status = item["browser_status"]
        item["access_status"] = "성공" if status and status < 500 else "실패 또는 차단"
        item["result"] = "OK" if item["access_status"] == "성공" else "CHECK"
    except Exception as exc:
        item.update(access_status="브라우저 접속 실패", login_status="미확인", browser_error=str(exc)[:1200], result="FAIL")
    finally:
        if context:
            try: context.close()
            except Exception: pass
    return item

def main():
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        for site in SITES:
            result = None
            for attempt in range(1, 4):
                result = check_site(browser, site)
                result["attempt"] = attempt
                print(json.dumps(result, ensure_ascii=False), flush=True)
                if result["result"] == "OK":
                    break
                if attempt < 3:
                    time.sleep(attempt * 8)
            RESULTS.append(result)
        browser.close()
    payload = {"generated_at": datetime.now(timezone.utc).isoformat(), "sites": RESULTS}
    (ROOT / "test_results.json").write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    passed = sum(x["result"] == "OK" for x in RESULTS)
    print(f"SUMMARY: {passed}/{len(RESULTS)} sites reachable via browser")
    sys.exit(1 if passed != len(RESULTS) else 0)

if __name__ == "__main__":
    main()
