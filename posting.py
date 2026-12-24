import hashlib
import json
import os
import re
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import urljoin, urlparse, parse_qs, urlencode
from pathlib import Path

BOARD_URLS = {
    "프리베네": "https://freebene.com/etc",
    "프리월드": "https://free-world.xyz/board5",
    "린프리": "https://linfree.net/etc_freeserver",
    "UAMI7": "https://uami7.net/bbs/board.php?bo_table=manu5_51&sca=%EA%B8%B0%ED%83%80",
    "투데이존": "https://todayzo.net/bbs/board.php?bo_table=etc",
    "오락실": "https://oraksil.cc/bbs/board.php?bo_table=etc",
}

FREEWORLD_WRITE_URL = "https://free-world.xyz/index.php?mid=board5&act=dispBoardWrite"

LINFREE_ATTENDANCE_URL = "https://linfree.net/bbs/board.php?bo_table=attendance"
LINFREE_ATTENDANCE_SEARCH_URL = "https://linfree.net/attendance"

# Single source of truth for the Linfree posting threshold. README/CI must
# match this value (210P); do not reintroduce the old 200P figure.
LINFREE_POST_THRESHOLD = 210

# The five default boards, in posting order. A run ends once five posts exist.
PRIMARY_SITES = ("프리베네", "프리월드", "UAMI7", "투데이존", "오락실")
TARGET_POST_COUNT = 5

# Linfree only stands in for a default board that failed or was skipped; it
# is never visited while the default boards can still reach five posts.
# Set to False to stop all Linfree visits, attendance, and posting.
FALLBACK_SITE = "린프리"
LINFREE_FALLBACK_ENABLED = True

# Boards whose post form has no image attachment.
SITES_WITHOUT_IMAGE = ("린프리",)

# Minimum hours between two posts on the same board. The Freebene value is an
# estimate reported by the operator, not a confirmed site rule.
POST_INTERVAL_HOURS = {"프리베네": 24}

KST = timezone(timedelta(hours=9))
LINFREE_ATTENDANCE_COOLDOWN_SECONDS = 75

# UAMI7 requires at least three chat lines per day before posting; without
# them the submit silently returns to a blank form. Greetings are sent for
# real even in dry-run mode (they are the posting precondition being tested).
UAMI7_CHAT_MESSAGES = ("안녕하세요~", "반갑습니다!", "좋은 하루 보내세요")
UAMI7_CATEGORY = "기타"


class RunCancelled(RuntimeError):
    """The operator stopped the whole run."""


class PostBlocked(RuntimeError):
    """The site cannot take a post now and nothing was published.

    The caller may safely let the fallback board fill the slot.
    """


class ChallengeSkipped(PostBlocked):
    """A security code was not completed by the operator."""


class PostIntervalNotElapsed(PostBlocked):
    """The minimum time since the previous post has not passed."""


class PostRejected(PostBlocked):
    """The site explicitly refused the post."""


class LinfreeInsufficientPoints(PostBlocked):
    """The Linfree balance is still below the threshold after attendance.

    The exact balance is never included in the message/log.
    """


def linfree_can_post(points):
    """True when the known balance meets the posting threshold."""
    return points is not None and points >= LINFREE_POST_THRESHOLD


def interval_remaining(site, last_posted_at, now=None):
    """Return the timedelta left before ``site`` may be posted to, or None.

    ``last_posted_at`` is a timezone-aware ISO timestamp. Missing, damaged,
    or future timestamps never block a post.
    """
    hours = POST_INTERVAL_HOURS.get(site)
    if not hours or not last_posted_at:
        return None
    try:
        last = datetime.fromisoformat(str(last_posted_at))
        elapsed = (now or datetime.now(timezone.utc)) - last
    except (TypeError, ValueError):
        return None
    if elapsed < timedelta(0):
        return None
    remaining = timedelta(hours=hours) - elapsed
    return remaining if remaining > timedelta(0) else None


_INTERVAL_REJECTION = re.compile(
    r"너무\s*빠른\s*시간|연속(?:해서|으로|하여).{0,20}(?:글|게시|등록|작성|올릴)"
    r"|(?:글쓰기|게시|작성|등록)\s*(?:제한\s*)?간격"
    r"|\d+\s*(?:시간|분|초|일).{0,25}(?:이내|이후|후에|뒤에|지나|경과|마다|간격|한\s*번|1\s*회|1\s*개)",
    re.S,
)
_CAPTCHA_REJECTION = re.compile(
    r"(?:자동\s*등록\s*방지|보안\s*(?:문자|코드)|캡챠|캡차|captcha).{0,40}"
    r"(?:틀|일치하지|잘못|올바르지|입력|확인(?:되지|할\s*수|해)|실패|incorrect|invalid)",
    re.S | re.I,
)
_PERMISSION_REJECTION = re.compile(r"권한이\s*없|로그인\s*(?:후|이\s*필요)|회원만")


def classify_rejection(site, message):
    """Turn an explicit site refusal (JS alert text) into a PostBlocked.

    Returns None when the message is not recognised as a refusal. Point
    messages may contain the exact balance, so their text is never repeated.
    """
    text = re.sub(r"\s+", " ", str(message or "")).strip()
    if not text:
        return None
    if re.search(r"(?:등록|작성|게시|저장)\s*(?:이\s*)?(?:되었|됐|완료)", text):
        return None
    if "포인트" in text or re.search(r"\bpoints?\b", text, re.I):
        if site == "린프리" and re.search(r"포인트\s*\(\d+\).*?글쓰기\s*\(-?\d+\)", text):
            return LinfreeInsufficientPoints(
                f"린프리 포인트 부족: 글쓰기 기준 {LINFREE_POST_THRESHOLD}P 미달입니다.")
        if re.search(r"부족|없|불가|모자", text):
            return PostRejected(f"{site} 서버 응답: 포인트/작성 불가 안내가 표시됐습니다.")
        return None
    if _CAPTCHA_REJECTION.search(text):
        return ChallengeSkipped(f"{site} 서버 응답: 보안코드 확인 실패 · {text[:200]}")
    if _INTERVAL_REJECTION.search(text) and re.search(
            r"없|불가|가능|제한|남았|기다|다시", text):
        return PostIntervalNotElapsed(f"{site} 서버 응답: 게시 간격 제한 · {text[:200]}")
    if "불가" in text or _PERMISSION_REJECTION.search(text):
        return PostRejected(f"{site} 서버 응답: 작성 불가 · {text[:200]}")
    return None


def _install_dialog_capture(page):
    """Remember the latest JS alert so a refusal is not reported as something else."""
    if getattr(page, "_promo_dialog_capture_installed", False):
        return

    def capture_dialog(dialog):
        try:
            page._promo_last_dialog_message = dialog.message
        except Exception:
            pass

    try:
        page.on("dialog", capture_dialog)
        page._promo_dialog_capture_installed = True
    except Exception:
        pass


def _take_dialog_message(page):
    message = getattr(page, "_promo_last_dialog_message", "")
    try:
        page._promo_last_dialog_message = ""
    except Exception:
        pass
    return message if isinstance(message, str) else ""


def _step(log, name):
    """Tell the app which step is running so failures name the exact step."""
    handler = getattr(log, "step", None)
    if handler is not None:
        try:
            handler(name)
        except Exception:
            pass


def _emit(log, site=None, step=None, event="message", **fields):
    """Forward a structured event if the log callable supports it.

    Plain ``log(message)`` callables (tests, legacy callers) keep working;
    the desktop app passes a callable with an ``event`` method bound to the
    per-run JSONL logger.
    """
    handler = getattr(log, "event", None)
    if handler is None:
        return
    try:
        handler(site=site, step=step, event=event, **fields)
    except Exception:
        pass


def _page_context(page):
    """Best-effort (url, title) for structured events; never raises."""
    try:
        url = page.url or ""
    except Exception:
        url = ""
    try:
        title = page.title() or ""
    except Exception:
        title = ""
    return url, title


class PostSubmissionUncertain(RuntimeError):
    """The post submit action was triggered but publication could not be confirmed."""

PROMO_TITLE = "☀️거상 프리서버 ☀️현존 최신팩!☑️상도기원 서버☑️ 12월01일 신규 오픈!☀️"
PROMO_BODY = """☀️거상 프리서버 ☀️현존 최신팩!☑️상도기원 서버☑️ 12월01일 신규 오픈!☀️

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
☀️거상 상도기원 서버☀️
현존 최신팩 · 경험치 1000% · 드랍률 2배
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
📌 기본 설정
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
◆ 경험치: 평일 1000% / 주말 1200~1500%
◆ 밸런스: 천왕 스킬 초뎀으로 수정
◆ 본섭화 패치중 - 일부커스텀 패치 예정

🎁 계정 활성화 시 초보자 패키지 즉시 지급

✔ 사천왕 선택권 2장
✔ 초선 증서
✔ 정령알 선택권
✔ 수호부(오)
✔ 1차 전직 증서

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
📜 초보자 군영 & 퀘스트 보상
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
◆ 도핑 아이템 영구 무료
◆ 금전 500만 냥 & 신용도 100
◆ 주인공 경험치 20억 (즉시 200레벨 달성)
◆ 천라 세트 등 다양한 육성 지원

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
⚙️ 편의성 및 스킬 개편
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
◆ 상단 경험치 요구량 대폭 감소
◆ 공명 · 유방 · 초선의 지혜 공식 개편 (총스탯 ÷ 5)
◆ 용병 특성기술 포인트 상향 (본캐 특성 제외)
└ 250레벨: 20개 / 260레벨: 30개

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
🔥 빠른 성장 · 편리한 육성 · 새로운 거상 라이프 🔥

👉 디스코드 바로가기: https://discord.gg/VkWqG93gzW"""

CAPTCHA_MARKERS = (
    "captcha", "recaptcha", "hcaptcha", "turnstile",
    "사람인지 확인", "자동등록방지", "보안문자", "봇이 아닙니다",
    "문자열 입력", "문자 입력", "표시된 문자를 입력", "아래 문자를 입력",
    "이미지의 문자", "이미지에 표시된 문자",
    "사용자가 인간인지 확인", "계속하기 전에 보안 검사를 완료하세요",
    "사용자가 봇이 아님을 확인", "보안 검사를 완료", "보안 검사",
)


def _visible(locator):
    try:
        return locator.count() > 0 and locator.first.is_visible()
    except Exception:
        return False


def _find_write_page(page, board_url, checkpoint=None, cancel_event=None, site=None, log=None):
    site = site or "사이트"
    _install_dialog_capture(page)
    _take_dialog_message(page)
    last_error = ""

    def raise_if_rejected(target=None):
        for candidate in (page, target):
            if candidate is None:
                continue
            rejection = classify_rejection(site, _take_dialog_message(candidate))
            if rejection is not None:
                raise rejection

    def note_failure(exc, selector):
        nonlocal last_error
        last_error = str(exc).splitlines()[0][:160] if str(exc) else type(exc).__name__
        _emit(log, site=site, step="글쓰기 화면", event="write_button_attempt",
              result="failed", selector_used=selector, message=last_error)

    page.goto(board_url, wait_until="domcontentloaded", timeout=30000)
    page.wait_for_timeout(900)
    expected = urlparse(board_url)
    current = urlparse(page.url)
    if expected.netloc == "linfree.net" and current.path.rstrip("/") == "/bbs/new.php":
        page.goto(board_url, wait_until="domcontentloaded", timeout=30000)
        page.wait_for_timeout(1200)
    try:
        page.wait_for_load_state("networkidle", timeout=2500)
    except Exception:
        pass

    _handle_write_interstitial(page, checkpoint, site, cancel_event, log)

    subject_selector = (
        'input[name="wr_subject"], input#wr_subject, '
        'input[name="subject"], input[name="title"], input#title'
    )

    def has_editor(target):
        try:
            return target.locator(subject_selector).count() > 0
        except Exception:
            return False

    def activate(item, href=None):
        target = page
        try:
            target_attr = (item.get_attribute("target") or "").lower()
        except Exception:
            target_attr = ""
        if href and not href.lower().startswith(("javascript:", "#")) and target_attr != "_blank":
            page.goto(urljoin(page.url, href), wait_until="domcontentloaded", timeout=30000)
        else:
            try:
                with page.expect_popup(timeout=2500) as popup_info:
                    item.click(timeout=5000)
                target = popup_info.value
                _install_dialog_capture(target)
            except Exception:
                # The click may already have navigated the current tab. Never
                # click a second time: repeated clicks can submit or navigate twice.
                target = page
            try:
                target.wait_for_load_state("domcontentloaded", timeout=12000)
            except Exception:
                pass
        try:
            target.wait_for_load_state("domcontentloaded", timeout=8000)
        except Exception:
            pass
        # Critical: Freebene's human-check interstitial is shown by the write
        # button navigation. Detect and hand it off before searching for editor fields.
        # Wait briefly for the interstitial title/body to hydrate after the
        # navigation commit; checking only once can race the page's JS render.
        if urlparse(board_url).hostname in ("freebene.com", "www.freebene.com"):
            challenge_deadline = time.monotonic() + 5
            while time.monotonic() < challenge_deadline:
                if _captcha_visible(target):
                    break
                target.wait_for_timeout(250)
        _handle_write_interstitial(target, checkpoint, site, cancel_event, log)
        try:
            if urlparse(board_url).hostname in ("freebene.com", "www.freebene.com"):
                # The manual Cloudflare check can clear before the write form is
                # redirected/hydrated. Keep waiting on this destination; never
                # fall back to searching/clicking the board's write button again.
                editor_deadline = time.monotonic() + 45
                while time.monotonic() < editor_deadline:
                    if target.is_closed():
                        break
                    if _captcha_visible(target):
                        _handle_write_interstitial(target, checkpoint, site, cancel_event, log)
                    try:
                        editor = target.locator(subject_selector).first
                        if editor.count() and editor.is_visible():
                            break
                    except Exception:
                        pass
                    target.wait_for_timeout(500)
            else:
                target.locator(subject_selector).first.wait_for(state="visible", timeout=6000)
        except (PostBlocked, RunCancelled):
            raise
        except Exception:
            target.wait_for_timeout(1000)
        if not has_editor(target):
            try:
                live_pages = [candidate for candidate in page.context.pages if not candidate.is_closed()]
                for candidate in live_pages:
                    if has_editor(candidate):
                        return candidate
            except Exception:
                pass
        return target

    if has_editor(page):
        return page

    if expected.hostname in ("free-world.xyz", "www.free-world.xyz"):
        # Try the canonical write action first. If authentication is required,
        # use the site's real bottom-left key icon link to open its login form.
        page.goto(FREEWORLD_WRITE_URL, wait_until="domcontentloaded", timeout=30000)
        page.wait_for_timeout(700)
        if has_editor(page):
            return page
        try:
            page_text = re.sub(r"\s+", " ", page.locator("body").inner_text(timeout=1500) or "")
        except Exception:
            page_text = ""
        login_required = (
            "로그인이 필요합니다" in page_text
            or "로그인 후" in page_text
            or page.locator('input[type="password"]:visible').count() > 0
            or "act=dispMemberLoginForm" in page.url
        )
        if login_required:
            page.goto(board_url, wait_until="domcontentloaded", timeout=30000)
            page.wait_for_timeout(500)
            login_link = page.locator('a[href="/index.php?act=dispMemberLoginForm"], a[href*="act=dispMemberLoginForm"]')
            if login_link.count() and _visible(login_link.first):
                login_link.first.click(timeout=8000)
                try:
                    page.wait_for_load_state("domcontentloaded", timeout=10000)
                except Exception:
                    pass
                page.wait_for_timeout(500)
                raise RuntimeError(
                    f"프리월드: 좌측 하단 로그인 버튼을 눌러 로그인 페이지를 열었습니다. "
                    f"Edge에서 로그인한 뒤 다시 실행하세요. 현재 URL: {page.url}"
                )
            if "act=dispMemberLoginForm" in page.url or page.locator('input[type="password"]:visible').count():
                raise RuntimeError(
                    f"프리월드: 로그인 페이지가 열렸습니다. Edge에서 로그인한 뒤 다시 실행하세요. 현재 URL: {page.url}"
                )
            raise RuntimeError(
                "프리월드: 로그인이 필요하지만 게시판의 좌측 하단 로그인 링크를 찾지 못했습니다. "
                "게시판 하단의 열쇠 아이콘 링크를 확인하세요."
            )
        raise RuntimeError(
            f"프리월드: Rhymix 글쓰기 폼을 찾지 못했습니다. "
            f"현재 URL: {page.url} | 페이지 제목: {page.title()}"
        )

    if expected.netloc == "linfree.net":
        # Exact control observed on the live Linfree board page. The skin uses
        # utility classes rather than the generic btn_write selectors below.
        exact_write_button = page.locator(
            "#bo_btn_top > div > div.px-3.px-sm-0.text-right > a.btn.btn-primary.nofocus.py-1.ml-2"
        )
        if exact_write_button.count() and _visible(exact_write_button.first):
            item = exact_write_button.first
            href = item.get_attribute("href") or ""
            if href:
                target_url = urljoin(page.url, href)
                parsed_target = urlparse(target_url)
                if parsed_target.hostname in ("linfree.net", "www.linfree.net"):
                    target_url = parsed_target._replace(
                        scheme="https", netloc="linfree.net"
                    ).geturl()
                    # Linfree can leave long requests open after navigation commits.
                    # Inspect the destination without waiting 30s for DOMContentLoaded.
                    page.goto(target_url, wait_until="commit", timeout=15000)
                    page.wait_for_timeout(1200)
                    raise_if_rejected()
                    try:
                        page.wait_for_load_state("networkidle", timeout=2500)
                    except Exception:
                        pass
                    raise_if_rejected()
                    if has_editor(page):
                        return page
            else:
                candidate = activate(item, "")
                if has_editor(candidate):
                    return candidate

        # Keep href-based discovery as a fallback for alternate Linfree skins.
        # The exact top button above is authoritative for the current skin.
        # Resolve it by its destination, not guessed visible text.
        # Resolve it by its destination, not skin classes or a guessed label.
        direct_links = page.locator('a[href*="/etc_freeserver/write"]')
        for index in range(min(direct_links.count(), 20)):
            item = direct_links.nth(index)
            if not _visible(item):
                continue
            href = item.get_attribute("href") or ""
            if not href:
                continue
            target_url = urljoin(page.url, href)
            parsed_target = urlparse(target_url)
            if parsed_target.hostname not in ("linfree.net", "www.linfree.net"):
                continue
            target_url = parsed_target._replace(scheme="https", netloc="linfree.net").geturl()
            page.goto(target_url, wait_until="commit", timeout=15000)
            page.wait_for_timeout(1200)
            raise_if_rejected()
            try:
                page.wait_for_load_state("networkidle", timeout=2500)
            except Exception:
                pass
            raise_if_rejected()
            if has_editor(page):
                return page
            # This link is authoritative. Do not click or navigate it again
            # through broad fallback selectors when the server has rejected it.
            break

    selectors = [
        '#bo_list .btn_bo_user a', '.btn_bo_user a', 'a.btn_write',
        'a#btn_write', 'button#btn_write', '.btn_write a',
        'a[title*="글쓰기"]', 'button[title*="글쓰기"]',
        'a[aria-label*="글쓰기"]', 'button[aria-label*="글쓰기"]',
        'a:has-text("글쓰기")', 'button:has-text("글쓰기")',
        'input[type="button"][value*="글쓰기"]',
        'a:has-text("글 작성")', 'button:has-text("글 작성")',
        'a:has-text("새 글")', 'button:has-text("새 글")',
        'a[href*="write.php"]', 'a[href*="mode=write"]',
        'a[onclick*="write"]', 'button[onclick*="write"]'
    ]
    attempted = set()
    for selector in selectors:
        try:
            loc = page.locator(selector)
            for index in range(min(loc.count(), 20)):
                item = loc.nth(index)
                if not _visible(item):
                    continue
                href = item.get_attribute("href") or ""
                resolved = urlparse(urljoin(page.url, href)) if href else None
                if expected.netloc == "linfree.net" and resolved and resolved.path.rstrip("/") == "/bbs/new.php":
                    continue
                key = (selector, index, href)
                if key in attempted:
                    continue
                attempted.add(key)
                try:
                    candidate = activate(item, href)
                    if has_editor(candidate):
                        return candidate
                    raise_if_rejected(candidate)
                except (PostBlocked, RunCancelled):
                    raise
                except Exception as exc:
                    raise_if_rejected()
                    note_failure(exc, selector)
                    continue
        except (PostBlocked, RunCancelled):
            raise
        except Exception as exc:
            note_failure(exc, selector)
            continue

    # Skin-specific controls may have no visible text but expose a useful
    # title, aria-label, class, href or onclick value.
    controls = page.locator('a,button,input[type="button"],input[type="submit"],[role="button"],div[onclick],span[onclick],img[alt*="글쓰기"],img[title*="글쓰기"]')
    for index in range(min(controls.count(), 350)):
        item = controls.nth(index)
        if not _visible(item):
            continue
        try:
            label = " ".join(filter(None, [
                item.inner_text(), item.get_attribute("value"), item.get_attribute("title"),
                item.get_attribute("aria-label"), item.get_attribute("alt"),
                item.get_attribute("class"), item.get_attribute("href"), item.get_attribute("onclick")
            ])).strip().casefold()
        except Exception:
            label = ""
        if expected.netloc == "linfree.net":
            href_value = item.get_attribute("href") or ""
            resolved = urlparse(urljoin(page.url, href_value)) if href_value else None
            if resolved and (
                resolved.path.rstrip("/") == "/bbs/new.php"
                or resolved.path.rstrip("/") == "/etc_freeserver/write"
            ):
                continue
        if not any(word in label for word in (
            "글쓰기", "글 작성", "게시글 작성", "새 글", "새글", "글 등록",
            "게시글 등록", "btn_write", "write.php", "mode=write", "write"
        )):
            continue
        try:
            candidate = activate(item, item.get_attribute("href") or "")
            if has_editor(candidate):
                return candidate
            raise_if_rejected(candidate)
        except (PostBlocked, RunCancelled):
            raise
        except Exception as exc:
            raise_if_rejected()
            note_failure(exc, "label")
            continue

    raise_if_rejected()
    raise RuntimeError(
        f"게시판 글쓰기 버튼을 찾지 못했거나 작성 화면을 열지 못했습니다. "
        f"현재 URL: {page.url} | 페이지 제목: {page.title()}"
        + (f" | 마지막 오류: {last_error}" if last_error else "")
    )

def _fill_first(page, selectors, value, log=None, site=None, step=None):
    tried = []
    for selector in selectors:
        tried.append(selector)
        loc = page.locator(selector)
        for i in range(min(loc.count(), 6)):
            item = loc.nth(i)
            if _visible(item) and item.is_editable():
                item.fill(value, timeout=5000)
                _emit(log, site=site, step=step, event="selector_matched",
                      result="success", selectors_tried=tried,
                      selector_used=selector)
                return True
    _emit(log, site=site, step=step, event="selector_matched",
          result="not_found", selectors_tried=tried, selector_used=None)
    return False


def _fill_body(page, body, log=None, site=None):
    # Some rich-text editors expose their editable document body with
    # spellcheck=false instead of a contenteditable attribute.
    root_body = page.locator('body[spellcheck="false"]').first
    try:
        if root_body.count() and root_body.is_visible():
            editable = root_body.is_editable() or bool(root_body.evaluate(
                "(el) => el.isContentEditable || el.ownerDocument.designMode === 'on'"
            ))
            if editable:
                root_body.fill(body, timeout=5000)
                return True
    except Exception:
        pass

    selectors = [
        'textarea[name="wr_content"]', 'textarea#wr_content',
        'textarea[name="content"]', 'textarea[name="message"]',
        '[contenteditable="true"]', '.se2_inputarea', '.cke_editable',
        '.note-editable', '[role="textbox"]'
    ]
    if _fill_first(page, selectors, body, log=log, site=site, step="글쓰기"):
        return True

    # Only target known rich-text editor surfaces in frames. Never fill an
    # arbitrary iframe body: ad/login frames can otherwise receive the post.
    frame_selectors = [
        'body[contenteditable="true"]', 'body#tinymce',
        'body[spellcheck="false"]',
        '[contenteditable="true"]', '.se2_inputarea', '.cke_editable',
        '.note-editable', '[role="textbox"]'
    ]
    for frame in page.frames:
        for selector in frame_selectors:
            try:
                loc = frame.locator(selector)
                for i in range(min(loc.count(), 5)):
                    item = loc.nth(i)
                    if item.is_visible():
                        editable = item.is_editable()
                        if not editable and selector == 'body[spellcheck="false"]':
                            editable = bool(item.evaluate(
                                "(el) => el.isContentEditable || el.ownerDocument.designMode === 'on' || el.getAttribute('contenteditable') === 'true'"
                            ))
                        if editable:
                            item.fill(body, timeout=4000)
                            _emit(log, site=site, step="글쓰기",
                                  event="selector_matched", result="success",
                                  selectors_tried=frame_selectors,
                                  selector_used=f"frame:{selector}")
                            return True
            except Exception:
                continue
    return False


def _normalize_body_text(value):
    return re.sub(r"\s+", " ", str(value or "")).strip()


def _site_specific_body(site, body):
    """Apply only the publishing site's explicitly configured body rules."""
    if site == "투데이존":
        return "디스코드 바로가기: https://discord.gg/VkWqG93gzW"
    if site == "프리베네":
        # Preserve the visual hierarchy with symbols supported by legacy boards.
        replacements = {
            "📌": "※", "🎁": "✧", "📜": "▤",
            "⚙️": "◆", "🔥": "★", "👉": "▶",
        }
        for source, replacement in replacements.items():
            body = body.replace(source, replacement)
    return body


def _verify_body_filled(page, expected_body, log=None, attempts=4):
    """Read back the actual editor value; never submit a partial body."""
    selectors = (
        'textarea[name="wr_content"]', 'textarea#wr_content',
        'textarea[name="content"]', 'textarea[name="message"]',
        '[contenteditable="true"]', '.se2_inputarea', '.cke_editable',
        '.note-editable', '[role="textbox"]', 'body[spellcheck="false"]'
    )
    expected = _normalize_body_text(expected_body)
    for attempt in range(max(1, attempts)):
        for frame in page.frames:
            for selector in selectors:
                try:
                    loc = frame.locator(selector)
                    for index in range(min(loc.count(), 5)):
                        item = loc.nth(index)
                        if not item.is_visible():
                            continue
                        actual = item.evaluate("""el => {
                            if (el.matches('textarea,input')) return el.value || '';
                            return el.innerText || el.textContent || '';
                        }""")
                        if _normalize_body_text(actual) == expected:
                            if log:
                                log(f"본문 입력 검증 완료 · {len(expected)}자")
                            return True
                except Exception:
                    continue
        if attempt + 1 < attempts:
            page.wait_for_timeout(750)
    if log:
        log("본문 입력 검증 실패 · 등록 버튼 클릭 차단")
    return False


def _prepare_freeworld_image_insertion(page, log=None):
    """Let Rhymix finish applying pasted text, then anchor the caret after the full body."""
    page.wait_for_timeout(2500)
    selectors = (
        'body[spellcheck="false"]', '[contenteditable="true"]',
        '.rhymix_content', 'textarea[name="content"]', 'textarea[name="message"]'
    )
    prepared = False
    for frame in page.frames:
        for selector in selectors:
            try:
                loc = frame.locator(selector)
                for index in range(min(loc.count(), 5)):
                    item = loc.nth(index)
                    if not item.is_visible():
                        continue
                    result = item.evaluate("""el => {
                        if (el.isContentEditable || el.getAttribute('contenteditable') === 'true' ||
                            el.ownerDocument.designMode === 'on') {
                            el.focus();
                            const range = el.ownerDocument.createRange();
                            range.selectNodeContents(el);
                            range.collapse(false);
                            const selection = el.ownerDocument.getSelection();
                            selection.removeAllRanges();
                            selection.addRange(range);
                            return true;
                        }
                        if (el.matches('textarea,input')) {
                            el.focus();
                            const end = (el.value || '').length;
                            el.setSelectionRange(end, end);
                            return true;
                        }
                        return false;
                    }""")
                    if result:
                        prepared = True
                        break
            except Exception:
                continue
        if prepared:
            break
    page.wait_for_timeout(750)
    if log:
        log("프리월드: 본문 입력 반영 대기 및 커서를 본문 끝으로 이동 완료" if prepared
            else "프리월드: 본문 입력 안정화 대기 완료 (커서 위치 자동 보정 대상 편집기 미확인)")
    return prepared


def _captcha_visible(page):
    # Freebene sometimes changes title/body after /etc/write commits.
    # Include its exact heading and inspect the live DOM on every poll.
    text_parts = []
    try:
        text_parts.append(page.title() or "")
    except Exception:
        pass
    try:
        text_parts.append(page.locator("body").inner_text(timeout=2000) or "")
    except Exception:
        pass
    try:
        text_parts.append(page.url or "")
    except Exception:
        pass
    text = " ".join(text_parts).lower()
    if any(x in text for x in CAPTCHA_MARKERS):
        return True
    selectors = (
        'iframe[src*="captcha"], iframe[src*="recaptcha"], iframe[src*="hcaptcha"], '
        'iframe[src*="turnstile"], .g-recaptcha, .h-captcha, .cf-turnstile, '
        '.captcha, #captcha, input[name*="captcha"], '
        'input[placeholder*="문자"], input[aria-label*="문자"], '
        'input[name*="문자"], input[name*="string"], input[placeholder*="string"], '
        'input[name*="code"], input[placeholder*="code"]'
    )
    for frame in page.frames:
        try:
            loc = frame.locator(selectors)
            for i in range(min(loc.count(), 8)):
                if loc.nth(i).is_visible():
                    return True
        except Exception:
            continue
    return False


def _challenge_text_visible(page):
    markers = (
        "verify you are human", "checking your browser", "complete the security check",
        "사람인지 확인", "사용자가 인간인지 확인", "보안 검사를 완료", "보안 검사",
        "자동등록방지", "보안문자", "봇이 아닙니다",
        "인증을 완료", "인증번호를 입력", "보안코드"
    )
    try:
        text = (page.locator("body").inner_text(timeout=2000) or "").lower()
        return any(marker in text for marker in markers)
    except Exception:
        return False


def _captcha_satisfied(page):
    # A challenge iframe may remain after success. Treat an explicit response
    # token or checked/success state as proof; otherwise wait for the visible
    # challenge itself to disappear instead of assuming success from missing text.
    token_selectors = (
        'textarea[name="g-recaptcha-response"]',
        'textarea[name="h-captcha-response"]',
        'input[name="cf-turnstile-response"]',
        'textarea[name="cf-turnstile-response"]',
        'input[name*="captcha-response"]',
        'textarea[name*="captcha-response"]',
    )
    for frame in page.frames:
        for selector in token_selectors:
            try:
                loc = frame.locator(selector)
                for i in range(min(loc.count(), 4)):
                    value = loc.nth(i).input_value(timeout=400)
                    if value and value.strip():
                        return True
            except Exception:
                continue
        try:
            checked = frame.locator(
                'input[type="checkbox"]:checked, [role="checkbox"][aria-checked="true"], '
                '[data-state="solved"], [data-status="success"]'
            )
            if checked.count() and any(checked.nth(i).is_visible() for i in range(min(checked.count(), 4))):
                return True
        except Exception:
            pass
    if _challenge_text_visible(page):
        return False
    # A widget that is still visible without a response token is not yet passed.
    return not _captcha_visible(page)


def _challenge_kind(page):
    """Classify the visible bot check for logging; never raises."""
    haystacks = []
    try:
        haystacks.append(page.url or "")
    except Exception:
        pass
    try:
        haystacks.append(page.title() or "")
    except Exception:
        pass
    for frame in getattr(page, "frames", []) or []:
        try:
            haystacks.append(frame.url or "")
        except Exception:
            continue
    text = " ".join(haystacks).lower()
    if "turnstile" in text or "challenges.cloudflare" in text:
        return "cloudflare_turnstile"
    if "recaptcha" in text:
        return "recaptcha"
    if "hcaptcha" in text:
        return "hcaptcha"
    if "cloudflare" in text or "just a moment" in text:
        return "cloudflare_interstitial"
    if _challenge_text_visible(page):
        return "string_or_image_entry"
    if _captcha_visible(page):
        return "unknown_challenge"
    return None


_ENTRY_FIELD_SELECTOR = (
    'input[name*="captcha" i]:not([type="hidden"]):not([name*="response" i]), '
    'input[placeholder*="문자"]:not([type="hidden"]), '
    'input[placeholder*="보안코드"]:not([type="hidden"]), '
    'input[aria-label*="문자"]:not([type="hidden"])'
)
_ENTRY_MARKERS = (
    "자동등록방지", "보안문자", "보안코드", "문자열 입력", "문자 입력",
    "표시된 문자", "아래 문자를 입력", "이미지의 문자",
)


def _entry_fields(page):
    """Visible inputs where the operator must type a security code."""
    fields = []
    for frame in getattr(page, "frames", []) or []:
        try:
            loc = frame.locator(_ENTRY_FIELD_SELECTOR)
            for index in range(min(loc.count(), 6)):
                item = loc.nth(index)
                if item.is_visible() and item.is_editable():
                    fields.append(item)
        except Exception:
            continue
    return fields


def _entry_challenge(page):
    """True when a person must type a code, as opposed to a checkbox widget."""
    if _entry_fields(page):
        return True
    if _challenge_kind(page) in ("cloudflare_turnstile", "recaptcha", "hcaptcha"):
        return False
    try:
        text = page.locator("body").inner_text(timeout=2000) or ""
    except Exception:
        return False
    return any(marker in text for marker in _ENTRY_MARKERS)


def _entry_left_empty(page):
    """True when a code field is still blank. The value itself is never used."""
    for field in _entry_fields(page):
        try:
            if not (field.input_value(timeout=400) or "").strip():
                return True
        except Exception:
            continue
    return False


def try_auto_challenge_checkbox(page, log=None, site=None):
    """Best-effort single click on a visible human-check checkbox.

    This only performs the same checkbox click a user would make on
    Turnstile/reCAPTCHA/hCaptcha widgets and then lets the caller poll for
    the satisfied state. It is not a CAPTCHA solver: string/image entry
    challenges are never attempted here and still go to the manual popup.
    Returns True when a click was attempted.
    """
    frame_selectors = (
        'iframe[src*="challenges.cloudflare.com"]',
        'iframe[src*="turnstile"]',
        'iframe[src*="recaptcha"]',
        'iframe[src*="hcaptcha"]',
        'iframe[title*="Cloudflare"]',
        'iframe[title*="reCAPTCHA"]',
        'iframe[title*="hCaptcha"]',
    )
    checkbox_selectors = (
        'input[type="checkbox"]',
        '[role="checkbox"]',
        'label:has-text("사람인지 확인")',
        'label:has-text("로봇이 아닙니다")',
        'label:has-text("Verify you are human")',
        'label:has-text("I am human")',
    )
    for frame_selector in frame_selectors:
        try:
            frames = page.frame_locator(frame_selector)
            frame = frames.first
            for selector in checkbox_selectors:
                try:
                    loc = frame.locator(selector)
                    for index in range(min(loc.count(), 4)):
                        item = loc.nth(index)
                        if item.is_visible() and item.is_enabled():
                            item.click(timeout=4000)
                            if log:
                                log("봇 확인 체크박스 자동 클릭 시도 · 통과 여부 대기")
                            _emit(log, site=site, step="봇체크",
                                  event="auto_challenge_click", result="attempted",
                                  challenge_kind=_challenge_kind(page),
                                  auto_attempt=True, manual_popup=False,
                                  selector_used=f"{frame_selector} >> {selector}")
                            return True
                except Exception:
                    continue
        except Exception:
            continue
    # Same-document checkbox (no iframe), e.g. a plain Turnstile container.
    for selector in (
        '.cf-turnstile input[type="checkbox"]',
        '.g-recaptcha input[type="checkbox"]',
        '.h-captcha input[type="checkbox"]',
    ):
        try:
            loc = page.locator(selector)
            for index in range(min(loc.count(), 4)):
                item = loc.nth(index)
                if _visible(item) and item.is_enabled():
                    item.click(timeout=4000)
                    if log:
                        log("봇 확인 체크박스 자동 클릭 시도 · 통과 여부 대기")
                    _emit(log, site=site, step="봇체크",
                          event="auto_challenge_click", result="attempted",
                          challenge_kind=_challenge_kind(page),
                          auto_attempt=True, manual_popup=False,
                          selector_used=selector)
                    return True
        except Exception:
            continue
    _emit(log, site=site, step="봇체크", event="auto_challenge_click",
          result="no_checkbox_found", challenge_kind=_challenge_kind(page),
          auto_attempt=True, manual_popup=False)
    return False


def _human_checkpoint(page, checkpoint, site, stage, timeout_seconds=240, force_manual=False, cancel_event=None, prompt_after_seconds=20, log=None):
    if not _captcha_visible(page):
        return
    _kind = _challenge_kind(page)
    # A typed code is always the operator's job: stop right away and never
    # fall through to a submit without asking.
    entry = _entry_challenge(page)
    if entry:
        force_manual = True
        prompt_after_seconds = 0
    _url, _title = _page_context(page)
    _emit(log, site=site, step="봇체크", event="challenge_detected",
          result="waiting", url=_url, title=_title, challenge_kind=_kind,
          auto_attempt=False, manual_popup=False, message=stage)
    deadline = time.monotonic() + timeout_seconds
    _started = deadline - timeout_seconds
    prompt_after = max(0, prompt_after_seconds)
    prompted = False
    auto_attempted = False
    while time.monotonic() < deadline:
        if cancel_event is not None and cancel_event.is_set():
            raise RunCancelled("사용자 요청으로 인증 대기 및 게시 작업이 취소되었습니다.")
        if page.is_closed():
            raise RuntimeError("인증 대기 중 브라우저가 종료되었습니다.")
        try:
            # Immediate operator handoff for Linfree; keep normal polling elsewhere.
            page.wait_for_timeout(200 if prompt_after == 0 else 2000)
        except Exception:
            if page.is_closed():
                raise RuntimeError("인증 대기 중 브라우저가 종료되었습니다.")
        if not _captcha_visible(page) if entry else _captcha_satisfied(page):
            _emit(log, site=site, step="봇체크", event="challenge_passed",
                  result="success", challenge_kind=_kind,
                  auto_attempt=auto_attempted, manual_popup=prompted,
                  duration_ms=int((time.monotonic() - _started) * 1000),
                  message=stage)
            return
        if not force_manual and not auto_attempted:
            # Checkbox-style checks often pass with one click; try that
            # before bothering the user with the manual popup.
            auto_attempted = True
            if try_auto_challenge_checkbox(page, log=log, site=site):
                continue
        elapsed = timeout_seconds - max(0, deadline - time.monotonic())
        # Allow the site's automatic verification to finish first. Only ask the
        # user after 20 seconds if a visible challenge is still blocking progress.
        if elapsed >= prompt_after:
            if not force_manual:
                submit = _submit_button(page)
                if submit is not None and submit.is_enabled():
                    # The site may validate an automatic challenge only when the
                    # actual post form is submitted. Let the server be authoritative.
                    return
            if not prompted:
                _emit(log, site=site, step="봇체크", event="manual_popup",
                      result="waiting_user", challenge_kind=_kind,
                      auto_attempt=auto_attempted, manual_popup=True,
                      url=page.url, message=stage)
                confirmed = checkpoint(site, stage, page.url)
                if confirmed and _entry_left_empty(page):
                    # Ask once more rather than submitting a blank code.
                    confirmed = checkpoint(site, stage + " (보안코드 칸이 비어 있음)", page.url)
                    confirmed = confirmed and not _entry_left_empty(page)
                if not confirmed:
                    if cancel_event is not None and cancel_event.is_set():
                        raise RunCancelled("사용자 요청으로 인증 대기 및 게시 작업이 취소되었습니다.")
                    _emit(log, site=site, step="봇체크", event="challenge_skipped",
                          result="skipped", challenge_kind=_kind,
                          manual_popup=True, message=stage)
                    raise ChallengeSkipped(
                        f"{site}: 보안코드/사람 확인이 입력되지 않아 이 사이트를 건너뜁니다. (단계: {stage})")
                prompted = True
                # The operator has explicitly confirmed completing the challenge.
                # Some providers keep their iframe visible after success or expose
                # no readable token to the page. Hand control back to the normal
                # submit path once; the site's server response remains authoritative.
                page.wait_for_timeout(1200)
                if _captcha_satisfied(page):
                    return
                return
    raise ChallengeSkipped(f"{site}: 자동 인증 대기 후에도 인증 완료 상태를 확인하지 못했습니다.")


_SUBJECT_SELECTOR = (
    'input[name="wr_subject"], input#wr_subject, '
    'input[name="subject"], input[name="title"], input#title'
)


def _write_form_visible(page):
    try:
        return _visible(page.locator(_SUBJECT_SELECTOR))
    except Exception:
        return False


def _handle_write_interstitial(page, checkpoint, site, cancel_event=None, log=None):
    """Hand a human-verification page shown before the write form to the operator.

    A code field inside the write form is not an interstitial: it stays
    visible until submit and is handled right before submitting.
    """
    if _write_form_visible(page) or not _captcha_visible(page):
        return False
    _step(log, "보안코드")
    if checkpoint is None:
        raise ChallengeSkipped(f"{site}: 글쓰기 화면의 보안 확인이 감지됐지만 수동 확인 콜백이 없습니다.")
    _human_checkpoint(
        page, checkpoint, site, "글쓰기 화면 보안 검사", timeout_seconds=240,
        force_manual=True, cancel_event=cancel_event, prompt_after_seconds=0, log=log
    )
    deadline = time.monotonic() + 240
    while time.monotonic() < deadline:
        if cancel_event is not None and cancel_event.is_set():
            raise RunCancelled(f"{site}: 글쓰기 화면 보안 확인 중 작업이 취소되었습니다.")
        if page.is_closed():
            raise RuntimeError(f"{site}: 글쓰기 화면 보안 확인 중 브라우저가 종료되었습니다.")
        if _write_form_visible(page) or not _captcha_visible(page):
            try:
                page.wait_for_load_state("domcontentloaded", timeout=5000)
            except Exception:
                pass
            page.wait_for_timeout(500)
            _step(log, "글쓰기 화면")
            return True
        page.wait_for_timeout(500)
    raise ChallengeSkipped(f"{site}: 글쓰기 화면 보안 확인이 240초 안에 완료되지 않았습니다.")


def _submit_button(page):
    # Prefer the submit control belonging to the form that contains the title.
    title = page.locator('input[name="wr_subject"], input#wr_subject, input[name="subject"], input[name="title"]').first
    if title.count():
        try:
            form = title.locator("xpath=ancestor::form[1]")
            for selector in (
                '#btn_submit', 'button[type="submit"]', 'input[type="submit"]',
                'button:has-text("작성완료")', 'button:has-text("등록")',
                'input[type="button"][value*="작성"]', 'input[type="button"][value*="등록"]'
            ):
                loc = form.locator(selector)
                for i in range(min(loc.count(), 8)):
                    item = loc.nth(i)
                    if _visible(item) and item.is_enabled():
                        return item
        except Exception:
            pass
    selectors = [
        '#btn_submit', 'button:has-text("작성완료")', 'button:has-text("등록")',
        'input[type="submit"][value*="작성"]', 'input[type="submit"][value*="등록"]',
        'button[type="submit"]', 'input[type="submit"]',
        'a:has-text("작성완료")', 'a:has-text("등록")'
    ]
    for selector in selectors:
        loc = page.locator(selector)
        for i in range(min(loc.count(), 8)):
            item = loc.nth(i)
            if _visible(item) and item.is_enabled():
                return item
    return None


def _verify_post(page, title, board_url, timeout_seconds=30):
    """Confirm publication from a detail URL or a title-matched board-list link."""
    deadline = time.monotonic() + timeout_seconds
    normalized_title = re.sub(r"\s+", " ", title).strip()

    def matches_title(value):
        value = re.sub(r"\s+", " ", value or "").strip()
        if not normalized_title or not value:
            return False
        return (
            normalized_title in value
            or (len(normalized_title) >= 18 and normalized_title[:18] in value)
            or (len(value) >= 18 and value[:18] in normalized_title)
        )

    while time.monotonic() < deadline:
        if page.is_closed():
            return None
        current = page.url
        try:
            body = re.sub(r"\s+", " ", page.locator("body").inner_text(timeout=1500) or "")
        except Exception:
            body = ""
        # Some Gnuboard themes render the title in a dedicated heading that
        # is not included reliably in body.inner_text during AJAX transitions.
        heading_text = ""
        for selector in ("#bo_v_title", ".bo_v_title", ".view_title", "h1", "h2"):
            try:
                headings = page.locator(selector)
                for index in range(min(headings.count(), 5)):
                    heading_text += " " + (headings.nth(index).inner_text(timeout=300) or "")
            except Exception:
                continue
        query = parse_qs(urlparse(current).query)
        current_parts = urlparse(current)
        board_parts = urlparse(board_url)
        if (
            current_parts.hostname in ("oraksil.cc", "www.oraksil.cc")
            and current_parts != board_parts
            and query.get("wr_id")
            and query.get("bo_table", ["etc"])[0] == "etc"
        ):
            # Gnuboard redirects to the new detail URL after a successful write;
            # an interstitial can hide the visible title during verification.
            return current
        if query.get("wr_id") and (matches_title(body) or matches_title(heading_text)):
            return current
        if re.search(r"/\d+/?$", urlparse(current).path) and (
            matches_title(body) or matches_title(heading_text)
        ):
            return current
        # Gnuboard skins sometimes put the title in a table row while the
        # wr_id link itself has no text (icon-only link or nested title markup).
        # Match the whole row first, then take its board-specific detail URL.
        if urlparse(current).hostname in ("oraksil.cc", "www.oraksil.cc"):
            try:
                rows = page.locator("tr, li, .list-item, .bo_tit, .wr_subject, .subject, .list-row, .item")
                for row_index in range(min(rows.count(), 250)):
                    row = rows.nth(row_index)
                    row_text = row.inner_text(timeout=300) or ""
                    if not matches_title(row_text):
                        continue
                    row_links = row.locator('a[href*="wr_id="]')
                    for link_index in range(min(row_links.count(), 8)):
                        href = row_links.nth(link_index).get_attribute("href") or ""
                        if not href:
                            continue
                        absolute = urljoin(current, href)
                        parsed = urlparse(absolute)
                        params = parse_qs(parsed.query)
                        if (parsed.hostname in ("oraksil.cc", "www.oraksil.cc")
                                and params.get("wr_id")
                                and params.get("bo_table", ["etc"])[0] == "etc"):
                            return absolute
            except Exception:
                pass
        try:
            links = page.locator('a[href*="wr_id="], a[href*="/"]')
            for i in range(min(links.count(), 600)):
                a = links.nth(i)
                try:
                    link_text = a.inner_text(timeout=250) or ""
                    href = a.get_attribute("href") or ""
                    title_attr = a.get_attribute("title") or ""
                    aria_label = a.get_attribute("aria-label") or ""
                    if not href or not any(matches_title(value) for value in (
                        link_text, title_attr, aria_label
                    )):
                        continue
                    absolute = urljoin(current, href)
                    parsed = urlparse(absolute)
                    params = parse_qs(parsed.query)
                    board_params = parse_qs(urlparse(board_url).query)
                    same_board = not params.get("bo_table") or (
                        params.get("bo_table", [""])[0] == board_params.get("bo_table", [""])[0]
                    )
                    if same_board and (params.get("wr_id") or re.search(r"/\d+/?$", parsed.path)):
                        return absolute
                except Exception:
                    continue
        except Exception:
            pass
        page.wait_for_timeout(700)
    return None


def _uploader_dialog_visible(context):
    """Detect the CHEditor photo dialog anywhere in the current browser context."""
    for target_page in list(context.pages):
        try:
            if target_page.is_closed():
                continue
        except Exception:
            continue
        for frame in list(target_page.frames):
            try:
                body = re.sub(r"\s+", " ", frame.locator("body").inner_text(timeout=500) or "")
            except Exception:
                continue
            if "내 PC 사진 넣기" in body or (
                "사진 추가" in body and "최대" in body and "사진" in body
            ):
                return True
    return False


def _uploader_selected_image_count(context):
    """Return the explicit selected-photo count shown by CHEditor, or None."""
    for target_page in list(context.pages):
        try:
            if target_page.is_closed():
                continue
        except Exception:
            continue
        for frame in list(target_page.frames):
            try:
                body = re.sub(r"\s+", " ", frame.locator("body").inner_text(timeout=500) or "")
            except Exception:
                continue
            if "내 PC 사진 넣기" not in body and not ("사진 추가" in body and "최대" in body):
                continue
            match = re.search(r"(\d+)\s*장\s*/\s*최대\s*\d+\s*장", body)
            if match:
                return int(match.group(1))
    return None


def _select_file_in_open_uploader(page, image):
    """Use the uploader's own 사진 추가 control when its dialog is open but empty."""
    for target_page in list(page.context.pages):
        try:
            if target_page.is_closed():
                continue
        except Exception:
            continue
        for frame in list(target_page.frames):
            for selector in ("button", "a", '[role="button"]', "[onclick]"):
                try:
                    controls = frame.locator(selector)
                    for index in range(min(controls.count(), 120)):
                        item = controls.nth(index)
                        if not _visible(item) or not item.is_enabled():
                            continue
                        label = re.sub(r"\s+", "", " ".join(filter(None, (
                            item.inner_text(timeout=200), item.get_attribute("aria-label"),
                            item.get_attribute("title"), item.get_attribute("alt")
                        ))))
                        if not label.startswith("사진추가"):
                            continue
                        with target_page.expect_file_chooser(timeout=4000) as chooser_info:
                            item.click(timeout=4000)
                        chooser_info.value.set_files(str(image), timeout=15000)
                        target_page.wait_for_timeout(500)
                        return True
                except Exception:
                    continue
    return False


def _find_image_confirm(context):
    """Find a visible CHEditor confirmation control inside its owning iframe."""

    for target_page in list(context.pages):
        try:
            if target_page.is_closed():
                continue
        except Exception:
            continue
        # Inspect each frame independently; never scroll the page to locate it.
        for frame in list(target_page.frames):
            try:
                body_text = re.sub(r"\\s+", " ", frame.locator("body").inner_text(timeout=500) or "")
            except Exception:
                continue
            if "내 PC 사진 넣기" not in body_text and not ("사진 추가" in body_text and "최대" in body_text):
                continue
            for selector in ('button', 'input[type="button"]', 'input[type="submit"]', '[role="button"]', 'a', '[onclick]'):
                try:
                    controls = frame.locator(selector)
                    for index in range(min(controls.count(), 250)):
                        item = controls.nth(index)
                        if not _visible(item) or not item.is_enabled():
                            continue
                        label = " ".join(filter(None, [item.inner_text(timeout=200), item.get_attribute("value"), item.get_attribute("aria-label"), item.get_attribute("title"), item.get_attribute("alt")]))
                        if re.sub(r"\\s+", "", label).casefold() == "확인":
                            return target_page, item
                except Exception:
                    continue
            try:
                images = frame.locator("img.button")
                candidates = []
                for index in range(min(images.count(), 80)):
                    item = images.nth(index)
                    if not _visible(item):
                        continue
                    info = item.evaluate("""el => {
                      const r=el.getBoundingClientRect();
                      const nodes=[...document.querySelectorAll('body *')].filter(n=>{
                        const t=(n.innerText||'').replace(/\\s+/g,' ');
                        const b=n.getBoundingClientRect();
                        return t.includes('내 PC 사진 넣기') && b.width>500 && b.height>250 &&
                               b.width<innerWidth && b.height<innerHeight;
                      });
                      const dialog=nodes.sort((a,b)=>a.getBoundingClientRect().width*a.getBoundingClientRect().height-
                        b.getBoundingClientRect().width*b.getBoundingClientRect().height)[0];
                      if(!dialog||!dialog.contains(el)) return null;
                      const d=dialog.getBoundingClientRect();
                      let p=el, clickable=false;
                      for(let i=0;p&&i<4;i++,p=p.parentElement){
                        if(p.matches('a,button,[onclick],[role="button"]')||
                           p.classList.contains('button')||
                           getComputedStyle(p).cursor==='pointer'){
                          clickable=true;break;
                        }
                      }
                      return {left:r.left,top:r.top,bottom:r.bottom,dialogTop:d.top,dialogBottom:d.bottom,clickable};
                    }""")
                    if not info or not info.get("clickable"):
                        continue
                    if info["bottom"] < info["dialogBottom"]-65 or info["top"] < info["dialogTop"]+180:
                        continue
                    candidates.append((info["left"],item))
                if candidates:
                    candidates.sort(key=lambda x:x[0])
                    return target_page,candidates[0][1]
            except Exception:
                continue
    return None,None

def _freeworld_upload_with_retry(upload_once, wait, confirmed, log=None):
    """Upload once, wait 10 seconds, and retry the same input at most once."""
    for attempt in (1, 2):
        try:
            upload_once()
        except Exception as exc:
            if log:
                log(f"프리월드: 사진 업로드 {attempt}차 시도 중 오류 ({str(exc)[:120]})")
        wait(10000)
        if confirmed():
            if log:
                log(f"프리월드: 사진 업로드 {attempt}차 시도 후 반영 확인")
            return True
        if attempt == 1 and log:
            log("프리월드: 첫 업로드 후 10초 경과 · 사진 미반영 확인, 동일 입력란으로 1회 재시도")
    if log:
        log("프리월드: 재시도 후에도 사진 반영 확인 실패 · 추가 업로드 중단")
    return False


def _attach_image(page, image_path, site, log=None):
    def report(reason):
        message = f"{site}: 이미지 업로드 안함 | {reason}"
        if log:
            log(message)
        return False

    image = Path(image_path) if image_path else None
    if not image or not image.is_file():
        return report(f"홍보 이미지 파일을 찾지 못함 ({image_path or '선택 안 됨'})")
    if image.suffix.lower() not in (".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp"):
        return report(f"지원하지 않는 이미지 형식 ({image.suffix})")
    expected = image.name.casefold()
    context = page.context
    original_pages = list(context.pages)

    def live_pages():
        return [p for p in context.pages if not p.is_closed()]

    def selected(target_page):
        for frame in target_page.frames:
            try:
                inputs = frame.locator('input[type="file"]')
                for index in range(inputs.count()):
                    names = inputs.nth(index).evaluate(
                        "(el) => Array.from(el.files || []).map(f => f.name.toLowerCase())"
                    )
                    if expected in names:
                        return True
            except Exception:
                continue
        return False

    def editor_preview():
        selectors = (
            '#wr_content img', '.se2_inputarea img', '.cke_editable img',
            '.note-editable img', '[contenteditable="true"] img',
            '.file_list li', '.attached_file a', '.upload_file a'
        )
        for frame in page.frames:
            for selector in selectors:
                try:
                    loc = frame.locator(selector)
                    for index in range(min(loc.count(), 30)):
                        item = loc.nth(index)
                        if item.is_visible():
                            if selector.endswith("img"):
                                src = (item.get_attribute("src") or "").strip()
                                if src and not src.startswith("data:image/gif"):
                                    return True
                            elif (item.inner_text(timeout=500) or "").strip():
                                return True
                except Exception:
                    continue
        try:
            text = (page.locator("body").inner_text(timeout=1200) or "").casefold()
            if expected in text:
                return True
        except Exception:
            pass
        return False

    def file_belongs_to_post_form(target_page):
        for frame in target_page.frames:
            try:
                inputs = frame.locator('input[type="file"]')
                for index in range(inputs.count()):
                    item = inputs.nth(index)
                    names = item.evaluate(
                        "(el) => Array.from(el.files || []).map(f => f.name.toLowerCase())"
                    )
                    if expected not in names:
                        continue
                    try:
                        belongs = item.evaluate("""el => {
                            const form = el.form;
                            const title = document.querySelector(
                              'input[name="wr_subject"], input#wr_subject, input[name="subject"], input[name="title"]'
                            );
                            return !!form && (!!(title && form.contains(title)) ||
                                /write_update\.php/i.test(form.action || ''));
                        }""")
                    except Exception:
                        belongs = False
                    if belongs:
                        return True
            except Exception:
                continue
        return False

    upload_dialog_processed = False

    def find_freeworld_form_file_input():
        """Find one Rhymix post-form image input; never cycle through multiple inputs."""
        if site != "프리월드":
            return None
        title_field = page.locator('input[name="title"], input#title, input[name="wr_subject"]').first
        if not title_field.count():
            return None
        try:
            form = title_field.locator("xpath=ancestor::form[1]")
            if not form.count():
                return None
            inputs = form.locator('input[type="file"]')
            for index in range(min(inputs.count(), 12)):
                item = inputs.nth(index)
                accept = (item.get_attribute("accept") or "").casefold()
                if accept and not any(token in accept for token in (
                    "image", ".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp", "*/*"
                )):
                    continue
                return item
        except Exception as exc:
            if log:
                log(f"{site}: 게시글 폼 이미지 입력란 탐색 실패 ({str(exc)[:100]})")
        return None

    def attach_oraksil_form_file():
        """Attach through Oraksil's explicit file 0 control in the post form."""
        if site != "오락실":
            return None
        for frame in page.frames:
            try:
                inputs = frame.locator('input[type="file"]#fwriteFile0')
                for index in range(min(inputs.count(), 8)):
                    item = inputs.nth(index)
                    item.set_input_files(str(image), timeout=15000)
                    names = item.evaluate(
                        "(el) => Array.from(el.files || []).map(f => f.name.toLowerCase())"
                    )
                    if expected not in names:
                        continue
                    if not file_belongs_to_post_form(page):
                        if log:
                            log(f"{site}: #fwriteFile0에 파일은 선택됐지만 게시글 폼 소속을 확인하지 못함")
                        return False
                    if log:
                        log(f"{site}: label[for=fwriteFile0]에 연결된 파일 0 입력란에 이미지 선택 확인")
                    return True
            except Exception as exc:
                if log:
                    log(f"{site}: 파일 0 입력란 직접 첨부 실패 ({str(exc)[:120]})")
        for frame in page.frames:
            try:
                label = frame.locator('label[for="fwriteFile0"]').first
                if not label.count() or not _visible(label):
                    continue
                with page.expect_file_chooser(timeout=2500) as chooser_info:
                    label.click(timeout=5000)
                chooser_info.value.set_files(str(image), timeout=15000)
                if file_belongs_to_post_form(page):
                    if log:
                        log(f"{site}: 파일 0 라벨을 통해 게시글 이미지 첨부 확인")
                    return True
            except Exception:
                continue
        return None

    def confirm_uploader_once():
        """Click 확인 only after CHEditor explicitly reports at least one selected photo."""
        nonlocal upload_dialog_processed
        selected_count = _uploader_selected_image_count(context)
        # CHEditor sometimes clears input.files after rendering the thumbnail.
        # In that case the visible count is authoritative; otherwise accept a
        # still-selected file input as proof that the user image was chosen.
        has_selected_file = any(selected(candidate) for candidate in live_pages())
        if (selected_count is None or selected_count < 1) and not has_selected_file:
            return None
        confirm_page = None
        confirm = None
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            confirm_page, confirm = _find_image_confirm(context)
            if confirm is not None:
                break
            try:
                page.wait_for_timeout(250)
            except Exception:
                break
        if confirm is None:
            # Detect the uploader even when it clears input.files immediately
            # after rendering the thumbnails. This is a terminal state: never
            # click 사진 추가 again and accidentally append duplicate images.
            for candidate_page in live_pages():
                try:
                    body = (candidate_page.locator("body").inner_text(timeout=500) or "")
                    if "내 PC 사진 넣기" in body or ("사진 추가" in body and "최대 12장" in body):
                        upload_dialog_processed = True
                        if log:
                            log(f"{site}: 사진 선택 창 확인됨 · 하단 확인 버튼 탐색 실패")
                        return False
                except Exception:
                    continue
            return None
        upload_dialog_processed = True
        try:
            confirm.click(timeout=7000)
        except Exception as exc:
            if log:
                log(f"{site}: 사진 업로더 확인 버튼 클릭 실패: {str(exc)[:140]}")
            return False
        if site == "프리월드":
            # Rhymix may acknowledge the upload late. Always leave a full
            # 15-second settling window after pressing 확인 before checking
            # the editor, and never start a second upload during that window.
            try:
                confirm_page.wait_for_timeout(15000)
            except Exception:
                page.wait_for_timeout(15000)
            if editor_preview():
                return True
            try:
                text = (page.locator("body").inner_text(timeout=1000) or "").casefold()
                if any(x in text for x in ("업로드 완료", "첨부 완료", "삽입 완료")):
                    return True
            except Exception:
                pass
            if log:
                log(f"{site}: 사진 업로드 후 15초 대기했으나 에디터 반영 확인 실패 · 재업로드 중단")
            return False

        try:
            confirm_page.wait_for_timeout(900)
        except Exception:
            try:
                page.wait_for_timeout(900)
            except Exception:
                pass
        verify_deadline = time.monotonic() + 5
        while time.monotonic() < verify_deadline:
            if editor_preview():
                return True
            try:
                text = (page.locator("body").inner_text(timeout=700) or "").casefold()
                if any(x in text for x in ("업로드 완료", "첨부 완료", "삽입 완료")):
                    return True
            except Exception:
                pass
            try:
                page.wait_for_timeout(250)
            except Exception:
                break
        if log:
            log(f"{site}: 확인 버튼 클릭 후 에디터 이미지 반영을 확인하지 못함")
        return False

    def upload_inputs(target_page, *, popup=False):
        nonlocal upload_dialog_processed
        for frame in target_page.frames:
            try:
                inputs = frame.locator('input[type="file"]')
                for index in range(inputs.count()):
                    item = inputs.nth(index)
                    try:
                        accept = (item.get_attribute("accept") or "").casefold()
                        allowed = not accept or any(token in accept for token in (
                            "image", "*/*", ".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp"
                        ))
                        if not allowed:
                            continue
                        item.set_input_files(str(image), timeout=15000)
                        target_page.wait_for_timeout(500)
                        if not popup and selected(target_page) and file_belongs_to_post_form(target_page):
                            # A file input owned by the actual post form is submitted with the post.
                            return True

                        # Do not require input.files to remain populated: CHEditor
                        # clears it after rendering the selected thumbnail(s).
                        confirm_result = confirm_uploader_once()
                        if confirm_result is True:
                            return True
                        if confirm_result is False:
                            return False
                        if selected(target_page):
                            upload_dialog_processed = True
                            if log:
                                log(f"{site}: 사진 파일은 선택됐지만 업로더 확인 버튼이 나타나지 않음")
                            return False
                        continue
                    except Exception:
                        continue
            except Exception:
                continue
        return False

    # Oraksil/Gnuboard exposes its attachment through label[for=fwriteFile0].
    # Bind the exact file input to the post form before generic editor controls.
    oraksil_attachment = attach_oraksil_form_file()
    if oraksil_attachment is True:
        return True
    if oraksil_attachment is False:
        return report("오락실 파일 0 입력란에 파일 선택은 됐지만 게시글 첨부 소속을 확인하지 못함")

    # FreeWorld/Rhymix: use exactly one post-form input. If the image is still
    # absent after 10 seconds, retry that same input once; never probe another
    # file input or fall through to CHEditor after an upload has started.
    freeworld_input = find_freeworld_form_file_input()
    if freeworld_input is not None:
        def upload_same_freeworld_input():
            freeworld_input.set_input_files(str(image), timeout=15000)

        def freeworld_image_visible():
            if editor_preview():
                return True
            try:
                body = (page.locator("body").inner_text(timeout=1000) or "").casefold()
                if expected in body:
                    return True
            except Exception:
                pass
            return False

        attached = _freeworld_upload_with_retry(
            upload_same_freeworld_input,
            page.wait_for_timeout,
            freeworld_image_visible,
            log=log,
        )
        if attached:
            return True
        return report("프리월드 사진 업로드 2회 시도 후에도 반영 확인 실패")

    # Click the editor's own photo/file toolbar control only when no direct
    # post-form attachment input exists. Do not navigate to unrelated pages.
    selectors = [
        # CHEditor5 controls are often divs with semantic name/title attributes,
        # not buttons. Prefer those stable semantics over version-specific CSS.
        '[name="Image"]', '[name*="Image"]', '[title*="내 PC 사진"]',
        '[title*="사진 넣기"]', '[aria-label*="사진"]',
        '[data-command*="image" i]', '[data-action*="image" i]',
        '[class*="cheditor"] [name="Image"]',
        '[class*="cheditor"] [title*="사진"]',
        '[title*="사진"]', '[aria-label*="첨부"]',
        'button[title="사진"]', 'a[title="사진"]', '[role="button"][title="사진"]',
        'button[aria-label="사진"]', 'a[aria-label="사진"]',
        'button[title*="사진"]', 'a[title*="사진"]',
        'button[title*="첨부"]', 'a[title*="첨부"]',
        'button:has-text("사진")', 'a:has-text("사진")',
        'span:has-text("사진")', 'div[role="button"]:has-text("사진")',
        'img[alt*="사진"]', 'img[title*="사진"]',
        '[role="button"]:has-text("사진")',
        'button:has-text("첨부파일")', 'a:has-text("첨부파일")',
        '[role="button"]:has-text("첨부파일")',
        'button:has-text("파일첨부")', 'a:has-text("파일첨부")',
        'button:has-text("이미지")', 'a:has-text("이미지")',
        'input[type="button"][value*="사진"]', 'input[type="button"][value*="첨부"]',
        'label:has-text("사진")', 'label:has-text("첨부파일")'
    ]
    seen = set()
    for frame in list(page.frames):
        for selector in selectors:
            # A previous selector may have opened the uploader. Handle it before
            # any further toolbar interaction can trigger page auto-scrolling.
            if _uploader_dialog_visible(context):
                # The dialog initially opens empty. Do not press 확인 until a
                # selected-photo count is visible; choose the file first.
                if (_uploader_selected_image_count(context) or 0) > 0:
                    upload_dialog_processed = True
                    confirmed = confirm_uploader_once()
                    if confirmed is True:
                        return True
                    return report("사진 선택 후 업로더 확인/에디터 반영에 실패함")
                if _select_file_in_open_uploader(page, image):
                    confirmed = confirm_uploader_once()
                    if confirmed is True:
                        return True
                    return report("사진 파일 선택 후 업로더 확인/에디터 반영에 실패함")
                if upload_inputs(page, popup=False):
                    return True
                return report("사진 업로더는 열렸지만 사진 추가 파일 선택 컨트롤을 찾지 못함")
            try:
                loc = frame.locator(selector)
                for index in range(min(loc.count(), 12)):
                    item = loc.nth(index)
                    if not _visible(item):
                        continue
                    label = " ".join(filter(None, (
                        item.inner_text(), item.get_attribute("name"),
                        item.get_attribute("title"), item.get_attribute("aria-label"),
                        item.get_attribute("value"), item.get_attribute("data-command"),
                        item.get_attribute("data-action"), item.get_attribute("class")
                    ))).strip().casefold()
                    if label and not any(word in label for word in (
                        "사진", "이미지", "image", "picture", "photo",
                        "첨부파일", "파일첨부", "첨부"
                    )):
                        continue
                    try:
                        # Before touching another toolbar candidate, check for an already-open
                        # uploader confirmation control in every iframe.
                        exact_page, exact_button = _find_image_confirm(context)
                        if exact_button is not None:
                            confirmed = confirm_uploader_once()
                            if confirmed is True:
                                return True
                            if confirmed is False:
                                return report("사진 선택 후 확인 버튼 클릭 또는 에디터 반영에 실패함")
                            # The confirmation image exists but no selected file
                            # can be proven; stop rather than clicking/scrolling
                            # unrelated editor controls.
                            return report("확인 버튼은 찾았지만 선택된 사진을 확인하지 못함")
                        key = (frame.url, selector, index)
                        if key in seen:
                            continue
                        seen.add(key)
                        with page.expect_file_chooser(timeout=2500) as chooser_info:
                            item.click(timeout=3500)
                        chooser_info.value.set_files(str(image), timeout=15000)
                        page.wait_for_timeout(500)
                        if file_belongs_to_post_form(page):
                            return True
                        # set_files already selected the file. Calling upload_inputs
                        # here would set the same file a second time and duplicate it.
                        confirm_result = confirm_uploader_once()
                        if confirm_result is True:
                            return True
                        if confirm_result is False:
                            return report("사진 선택 후 확인 버튼 처리 또는 에디터 반영에 실패함")
                        if editor_preview():
                            return True
                        return report("사진 선택 후 업로더의 확인 버튼을 찾지 못함")
                    except Exception:
                        # A toolbar may open a same-origin upload popup or an
                        # in-page dialog with a file input instead of a native chooser.
                        page.wait_for_timeout(700)
                        new_pages = [p for p in live_pages() if p not in original_pages]
                        for uploader in new_pages:
                            try:
                                uploader.wait_for_load_state("domcontentloaded", timeout=2500)
                            except Exception:
                                pass
                            if upload_inputs(uploader, popup=True):
                                return True
                            if upload_dialog_processed:
                                return report("사진 선택 후 확인 처리까지 진행했으나 에디터 첨부를 확인하지 못함")
                        # If the CHEditor dialog is already open, never continue
                        # probing toolbar selectors: each failed click can auto-scroll
                        # the editor and leave the visible confirmation dialog untouched.
                        if _uploader_dialog_visible(context):
                            if (_uploader_selected_image_count(context) or 0) > 0:
                                upload_dialog_processed = True
                                confirmed = confirm_uploader_once()
                                if confirmed is True:
                                    return True
                                return report("사진 선택 후 업로더 확인/에디터 반영에 실패함")
                            if _select_file_in_open_uploader(page, image):
                                confirmed = confirm_uploader_once()
                                if confirmed is True:
                                    return True
                                return report("사진 파일 선택 후 업로더 확인/에디터 반영에 실패함")
                            if upload_inputs(page, popup=False):
                                return True
                            return report("사진 업로더는 열렸지만 사진 추가 파일 선택 컨트롤을 찾지 못함")
                        if upload_inputs(page, popup=False):
                            return True
                        if upload_dialog_processed:
                            return report("사진 선택 후 확인 처리까지 진행했으나 에디터 첨부를 확인하지 못함")
                        if editor_preview():
                            return True
            except Exception:
                continue

    # Last resort: use a file input only if it belongs to the actual post form.
    if upload_inputs(page, popup=False):
        return True
    if upload_dialog_processed:
        return report("사진 선택 후 확인 처리까지 진행했으나 에디터 첨부를 확인하지 못함")
    if editor_preview():
        return True
    return report("사진/첨부 컨트롤을 찾지 못했거나 파일 첨부 확인 실패")


def _uami7_chat_scope(page):
    """Locate the UAMI7 chat iframe scope, or return None.

    The whole chat lives in a left-sidebar iframe (accessible name
    '우아미넷 채팅'). Candidates are tried in order and accepted only when
    the chat input is actually present inside, so an unrelated iframe is
    never used.
    """
    placeholder = "채팅 입력 (최대 100자)"

    def has_input(scope):
        try:
            return scope.get_by_placeholder(placeholder).count() > 0
        except Exception:
            return False

    frame_selectors = (
        'iframe[title="우아미넷 채팅"]',
        'iframe[title*="채팅"]',
        'iframe[src*="chat"]',
        'iframe[name*="chat"]',
        'iframe[id*="chat"]',
        'iframe[class*="chat"]',
    )
    for selector in frame_selectors:
        try:
            scope = page.frame_locator(selector).first
            if has_input(scope):
                return scope
        except Exception:
            continue
    try:
        iframe_count = page.locator("iframe").count()
    except Exception:
        iframe_count = 0
    for index in range(min(iframe_count, 12)):
        try:
            scope = page.frame_locator("iframe").nth(index)
            if has_input(scope):
                return scope
        except Exception:
            continue
    for frame in getattr(page, "frames", []) or []:
        if has_input(frame):
            return frame
    if has_input(page):
        return page
    return None


def _uami7_chat_controls(scope):
    """Return (input, send_button) locators using resilient candidates."""
    input_candidates = (
        lambda: scope.get_by_placeholder("채팅 입력 (최대 100자)"),
        lambda: scope.get_by_label("채팅 내용"),
        lambda: scope.get_by_role("textbox", name="채팅 내용"),
        lambda: scope.locator('input[placeholder="채팅 입력 (최대 100자)"]'),
        lambda: scope.locator('textarea[placeholder="채팅 입력 (최대 100자)"]'),
        lambda: scope.locator('input[placeholder*="채팅 입력"]'),
    )
    send_candidates = (
        lambda: scope.get_by_role("button", name="전송", exact=True),
        lambda: scope.locator('button:text-is("전송")'),
        lambda: scope.locator('input[type="submit"][value="전송"]'),
        lambda: scope.locator('input[type="button"][value="전송"]'),
    )

    def first_present(candidates):
        for make in candidates:
            try:
                loc = make()
                if loc.count() > 0:
                    return loc.first
            except Exception:
                continue
        return None

    return first_present(input_candidates), first_present(send_candidates)


def _uami7_send_chat_greetings(page, log, messages=UAMI7_CHAT_MESSAGES,
                               cancel_event=None, timeout_seconds=45):
    """Send the three daily greeting lines UAMI7 requires before posting.

    Messages are really sent even in dry-run mode: the chat condition is
    part of what a dry run is meant to verify, and greetings are harmless.
    Each line is verified in the chat history before continuing.
    """
    _chat_started = time.monotonic()
    scope = _uami7_chat_scope(page)
    _emit(log, site="UAMI7", step="채팅", event="chat_scope_lookup",
          result="found" if scope is not None else "not_found",
          selectors_tried=[
              'iframe[title="우아미넷 채팅"]', 'iframe[title*="채팅"]',
              'iframe[src*="chat"]', 'iframe[name*="chat"]',
              'iframe[id*="chat"]', 'iframe[class*="chat"]', "iframe (순회)",
          ],
          url=_page_context(page)[0], title=_page_context(page)[1])
    if scope is None:
        raise RuntimeError("UAMI7: 채팅창(iframe)을 찾지 못했습니다. 페이지 구조 확인이 필요합니다.")
    chat_input, send_button = _uami7_chat_controls(scope)
    if chat_input is None or send_button is None:
        raise RuntimeError("UAMI7: 채팅 입력란 또는 전송 버튼을 찾지 못했습니다.")

    # Controls start disabled until the chat connection is ready.
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        if cancel_event is not None and cancel_event.is_set():
            raise RunCancelled("UAMI7: 채팅 전송 전 사용자 요청으로 작업이 취소되었습니다.")
        try:
            if chat_input.is_enabled() and send_button.is_enabled():
                break
        except Exception:
            pass
        page.wait_for_timeout(500)
    else:
        raise TimeoutError("UAMI7: 채팅 입력란이 활성화되지 않았습니다.")

    for message in messages:
        if cancel_event is not None and cancel_event.is_set():
            raise RunCancelled("UAMI7: 채팅 전송 중 사용자 요청으로 작업이 취소되었습니다.")
        chat_input.fill(message, timeout=6000)
        send_button.click(timeout=6000)
        # Verify the line landed in the chat history region.
        verified = False
        verify_deadline = time.monotonic() + 8
        while time.monotonic() < verify_deadline:
            try:
                history = scope.locator("body").inner_text(timeout=1500) or ""
            except Exception:
                history = ""
            if message in history:
                verified = True
                break
            page.wait_for_timeout(400)
        if not verified:
            raise RuntimeError(f"UAMI7: 채팅 메시지 전송을 확인하지 못했습니다: {message}")
        if log:
            log(f"UAMI7: 채팅 인사 전송 확인 · {message}")
        _emit(log, site="UAMI7", step="채팅", event="chat_message_sent",
              result="verified", message=message)
        page.wait_for_timeout(600)
    if log:
        log(f"UAMI7: 채팅 {len(messages)}줄 완료 · 글쓰기 진행")
    _emit(log, site="UAMI7", step="채팅", event="chat_completed",
          result="success",
          duration_ms=int((time.monotonic() - _chat_started) * 1000))
    return True


def _select_uami7_category(page, log=None):
    """Select the '기타' category on the UAMI7 write form."""
    candidates = (
        ("get_by_label(분류)", lambda: page.get_by_label("분류")),
        ('select[name="ca_name"]', lambda: page.locator('select[name="ca_name"]')),
        ('select:has(option:text-is("선택하세요"))',
         lambda: page.locator('select:has(option:text-is("선택하세요"))')),
        ("get_by_role(combobox, 분류)",
         lambda: page.get_by_role("combobox", name="분류")),
        ("select", lambda: page.locator("select")),
    )
    tried = []
    for label, make in candidates:
        tried.append(label)
        try:
            loc = make()
            for index in range(min(loc.count(), 6)):
                item = loc.nth(index)
                if not _visible(item):
                    continue
                try:
                    item.select_option(label=UAMI7_CATEGORY, timeout=5000)
                except Exception:
                    continue
                try:
                    selected = item.evaluate(
                        "el => el.options && el.selectedIndex >= 0"
                        " ? (el.options[el.selectedIndex].textContent || '').trim() : ''"
                    )
                except Exception:
                    selected = ""
                if selected == UAMI7_CATEGORY:
                    if log:
                        log(f"UAMI7: 분류 '{UAMI7_CATEGORY}' 선택 확인")
                    _emit(log, site="UAMI7", step="글쓰기",
                          event="category_selected", result="success",
                          selectors_tried=tried, selector_used=label)
                    return True
        except Exception:
            continue
    _emit(log, site="UAMI7", step="글쓰기", event="category_selected",
          result="not_found", selectors_tried=tried, selector_used=None)
    raise RuntimeError("UAMI7: 분류 선택란에서 '기타'를 선택하지 못했습니다.")


def _linfree_current_points(page):
    """Read the logged-in member's MP(Member Point) balance from the page."""
    try:
        body = page.locator("body").inner_text(timeout=2500) or ""
    except Exception:
        return None
    normalized = re.sub(r"\s+", " ", body)
    # Prefer the explicit member-point label. A generic "포인트" match is
    # accepted only when it is visibly part of the signed-in account header;
    # attendance-board labels and unrelated page content must never be mistaken
    # for the member's spendable balance.
    patterns = (
        r"MP\s*\(\s*Member\s*Point\s*\)\s*[:：]?\s*([0-9][0-9,]*)",
        r"Member\s*Point\s*[:：]?\s*([0-9][0-9,]*)",
        r"(?:로그아웃|정보수정|마이페이지).{0,160}?포인트\s*[:：]?\s*([0-9][0-9,]*)",
        r"포인트\s*[:：]?\s*([0-9][0-9,]*)(?=.{0,100}(?:로그아웃|정보수정|마이페이지))",
        r"회원\s*포인트\s*[:：]?\s*([0-9][0-9,]*)\s*P?",
    )

    for pattern in patterns:
        match = re.search(pattern, normalized, re.I)
        if match:
            try:
                return int(match.group(1).replace(",", ""))
            except ValueError:
                return None
    return None

def _linfree_attendance_submit_control(page):
    """Find the real attendance submit control, including Gnuboard theme variants."""
    selectors = (
        'button#btn_submit[type="submit"]', '#btn_submit',
        'form#fwrite button[type="submit"]',
        'form[action*="write_update.php"] button[type="submit"]',
        'form[action*="write_update.php"] input[type="submit"]',
        'button[type="submit"]', 'input[type="submit"]',
        'button:has-text("출석")', 'input[type="button"][value*="출석"]',
    )
    frames = list(getattr(page, "frames", []) or [page])
    for frame in frames:
        for selector in selectors:
            try:
                controls = frame.locator(selector)
                for index in range(min(controls.count(), 10)):
                    control = controls.nth(index)
                    if _visible(control) and control.is_enabled():
                        label = " ".join(filter(None, (
                            control.inner_text(timeout=300) if hasattr(control, "inner_text") else "",
                            control.get_attribute("value") or "",
                            control.get_attribute("aria-label") or "",
                            control.get_attribute("title") or "",
                        ))).strip()
                        return control, selector, label
            except Exception:
                continue
    return None, "", ""


def _linfree_attendance_page_diagnostics(page):
    """Return non-sensitive facts explaining why the attendance control was unavailable."""
    try:
        body = page.locator("body").inner_text(timeout=1200) or ""
    except Exception:
        body = ""
    lowered = body.casefold()
    try:
        logout_link = page.locator('a[href*="logout"], a:has-text("로그아웃")').count() > 0
    except Exception:
        logout_link = "로그아웃" in body
    return {
        "url": getattr(page, "url", ""),
        "login_visible": logout_link or "로그아웃" in body,
        "login_prompt_visible": any(word in body for word in ("로그인", "회원 로그인", "아이디 필수")),
        "attendance_text_visible": "출석" in body,
        "already_attended_visible": bool(re.search(
            r"이미\s*출석|오늘(?:은|의)?\s*출석\S*\s*(?:완료|하셨)", body)),
        "access_challenge_visible": any(word in lowered for word in (
            "verify you are human", "checking your browser", "just a moment", "cloudflare"
        )),
    }


def _linfree_attendance(page, username, log, wait_seconds=60, cancel_event=None, settle_buffer_seconds=15, state_path=None,
                        require_posting_threshold=True, wait_after_attendance=True):
    """Click today's attendance button and re-read the homepage balance.

    With ``require_posting_threshold`` the balance must reach the posting
    threshold or LinfreeInsufficientPoints is raised (attendance itself has
    still been performed). Without it this is the attendance-only routine
    and the return value reports whether posting would be possible.
    The exact balance is never logged.
    """
    if not username or not username.strip():
        raise RuntimeError("린프리: 출석에 필요한 계정 아이디가 저장되어 있지 않습니다.")
    if cancel_event is not None and cancel_event.is_set():
        raise RunCancelled("린프리: 출석 실행 전 사용자 요청으로 작업이 취소되었습니다.")

    page.goto(LINFREE_ATTENDANCE_URL, wait_until="domcontentloaded", timeout=30000)
    page.wait_for_timeout(1200)
    diagnostics = _linfree_attendance_page_diagnostics(page)
    if not diagnostics["login_visible"]:
        raise RuntimeError(
            "린프리: 출석 페이지에서 로그인 상태를 확인하지 못했습니다. "
            f"페이지={diagnostics['url']} · 로그인 화면={diagnostics['login_prompt_visible']} · "
            f"보안 확인 화면={diagnostics['access_challenge_visible']}"
        )

    button, button_selector, button_label = _linfree_attendance_submit_control(page)
    if button is None and diagnostics["already_attended_visible"]:
        log("린프리: 오늘 출석이 이미 완료된 화면 확인 · 포인트 확인으로 진행")
    elif button is None:
        raise RuntimeError(
            "린프리: 출석 버튼을 찾지 못했습니다. "
            f"페이지={diagnostics['url']} · 출석 문구={diagnostics['attendance_text_visible']}"
        )

    if button is not None:
        log(f"린프리: 출석 버튼 클릭 · selector={button_selector} · label={button_label or '(텍스트 없음)'}")
        clicked = False
        try:
            with page.expect_response(
                lambda response: "write_update.php" in response.url and response.request.method == "POST",
                timeout=25000
            ) as response_info:
                button.click(timeout=8000)
                clicked = True
            response = response_info.value
            if response.status >= 400:
                raise RuntimeError(f"린프리 출석 요청 HTTP 오류: {response.status}")
            log(f"린프리: 출석 submit 응답 수신 (HTTP {response.status})")
        except Exception as exc:
            if "HTTP 오류" in str(exc):
                raise
            if not clicked:
                raise RuntimeError(
                    f"린프리: 출석 버튼 클릭 실패 · selector={button_selector} · 원인={str(exc)[:180]}"
                ) from exc
            log("린프리: 버튼 클릭은 실행됨 · 메인 페이지 포인트로 결과 확인")

    if cancel_event is not None and cancel_event.is_set():
        raise RunCancelled("린프리: 출석 요청 후 사용자 요청으로 작업이 취소되었습니다.")
    page.goto("https://linfree.net/", wait_until="domcontentloaded", timeout=30000)
    page.wait_for_timeout(700)
    points = _linfree_current_points(page)
    _linfree_record_attendance(state_path, username, log)
    if not linfree_can_post(points):
        if require_posting_threshold:
            raise LinfreeInsufficientPoints(
                f"린프리 출석 완료 · 포인트가 글쓰기 기준 {LINFREE_POST_THRESHOLD}P에 미달해 "
                "게시글 작성을 중단합니다."
            )
        log(f"린프리: 출석 완료 · 포인트 기준 {LINFREE_POST_THRESHOLD}P 미달 · 출석만 하고 종료")
        return False
    log(f"린프리: 출석 성공 · 포인트 기준 {LINFREE_POST_THRESHOLD}P 이상 확인")
    if not wait_after_attendance:
        return True

    total_wait = max(60, min(90, int(wait_seconds) + int(settle_buffer_seconds)))
    _linfree_wait(page, total_wait, cancel_event)
    log(f"린프리: 기준 충족 확인 후 {total_wait}초 대기 완료 · 게시글 작성 진행")
    return True

def _linfree_account_key(username):
    return hashlib.sha256((username or "").strip().encode("utf-8")).hexdigest()[:16]


def _linfree_attended_at(state_path, username, now=None):
    """Return today's (KST) recorded attendance time for this account, or None."""
    if not state_path:
        return None
    try:
        data = json.loads(Path(state_path).read_text(encoding="utf-8"))
        if data.get("account") != _linfree_account_key(username):
            return None
        attended = datetime.fromisoformat(data["attended_at"]).astimezone(KST)
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return None
    current = (now or datetime.now(timezone.utc)).astimezone(KST)
    return attended if attended.date() == current.date() and attended <= current else None


def _linfree_record_attendance(state_path, username, log):
    if not state_path:
        return
    try:
        target = Path(state_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        temporary = target.with_suffix(".tmp")
        temporary.write_text(json.dumps({
            "account": _linfree_account_key(username),
            "attended_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }), encoding="utf-8")
        os.replace(temporary, target)
    except OSError as exc:
        log(f"린프리: 출석 기록 저장 실패 ({type(exc).__name__})")


def _linfree_wait(page, seconds, cancel_event=None):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if cancel_event is not None and cancel_event.is_set():
            raise RunCancelled("린프리: 출석 후 대기 중 사용자 요청으로 작업이 취소되었습니다.")
        if page.is_closed():
            raise RuntimeError("린프리: 출석 후 대기 중 브라우저가 종료되었습니다.")
        remaining = deadline - time.monotonic()
        page.wait_for_timeout(max(100, min(5000, int(remaining * 1000))))


def _linfree_prepare_for_post(page, username, log, cancel_event=None, state_path=None, dry_run=False):
    """Attend first, then require the posting threshold.

    Linfree accepts posts only after the day's attendance, so attendance runs
    even when the balance is already sufficient. It is skipped only when this
    app already recorded it today. A dry run never claims attendance.
    Returns True when attendance was performed now.
    """
    _step(log, "출석")
    attended_at = _linfree_attended_at(state_path, username)
    if attended_at is None and not dry_run:
        _linfree_attendance(
            page, username, log, wait_seconds=60, settle_buffer_seconds=15,
            cancel_event=cancel_event, state_path=state_path
        )
        return True

    page.goto("https://linfree.net/", wait_until="domcontentloaded", timeout=30000)
    page.wait_for_timeout(800)
    if not linfree_can_post(_linfree_current_points(page)):
        raise LinfreeInsufficientPoints(
            f"린프리: 포인트 기준 {LINFREE_POST_THRESHOLD}P 미달 또는 판독 불가"
            + (" (드라이런이라 출석하지 않음)" if attended_at is None else " (오늘 출석은 이미 완료)"))
    if attended_at is None:
        log("린프리: 드라이런 · 출석하지 않고 포인트 기준 충족만 확인")
        return False
    log(f"린프리: 오늘 출석 기록 및 포인트 기준 {LINFREE_POST_THRESHOLD}P 이상 확인 · 글작성 진행")
    elapsed = (datetime.now(timezone.utc) - attended_at).total_seconds()
    if elapsed < LINFREE_ATTENDANCE_COOLDOWN_SECONDS:
        _linfree_wait(page, LINFREE_ATTENDANCE_COOLDOWN_SECONDS - elapsed, cancel_event)
    return False


def linfree_attendance_only(page, username, log, cancel_event=None, state_path=None):
    """Attendance-only routine: claim attendance, never attempt posting.

    Used when Linfree posting is impossible; the caller then falls back to
    UAMI7. Returns True when the balance meets the posting threshold.
    """
    return _linfree_attendance(
        page, username, log, cancel_event=cancel_event, state_path=state_path,
        require_posting_threshold=False, wait_after_attendance=False
    )


def publish_one(page, site, board_url, title, body, image_path, checkpoint, log, account_username=None, cancel_event=None, attendance_state_path=None, initial_linfree_points=None, linfree_points_allowed=None, dry_run=False):
    """Publish one post, or with dry_run fill the form without submitting.

    Dry-run still performs the real preconditions that are safe to repeat:
    UAMI7 greeting chat lines are actually sent. Linfree attendance is not
    claimed, and the final submit click is skipped.
    """
    body = _site_specific_body(site, body)
    original_page = page
    _publish_started = time.monotonic()
    _url, _title = _page_context(page)
    _emit(log, site=site, step="게시", event="publish_started",
          result="dry_run" if dry_run else "started", url=_url, title=_title)
    if site == "린프리":
        # _linfree_prepare_for_post loads the homepage and checks the balance.
        # Avoid navigating to the same homepage twice before opening the board.
        _linfree_prepare_for_post(
            page, account_username, log, cancel_event=cancel_event,
            state_path=attendance_state_path, dry_run=dry_run
        )
    if site == "UAMI7":
        _step(log, "채팅")
        # Chat precondition first, on the board page where the sidebar chat
        # iframe lives. Sent for real even in dry-run mode.
        page.goto(board_url, wait_until="domcontentloaded", timeout=30000)
        page.wait_for_timeout(900)
        if dry_run:
            log("UAMI7: 드라이런 · 채팅 인사 3줄은 실제로 전송합니다")
        _uami7_send_chat_greetings(page, log, cancel_event=cancel_event)
    if site == "오락실":
        # Hide known ad overlays, but preserve same-origin popup windows because
        # the editor's photo/file button may open its uploader in a popup.
        page.context.add_init_script("""() => {
            const originalOpen = window.open;
            window.open = function(url, name, features) {
                try {
                    const target = new URL(String(url || ''), location.href);
                    const resource = target.hostname + target.pathname + target.search;
                    const uploadLike = /(photo|image|upload|attach|editor|file)/i.test(resource);
                    const adLike = /(^|[?&\\/_.=-])(ad|ads|advert[a-z]*|banner|popup|popunder|click)([?&\\/_.=-]|$)|doubleclick|googlesyndication|adservice|popads/i.test(resource);
                    if (adLike && !uploadLike) return null;
                } catch (_) {}
                return originalOpen.call(window, url, name, features);
            };
            const css = '[id*="ad_"],[class*="ad_popup"],[class*="ad-pop"],[id*="popup_ad"],[class*="popup-ad"],[class*="advertisement"],[data-ad],.adsbygoogle,iframe[src*="doubleclick"],iframe[src*="googlesyndication"],iframe[src*="adservice"],iframe[src*="popads"]';
            const hideAds = () => {
                if (!document.getElementById('promo-auto-ad-css')) {
                    const style = document.createElement('style');
                    style.id = 'promo-auto-ad-css';
                    style.textContent = css + '{display:none!important;visibility:hidden!important;pointer-events:none!important}';
                    (document.head || document.documentElement).appendChild(style);
                }
                document.querySelectorAll(css).forEach(el => el.remove());
            };
            new MutationObserver(hideAds).observe(document.documentElement, {childList:true,subtree:true});
            hideAds();
        }""")
        def close_external_ad_popup(popup):
            try:
                popup.wait_for_load_state("domcontentloaded", timeout=2500)
            except Exception:
                pass
            try:
                from urllib.parse import urlparse
                origin = urlparse(page.url)
                target = urlparse(popup.url)
                resource = (target.netloc + target.path + target.query).lower()
                upload_like = re.search(r"(photo|image|upload|attach|editor|file)", resource)
                ad_like = re.search(
                    r"(^|[?&\\/_.=-])(ad|ads|advert[a-z]*|banner|popup|popunder|click)([?&\\/_.=-]|$)"
                    r"|doubleclick|googlesyndication|adservice|popads",
                    resource
                )
                if target.scheme in ("http", "https") and ad_like and not upload_like:
                    popup.close()
            except Exception:
                pass
        page.on("popup", close_external_ad_popup)
    _step(log, "글쓰기 화면")
    page = _find_write_page(
        page, board_url, checkpoint=checkpoint, cancel_event=cancel_event, site=site, log=log
    )
    _install_dialog_capture(page)
    _step(log, "제목/본문")
    if site == "UAMI7":
        _select_uami7_category(page, log=log)
    if not _fill_first(page, [
        'input[name="wr_subject"]', 'input#wr_subject',
        'input[name="subject"]', 'input[name="title"]',
        'input[placeholder*="제목"]'
    ], title, log=log, site=site, step="글쓰기"):
        raise RuntimeError("제목 입력란을 찾지 못했습니다.")
    if not _fill_body(page, body, log=log, site=site):
        raise RuntimeError("본문 입력란을 찾지 못했습니다. 에디터 구조 확인이 필요합니다.")
    if not _verify_body_filled(page, body, log=log):
        raise RuntimeError(
            f"{site}: 본문 전체 입력을 확인하지 못했습니다. "
            "누락 방지를 위해 등록 버튼을 누르지 않았습니다."
        )

    if site == "프리월드":
        _prepare_freeworld_image_insertion(page, log=log)

    _image_started = time.monotonic()
    image_supported = site not in SITES_WITHOUT_IMAGE
    _step(log, "이미지")
    image_attached = image_supported and _attach_image(page, image_path, site, log=log)
    _emit(log, site=site, step="이미지", event="image_attach",
          result=("attached" if image_attached else
                  "not_attached" if image_supported else "not_supported"),
          duration_ms=int((time.monotonic() - _image_started) * 1000),
          url=_page_context(page)[0], title=_page_context(page)[1])
    if site == "프리월드" and image_attached:
        # Rhymix applies the file/paste operation asynchronously; wait for the
        # editor to finish rendering before CAPTCHA and submit controls are used.
        page.wait_for_timeout(2000)
    if image_attached:
        log(f"{site}: 홍보 이미지 첨부 확인 완료")
    elif not image_supported:
        log(f"{site}: 이미지 첨부 기능이 없는 사이트 · 이미지 단계 생략")
    else:
        log(f"{site}: 이미지 업로드 안함 - 이미지 없이 게시 진행")

    if dry_run:
        # Observe (and auto-click a checkbox if present) but never prompt
        # for manual solving and never submit in dry-run mode.
        if _captcha_visible(page):
            if _entry_challenge(page):
                log(f"{site}: 드라이런 · 보안코드 입력란 확인 (실게시 시 직접 입력 필요)")
            elif _captcha_satisfied(page):
                log(f"{site}: 드라이런 · 봇 확인 통과 상태 확인")
            else:
                try_auto_challenge_checkbox(page, log=log)
                deadline = time.monotonic() + 15
                while time.monotonic() < deadline and not _captcha_satisfied(page):
                    page.wait_for_timeout(1000)
                log(
                    f"{site}: 드라이런 · 봇 확인 "
                    + ("통과 확인" if _captcha_satisfied(page) else "미통과 상태(실게시 시 수동 팝업 대상)")
                )
        log(f"{site}: 드라이런 완료 · 폼 입력/이미지 확인까지 진행, 제출하지 않음")
        _emit(log, site=site, step="게시", event="dry_run_completed",
              result="success",
              duration_ms=int((time.monotonic() - _publish_started) * 1000),
              url=_page_context(page)[0], title=_page_context(page)[1])
        if page is not original_page:
            try:
                page.close()
            except Exception:
                pass
        return {"url": "", "image_attached": image_attached,
                "image_supported": image_supported, "dry_run": True}

    _step(log, "보안코드")
    # Freebene now presents a visible string-entry challenge on the write form.
    # Hand it to the operator immediately, just like Linfree's manual CAPTCHA flow.
    # The challenge is never solved or bypassed by the app; the user enters it in Edge.
    if site in ("프리베네", "린프리"):
        stage = "등록 전 문자열 입력" if site == "프리베네" else "등록 전 보안문자 입력"
        _human_checkpoint(
            page, checkpoint, site, stage,
            timeout_seconds=240, force_manual=True, cancel_event=cancel_event,
            prompt_after_seconds=0, log=log
        )
    else:
        _human_checkpoint(page, checkpoint, site, "등록 전 봇 확인", timeout_seconds=180, cancel_event=cancel_event, log=log)
    _step(log, "제출")
    submit = _submit_button(page)
    if submit is None:
        raise RuntimeError("게시글 등록 버튼을 찾지 못했습니다. 작성 화면에서 직접 확인이 필요합니다.")

    submission_triggered = False

    def click_submit():
        nonlocal submission_triggered
        if cancel_event is not None and cancel_event.is_set():
            raise RunCancelled("게시글 제출 직전 사용자 요청으로 작업이 취소되었습니다.")
        current = _submit_button(page)
        if current is None or not current.is_enabled():
            raise RuntimeError(f"{site}: 게시글 작성완료 버튼이 없거나 비활성 상태입니다.")
        _step(log, "제출")
        _take_dialog_message(page)
        submission_triggered = True
        _emit(log, site=site, step="제출", event="submit_click",
              result="attempted", url=_page_context(page)[0],
              title=_page_context(page)[1])
        current.click(timeout=10000)
        try:
            page.wait_for_load_state("domcontentloaded", timeout=8000)
        except Exception:
            pass
        page.wait_for_timeout(1200)

    code_rejected = False

    def confirm_result():
        """Return the post URL, or raise when the site explicitly refused it."""
        nonlocal code_rejected
        _step(log, "검증")
        code_rejected = False
        rejection = classify_rejection(site, _take_dialog_message(page))
        if rejection is None:
            url = _verify_post(page, title, board_url, timeout_seconds=30)
            if url:
                return url
            rejection = classify_rejection(site, _take_dialog_message(page))
        _emit(log, site=site, step="검증", event="publish_not_verified",
              result="rejected" if rejection is not None else "unknown",
              url=_page_context(page)[0], title=_page_context(page)[1],
              message=str(rejection) if rejection is not None else None)
        if isinstance(rejection, ChallengeSkipped):
            code_rejected = True
            log(str(rejection))
            return None
        if rejection is not None:
            raise rejection
        return None

    try:
        click_submit()
        result_url = confirm_result()

        # When the site keeps the form open with a challenge, let the operator
        # (or the site's own check) finish it and resubmit, at most twice.
        for stage, force in (("등록 재시도 전 인증", False), ("인증 실패 후 수동 확인", True)):
            if result_url or not (_write_form_visible(page) and _captcha_visible(page)):
                break
            log(f"{site}: 등록 화면 유지 및 인증 표시 감지 · {stage}")
            _step(log, "보안코드")
            _human_checkpoint(page, checkpoint, site, stage, timeout_seconds=180,
                              force_manual=force, cancel_event=cancel_event, log=log)
            click_submit()
            result_url = confirm_result()

        if not result_url and code_rejected:
            raise ChallengeSkipped(f"{site}: 보안코드 확인에 실패해 이 사이트를 건너뜁니다.")

        if not result_url:
            try:
                page_text = re.sub(r"\s+", " ", page.locator("body").inner_text(timeout=2500) or "")[:600]
            except Exception:
                page_text = ""
            if page_text:
                log(f"{site}: 게시 응답 페이지 내용: {page_text}")
            raise PostSubmissionUncertain(
            "등록 시도 후 게시 여부를 확인하지 못했습니다. 중복 등록 방지를 위해 자동 재시도를 차단했습니다."
        )

    except PostSubmissionUncertain:
        raise
    except Exception as exc:
        # An explicit refusal means nothing was published. A skipped code after
        # an unexplained submit does not prove that, so it stays uncertain.
        if isinstance(exc, PostBlocked) and (
                code_rejected or not isinstance(exc, ChallengeSkipped)):
            raise
        if not submission_triggered:
            raise
        raise PostSubmissionUncertain(
            f"등록 시도 후 결과 확인 필요: {str(exc)[:300]}"
        ) from exc
    log(f"{site} 게시 완료 확인: {result_url} (이미지 첨부: {'예' if image_attached else '아니오'})")
    _emit(log, site=site, step="검증", event="publish_verified",
          result="success", url=result_url,
          duration_ms=int((time.monotonic() - _publish_started) * 1000),
          image_attached=bool(image_attached))
    if page is not original_page:
        try:
            page.close()
        except Exception:
            pass
    return {"url": result_url, "image_attached": image_attached,
            "image_supported": image_supported}
