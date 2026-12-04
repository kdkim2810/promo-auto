import json, os, re, sys, time
from datetime import datetime, timezone
from pathlib import Path
from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]
SITES = json.loads((ROOT / "sites.json").read_text(encoding="utf-8"))
STATE_DIR = ROOT / "session_states"
STATE_DIR.mkdir(exist_ok=True)
RESULTS = []

LOGIN_IN = ["로그아웃", "logout", "마이페이지", "정보수정", "회원정보수정", "로그인 중"]
LOGIN_OUT = ["로그인", "login", "회원가입"]

def check_site(browser, site):
    item = {"name": site["name"], "url": site["url"], "checked_at": datetime.now(timezone.utc).isoformat()}
    context = None
    try:
        state_file = STATE_DIR / (re.sub(r"[^a-z0-9]+", "_", site["name"].lower()) + ".json")
        kwargs = {"ignore_https_errors": True}
        if state_file.exists():
            kwargs["storage_state"] = str(state_file)
        context = browser.new_context(**kwargs)
        page = context.new_page()
        response = page.goto(site["url"], wait_until="domcontentloaded", timeout=45000)
        page.wait_for_timeout(1800)
        item["http_status"] = response.status if response else None
        item["final_url"] = page.url
        item["title"] = page.title()
        body = page.locator("body").inner_text(timeout=10000)
        lower = body.lower()
        if any(x.lower() in lower for x in LOGIN_IN):
            item["login_status"] = "로그인 표시 감지"
        elif any(x.lower() in lower for x in LOGIN_OUT):
            item["login_status"] = "로그인 여부 미확인(로그인 링크 노출)"
        else:
            item["login_status"] = "판별 불가"
        item["access_status"] = "성공" if response and response.status < 400 else "HTTP 오류/응답 미확인"
        item["popup_pages"] = 0
        item["result"] = "OK" if item["access_status"] == "성공" else "CHECK"
    except Exception as exc:
        item.update(access_status="실패", login_status="미확인", error=str(exc)[:1200], result="FAIL")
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
                print(json.dumps(result, ensure_ascii=False))
                if result["result"] == "OK":
                    break
                if attempt < 3:
                    time.sleep(attempt * 10)
            RESULTS.append(result)
        browser.close()
    payload = {"generated_at": datetime.now(timezone.utc).isoformat(), "sites": RESULTS}
    out = ROOT / "test_results.json"
    out.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    failures = [x for x in RESULTS if x["result"] != "OK"]
    print(f"\nSUMMARY: {len(RESULTS)-len(failures)}/{len(RESULTS)} access checks passed")
    # Login marker is advisory until session-state secrets are configured.
    sys.exit(1 if failures else 0)

if __name__ == "__main__":
    main()
