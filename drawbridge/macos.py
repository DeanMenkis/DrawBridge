"""The Mac-side glue shared by the sender and the receiver: where config
and state live, what this Mac is called, and how to show a notification.

Stdlib only, like everything else here, so it runs on the Python that
ships with macOS.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

HERE = Path(__file__).resolve().parent
# Where the installers deploy the runtime and its config. Background
# services cannot read ~/Documents, so this is the copy that actually runs.
INSTALL_DIR = Path.home() / "Library" / "Application Support" / "drawbridge"
FALLBACK_ALIAS = "MacBook"


def default_config_path() -> str:
    """config.json next to this file if there is one, otherwise the
    installed copy. Running the scripts straight from the repo then still
    picks up the settings the README tells you to edit."""
    local = HERE / "config.json"
    if local.is_file():
        return str(local)
    installed = INSTALL_DIR / "config.json"
    if installed.is_file():
        return str(installed)
    return str(local)


def load_config(path: str) -> dict:
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except FileNotFoundError:
        return {}


def state_dir() -> Path:
    """Where small bits of remembered state live (the last phone found).
    DRAWBRIDGE_STATE_DIR overrides it, which is what the tests use."""
    override = os.environ.get("DRAWBRIDGE_STATE_DIR")
    return Path(override).expanduser() if override else INSTALL_DIR


def computer_name() -> str:
    """The name set in System Settings > General > Sharing, the same one
    AirDrop shows. Falls back to "MacBook" if it cannot be read."""
    try:
        out = subprocess.run(
            ["scutil", "--get", "ComputerName"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        out = ""
    return out or FALLBACK_ALIAS


def mac_alias(cfg: dict) -> str:
    """The name the phone sees. An empty or missing mac.alias means "use
    this Mac's own name"."""
    alias = (cfg.get("mac") or {}).get("alias") or ""
    return alias.strip() or computer_name()


def notify(title: str, message: str) -> None:
    """Best-effort macOS banner. Never let a notification failure crash
    anything (e.g. when run headless without a GUI session). Set
    DRAWBRIDGE_NO_NOTIFY=1 to suppress banners entirely."""
    if os.environ.get("DRAWBRIDGE_NO_NOTIFY"):
        return
    try:
        subprocess.run(
            [
                "osascript",
                "-e",
                f"display notification {json.dumps(message)} with title {json.dumps(title)}",
            ],
            check=False,
            capture_output=True,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        pass


def human_size(size: int) -> str:
    """Rough, readable size: 900 KB, 12.3 MB, 1.4 GB."""
    value = float(size)
    for unit in ("bytes", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            if unit == "bytes":
                return f"{int(value)} bytes"
            return f"{value:.0f} {unit}" if value >= 100 else f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} GB"
