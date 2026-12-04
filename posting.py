import re
import time
from urllib.parse import urljoin
from pathlib import Path

BOARD_URLS = {
    "프리베네": "https://freebene.com/etc",
    "UAMI7": "https://uami7.net/bbs/board.php?bo_table=manu5_51&sca=%EA%B8%B0%ED%83%80",
    "린프리": "https://linfree.net/etc_freeserver",
    "투데이존": "https://todayzo.net/bbs/board.php?bo_table=etc",
    "오락실": "https://oraksil.cc/bbs/board.php?bo_table=etc",
}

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

CAPTCHA_MARKERS = ("captcha", "recaptcha", "hcaptcha", "turnstile",
                   "사람인지 확인", "자동등록방지", "보안문자", "봇이 아닙니다")


def _visible(locator):
    try:
        return locator.count() > 0 and locator.first.is_visible()
    except Exception:
        return False


def _find_write_page(page, board_url):
    page.goto(board_url, wait_until="domcontentloaded", timeout=30000)
    page.wait_for_timeout(900)
    selectors = [
        'a:has-text("글쓰기")', 'button:has-text("글쓰기")',
        'a:has-text("쓰기")', 'button:has-text("쓰기")',
        'a[href*="write.php"]', 'a[href*="wr_id="][href*="mode=write"]',
        'a[onclick*="write"]'
    ]
    for selector in selectors:
        loc = page.locator(selector)
        for i in range(min(loc.count(), 8)):
            item = loc.nth(i)
            if _visible(item):
                href = item.get_attribute("href")
                if href and href.startswith("javascript:"):
                    item.click(timeout=4000)
                elif href:
                    page.goto(urljoin(page.url, href), wait_until="domcontentloaded", timeout=30000)
                else:
                    item.click(timeout=4000)
                page.wait_for_timeout(700)
                return
    raise RuntimeError("게시판에서 '글쓰기' 버튼을 찾지 못했습니다. 로그인 또는 게시판 권한을 확인하세요.")


def _fill_first(page, selectors, value):
    for selector in selectors:
        loc = page.locator(selector)
        for i in range(min(loc.count(), 6)):
            item = loc.nth(i)
            if _visible(item) and item.is_editable():
                item.fill(value, timeout=5000)
                return True
    return False


def _fill_body(page, body):
    selectors = [
        'textarea[name="wr_content"]', 'textarea#wr_content',
        'textarea[name="content"]', 'textarea[name="message"]',
        '[contenteditable="true"]'
    ]
    if _fill_first(page, selectors, body):
        return True
    # Common SmartEditor/CKEditor/TinyMCE iframe editors.
    for frame in page.frames:
        for selector in ['body[contenteditable="true"]', 'body#tinymce', 'body']:
            try:
                loc = frame.locator(selector).first
                if loc.count() and loc.is_visible() and loc.is_editable():
                    loc.fill(body, timeout=3000)
                    return True
            except Exception:
                pass
    return False


def _captcha_visible(page):
    try:
        text = (page.locator("body").inner_text(timeout=2500) or "").lower()
    except Exception:
        text = ""
    if any(x in text for x in CAPTCHA_MARKERS):
        return True
    try:
        return page.locator(
            'iframe[src*="captcha"], iframe[src*="recaptcha"], iframe[src*="hcaptcha"], '
            'iframe[src*="turnstile"], .captcha, #captcha, input[name*="captcha"]'
        ).count() > 0
    except Exception:
        return False


def _human_checkpoint(page, checkpoint, site, stage):
    if not _captcha_visible(page):
        return
    if not checkpoint(site, stage, page.url):
        raise RuntimeError("사용자 인증 대기 중 작업이 취소되었습니다.")


def _submit_button(page):
    selectors = [
        'button:has-text("작성완료")', 'button:has-text("등록")',
        'input[type="submit"][value*="작성"]', 'input[type="submit"][value*="등록"]',
        'button[type="submit"]', 'input[type="submit"]',
        'a:has-text("작성완료")', 'a:has-text("등록")'
    ]
    for selector in selectors:
        loc = page.locator(selector)
        for i in range(min(loc.count(), 8)):
            item = loc.nth(i)
            if _visible(item):
                return item
    return None


def _verify_post(page, title, board_url):
    page.wait_for_timeout(1500)
    current = page.url
    if re.search(r"(wr_id=\d+|/\d+/?$)", current) and current.rstrip("/") != board_url.rstrip("/"):
        return current
    try:
        body = page.locator("body").inner_text(timeout=4000)
        if title in body and ("수정" in body or "삭제" in body or "작성자" in body):
            return current
        # A successful form submission may redirect back to the board; find the new post link.
        links = page.locator("a")
        for i in range(min(links.count(), 300)):
            a = links.nth(i)
            try:
                if title in (a.inner_text(timeout=300) or ""):
                    href = a.get_attribute("href")
                    if href:
                        return urljoin(current, href)
            except Exception:
                continue
    except Exception:
        pass
    return None


def publish_one(page, site, board_url, title, body, image_path, checkpoint, log):
    _find_write_page(page, board_url)
    if not _fill_first(page, [
        'input[name="wr_subject"]', 'input#wr_subject',
        'input[name="subject"]', 'input[name="title"]',
        'input[placeholder*="제목"]'
    ], title):
        raise RuntimeError("제목 입력란을 찾지 못했습니다.")
    if not _fill_body(page, body):
        raise RuntimeError("본문 입력란을 찾지 못했습니다. 에디터 구조 확인이 필요합니다.")

    image_attached = False
    if image_path and Path(image_path).is_file():
        file_inputs = page.locator('input[type="file"]')
        if file_inputs.count():
            # Prefer an image-specific file input; fall back to the first upload control.
            chosen = None
            for i in range(file_inputs.count()):
                item = file_inputs.nth(i)
                hint = " ".join(filter(None, [
                    item.get_attribute("name"), item.get_attribute("accept"),
                    item.get_attribute("id"), item.get_attribute("class")
                ])).lower()
                if "image" in hint or "file" in hint or "bf_file" in hint:
                    chosen = item
                    break
            chosen = chosen or file_inputs.first
            chosen.set_input_files(image_path, timeout=8000)
            image_attached = True
    if image_path and not image_attached:
        raise RuntimeError("이 게시판에서 이미지 첨부 입력란을 찾지 못했습니다. 이미지 없이 등록하지 않았습니다.")

    _human_checkpoint(page, checkpoint, site, "등록 전 봇 확인")
    submit = _submit_button(page)
    if submit is None:
        raise RuntimeError("게시글 등록 버튼을 찾지 못했습니다. 작성 화면에서 직접 확인이 필요합니다.")
    submit.click(timeout=8000)
    page.wait_for_timeout(1800)
    if _captcha_visible(page):
        if not checkpoint(site, "등록 후 봇 확인", page.url):
            raise RuntimeError("봇 확인 단계가 취소되었습니다.")
        # CAPTCHA solved manually; resubmit only if the form remains visible.
        if page.locator('input[name="wr_subject"], input#wr_subject').count():
            submit = _submit_button(page)
            if submit:
                submit.click(timeout=8000)
                page.wait_for_timeout(1800)

    result_url = _verify_post(page, title, board_url)
    if not result_url:
        raise RuntimeError("등록 여부를 확인하지 못했습니다. 중복 등록 방지를 위해 자동 재등록하지 않았습니다.")
    log(f"{site} 게시 완료 확인: {result_url} (이미지 첨부: {'예' if image_attached else '아니오'})")
    return result_url
