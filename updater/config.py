"""Configuration for the LOGIC Harness updater.

All paths are strictly relative to the LOGIC root directory so this works
on any machine regardless of drive letter, username, or install folder.
"""

from pathlib import Path

# Updater folder and LOGIC root (resolved dynamically, never hardcoded)
UPDATER_DIR = Path(__file__).resolve().parent
LOGIC_ROOT = UPDATER_DIR.parent

# Relative path to the bundled standalone Python from LOGIC_ROOT
# On this setup, uv creates a junction `cpython-3.13-windows-x86_64-none`
# pointing to the installed patch version (e.g. `cpython-3.13.12-windows-x86_64-none`).
PYTHON_REL_PATH = Path("python") / "cpython-3.13-windows-x86_64-none" / "python.exe"
PYTHON_DIR_REL = Path("python")
PYTHON_GLOB = "cpython-3.13*"
UV_DIR_REL = Path("uv")

# Upstream repository settings (public repo, no git or GitHub account required)
REPO_OWNER = "Ancientduck"
REPO_NAME = "logic-harness"
REPO_BRANCH = "main"

# Git smart-HTTP refs endpoint (no GitHub REST API rate limit)
REFS_URL = f"https://github.com/{REPO_OWNER}/{REPO_NAME}.git/info/refs?service=git-upload-pack"
# GitHub API fallback for latest commit SHA
API_COMMIT_URL = f"https://api.github.com/repos/{REPO_OWNER}/{REPO_NAME}/commits/{REPO_BRANCH}"
# Direct archive ZIP download URL
ZIP_URL = f"https://codeload.github.com/{REPO_OWNER}/{REPO_NAME}/zip/refs/heads/{REPO_BRANCH}"

# Local updater state & backup locations (relative to UPDATER_DIR)
STATE_FILE = UPDATER_DIR / ".state.json"
BACKUP_DIR = UPDATER_DIR / "backups"
# Maximum number of backup snapshots to retain (old backups are deleted after a new backup succeeds)
MAX_BACKUPS = 1

# Files/directories that must NEVER be overwritten or deleted during an update.
# Paths use forward slashes relative to LOGIC_ROOT.
PROTECTED_DIRS = {
    ".git",
    ".vscode",
    ".idea",
    "__pycache__",
    "python",
    "uv",
    "venv",
    ".venv",
    "env",
    "node_modules",
    "logs",
    "memory",
    "memory_data",
    "backup",
    "backups",
    "logic_backup",
    "logic_hall_results",
    "Logic_Net_Browser_Profile",
    "oauth_token_files",
    "logic_tools/oauth_token_files",
    "wheels",
    "updater/backups",
}

PROTECTED_FILES = {
    ".env",
    "test.py",
    "updater/.state.json",
}

PROTECTED_SUFFIXES = (
    ".env",
    ".pem",
    ".key",
    ".pfx",
    ".p12",
    ".bin",
    ".db",
    ".sqlite",
    ".sqlite3",
    ".log",
    ".pyc",
    ".pyo",
)

# Relative prefixes with allowlists (everything under the prefix is protected
# EXCEPT items matching the listed subpaths/prefixes).
ALLOWLISTED_PREFIXES = {
    "logic_skills": ("logic_code_modification",),
    "logic_providers": ("__init__.py", "logic_9router"),
}

# JSON files allowed to be updated from upstream; all other *.json are protected
# (so credentials, configs, and user data are never clobbered).
ALLOWED_JSON_NAMES = {
    "package.json",
    "en_US-libritts_r-medium.onnx.json",
}
ALLOWED_JSON_PREFIXES = (
    "logic_voices/",
)

USER_AGENT = "logic-harness-updater/1.0"
HTTP_TIMEOUT = 30
