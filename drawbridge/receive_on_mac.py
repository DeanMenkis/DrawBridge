#!/usr/bin/env python3
"""Receive files from the phone onto this Mac (the "phone -> Mac" half).

Runs a small LocalSend v2 server so the phone's LocalSend app sees this Mac
as a nearby device, under this Mac's own name unless mac.alias says
otherwise. Anything the phone sends lands in save_dir (default ~/Drawbridge)
and pops one macOS notification per batch.

No Raspberry Pi, no radio. Just LocalSend over the home Wi-Fi/LAN.

Usage:
    python3 receive_on_mac.py                 # run in the foreground (Ctrl-C to stop)
    python3 receive_on_mac.py --dir ~/Movies  # override the save folder

To run it always-on in the background, double-click
"Install Always-On Receiver.command" (see the README).
"""

from __future__ import annotations

import argparse
import errno
import logging
import signal
import sys
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import localsend
import macos

LOG = logging.getLogger("drawbridge.receive")

# Kept for anything that imported these from here before macos.py existed.
load_config = macos.load_config
notify = macos.notify


class BatchNotifier:
    """Turns a burst of arriving files into one notification.

    The phone sends a batch file by file, so a notification per file means
    fifty banners for fifty photos. Instead, wait until no file has arrived
    for ``quiet`` seconds, then say once what came in and from whom."""

    def __init__(self, notify_fn, quiet: float = 2.0):
        self._notify = notify_fn
        self._quiet = quiet
        self._lock = threading.Lock()
        self._pending: list[tuple[Path, str]] = []
        self._timer: threading.Timer | None = None

    def add(self, path: Path, sender: str = "") -> None:
        with self._lock:
            self._pending.append((Path(path), sender or ""))
            if self._timer:
                self._timer.cancel()
            self._timer = threading.Timer(self._quiet, self.flush)
            self._timer.daemon = True
            self._timer.start()

    def flush(self) -> None:
        with self._lock:
            pending, self._pending = self._pending, []
            if self._timer:
                self._timer.cancel()
                self._timer = None
        if pending:
            title, message = self.describe(pending)
            self._notify(title, message)

    @staticmethod
    def describe(pending: list[tuple[Path, str]]) -> tuple[str, str]:
        senders = sorted({s for _, s in pending if s})
        who = senders[0] if len(senders) == 1 else "your phone"
        title = f"Received from {who}"
        names = [p.name for p, _ in pending]
        if len(names) == 1:
            return title, names[0]
        shown = ", ".join(names[:2])
        rest = len(names) - 2
        more = f" and {rest} more" if rest > 0 else ""
        return title, f"{len(names)} files: {shown}{more}"


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Receive files from the phone via LocalSend")
    parser.add_argument("--config", default=None, help="config.json to use")
    parser.add_argument("--dir", help="save folder (overrides config save_dir)")
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(message)s",
    )

    cfg = macos.load_config(args.config or macos.default_config_path())
    mac = cfg.get("mac", {})
    tr = cfg.get("transfer", {})
    port = mac.get("port", 53317)

    save_dir = Path(args.dir or cfg.get("save_dir", "~/Drawbridge")).expanduser()
    save_dir.mkdir(parents=True, exist_ok=True)

    info = localsend.make_info(
        macos.mac_alias(cfg),
        port,
        device_model="Mac",
        device_type="desktop",
        fingerprint=mac.get("fingerprint", "drawbridge-mac"),
        protocol=mac.get("protocol", "http"),
        download=True,
    )

    batches = BatchNotifier(macos.notify)

    def on_received(path: Path, sender: str) -> None:
        LOG.info("received %s from %s", path, sender or "unknown sender")
        batches.add(path, sender)

    server = localsend.LocalSendServer(
        info,
        save_dir,
        bind_host="0.0.0.0",
        port=port,
        on_file_received_from=on_received,
        chunk_size=tr.get("chunk_size_bytes", 1048576),
        request_timeout=tr.get("timeout_seconds", 600),
        logger=LOG,
    )

    stop = threading.Event()

    def _handle(signum, _frame):
        LOG.info("stopping (signal %s)", signum)
        stop.set()

    signal.signal(signal.SIGINT, _handle)
    signal.signal(signal.SIGTERM, _handle)

    try:
        server.start()
    except OSError as exc:
        if exc.errno != errno.EADDRINUSE:
            raise
        LOG.error(
            "Port %s is already in use, so this Mac cannot receive. Usually that "
            "means the LocalSend desktop app is running on this Mac, or the "
            "always-on receiver is already running (check with: launchctl list "
            "| grep drawbridge). Quit the other one, or set a different mac.port "
            "in config.json.",
            port,
        )
        return 1
    LOG.info(
        "Receiver ready as '%s' on port %s. Saving to %s. "
        "Open LocalSend on the phone and send to '%s'.",
        info["alias"],
        server.actual_port,
        save_dir,
        info["alias"],
    )
    try:
        while not stop.is_set():
            stop.wait(0.5)
    finally:
        server.stop()
        batches.flush()
        LOG.info("receiver stopped.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
