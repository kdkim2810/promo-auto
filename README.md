# Promo Auto

Private repository for controlled promotion-site checks.

## Current phase
- Five-site HTTP/page-load checks
- Advisory login-marker detection
- Daily scheduled check (08:17 KST) and manual workflow dispatch
- JSON report uploaded as a GitHub Actions artifact

## Target sites
Configured in `sites.json`: Freebene, UAMI7, Linfree, Todayzo, Oraksil.

## Run locally
```bash
pip install -r requirements.txt
playwright install chromium
python promo_auto/check_sites.py
```

## Security
Never commit passwords, browser profiles, cookies, session-state JSON, or authentication tokens.
Credentials must not be sent in chat. If session reuse is later enabled, use GitHub Actions Secrets.
The current workflow does not log in, submit forms, or publish posts. Login detection is advisory and must be verified against each site's authenticated page.
