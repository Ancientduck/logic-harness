"""Provider router package.

Reads active_provider from config.txt in this directory and exposes
that provider module as ``active_provider``.

If config.txt is missing, invalid, or points to a folder that does not
exist, config.txt is rewritten to DEFAULT_PROVIDER and that provider is
loaded. If the configured provider folder exists and fails to import,
the error is allowed to propagate.
"""
import importlib
from pathlib import Path

_PACKAGE_DIR = Path(__file__).resolve().parent
_CONFIG_PATH = _PACKAGE_DIR / "config.txt"
DEFAULT_PROVIDER = "logic_9router"


def _list_available_providers():
    return sorted(
        p.name
        for p in _PACKAGE_DIR.iterdir()
        if p.is_dir() and not p.name.startswith("__") and (p / "__init__.py").is_file()
    )


def _write_config(provider_name):
    content = (
        "# Active provider configuration\n"
        "# Set active_provider to a folder name inside logic_providers/\n"
        f"# Default: {DEFAULT_PROVIDER}\n\n"
        f"active_provider = {provider_name}\n"
    )
    _CONFIG_PATH.write_text(content, encoding="utf-8")


def _read_active_provider_name():
    if not _CONFIG_PATH.is_file():
        return None
    for raw_line in _CONFIG_PATH.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            return line.strip("\"'") or None
        key, value = line.split("=", 1)
        if key.strip().lower() == "active_provider":
            name = value.split("#", 1)[0].strip().strip("\"'")
            return name or None
    return None


def _provider_exists(folder_name):
    if not folder_name:
        return False
    folder_path = _PACKAGE_DIR / folder_name
    return folder_path.is_dir() and (folder_path / "__init__.py").is_file()


def _load_provider(folder_name):
    folder_path = _PACKAGE_DIR / folder_name
    module_file = folder_path / f"{folder_name}.py"
    target = f".{folder_name}.{folder_name}" if module_file.is_file() else f".{folder_name}"
    return importlib.import_module(target, __name__)


_configured = _read_active_provider_name()
if _configured and _provider_exists(_configured):
    active_provider_name = _configured
else:
    if _configured:
        print(
            f"[logic_providers] Provider {_configured!r} not found. "
            f"Resetting config.txt to {DEFAULT_PROVIDER!r}."
        )
    else:
        print(
            f"[logic_providers] Missing or empty config.txt. "
            f"Writing default provider {DEFAULT_PROVIDER!r}."
        )
    _write_config(DEFAULT_PROVIDER)
    active_provider_name = DEFAULT_PROVIDER

active_provider = _load_provider(active_provider_name)

__all__ = ["active_provider", "active_provider_name"]
