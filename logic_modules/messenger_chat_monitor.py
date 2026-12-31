import datetime
import os
from pathlib import Path
import re

_env_path = Path(__file__).resolve().parent / ".env"
if _env_path.exists():
    from dotenv import load_dotenv
    load_dotenv(_env_path)
    
_RAW_USER = os.getenv("USER_NAME", "Apurbo")
USER_CLEAN_NAME = re.sub(r"\s*\([^)]*\)", "", _RAW_USER).strip() or "Apurbo"

import sys
import time
import socket
import logging
import threading
from collections import deque
import json
import re
from pathlib import Path

from selenium import webdriver
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.chrome.service import Service as ChromeService
from selenium.webdriver.common.by import By
from selenium.webdriver.common.keys import Keys
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC
from selenium.common.exceptions import StaleElementReferenceException

logging.basicConfig(level=logging.WARNING, format="%(asctime)s - %(levelname)s - %(message)s")
logger = logging.getLogger("MessengerMonitor")
current_inbox_name = None

POLL_INTERVAL = 3.0  # Polling interval in seconds
def get_default_browser_info():
    exe_path = None
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\Shell\Associations\UrlAssociations\http\UserChoice") as key:
            prog_id, _ = winreg.QueryValueEx(key, "ProgId")
        with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, f"{prog_id}\\shell\\open\\command") as key:
            cmd, _ = winreg.QueryValueEx(key, "")
            match = re.findall(r'"([^"]+)"|\'([^\']+)\'|([^\s]+)', cmd)
            for m in match:
                cand = m[0] or m[1] or m[2]
                if cand and cand.lower().endswith(".exe") and os.path.exists(cand):
                    exe_path = cand
                    break
    except Exception:
        pass

    if not exe_path or not any(b in exe_path.lower() for b in ["brave", "chrome", "msedge", "opera", "vivaldi", "chromium"]):
        import shutil
        for fallback in ["brave", "chrome", "msedge"]:
            found = shutil.which(fallback)
            if found and os.path.exists(found):
                exe_path = found
                break

    if not exe_path:
        exe_path = os.path.join(os.environ.get("PROGRAMFILES") or os.path.join(os.environ.get("SystemDrive", "C:") + os.sep, "Program Files"), "BraveSoftware", "Brave-Browser", "Application", "brave.exe")

    lower_exe = exe_path.lower()
    local_app_data = os.environ.get("LOCALAPPDATA") or os.path.expanduser(os.path.join("~", "AppData", "Local"))
    if "brave" in lower_exe:
        user_data_base = os.path.join(local_app_data, "BraveSoftware", "Brave-Browser")
    elif "chrome" in lower_exe:
        user_data_base = os.path.join(local_app_data, "Google", "Chrome")
    elif "edge" in lower_exe or "msedge" in lower_exe:
        user_data_base = os.path.join(local_app_data, "Microsoft", "Edge")
    elif "opera" in lower_exe:
        user_data_base = os.path.join(os.environ.get("APPDATA") or os.path.expanduser(os.path.join("~", "AppData", "Roaming")), "Opera Software", "Opera Stable")
    elif "vivaldi" in lower_exe:
        user_data_base = os.path.join(local_app_data, "Vivaldi", "User Data")
    else:
        user_data_base = os.path.join(local_app_data, "BraveSoftware", "Brave-Browser")

    return exe_path, os.path.join(user_data_base, "LogicBrowserProfile")

DEFAULT_BRAVE_PATH, BROWSER_PROFILE_DIR = get_default_browser_info()

DATA_DIR = Path(__file__).resolve().parent.parent / "logic_tools" / "messenger_data"
DATA_DIR.mkdir(parents=True, exist_ok=True)
NICKNAMES_FILE = DATA_DIR / "messenger_nicknames.json"
INBOX_URLS_FILE = DATA_DIR / "messenger_inbox_urls.json"

last_known_urls = []
injection_queue = deque()
_active_bot = None

def get_last_url():
    if last_known_urls:
        return last_known_urls[-1]
    return "https://www.messenger.com"

def save_last_url(url):
    if url and "/t/" in url:
        if not last_known_urls or last_known_urls[-1] != url:
            last_known_urls.append(url)

def load_nicknames():
    if NICKNAMES_FILE.exists():
        try:
            return json.loads(NICKNAMES_FILE.read_text(encoding="utf-8"))
        except Exception:
            return {}
    return {}

def load_inbox_urls():
    if INBOX_URLS_FILE.exists():
        try:
            return json.loads(INBOX_URLS_FILE.read_text(encoding="utf-8"))
        except Exception:
            return {}
    return {}

def save_inbox_url(real_name, url):
    if not real_name or not url or "/t/" not in url:
        return
    cache = load_inbox_urls()
    cache[real_name.strip().lower()] = url.strip()
    try:
        INBOX_URLS_FILE.write_text(json.dumps(cache, indent=2, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass

def resolve_identifiers(input_name):
    nicknames = load_nicknames()
    name_clean = input_name.strip()
    name_lower = name_clean.lower()
    real_search_name = nicknames.get(name_lower, name_clean)
    aliases = [name_lower]
    real_lower = real_search_name.lower()
    if real_lower not in aliases:
        aliases.append(real_lower)
    first_part = real_search_name.split()[0].lower() if real_search_name else ""
    if first_part and first_part not in aliases:
        aliases.append(first_part)
    return real_search_name, aliases

def is_port_open(host="127.0.0.1", port=9222, timeout=0.2):
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        s.connect((host, port))
        s.close()
        return True
    except (socket.timeout, ConnectionRefusedError, OSError):
        return False

def _is_driver_alive(driver):
    if not driver:
        return False
    try:
        handles = driver.window_handles
        return bool(handles)
    except Exception:
        return False

def start_driver():
    brave_path = DEFAULT_BRAVE_PATH
    if not os.path.exists(brave_path):
        logger.error(f"Brave not found at {brave_path}")
        return None

    if not is_port_open(port=9222):
        import subprocess
        cmd = [
            brave_path,
            "--remote-debugging-port=9222",
            f"--user-data-dir={BROWSER_PROFILE_DIR}",
            "https://www.messenger.com"
        ]
        logger.info("Port 9222 not running. Spawning Brave with messenger.com...")
        subprocess.Popen(cmd)
        
        for _ in range(30):
            if is_port_open(port=9222):
                break
            time.sleep(0.2)

    try:
        options = Options()
        options.debugger_address = "127.0.0.1:9222"
        options.add_argument("--disable-gpu")
        options.add_argument("--no-first-run")
        options.add_argument("--no-default-browser-check")
        driver = webdriver.Chrome(options=options)
        return driver
    except Exception as e:
        logger.error(f"Failed to connect to Brave on 9222: {e}")
        return None

def wait_for_messenger_ready(driver, timeout=20):
    wait = WebDriverWait(driver, timeout, poll_frequency=0.1,
                         ignored_exceptions=(StaleElementReferenceException,))
    wait.until(EC.presence_of_element_located((By.CSS_SELECTOR, "div[role='navigation']")))
    return wait

def wait_for_thread_url(driver, thread_id, timeout=6):
    try:
        WebDriverWait(driver, timeout, poll_frequency=0.05,
                      ignored_exceptions=(StaleElementReferenceException,)).until(
            lambda d: thread_id in d.current_url)
        return True
    except Exception:
        return False

def wait_for_composer_mounted(driver, timeout=6):
    try:
        WebDriverWait(driver, timeout, poll_frequency=0.05,
                      ignored_exceptions=(StaleElementReferenceException,)).until(
            lambda d: d.find_elements(By.CSS_SELECTOR, "div[role='textbox'], div[aria-label='Message']"))
        return True
    except Exception:
        return False

def focus_messenger_tab(driver):
    for handle in driver.window_handles:
        driver.switch_to.window(handle)
        if "messenger.com" in driver.current_url:
            return True
    driver.get(get_last_url())
    return True

def get_conversation_header_text(driver):
    ignore = ("chats", "marketplace", "requests", "search", "active now", "contacts")
    try:
        for elem in driver.find_elements(By.CSS_SELECTOR, "[aria-label^='Messages in conversation with ']"):
            lbl = (elem.get_attribute("aria-label") or "").strip()
            name = re.sub(r"^Messages in conversation with\s*", "", lbl, flags=re.IGNORECASE).strip()
            if name and len(name) < 80 and not any(k in name.lower() for k in ignore):
                return name
    except Exception:
        pass
    selectors = [
        "div[role='main'] h2",
        "div[role='main'] [role='heading']",
        "div[aria-label='Conversation Information'] span",
        "h2",
    ]
    for sel in selectors:
        for elem in driver.find_elements(By.CSS_SELECTOR, sel):
            try:
                t = elem.text.strip()
                if t and len(t) < 80 and not any(k in t.lower() for k in ignore):
                    return t
            except Exception:
                continue
    return ""

def clean_display_name(text):
    if not text:
        return ""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return lines[0] if lines else text.strip()

def is_message_within_hour(aria_label, now=None):
    now = now or datetime.datetime.now()

    label = (aria_label or "").replace("\u202f", " ").strip()

    match = re.search(
        r"\b(Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday)"
        r"\s+(\d{1,2})(?::(\d{2}))?\s*(AM|PM)?\b",
        label,
        re.IGNORECASE
    )

    if not match:
        return False

    weekday, hour, minute, meridiem = match.groups()
    hour = int(hour)
    minute = int(minute or 0)

    weekday_index = [
        "monday", "tuesday", "wednesday", "thursday",
        "friday", "saturday", "sunday"
    ].index(weekday.lower())

    days_back = (now.weekday() - weekday_index) % 7
    message_date = now.date() - datetime.timedelta(days=days_back)

    if meridiem:
        if hour == 12:
            hour = 0
        if meridiem.upper() == "PM":
            hour += 12
        hours = [hour]
    elif hour <= 12:
        # Messenger may omit AM/PM.
        hours = [hour % 12, hour % 12 + 12]
    else:
        hours = [hour]

    candidates = [
        datetime.datetime.combine(
            message_date,
            datetime.time(h, minute)
        )
        for h in hours
    ]

    past = [dt for dt in candidates
            if dt <= now + datetime.timedelta(minutes=3)]

    if past:
        message_time = max(past)
    else:
        message_time = max(candidates) - datetime.timedelta(days=7)

    age = (now - message_time).total_seconds()

    return -180 <= age <= 3600

def check_current_thread(driver, aliases, real_search_name):
    header = get_conversation_header_text(driver)
    if header:
        h_lower = header.lower()
        for alias in aliases:
            if alias in h_lower or h_lower in alias:
                return real_search_name
    return None

def try_select_by_target_url(driver, target_url):
    try:
        thread_id = target_url.rstrip("/").split("/")[-1]
        links = driver.find_elements(By.XPATH, f"//a[contains(@href, '{thread_id}')]")
        for link in links:
            if link.is_displayed():
                try:
                    link.click()
                except Exception:
                    driver.execute_script("arguments[0].click();", link)
                return True
    except Exception:
        pass
    return False

def try_select_from_sidebar(driver, aliases):
    try:
        rows = driver.find_elements(By.XPATH, "//div[@role='row' or @role='gridcell']//a")
        for row in rows:
            text = (row.get_attribute("aria-label") or row.text).lower()
            for alias in aliases:
                if alias in text:
                    try:
                        row.click()
                    except Exception:
                        driver.execute_script("arguments[0].click();", row)
                    return clean_display_name(text)
    except Exception:
        pass
    return None

def navigate_to_chat(driver, target_name):
    real_search_name, aliases = resolve_identifiers(target_name)
    try:
        wait = wait_for_messenger_ready(driver, timeout=15)
    except Exception:
        wait = WebDriverWait(driver, 10, poll_frequency=0.1)

    matched = check_current_thread(driver, aliases, real_search_name)
    if matched:
        cur_url = driver.current_url
        save_inbox_url(real_search_name, cur_url)
        save_last_url(cur_url)
        return True

    cached_urls = load_inbox_urls()
    target_url = cached_urls.get(real_search_name.lower())
    if not target_url:
        for alias in aliases:
            if alias in cached_urls:
                target_url = cached_urls[alias]
                break

    # Attempt 0: cached /t/ URL direct match or sidebar link click
    if target_url and "/t/" in target_url:
        thread_id = target_url.rstrip("/").split("/")[-1]
        clicked = False
        if thread_id in driver.current_url:
            clicked = True
        elif try_select_by_target_url(driver, target_url):
            clicked = True

        if clicked:
            url_ok = wait_for_thread_url(driver, thread_id, timeout=4)
            composer_ok = wait_for_composer_mounted(driver, timeout=4) if url_ok else False
            if url_ok and composer_ok:
                save_last_url(driver.current_url)
                return True

    # Attempt 1: sidebar text match
    label = try_select_from_sidebar(driver, aliases)
    if label:
        try:
            wait_for_composer_mounted(driver, timeout=4)
            if check_current_thread(driver, aliases, real_search_name):
                cur_url = driver.current_url
                save_inbox_url(real_search_name, cur_url)
                save_last_url(cur_url)
                return True
        except Exception:
            pass

    # Attempt 2: direct load of cached URL
    if target_url and "/t/" in target_url and driver.current_url.rstrip("/") != target_url.rstrip("/"):
        driver.get(target_url)
        try:
            wait_for_messenger_ready(driver, timeout=10)
            wait_for_composer_mounted(driver, timeout=5)
            if check_current_thread(driver, aliases, real_search_name):
                save_last_url(driver.current_url)
                return True
        except Exception:
            pass

    # Attempt 3: Search bar with explicit waits (no sleep)
    try:
        search = wait.until(EC.element_to_be_clickable(
            (By.CSS_SELECTOR, "input[placeholder='Search Messenger'], input[aria-label='Search Messenger']")
        ))
        search.click()
        search.send_keys(Keys.CONTROL, "a")
        search.send_keys(Keys.BACKSPACE)
        search.send_keys(real_search_name)

        wait_search = WebDriverWait(driver, 6, poll_frequency=0.05,
                                    ignored_exceptions=(StaleElementReferenceException,))
        contact = wait_search.until(EC.element_to_be_clickable(
            (By.XPATH, "//li[@role='option' and not(contains(@aria-label, 'Search messages'))]")
        ))

        try:
            contact.click()
        except Exception:
            driver.execute_script("arguments[0].click();", contact)

        wait_for_composer_mounted(driver, timeout=6)
        cur_url = driver.current_url
        if "/t/" in cur_url:
            save_inbox_url(real_search_name, cur_url)
            save_last_url(cur_url)
        return True
    except Exception as e:
        logger.error(f"Search navigation failed: {e}")
        return False

class MessengerBot:
    def __init__(self, target_chat=None):
        self.driver = None
        self.target_chat = target_chat
        self.target_url = None
        self.processed_ids = deque(maxlen=500)
        self.pending_buffer = []
        self.msg_queue = []
        self.stop_event = threading.Event()
        self.thread = None
        self.current_inbox = None
        self.drift_attempts = 0
        self.inbox_handles = {}  # real_name -> window_handle
        self.inbox_targets = {}  # real_name -> target_chat string

    def _seed_existing_messages(self):
        try:
            nodes = self.driver.find_elements(By.XPATH, "//div[@aria-roledescription='message']")
            for node in nodes:
                mid = node.get_attribute("data-message-id")
                if mid:
                    self.processed_ids.append(mid)
                else:
                    txt = (node.get_attribute("aria-label") or node.text or "").strip()
                    if txt:
                        self.processed_ids.append(hash(txt))
        except Exception:
            pass

    def connect_inbox(self, target_name):
        if self.driver and not _is_driver_alive(self.driver):
            logger.warning("Driver session is dead. Cleaning up before reconnect...")
            try:
                if self.driver.service:
                    self.driver.service.stop()
            except Exception:
                pass
            self.driver = None
            self.inbox_handles.clear()
            self.inbox_targets.clear()
        if not self.driver:
            self.driver = start_driver()
            if not self.driver:
                return False
        real_search_name, aliases = resolve_identifiers(target_name)
        
        # If we already have a window handle for this exact inbox, switch to it
        if real_search_name in self.inbox_handles:
            handle = self.inbox_handles[real_search_name]
            try:
                if handle in self.driver.window_handles:
                    self.driver.switch_to.window(handle)
                    self.target_chat = target_name
                    self.current_inbox = real_search_name
                    return True
            except Exception:
                pass

        # If this is a brand new inbox and we already have open windows, FORCE a new browser window!
        if len(self.inbox_handles) > 0:
            try:
                self.driver.switch_to.new_window('window')
                self.driver.get("https://www.messenger.com")
            except Exception as e:
                logger.error(f"Failed to open new window: {e}")
        else:
            try:
                if "messenger.com" not in self.driver.current_url:
                    self.driver.get("https://www.messenger.com")
            except Exception:
                pass

        self.target_chat = target_name
        success = navigate_to_chat(self.driver, target_name)
        self.current_inbox = get_conversation_header_text(self.driver) or real_search_name
        cur_url = self.driver.current_url
        if "/t/" in cur_url:
            self.target_url = cur_url
            save_last_url(cur_url)
        
        self.inbox_handles[real_search_name] = self.driver.current_window_handle
        self.inbox_targets[real_search_name] = target_name
        self._seed_existing_messages()
        return success
    
    def switch_target(self, new_target):
            logger.info(f"Switching/opening monitoring target: {new_target}")
            return self.connect_inbox(new_target)

    def start(self, target_chat=None, *args, **kwargs):
        if target_chat:
            self.connect_inbox(target_chat)
        return self.start_monitoring()

    def start_monitoring(self):
        if not self.driver:
            logger.error("Driver not connected.")
            return False
        if self.thread and self.thread.is_alive():
            logger.info("Monitor loop already running.")
            return True
        self.stop_event.clear()
        self.thread = threading.Thread(target=self._monitor_loop, daemon=True)
        self.thread.start()
        logger.info(f"Monitoring started for '{self.target_chat}'.")
        return True

    def stop(self):
        self.stop_event.set()
        if self.thread and self.thread.is_alive():
            self.thread.join(timeout=2)
        logger.info("Monitoring stopped.")


    def get_injection(self):
        if not injection_queue:
            return None

        items = []

        while injection_queue:
            event = injection_queue.popleft()

            context = "\n".join(event.get("recent_chat", []))

            items.append(
                f"Recent conversation:\n{context}\n\n"
                f"Message mentioning LOGIC:\n"
                f"{event.get('sender_label', 'Unknown')}: "
                f"{event.get('content', '')}"
            )

        return "\n\n---\n\n".join(items) if items else None

    def poll_new_messages(self, timeout=None):
        wait_time = POLL_INTERVAL if timeout is None else timeout
        time.sleep(wait_time)
        batch = []
        while hasattr(self, 'msg_queue') and self.msg_queue:
            batch.append(self.msg_queue.pop(0))
        out = []
        last_ts = None
        for m in batch:
            ts = m['timestamp']
            if ts == last_ts:
                out.append(f"{m['sender']}: {m['content']}")
            else:
                out.append(f"[{ts}] {m['sender']}: {m['content']}")
                last_ts = ts
        return out

    def _monitor_loop(self):

        def is_recent_label(label, now):
            label = (label or "").replace('\u202f', ' ').replace('\xa0', ' ').strip()

            # Weekday-based Messenger timestamps
            if re.search(
                r"\b(Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday)\b",
                label, re.IGNORECASE
            ):
                return is_message_within_hour(label, now)

            # Explicitly dated messages are not assumed to be from today.
            if re.search(
                r"\b(yesterday|jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec|202[0-9])\b",
                label, re.IGNORECASE
            ):
                return False

            # Standard clock timestamps, e.g. At 1:35 AM
            match = re.search(
                r"\b(\d{1,2}):(\d{2})(?::(\d{2}))?\s*(AM|PM)\b",
                label, re.IGNORECASE
            )

            if not match:
                return False

            hr = int(match.group(1))
            mn = int(match.group(2))
            sc = int(match.group(3) or 0)
            meridiem = match.group(4).upper()

            if meridiem == "PM" and hr != 12:
                hr += 12
            elif meridiem == "AM" and hr == 12:
                hr = 0

            msg_dt = now.replace(
                hour=hr, minute=mn, second=sc, microsecond=0
            )

            # Handle messages sent shortly before midnight.
            if msg_dt > now + datetime.timedelta(minutes=3):
                msg_dt -= datetime.timedelta(days=1)

            age = (now - msg_dt).total_seconds()

            return -180 <= age <= 3600

        while not self.stop_event.is_set():
            try:
                for real_name, handle in list(self.inbox_handles.items()):

                    if handle not in self.driver.window_handles:
                        continue

                    try:
                        self.driver.switch_to.window(handle)
                    except Exception:
                        continue

                    target_chat_name = self.inbox_targets.get(real_name, real_name)
                    self.current_inbox = real_name
                    self.target_chat = target_chat_name

                    real_search_name, aliases = resolve_identifiers(target_chat_name)

                    if not check_current_thread(self.driver, aliases, real_search_name):
                        try:
                            navigate_to_chat(self.driver, target_chat_name)
                        except Exception:
                            pass

                    msg_nodes = self.driver.find_elements(
                        By.XPATH,
                        "//div[@aria-roledescription='message'][@data-message-id][@aria-label]"
                    )

                    if not msg_nodes:
                        continue

                    start_index = max(0, len(msg_nodes) - 10)

                    for node_index, node in enumerate(
                        msg_nodes[-10:], start=start_index
                    ):
                        try:
                            msg_id = node.get_attribute("data-message-id")

                            if not msg_id or msg_id in self.processed_ids:
                                continue

                            aria_label = (
                                node.get_attribute("aria-label") or ""
                            ).replace('\u202f', ' ').replace(
                                '\xa0', ' '
                            ).replace('\u200e', '').strip()

                            raw_text = (
                                node.text or ""
                            ).replace('\u202f', ' ').replace(
                                '\xa0', ' '
                            ).replace('\u200e', '').strip()

                            clean_lines = []

                            for line in raw_text.splitlines():
                                l = line.strip()

                                if not l:
                                    continue

                                low = l.lower()

                                if low in ['sent', 'delivered', 'seen', 'you sent']:
                                    continue

                                if low.startswith('you sent'):
                                    l = l[8:].strip()
                                    if not l:
                                        continue

                                clean_lines.append(l)

                            text_content = "\n".join(clean_lines).strip()

                            if not text_content:
                                continue

                            now_dt = datetime.datetime.now()

                            # Reject messages older than one hour; only mark processed if timestamp is actually rendered.
                            if not is_recent_label(aria_label, now_dt):
                                has_ts = bool(re.search(
                                    r"\b(\d{1,2}:\d{2}|yesterday|monday|tuesday|wednesday|thursday|friday|saturday|sunday|jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec|202[0-9])\b",
                                    aria_label,
                                    re.IGNORECASE
                                ))
                                if has_ts:
                                    self.processed_ids.append(msg_id)
                                continue

                            # Mark processed only after text_content and recent timestamp are both confirmed.
                            self.processed_ids.append(msg_id)

                            now_str = now_dt.strftime("%Y-%m-%d %H:%M:%S")

                            sender = "Unknown"

                            if aria_label:
                                label_clean = re.sub(
                                    r"^At\s+\d{1,2}:\d{2}(?::\d{2})?\s*(?:AM|PM)?,?\s*",
                                    "",
                                    aria_label,
                                    flags=re.IGNORECASE
                                ).strip()

                                m_said = re.search(
                                    r"^(.*?)\s+said", label_clean, re.IGNORECASE
                                )
                                m_sent = re.search(
                                    r"^(.*?)\s+sent", label_clean, re.IGNORECASE
                                )

                                if m_said:
                                    sender = m_said.group(1).strip()
                                elif m_sent:
                                    sender = m_sent.group(1).strip()
                                elif ":" in label_clean:
                                    sender = label_clean.split(":", 1)[0].strip()
                                else:
                                    sender = label_clean.strip()

                            if (
                                not sender
                                or sender.lower() == "unknown"
                                or re.match(r"^At\s+\d{1,2}:", sender, re.IGNORECASE)
                            ):
                                sender = real_name

                            lower_text = text_content.lower()

                            if (
                                f"{USER_CLEAN_NAME.lower()}'s ai companion" in lower_text
                                or "-logic" in lower_text
                                or "- logic" in lower_text
                            ):
                                continue

                            # Only recent messages enter the pending buffer.
                            self.pending_buffer.append({
                                "timestamp": now_str,
                                "sender": sender,
                                "content": text_content,
                                "message_id": msg_id
                            })

                            # Only trigger when Logic is mentioned.
                            if not (
                                re.search(r"\blogic\b", text_content, re.IGNORECASE)
                                or re.search(r"\blogic\b", aria_label, re.IGNORECASE)
                            ):
                                continue

                            self.msg_queue.extend(self.pending_buffer)
                            self.pending_buffer.clear()

                            logger.info(
                                f"Trigger match found in '{real_name}' "
                                f"[{msg_id}]: {text_content}"
                            )

                            # Collect up to 8 PREVIOUS messages, filtering by age.
                            recent_context = []

                            previous_nodes = msg_nodes[
                                max(0, node_index - 8):node_index
                            ]

                            for prev in previous_nodes:
                                try:
                                    t = prev.text.strip()
                                    label = (
                                        prev.get_attribute("aria-label") or ""
                                    ).replace('\u202f', ' ').replace(
                                        '\xa0', ' '
                                    ).replace('\u200e', '').strip()

                                    if not t or not is_recent_label(label, now_dt):
                                        continue

                                    recent_context.append(f"[{label}] {t}")

                                except Exception:
                                    continue

                            injection_queue.append({
                                "inbox": real_name,
                                "message_id": msg_id,
                                "sender_label": aria_label,
                                "content": text_content,
                                "recent_chat": recent_context,
                                "timestamp": now_str
                            })

                        except StaleElementReferenceException:
                            continue
                        except Exception as e:
                            logger.error(f"Error parsing node: {e}")

            except Exception as e:
                err_str = str(e).lower()

                if any(sig in err_str for sig in (
                    "invalid session id",
                    "disconnected",
                    "chrome not reachable",
                    "target window already closed",
                    "session deleted"
                )):
                    logger.warning(
                        "Brave disconnected during multi-inbox monitoring."
                    )

                    global _active_bot
                    self.driver.service.stop()
                    _active_bot = None
                    start_monitor_service(current_inbox_name)
                    return
                
                else:
                    logger.error(f"Error in monitor loop: {e}")

            self.stop_event.wait(5)


def start_monitor_service(inbox_name):
    global _active_bot, current_inbox_name
    current_inbox_name = inbox_name
    if _active_bot:
        if _is_driver_alive(_active_bot.driver):
            logger.info(f"Active monitor found. Switching target to '{inbox_name}'...")
            _active_bot.connect_inbox(inbox_name)
            _active_bot.start_monitoring()
            return _active_bot
        logger.warning("Existing monitor driver is dead. Cleaning up and restarting...")
        try:
            _active_bot.stop()
        except Exception:
            pass
        try:
            if _active_bot.driver and _active_bot.driver.service:
                _active_bot.driver.service.stop()
        except Exception:
            pass
        _active_bot = None

    bot = MessengerBot(target_chat=inbox_name)
    if bot.connect_inbox(inbox_name):
        bot.start_monitoring()
        _active_bot = bot
        return bot
    return None


if __name__ == "__main__":
    target = sys.argv[1] if len(sys.argv) > 1 else USER_CLEAN_NAME
    bot = start_monitor_service(target)
    current_inbox_name = target
    if bot:
        try:
            while True:
                batch = _active_bot.poll_new_messages(timeout=5) if _active_bot else []
                if batch:
                    print(batch, flush=True)
        except KeyboardInterrupt:
            bot.stop()
