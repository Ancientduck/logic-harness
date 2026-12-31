import datetime
import win32process
import win32api
import win32con
import win32gui
import win32com.client
import time
import os
import ctypes
import ctypes.wintypes
import threading
import uiautomation as auto
import urllib.parse
import comtypes
from pycaw.pycaw import AudioUtilities, IAudioMeterInformation

# Short global timeout so UI Automation doesn't hang the monitor
auto.uiautomation.SetGlobalSearchTimeout(0.3)

# GetTickCount is unsigned, ctypes reads it as signed by default
ctypes.windll.kernel32.GetTickCount.restype = ctypes.wintypes.DWORD


class LASTINPUTINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", ctypes.wintypes.UINT),
        ("dwTime", ctypes.wintypes.DWORD)
    ]


class ActivityMonitor:

    def __init__(self, ignored_processes=None, idle_threshold=300):
        self.ignored_processes = ignored_processes or [
            "windowsterminal.exe",
            "powershell.exe",
            "cmd.exe",
            "conhost.exe"
        ]

        self.browsers = {"chrome.exe", "msedge.exe", "brave.exe", "firefox.exe"}
        self.file_managers = {"explorer.exe", "rustyfiles.exe"}

        self.idle_threshold = idle_threshold
        self.is_idle = False

        self.last_hwnd = None
        self.last_title = ""
        self.last_proc_name = ""
        self.last_path = ""
        self.last_url = ""

        self.start_time = time.perf_counter()
        self.last_active = self.start_time  # last input or audio
        self.paused_at = None               # set while in an ignored window

        self.history = {}

    def get_idle_duration(self):
        """Seconds since last keyboard/mouse input."""
        lii = LASTINPUTINFO()
        lii.cbSize = ctypes.sizeof(LASTINPUTINFO)
        if ctypes.windll.user32.GetLastInputInfo(ctypes.byref(lii)):
            millis = (ctypes.windll.kernel32.GetTickCount() - lii.dwTime) & 0xFFFFFFFF
            return millis / 1000.0
        return 0.0

    def is_audio_playing(self):
        """Lightweight check via the default audio device peak meter."""
        try:
            device = AudioUtilities.GetSpeakers()
            if not device:
                return False
            device = getattr(device, "_dev", device)  # newer pycaw wraps it
            meter = device.Activate(
                IAudioMeterInformation._iid_,
                comtypes.CLSCTX_ALL,
                None
            )
            meter_info = meter.QueryInterface(IAudioMeterInformation)
            return meter_info.GetPeakValue() > 0.001
        except Exception:
            return False

    def check_user_idle(self):
        """Idle = no input past the threshold AND no audio."""
        inactivity = self.get_idle_duration()
        now = time.perf_counter()

        if inactivity < self.idle_threshold:
            self.last_active = now - inactivity
            return False

        if self.is_audio_playing():
            self.last_active = now
            return False

        return True

    def _get_process_name(self, hwnd):
        try:
            _, pid = win32process.GetWindowThreadProcessId(hwnd)
            handle = win32api.OpenProcess(
                win32con.PROCESS_QUERY_LIMITED_INFORMATION, False, pid
            )
            try:
                name = win32process.GetModuleFileNameEx(handle, 0)
            finally:
                win32api.CloseHandle(handle)
            return os.path.basename(name).lower()
        except Exception:
            return ""

    def _get_explorer_path(self, hwnd):
        try:
            shell = win32com.client.Dispatch("Shell.Application")
            for window in shell.Windows():
                try:
                    if int(window.HWND) == int(hwnd):
                        return window.Document.Folder.Self.Path
                except Exception:
                    continue
        except Exception:
            pass
        return ""

    def _get_rustyfiles_path(self, hwnd, title):
        try:
            tabs = auto.ControlFromHandle(hwnd).TabControl(searchDepth=1, Name="Tabs")
            if not tabs.Exists(0.2):
                return ""

            fallback = ""
            for tab in tabs.GetChildren():
                name = tab.Name
                if ":" not in name and not name.startswith("\\\\"):
                    continue  # not a folder path
                try:
                    if tab.GetSelectionItemPattern().IsSelected:
                        return name
                except Exception:
                    pass
                if os.path.basename(name.rstrip("\\")) == title:
                    fallback = name
            return fallback
        except Exception:
            return ""

    def _get_path(self, hwnd, title, proc_name):
        if proc_name == "explorer.exe":
            return self._get_explorer_path(hwnd)
        if proc_name == "rustyfiles.exe":
            return self._get_rustyfiles_path(hwnd, title)
        return ""

    def _get_browser_url(self, hwnd):
        try:
            edit = auto.ControlFromHandle(hwnd).EditControl(searchDepth=12)
            if not edit.Exists(0.5):
                return ""

            url = (edit.GetValuePattern().Value or "").strip()
            if not url or " " in url:
                return ""

            # Brave hides https://, so add it back for parsing
            parsed = urllib.parse.urlparse(url if "://" in url else "https://" + url)
            if parsed.path.startswith("/search"):
                return ""

            return url if len(url) <= 100 else url[:100] + "..."
        except Exception:
            return ""

    def format_time(self, seconds):
        seconds = int(seconds + 0.5)
        hours = seconds // 3600
        minutes = (seconds % 3600) // 60
        secs = seconds % 60

        res = []
        if hours > 0:
            res.append(f"{hours}h")
        if minutes > 0 or hours > 0:
            res.append(f"{minutes}m")
        res.append(f"{secs}s")
        return " ".join(res)

    def _close_segment(self, end):
        """Add time on the last window to history, return it."""
        if self.paused_at is not None:
            end = min(end, self.paused_at)
        elapsed = max(0.0, end - self.start_time)
        key = self.last_proc_name
        self.history[key] = self.history.get(key, 0) + elapsed
        return elapsed

    def monitor(self):
        with auto.UIAutomationInitializerInThread():
            while True:
                if self.check_user_idle():
                    if not self.is_idle:
                        self.is_idle = True
                        if self.last_hwnd:
                            elapsed = self._close_segment(self.last_active)
                            yield (
                                self.last_title, self.last_proc_name,
                                self.last_path, self.last_url,
                                elapsed, self.history[self.last_proc_name],
                                "IDLE", "idle", "", ""
                            )
                    time.sleep(1.0)
                    continue

                if self.is_idle:
                    self.is_idle = False
                    self.start_time = time.perf_counter()
                    self.paused_at = None

                hwnd = win32gui.GetForegroundWindow()
                title = win32gui.GetWindowText(hwnd)
                if hwnd == self.last_hwnd and title == self.last_title:
                    proc_name = self.last_proc_name
                else:
                    proc_name = self._get_process_name(hwnd)

                if proc_name in self.ignored_processes or not title.strip():
                    # stop the clock, keep the last window
                    if self.paused_at is None:
                        self.paused_at = time.perf_counter()

                elif hwnd != self.last_hwnd or title != self.last_title:
                    path = self._get_path(hwnd, title, proc_name)
                    url = self._get_browser_url(hwnd) if proc_name in self.browsers else ""

                    previous = None
                    if self.last_hwnd:
                        elapsed = self._close_segment(time.perf_counter())
                        previous = (
                            self.last_title, self.last_proc_name,
                            self.last_path, self.last_url,
                            elapsed, self.history[self.last_proc_name],
                            title, proc_name, path, url
                        )

                    self.last_hwnd = hwnd
                    self.last_title = title
                    self.last_proc_name = proc_name
                    self.last_path = path
                    self.last_url = url
                    self.start_time = time.perf_counter()
                    self.paused_at = None

                    if previous and previous[4] > 0.1:
                        yield previous

                elif self.paused_at is not None:
                    # back on the same window, skip the paused time
                    self.start_time += time.perf_counter() - self.paused_at
                    self.paused_at = None

                time.sleep(0.5)

    def _refresh_path(self):
        """Read the folder or URL again right when asked."""
        hwnd = self.last_hwnd
        proc = self.last_proc_name
        if not hwnd or proc not in self.file_managers | self.browsers:
            return

        with auto.UIAutomationInitializerInThread():
            if proc in self.browsers:
                self.last_url = self._get_browser_url(hwnd)
            else:
                path = self._get_path(hwnd, win32gui.GetWindowText(hwnd), proc)
                self.last_path = path or self.last_path

    def get_live_report(self):
        time_now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M")
        if not self.last_hwnd:
            return f"[Activity] {time_now} | No activity data yet |"

        self._refresh_path()

        current = 0.0
        total = self.history.get(self.last_proc_name, 0)

        if not self.is_idle:
            end = self.paused_at or time.perf_counter()
            current = max(0.0, end - self.start_time)
            total += current

        path_str = f" {self.last_path}" if self.last_path else ""
        url_str = f" {self.last_url}" if self.last_url else ""
        state = "last (now idle)" if self.is_idle else "current"

        return (
            f"[Activity] {time_now} | "
            f"{state}: {self.last_title} ({self.last_proc_name}){path_str}{url_str} | "
            f"+{self.format_time(current)} (total {self.format_time(total)}) |"
        )


monitor = ActivityMonitor()


if __name__ == "__main__":

    def worker():
        for (
            last_title, last_proc, last_path, last_url,
            elapsed, total, new_title, new_proc, new_path, new_url
        ) in monitor.monitor():
            print(
                f"\n[Activity] was: {last_title} ({last_proc}) {last_path} {last_url} | "
                f"+{monitor.format_time(elapsed)} (total {monitor.format_time(total)}) | "
                f"now: {new_title} ({new_proc}) {new_path} {new_url}"
            )

    threading.Thread(target=worker, daemon=True).start()

    print("Monitoring started. Press Enter for a live report, Ctrl+C to stop.")

    try:
        while True:
            input()
            print(monitor.get_live_report())
    except (KeyboardInterrupt, EOFError):
        print("Monitoring stopped.")
