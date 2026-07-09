#!/usr/bin/env python3
"""
LinkedIn Cookie Exporter — opens a browser window for you to log into LinkedIn,
then saves the session cookies to linkedin_cookies.json (gitignored).

Usage:
  python export_linkedin_cookies.py

Steps:
  1. A Chrome window opens to linkedin.com/login
  2. Log in manually (or already logged in)
  3. Press Enter in the terminal when done
  4. Cookies are saved — agent can now use them headlessly
"""

import json
import pathlib
import time

from selenium import webdriver

BASE_DIR = pathlib.Path(__file__).parent.resolve()
COOKIE_PATH = BASE_DIR / "linkedin_cookies.json"


def main():
    print("=" * 60)
    print("  LinkedIn Cookie Exporter")
    print("=" * 60)
    print()
    print("A Chrome window will open to LinkedIn.")
    print("Log in if needed, then come back here and press Enter.")
    print()
    print("(The window will close automatically after cookies are saved)")
    print()

    options = webdriver.ChromeOptions()
    options.add_argument("--no-sandbox")
    options.add_argument("--disable-dev-shm-usage")
    options.add_argument("--window-size=1200,800")

    driver = webdriver.Chrome(options=options)
    try:
        driver.get("https://www.linkedin.com/login")
        print("  \U0001f310 Browser opened. Log into LinkedIn in the window...")
        input("  \u23f0 Press Enter AFTER you are logged in... ")

        time.sleep(2)
        driver.get("https://www.linkedin.com/feed/")
        time.sleep(2)

        if "/login" in driver.current_url or "checkpoint" in driver.current_url:
            print("  \u274c Session not valid. Make sure you logged in successfully.")
            return

        cookies = driver.get_cookies()
        COOKIE_PATH.write_text(json.dumps(cookies, indent=2))
        print(f"  \u2705 Saved {len(cookies)} cookies to {COOKIE_PATH}")
        print("  \U0001f4a1 Now the agent can use LinkedIn headlessly.")

    finally:
        driver.quit()


if __name__ == "__main__":
    main()
