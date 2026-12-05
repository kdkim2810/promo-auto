"""Read-only authenticated Linfree login and points verification.

Never performs attendance, opens a post form, or submits a post.
"""
import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

from playwright.sync_api import sync_playwright


BASE = "https://linfree.net"
OUT = Path("linfree-account-check.json")


def main():
    username = os.environ.get("LINFREE_USERNAME", "").strip()
    password = os.environ.get("LINFREE_PASSWORD", "")
    if not username or not password:
        raise RuntimeError("LINFREE_USERNAME / LINFREE_PASSWORD secrets are missing")

    result = {
        "checked_at": datetime.now(timezone.utc).isoformat(),
        "login": False,
        "points": None,
        "point_source": None,
        "posting_allowed": False,
        "side_effects": [],
    }
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(locale="ko-KR")
        page = context.new_page()
        try:
            response = page.goto(BASE + "/", wait_until="domcontentloaded", timeout=45000)
            page.wait_for_timeout(700)
            login_form = page.locator('input[name="mb_id"]')
            if login_form.count() == 0:
                login_links = page.locator('a[href*="/bbs/login.php"]')
                clicked = False
                for index in range(min(login_links.count(), 20)):
                    link = login_links.nth(index)
                    if link.is_visible():
                        link.click(timeout=8000)
                        clicked = True
                        break
                if not clicked:
                    page.goto(BASE + "/bbs/login.php", wait_until="domcontentloaded", timeout=45000)
                page.wait_for_load_state("domcontentloaded", timeout=15000)
                page.wait_for_timeout(700)
                login_form = page.locator('input[name="mb_id"]')
            if login_form.count() == 0:
                try:
                    diagnostic_body = re.sub(r"\\s+", " ", page.locator("body").inner_text(timeout=3000) or "")
                except Exception:
                    diagnostic_body = ""
                raise RuntimeError(
                    f"Login form unavailable; homepage_status={response.status if response else None}; "
                    f"url={page.url!r}; title={page.title()!r}; body={diagnostic_body[:700]!r}"
                )
            login_form.fill(username, timeout=10000)
            page.locator('input[name="mb_password"]').fill(password, timeout=10000)
            page.locator('form[name="flogin"] button[type="submit"]').click()
            page.wait_for_load_state("domcontentloaded", timeout=20000)
            page.wait_for_timeout(1800)

            body = re.sub(r"\s+", " ", page.locator("body").inner_text(timeout=10000) or "")
            if page.locator('input[name="mb_password"]').count() or "로그인" in page.title() and "로그아웃" not in body:
                if any(word in body for word in ("자동등록방지", "보안문자", "사람인지 확인", "비정상적인")):
                    raise RuntimeError("Linfree login is blocked by a security challenge")
                raise RuntimeError("Linfree login did not complete; check credentials or site response")

            result["login"] = True
            # The signed-in header/card is the source of truth. Require an
            # explicit label/value pair; never infer a balance from attendance.
            patterns = (
                r"포인트\s*[:：]?\s*([0-9][0-9,]*)",
                r"MP\s*\(\s*Member\s*Point\s*\)\s*[:：]?\s*([0-9][0-9,]*)",
                r"Member\s*Point\s*[:：]?\s*([0-9][0-9,]*)",
            )
            for pattern in patterns:
                match = re.search(pattern, body, re.I)
                if match:
                    result["points"] = int(match.group(1).replace(",", ""))
                    result["point_source"] = "authenticated_homepage_login_card"
                    break
            if result["points"] is None:
                raise RuntimeError("Login succeeded, but the visible account point balance could not be read")

            result["posting_allowed"] = result["points"] >= 200
            result["status"] = "PASS"
            print(json.dumps(result, ensure_ascii=False, indent=2))
        finally:
            context.close()
            browser.close()

    OUT.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    if result.get("status") != "PASS":
        raise RuntimeError("Linfree account check did not pass")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        failure = {
            "checked_at": datetime.now(timezone.utc).isoformat(),
            "status": "FAIL",
            "error": str(exc),
            "side_effects": [],
        }
        OUT.write_text(json.dumps(failure, ensure_ascii=False, indent=2), encoding="utf-8")
        print(json.dumps(failure, ensure_ascii=False), file=sys.stderr)
        raise
