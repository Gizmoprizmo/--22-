import time
from playwright.sync_api import sync_playwright

STORAGE = "state.json"

if __name__ == "__main__":
    print("Launching browser for manual login. You will have 2 minutes.")
    playwright = sync_playwright().start()
    browser = playwright.chromium.launch(headless=False)
    ctx = browser.new_context(storage_state=STORAGE)
    page = ctx.new_page()
    page.goto("https://www.1688.com")
    page.goto("https://detail.1688.com")
    print("Please complete any captcha/login within 120 seconds.")
    try:
        time.sleep(120)
    except KeyboardInterrupt:
        pass
    ctx.storage_state(path=STORAGE)
    print(f"state saved to {STORAGE}")
    browser.close()
    playwright.stop()
