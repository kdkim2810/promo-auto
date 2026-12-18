# Promo Auto

Windows desktop automation for posting the same promotion to five configured boards.

## Current posting targets

- Freebene
- FreeWorld — `https://free-world.xyz/board5`
- UAMI7 — `https://uami7.net/bbs/board.php?bo_table=manu5_51&sca=기타`
- Todayzo
- Oraksil

Exactly five posts per run. **Linfree is currently disabled**
(`posting.LINFREE_ENABLED = False`): it is not visited, attended, or posted
to, and UAMI7 takes its slot as a primary target. Setting
`LINFREE_ENABLED = True` restores the conditional logic — post on Linfree
when the balance allows; when posting is impossible because the point
balance stays below the threshold after attendance, Linfree gets
attendance-only and UAMI7 takes its slot as fallback. UAMI7 requires three
chat greeting lines per day before posting (without them the submit
silently returns to a blank form), and the post category must be set to
기타.

## FreeWorld

FreeWorld uses the Rhymix write action for the `board5` board. The app opens the board's write form directly, fills the title and body, and prefers the normal file input in the post form for image attachment. It does not use the old UAMI CHEditor confirmation-image workflow.

The board's write form requires an authenticated session. Sign in through the opened Edge window before starting the posting run. The app no longer has a separate login-state-check button or login-state preflight; the actual write form response determines whether posting can proceed.

## Linfree points (currently disabled)

While Linfree is disabled none of the flow below runs. It is kept intact
for re-enabling via `posting.LINFREE_ENABLED = True`.

The app can read the current logged-in member's point balance from the Linfree homepage. The posting flow checks the balance against the 210P posting threshold:
- 210P or more: proceed directly to writing.
- Below 210P: check today's attendance and claim the site's 100P attendance reward if not already claimed, then re-read the actual balance.
- A first login each day awards 100P, and attendance awards another 100P. A new account's one-time signup reward is 300P.
- After attendance, wait 75 seconds (60s site cooldown plus a 15s settle buffer) before opening the write form.
- If the actual balance remains below 210P, do not submit on Linfree; attendance has still been claimed and the run falls back to UAMI7 so five posts are still produced. Linfree says points are earned only through signup, first daily login, and attendance; they are not sold. The app never fabricates points or bypasses the site's point rules.

The exact balance is never written to logs or shown in the UI; only whether
the 210P threshold is met is reported.

## Controls

- **현재 상태값 초기화** clears only the app's saved post statuses and URLs. It does not delete posts already published on the websites.
- Promo image selection is persisted locally.
- Credentials, if configured, are stored in Windows Credential Manager.
- CAPTCHA or human verification: checkbox-style checks are clicked automatically once and awaited; anything that does not pass (string/image entry, etc.) pops up a dialog so the user can complete it manually in the Edge window, then the run resumes. No CAPTCHA solver/bypass is used.
- **드라이런(제출 안 함)** checkbox: fills the write form including the image but never clicks submit. The UAMI7 greeting chat lines are still performed for real, since they are the precondition a dry run verifies.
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
  step, error, and diagnostic file paths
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
