# Promo Auto

Windows desktop automation for posting the same promotion to five configured boards.

## Current posting targets

- Freebene
- FreeWorld — `https://free-world.xyz/board5`
- Linfree — `https://linfree.net/etc_freeserver`
- Todayzo
- Oraksil

UAMI7 has been removed from the target list and its site-specific posting logic has been removed.

## FreeWorld

FreeWorld uses the Rhymix write action for the `board5` board. The app opens the board's write form directly, fills the title and body, and prefers the normal file input in the post form for image attachment. It does not use the old UAMI CHEditor confirmation-image workflow.

The board's write form requires an authenticated session. Sign in through the opened Edge window before starting the posting run. The app no longer has a separate login-state-check button or login-state preflight; the actual write form response determines whether posting can proceed.

## Linfree points

The app can read the current logged-in member's point balance from the Linfree homepage. The posting flow checks the balance against the 200P posting cost:
- 200P or more: proceed directly to writing.
- Below 200P: check today's attendance and claim the site's 100P attendance reward if not already claimed, then re-read the actual balance.
- A first login each day awards 100P, and attendance awards another 100P. A new account's one-time signup reward is 300P.
- After attendance, wait the site's required 300 seconds before opening the write form. If attendance was completed outside the app and its exact time is unknown, the app conservatively starts the full wait.
- If the actual balance remains below 200P, stop without submitting a post. Linfree says points are earned only through signup, first daily login, and attendance; they are not sold. The app never fabricates points or bypasses the site's point rules.

Use **린프리 포인트 확인** to read the current balance independently. If the balance is 0P before today's first login, sign in first so the daily 100P can be credited; attendance can then provide the second 100P. The attendance state is persisted per account and date to avoid duplicate attendance actions.

## Controls

- **현재 상태값 초기화** clears only the app's saved post statuses and URLs. It does not delete posts already published on the websites.
- Promo image selection is persisted locally.
- Credentials, if configured, are stored in Windows Credential Manager.
- CAPTCHA or human verification is handed to the user in the Edge window.

## Build and release

GitHub Actions compiles the application, runs unit tests, builds the standalone Windows executable, smoke-tests three clean launches, tests updater replacement/rollback, and publishes the binary and update manifest to the configured public release repository.

## Security

Never commit passwords, browser profiles, cookies, session-state JSON, or authentication tokens. Never put passwords in chat or logs.
