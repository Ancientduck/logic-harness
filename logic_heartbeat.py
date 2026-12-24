"""
Logic Heartbeat & Presence Monitor
Author: LOGIC / Apurbo
"""

import ctypes
import os
import re
import subprocess
import sys
import threading
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta
from pathlib import Path
from dotenv import load_dotenv

current_dir =  Path(__file__).resolve().parent

LOGIC_TOOLS_DIR = current_dir / "logic_tools"

QUIET_SUBSTRINGS = [
    "no unread messages",
    "no unread emails",
    "no new notifications",
    "no notifications found",
    "device not found",
    "adb server",
    "daemon not running",
    "error running adb command",
    "no events found",
]

SCHEDULE_WINDOW_MINUTES = 30
# Feature toggles for background monitoring (True to enable, False to disable)
ENABLE_SCHEDULE_CHECK = True
ENABLE_GMAIL_CHECK = False
ENABLE_MESSENGER_CHECK = True
ENABLE_PHONE_CHECK = False

MAX_SEEN = 500


class LASTINPUTINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", ctypes.c_uint),
        ("dwTime", ctypes.c_uint),
    ]


AUDIO_CONFIRM_SECONDS = 2.0
AUDIO_PEAK_THRESHOLD = 0.0001
AUDIO_IGNORE_PROCS = {"piper.exe", "python.exe", "pythonw.exe"}
ES_DISPLAY_REQUIRED = 0x00000002
SYSTEM_EXECUTION_STATE = 16


def get_idle_duration_seconds() -> float:
    lii = LASTINPUTINFO()
    lii.cbSize = ctypes.sizeof(LASTINPUTINFO)
    if not ctypes.windll.user32.GetLastInputInfo(ctypes.byref(lii)):
        return 0.0
    millis = (ctypes.windll.kernel32.GetTickCount() - lii.dwTime) & 0xFFFFFFFF
    return max(0.0, millis / 1000.0)


def is_display_keep_awake() -> bool:
    """True if an app holds ES_DISPLAY_REQUIRED (video players/browsers) or D3D fullscreen."""
    try:
        state = ctypes.c_ulong(0)
        res = ctypes.windll.powrprof.CallNtPowerInformation(
            SYSTEM_EXECUTION_STATE, None, 0, ctypes.byref(state), ctypes.sizeof(state)
        )
        if res == 0 and (state.value & ES_DISPLAY_REQUIRED):
            return True
    except Exception:
        pass
    try:
        qstate = ctypes.c_int(0)
        res = ctypes.windll.shell32.SHQueryUserNotificationState(ctypes.byref(qstate))
        # 3 = QUNS_RUNNING_D3D_FULL_SCREEN, 4 = QUNS_PRESENTATION_MODE
        if res == 0 and qstate.value in (3, 4):
            return True
    except Exception:
        pass
    return False


def is_audio_playing() -> bool:
    """True if a non-ignored app process has an active audio session outputting sound."""
    try:
        from pycaw.pycaw import AudioUtilities, IAudioMeterInformation
    except Exception:
        return False

    my_pid = os.getpid()
    try:
        sessions = AudioUtilities.GetAllSessions()
        for session in sessions:
            if session.State != 1:  # AudioSessionStateActive
                continue
            proc = session.Process
            if proc is None:
                continue  # ignore System Sounds
            if proc.pid == my_pid:
                continue
            try:
                if proc.name().lower() in AUDIO_IGNORE_PROCS:
                    continue
            except Exception:
                continue
            try:
                meter = session._ctl.QueryInterface(IAudioMeterInformation)
                if meter.GetPeakValue() > AUDIO_PEAK_THRESHOLD:
                    return True
            except Exception:
                continue
    except Exception:
        return False
    return False







from logic_modules.messenger_chat_monitor import MessengerBot

chat_bot = None

class Heart:
    def __init__(self, afk_threshold_seconds: int = 600):
        self.afk_threshold = afk_threshold_seconds
        self.is_afk = False
        self.afk_start_time = None
        self._pending_presence_alert = None
        self._lock = threading.Lock()
        self._seen = OrderedDict()

        self._monitor_thread = threading.Thread(target=self._afk_loop, daemon=True)
        self._monitor_thread.start()
        self.chat_monitor_turned_on_From_here = False


    def chat_monitor_bot(self, stop_event=None):
        global chat_bot
        bot = None

        try:
            bot = MessengerBot()
            chat_bot = bot
            bot.start(USER_INBOX_NAME)
            self.chat_monitor_turned_on_From_here = True

            while (not stop_event.is_set()) if stop_event is not None else (chat_bot is bot):
                msg = bot.get_injection()
                if msg:
                    yield msg
                if stop_event is not None:
                    if stop_event.wait(5):
                        break
                else:
                    time.sleep(5)
        finally:
            if bot is not None:
                try:
                    bot.stop()
                except Exception:
                    pass
            if self.chat_monitor_turned_on_From_here:
                try:
                    kill_brave_from_here()
                except Exception:
                    pass
                self.chat_monitor_turned_on_From_here = False
            if chat_bot is bot:
                chat_bot = None

    def _afk_loop(self):
        com_initialized = False
        try:
            import comtypes
            comtypes.CoInitialize()
            com_initialized = True
        except Exception:
            pass

        next_media_check_ts = 0.0
        last_media_active_ts = None
        pending_audio_confirm = False

        try:
            while True:
                time.sleep(1.0)
                input_idle = get_idle_duration_seconds()
                now_mono = time.monotonic()

                with self._lock:
                    currently_afk = self.is_afk

                if not currently_afk:
                    if input_idle < self.afk_threshold:
                        # Active input: skip media checks entirely and reset hold state
                        next_media_check_ts = 0.0
                        last_media_active_ts = None
                        pending_audio_confirm = False
                    elif now_mono >= next_media_check_ts:
                        # Only probe media once the idle timer actually hits the threshold
                        if is_display_keep_awake():
                            pending_audio_confirm = False
                            last_media_active_ts = now_mono
                            next_media_check_ts = now_mono + self.afk_threshold
                        elif is_audio_playing():
                            if pending_audio_confirm:
                                pending_audio_confirm = False
                                last_media_active_ts = now_mono
                                next_media_check_ts = now_mono + self.afk_threshold
                            else:
                                # Re-check once shortly after to ignore brief notification dings
                                pending_audio_confirm = True
                                next_media_check_ts = now_mono + AUDIO_CONFIRM_SECONDS
                        else:
                            pending_audio_confirm = False
                            if last_media_active_ts is not None:
                                idle_for = max(0.0, now_mono - last_media_active_ts)
                            else:
                                idle_for = input_idle
                            with self._lock:
                                if not self.is_afk:
                                    self.is_afk = True
                                    self.afk_start_time = datetime.now() - timedelta(seconds=idle_for)
                            next_media_check_ts = 0.0
                            last_media_active_ts = None
                else:
                    # Only real user input wakes from AFK so random alerts/autoplay don't trigger it
                    if input_idle < 3.0:
                        with self._lock:
                            away = datetime.now() - (self.afk_start_time or datetime.now())
                            secs = int(away.total_seconds())
                            mins = max(1, secs // 60)
                            self._pending_presence_alert = (
                                f"User is back, system was idle for ~{secs} second(s) (~{mins} min)."
                            )
                            self.is_afk = False
                            self.afk_start_time = None
        finally:
            if com_initialized:
                try:
                    import comtypes
                    comtypes.CoUninitialize()
                except Exception:
                    pass

    def pop_presence_alert(self):
        with self._lock:
            alert = self._pending_presence_alert
            self._pending_presence_alert = None
            return alert

    @staticmethod
    def _run_script(script_name: str, args: list = None, timeout: int = 25) -> str:
        script_path = os.path.join(LOGIC_TOOLS_DIR, script_name)
        if not os.path.isfile(script_path):
            return ""

        cmd = [sys.executable, script_path] + (args or [])
        try:
            env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUTF8="1", PYTHONLEGACYWINDOWSSTDIO="0")
            res = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                                  errors="replace", timeout=timeout, env=env)
            raw = res.stdout.strip()
            clean_lines = [
                line for line in raw.splitlines()
                if not line.strip().startswith("DevTools listening on ws://")
            ]
            out = "\n".join(clean_lines).strip()
            if not out and res.returncode != 0:
                err = (res.stderr or "").strip().splitlines()
                out = "Error executing {}: {}".format(
                    script_name, err[-1] if err else "exit {}".format(res.returncode)
                )
            return out
        except subprocess.TimeoutExpired:
            return ""
        except Exception as e:
            return f"Error executing {script_name}: {e}"

    @staticmethod
    def _is_quiet(text: str) -> bool:
        if not text:
            return True
        low = text.lower().strip()
        return any(q in low for q in QUIET_SUBSTRINGS)

    @staticmethod
    def _is_error(text: str) -> bool:
        if not text:
            return False
        low = text.lower()
        return (
            low.startswith("error executing")
            or "traceback (most recent call last)" in low
            or "syntaxerror" in low
        )

    def check_schedule(self) -> str:
        out = self._run_script("get_schedule.py")
        if self._is_quiet(out):
            return ""

        now = datetime.now()
        upcoming_lines = []
        in_upcoming = False

        for line in out.splitlines():
            s = line.strip()
            if "Upcoming:" in s:
                in_upcoming = True
                continue
            if in_upcoming:
                if not s or s.startswith("---") or s.startswith("Past:"):
                    break
                upcoming_lines.append(s)

        time_pattern = re.compile(r"(\d{1,2}:\d{2}\s*(?:AM|PM))", re.IGNORECASE)
        imminent = []

        for event in upcoming_lines:
            m = time_pattern.findall(event)
            if not m:
                continue
            try:
                event_dt = datetime.strptime(m[0].upper(), "%I:%M %p").replace(
                    year=now.year, month=now.month, day=now.day
                )
            except Exception:
                continue

            diff = (event_dt - now).total_seconds() / 60.0
            if diff < 0:
                continue
            if diff <= SCHEDULE_WINDOW_MINUTES:
                imminent.append(f"{event} (in {int(diff)}m)")

        return "\n".join(imminent)

    def check_schedule_safe(self) -> str:
        if not ENABLE_SCHEDULE_CHECK:
            return ""
        try:
            return self.check_schedule()
        except Exception as e:
            return f"Schedule check failed: {e}. Note: If not configured or unwanted, ask LOGIC to disable ENABLE_SCHEDULE_CHECK in logic_heartbeat.py."

    def check_gmail(self) -> str:
        if not ENABLE_GMAIL_CHECK:
            return ""
        try:
            out = self._run_script("check_gmail.py")
            if self._is_error(out) or "token" in out.lower() or "credential" in out.lower() or "error" in out.lower() or "not found" in out.lower():
                return f"{out}\n(Note: If Gmail credentials are missing or not configured, ask LOGIC to set ENABLE_GMAIL_CHECK = False in logic_heartbeat.py)"
            return out
        except Exception as e:
            return f"Gmail check encountered an error: {e}. Ask LOGIC to set ENABLE_GMAIL_CHECK = False in logic_heartbeat.py if unconfigured."

    def check_messenger(self) -> str:
        if not ENABLE_MESSENGER_CHECK:
            return ""
        try:
            out = self._run_script("read_messenger_unread_messages.py", timeout=30)
            if self._is_error(out) or "error" in out.lower() or "not found" in out.lower():
                return f"{out}\n(Note: If Messenger is not configured or signed in, ask LOGIC to set ENABLE_MESSENGER_CHECK = False in logic_heartbeat.py)"
            return out
        except Exception as e:
            return f"Messenger check failed: {e}. Ask LOGIC to set ENABLE_MESSENGER_CHECK = False in logic_heartbeat.py if unconfigured."

    def check_phone(self) -> str:
        if not ENABLE_PHONE_CHECK:
            return ""
        try:
            out = self._run_script("get_phone_notifications.py", timeout=15)
            if self._is_error(out) or "adb" in out.lower() or "error" in out.lower() or "offline" in out.lower():
                return f"{out}\n(Note: If phone/ADB is not connected, ask LOGIC to set ENABLE_PHONE_CHECK = False in logic_heartbeat.py)"
            return out
        except Exception as e:
            return f"Phone check failed: {e}. Ask LOGIC to set ENABLE_PHONE_CHECK = False in logic_heartbeat.py if unconfigured."

    def _collect(self, section: str, out: str, results: dict):
        if not out:
            return
        if self._is_error(out):
            results.setdefault("Diagnostics", []).append(f"[{section}] {out}")
            return
        if self._is_quiet(out):
            return
        results.setdefault(section, []).append(out)

    def beat(self, checks: dict) -> dict:
        """Run only the supplied checks. Key = section name, value = callable."""
        if not checks:
            return {}
        results = {}
        with ThreadPoolExecutor(max_workers=len(checks)) as pool:
            futures = {pool.submit(fn): name for name, fn in checks.items()}
            for fut in as_completed(futures):
                name = futures[fut]
                try:
                    out = fut.result()
                except Exception as e:
                    out = f"Error executing {name}: {e}"
                self._collect(name, out, results)

        fresh = {}
        with self._lock:
            for section, chunks in results.items():
                keep = []
                for chunk in chunks:
                    key = (section, chunk.strip())
                    if key in self._seen:
                        self._seen.move_to_end(key)
                        continue
                    self._seen[key] = True
                    keep.append(chunk)
                if keep:
                    fresh[section] = "\n".join(keep)
            while len(self._seen) > MAX_SEEN:
                self._seen.popitem(last=False)

        return fresh


# ---------------------------------------------------------------- audit log
log_path = os.path.dirname(os.path.abspath(__file__)) +r"\logs"
PULSE_LOG = os.path.join(log_path, "logic_heartbeat.log")
LOG_MAX_BYTES = 512_000

def log_pulse(report: dict, label: str = ""):
    """Append every pulse to a rolling audit log so silent failures stay visible."""
    try:
        stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        tag = f"[{label}] " if label else ""
        if not report:
            entry = "[%s] %squiet\n" % (stamp, tag)
        else:
            lines = ["[%s] %sALERT" % (stamp, tag)]
            for section, content in report.items():
                for ln in str(content).splitlines():
                    lines.append("    <%s> %s" % (section, ln))
            entry = "\n".join(lines) + "\n"
        with open(PULSE_LOG, "a", encoding="utf-8") as f:
            f.write(entry)
        if os.path.getsize(PULSE_LOG) > LOG_MAX_BYTES:
            with open(PULSE_LOG, encoding="utf-8", errors="replace") as f:
                tail = f.readlines()[-2000:]
            with open(PULSE_LOG, "w", encoding="utf-8") as f:
                f.writelines(tail)
    except Exception:
        pass


# ---------------------------------------------------------------- scheduler
TICK_SECONDS = 5
CLOCK_SLOTS = (0, 30)            # heartbeat fires at :00 and :30
CLOCK_CATCHUP_MINUTES = 5        # still fire if we start slightly late
MESSAGE_SLOT_MINUTES = 10        # message sweep on :00 :10 :20 :30 :40 :50
MESSAGE_CATCHUP_MINUTES = 2      # tolerance for a late tick


def last_clock_slot(now, slots=CLOCK_SLOTS, catchup_minutes=CLOCK_CATCHUP_MINUTES):
    """Most recent aligned slot, or None if it is already too stale to be useful."""
    candidates = []
    for m in slots:
        slot = now.replace(minute=m, second=0, microsecond=0)
        if slot > now:
            slot -= timedelta(hours=1)
        candidates.append(slot)
    slot = max(candidates)
    if (now - slot).total_seconds() <= catchup_minutes * 60:
        return slot
    return None


def last_message_slot(now, interval_minutes=MESSAGE_SLOT_MINUTES,
                      catchup_minutes=MESSAGE_CATCHUP_MINUTES):
    """Most recent wall-clock message slot, or None if it is too stale."""
    slot = now.replace(minute=(now.minute // interval_minutes) * interval_minutes,
                       second=0, microsecond=0)
    if (now - slot).total_seconds() <= catchup_minutes * 60:
        return slot
    return None


def run_job(heart, label, checks):
    print("\n[%s: %s]" % (label, datetime.now().strftime("%I:%M:%S %p")))
    try:
        report = heart.beat(checks)
    except Exception as e:
        report = {"Diagnostics": "[%s] beat() failed: %s" % (label, e)}
    log_pulse(report, label)

    if report:
        print("=== %s Alert (%s) ===" % (label, datetime.now().strftime("%I:%M %p | %B %d, %Y")))
        for section, content in report.items():
            print("--- [%s] ---" % section)
            print(content)
            print()
    else:
        print("Status: All quiet.")
    return report



load_dotenv(current_dir / ".env")
raw_user = os.getenv("USER_NAME", "Apurbo")
USER_INBOX_NAME = re.sub(r"\s*\([^)]*\)", "", raw_user).strip()

def is_brave_on():
    import socket
    port = 9222
    with socket.socket(socket.AF_INET,socket.SOCK_STREAM) as s:
        s.settimeout(1.0) 
        return s.connect_ex(("127.0.0.1",port)) == 0


def kill_brave_from_here():
    import psutil
    if is_brave_on():
        for conn in psutil.net_connections(kind="inet"):
            if conn.laddr and conn.laddr.port == 9222 and conn.pid:
                try:
                    psutil.Process(conn.pid).terminate()
                    return True
                except Exception as e:
                    print(e)
        return False

def heart_beat_loop(user_input_queue):
       
        AFK_THRESHOLD_SECONDS = 600
        PRESENCE_POLL_SECONDS = 5
        heart = Heart(afk_threshold_seconds=AFK_THRESHOLD_SECONDS)
    
        monitor_lock = threading.Lock()
        monitor_state = {"thread": None, "stop": None, "cooldown_until": 0.0}

        def check_afk_monitor():
            if heart.is_afk:
                with monitor_lock:
                    t = monitor_state["thread"]
                    if (t is not None and t.is_alive()) or time.monotonic() < monitor_state["cooldown_until"]:
                        return
                    stop_event = threading.Event()
                    monitor_state["stop"] = stop_event
                    gen = heart.chat_monitor_bot(stop_event)

                    def worker():
                        try:
                            while not stop_event.is_set():
                                try:
                                    msg = next(gen)
                                except StopIteration:
                                    break
                                if msg:
                                    print(f"\nsend:\n{msg}")
                                    user_input_queue.put(
                                        f"SYSTEM: User is AFK,Reply to the inbox {USER_INBOX_NAME} using send_message_to_messenger tool, Context: {msg}"
                                    )
                        except Exception as e:
                            sys.stderr.write(f"[TUI] AFK chat monitor error: {e}\n")
                            with monitor_lock:
                                monitor_state["cooldown_until"] = time.monotonic() + 30.0
                        finally:
                            try:
                                gen.close()
                            except Exception:
                                pass
                            with monitor_lock:
                                if monitor_state["stop"] is stop_event:
                                    monitor_state["stop"] = None

                    worker_thread = threading.Thread(
                        target=worker, daemon=True, name="logic-afk-chat-monitor"
                    )
                    monitor_state["thread"] = worker_thread
                    worker_thread.start()
            else:
                with monitor_lock:
                    monitor_state["cooldown_until"] = 0.0
                    if monitor_state["stop"] is not None:
                        monitor_state["stop"].set()


        def _forward_presence_alerts() -> None:
            while True:
                try:
                    presence = heart.pop_presence_alert()
                    if presence:
                        user_input_queue.put(f"SYSTEM:{presence}")
                except Exception as e:
                    sys.stderr.write(
                        f"[TUI] presence alert forwarding error: {e}\n"
                    )
                time.sleep(PRESENCE_POLL_SECONDS)

        try:
            threading.Thread(
                target=_forward_presence_alerts,
                daemon=True,
                name="logic-presence-alert-forwarder",
            ).start()
        except Exception as e:
            sys.stderr.write(
                f"[TUI] presence forwarder start failed: {e}\n"
            )
            return

        def _run(label: str, checks: dict) -> None:
            """Run one cadence, log it, and push any fresh report to the UI."""
            try:
                report = heart.beat(checks)
            except Exception as e:
                report = {"Diagnostics": f"[{label}] beat() failed: {e}"}
            log_pulse(report, label)
            if report:
                formatted = "\n\n".join(
                    f"[{sec}]\n{text}" for sec, text in report.items()
                )
                user_input_queue.put(
                    f"SYSTEM: {label} Report:\n{formatted}"
                )

        # Seed with the slots already in progress so a TUI restart never
        # fires a job immediately. Jobs run only when a *new* slot begins.
        last_slot = last_clock_slot(datetime.now())
        last_message_slot_seen = last_message_slot(datetime.now())

        while True:
            try:
                check_afk_monitor()
                now = datetime.now()

                slot = last_clock_slot(now)
                if slot is not None and slot != last_slot:
                    last_slot = slot
                    sched_checks = {}
                    if ENABLE_SCHEDULE_CHECK:
                        sched_checks["Schedule"] = heart.check_schedule_safe
                    if sched_checks:
                        _run("Schedule", sched_checks)

                msg_slot = last_message_slot(now)
                if msg_slot is not None and msg_slot != last_message_slot_seen:
                    last_message_slot_seen = msg_slot
                    msg_checks = {}
                    if ENABLE_GMAIL_CHECK:
                        msg_checks["Gmail"] = heart.check_gmail
                    if ENABLE_MESSENGER_CHECK:
                        msg_checks["Messenger"] = heart.check_messenger
                    if ENABLE_PHONE_CHECK:
                        msg_checks["Phone Notifications"] = heart.check_phone
                    if msg_checks:
                        _run("Messages", msg_checks)

            except Exception as e:
                sys.stderr.write(f"[TUI] heartbeat error: {e}\n")

            time.sleep(TICK_SECONDS)



if __name__ == "__main__":
    import queue
    user_input_queue = queue.Queue()
    heart_beat_loop(user_input_queue)

