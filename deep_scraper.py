#!/usr/bin/env python3
"""
Deep Tender Scraper — extracts full tender data + PDFs from TED (EU Tenders)
and sends rich email with attachments.
"""

import argparse
import base64
import email
import imghdr
import json
import os
import pathlib
import re
import smtplib
import ssl
import sys
import time
import traceback
from datetime import datetime, timezone
from email.mime.base import MIMEBase
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.utils import formatdate

import requests
from selenium import webdriver
from selenium.webdriver.chrome.service import Service
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC
from selenium.common.exceptions import TimeoutException, NoSuchElementException

# ── Paths ──────────────────────────────────────────────────────────────
BASE_DIR = pathlib.Path(__file__).parent.resolve()
TOKEN_PATH = BASE_DIR / "token.json"
CREDENTIALS_PATH = BASE_DIR / "credentials.json"
SCREENSHOT_DIR = BASE_DIR / "screenshots"
DOWNLOAD_DIR = BASE_DIR / "downloads"
DOCUMENTS_FILE = BASE_DIR / "tender_documents.json"

# ── SMTP / Email Config ────────────────────────────────────────────────
SMTP_CONFIG = {
    "server": "smtp-relay.brevo.com",
    "port": 587,
    "user": "ac645f001@smtp-brevo.com",
    "password": "__SMTP_PASSWORD__",
    "from_email": "dezoahr@gmail.com",
    "to_email": "zoharargaman@gmail.com",
}

NVIDIA_API_KEY = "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"

# ══════════════════════════════════════════════════════════════════════
#  TENDER TARGETS
# ══════════════════════════════════════════════════════════════════════

TENDER_TARGETS = [
    {
        "ref": "467443-2026",
        "name": "Poland - Hospital Cellular DAS - Poznan",
        "buyer": "Szpital Wojewodzki w Poznaniu",
        "country": "Poland",
        "deadline": "17 Jul 2026",
        "official_lang": "pl",
    },
    {
        "ref": "450016-2026",
        "name": "Italy - Sardegna Civil Protection Radio",
        "buyer": "Regione Autonoma della Sardegna",
        "country": "Italy",
        "deadline": "3 Aug 2026",
        "official_lang": "it",
    },
]


# ══════════════════════════════════════════════════════════════════════
#  DRIVER
# ══════════════════════════════════════════════════════════════════════

def create_driver(headless=True):
    options = webdriver.ChromeOptions()
    if headless:
        options.add_argument("--headless=new")
    options.add_argument("--no-sandbox")
    options.add_argument("--disable-dev-shm-usage")
    options.add_argument("--window-size=1920,1080")
    options.add_argument("--disable-blink-features=AutomationControlled")
    options.add_experimental_option("excludeSwitches", ["enable-automation"])
    options.add_experimental_option("useAutomationExtension", False)
    options.add_argument(
        "user-agent=Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36"
    )
    return webdriver.Chrome(options=options)


# ══════════════════════════════════════════════════════════════════════
#  GMAIL (for verification codes during sign-up)
# ══════════════════════════════════════════════════════════════════════

def get_gmail_service():
    from google.oauth2.credentials import Credentials
    from googleapiclient.discovery import build

    if not TOKEN_PATH.exists():
        raise RuntimeError(f"token.json not found at {TOKEN_PATH}")

    with open(TOKEN_PATH) as f:
        raw = json.load(f)
    with open(CREDENTIALS_PATH) as f:
        cd = json.load(f)
    key = cd.get("installed") or cd.get("web")

    if "access_token" in raw:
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
    else:
        token_data = raw

    creds = Credentials.from_authorized_user_info(token_data)
    if creds.expired:
        from google.auth.transport.requests import Request
        print("  🔄 Refreshing Gmail token...")
        creds.refresh(Request())

    return build("gmail", "v1", credentials=creds)


def poll_gmail_code(gmail, query="is:unread", timeout=120, interval=10):
    """Wait for a verification code email and return the code or link."""
    for _ in range(timeout // interval):
        try:
            res = gmail.users().messages().list(userId="me", q=query, maxResults=3).execute()
            for msg in res.get("messages", []):
                md = gmail.users().messages().get(userId="me", id=msg["id"]).execute()
                snippet = md.get("snippet", "")
                code = re.search(r"\b\d{4,8}\b", snippet)
                if code:
                    gmail.users().messages().batchModify(
                        userId="me", body={"ids": [msg["id"]], "removeLabelIds": ["UNREAD"]}
                    ).execute()
                    return ("code", code.group(0))
                link = re.search(r"https?://\S+", snippet)
                if link:
                    gmail.users().messages().batchModify(
                        userId="me", body={"ids": [msg["id"]], "removeLabelIds": ["UNREAD"]}
                    ).execute()
                    return ("link", link.group(0))
        except Exception:
            pass
        print(f"  ⏳ Waiting for email... ({_ + 1}/{timeout // interval})")
        time.sleep(interval)
    return (None, None)


# ══════════════════════════════════════════════════════════════════════
#  TED SCRAPER
# ══════════════════════════════════════════════════════════════════════

def extract_ted_tender(tender_target, driver):
    """
    Visit a TED tender page, extract structured data, download PDF.
    Returns a dict with all tender info.
    """
    ref = tender_target["ref"]
    name = tender_target["name"]
    url = f"https://ted.europa.eu/en/notice/-/detail/{ref}"
    print(f"\n{'='*60}")
    print(f"  📋 Extracting: {ref} — {name}")
    print(f"{'='*60}")

    driver.get(url)
    time.sleep(4)

    # Click "Accept all cookies" if present
    try:
        accept = driver.find_element(By.XPATH, "//button[contains(text(),'Accept all cookies')]")
        accept.click()
        time.sleep(1)
    except NoSuchElementException:
        pass

    # Extract structured sections from the page
    tender = {
        "ref": ref,
        "name": name,
        "url": url,
        "buyer": tender_target.get("buyer", ""),
        "country": tender_target.get("country", ""),
        "deadline": tender_target.get("deadline", ""),
        "extracted_at": datetime.now().isoformat(),
        "sections": {},
        "documents": [],
    }

    # Extract visible text - the page has structured sections
    body = driver.find_element(By.TAG_NAME, "body")
    text = body.text

    # Extract structured info using regex
    patterns = {
        "title": r"(?:Poland|Italy):\s*(.+?)(?:\n|$)",
        "description": r"Description:\s*(.+?)(?:\n\s*\n|\n\S)",
        "estimated_value": r"Estimated value[^:]*:\s*([\d\s,.EUR]+)",
        "deadline_raw": r"Deadline for receipt of tenders:\s*([^\n]+)",
        "type_of_procedure": r"Type of procedure:\s*([^\n]+)",
        "cpv": r"Main classification \(cpv\):\s*([^\n]+)",
        "buyer_name": r"Official name:\s*([^\n]+)",
        "buyer_email": r"Email:\s*([^\n<]+)",
        "nuts": r"Country subdivision\s*\(NUTS\):\s*([^\n]+)",
    }

    for key, pattern in patterns.items():
        match = re.search(pattern, text)
        if match:
            tender[key] = match.group(1).strip()
            print(f"  {key}: {tender[key][:80]}")

    # Try to extract the full section texts
    sections = {}
    current_section = None
    for line in text.split("\n"):
        line = line.strip()
        if not line:
            continue
        if re.match(r"^\d+\.\d+\.?\d*\s", line):
            current_section = line[:80]
            sections[current_section] = line
        elif current_section and len(line) > 20:
            sections[current_section] = sections.get(current_section, "") + "\n" + line

    for sec_name, sec_text in sections.items():
        tender["sections"][sec_name] = sec_text[:500]

    # Download the signed PDF via Selenium (browser handles WAF)
    for lang in [tender_target.get("official_lang", "en"), "en"]:
        if lang == "en" and len(tender.get("documents", [])) > 0:
            continue  # Skip EN if we already got PL (they're the same content)
        pdf_url = f"https://ted.europa.eu/{lang}/notice/{ref}/pdf"
        pdf_path = str(DOWNLOAD_DIR / f"{ref}_{lang}.pdf")

        print(f"\n  📥 Downloading PDF ({lang}): {pdf_url}")
        try:
            # Navigate current tab directly
            current_url = driver.current_url
            driver.get(pdf_url)
            time.sleep(5)

            # Use Chrome's print-to-PDF CDP command
            pdf_data = driver.execute_cdp_cmd("Page.printToPDF", {
                "printBackground": True,
                "paperWidth": 8.27,
                "paperHeight": 11.69,
                "marginTop": 0.4,
                "marginBottom": 0.4,
            })
            pdf_bytes = base64.b64decode(pdf_data["data"])
            if len(pdf_bytes) > 5000:
                with open(pdf_path, "wb") as f:
                    f.write(pdf_bytes)
                tender["documents"].append({
                    "type": "page_pdf",
                    "lang": lang,
                    "url": pdf_url,
                    "path": pdf_path,
                    "size": len(pdf_bytes),
                })
                print(f"  ✅ PDF saved: {pdf_path} ({len(pdf_bytes)} bytes)")
            else:
                print(f"  ⚠️ PDF too small: {len(pdf_bytes)} bytes")

            # Navigate back to tender page
            driver.get(current_url)
            time.sleep(2)

        except Exception as e:
            print(f"  ⚠️ PDF download ({lang}): {e}")
            # Try to restore navigation
            try:
                driver.get(current_url)
                time.sleep(2)
            except Exception:
                pass

    # Save screenshot
    SCREENSHOT_DIR.mkdir(parents=True, exist_ok=True)
    screenshot_path = str(SCREENSHOT_DIR / f"ted_{ref}.png")
    driver.save_screenshot(screenshot_path)
    tender["screenshot"] = screenshot_path

    return tender


# ══════════════════════════════════════════════════════════════════════
#  SIGN-UP FLOW (for portals that require registration)
# ══════════════════════════════════════════════════════════════════════

def signup_and_get_documents(tender_target, driver, gmail):
    """
    Attempt to sign up on the national portal and download tender documents.
    Returns list of downloaded document paths.
    """
    ref = tender_target["ref"]
    portal_urls = {
        "467443-2026": "https://ezamowienia.gov.pl",  # Polish procurement portal
        "450016-2026": "https://sardegnacat.regione.sardegna.it",
    }

    portal = portal_urls.get(ref)
    if not portal:
        print(f"  ℹ️ No portal configured for {ref}")
        return []

    print(f"\n  🔐 Attempting sign-up on {portal}...")
    documents = []

    try:
        driver.get(portal)
        time.sleep(3)

        # Check for registration/sign-up link
        for keyword in ["register", "sign up", "zarejestruj", "rejestracja", "registrazione", "create account"]:
            try:
                link = driver.find_element(By.XPATH, f"//*[contains(text(), '{keyword}')]")
                if link.is_displayed():
                    link.click()
                    print(f"  📝 Clicked: {keyword}")
                    time.sleep(3)
                    break
            except NoSuchElementException:
                continue

        # Fill registration form with dezoahr@gmail.com
        email_input = None
        for selector in [
            (By.CSS_SELECTOR, "input[type='email']"),
            (By.NAME, "email"),
            (By.ID, "email"),
            (By.NAME, "Email"),
            (By.ID, "Email"),
            (By.CSS_SELECTOR, "input[name*='mail']"),
        ]:
            try:
                email_input = driver.find_element(*selector)
                if email_input.is_displayed():
                    break
            except NoSuchElementException:
                continue

        if email_input:
            email_input.clear()
            email_input.send_keys("dezoahr@gmail.com")
            print(f"  📧 Filled email: dezoahr@gmail.com")

            # Submit the form
            try:
                submit = driver.find_element(By.XPATH,
                    "//button[@type='submit'] | //input[@type='submit'] | //button[contains(text(),'Register')] | //button[contains(text(),'Submit')]")
                submit.click()
                print(f"  ✅ Submitted registration")
                time.sleep(3)

                # Poll Gmail for verification code
                kind, value = poll_gmail_code(gmail, query="is:unread " + portal.split("//")[1].split("/")[0])
                if kind == "code":
                    print(f"  ✅ Got verification code: {value}")
                    code_input = None
                    for sel in [(By.NAME, "code"), (By.ID, "code"), (By.NAME, "Code"),
                                 (By.ID, "Code"), (By.CSS_SELECTOR, "input[name*='code']"),
                                 (By.CSS_SELECTOR, "input[name*='Code']")]:
                        try:
                            code_input = driver.find_element(*sel)
                            if code_input.is_displayed():
                                break
                        except NoSuchElementException:
                            continue
                    if code_input:
                        code_input.send_keys(value)
                        time.sleep(1)
                        try:
                            driver.find_element(By.XPATH, "//button[@type='submit']").click()
                            print(f"  ✅ Verification submitted")
                            time.sleep(3)
                        except NoSuchElementException:
                            pass
                elif kind == "link":
                    print(f"  ✅ Got verification link: {value[:60]}...")
                    driver.get(value)
                    time.sleep(3)
            except NoSuchElementException:
                print(f"  ⚠️ Could not find submit button")
        else:
            print(f"  ℹ️ No email input found — portal may already be accessible")

        # After login, look for tender documents
        # Try navigating to the tender page
        time.sleep(2)

        # Look for document download links
        links = driver.find_elements(By.TAG_NAME, "a")
        for link in links:
            try:
                href = link.get_attribute("href") or ""
                text = link.text.strip().lower()
                if any(ext in href for ext in [".pdf", ".doc", ".docx", ".xls", ".xlsx", ".zip", ".rft"]):
                    if any(kw in text for kw in ["spec", "document", "siod", "dokument", "allegato",
                                                  "bando", "disciplinare", "capitolato"]):
                        print(f"  📄 Found document: {text}")
                        doc_resp = requests.get(href, timeout=30,
                            headers={"User-Agent": "Mozilla/5.0"})
                        if doc_resp.status_code == 200 and len(doc_resp.content) > 1000:
                            ext = href.split(".")[-1][:5]
                            fname = f"{ref}_{len(documents)}.{ext}"
                            fpath = str(DOWNLOAD_DIR / fname)
                            with open(fpath, "wb") as f:
                                f.write(doc_resp.content)
                            documents.append({"path": fpath, "url": href, "name": text, "size": len(doc_resp.content)})
                            print(f"  ✅ Downloaded: {fpath}")
            except Exception:
                continue

    except Exception as e:
        print(f"  ⚠️ Sign-up flow error: {e}")

    return documents


# ══════════════════════════════════════════════════════════════════════
#  RICH EMAIL
# ══════════════════════════════════════════════════════════════════════

def build_html_email(tender):
    """Build a rich HTML email body for a tender."""
    sections_html = ""
    for sec_title, sec_text in tender.get("sections", {}).items():
        sections_html += f"<tr><td colspan='2' style='padding:8px;background:#f5f5f5;font-weight:bold'>{sec_title}</td></tr>"
        sections_html += f"<tr><td colspan='2' style='padding:8px;white-space:pre-wrap'>{sec_text}</td></tr>"

    docs_list = ""
    for doc in tender.get("documents", []):
        docs_list += f"<li>{doc.get('lang', '?')} signed PDF ({doc.get('size', 0)//1024}KB)</li>"

    html = f"""<!DOCTYPE html>
<html>
<head><meta charset='utf-8'></head>
<body style='font-family:Arial,sans-serif;color:#333;max-width:800px'>
  <div style='background:#1a5276;color:white;padding:20px;border-radius:8px 8px 0 0'>
    <h2 style='margin:0'>🏆 {tender.get('name', 'Tender Match')}</h2>
    <p style='margin:5px 0 0;opacity:0.9'>Ref: {tender.get('ref', '')} | {tender.get('country', '')}</p>
  </div>

  <div style='border:1px solid #ddd;border-top:0;padding:20px;border-radius:0 0 8px 8px'>
    <table style='width:100%;border-collapse:collapse'>
      <tr><td style='padding:6px;font-weight:bold;width:200px'>Reference</td><td style='padding:6px'>{tender.get('ref', '')}</td></tr>
      <tr style='background:#f9f9f9'><td style='padding:6px;font-weight:bold'>Deadline</td><td style='padding:6px'><b>{tender.get('deadline', '')}</b></td></tr>
      <tr><td style='padding:6px;font-weight:bold'>Buyer</td><td style='padding:6px'>{tender.get('buyer_name', tender.get('buyer', ''))}</td></tr>
      <tr style='background:#f9f9f9'><td style='padding:6px;font-weight:bold'>Email</td><td style='padding:6px'>{tender.get('buyer_email', '')}</td></tr>
      <tr><td style='padding:6px;font-weight:bold'>Est. Value</td><td style='padding:6px'>{tender.get('estimated_value', 'N/A')}</td></tr>
      <tr style='background:#f9f9f9'><td style='padding:6px;font-weight:bold'>CPV</td><td style='padding:6px'>{tender.get('cpv', '')}</td></tr>
      <tr><td style='padding:6px;font-weight:bold'>Procedure</td><td style='padding:6px'>{tender.get('type_of_procedure', '')}</td></tr>
      <tr style='background:#f9f9f9'><td style='padding:6px;font-weight:bold'>TED URL</td><td style='padding:6px'><a href='{tender.get('url', '')}'>{tender.get('url', '')}</a></td></tr>
      <tr><td style='padding:6px;font-weight:bold'>Description</td><td style='padding:6px'>{tender.get('description', '')[:500]}</td></tr>
    </table>

    <h3 style='margin-top:20px'>📄 Documents</h3>
    <ul>{docs_list}</ul>

    {f"<h3>📋 Sections</h3><table style='width:100%;border-collapse:collapse'>{sections_html}</table>" if sections_html else ""}

    <p style='margin-top:20px;font-size:12px;color:#999'>
      Extracted by Tender Bot at {tender.get('extracted_at', '')}
    </p>
  </div>
</body>
</html>"""
    return html


def email_tender(tender):
    """Send rich HTML email with PDF attachments."""
    DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)

    msg = MIMEMultipart("mixed")
    msg["Subject"] = f"🏆 Tender Match: {tender['ref']} — {tender['name'][:50]}"
    msg["From"] = f"Tender Bot <{SMTP_CONFIG['from_email']}>"
    msg["To"] = SMTP_CONFIG["to_email"]
    msg["Date"] = formatdate()

    # HTML body
    html = build_html_email(tender)
    msg.attach(MIMEText(html, "html"))

    # Attach PDFs
    for doc in tender.get("documents", []):
        doc_path = doc.get("path", "")
        if os.path.exists(doc_path) and os.path.getsize(doc_path) > 1000:
            with open(doc_path, "rb") as f:
                part = MIMEBase("application", "octet-stream")
                part.set_payload(f.read())
                email.encoders.encode_base64(part)
                fname = f"{tender['ref']}_{doc['lang']}.pdf"
                part.add_header("Content-Disposition", f'attachment; filename="{fname}"')
                msg.attach(part)
                print(f"  📎 Attached: {fname}")

    # Attach screenshot
    screenshot = tender.get("screenshot", "")
    if screenshot and os.path.exists(screenshot):
        with open(screenshot, "rb") as f:
            part = MIMEBase("image", "png")
            part.set_payload(f.read())
            email.encoders.encode_base64(part)
            part.add_header("Content-Disposition", f'attachment; filename="screenshot_{tender["ref"]}.png"')
            msg.attach(part)

    # Send
    try:
        with smtplib.SMTP(SMTP_CONFIG["server"], SMTP_CONFIG["port"], timeout=15) as s:
            s.starttls()
            s.login(SMTP_CONFIG["user"], SMTP_CONFIG["password"])
            s.send_message(msg)
        print(f"\n  ✅ Email sent to {SMTP_CONFIG['to_email']}")
        return True
    except Exception as e:
        print(f"\n  ❌ Email send failed: {e}")
        return False


# ══════════════════════════════════════════════════════════════════════
#  MAIN
# ══════════════════════════════════════════════════════════════════════

def main():
    parser = argparse.ArgumentParser(description="Deep Tender Scraper")
    parser.add_argument("--refs", nargs="+", help="Specific TED refs to scrape (default: all)")
    parser.add_argument("--no-email", action="store_true", help="Skip email sending")
    parser.add_argument("--no-signup", action="store_true", help="Skip portal sign-up")
    parser.add_argument("--visible", action="store_true", help="Show browser (not headless)")
    args = parser.parse_args()

    DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)
    SCREENSHOT_DIR.mkdir(parents=True, exist_ok=True)

    # Filter targets
    targets = TENDER_TARGETS
    if args.refs:
        targets = [t for t in targets if t["ref"] in args.refs]

    if not targets:
        print("No matching targets found")
        sys.exit(1)

    print(f"🚀 Deep Tender Scraper — {len(targets)} target(s)")
    print(f"{'='*60}")

    # Init Gmail for verification code polling
    gmail = None
    try:
        gmail = get_gmail_service()
        print(f"✅ Gmail connected")
    except Exception as e:
        print(f"⚠️ Gmail not available: {e}")

    driver = create_driver(headless=not args.visible)
    all_tenders = []

    try:
        for target in targets:
            try:
                # 1. Extract from TED
                tender = extract_ted_tender(target, driver)
                all_tenders.append(tender)

                # 2. Sign up on national portal
                if not args.no_signup and gmail:
                    docs = signup_and_get_documents(target, driver, gmail)
                    if docs:
                        tender["portal_documents"] = docs
                        for d in docs:
                            print(f"  📄 Portal doc: {d['name']} ({d['size']//1024}KB)")

            except Exception as e:
                print(f"  ❌ Failed: {e}")
                traceback.print_exc()
                continue
    finally:
        try:
            driver.quit()
        except Exception:
            pass

    # Save all data
    with open(DOCUMENTS_FILE, "w") as f:
        json.dump(all_tenders, f, indent=2, default=str)
    print(f"\n📁 Saved: {DOCUMENTS_FILE}")

    # Email each tender
    if not args.no_email:
        for tender in all_tenders:
            email_tender(tender)

    print(f"\n{'='*60}")
    print(f"✅ Done — {len(all_tenders)} tenders processed")
    print(f"{'='*60}")


if __name__ == "__main__":
    main()
