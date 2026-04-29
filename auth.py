"""Semi-automatic authentication via Playwright + manual login.

1. Opens browser to Nature article page
2. You manually log in (click "Access through your institution" → search
   "CSTCloud" → enter credentials → Confirm Login → back to Nature)
3. Press Enter in terminal when done
4. Script saves cookies for subsequent automated PDF downloads

Cookie validity check avoids re-login when possible.
"""

import json
from pathlib import Path

import requests
from playwright.sync_api import sync_playwright

from config import CSTCLOUD_USERNAME, CSTCLOUD_PASSWORD, ARTICLES_DIR

COOKIE_FILE = ARTICLES_DIR / ".cookies.json"


def _save_cookies(context):
    cookies = context.cookies()
    COOKIE_FILE.write_text(json.dumps(cookies, indent=2), encoding="utf-8")
    print(f"  [auth] Saved {len(cookies)} cookies.")


def _load_cookies(session):
    if not COOKIE_FILE.exists():
        return False
    try:
        for c in json.loads(COOKIE_FILE.read_text(encoding="utf-8")):
            session.cookies.set(
                name=c["name"], value=c["value"],
                domain=c.get("domain", ""), path=c.get("path", "/"),
            )
        return True
    except Exception:
        return False


def _cookies_valid():
    s = requests.Session()
    s.headers.update({"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"})
    if not _load_cookies(s):
        return False
    try:
        resp = s.head(
            "https://www.nature.com/articles/s41566-026-01864-9.pdf",
            timeout=15, allow_redirects=True,
        )
        return "application/pdf" in resp.headers.get("Content-Type", "")
    except Exception:
        return False


def authenticate(headless=False):
    """Get authenticated requests.Session.

    Opens browser for manual login if cached cookies are expired.
    Returns session with auth cookies, or None if login skipped/failed.
    """
    if not CSTCLOUD_USERNAME or not CSTCLOUD_PASSWORD:
        print("[auth] CSTCloud credentials not configured. Skipping PDF download.")
        return None

    session = requests.Session()
    session.headers.update({
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                       "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
        "Accept-Language": "en-US,en;q=0.9,zh-CN;q=0.8,zh;q=0.7",
    })

    # Fast path: cached cookies still work
    if _load_cookies(session) and _cookies_valid():
        print("[auth] Cached cookies valid, no login needed.")
        return session

    # Slow path: manual browser login
    print("\n" + "=" * 60)
    print("  Browser will open for manual login (~30 seconds)")
    print(f"  Account: {CSTCLOUD_USERNAME}")
    print()
    print("  Steps:")
    print("  1. Click 'Access through your institution' on the right")
    print("  2. Search 'CSTCloud', click it")
    print("  3. Enter password, click 'Confirm Login'")
    print("  4. Wait until you're back on Nature (article loads)")
    print()
    print("  Then come back here and press Enter...")
    print("=" * 60)

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=False)
        context = browser.new_context(
            viewport={"width": 1440, "height": 900},
            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                       "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
        )
        page = context.new_page()

        page.goto(
            "https://www.nature.com/articles/s41566-026-01864-9",
            timeout=30000,
        )
        page.wait_for_timeout(3000)

        # Auto-click cookie accept if visible, so user doesn't have to
        try:
            for text in ["Accept all cookies", "Accept all", "Accept"]:
                btn = page.locator(f'button:has-text("{text}")').first
                if btn.is_visible(timeout=2000):
                    btn.click(force=True)
                    page.wait_for_timeout(1000)
                    print("[auth] Auto-clicked cookie accept.")
                    break
        except Exception:
            pass

        print("[auth] Scroll to bottom if you need to accept cookies manually.")
        input("[auth] Press Enter after you've logged in...")

        # Save cookies
        _save_cookies(context)
        browser.close()

    _load_cookies(session)
    if _cookies_valid():
        print("[auth] Login confirmed — cookies working for PDF access.")
        return session
    else:
        print("[auth] Warning: PDF access test failed. Cookies may be invalid.")
        return session


if __name__ == "__main__":
    sess = authenticate()
    if sess:
        print("\nTesting PDF download...")
        resp = sess.get(
            "https://www.nature.com/articles/s41566-026-01864-9.pdf",
            timeout=30,
        )
        ct = resp.headers.get("Content-Type", "")
        ok = "application/pdf" in ct
        print(f"  Status: {resp.status_code}, Content-Type: {ct[:60]}")
        print(f"  Is PDF: {ok}, Size: {len(resp.content)} bytes")
