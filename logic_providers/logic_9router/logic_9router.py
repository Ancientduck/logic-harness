"""Headless bootstrap for the 9Router provider proxy."""
import os
import socket
import subprocess
import tempfile
import time
import win32api
import win32con
from pathlib import Path
from urllib.parse import urlparse
import win32job

def _load_base_url():
    cfg = Path(__file__).resolve().parent / "config.txt"
    if cfg.is_file():
        for raw_line in cfg.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            if key.strip().lower() == "base_url":
                return val.split("#", 1)[0].strip().strip("\"'")
    raise RuntimeError(f"Missing base_url in {cfg}")

_router_job = None

BASE_URL = _load_base_url()
ROUTER_URL = BASE_URL
_parsed_url = urlparse(BASE_URL)
ROUTER_HOST = _parsed_url.hostname or "127.0.0.1"
ROUTER_PORT = _parsed_url.port or 20128
ROUTER_CMD = "9router"
ROUTER_NAME = "9Router"
ROUTER_START_TIMEOUT = 45
LAUNCH_COOLDOWN = 45  # never spawn twice within this window (cross-process)

MARKER = os.path.join(tempfile.gettempdir(), "logic_router_launch.marker")


def _is_router_running():
    try:
        with socket.create_connection((ROUTER_HOST, ROUTER_PORT), timeout=0.2):
            return True
    except OSError:
        return False


def _kill_on_close_job():
    global _router_job
    if _router_job is None:
        j = win32job.CreateJobObject(None, "")
        info = win32job.QueryInformationJobObject(
            j, win32job.JobObjectExtendedLimitInformation
        )
        info["BasicLimitInformation"]["LimitFlags"] |= (
            win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        )
        win32job.SetInformationJobObject(
            j, win32job.JobObjectExtendedLimitInformation, info
        )
        _router_job = j
    return _router_job


def _adopt_running_router():
    # VBS-started router isn't our child — drag it into the job anyway
    import win32com.client

    wmi = win32com.client.GetObject("winmgmts://./root/cimv2")
    for p in wmi.ExecQuery(
        "SELECT ProcessId, CommandLine FROM Win32_Process WHERE Name='node.exe'"
    ):
        if "9router" in (p.CommandLine or ""):
            h = None
            try:
                h = win32api.OpenProcess(
                    win32con.PROCESS_SET_QUOTA | win32con.PROCESS_TERMINATE,
                    False,
                    int(p.ProcessId),
                )
                win32job.AssignProcessToJobObject(_kill_on_close_job(), h)
            except Exception:
                pass
            finally:
                if h is not None:
                    win32api.CloseHandle(h)


def _launch_router_hidden():
    with open(MARKER, "w") as f:
        f.write(str(time.time()))
    print(f"[{ROUTER_NAME}] Launching hidden...")
    proc = subprocess.Popen(
        ["cmd", "/c", ROUTER_CMD, "--skip-update", "--no-browser"],
        creationflags=subprocess.CREATE_NO_WINDOW,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    # from now on, this process AND any children it spawns die with LOGIC
    win32job.AssignProcessToJobObject(_kill_on_close_job(), int(proc._handle))


def _wait_for_router():
    deadline = time.monotonic() + ROUTER_START_TIMEOUT
    while time.monotonic() < deadline:
        if _is_router_running():
            return True
        time.sleep(0.25)
    return False


def stop_router():
    ps_cmd = (
        "Get-CimInstance Win32_Process -Filter \"Name='node.exe'\" | "
        "Where-Object { $_.CommandLine -match '9router' } | "
        "ForEach-Object { Stop-Process -Id $_.ProcessId -Force }"
    )
    subprocess.run(
        ["powershell", "-NoProfile", "-Command", ps_cmd],
        capture_output=True,
    )

    # fallback: catch a survivor whose cmdline doesn't mention 9router
    out = subprocess.run(
        ["netstat", "-ano", "-p", "TCP"],
        capture_output=True,
        text=True,
    ).stdout
    pids = {
        line.split()[-1]
        for line in out.splitlines()
        if f":{ROUTER_PORT}" in line and "LISTENING" in line
    }
    for pid in pids:
        subprocess.run(["taskkill", "/F", "/PID", pid], capture_output=True)

    print(f"[{ROUTER_NAME}] Stopped.")


def start_router():
    if not _is_router_running():
        _launch_router_hidden()
        if not _wait_for_router():
            raise RuntimeError(f"{ROUTER_NAME} failed to start")
    else:
        print(f"[{ROUTER_NAME}] Already active.")
        _adopt_running_router()
    # NO atexit, NO watchdog — the job handle IS the lifecycle now


if __name__ == "__main__":
    start_router()
