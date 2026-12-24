# Promo Auto

Windows desktop automation for posting the same promotion to five configured boards.

## Current posting targets

- Freebene
- FreeWorld — `https://free-world.xyz/board5`
- UAMI7 — `https://uami7.net/bbs/board.php?bo_table=manu5_51&sca=기타`
- Todayzo
- Oraksil

A run ends once five posts exist. **Linfree is a stand-in only**: after the
five boards above have been tried, it is used once if any of them failed or
was skipped. If two or more are blocked, the run ends with fewer than five
posts. Set `posting.LINFREE_FALLBACK_ENABLED = False` to stop all Linfree visits.

- A submission whose result could not be confirmed (`확인 필요`) keeps its slot
  and is never replaced, because that could produce a sixth post.
- Retrying failed boards follows the same five-post limit. A manual selection
  posts to exactly the selected boards, with no stand-in.
- **Freebene interval:** Freebene is skipped, without visiting it, for 24 hours
  after its last confirmed post. The 24 hours are an estimate, not a confirmed
  site rule; change `posting.POST_INTERVAL_HOURS` if it proves wrong. Times are
  kept in `post-times.json` and survive a status reset. Posts made outside the
  app are unknown to it. An explicit refusal shown by the site is also treated
  as a skip, and its text is logged. The **재작성 가능 시각** column shows when
  Freebene can be posted to again. When Freebene is selected manually before
  that time, the app asks whether to post anyway.

UAMI7 requires three chat greeting lines per day before posting (without them
the submit silently returns to a blank form), and the post category must be
set to 기타.

## FreeWorld

FreeWorld uses the Rhymix write action for the `board5` board. The app opens the board's write form directly, fills the title and body, and prefers the normal file input in the post form for image attachment. It does not use the old UAMI CHEditor confirmation-image workflow.

The board's write form requires an authenticated session. Sign in through the opened Edge window before starting the posting run. The app no longer has a separate login-state-check button or login-state preflight; the actual write form response determines whether posting can proceed.

## Linfree attendance and points

Linfree accepts posts only after the day's attendance and with at least 210P:
- Attendance is claimed first, whatever the balance. It is skipped when the app
  already recorded it today (Korean time) or the site shows it as done.
- The balance is then read; below 210P nothing is submitted.
- Linfree has no image attachment, so the image step is skipped.
- A first login each day awards 100P, and attendance awards another 100P. A new account's one-time signup reward is 300P.
- After attendance, wait 75 seconds (60s site cooldown plus a 15s settle buffer) before opening the write form.
- Points are earned only through signup, first daily login, and attendance. The app never fabricates points or bypasses the site's point rules.

The exact balance is never written to logs or shown in the UI; only whether
the 210P threshold is met is reported.

## Controls

- **현재 상태값 초기화** clears only the app's saved post statuses and URLs. It does not delete posts already published on the websites.
- Promo image selection is persisted locally.
- Credentials, if configured, are stored in Windows Credential Manager.
- CAPTCHA or human verification: when a code must be typed, the run stops and asks the user to enter it in the Edge window. Cancelling, or leaving it blank twice, skips that site without submitting. The app never reads or solves codes. Checkbox-style checks are clicked once and awaited, then handed to the user.
- **드라이런(제출 안 함)** checkbox: fills the write form including the image but never clicks submit, and leaves saved post results unchanged. The UAMI7 greeting chat lines are still sent for real; Linfree attendance is not claimed.
- **최신 로그 폴더 열기** opens the newest per-run log folder (see below).
- Result links are reported as a numbered list of URLs only (no site names); sites without a published post are excluded.

## Run logs (for AI feedback)

Every posting run creates `logs/run-<timestamp>-<id>/` under the app data
directory containing everything needed to diagnose a failure by handing
the folder to Muse:

- `run.log` — human-readable timestamped log
- `events.jsonl` — structured events (site, step, result, duration, URL,
  page title, selectors tried/used, bot-check kind, auto attempt vs manual
  popup, error type/message/traceback)
- `summary.json` — run outcome plus per-site status, post URL, failure
  step (간격, 접속, 로그인, 포인트, 출석, 채팅, 글쓰기 화면, 제목/본문, 이미지,
  보안코드, 제출, 검증), error, and diagnostic file paths
- `diagnostics/` — on failure: screenshot, DOM summary JSON, and a
  sanitized HTML snapshot (scripts/styles removed, all form values
  blanked)

`logs/latest.json` points at the newest run, and only the most recent 20
run folders are kept. Passwords, cookies, tokens, and exact point balances
are masked before anything is written (`run_log.py`, unit-tested).

## Build and release

GitHub Actions compiles the application, runs unit tests, builds the standalone Windows executable, smoke-tests three clean launches, tests updater replacement/rollback, and publishes the binary and update manifest to the configured public release repository.

## Security

Never commit passwords, browser profiles, cookies, session-state JSON, or authentication tokens. Never put passwords in chat or logs.
