#!/usr/bin/env python3
"""
LinkedIn Agent — safe people discovery and outreach for tender-bot.
Cookie-based session (no passwords), enforces safe limits, respects message length caps.

Message length limits (2026):
  Connection request note:  300 chars max  | best 120–180
  InMail/DM body:         1,900 chars max | best 400–800
  InMail subject:           200 chars max
"""

import json
import os
import pathlib
import random
import re
import time
from datetime import datetime

from selenium import webdriver
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC
from selenium.common.exceptions import TimeoutException, NoSuchElementException

BASE_DIR = pathlib.Path(__file__).parent.resolve()

# ─── LinkedIn Character Limits (2026) ─────────────────────────

CONNECTION_NOTE_MAX = 300
CONNECTION_NOTE_BEST_MIN = 120
CONNECTION_NOTE_BEST_MAX = 180
INMAIL_SUBJECT_MAX = 200
INMAIL_BODY_MAX = 1900
INMAIL_BODY_BEST_MIN = 400
INMAIL_BODY_BEST_MAX = 800
DM_MAX = 8000
DM_BEST_MAX = 500

# ─── Safety Limits ────────────────────────────────────────────

MAX_PROFILES_PER_TENDER = 50
MAX_CONNECTIONS_PER_DAY = 25
MIN_DELAY = 2
MAX_DELAY = 8

COOKIE_PATH = BASE_DIR / "linkedin_cookies.json"
STATE_PATH = BASE_DIR / "linkedin_state.json"

# ─── Role Keywords for Discovery ──────────────────────────────

ROLE_KEYWORDS = {
    "procurement": ["procurement", "purchasing", "buyer", "sourcing", "acquisition", "supply chain", "zakupy"],
    "technical": ["cto", "technical director", "engineering director", "chief technology",
                  "vp engineering", "head of engineering", "system architect", "technical lead"],
    "bd": ["business development", "bd", "partner", "partnership", "alliance"],
    "sales": ["sales director", "head of sales", "sales manager", "key account", "commercial director", "commerciale"],
    "executive": ["ceo", "managing director", "president", "founder", "co-founder", "amministratore delegato"],
}

# ─── Helpers ──────────────────────────────────────────────────

def jitter_sleep(base=5, variance=3):
    time.sleep(base + random.random() * variance)


def truncate_message(text, max_len):
    if len(text) <= max_len:
        return text
    truncated = text[:max_len]
    last_period = truncated.rfind(".")
    if last_period > max_len * 0.7:
        truncated = truncated[: last_period + 1]
    if not truncated.endswith(".") and not truncated.endswith("…"):
        truncated = truncated.rstrip() + "…"
    return truncated


def load_linkedin_state():
    if STATE_PATH.exists():
        return json.loads(STATE_PATH.read_text())
    return {"connections_sent_today": 0, "profiles_viewed_today": 0, "date": datetime.now().strftime("%Y-%m-%d")}


def save_linkedin_state(state):
    STATE_PATH.write_text(json.dumps(state, indent=2))


def reset_daily_counters(state):
    today = datetime.now().strftime("%Y-%m-%d")
    if state.get("date") != today:
        state["date"] = today
        state["connections_sent_today"] = 0
        state["profiles_viewed_today"] = 0
    return state


# ─── Session ──────────────────────────────────────────────────

class LinkedInSession:
    def __init__(self, cookies_path=None, headless=True):
        self.cookies_path = pathlib.Path(cookies_path or COOKIE_PATH)
        self.driver = None
        self.headless = headless

    def start(self):
        options = webdriver.ChromeOptions()
        if self.headless:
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
        self.driver = webdriver.Chrome(options=options)
        self.driver.execute_script(
            "Object.defineProperty(navigator, 'webdriver', {get: () => undefined})"
        )

        if not self.cookies_path.exists():
            raise FileNotFoundError(
                f"LinkedIn cookies not found at {self.cookies_path}.\n"
                "Export your LinkedIn session cookies first:\n"
                "  python export_linkedin_cookies.py"
            )

        self.driver.get("https://www.linkedin.com")
        time.sleep(2)
        cookies = json.loads(self.cookies_path.read_text())
        for c in cookies:
            c.pop("expiry", None)
            c.pop("expires", None)
            c.pop("httpOnly", None)
            c.pop("sameSite", None)
            c.pop("session", None)
            try:
                self.driver.add_cookie(c)
            except Exception:
                pass

        self.driver.get("https://www.linkedin.com/feed/")
        time.sleep(3)

        if "/login" in self.driver.current_url or "checkpoint" in self.driver.current_url:
            raise RuntimeError("LinkedIn session expired. Re-export cookies.")

        print("  \u2705 LinkedIn session active")
        return self.driver

    def stop(self):
        if self.driver:
            try:
                self.driver.quit()
            except Exception:
                pass

    def search_company_page(self, company_name):
        url = (
            f"https://www.linkedin.com/search/results/companies/"
            f"?keywords={company_name.replace(' ', '%20')}"
        )
        self.driver.get(url)
        jitter_sleep(4, 2)
        try:
            first = self.driver.find_element(By.CSS_SELECTOR, "a.search-result__result-link")
            return first.get_attribute("href")
        except NoSuchElementException:
            return None

    def search_people(self, company, keywords=None):
        query = company
        if keywords:
            query += " " + " ".join(keywords)
        url = (
            f"https://www.linkedin.com/search/results/people/"
            f"?keywords={query.replace(' ', '%20')}"
        )
        self.driver.get(url)
        jitter_sleep(5, 3)

        people = []
        for r in self.driver.find_elements(By.CSS_SELECTOR, "li.reusable-search__result-container"):
            try:
                a = r.find_element(By.CSS_SELECTOR, "span.entity-result__title-text a")
                name = a.text.strip()
                profile_url = a.get_attribute("href").split("?")[0]
                try:
                    title = r.find_element(By.CSS_SELECTOR, "div.entity-result__primary-subtitle").text.strip()
                except NoSuchElementException:
                    title = ""
                people.append({"name": name, "title": title, "profile_url": profile_url})
            except Exception:
                continue
        return people

    def send_connection_request(self, profile_url, note=""):
        state = load_linkedin_state()
        state = reset_daily_counters(state)
        if state["connections_sent_today"] >= MAX_CONNECTIONS_PER_DAY:
            print(f"  \u26a0\ufe0f Daily connection limit ({MAX_CONNECTIONS_PER_DAY}) reached")
            return False

        if len(note) > CONNECTION_NOTE_MAX:
            note = truncate_message(note, CONNECTION_NOTE_MAX)

        self.driver.get(profile_url)
        jitter_sleep(3, 2)

        try:
            btn = self.driver.find_element(
                By.XPATH,
                "//button[contains(@aria-label, 'Invite') or contains(text(), 'Connect')"
                " or contains(@aria-label, 'connect')]",
            )
            btn.click()
            jitter_sleep(2, 1)
        except NoSuchElementException:
            print("  \u2139\ufe0f No Connect button (already connected?)")
            return False

        if note:
            try:
                ta = WebDriverWait(self.driver, 5).until(
                    EC.presence_of_element_located((By.CSS_SELECTOR, "textarea#custom-message"))
                )
                ta.send_keys(note)
                jitter_sleep(1, 0.5)
            except Exception:
                pass

        try:
            send = self.driver.find_element(
                By.XPATH, "//button[contains(@aria-label, 'Send') or contains(text(), 'Send')]"
            )
            send.click()
            jitter_sleep(2, 1)
            state["connections_sent_today"] += 1
            save_linkedin_state(state)
            return True
        except NoSuchElementException:
            print("  \u26a0\ufe0f Send button not found")
            return False

    def send_message(self, profile_url, body):
        if len(body) > DM_MAX:
            body = truncate_message(body, DM_MAX)

        self.driver.get(profile_url)
        jitter_sleep(3, 2)

        try:
            msg_btn = self.driver.find_element(
                By.XPATH, "//button[contains(@aria-label, 'Message') or contains(text(), 'Message')]"
            )
            msg_btn.click()
            jitter_sleep(2, 1)
        except NoSuchElementException:
            print("  \u2139\ufe0f No Message button (not connected)")
            return False

        try:
            ta = WebDriverWait(self.driver, 5).until(
                EC.presence_of_element_located((By.CSS_SELECTOR, "div.msg-form__contenteditable"))
            )
            ta.click()
            jitter_sleep(0.5, 0.3)
            ta.send_keys(body)
            jitter_sleep(1, 0.5)
        except Exception as e:
            print(f"  \u26a0\ufe0f Could not type message: {e}")
            return False

        try:
            send = self.driver.find_element(
                By.XPATH, "//button[contains(@class, 'msg-form__send-button')]"
            )
            send.click()
            jitter_sleep(2, 1)
            return True
        except NoSuchElementException:
            return False


# ─── People Discovery ─────────────────────────────────────────

def discover_people(session, company_name, max_people=15):
    print(f"  \U0001f50d Searching LinkedIn for {company_name}...")
    found = []
    for group, kws in ROLE_KEYWORDS.items():
        for kw in kws[:2]:
            people = session.search_people(company_name, keywords=[kw])
            for p in people[:5]:
                if p["profile_url"] not in [f["profile_url"] for f in found]:
                    found.append(p)
                    print(f"    \U0001f4cb {p['name']} — {p['title']} \U0001f3af {kw}")
            jitter_sleep(5, 3)
            if len(found) >= max_people:
                return found
    return found


# ─── Message Drafting with Length Enforcement ─────────────────

def draft_connection_note(person, company_name, tender_info):
    first = (person.get("name") or "").split()
    first_name = first[0] if first else ""
    role = (person.get("title") or "").lower()
    tender_name = tender_info.get("name", "")

    if any(k in role for k in ["cto", "technical", "engineering", "architect"]):
        angle = f"Technical angle on the {tender_name} — our +29 dBi antenna could give you a real scoring edge."
    elif any(k in role for k in ["procurement", "purchasing", "buyer", "sourcing"]):
        angle = f"CE-marked, multi-operator, cuts BoQ ~40%. Relevant for the {tender_name}."
    elif any(k in role for k in ["business development", "bd", "partner", "sales"]):
        angle = f"VEGA antenna differentiator for your bids. Up for a quick chat about the {tender_name}?"
    else:
        angle = f"VEGA antenna (+29 dBi) — relevant spec for the {tender_name} tender."

    note = f"Hi {first_name}, {angle}"
    if len(note) > CONNECTION_NOTE_BEST_MAX:
        note = f"Hi {first_name}, {angle}"[:CONNECTION_NOTE_BEST_MAX]
    if len(note) > CONNECTION_NOTE_MAX:
        note = truncate_message(note, CONNECTION_NOTE_MAX)
    return note


def draft_dm(person, company_name, tender_info, scenario_copy):
    first = (person.get("name") or "").split()
    first_name = first[0] if first else ""
    role = (person.get("title") or "").lower()
    tender_name = tender_info.get("name", "")
    buyer = tender_info.get("buyer", "")
    deadline = tender_info.get("deadline", "")
    ref = tender_info.get("ref", "")
    scenario = scenario_copy.get(ref, {})
    pitch = scenario.get("pitch_plain", "")
    sim_type = (
        "indoor propagation study"
        if scenario.get("scenario") == "urban in-building"
        else "terrain simulation"
    )

    if any(k in role for k in ["cto", "technical", "engineering", "architect"]):
        opening = f"I see you lead the technical side at {company_name} — our +29 dBi patented design with {sim_type} could give you a real scoring edge."
    elif any(k in role for k in ["procurement", "purchasing", "buyer", "sourcing"]):
        opening = f"CE-marked, 60-month warranty, multi-operator — our VEGA cuts BoQ ~40%. Relevant for the {tender_name}."
    elif any(k in role for k in ["business development", "bd", "partner", "sales"]):
        opening = f"VEGA gives your bids a unique differentiator. Exclusive distribution for your market could work well."
    else:
        opening = f"Our VEGA antenna (+29 dBi) is a strong technical fit for the {tender_name}."

    body = (
        f"Hi {first_name},\n\n"
        f"I came across the upcoming {tender_name} by {buyer} (deadline: {deadline}).\n\n"
        f"{opening}\n\n"
        f"{pitch}\n\n"
        f"Are you involved in this tender? Happy to run a complimentary {sim_type} for your specific sites.\n\n"
        f"Best,\nZohar Argaman\nComarcom\nwww.comarcom.com"
    )

    if len(body) > INMAIL_BODY_BEST_MAX:
        body = truncate_message(body, INMAIL_BODY_BEST_MAX)
    return body


if __name__ == "__main__":
    print("LinkedIn Agent Module — import from tender_agent.py")
