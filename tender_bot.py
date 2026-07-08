#!/usr/bin/env python3
"""
Tender Bot v2 — autonomous tender scouting agent.
Practical keyword-based scanning with LLM analysis of results.
CAPTCHA solving via NVIDIA Vision, Gmail verification polling, email summaries.
"""

import argparse
import base64
import json
import os
import pathlib
import random
import re
import smtplib
import sys
import time
import traceback
from datetime import datetime, timezone
from email.mime.text import MIMEText

import requests
from selenium import webdriver
from selenium.webdriver.chrome.service import Service
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC
from selenium.common.exceptions import (
    TimeoutException,
    StaleElementReferenceException,
    NoSuchElementException,
)

try:
    import undetected_chromedriver as uc
    HAS_UC = True
except Exception:
    HAS_UC = False

# ── Paths ──────────────────────────────────────────────────────────────
BASE_DIR = pathlib.Path(__file__).parent.resolve()
CONFIG_PATH = BASE_DIR / "config.json"
TOKEN_PATH = BASE_DIR / "token.json"
CREDENTIALS_PATH = BASE_DIR / "credentials.json"
SUMMARY_FILE = BASE_DIR / "tender_summary.json"
SCREENSHOT_DIR = BASE_DIR / "screenshots"

# ── Defaults ──────────────────────────────────────────────────────────
DEFAULT_CONFIG = {
    "target_email": "zoharargaman@gmail.com",
    "gmail_account": "dezoahr@gmail.com",
    "smtp_server": "smtp-relay.brevo.com",
    "smtp_port": 587,
    "smtp_user": "ac645f001@smtp-brevo.com",
    "smtp_password": "__SMTP_PASSWORD__",
    "nvidia_api_key": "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",
    "azcaptcha_api_key": "8c0ea55dab3a542494b70ca16ad0b93e32357f26",
    "headless": True,
    "check_interval_minutes": 120,
    "llm_url": "http://localhost:11434/v1/chat/completions",
    "llm_model": "mistral-7b",
    "use_llm": False,
    "tender_sites": [
        {
            "name": "SAM.gov",
            "url": "https://sam.gov/content/opportunities",
            "search_url": "https://sam.gov/api/prod/sgs/v1/search?q={query}&index=opp",
            "search_terms": ["cellular antenna", "RF antenna", "distributed antenna system", "LTE signal amplifier", "DAS"]
        },
        {
            "name": "TED (EU Tenders)",
            "url": "https://ted.europa.eu/en",
            "search_url": "https://ted.europa.eu/TED/search?query={query}",
            "search_terms": ["antenna", "cellular", "RF", "distributed antenna system", "32260000", "45312300"]
        },
        {
            "name": "DuckDuckGo",
            "url": "https://duckduckgo.com",
            "search_url": "https://duckduckgo.com/?q={query}",
            "search_terms": [
                "tender cellular antenna DAS hospital",
                "procurement RF antenna system",
                "bid LTE signal amplifier distributed antenna system",
                "tender opportunity antenna public safety"
            ]
        }
    ]
}

PRODUCT_PROFILE = """
VEGA antenna — very high-power cellular RF antenna for:
- Hospital multi-operator LTE/GSM signal amplification
- Distributed Antenna Systems (DAS)
- Public safety radio communication
- CPV: 32260000, 45312300
"""


# ══════════════════════════════════════════════════════════════════════
#  CONFIG
# ══════════════════════════════════════════════════════════════════════

def load_config():
    cfg = dict(DEFAULT_CONFIG)
    if CONFIG_PATH.exists():
        with open(CONFIG_PATH) as f:
            user_cfg = json.load(f)
        cfg.update(user_cfg)
    for env_key, cfg_key in [
        ("NVIDIA_API_KEY", "nvidia_api_key"),
        ("SMTP_USER", "smtp_user"),
        ("SMTP_PASSWORD", "smtp_password"),
    ]:
        val = os.getenv(env_key)
        if val:
            cfg[cfg_key] = val
    return cfg


# ══════════════════════════════════════════════════════════════════════
#  GMAIL
# ══════════════════════════════════════════════════════════════════════

def get_gmail_service():
    from google.oauth2.credentials import Credentials
    from googleapiclient.discovery import build

    token_data = None
    if TOKEN_PATH.exists():
        with open(TOKEN_PATH) as f:
            raw = json.load(f)

        if "access_token" in raw:
            with open(CREDENTIALS_PATH) as f:
                cd = json.load(f)
            key = cd.get("installed") or cd.get("web")
            expiry = datetime.fromtimestamp(raw["expiry_date"] / 1000, tz=timezone.utc)
            token_data = {
                "token": raw["access_token"],
                "refresh_token": raw["refresh_token"],
                "token_uri": key["token_uri"],
                "client_id": key["client_id"],
                "client_secret": key["client_secret"],
                "scopes": [raw.get("scope", "")],
                "expiry": expiry.isoformat(),
            }
            with open(TOKEN_PATH, "w") as f:
                json.dump(token_data, f, indent=2)
        else:
            token_data = raw

    if not token_data:
        raise RuntimeError("No token.json found. Run: node auth.js to create it.")

    creds = Credentials.from_authorized_user_info(token_data)

    if creds.expired:
        from google.auth.transport.requests import Request
        print("  🔄 Refreshing Gmail token...")
        creds.refresh(Request())
        with open(TOKEN_PATH, "w") as f:
            f.write(creds.to_json())

    return build("gmail", "v1", credentials=creds)


def poll_gmail_for_code(gmail, query="is:unread", max_attempts=12, delay=15):
    for attempt in range(1, max_attempts + 1):
        try:
            res = gmail.users().messages().list(userId="me", q=query, maxResults=5).execute()
            for msg in res.get("messages", []):
                md = gmail.users().messages().get(userId="me", id=msg["id"]).execute()
                snippet = md.get("snippet", "")
                code = re.search(r"\b\d{6}\b", snippet)
                if code:
                    gmail.users().messages().batchModify(
                        userId="me", body={"ids": [msg["id"]], "removeLabelIds": ["UNREAD"]}
                    ).execute()
                    return code.group(0)
                link = re.search(r"https?://\S+", snippet)
                if link:
                    gmail.users().messages().batchModify(
                        userId="me", body={"ids": [msg["id"]], "removeLabelIds": ["UNREAD"]}
                    ).execute()
                    return link.group(0)
        except Exception as e:
            print(f"  ⚠️ Gmail poll: {e}")
        if attempt < max_attempts:
            print(f"  ⏱️  Waiting for email ({attempt}/{max_attempts})...")
            time.sleep(delay)
    return None


# ══════════════════════════════════════════════════════════════════════
#  EMAIL
# ══════════════════════════════════════════════════════════════════════

def send_email(cfg, subject, body, recipients=None):
    if recipients is None:
        recipients = [cfg.get("target_email", "zoharargaman@gmail.com")]
    try:
        msg = MIMEText(body, "plain", "utf-8")
        msg["Subject"] = subject
        msg["From"] = f"Tender Bot <{cfg.get('gmail_account', 'dezoahr@gmail.com')}>"
        msg["To"] = ", ".join(recipients)
        smtp_server = cfg.get("smtp_server", "smtp-relay.brevo.com")
        smtp_port = int(cfg.get("smtp_port", 587))
        smtp_user = cfg.get("smtp_user", "ac645f001@smtp-brevo.com")
        smtp_pass = cfg.get("smtp_password", "__SMTP_PASSWORD__")
        with smtplib.SMTP(smtp_server, smtp_port, timeout=10) as s:
            s.starttls()
            s.login(smtp_user, smtp_pass)
            s.send_message(msg)
        print(f"  ✅ Email sent: {subject}")
        return True
    except Exception as e:
        print(f"  ❌ Email failed: {e}")
        return False


# ══════════════════════════════════════════════════════════════════════
#  CAPTCHA
# ══════════════════════════════════════════════════════════════════════

def capture_captcha(driver, captcha_el):
    SCREENSHOT_DIR.mkdir(parents=True, exist_ok=True)
    path = str(SCREENSHOT_DIR / f"captcha_{datetime.now().strftime('%H%M%S')}.png")
    driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", captcha_el)
    time.sleep(0.3)
    captcha_el.screenshot(path)
    return path


def solve_captcha(cfg, driver, captcha_el):
    img_path = capture_captcha(driver, captcha_el)
    print("  🚀 Solving CAPTCHA via NVIDIA Vision...")
    with open(img_path, "rb") as f:
        b64 = base64.b64encode(f.read()).decode("utf-8")
    try:
        resp = requests.post(
            "https://integrate.api.nvidia.com/v1/chat/completions",
            headers={"Authorization": f"Bearer {cfg['nvidia_api_key']}", "Content-Type": "application/json"},
            json={
                "model": "meta/llama-3.2-11b-vision-instruct",
                "messages": [
                    {"role": "system", "content": "Output only the CAPTCHA code. No other text."},
                    {"role": "user", "content": [
                        {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}},
                        {"type": "text", "text": "CAPTCHA text:"}
                    ]},
                ],
                "max_tokens": 10, "temperature": 0.2,
            },
            timeout=90,
        )
        if resp.status_code == 200:
            raw = resp.json()["choices"][0]["message"]["content"]
            matches = re.findall(r"[A-Za-z0-9]+", raw)
            text = matches[-1] if matches else ""
            if text and len(text) >= 3:
                print(f"  ✅ CAPTCHA solved: {text}")
                return text
        print(f"  ⚠️ NVIDIA result: {raw if 'raw' in dir() else resp.status_code}")
    except Exception as e:
        print(f"  ⚠️ NVIDIA CAPTCHA error: {e}")
    return ""


def detect_captcha(driver):
    for by, sel in [
        (By.ID, "CaptchaImage"),
        (By.CSS_SELECTOR, "img[src*='captcha'], img[src*='Captcha'], img.captcha-image"),
        (By.XPATH, "//img[contains(@src,'captcha') or contains(@src,'Captcha')]"),
    ]:
        try:
            el = driver.find_element(by, sel)
            if el.is_displayed():
                return el
        except NoSuchElementException:
            continue
    return None


# ══════════════════════════════════════════════════════════════════════
#  LLM (optional, for result analysis)
# ══════════════════════════════════════════════════════════════════════

def ask_llm(cfg, prompt, timeout=30):
    if not cfg.get("use_llm"):
        return None
    try:
        resp = requests.post(
            cfg["llm_url"],
            json={
                "model": cfg["llm_model"],
                "messages": [{"role": "user", "content": prompt}],
                "temperature": 0.1,
                "max_tokens": 300,
            },
            timeout=timeout,
        )
        data = resp.json()
        if "choices" in data and data["choices"]:
            return data["choices"][0]["message"]["content"]
    except Exception as e:
        print(f"  ⚠️ LLM: {e}")
    return None


def analyze_page_with_llm(cfg, text, url):
    if not cfg.get("use_llm"):
        return None
    prompt = f"""Given this page content from {url}, does it mention a tender/procurement matching this profile?
{PRODUCT_PROFILE}

Page content:
{text[:2000]}

Reply with a JSON: {{"match": true/false, "confidence": 0-100, "title": "", "ref": "", "deadline": "", "reason": ""}}"""
    result = ask_llm(cfg, prompt, timeout=30)
    if result:
        m = re.search(r"\{[\s\S]*?\}", result)
        if m:
            try:
                return json.loads(m.group(0))
            except json.JSONDecodeError:
                pass
    return None


# ══════════════════════════════════════════════════════════════════════
#  BROWSER
# ══════════════════════════════════════════════════════════════════════

def make_options(cfg):
    o = webdriver.ChromeOptions()
    if cfg.get("headless", True):
        o.add_argument("--headless=new")
    o.add_argument("--no-sandbox")
    o.add_argument("--disable-dev-shm-usage")
    o.add_argument("--window-size=1920,1080")
    o.add_argument("--disable-blink-features=AutomationControlled")
    o.add_experimental_option("excludeSwitches", ["enable-automation"])
    o.add_experimental_option("useAutomationExtension", False)
    o.add_argument("user-agent=Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                   "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36")
    return o


def create_driver(cfg):
    options = make_options(cfg)
    if HAS_UC:
        try:
            uco = uc.ChromeOptions()
            for a in options.arguments:
                uco.add_argument(a)
            return uc.Chrome(options=uco)
        except Exception as e:
            print(f"  ⚠️ uc unavailable: {e}")
    return webdriver.Chrome(options=options)


def extract_page_text(driver, max_len=3000):
    try:
        body = driver.find_element(By.TAG_NAME, "body")
        return body.text[:max_len]
    except Exception:
        return ""


def find_input(driver, keywords=("search", "q", "query", "email")):
    for kw in keywords:
        for by, sel in [
            (By.NAME, kw), (By.ID, kw),
            (By.CSS_SELECTOR, f"input[name*='{kw}']"),
            (By.CSS_SELECTOR, f"input[id*='{kw}']"),
            (By.CSS_SELECTOR, f"input[placeholder*='{kw}']"),
        ]:
            try:
                el = driver.find_element(by, sel)
                if el.is_displayed() and el.is_enabled():
                    return el
            except NoSuchElementException:
                continue
    return None


# ══════════════════════════════════════════════════════════════════════
#  TENDER DETECTION (keyword-based)
# ══════════════════════════════════════════════════════════════════════

TENDER_SIGNALS = {
    # Strong signals (tender identifiers, procurement terms with refs)
    "ref": r"\b\d{6}-\d{4}\b",  # EU TED ref format: 123456-2024
    "deadline": r"\b\d{1,2}\s+(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)\s+\d{4}\b",
    "budget": r"(?:eur|€|usd|\$)\s*[\d,]+[kkmb]?\b",
    "cpv": r"cpv[\s:-]*\d{8}",
    "solicitation": r"(?:solicitation|rfp|rfq|invitation\s+for\s+bid)\s+no",
}

TENDER_KEYWORDS = [
    "tender", "procurement", "bid", "opportunity", "rfp", "rfq", "solicitation",
    "antena", "antenna", "cellular", "das", "distributed antenna",
    "lte", "gsm", "signal amplification",
    "rf ", "radio frequency",
    "comunicazioni", "telecomunicazioni",
    "32260000", "45312300",
    "public safety", "emergency communication", "radio system",
]


def page_matches_tender(text):
    """Score page for tender relevance (0-100)."""
    text_lower = text.lower()
    score = 0
    n_results = text_lower.count("result") + text_lower.count("showing") + text_lower.count("page")

    # Penalize search result pages
    if n_results > 3:
        score -= 20

    # Check for strong tender signals
    for signal_name, pattern in TENDER_SIGNALS.items():
        if re.search(pattern, text, re.I):
            score += 25

    # Check keywords
    match_count = 0
    for kw in TENDER_KEYWORDS:
        if kw.lower() in text_lower:
            match_count += 1
    score += match_count * 8

    # Bonus for having multiple signals together
    if score >= 30:
        score += 10

    return max(0, min(100, score))


def extract_tenders_from_page(driver, url, label=""):
    """Extract potential tender listings from the page."""
    text = extract_page_text(driver, 5000)
    score = page_matches_tender(text)
    title = driver.title or url
    # Truncate title but keep meaningful info
    title_clean = title.replace("\n", " ").replace("\r", "").strip()[:80]
    return {
        "url": url,
        "title": f"{label}: {title_clean}" if label else title_clean,
        "score": score,
        "snippet": text[:500],
    }


# ══════════════════════════════════════════════════════════════════════
#  SITE SCANNER
# ══════════════════════════════════════════════════════════════════════

def scan_site_kw(cfg, site, driver, gmail):
    print(f"\n{'='*60}")
    print(f"  🌍 {site['name']} — {site['url']}")
    print(f"{'='*60}")

    results = []
    search_terms = site.get("search_terms", [])
    search_url_tmpl = site.get("search_url", "")
    use_api = site.get("use_api", False)

    for term in search_terms[:3]:
        print(f"\n  🔍 Searching: \"{term}\"")
        try:
            # Build search URL
            if search_url_tmpl:
                url = search_url_tmpl.replace("{query}", requests.utils.quote(term))
            else:
                url = site["url"]

            print(f"  📄 {url}")
            driver.get(url)
            time.sleep(5)

            # Handle CAPTCHA
            captcha_el = detect_captcha(driver)
            if captcha_el:
                code = solve_captcha(cfg, driver, captcha_el)
                if code:
                    inp = find_input(driver, keywords=("captcha", "CaptchaInputText"))
                    if inp:
                        inp.clear()
                        inp.send_keys(code)
                        time.sleep(1)

            # Extract result
            result = extract_tenders_from_page(driver, driver.current_url, site["name"])

            if use_api:
                # For API-based sites, also fetch the JSON directly
                try:
                    resp = requests.get(url, timeout=15,
                        headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"})
                    if resp.status_code == 200:
                        data = resp.json()
                        result["api_response"] = True
                        result["raw_count"] = len(data.get("_embedded", {}).get("results", [])) if isinstance(data, dict) else 0
                        print(f"  📊 API returned {result['raw_count']} results")
                except Exception as e:
                    print(f"  ⚠️ API fetch: {e}")

            if result["score"] >= 20:
                print(f"  ✅ Score: {result['score']}")
                results.append(result)
                SCREENSHOT_DIR.mkdir(parents=True, exist_ok=True)
                fname = f"match_{site['name']}_{term[:15]}_{datetime.now().strftime('%H%M%S')}.png"
                driver.save_screenshot(str(SCREENSHOT_DIR / fname))
            else:
                print(f"  ℹ️  Score: {result['score']}")

            # Follow tender-like links
            links = driver.find_elements(By.TAG_NAME, "a")
            for link in links[:20]:
                try:
                    href = link.get_attribute("href") or ""
                    text = link.text.strip()
                    if not text or not href or href.startswith("javascript"):
                        continue
                    lower = (text + href).lower()
                    if any(kw in lower for kw in ["tender", "procurement", "opportunity", "solicitation", "rfp"]):
                        link.click()
                        time.sleep(3)
                        r2 = extract_tenders_from_page(driver, driver.current_url)
                        if r2["score"] >= 15:
                            results.append(r2)
                        driver.back()
                        time.sleep(2)
                except StaleElementReferenceException:
                    continue
                except Exception:
                    continue

        except Exception as e:
            print(f"  ❌ Error: {e}")
            continue

    return results


# ══════════════════════════════════════════════════════════════════════
#  MAIN
# ══════════════════════════════════════════════════════════════════════

def run_scan_cycle(cfg, gmail):
    print(f"\n{'#'*60}")
    print(f"  🚀 Tender Bot Scan — {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    print(f"{'#'*60}")

    driver = create_driver(cfg)
    all_results = []

    try:
        for site in cfg.get("tender_sites", []):
            try:
                results = scan_site_kw(cfg, site, driver, gmail)
                all_results.extend(results)
            except Exception as e:
                print(f"  ❌ Error scanning {site['name']}: {e}")
                traceback.print_exc()
                continue
    finally:
        try:
            driver.quit()
        except Exception:
            pass

    # Save & send summary
    if all_results:
        with open(SUMMARY_FILE, "w") as f:
            json.dump(all_results, f, indent=2, default=str)

        body = f"Tender Bot — {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n"
        body += f"{'─'*50}\n"
        body += f"Potential matches: {len(all_results)}\n\n"
        for r in sorted(all_results, key=lambda x: x["score"], reverse=True):
            body += f"  [{r['score']}] {r['title'][:80]}\n"
            body += f"       {r['url']}\n"
            body += f"       {r['snippet'][:150]}\n\n"

    send_email(cfg, f"Tender Bot — {len(all_results)} matches" if all_results else "Tender Bot — No matches",
               body if all_results else f"No matches found on {datetime.now().strftime('%Y-%m-%d')}.")
    print(f"\n  {'✅' if all_results else 'ℹ️'} Summary sent: {len(all_results)} matches")

    return all_results


def main():
    parser = argparse.ArgumentParser(description="Tender Bot v2")
    parser.add_argument("--once", action="store_true", help="Run one scan")
    parser.add_argument("--test-email", action="store_true")
    parser.add_argument("--test-gmail", action="store_true")
    args = parser.parse_args()

    cfg = load_config()
    print(f"📋 Config: {len(cfg.get('tender_sites', []))} sites, headless={cfg.get('headless', True)}, llm={cfg.get('use_llm', False)}")

    if args.test_email:
        send_email(cfg, "Tender Bot — Test", "SMTP working.")
        return

    gmail = get_gmail_service()
    print(f"✅ Gmail: {cfg['gmail_account']}")

    if args.test_gmail:
        profile = gmail.users().getProfile(userId="me").execute()
        print(f"✅ Gmail profile: {profile.get('emailAddress')}")
        return

    if args.once:
        run_scan_cycle(cfg, gmail)
    else:
        print(f"🔄 Continuous — every {cfg['check_interval_minutes']} min")
        while True:
            run_scan_cycle(cfg, gmail)
            next_t = time.time() + cfg["check_interval_minutes"] * 60
            print(f"\n⏰ Next: {datetime.fromtimestamp(next_t).strftime('%H:%M:%S')}")
            print(f"💤 Sleeping {cfg['check_interval_minutes']} min...")
            time.sleep(cfg["check_interval_minutes"] * 60)


if __name__ == "__main__":
    main()
