import argparse
import concurrent.futures
import platform
import socket
import struct
import subprocess
import sys
import time

MDNS_ADDR = "224.0.0.251"
MDNS_PORT = 5353
ADB_TLS_SERVICE = "_adb-tls-connect._tcp.local"
CREATE_NO_WINDOW = subprocess.CREATE_NO_WINDOW if platform.system().lower() == "windows" else 0


def run_adb(*args, timeout=10):
    return subprocess.run(
        ["adb", *args],
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        creationflags=CREATE_NO_WINDOW,
    )


def get_local_subnet():
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("8.8.8.8", 80))
            local_ip = s.getsockname()[0]
            return ".".join(local_ip.split(".")[:3]) + "."
    except Exception:
        return "192.168.0."


def get_connected_devices():
    """Return list of (serial, state) from `adb devices`."""
    try:
        res = run_adb("devices", timeout=8)
    except Exception as e:
        print(f"[!] adb devices failed: {e}")
        return None
    if res.returncode != 0:
        print(f"[!] adb devices returned {res.returncode}: {res.stderr.strip()}")
        return None
    devices = []
    for line in res.stdout.splitlines()[1:]:
        line = line.strip()
        if not line:
            continue
        parts = line.split()
        if len(parts) >= 2:
            devices.append((parts[0], parts[1]))
    return devices


def get_hw_serial(transport):
    try:
        res = run_adb("-s", transport, "shell", "getprop", "ro.serialno", timeout=5)
        if res.returncode == 0:
            val = res.stdout.strip()
            if val:
                return val
    except Exception:
        pass
    return None


def dedupe_devices(active_serials):
    """If the same physical phone is attached via both TLS mDNS and ip:port, disconnect the extra ip:port."""
    if len(active_serials) < 2:
        return active_serials

    by_hw = {}
    for s in active_serials:
        hw = get_hw_serial(s)
        if hw:
            by_hw.setdefault(hw, []).append(s)

    kept = set(active_serials)
    for hw, transports in by_hw.items():
        if len(transports) <= 1:
            continue
        # Prefer built-in mDNS TLS transport (it auto-reconnects) over raw ip:port; otherwise keep first.
        preferred = next((t for t in transports if "_adb-tls-connect._tcp" in t), transports[0])
        for t in transports:
            if t == preferred:
                continue
            if ":" in t:
                print(f"[*] Disconnecting duplicate transport {t} (same device {hw} as {preferred})...")
                try:
                    run_adb("disconnect", t, timeout=5)
                    kept.discard(t)
                except Exception as e:
                    print(f"[!] Failed to disconnect duplicate {t}: {e}")
    return [s for s in active_serials if s in kept]


def discover_via_adb_mdns():
    endpoints = []
    try:
        res = run_adb("mdns", "services", timeout=5)
        if res.returncode == 0:
            for line in res.stdout.splitlines():
                if "_adb-tls-connect._tcp" not in line:
                    continue
                parts = line.split()
                addr = parts[-1]
                if ":" in addr:
                    ip, port_s = addr.rsplit(":", 1)
                    if port_s.isdigit():
                        endpoints.append((ip, int(port_s), "adb-mdns"))
    except Exception:
        pass
    return endpoints


def _read_dns_name(buf, offset):
    labels = []
    jumped = False
    orig = offset
    seen = set()
    while offset < len(buf):
        if offset in seen:
            break
        seen.add(offset)
        ln = buf[offset]
        if ln == 0:
            offset += 1
            break
        if (ln & 0xC0) == 0xC0:
            if offset + 1 >= len(buf):
                break
            if not jumped:
                orig = offset + 2
            offset = ((ln & 0x3F) << 8) | buf[offset + 1]
            jumped = True
        else:
            offset += 1
            labels.append(buf[offset:offset + ln].decode("utf-8", "replace"))
            offset += ln
    return ".".join(labels), (orig if jumped else offset)


def discover_via_raw_mdns(timeout=2.0):
    """Send raw UDP multicast PTR query for _adb-tls-connect._tcp.local. and parse SRV+A records."""
    qname = b"".join(bytes([len(p)]) + p.encode("ascii") for p in ADB_TLS_SERVICE.split(".")) + b"\x00"
    packet = struct.pack("!HHHHHH", 0, 0, 1, 0, 0, 0) + qname + struct.pack("!HH", 12, 1)

    srvs = []
    ips = {}
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        sock.bind(("", 0))
        sock.sendto(packet, (MDNS_ADDR, MDNS_PORT))
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            sock.settimeout(max(0.05, end - time.monotonic()))
            try:
                data, sender = sock.recvfrom(4096)
            except socket.timeout:
                break
            except OSError:
                break
            if len(data) < 12:
                continue
            _, _, qdcount, ancount, nscount, arcount = struct.unpack("!HHHHHH", data[:12])
            off = 12
            for _ in range(qdcount):
                _, off = _read_dns_name(data, off)
                off += 4
            for _ in range(ancount + nscount + arcount):
                name, off = _read_dns_name(data, off)
                if off + 10 > len(data):
                    break
                rtype, _rclass, _ttl, rdlen = struct.unpack("!HHIH", data[off:off + 10])
                off += 10
                rdata_off = off
                off += rdlen
                if off > len(data):
                    break
                if rtype == 33 and rdlen >= 6:  # SRV
                    _prio, _weight, port = struct.unpack("!HHH", data[rdata_off:rdata_off + 6])
                    target, _ = _read_dns_name(data, rdata_off + 6)
                    if "_adb-tls-connect._tcp" in name.lower():
                        srvs.append((target.lower(), port, sender[0]))
                elif rtype == 1 and rdlen == 4:  # A
                    ips[name.lower()] = socket.inet_ntoa(data[rdata_off:rdata_off + 4])
    except OSError as e:
        print(f"[!] mDNS query error: {e}")
    finally:
        sock.close()

    endpoints = []
    seen = set()
    for target, port, sender_ip in srvs:
        ip = ips.get(target, sender_ip)
        if (ip, port) not in seen:
            seen.add((ip, port))
            endpoints.append((ip, port, "raw-mdns"))
    return endpoints


def ping_ip(ip):
    is_windows = platform.system().lower() == "windows"
    param = "-n" if is_windows else "-c"
    timeout_param = "-w" if is_windows else "-W"
    timeout_val = "250" if is_windows else "1"
    try:
        res = subprocess.run(
            ["ping", param, "1", timeout_param, timeout_val, ip],
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=3,
            creationflags=CREATE_NO_WINDOW,
        )
        return ip if res.returncode == 0 else None
    except Exception:
        return None


def discover_via_port_5555():
    base = get_local_subnet()
    with concurrent.futures.ThreadPoolExecutor(max_workers=64) as executor:
        live_ips = [ip for ip in executor.map(ping_ip, [f"{base}{i}" for i in range(1, 255)]) if ip]

    endpoints = []
    for ip in live_ips:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.settimeout(0.4)
            try:
                s.connect((ip, 5555))
                endpoints.append((ip, 5555, "tcp-5555"))
            except OSError:
                pass
    return endpoints


def connect_and_verify(ip, port):
    target = f"{ip}:{port}"
    try:
        res = run_adb("connect", target, timeout=10)
    except Exception as e:
        print(f"[!] adb connect {target} error: {e}")
        return False
    out = (res.stdout + " " + res.stderr).strip()
    print(f"    adb connect {target} -> {out}")
    lower = out.lower()
    if res.returncode != 0 or ("connected to" not in lower and "already connected to" not in lower):
        return False

    time.sleep(0.3)
    devices = get_connected_devices() or []
    active = [s for s, st in devices if st == "device"]
    if target in active:
        dedupe_devices(active)
        return True
    if any("_adb-tls-connect._tcp" in s for s in active):
        dedupe_devices(active)
        return True
    return False


def restart_adb_server():
    print("[*] Restarting ADB server...")
    try:
        run_adb("kill-server", timeout=8)
        run_adb("start-server", timeout=10)
        time.sleep(1.5)
    except Exception as e:
        print(f"[!] Failed to restart ADB server: {e}")


def attempt_reconnect():
    devices = get_connected_devices()
    if devices is None:
        restart_adb_server()
        devices = get_connected_devices() or []

    active = [s for s, st in devices if st == "device"]
    if active:
        kept = dedupe_devices(active)
        print(f"[+] Already connected: {', '.join(kept)}")
        return True

    # 1. Built-in adb mDNS
    candidates = discover_via_adb_mdns()
    # 2. Raw multicast mDNS (works even when adb mdns services returns empty)
    if not candidates:
        candidates = discover_via_raw_mdns(timeout=2.0)
    # 3. Legacy TCP 5555 fallback scan
    if not candidates:
        print("[*] No mDNS ADB service found; scanning subnet for port 5555...")
        candidates = discover_via_port_5555()

    for ip, port, source in candidates:
        print(f"[+] Found ADB endpoint {ip}:{port} via {source}. Connecting...")
        if connect_and_verify(ip, port):
            return True

    return False


def main():
    parser = argparse.ArgumentParser(description="Wireless ADB Reconnector")
    parser.add_argument("--retries", type=int, default=3, help="Max reconnect attempts (default: 3)")
    parser.add_argument("--delay", type=float, default=2.0, help="Seconds between attempts")
    parser.add_argument("--loop", action="store_true", help="Retry indefinitely until connected")
    args = parser.parse_args()

    print("[*] Starting Wireless ADB Reconnector...")
    attempt = 0
    while args.loop or attempt < args.retries:
        attempt += 1
        if attempt_reconnect():
            print("[+] Wireless ADB ready.")
            return 0
        if not args.loop and attempt >= args.retries:
            break
        if attempt == max(1, args.retries - 1):
            restart_adb_server()
            # Check if restarting ADB server triggered auto-mDNS reconnect
            devices = get_connected_devices() or []
            active = [s for s, st in devices if st == "device"]
            if active:
                kept = dedupe_devices(active)
                print(f"[+] Connected after server restart: {', '.join(kept)}")
                return 0
        time.sleep(args.delay)

    print("[-] Failed to connect to any wireless ADB device.")
    return 1


if __name__ == "__main__":
    sys.exit(main())
