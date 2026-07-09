#!/usr/bin/env python3
"""
Autonomous Tender Agent — discovers contractors, fills contact forms,
drafts context-aware messages, signs up on portals, and sends everything.
"""

import argparse
import json
import mimetypes
import os
import pathlib
import re
import smtplib
import ssl
import sys
import time
import traceback
import urllib.parse
from datetime import datetime
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.mime.base import MIMEBase
from email.utils import formatdate
from email import encoders

import requests
from selenium import webdriver
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait, Select
from selenium.webdriver.support import expected_conditions as EC
from selenium.common.exceptions import (
    TimeoutException, NoSuchElementException, ElementNotInteractableException,
    ElementClickInterceptedException,
)

import linkedin_agent

BASE_DIR = pathlib.Path(__file__).parent.resolve()
TOKEN_PATH = BASE_DIR / "token.json"
CREDENTIALS_PATH = BASE_DIR / "credentials.json"
STATE_PATH = BASE_DIR / "tender_agent_state.json"
OKF_PATH = BASE_DIR / "tender_bot.md"
URBAN_SLIDES_PATH = BASE_DIR / "Marketing Material" / "VEGA Urban Slides.pdf"
LINKEDIN_STATE_PATH = BASE_DIR / "linkedin_state.json"
LINKEDIN_DISCOVERED_PATH = BASE_DIR / "linkedin_discovered.json"

SMTP_CONFIG = {
    "server": os.environ.get("SMTP_SERVER", "smtp-relay.brevo.com"),
    "port": int(os.environ.get("SMTP_PORT", "587")),
    "user": os.environ.get("SMTP_USER", ""),
    "password": os.environ.get("SMTP_PASSWORD", ""),
    "from_email": os.environ.get("SMTP_FROM", "dezoahr@gmail.com"),
    "to_email": os.environ.get("SMTP_TO", "zoharargaman@gmail.com"),
}
if not SMTP_CONFIG["password"]:
    try:
        env_path = BASE_DIR / ".env"
        if env_path.exists():
            for line in env_path.read_text().splitlines():
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    os.environ.setdefault(k.strip(), v.strip())
            SMTP_CONFIG.update({
                "user": os.environ.get("SMTP_USER", ""),
                "password": os.environ.get("SMTP_PASSWORD", ""),
            })
    except Exception:
        pass

# ── State persistence (dedup) ──

def load_state():
    if STATE_PATH.exists():
        with open(STATE_PATH) as f:
            return json.load(f)
    return {"processed_refs": [], "sent_emails": []}

def save_state(state):
    with open(STATE_PATH, "w") as f:
        json.dump(state, f, indent=2)

def mark_ref_processed(ref):
    s = load_state()
    if ref not in s["processed_refs"]:
        s["processed_refs"].append(ref)
    save_state(s)

def mark_email_sent(email):
    s = load_state()
    if email not in s["sent_emails"]:
        s["sent_emails"].append(email)
    save_state(s)

def is_ref_processed(ref):
    return ref in load_state()["processed_refs"]

def is_email_sent(email):
    return email.lower() in [e.lower() for e in load_state()["sent_emails"]]

# ── OKF state (tender_bot.md) ──

OKF_DB_PATH = BASE_DIR / "tender_agent_okf.json"

def rebuild_okf_db():
    """Parse tender_bot.md -> JSON lookup for fast dedup."""
    db = {"sent_emails": {}, "last_run": None}
    if not OKF_PATH.exists():
        return db
    text = OKF_PATH.read_text()
    for m in re.finditer(r'### \[DRAFT SENT\] (.+?)\n.*?\*\*Emails:\*\* `([^`]+)`', text, re.DOTALL):
        company = m.group(1).strip()
        email = m.group(2).strip()
        if email and email != "None":
            db["sent_emails"][email.lower()] = company
    run = re.search(r'\*\*Date:\*\*\s*(.+)', text)
    if run:
        db["last_run"] = run.group(1).strip()
    return db

def is_okf_email_sent(email):
    db = rebuild_okf_db()
    return email.lower() in db["sent_emails"]

def log_okf_send(company_name, email, timestamp, tender_tag, notes=""):
    entry = (
        f"\n### [DRAFT SENT] {company_name}\n"
        f"- **Emails:** `{email}`\n"
        f"  - *Timestamp:* {timestamp}\n"
        f"- **Associated Tender:** {tender_tag}\n"
        f"- **Notes:** {notes}\n"
    )
    with open(OKF_PATH, "a") as f:
        f.write(entry)
    # Keep JSON sync for fast reads
    db = rebuild_okf_db()
    db["sent_emails"][email.lower()] = company_name

# ── ──

# ── LinkedIn state ──

def load_linkedin_state():
    if LINKEDIN_STATE_PATH.exists():
        return json.loads(LINKEDIN_STATE_PATH.read_text())
    return {"connections_sent_today": 0, "profiles_viewed_today": 0, "date": datetime.now().strftime("%Y-%m-%d")}


def save_linkedin_state(state):
    LINKEDIN_STATE_PATH.write_text(json.dumps(state, indent=2))


def mark_linkedin_discovered(ref, company_name, people):
    db = {}
    if LINKEDIN_DISCOVERED_PATH.exists():
        db = json.loads(LINKEDIN_DISCOVERED_PATH.read_text())
    key = f"{ref}::{company_name}"
    db[key] = {"ref": ref, "company": company_name, "people": people, "timestamp": datetime.now().isoformat()}
    LINKEDIN_DISCOVERED_PATH.write_text(json.dumps(db, indent=2))


def is_linkedin_discovered(ref, company_name):
    if not LINKEDIN_DISCOVERED_PATH.exists():
        return False
    db = json.loads(LINKEDIN_DISCOVERED_PATH.read_text())
    return f"{ref}::{company_name}" in db


def log_okf_linkedin(ref, company_name, person_name, action, detail=""):
    """Log LinkedIn action to OKF: [LINKEDIN_SEARCHED], [LINKEDIN_CONNECTION_SENT], [LINKEDIN_DM_SENT]"""
    entry = (
        f"\n### [{action}] {company_name}\n"
        f"- **Tender:** {ref}\n"
        f"- **Person:** {person_name}\n"
        f"- **Detail:** {detail}\n"
        f"- **Timestamp:** {datetime.now().strftime('%Y-%m-%d %H:%M')}\n"
    )
    with open(OKF_PATH, "a") as f:
        f.write(entry)


# ── ──

NVIDIA_API_KEY = os.environ.get("NVIDIA_API_KEY", "")
SENDER_INFO = {
    "name": "Zohar Argaman",
    "company": "Comarcom",
    "title": "",
    "email": "zohar.a@comarcom.com",
    "phone": "",
    "website": "www.comarcom.com",
    "city": "",
    "country": "",
}

FIELD_MAPPINGS = {
    "name":  ["name", "full name", "imi", "imie", "first name", "nome", "nombre", "your name", "firstname", "forename"],
    "last_name": ["last name", "surname", "nazwisko", "cognome", "apellido", "lastname"],
    "email": ["email", "e-mail", "mail", "adres email", "indirizzo email", "correo", "e-pasts"],
    "phone": ["phone", "telefon", "telephone", "tel", "telefono", "numer telefonu"],
    "company": ["company", "firma", "company name", "nazwa firmy", "azienda", "empresa", "organization", "societ"],
    "message": ["message", "wiadomo", "messaggio", "mensaje", "your message", "content", "tre"],
    "subject": ["subject", "temat", "oggetto", "asunto", "topic", "betreff"],
    "website": ["website", "www", "web", "strona www", "sito web"],
    "country": ["country", "kraj", "paese", "pas", "nation"],
    "city": ["city", "miasto", "citt", "ciudad", "town", "miejscowo"],
    "terms": ["terms", "regulamin", "accept", "agree", "zgoda", "consenso", "accepted", "privacy"],
    "submit": ["submit", "send", "wy", "wyslij", "invia", "enviar", "send message", "contact us"],
}

TENDER_KNOWLEDGE = {
    "467443-2026": {
        "name": "Poland - Hospital Cellular DAS - Poznan",
        "buyer": "Szpital Wojewodzki w Poznaniu",
        "buyer_email": "dzp@lutycka.pl",
        "country": "Poland",
        "deadline": "17 Jul 2026",
        "url": "https://ted.europa.eu/en/notice/-/detail/467443-2026",
        "cpv": "32260000",
        "description": "Multi-operator DAS (Distributed Antenna System) for hospital cellular coverage design and installation",
        "contractors": [
            {"name": "Emitel S.A.", "website": "https://emitel.pl", "email": "sekretariat@emitel.pl",
             "relevance": "Poland's largest telecom infrastructure operator"},
            {"name": "MTM Telecom", "website": "https://mtmtelecom.pl", "email": "info@mtmtelecom.pl",
             "relevance": "Specializes in DAS installation"},
            {"name": "Cellnex Poland (Remer)", "website": "https://www.cellnex.com/pl-pl", "email": None,
             "relevance": "European DAS leader with Polish subsidiary"},
            {"name": "NetworkS!", "website": "https://networks.pl", "email": None,
             "relevance": "T-Mobile/Orange JV for shared infrastructure"},
            {"name": "Fonon Tech", "website": "https://fonontech.com", "email": None,
             "relevance": "Polish telecom integrator"},
        ],
        "portal": {"name": "e-propublico.pl", "url": "https://e-propublico.pl/Account/SignUp", "has_recaptcha": True},
    },
    "450016-2026": {
        "name": "Italy - Sardegna Civil Protection Radio",
        "buyer": "Regione Autonoma della Sardegna",
        "buyer_email": "pres.crc.ras@pec.regione.sardegna.it",
        "country": "Italy",
        "deadline": "3 Aug 2026",
        "url": "https://ted.europa.eu/en/notice/-/detail/450016-2026",
        "cpv": "32344210",
        "description": "Radio equipment framework agreement for civil protection in Sardinia",
        "contractors": [
            {"name": "Cellnex Italia", "website": "https://www.cellnex.com/it-it", "email": None,
             "relevance": "Italian DAS/infrastructure leader"},
            {"name": "EI Towers", "website": "https://www.eitowers.it", "email": None,
             "relevance": "Italian broadcast/telecom tower operator"},
            {"name": "Rai Way", "website": "https://www.raiway.it", "email": None,
             "relevance": "Italian broadcast infrastructure"},
            {"name": "Open Fiber", "website": "https://www.openfiber.it", "email": None,
             "relevance": "Italian fiber/telecom infrastructure"},
        ],
        "portal": {"name": "SardegnaCat", "url": "https://sardegnacat.regione.sardegna.it", "has_recaptcha": True},
    },
}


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
    driver = webdriver.Chrome(options=options)
    driver.execute_script("Object.defineProperty(navigator, 'webdriver', {get: () => undefined})")
    return driver


def get_gmail_service():
    from google.oauth2.credentials import Credentials
    from googleapiclient.discovery import build
    from datetime import timezone
    if not TOKEN_PATH.exists():
        raise RuntimeError("token.json not found")
    with open(TOKEN_PATH) as f:
        raw = json.load(f)
    with open(CREDENTIALS_PATH) as f:
        cd = json.load(f)
    if "expiry" in raw:
        token_data = raw
    else:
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
    creds = Credentials.from_authorized_user_info(token_data)
    if creds.expired:
        from google.auth.transport.requests import Request
        print("  \U0001f504 Refreshing Gmail token...")
        creds.refresh(Request())
    return build("gmail", "v1", credentials=creds)


def poll_gmail_code(gmail, query="is:unread", timeout=120, interval=10):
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
        print(f"  \u23f3 Waiting for email... ({_ + 1}/{timeout // interval})")
        time.sleep(interval)
    return (None, None)


def send_email_raw(subject, body_html, to_email=None, attachment_path=None):
    to = to_email or SMTP_CONFIG["to_email"]
    cc_email = "zohar.a@comarcom.com" if to != SMTP_CONFIG["to_email"] and to != "zohar.a@comarcom.com" else None

    msg = MIMEMultipart("mixed")
    msg["Subject"] = subject
    msg["From"] = f"Zohar Argaman <{SMTP_CONFIG['from_email']}>"
    msg["To"] = to
    msg["Reply-To"] = "zohar.a@comarcom.com"
    if cc_email:
        msg["Cc"] = cc_email
    msg["Date"] = formatdate()

    alt = MIMEMultipart("alternative")
    alt.attach(MIMEText(re.sub(r"<[^>]+>", "", body_html).strip(), "plain", "utf-8"))
    alt.attach(MIMEText(body_html, "html", "utf-8"))
    msg.attach(alt)

    if attachment_path and os.path.exists(attachment_path):
        try:
            with open(attachment_path, "rb") as f:
                part = MIMEBase("application", "octet-stream")
                part.set_payload(f.read())
            encoders.encode_base64(part)
            filename = os.path.basename(attachment_path)
            part.add_header("Content-Disposition", f'attachment; filename="{filename}"')
            msg.attach(part)
        except Exception as e:
            print(f"  \u26a0\ufe0f Attachment failed: {e}")

    recipients = [to]
    if cc_email:
        recipients.append(cc_email)
    try:
        with smtplib.SMTP(SMTP_CONFIG["server"], SMTP_CONFIG["port"], timeout=15) as s:
            s.starttls()
            s.login(SMTP_CONFIG["user"], SMTP_CONFIG["password"])
            s.send_message(msg)
        print(f"  \u2705 Sent email to {to}" + (f" (cc: {cc_email})" if cc_email else ""))
        return True
    except Exception as e:
        print(f"  \u274c Email send failed: {e}")
        return False


# ══════════════════════════════════════════════════════════════════════
#  DISCOVERY
# ══════════════════════════════════════════════════════════════════════

def get_tender_info(ref):
    info = TENDER_KNOWLEDGE.get(ref)
    if info:
        return info
    return {"ref": ref, "contractors": [], "portal": None}


def discover_contractors(tender_info):
    contractors = tender_info.get("contractors", [])
    if contractors:
        print(f"  \U0001f4cb {len(contractors)} known contractor(s)")
    else:
        print(f"  \U0001f50d Searching for contractors...")
    return contractors


# ══════════════════════════════════════════════════════════════════════
#  CONTACT FORM NAVIGATION
# ══════════════════════════════════════════════════════════════════════

def find_contact_page(driver, base_url):
    contact_kw = ["contact", "kontakt", "contattaci", "contacto", "contact us",
                   "get in touch", "support", "help", "write to us", "napisz do nas",
                   "say hello", "reach us", "lavora", "collabora", "partner",
                   "join us", "career", "kariera", "become a partner"]
    form_kw = ["contact", "kontakt", "contattaci", "send us", "write to us",
                "napisz", "form", "message", "email us", "invia", "richiesta",
                "request", "support", "help"]

    try:
        driver.get(base_url)
        time.sleep(4)

        # Look for contact links in nav/footer first
        for selector in ["nav a", "footer a", ".menu a", ".nav a",
                          "a[href*='contact']", "a[href*='kontakt']",
                          "a[href*='contattaci']", "a[href*='support']",
                          "a[href*='help']", "a[href*='lavora']",
                          "a[href*='partner']", "a[href*='collabora']"]:
            for a in driver.find_elements(By.CSS_SELECTOR, selector):
                href = (a.get_attribute("href") or "").lower()
                txt = a.text.strip().lower()
                if any(k in href or k in txt for k in contact_kw):
                    try:
                        driver.get(a.get_attribute("href"))
                        time.sleep(3)
                        return True
                    except Exception:
                        continue

        # Try common paths
        for path in ["/contact", "/contact-us", "/kontakt", "/contattaci",
                      "/contacto", "/support", "/help", "/chisiamo",
                      "/about", "/about-us", "/lavora-con-noi",
                      "/collabora", "/partner", "/become-partner"]:
            full = urllib.parse.urljoin(base_url, path)
            if full.startswith(("http://", "https://")):
                try:
                    driver.get(full)
                    time.sleep(3)
                    return True
                except Exception:
                    continue

        # Check current page for forms
        for f in driver.find_elements(By.TAG_NAME, "form"):
            if any(k in f.text.lower() for k in form_kw):
                return True

        return False
    except Exception as e:
        print(f"  \u26a0\ufe0f Navigation: {e}")
        return False


def detect_recaptcha(driver):
    for sel in ["iframe[src*='recaptcha']", "iframe[src*='google.com/recaptcha']",
                 "div.g-recaptcha", "div[class*='recaptcha']",
                 "script[src*='recaptcha']", ".h-captcha", "div[class*='h-captcha']"]:
        if driver.find_elements(By.CSS_SELECTOR, sel):
            return True
    if "recaptcha" in driver.page_source.lower() or "hcaptcha" in driver.page_source.lower():
        return True
    return False


# ══════════════════════════════════════════════════════════════════════
#  FORM ANALYSIS
# ══════════════════════════════════════════════════════════════════════

def find_forms(driver):
    forms = driver.find_elements(By.TAG_NAME, "form")
    if not forms:
        for sel in ["div.contact-form", "div[class*='contact']", "div[class*='form']",
                      "section.contact", "section[class*='contact']", "#contact",
                      ".wpcf7", "div.wpcf7-form", "[class*='contact-form']"]:
            els = driver.find_elements(By.CSS_SELECTOR, sel)
            for el in els:
                inputs = el.find_elements(By.CSS_SELECTOR,
                    "input:not([type=hidden]):not([type=submit]):not([type=button]), textarea, select")
                if inputs:
                    forms = [el]
                    break
            if forms:
                break
    if not forms:
        inputs = driver.find_elements(By.CSS_SELECTOR,
            "input[type=email], input[name*=email], input[id*=email], "
            "textarea[name*=message], textarea[id*=message], "
            "input[name*=name], input[id*=name]")
        if len(inputs) >= 2:
            forms = [driver.find_element(By.TAG_NAME, "body")]
    return forms


def analyze_form(driver, form_el):
    fields = []
    for inp in form_el.find_elements(By.CSS_SELECTOR,
            "input:not([type=hidden]):not([type=submit]):not([type=button]), textarea, select"):
        itype = inp.get_attribute("type") or ""
        iname = inp.get_attribute("name") or ""
        iid = inp.get_attribute("id") or ""
        iplaceholder = inp.get_attribute("placeholder") or ""
        irequired = inp.get_attribute("required") is not None

        label_text = ""
        if iid:
            try:
                lbl = driver.find_element(By.CSS_SELECTOR, f"label[for='{iid}']")
                label_text = lbl.text.strip()
            except NoSuchElementException:
                pass
        if not label_text:
            try:
                parent = inp.find_element(By.XPATH, "..")
                lbl = parent.find_element(By.TAG_NAME, "label")
                label_text = lbl.text.strip()
            except NoSuchElementException:
                pass

        combined = " ".join([label_text.lower(), iplaceholder.lower(), iname.lower(), iid.lower()])
        field_type = "other"
        for ft, keywords in FIELD_MAPPINGS.items():
            if any(k in combined for k in keywords):
                field_type = ft
                break

        fields.append({
            "element": inp,
            "type": itype,
            "name": iname,
            "id": iid,
            "placeholder": iplaceholder,
            "label": label_text,
            "required": irequired,
            "field_type": field_type,
        })

    submit_btn = None
    for sel in ["button[type=submit]", "input[type=submit]",
                 "button:not([type=button]):not([type=reset])"]:
        btns = form_el.find_elements(By.CSS_SELECTOR, sel)
        if btns:
            submit_btn = btns[0]
            break
    if not submit_btn:
        for btn in form_el.find_elements(By.TAG_NAME, "button"):
            txt = btn.text.strip().lower()
            if any(k in txt for k in FIELD_MAPPINGS["submit"]):
                submit_btn = btn
                break

    return {"form": form_el, "fields": fields, "submit": submit_btn}


# ══════════════════════════════════════════════════════════════════════
#  FORM FILLING
# ══════════════════════════════════════════════════════════════════════

def fill_form(driver, form_info, msg_vars):
    filled = 0
    for field in form_info["fields"]:
        ft = field["field_type"]
        value = msg_vars.get(ft)
        if not value:
            continue
        try:
            if field["type"] == "checkbox":
                if ft == "terms" and not field["element"].is_selected():
                    driver.execute_script("arguments[0].click();", field["element"])
                    filled += 1
                continue
            if field["type"] == "select-one":
                sel = Select(field["element"])
                try:
                    sel.select_by_visible_text(value)
                    filled += 1
                except NoSuchElementException:
                    try:
                        sel.select_by_value(value.lower().replace(" ", "-"))
                        filled += 1
                    except NoSuchElementException:
                        try:
                            sel.select_by_index(1)
                            filled += 1
                        except Exception:
                            pass
                continue

            driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", field["element"])
            time.sleep(0.3)
            field["element"].clear()
            # Truncate long text for form fields (some forms have limits)
            val = value
            if ft == "message" and len(val) > 500:
                val = val[:497] + "..."
            elif ft == "company" and len(val) > 100:
                val = val[:100]
            field["element"].send_keys(val)
            filled += 1
        except Exception:
            try:
                driver.execute_script("arguments[0].value = arguments[1];", field["element"], value)
                filled += 1
            except Exception:
                pass
    return filled


def submit_form(driver, form_info):
    btn = form_info["submit"]
    if not btn:
        return False

    for attempt in range(3):
        try:
            driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", btn)
            time.sleep(1)
            driver.execute_script("arguments[0].click();", btn)
            time.sleep(3)
            return True
        except Exception:
            time.sleep(2)

    print(f"  \u26a0\ufe0f Submit button not clickable")
    return False


# ══════════════════════════════════════════════════════════════════════
#  MESSAGE DRAFTING
# ══════════════════════════════════════════════════════════════════════

SCENARIO_COPY = {
    "467443-2026": {  # Poland - urban hospital DAS
        "tag": "[PL-POZNAN-2026]",
        "scenario": "urban in-building",
        "pitch_plain": (
            f"  - Ultra-compact form factor fits ceiling voids and technical rooms where "
            f"competitors' antennas simply will not fit — critical for a working hospital\n"
            f"  - Deep building penetration from our narrow-beam design ensures reliable "
            f"coverage through concrete floors and shielded wings\n"
            f"  - True multi-operator support handles all carriers' bands in a single unit, "
            f"eliminating the usual multi-antenna clutter per floor\n"
            f"  - Highest passive gain in its class (+29 dBi) minimizes the number of "
            f"antennas needed, cutting hardware and installation cost\n"
            f"  - 60-month standard warranty with technical support strengthens your "
            f"quality scoring on the bid evaluation\n"
        ),
        "pitch_html": (
            f"<li><b>Ultra-compact form factor</b> — fits ceiling voids and technical rooms "
            f"where competitors' antennas simply will not fit — critical for a working hospital</li>"
            f"<li><b>Deep building penetration</b> — our narrow-beam design ensures reliable "
            f"coverage through concrete floors and shielded wings</li>"
            f"<li><b>True multi-operator support</b> — all carriers' bands in a single unit, "
            f"eliminating the usual multi-antenna clutter per floor</li>"
            f"<li><b>Highest passive gain in class (+29 dBi)</b> — minimizes antenna count, "
            f"cutting hardware and installation cost</li>"
            f"<li><b>60-month warranty</b> with full technical support strengthens your "
            f"quality scoring on the bid evaluation</li>"
        ),
        "closing": (
            f"Are you bidding on this tender? If so, I would welcome the opportunity to "
            f"run a complimentary indoor propagation simulation for Szpital Wojewodzki's "
            f"floor plan — showing exactly which areas we can cover from a single antenna position."
        ),
    },
    "450016-2026": {  # Italy - Sardinia rugged terrain
        "tag": "[IT-SARDEGNA-2026]",
        "scenario": "rugged terrain",
        "pitch_plain": (
            f"  - Patented parabolic reflector delivers the highest gain on the market "
            f"(up to +29 dBi), enabling extreme range extension from existing macro sites\n"
            f"  - Exceptionally narrow beam eliminates emergency radio blind spots across "
            f"Sardinia's rugged, forested terrain without building new mast chains\n"
            f"  - Link budget balance ensures massive range extension without compromising "
            f"uplink performance from low-power handheld field radios\n"
            f"  - Deep penetration into buildings and isolated valleys entirely from your "
            f"existing macro site positions\n"
            f"  - True multi-operator support handles all required emergency and carrier "
            f"bands seamlessly on a single unit\n"
            f"  - 60-month standard warranty with technical support maximizes your quality "
            f"scoring in the bid evaluation\n"
        ),
        "pitch_html": (
            f"<li><b>Patented parabolic reflector</b> — highest gain on the market "
            f"(up to +29 dBi), enabling extreme range extension from existing macro sites</li>"
            f"<li><b>Exceptionally narrow beam</b> — eliminates emergency radio blind spots "
            f"across Sardinia's rugged, forested terrain without building new mast chains</li>"
            f"<li><b>Link budget balance</b> — massive range extension without compromising "
            f"uplink from low-power handheld field radios</li>"
            f"<li><b>Deep penetration</b> — reaches buildings and isolated valleys from "
            f"existing macro site positions</li>"
            f"<li><b>True multi-operator support</b> — all required emergency and carrier "
            f"bands seamlessly on a single unit</li>"
            f"<li><b>60-month warranty with technical support</b> maximizes quality scoring</li>"
        ),
        "closing": (
            f"Are you intending to participate in this framework? If so, I would welcome "
            f"the opportunity to run a complimentary terrain simulation over Sardinia's "
            f"toughest zones to show you exactly how many remote sites we can eliminate "
            f"from your engineering design."
        ),
    },
}


def draft_message(tender_info, company):
    ref = tender_info.get("ref", "")
    name = tender_info.get("name", "")
    buyer = tender_info.get("buyer", "")
    deadline = tender_info.get("deadline", "")
    country = tender_info.get("country", "")
    desc = tender_info.get("description", "")
    url = tender_info.get("url", "")
    cpv = tender_info.get("cpv", "")
    cname = company.get("name", "Team")

    scenario = SCENARIO_COPY.get(ref, {})

    subject = f"{name} (Deadline: {deadline}) – Eliminating in-building blind spots with VEGA" if ref == "467443-2026" else f"{name} (Deadline: {deadline}) – Eliminating terrain blind spots with VEGA"

    sig_plain = (
        f"\n\nBest regards,\n"
        f"Zohar Argaman\n"
        f"Comarcom\n"
        f"www.comarcom.com\n"
        f"zohar.a@comarcom.com"
    )

    sig_html = (
        f"<p>Best regards,<br>"
        f"<b>Zohar Argaman</b><br>"
        f"Comarcom<br>"
        f"<a href='https://www.comarcom.com'>www.comarcom.com</a><br>"
        f"<a href='mailto:zohar.a@comarcom.com'>zohar.a@comarcom.com</a></p>"
    )

    plain = (
        f"Dear {cname} Team,\n\n"
        f"I was reviewing the upcoming {name} tender published by {buyer} "
        f"(deadline: {deadline}), and it is a perfect fit for our VEGA "
        f"(Very High Gain Antenna) technology.\n\n"
        f"{desc}.\n\n"
        f"Key strengths for your technical bid score:\n\n"
        f"{scenario.get('pitch_plain', '')}\n\n"
        f"{scenario.get('closing', '')}"
        f"{sig_plain}"
    )

    html = f"""<html><body style='font-family:Arial,sans-serif;color:#333;max-width:600px'>
<p>Dear {cname} Team,</p>
<p>I was reviewing the upcoming <b>{name}</b> tender published by <b>{buyer}</b> (deadline: {deadline}), and it is a perfect fit for our <b>VEGA (Very High Gain Antenna)</b> technology.</p>
<p><b>{desc}</b></p>
<p><b>Key strengths for your technical bid score:</b></p>
<ul>
{scenario.get('pitch_html', '')}
</ul>
<p>{scenario.get('closing', '')}</p>
{sig_html}
<hr style='border:none;border-top:1px solid #eee'>
<p style='font-size:12px;color:#999'>Ref: {ref} | <a href='{url}'>{url}</a><br>CPV: {cpv} | Deadline: {deadline}</p>
</body></html>"""

    return {"subject": subject, "html": html, "plain": plain}


# ══════════════════════════════════════════════════════════════════════
#  PORTAL SIGN-UP
# ══════════════════════════════════════════════════════════════════════

def try_portal_signup(driver, gmail, tender_info):
    portal = tender_info.get("portal")
    if not portal:
        print("  \u2139\ufe0f No portal configured for this tender")
        return False

    url = portal["url"]
    print(f"\n  \U0001f510 Trying sign-up on {portal['name']}: {url}")

    try:
        driver.get(url)
        time.sleep(4)
    except Exception:
        driver.get("https://" + url.split("://")[-1].split("/")[0])
        time.sleep(3)

    # Check for reCAPTCHA
    if detect_recaptcha(driver):
        print(f"  \u26a0\ufe0f reCAPTCHA detected on portal — may need manual intervention")

    # Fill email
    email_inp = None
    for sel in [(By.CSS_SELECTOR, "input[type='email']"), (By.NAME, "email"),
                 (By.ID, "email"), (By.NAME, "Email"), (By.ID, "Email"),
                 (By.CSS_SELECTOR, "input[name*='mail']")]:
        try:
            e = driver.find_element(*sel)
            if e.is_displayed():
                email_inp = e
                break
        except NoSuchElementException:
            continue

    if email_inp:
        email_inp.clear()
        email_inp.send_keys(SENDER_INFO["email"])
        print(f"  \U0001f4e7 Filled email: {SENDER_INFO['email']}")

        # Try to submit
        for sel in ["button[type=submit]", "input[type=submit]",
                      "button:contains('Register')", "button:contains('Sign Up')",
                      "button:contains('Zarejestruj')", "button:contains('Rejestruj')",
                      "button:contains('Submit')"]:
            try:
                btn = driver.find_element(By.CSS_SELECTOR, sel)
                btn.click()
                time.sleep(3)
                break
            except Exception:
                pass

        # Poll Gmail for verification code
        kind, val = poll_gmail_code(gmail, timeout=120)
        if kind == "code":
            print(f"  \u2705 Got code: {val}")
            for sel in [(By.NAME, "code"), (By.ID, "code"), (By.NAME, "Code"),
                          (By.ID, "Code"), (By.CSS_SELECTOR, "input[name*='code']"),
                          (By.CSS_SELECTOR, "input[name*='Code']")]:
                try:
                    inp = driver.find_element(*sel)
                    inp.send_keys(val)
                    time.sleep(1)
                    break
                except NoSuchElementException:
                    continue
            try:
                driver.find_element(By.CSS_SELECTOR, "button[type=submit]").click()
                time.sleep(3)
                print(f"  \u2705 Verification submitted")
                return True
            except Exception:
                pass
        elif kind == "link":
            print(f"  \u2705 Got verification link")
            driver.get(val)
            time.sleep(3)
            return True

    return False


# ══════════════════════════════════════════════════════════════════════
#  EMAIL EXTRACTION HELPERS
# ══════════════════════════════════════════════════════════════════════

def extract_emails(driver):
    """Extract email addresses from the current page."""
    import re
    page = driver.page_source
    emails = re.findall(r"[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}", page)
    filtered = []
    for e in emails:
        e = e.lower().strip()
        # Skip obvious false positives
        if any(skip in e for skip in ["example.com", "domain.com", "yourdomain", "yoursite",
                                        "acmecity", "javascript", ".png", ".jpg", ".gif",
                                        ".svg", "recaptcha", "example.org", "sentry.",
                                        "sentry-red", "spam", "test@", "fake@",
                                        "mario.rossi", "name@", "your-email",
                                        "info@example", "contact@example",
                                        "email@domain", "mail@domain",
                                        "@domain.com", "@yourcompany"]):
            continue
        # Prefer business-like emails over personal
        if e not in filtered:
            filtered.append(e)
    # Sort: prefer emails with sales, info, contact, commerciale etc
    def priority(e):
        if any(k in e for k in ["sales", "info", "contact", "commerciale",
                                 "bid", "procurement", "partner", "business",
                                 "sekretariat", "office"]):
            return 0
        if any(k in e for k in ["@gmail.com", "@yahoo.com", "@hotmail.com"]):
            return 2
        return 1
    filtered.sort(key=priority)
    return filtered


def extract_mailto_links(driver):
    """Extract email addresses from mailto: links."""
    emails = []
    for a in driver.find_elements(By.TAG_NAME, "a"):
        href = a.get_attribute("href") or ""
        if href.startswith("mailto:"):
            email = href[7:].split("?")[0].strip()
            if email:
                emails.append(email)
    return emails


# ══════════════════════════════════════════════════════════════════════
#  AGENT ACTIONS
# ══════════════════════════════════════════════════════════════════════

def send_email_dedup(subject, body_html, to_email, company_name="", tender_tag="", notes=""):
    if is_email_sent(to_email) or is_okf_email_sent(to_email):
        print(f"  \U0001f4e8 Already sent to {to_email} — skipping")
        return True
    ok = send_email_raw(subject, body_html, to_email, attachment_path=URBAN_SLIDES_PATH if URBAN_SLIDES_PATH.exists() else None)
    if ok:
        mark_email_sent(to_email)
        ts = datetime.now().strftime("%Y-%m-%d %H:%M")
        log_okf_send(company_name, to_email, ts, tender_tag, notes)
    return ok


def send_copy_to_me(subject, body_html, url, ref, company_name):
    copy_html = f"""<html><body style='font-family:Arial,sans-serif;color:#333;max-width:600px'>
<h2>📝 Form Submission Copy</h2>
<table>
<tr><td><b>Subject:</b></td><td>{subject}</td></tr>
<tr><td><b>Tender:</b></td><td>{ref}</td></tr>
<tr><td><b>Company:</b></td><td>{company_name}</td></tr>
<tr><td><b>URL:</b></td><td><a href='{url}'>{url}</a></td></tr>
</table>
<hr>
{body_html}
</body></html>"""
    send_email_raw(f"Form Copy — {company_name} ({ref})", copy_html)


def process_tender(driver, gmail, ref):
    print(f"\n{'='*70}")
    print(f"  \U0001f4cb Processing: {ref}")
    print(f"{'='*70}")

    if is_ref_processed(ref):
        print(f"  \u2705 Already processed ref {ref} — skipping")
        return {"ref": ref, "emails_sent": [], "forms_filled": [], "portal_signed_up": False}

    tender_info = get_tender_info(ref)
    results = {"ref": ref, "emails_sent": [], "forms_filled": [], "portal_signed_up": False}

    ref_tag = SCENARIO_COPY.get(ref, {}).get("tag", ref)

    # Discover contractors
    contractors = discover_contractors(tender_info)
    if not contractors:
        print("  \u2139\ufe0f No contractors to contact")
        mark_ref_processed(ref)
        return results

    for i, company in enumerate(contractors):
        print(f"\n  \u2500\u2500\u2500 [{i+1}/{len(contractors)}] {company['name']} \u2500\u2500\u2500")

        cname = company["name"]
        cnotes = company.get("relevance", "")

        # Direct email
        if company.get("email"):
            msg = draft_message(tender_info, company)
            ok = send_email_dedup(msg["subject"], msg["html"], company["email"],
                                  company_name=cname, tender_tag=ref_tag, notes=cnotes)
            results["emails_sent"].append({"company": cname, "email": company["email"], "ok": ok})
            continue

        # Website contact form
        website = company.get("website", "")
        if not website:
            print(f"  \u2139\ufe0f No website")
            continue
        if not website.startswith("http"):
            website = "https://" + website

        print(f"  \U0001f310 Looking for contact: {website}")
        found = find_contact_page(driver, website)
        found_email = None

        if not found:
            emails = extract_emails(driver)
            if emails:
                found_email = emails[0]
                print(f"  \U0001f4e8 Found email: {found_email}")
                msg = draft_message(tender_info, company)
                send_email_dedup(msg["subject"], msg["html"], found_email,
                                 company_name=cname, tender_tag=ref_tag, notes=cnotes)
                results["emails_sent"].append({"company": cname, "email": found_email, "ok": True})
                continue
            print(f"  \u2139\ufe0f No contact page found")
            continue

        has_captcha = detect_recaptcha(driver)
        if has_captcha:
            print(f"  \u26a0\ufe0f reCAPTCHA detected")

        # Try contact forms first (more interactive)
        form_els = find_forms(driver)
        if form_els:
            filled_any = False
            for form_el in form_els[:3]:
                fi = analyze_form(driver, form_el)
                if not fi["fields"]:
                    continue
                msg = draft_message(tender_info, company)
                msg_vars = {**SENDER_INFO, "message": msg["plain"], "subject": msg["subject"], "terms": True}
                filled = fill_form(driver, fi, msg_vars)
                if filled > 0:
                    print(f"  \U0001f4dd Filled {filled}/{len(fi['fields'])} fields")
                    if has_captcha:
                        print(f"  \u26a0\ufe0f reCAPTCHA present — filling anyway")
                    ok = submit_form(driver, fi)
                    if ok:
                        filled_any = True
                        results["forms_filled"].append({"company": cname, "fields": filled, "captcha": has_captcha})
                        send_copy_to_me(msg["subject"], msg["html"], website, ref, cname)
                        time.sleep(3)
                        try:
                            body = driver.find_element(By.TAG_NAME, "body").text.lower()
                            if any(k in body for k in ["thank you", "dzi", "grazie", "message sent",
                                                         "success", "sent", "wys", "inviato", "ricevuta"]):
                                print(f"  \u2705 Confirmation detected!")
                        except Exception:
                            pass
                        break

            if filled_any:
                continue
            print(f"  \u2139\ufe0f Form found but could not fill")

        # Fallback: extract emails from page
        emails = extract_emails(driver)
        if emails:
            found_email = emails[0]
            print(f"  \U0001f4e8 Found email: {found_email}")
            msg = draft_message(tender_info, company)
            send_email_dedup(msg["subject"], msg["html"], found_email,
                             company_name=cname, tender_tag=ref_tag, notes=cnotes)
            results["emails_sent"].append({"company": cname, "email": found_email, "ok": True})
            continue

        # Last resort: mailto links
        mailtos = extract_mailto_links(driver)
        if mailtos:
            found_email = mailtos[0]
            print(f"  \U0001f4e8 Found mailto: {found_email}")
            msg = draft_message(tender_info, company)
            send_email_dedup(msg["subject"], msg["html"], found_email,
                             company_name=cname, tender_tag=ref_tag, notes=cnotes)
            results["emails_sent"].append({"company": cname, "email": found_email, "ok": True})
            continue

        print(f"  \u2139\ufe0f No contact method found")

    mark_ref_processed(ref)

    # Portal sign-up (after marking ref done, so we don't re-process)
    if gmail:
        portal_ok = try_portal_signup(driver, gmail, tender_info)
        results["portal_signed_up"] = portal_ok

    return results


# ══════════════════════════════════════════════════════════════════════
#  LINKEDIN WORKFLOW
# ══════════════════════════════════════════════════════════════════════

def process_tender_linkedin(ref, session=None, max_people=10, send_messages=True):
    """
    LinkedIn discovery + outreach for a tender.
    1. For each contractor, search LinkedIn → discover people
    2. Send connection requests with personalized notes (≤300 chars)
    3. If already connected, send DM (≤800 chars)
    4. Log everything to OKF
    """
    print(f"\n{'='*70}")
    print(f"  \U0001f4f1 LinkedIn workflow for: {ref}")
    print(f"{'='*70}")

    tender_info = get_tender_info(ref)
    contractors = discover_contractors(tender_info)
    if not contractors:
        print("  \u2139\ufe0f No contractors for LinkedIn discovery")
        return []

    ref_tag = SCENARIO_COPY.get(ref, {}).get("tag", ref)
    results = []

    close_session = False
    if session is None:
        session = linkedin_agent.LinkedInSession(headless=True)
        try:
            session.start()
        except Exception as e:
            print(f"  \u274c LinkedIn session failed: {e}")
            return []
        close_session = True

    try:
        for company in contractors:
            cname = company["name"]
            print(f"\n  \u2500\u2500\u2500 LinkedIn: {cname} \u2500\u2500\u2500")

            if is_linkedin_discovered(ref, cname):
                print(f"  \u2705 Already discovered for {cname} — skipping")
                continue

            people = linkedin_agent.discover_people(session, cname, max_people=max_people)
            log_okf_linkedin(ref, cname, f"{len(people)} people found", "LINKEDIN_SEARCHED")

            if not people:
                print(f"  \u2139\ufe0f No people found on LinkedIn")
                mark_linkedin_discovered(ref, cname, [])
                continue

            company_results = {"company": cname, "connections_sent": 0, "dms_sent": 0}
            for person in people[:max_people]:
                name = person.get("name", "Unknown")
                profile_url = person.get("profile_url", "")

                # Send connection request with note (≤300 chars)
                if send_messages and profile_url:
                    note = linkedin_agent.draft_connection_note(person, cname, tender_info)
                    ok = session.send_connection_request(profile_url, note)
                    if ok:
                        company_results["connections_sent"] += 1
                        log_okf_linkedin(ref, cname, name, "LINKEDIN_CONNECTION_SENT",
                                         f"Profile: {profile_url}")
                        print(f"    \U0001f4e9 Connection sent to {name}")
                        linkedin_agent.jitter_sleep(4, 2)
                    else:
                        # Already connected? Try DM instead
                        dm = linkedin_agent.draft_dm(person, cname, tender_info, SCENARIO_COPY)
                        ok = session.send_message(profile_url, dm)
                        if ok:
                            company_results["dms_sent"] += 1
                            log_okf_linkedin(ref, cname, name, "LINKEDIN_DM_SENT",
                                             f"Profile: {profile_url}")
                            print(f"    \U0001f4e9 DM sent to {name}")
                            linkedin_agent.jitter_sleep(4, 2)

            mark_linkedin_discovered(ref, cname, people)
            results.append(company_results)

    finally:
        if close_session:
            session.stop()

    print(f"\n  \u2705 LinkedIn done for {ref}")
    return results


def send_linkedin_report(results):
    """Append LinkedIn results to the session report."""
    lines = []
    for r in results:
        lines.append(
            f"<p><b>{r['company']}</b> — "
            f"{r['connections_sent']} connection(s), {r['dms_sent']} DM(s)</p>"
        )
    return "".join(lines)


# ══════════════════════════════════════════════════════════════════════
#  REPORT
# ══════════════════════════════════════════════════════════════════════

def send_report(all_results):
    lines = ["<h2>🤖 Tender Agent — Session Report</h2>"]
    for r in all_results:
        ref = r["ref"]
        info = TENDER_KNOWLEDGE.get(ref, {})
        lines.append(f"<h3>{info.get('name', ref)} ({ref})</h3>")
        if r["emails_sent"]:
            lines.append("<p><b>📧 Emails sent:</b></p><ul>")
            for e in r["emails_sent"]:
                status = "✅" if e["ok"] else "❌"
                lines.append(f"<li>{status} <b>{e['company']}</b> → {e['email']}</li>")
            lines.append("</ul>")
        if r["forms_filled"]:
            lines.append("<p><b>📝 Forms filled:</b></p><ul>")
            for f in r["forms_filled"]:
                captcha_note = " ⚠️ reCAPTCHA" if f["captcha"] else ""
                lines.append(f"<li>✅ <b>{f['company']}</b> — {f['fields']} fields{captcha_note}</li>")
            lines.append("</ul>")
        if r["portal_signed_up"]:
            lines.append("<p>✅ Portal sign-up completed</p>")
    send_email_raw("🤖 Agent Session Report", "<html><body>" + "".join(lines) + "</body></html>")


# ══════════════════════════════════════════════════════════════════════
#  MAIN
# ══════════════════════════════════════════════════════════════════════

def main():
    parser = argparse.ArgumentParser(description="Autonomous Tender Agent")
    parser.add_argument("--refs", nargs="+", help="TED refs to process")
    parser.add_argument("--visible", action="store_true", help="Show browser")
    parser.add_argument("--interval", type=int, default=0, help="Run every N hours in loop")
    parser.add_argument("--no-report", action="store_true", help="Skip summary email")
    parser.add_argument("--no-email", action="store_true", help="Skip direct emails")
    parser.add_argument("--no-forms", action="store_true", help="Skip contact forms")
    parser.add_argument("--no-signup", action="store_true", help="Skip portal sign-up")
    parser.add_argument("--reset-state", action="store_true", help="Clear dedup state and re-process")
    parser.add_argument("--linkedin", action="store_true", help="Run LinkedIn people discovery + outreach")
    parser.add_argument("--linkedin-only", action="store_true", help="Only run LinkedIn, skip email/forms")
    parser.add_argument("--linkedin-visible", action="store_true", help="Show LinkedIn browser")
    parser.add_argument("--linkedin-max", type=int, default=10,
                        help="Max people to discover per company (default: 10)")
    parser.add_argument("--no-send", action="store_true",
                        help="LinkedIn discovery only, no messages sent")
    args = parser.parse_args()

    if args.reset_state:
        save_state({"processed_refs": [], "sent_emails": []})
        print("\U0001f504 State reset")
        if LINKEDIN_DISCOVERED_PATH.exists():
            LINKEDIN_DISCOVERED_PATH.write_text("{}")
            print("\U0001f504 LinkedIn discovered state reset")

    targets = list(TENDER_KNOWLEDGE.keys())
    if args.refs:
        targets = [r for r in targets if r in args.refs]
    if not targets:
        print("No matching targets. Available: " + ", ".join(TENDER_KNOWLEDGE.keys()))
        sys.exit(1)

    # ── Email + forms pipeline ──
    if not args.linkedin_only:
        driver = None
        gmail = None
        try:
            gmail = get_gmail_service()
            print("✅ Gmail connected")
        except Exception as e:
            print(f"⚠️ Gmail: {e}")

        while True:
            print(f"\n{'='*70}")
            print(f"  🤖 Tender Agent — processing {len(targets)} target(s)")
            print(f"  {datetime.now().isoformat()}")
            print(f"{'='*70}")

            driver = create_driver(headless=not args.visible)
            all_results = []

            try:
                for ref in targets:
                    try:
                        r = process_tender(driver, gmail, ref)
                        all_results.append(r)
                    except Exception as e:
                        print(f"  ❌ Failed {ref}: {e}")
                        traceback.print_exc()
                        continue
            finally:
                try:
                    driver.quit()
                except Exception:
                    pass

            if not args.no_report and all_results:
                send_report(all_results)

            total_emails = sum(len(r["emails_sent"]) for r in all_results)
            total_forms = sum(len(r["forms_filled"]) for r in all_results)
            print(f"\n{'='*70}")
            print(f"✅ Session complete — {total_emails} email(s), {total_forms} form(s)")
            print(f"{'='*70}")

            if args.interval <= 0:
                break
            next_run = args.interval * 3600
            print(f"  \u23f0 Next run in {args.interval}h (at {datetime.fromtimestamp(time.time() + next_run).isoformat()})")
            time.sleep(next_run)

    # ── LinkedIn pipeline ──
    if args.linkedin or args.linkedin_only:
        print(f"\n{'='*70}")
        print(f"  \U0001f4f1 LinkedIn phase — {len(targets)} target(s)")
        print(f"{'='*70}")
        all_linkedin_results = []
        for ref in targets:
            try:
                r = process_tender_linkedin(
                    ref,
                    max_people=args.linkedin_max,
                    send_messages=not args.no_send,
                )
                all_linkedin_results.append({"ref": ref, "results": r})
            except Exception as e:
                print(f"  ❌ LinkedIn failed {ref}: {e}")
                traceback.print_exc()
                continue

        if not args.no_report and all_linkedin_results:
            linkedin_lines = ["<h2>\U0001f4f1 LinkedIn — Session Report</h2>"]
            for entry in all_linkedin_results:
                ref = entry["ref"]
                info = TENDER_KNOWLEDGE.get(ref, {})
                linkedin_lines.append(f"<h3>{info.get('name', ref)} ({ref})</h3>")
                linkedin_lines.append(send_linkedin_report(entry["results"]))
            send_email_raw(
                "\U0001f4f1 LinkedIn Agent Report",
                "<html><body>" + "".join(linkedin_lines) + "</body></html>",
            )

        total_conn = sum(
            r["connections_sent"] for e in all_linkedin_results for r in e["results"]
        )
        total_dms = sum(
            r["dms_sent"] for e in all_linkedin_results for r in e["results"]
        )
        print(f"\n{'='*70}")
        print(f"✅ LinkedIn done — {total_conn} connection(s), {total_dms} DM(s)")
        print(f"{'='*70}")


if __name__ == "__main__":
    main()
