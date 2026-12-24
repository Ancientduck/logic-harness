"""Lightweight update checker for LOGIC Harness.

Compares the local installed commit SHA against the GitHub repo's commit Atom
feed (no git, no GitHub account, no REST API rate limit) and returns the commit
messages introduced since the local version.

Can be imported (`check_for_updates()`) or run directly as a script.
"""

from __future__ import annotations

import argparse
import html
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

# Allow running directly regardless of current working directory
_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import config

ATOM_URL = f"https://github.com/{config.REPO_OWNER}/{config.REPO_NAME}/commits/{config.REPO_BRANCH}.atom"
_ATOM_NS = {"atom": "http://www.w3.org/2005/Atom"}


def get_local_sha() -> str | None:
    """Read local commit SHA from updater/.state.json, or fallback to .git HEAD."""
    if config.STATE_FILE.is_file():
        try:
            data = json.loads(config.STATE_FILE.read_text(encoding="utf-8"))
            sha = data.get("commit_sha", "")
            if re.fullmatch(r"[0-9a-f]{40}", sha):
                return sha
        except Exception:
            pass

    git_dir = config.LOGIC_ROOT / ".git"
    if git_dir.exists():
        try:
            out = subprocess.check_output(
                ["git", "-C", str(config.LOGIC_ROOT), "rev-parse", "HEAD"],
                text=True,
                stderr=subprocess.DEVNULL,
            ).strip()
            if re.fullmatch(r"[0-9a-f]{40}", out):
                return out
        except Exception:
            pass

    return None


def fetch_recent_commits(timeout: int = config.HTTP_TIMEOUT) -> list[dict]:
    """Fetch recent commits (newest first) from GitHub's Atom feed."""
    req = urllib.request.Request(
        ATOM_URL,
        headers={"User-Agent": config.USER_AGENT},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8", errors="replace")

    root = ET.fromstring(raw)
    commits: list[dict] = []
    for entry in root.findall("atom:entry", _ATOM_NS):
        entry_id = entry.findtext("atom:id", "", _ATOM_NS)
        sha = entry_id.rsplit("/", 1)[-1] if "/" in entry_id else entry_id
        date = (entry.findtext("atom:updated", "", _ATOM_NS) or "").strip()
        title = (entry.findtext("atom:title", "", _ATOM_NS) or "").strip()
        content = entry.findtext("atom:content", "", _ATOM_NS) or ""

        # GitHub puts the full untruncated commit message inside <pre>...</pre>
        m = re.search(r"<pre[^>]*>(.*?)</pre>", content, re.S)
        message = html.unescape(m.group(1)).strip() if m else title
        commits.append({
            "sha": sha,
            "date": date,
            "message": message,
        })
    return commits


def check_for_updates(timeout: int = config.HTTP_TIMEOUT, limit: int = 1) -> dict:
    """Compare local SHA to remote repo and return status + latest commit message(s).

    Args:
        timeout: HTTP timeout in seconds.
        limit: Max number of commit messages to return (default 1 = latest only).
               Pass 0 to return all commits since local_sha (up to feed limit).
    """
    local_sha = get_local_sha()
    try:
        commits = fetch_recent_commits(timeout=timeout)
    except (urllib.error.URLError, TimeoutError, ET.ParseError) as e:
        return {
            "update_available": False,
            "local_sha": local_sha,
            "remote_sha": None,
            "commits_behind": 0,
            "changes": [],
            "error": str(e),
        }
    if not commits:
        return {
            "update_available": False,
            "local_sha": local_sha,
            "remote_sha": None,
            "commits_behind": 0,
            "changes": [],
            "error": "No commits found in remote feed.",
        }
    remote_sha = commits[0]["sha"]
    if local_sha and local_sha == remote_sha:
        return {
            "update_available": False,
            "local_sha": local_sha,
            "remote_sha": remote_sha,
            "commits_behind": 0,
            "changes": [],
            "error": None,
        }
    # Count commits newer than local_sha (up to feed limit of 20)
    new_commits: list[dict] = []
    commits_behind: int | None = None
    if local_sha:
        found = False
        for c in commits:
            if c["sha"] == local_sha:
                found = True
                break
            new_commits.append(c)
        if found:
            commits_behind = len(new_commits)
        else:
            # Local SHA isn't in the last 20 commits (too old or rewritten history)
            new_commits = [commits[0]]
            commits_behind = None
    else:
        new_commits = [commits[0]]
        commits_behind = None
    changes = new_commits if limit == 0 else new_commits[:limit]
    return {
        "update_available": True,
        "local_sha": local_sha,
        "remote_sha": remote_sha,
        "commits_behind": commits_behind,
        "changes": changes,
        "error": None,
    }


def _supports_color(stream, no_color: bool = False) -> bool:
    """Return True if ANSI colors are safe and enabled for the given stream."""
    if no_color or os.environ.get("NO_COLOR") is not None:
        return False
    if not hasattr(stream, "isatty") or not stream.isatty():
        return False
    if sys.platform == "win32":
        try:
            import ctypes
            kernel32 = ctypes.windll.kernel32
            handle = kernel32.GetStdHandle(-11 if stream is sys.stdout else -12)
            mode = ctypes.c_ulong()
            if kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
                # ENABLE_VIRTUAL_TERMINAL_PROCESSING = 0x0004
                return bool(mode.value & 0x0004) or bool(
                    kernel32.SetConsoleMode(handle, mode.value | 0x0004)
                )
            return False
        except Exception:
            return False
    return True


def _non_negative_int(value: str) -> int:
    try:
        iv = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"Expected an integer, got {value!r}")
    if iv < 0:
        raise argparse.ArgumentTypeError(f"Value must be >= 0, got {iv}")
    return iv


def _positive_int(value: str) -> int:
    try:
        iv = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"Expected an integer, got {value!r}")
    if iv <= 0:
        raise argparse.ArgumentTypeError(f"Value must be > 0, got {iv}")
    return iv


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="check_update",
        description="Check for LOGIC Harness updates from the GitHub commit feed.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "examples:\n"
            "  python check_update.py                 Check and show latest commit\n"
            "  python check_update.py --all --oneline List all new commits (compact)\n"
            "  python check_update.py --json          Output machine-readable JSON\n"
            "  python check_update.py -q --exit-code  Silent check (exit 2 if update)\n"
            "\n"
            "exit codes:\n"
            "  0  Up to date (or update available without --exit-code)\n"
            "  1  Error while checking for updates\n"
            "  2  Update available (only when --exit-code is passed)"
        ),
    )
    parser.add_argument(
        "-j", "--json",
        action="store_true",
        help="Print result as JSON",
    )
    limit_group = parser.add_mutually_exclusive_group()
    limit_group.add_argument(
        "-n", "--limit",
        type=_non_negative_int,
        default=1,
        metavar="N",
        help="Max commit messages to show (default: 1; 0 = all since local)",
    )
    limit_group.add_argument(
        "-a", "--all",
        action="store_true",
        help="Show all commits since local version (equivalent to --limit 0)",
    )
    parser.add_argument(
        "--oneline",
        action="store_true",
        help="Show only the first line of each commit message",
    )
    parser.add_argument(
        "-q", "--quiet",
        action="store_true",
        help="Suppress normal output (errors still go to stderr)",
    )
    parser.add_argument(
        "-t", "--timeout",
        type=_positive_int,
        default=config.HTTP_TIMEOUT,
        metavar="SEC",
        help=f"HTTP request timeout in seconds (default: {config.HTTP_TIMEOUT})",
    )
    parser.add_argument(
        "--exit-code",
        action="store_true",
        help="Exit with code 2 when an update is available",
    )
    parser.add_argument(
        "--no-color",
        action="store_true",
        help="Disable ANSI colors in output (also respects NO_COLOR)",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    # Avoid UnicodeEncodeError on Windows cp1252 consoles when printing commit text
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass

    parser = _build_parser()
    args = parser.parse_args(argv)

    limit = 0 if args.all else args.limit
    try:
        result = check_for_updates(timeout=args.timeout, limit=limit)
    except KeyboardInterrupt:
        print("Interrupted.", file=sys.stderr)
        return 130

    if args.json:
        if not args.quiet:
            print(json.dumps(result, indent=2))
        if result["error"]:
            return 1
        return 2 if (args.exit_code and result["update_available"]) else 0

    use_color = _supports_color(sys.stdout, no_color=args.no_color)
    err_color = _supports_color(sys.stderr, no_color=args.no_color)

    def paint(text: str, code: str, enabled: bool) -> str:
        return f"\033[{code}m{text}\033[0m" if enabled else text

    if result["error"]:
        prefix = paint("error:", "31;1", err_color)
        print(f"{prefix} failed to check updates: {result['error']}", file=sys.stderr)
        return 1

    local_short = result["local_sha"][:12] if result["local_sha"] else "unknown"
    remote_short = result["remote_sha"][:12] if result["remote_sha"] else "unknown"

    if not result["update_available"]:
        if not args.quiet:
            status = paint("Up to date", "32;1", use_color)
            print(f"{status} ({local_short}).")
        return 0

    if not args.quiet:
        behind = result["commits_behind"]
        if behind is not None:
            behind_note = f"{behind} commit{'s' if behind != 1 else ''} behind"
        elif result["local_sha"]:
            behind_note = "20+ commits behind"
        else:
            behind_note = "local version unknown"

        status = paint("Update available", "33;1", use_color)
        print(
            f"{status}: "
            f"{paint(local_short, '2', use_color)} -> "
            f"{paint(remote_short, '36;1', use_color)} "
            f"({behind_note})"
        )

        changes = result["changes"]
        if changes:
            label = "Latest change:" if len(changes) == 1 else f"Changes ({len(changes)}):"
            print(label)
            for c in changes:
                day = c["date"][:10] if c["date"] else "unknown"
                sha7 = c["sha"][:7]
                lines = c["message"].splitlines()
                first_line = lines[0] if lines else "(no message)"
                meta = paint(f"[{day}] {sha7}", "2", use_color)
                if args.oneline:
                    print(f"  {sha7}  {day}  {first_line}")
                else:
                    print(f"  - {meta}: {first_line}")
                    for line in lines[1:]:
                        if line.strip():
                            print(f"      {line.strip()}")

        hint = paint("Run updater\\updater.bat to update.", "2", use_color)
        print(hint)

    return 2 if args.exit_code else 0


if __name__ == "__main__":
    raise SystemExit(main())
