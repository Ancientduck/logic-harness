"""Standalone updater for LOGIC Harness.

Uses only the Python standard library so it continues working even if
third-party packages are missing or broken. Requires neither git nor a
GitHub account.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
import zipfile
from datetime import datetime, timezone
from pathlib import Path

import config


def log(msg: str) -> None:
    print(f"[updater] {msg}", flush=True)


def find_standalone_python(root: Path = config.LOGIC_ROOT) -> Path:
    """Locate the bundled standalone Python relative to LOGIC_ROOT."""
    preferred = root / config.PYTHON_REL_PATH
    if preferred.is_file():
        return preferred

    py_dir = root / config.PYTHON_DIR_REL
    if py_dir.is_dir():
        def version_key(p: Path) -> tuple[int, ...]:
            m = re.search(r"cpython-(\d+\.\d+\.\d+)", p.name)
            if m:
                return tuple(int(x) for x in m.group(1).split("."))
            return (0, 0, 0)

        candidates = sorted(
            (p for p in py_dir.iterdir() if p.is_dir() and p.name.startswith("cpython-3.13")),
            key=version_key,
            reverse=True,
        )
        for cand in candidates:
            exe = cand / "python.exe"
            if exe.is_file():
                return exe

    return Path(sys.executable)


def find_uv(root: Path = config.LOGIC_ROOT) -> Path | None:
    uv_dir = root / config.UV_DIR_REL
    if not uv_dir.is_dir():
        return None
    for exe in uv_dir.rglob("uv.exe"):
        if exe.is_file():
            return exe
    return None


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def load_state() -> dict:
    if config.STATE_FILE.is_file():
        try:
            return json.loads(config.STATE_FILE.read_text(encoding="utf-8"))
        except Exception as e:
            log(f"Warning: could not read state file ({e}); treating as fresh.")
    return {}


def save_state(state: dict) -> None:
    config.STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = config.STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2), encoding="utf-8")
    tmp.replace(config.STATE_FILE)


def get_remote_sha() -> str:
    """Fetch the latest commit SHA for the configured branch.

    Uses Git's smart-HTTP info/refs endpoint first to avoid GitHub's REST API
    rate limit, with the REST API as fallback.
    """
    target_ref = f"refs/heads/{config.REPO_BRANCH}"

    # 1) Primary: smart-HTTP info/refs (no rate limit, no auth for public repos)
    try:
        req = urllib.request.Request(
            config.REFS_URL,
            headers={"User-Agent": "git/2.40"},
        )
        with urllib.request.urlopen(req, timeout=config.HTTP_TIMEOUT) as resp:
            body = resp.read().decode("utf-8", errors="replace")
        m = re.search(rf"([0-9a-f]{{40}})\s+{re.escape(target_ref)}(?:\s|\x00|$)", body)
        if m:
            return m.group(1)
    except Exception as e:
        log(f"info/refs check failed ({e}); trying GitHub API fallback...")

    # 2) Fallback: GitHub REST API
    req = urllib.request.Request(
        config.API_COMMIT_URL,
        headers={
            "User-Agent": config.USER_AGENT,
            "Accept": "application/vnd.github+json",
        },
    )
    with urllib.request.urlopen(req, timeout=config.HTTP_TIMEOUT) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    sha = data.get("sha", "")
    if not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise RuntimeError("Could not parse latest commit SHA from GitHub.")
    return sha


def get_local_git_sha() -> str | None:
    git_dir = config.LOGIC_ROOT / ".git"
    if not git_dir.exists():
        return None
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


def is_protected(rel_posix: str) -> bool:
    """Return True if a repo-relative POSIX path must never be overwritten."""
    norm = rel_posix.strip("/").replace("\\", "/")
    if not norm:
        return True

    parts = norm.split("/")
    filename = parts[-1]
    lower_norm = norm.lower()
    lower_name = filename.lower()

    # Exact protected files
    if lower_norm in {p.lower() for p in config.PROTECTED_FILES}:
        return True

    # Environment files
    if lower_name.startswith(".env.") and lower_name != ".env.example":
        return True

    # Telegram local scripts
    if lower_name.startswith("telegram_") and lower_name.endswith(".py"):
        return True

    # Protected directory prefixes
    for d in config.PROTECTED_DIRS:
        dl = d.lower().strip("/")
        if lower_norm == dl or lower_norm.startswith(dl + "/"):
            return True

    # Protected suffixes
    if lower_name.endswith(config.PROTECTED_SUFFIXES):
        return True

    # Allowlisted prefixes (e.g. logic_skills, logic_providers)
    for prefix, allowed in config.ALLOWLISTED_PREFIXES.items():
        pl = prefix.lower().strip("/")
        if lower_norm.startswith(pl + "/"):
            sub = norm[len(prefix) + 1 :]
            if not any(
                sub.lower() == a.lower() or sub.lower().startswith(a.lower() + "/")
                for a in allowed
            ):
                return True

    # JSON protection (allow only explicitly tracked JSON files)
    if lower_name.endswith(".json"):
        allowed_name = (
            lower_name in {n.lower() for n in config.ALLOWED_JSON_NAMES}
            or (lower_name.startswith("requirements") and lower_name.endswith(".json"))
        )
        allowed_prefix = any(lower_norm.startswith(p.lower()) for p in config.ALLOWED_JSON_PREFIXES)
        if not (allowed_name or allowed_prefix):
            return True

    return False


def download_zip(dest_zip: Path) -> None:
    log(f"Downloading {config.REPO_OWNER}/{config.REPO_NAME} ({config.REPO_BRANCH})...")
    req = urllib.request.Request(
        config.ZIP_URL,
        headers={"User-Agent": config.USER_AGENT},
    )
    with urllib.request.urlopen(req, timeout=120) as resp, dest_zip.open("wb") as out:
        total = resp.headers.get("Content-Length")
        downloaded = 0
        last_mb = -1
        while True:
            chunk = resp.read(65536)
            if not chunk:
                break
            out.write(chunk)
            downloaded += len(chunk)
            mb = downloaded // (1024 * 1024)
            if mb != last_mb and mb > 0:
                last_mb = mb
                if total and total.isdigit():
                    log(f"  {mb} MB / {int(total) // (1024 * 1024)} MB")
                else:
                    log(f"  {mb} MB downloaded")
    log(f"Download complete ({downloaded / 1024:.1f} KB).")


def safe_extract_zip(zip_path: Path, extract_dir: Path) -> Path:
    """Extract zip safely (prevents zip-slip) and return the inner repo root."""
    base = extract_dir.resolve()
    with zipfile.ZipFile(zip_path, "r") as zf:
        for member in zf.infolist():
            target = (extract_dir / member.filename).resolve()
            if base not in target.parents and target != base:
                raise RuntimeError(f"Blocked unsafe zip entry: {member.filename}")
        zf.extractall(extract_dir)

    subdirs = [p for p in extract_dir.iterdir() if p.is_dir()]
    if len(subdirs) != 1:
        raise RuntimeError(f"Unexpected archive structure: found {len(subdirs)} top-level folders.")
    return subdirs[0]


def collect_changes(
    src_root: Path,
    dst_root: Path,
    old_managed: set[str] | None = None,
) -> tuple[list[tuple[Path, Path, str]], list[tuple[Path, str]], list[str], int]:
    """Return (files_to_copy, files_to_remove, new_managed_files, skipped_protected_count)."""
    to_copy: list[tuple[Path, Path, str]] = []
    new_managed: list[str] = []
    skipped = 0
    for src_file in sorted(src_root.rglob("*")):
        if not src_file.is_file():
            continue
        rel_posix = src_file.relative_to(src_root).as_posix()
        if is_protected(rel_posix):
            skipped += 1
            continue
        new_managed.append(rel_posix)
        dst_file = dst_root / rel_posix
        if dst_file.is_file() and dst_file.stat().st_size == src_file.stat().st_size:
            if sha256_file(dst_file) == sha256_file(src_file):
                continue
        to_copy.append((src_file, dst_file, rel_posix))
    new_managed_set = set(new_managed)
    to_remove: list[tuple[Path, str]] = []
    if old_managed:
        for rel_posix in sorted(old_managed - new_managed_set):
            norm = rel_posix.strip("/").replace("\\", "/")
            if is_protected(norm):
                continue
            dst_file = dst_root / norm
            if dst_file.is_file():
                to_remove.append((dst_file, norm))
    return to_copy, to_remove, new_managed, skipped


def prune_empty_dirs(removed_files: list[Path], dst_root: Path) -> list[str]:
    """Remove empty parent directories left behind by deleted managed files."""
    root_resolved = dst_root.resolve()
    pruned: list[str] = []
    parents: set[Path] = set()
    for f in removed_files:
        cur = f.parent
        while cur.resolve() != root_resolved and root_resolved in cur.resolve().parents:
            parents.add(cur)
            cur = cur.parent
    for d in sorted(parents, key=lambda p: len(p.parts), reverse=True):
        try:
            rel_posix = d.relative_to(dst_root).as_posix()
        except ValueError:
            continue
        if is_protected(rel_posix):
            continue
        if d.is_dir():
            try:
                if not any(d.iterdir()):
                    d.rmdir()
                    pruned.append(rel_posix)
            except OSError:
                pass
    return pruned


def apply_changes(
    to_copy: list[tuple[Path, Path, str]],
    dst_root: Path,
    to_remove: list[tuple[Path, str]] | None = None,
) -> tuple[Path | None, list[str], list[str], list[str]]:
    """Back up overwritten/removed files, copy new ones, delete stale ones, roll back on failure."""
    to_remove = to_remove or []
    if not to_copy and not to_remove:
        return None, [], [], []
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    backup_root = config.BACKUP_DIR / stamp
    backed_up: list[tuple[Path, Path]] = []
    created: list[Path] = []
    applied: list[str] = []
    removed: list[str] = []
    removed_paths: list[Path] = []
    try:
        for src_file, dst_file, rel_posix in to_copy:
            if dst_file.is_file():
                bak_file = backup_root / rel_posix
                bak_file.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(dst_file, bak_file)
                backed_up.append((bak_file, dst_file))
            else:
                created.append(dst_file)
            dst_file.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src_file, dst_file)
            applied.append(rel_posix)
        for dst_file, rel_posix in to_remove:
            if not dst_file.is_file():
                continue
            bak_file = backup_root / rel_posix
            bak_file.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(dst_file, bak_file)
            backed_up.append((bak_file, dst_file))
            dst_file.unlink()
            removed.append(rel_posix)
            removed_paths.append(dst_file)
    except Exception as e:
        log(f"ERROR while applying update ({e}). Rolling back...")
        for bak_file, dst_file in backed_up:
            try:
                dst_file.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(bak_file, dst_file)
            except Exception as re_err:
                log(f"  Rollback restore failed for {dst_file}: {re_err}")
        for new_file in created:
            try:
                if new_file.is_file():
                    new_file.unlink()
            except Exception:
                pass
        raise
    pruned = prune_empty_dirs(removed_paths, dst_root)
    return (backup_root if backed_up else None), applied, removed, pruned



def prune_old_backups(keep: int = config.MAX_BACKUPS, keep_dir: Path | None = None) -> list[str]:
    """Delete older backup directories so at most `keep` snapshot(s) remain."""
    if not config.BACKUP_DIR.is_dir():
        return []
    keep = max(0, keep)
    dirs = [p for p in config.BACKUP_DIR.iterdir() if p.is_dir()]
    if not dirs:
        return []
    keep_resolved = keep_dir.resolve() if keep_dir else None
    # Sort newest first; explicitly prioritize keep_dir if provided
    dirs.sort(
        key=lambda p: (keep_resolved is not None and p.resolve() == keep_resolved, p.stat().st_mtime, p.name),
        reverse=True,
    )
    deleted: list[str] = []
    for old_dir in dirs[keep:]:
        try:
            shutil.rmtree(old_dir)
            deleted.append(old_dir.name)
        except OSError as e:
            log(f"Warning: could not remove old backup {old_dir.name}: {e}")
    return deleted


def rollback_latest() -> int:
    if not config.BACKUP_DIR.is_dir():
        log("No backups found.")
        return 1
    backups = sorted((p for p in config.BACKUP_DIR.iterdir() if p.is_dir()), reverse=True)
    if not backups:
        log("No backups found.")
        return 1
    latest = backups[0]
    log(f"Restoring backup: {latest.name}")
    count = 0
    for bak_file in sorted(latest.rglob("*")):
        if not bak_file.is_file():
            continue
        rel = bak_file.relative_to(latest)
        dst = config.LOGIC_ROOT / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(bak_file, dst)
        count += 1
    log(f"Restored {count} file(s) from {latest.name}.")
    return 0


def active_requirements_file() -> Path | None:
    lock = config.LOGIC_ROOT / "requirements.lock"
    if lock.is_file():
        return lock
    req = config.LOGIC_ROOT / "requirements.txt"
    if req.is_file():
        return req
    return None


def install_dependencies(py_exe: Path, req_file: Path) -> None:
    """Install dependencies using the bundled standalone Python (uv preferred, pip fallback)."""
    wheels_dir = config.LOGIC_ROOT / "wheels"
    has_wheels = wheels_dir.is_dir() and any(wheels_dir.glob("*.whl"))

    env = os.environ.copy()
    env["PLAYWRIGHT_SKIP_BROWSER_DOWNLOAD"] = "1"
    env["PUPPETEER_SKIP_DOWNLOAD"] = "1"
    env["PUPPETEER_SKIP_CHROMIUM_DOWNLOAD"] = "1"
    env["UV_NO_CACHE"] = "1"

    uv_exe = find_uv(config.LOGIC_ROOT)
    if uv_exe:
        cmd = [str(uv_exe), "pip", "install", "--python", str(py_exe), "--no-build"]
        if has_wheels:
            cmd += ["--no-index", "--find-links", str(wheels_dir)]
        cmd += ["-r", str(req_file)]
        log(f"Installing dependencies with uv ({req_file.name})...")
        rc = subprocess.call(cmd, env=env)
        if rc == 0:
            log("Dependencies updated via uv.")
            return
        log("uv install failed; falling back to pip...")

    cmd = [str(py_exe), "-m", "pip", "install", "--no-cache-dir", "--only-binary=:all:"]
    if has_wheels:
        cmd += ["--no-index", "--find-links", str(wheels_dir)]
    cmd += ["-r", str(req_file)]
    log(f"Installing dependencies with standalone pip ({req_file.name})...")
    rc = subprocess.call(cmd, env=env)
    if rc != 0:
        raise RuntimeError(f"Dependency installation failed (exit code {rc}).")
    log("Dependencies updated via pip.")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="LOGIC Harness standalone updater")
    parser.add_argument("--check", action="store_true", help="Only check if an update is available.")
    parser.add_argument("--dry-run", action="store_true", help="Download and show what would change without modifying files.")
    parser.add_argument("--force", action="store_true", help="Apply update even if versions match or a .git folder exists.")
    parser.add_argument("--skip-deps", action="store_true", help="Skip installing Python dependencies.")
    parser.add_argument("--reinstall-deps", action="store_true", help="Run dependency install even if requirements did not change.")
    parser.add_argument("--rollback", action="store_true", help="Restore the most recent backup.")
    return parser.parse_args()


def main() -> int:
    args = parse_args()

    if args.rollback:
        return rollback_latest()

    py_exe = find_standalone_python()
    try:
        py_display = py_exe.relative_to(config.LOGIC_ROOT)
    except ValueError:
        py_display = py_exe

    log(f"LOGIC root : {config.LOGIC_ROOT}")
    log(f"Python     : {py_display}")
    log(f"Target     : {config.REPO_OWNER}/{config.REPO_NAME}@{config.REPO_BRANCH}")

    git_dir = config.LOGIC_ROOT / ".git"
    if git_dir.exists() and not (args.check or args.dry_run or args.force):
        log("Detected a .git repository in LOGIC root.")
        log("To protect your git history and uncommitted work, run `git pull` instead,")
        log("or re-run this updater with --dry-run / --force.")
        return 0

    state = load_state()
    local_sha = state.get("commit_sha") or get_local_git_sha()
    try:
        remote_sha = get_remote_sha()
    except (urllib.error.URLError, TimeoutError, RuntimeError) as e:
        log(f"Failed to check for updates: {e}")
        return 1

    log(f"Local SHA  : {local_sha[:12] if local_sha else 'unknown'}")
    log(f"Remote SHA : {remote_sha[:12]}")

    up_to_date = bool(local_sha and local_sha == remote_sha)
    if args.check:
        if up_to_date:
            log("Already up to date.")
        else:
            log("Update available.")
        return 0

    if up_to_date and not args.force and not args.dry_run and not args.reinstall_deps:
        log("Already up to date. Use --force to re-sync anyway.")
        return 0

    if up_to_date and args.reinstall_deps and not args.force and not args.dry_run:
        req_file = active_requirements_file()
        if req_file:
            install_dependencies(py_exe, req_file)
            state["requirements_sha256"] = sha256_file(req_file)
            save_state(state)
        return 0

    with tempfile.TemporaryDirectory(prefix="logic_update_") as tmp:
        tmp_path = Path(tmp)
        zip_path = tmp_path / "repo.zip"
        extract_dir = tmp_path / "extracted"
        extract_dir.mkdir()

        try:
            download_zip(zip_path)
            src_root = safe_extract_zip(zip_path, extract_dir)
        except Exception as e:
            log(f"Download/extract failed: {e}")
            return 1

        old_managed = set(state.get("managed_files", []))
        to_copy, to_remove, new_managed, skipped = collect_changes(
            src_root, config.LOGIC_ROOT, old_managed=old_managed
        )
        log(
            f"Files to update: {len(to_copy)}, remove: {len(to_remove)} "
            f"(protected/skipped entries: {skipped})"
        )
        if not old_managed:
            log("No prior manifest found; recording baseline file list for future cleanup.")
        for _, _, rel_posix in to_copy:
            action = "UPDATE" if (config.LOGIC_ROOT / rel_posix).is_file() else "ADD   "
            log(f"  {action} {rel_posix}")
        for _, rel_posix in to_remove:
            log(f"  REMOVE {rel_posix}")
        if args.dry_run:
            log("Dry run complete. No files were modified.")
            return 0
        if to_copy or to_remove:
            backup_root, applied, removed, pruned = apply_changes(
                to_copy, config.LOGIC_ROOT, to_remove=to_remove
            )
            log(f"Applied {len(applied)} update(s), removed {len(removed)} stale file(s).")
            if pruned:
                log(f"Pruned {len(pruned)} empty director(y/ies): {', '.join(pruned)}")
            if backup_root:
                log(f"Backup saved to: {backup_root.relative_to(config.LOGIC_ROOT)}")
                removed_backups = prune_old_backups(keep=config.MAX_BACKUPS, keep_dir=backup_root)
                if removed_backups:
                    log(f"Removed {len(removed_backups)} older backup(s): {', '.join(removed_backups)}")
        else:
            log("No tracked files differed from upstream.")

    # Check if dependencies need updating
    req_file = active_requirements_file()
    if req_file and not args.skip_deps:
        new_req_hash = sha256_file(req_file)
        old_req_hash = state.get("requirements_sha256")
        if args.reinstall_deps or new_req_hash != old_req_hash:
            try:
                install_dependencies(py_exe, req_file)
                state["requirements_sha256"] = new_req_hash
            except Exception as e:
                log(f"WARNING: File update succeeded, but dependency install failed: {e}")
                state["commit_sha"] = remote_sha
                state["managed_files"] = new_managed
                save_state(state)
                return 2
        else:
            log(f"{req_file.name} unchanged; skipping pip install.")

    state["commit_sha"] = remote_sha
    state["managed_files"] = new_managed
    state["updated_at"] = datetime.now(timezone.utc).isoformat()
    save_state(state)
    log("Update complete. Restart LOGIC if it is currently running.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
