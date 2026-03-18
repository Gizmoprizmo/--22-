import os
import time

from playwright.sync_api import sync_playwright


def ensure_state(path: str = "state.json", timeout: int = 120) -> str:
    """Make sure there is a `state.json` file containing 1688 cookies.

    If the file already exists the function simply returns the path.  Otherwise
    it launches a Chromium instance (non-headless) using Playwright and
    navigates to 1688, giving you *timeout* seconds to solve a captcha / login.
    After the wait the browser context is saved to the given path.

    This helper can be imported by the web application or run as a script.  It
    is essentially a small module version of `scripts/auth_state.py` that can
    be reused programmatically.
    """

    if os.path.exists(path):
        print(f"state file {path} already exists; cookies loaded: {os.path.getsize(path)} bytes")
        return path

    print(f"\nstate.json not found, launching browser to acquire session")
    playwright = sync_playwright().start()
    browser = playwright.chromium.launch(headless=False)
    # create a fresh context; don't try to load storage_state yet because the
    # file doesn't exist.  We'll save it at the end.
    ctx = browser.new_context()
    page = ctx.new_page()
    page.goto("https://www.1688.com")
    page.goto("https://detail.1688.com")
    print(f"Please complete any captcha/login within {timeout} seconds.")
    try:
        time.sleep(timeout)
    except KeyboardInterrupt:
        print("Interrupted, saving state anyway...")
    ctx.storage_state(path=path)
    print(f"state saved to {path}\n")
    browser.close()
    playwright.stop()
    return path


if __name__ == "__main__":
    # allow running as a standalone script
    ensure_state()
