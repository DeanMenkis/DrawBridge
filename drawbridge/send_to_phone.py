#!/usr/bin/env python3
"""Send one or more files from this Mac to the phone's LocalSend app.

Speaks LocalSend v2 over the local network. This is the "Mac -> phone"
half of Drawbridge.

Usage:
    python3 send_to_phone.py video1.mp4 [video2.mov ...]
    python3 send_to_phone.py ~/Pictures/Trip           # folders work too
    python3 send_to_phone.py --host 192.168.1.50 clip.mp4
    python3 send_to_phone.py --discover clip.mp4      # find the phone by itself
    python3 send_to_phone.py --find                   # just say which phone it sees

The phone must have the LocalSend app installed and open (or allowed to
receive in the background). Point --host at the phone's LAN IP, or set
phone.host in config.json, or let it find the phone by itself. The last
phone found is remembered, so later sends skip the search while the phone
keeps the same address.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import http.client
import json
import logging
import os
import socket
import ssl
import struct
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import localsend
import macos

LOG = logging.getLogger("drawbridge.send")
LAST_PHONE_FILE = "last_phone.json"

# Kept for anything that imported it from here before macos.py existed.
load_config = macos.load_config


def local_ipv4() -> str | None:
    """This Mac's address on the local network, taken from the routing
    table rather than the hostname, which on macOS often resolves to
    something useless."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect(("192.0.2.1", 9))  # reserved test address, sends nothing
        return sock.getsockname()[0]
    except OSError:
        return None
    finally:
        sock.close()


def announce_self(mac_fingerprint: str, alias: str = macos.FALLBACK_ALIAS) -> None:
    """Shout our own announce onto the multicast group. A LocalSend app
    that hears one answers with its own, which turns a passive wait (only
    works if the phone happens to be talking) into an actual question."""
    payload = json.dumps(
        {
            **localsend.make_info(
                alias,
                localsend.MULTICAST_PORT,
                device_model="Mac",
                device_type="desktop",
                fingerprint=mac_fingerprint,
            ),
            "announce": True,
        }
    ).encode("utf-8")
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 2)
        sock.sendto(payload, (localsend.MULTICAST_GROUP, localsend.MULTICAST_PORT))
    except OSError as exc:
        LOG.debug("announce probe failed: %s", exc)
    finally:
        sock.close()


def port_open(host: str, port: int, timeout: float = 1.0) -> bool:
    """True if something accepts a TCP connection on host:port. A cheap
    first check, so a stale address fails in a second instead of after a
    round of HTTP and HTTPS probes."""
    sock = socket.socket()
    sock.settimeout(timeout)
    try:
        sock.connect((host, port))
        return True
    except OSError:
        return False
    finally:
        sock.close()


def peer_info(host: str, port: int, timeout: float = 2.0) -> dict | None:
    """Ask a host what it is. Returns its LocalSend info object, or None if
    it is not a LocalSend device. Tries GET /info, then register, because
    not every implementation serves both."""
    probes = (
        ("GET", f"{localsend.API_PREFIX}/info", None),
        ("POST", f"{localsend.API_PREFIX}/register", {"alias": "Drawbridge probe"}),
    )
    for protocol in ("http", "https"):
        for method, path, payload in probes:
            try:
                if protocol == "https":
                    ctx = ssl.create_default_context()
                    ctx.check_hostname = False
                    ctx.verify_mode = ssl.CERT_NONE
                    conn = http.client.HTTPSConnection(
                        host, port, timeout=timeout, context=ctx
                    )
                else:
                    conn = http.client.HTTPConnection(host, port, timeout=timeout)
                try:
                    body = json.dumps(payload).encode("utf-8") if payload else None
                    headers = {"Content-Type": "application/json"} if body else {}
                    conn.request(method, path, body=body, headers=headers)
                    resp = conn.getresponse()
                    raw = resp.read()
                    if resp.status == 200:
                        info = json.loads(raw.decode("utf-8"))
                        if isinstance(info, dict) and info.get("alias"):
                            return info
                finally:
                    conn.close()
            except (OSError, ValueError, http.client.HTTPException):
                continue
    return None


def discover_by_multicast(
    mac_fingerprint: str,
    timeout: float = 4.0,
    alias: str = macos.FALLBACK_ALIAS,
    others: list | None = None,
) -> str | None:
    """Announce ourselves, then listen for a LocalSend announce from a
    *mobile* device and return its IP. Best-effort: returns None if nothing
    answers in time, which is common on networks that filter multicast.

    Announces from this Mac (by fingerprint or by address, since an older
    install here may announce under a different fingerprint) are ignored.
    Other computers running LocalSend are not the phone: they are appended
    to ``others`` for the caller to fall back on, never returned."""
    mine = local_ipv4()
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    if hasattr(socket, "SO_REUSEPORT"):
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
        except OSError:
            pass
    try:
        sock.bind(("", localsend.MULTICAST_PORT))
        mreq = struct.pack(
            "4sl", socket.inet_aton(localsend.MULTICAST_GROUP), socket.INADDR_ANY
        )
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, mreq)
    except OSError as exc:
        LOG.debug("multicast discovery unavailable (%s)", exc)
        sock.close()
        return None

    announce_self(mac_fingerprint, alias)
    deadline = time.time() + timeout
    sock.settimeout(1.0)
    try:
        while time.time() < deadline:
            try:
                data, addr = sock.recvfrom(65536)
            except socket.timeout:
                # One quiet second, not the end of the wait. socket.timeout
                # is its own class on the Python macOS ships, so catching
                # TimeoutError here would fall through to OSError and cut
                # the search short.
                continue
            except OSError:
                break
            try:
                peer = json.loads(data.decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                continue
            if peer.get("fingerprint") == mac_fingerprint or addr[0] in (mine, "127.0.0.1"):
                continue  # our own announce, or another receiver on this Mac
            if peer.get("deviceType") in ("mobile", "web"):
                LOG.info("discovered '%s' at %s", peer.get("alias", "?"), addr[0])
                return addr[0]
            if peer.get("alias") and others is not None and addr[0] not in others:
                LOG.info(
                    "heard '%s' at %s, but it is a %s, not a phone; still listening",
                    peer.get("alias"),
                    addr[0],
                    peer.get("deviceType") or "computer",
                )
                others.append(addr[0])
    finally:
        sock.close()
    return None


def scan_subnet(mac_fingerprint: str, connect_timeout: float = 1.0) -> str | None:
    """Walk our own /24 looking for the LocalSend port, then ask each hit
    what it is. Slower than multicast, but it works on the many home
    routers and guest networks that quietly drop multicast between
    clients."""
    mine = local_ipv4()
    if not mine:
        return None
    prefix, _, _ = mine.rpartition(".")
    port = localsend.MULTICAST_PORT

    def listening(host: str) -> str | None:
        return host if port_open(host, port, connect_timeout) else None

    hosts = [f"{prefix}.{n}" for n in range(1, 255) if f"{prefix}.{n}" != mine]
    with concurrent.futures.ThreadPoolExecutor(max_workers=64) as pool:
        candidates = [h for h in pool.map(listening, hosts) if h]

    fallback = None
    for host in candidates:
        info = peer_info(host, port)
        if not info or info.get("fingerprint") == mac_fingerprint:
            continue
        LOG.info(
            "found '%s' at %s by scanning the network", info.get("alias", "?"), host
        )
        if info.get("deviceType") == "mobile":
            return host
        fallback = fallback or host
    return fallback


def discover_phone(
    mac_fingerprint: str, timeout: float = 4.0, alias: str = macos.FALLBACK_ALIAS
) -> str | None:
    """Find the phone's IP so nobody has to type it. Multicast first
    because it is instant when the network allows it, then a scan of the
    local network, which is what actually works the rest of the time."""
    others: list[str] = []
    host = discover_by_multicast(mac_fingerprint, timeout=timeout, alias=alias, others=others)
    if host:
        return host
    LOG.info("no phone answered over multicast; scanning the local network ...")
    host = scan_subnet(mac_fingerprint)
    if host:
        return host
    if others:
        LOG.info("no phone found; falling back to '%s', which is not a phone", others[0])
        return others[0]
    return None


def default_gateway() -> str | None:
    """Return this Mac's default-gateway IP. When the phone is acting as the
    Wi-Fi hotspot, the phone *is* the gateway, so this finds it with no config.
    (On a normal router this returns the router, which is why it's only used
    as a last resort, with a clear log line.)"""
    try:
        out = subprocess.run(
            ["route", "-n", "get", "default"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    for line in out.splitlines():
        stripped = line.strip()
        if stripped.startswith("gateway:"):
            gw = stripped.split(":", 1)[1].strip()
            return gw or None
    return None


def remember_phone(host: str, peer: dict | None) -> None:
    """Save where the phone was, so the next send can try it first."""
    peer = peer or {}
    record = {
        "host": host,
        "alias": peer.get("alias", ""),
        "fingerprint": peer.get("fingerprint", ""),
        "saved_at": int(time.time()),
    }
    path = macos.state_dir() / LAST_PHONE_FILE
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(record, indent=2), encoding="utf-8")
        os.replace(tmp, path)
    except OSError as exc:
        LOG.debug("could not remember the phone: %s", exc)


def last_phone() -> dict:
    """The phone remembered by the last successful send, or {}."""
    try:
        data = json.loads(
            (macos.state_dir() / LAST_PHONE_FILE).read_text(encoding="utf-8")
        )
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) and data.get("host") else {}


def check_host(host: str, port: int, mac_fp: str, expect: dict | None = None) -> dict | None:
    """Return the LocalSend info of whatever answers at host, or None if
    nothing does, it is this Mac, or (when ``expect`` is given) it is not
    the phone we remembered. That last check matters because the router
    can hand the old address to some other device."""
    if not port_open(host, port):
        return None
    info = peer_info(host, port, timeout=2.0)
    if not info or info.get("fingerprint") == mac_fp:
        return None
    if expect:
        same_fp = expect.get("fingerprint") and info.get("fingerprint") == expect["fingerprint"]
        same_alias = expect.get("alias") and info.get("alias") == expect["alias"]
        if not (same_fp or same_alias):
            LOG.info(
                "%s is now '%s', not the remembered '%s'; searching instead",
                host,
                info.get("alias", "?"),
                expect.get("alias", "?"),
            )
            return None
    return info


def find_phone(cfg: dict, mac_fp: str, alias: str, explicit_host: str = "") -> tuple[str, dict | None]:
    """Work out where the phone is, fastest guess first:

    1. --host, used as given.
    2. phone.host from config, if something answers there.
    3. The phone the last successful send reached, if it is still there.
    4. Discovery: multicast, then a scan of the local network.
    5. The default gateway, which is the phone when it is the hotspot.

    Returns (host, info); info is None when we have not spoken to it yet,
    and host is "" when nothing was found."""
    if explicit_host:
        return explicit_host, None
    port = cfg.get("phone", {}).get("port", localsend.MULTICAST_PORT)

    configured = cfg.get("phone", {}).get("host") or ""
    if configured:
        info = check_host(configured, port, mac_fp)
        if info:
            LOG.info("phone.host %s answered as '%s'", configured, info.get("alias", "?"))
            return configured, info
        LOG.info("phone.host %s did not answer; looking around", configured)

    remembered = last_phone()
    if remembered and remembered["host"] != configured:
        info = check_host(remembered["host"], port, mac_fp, expect=remembered)
        if info:
            LOG.info(
                "found '%s' where it was last time (%s)",
                info.get("alias", "?"),
                remembered["host"],
            )
            return remembered["host"], info

    found = discover_phone(mac_fp, alias=alias)
    if found:
        return found, None

    gw = default_gateway()
    if gw:
        LOG.info(
            "no phone found by discovery; trying the gateway %s "
            "(this is your phone if it's the hotspot)",
            gw,
        )
        return gw, None
    return configured, None


def build_client(cfg: dict, host: str, protocol: str) -> localsend.LocalSendClient:
    mac = cfg.get("mac", {})
    tr = cfg.get("transfer", {})
    phone = cfg.get("phone", {})
    cert = key = None
    fingerprint = mac.get("fingerprint", "drawbridge-mac")
    if protocol == "https":
        # A peer with encryption ON requires a client certificate; its
        # sha256 is our identity in LocalSend's trust model.
        cert, key, fingerprint = localsend.ensure_client_certificate(
            Path(__file__).resolve().parent
        )
    info = localsend.make_info(
        macos.mac_alias(cfg),
        0,
        device_model="Mac",
        device_type="desktop",
        fingerprint=fingerprint,
        protocol=protocol,
    )
    return localsend.LocalSendClient(
        info,
        host,
        phone.get("port", 53317),
        protocol=protocol,
        chunk_size=tr.get("chunk_size_bytes", 1048576),
        timeout=tr.get("timeout_seconds", 600),
        retries=tr.get("retries", 3),
        backoff=tr.get("retry_backoff_seconds", 5),
        cert_file=cert,
        key_file=key,
        logger=LOG,
    )


def pick_client(cfg: dict, host: str) -> tuple[localsend.LocalSendClient, dict | None]:
    """Figure out how the phone wants to talk. 'auto' probes HTTPS (the
    LocalSend app's encryption-ON default) then plain HTTP; an explicit
    protocol in config is used as-is. Returns the client and the phone's
    info (None if it never answered)."""
    configured = cfg.get("phone", {}).get("protocol", "auto")
    candidates = ["https", "http"] if configured == "auto" else [configured]
    last = None
    for proto in candidates:
        client = build_client(cfg, host, proto)
        last = client
        peer = client.register(timeout=6)
        if peer is not None:
            LOG.info(
                "phone answered over %s: alias=%r", proto, peer.get("alias", "?")
            )
            return client, peer
    LOG.warning(
        "phone did not answer register on %s -- attempting the transfer anyway "
        "via %s. Is LocalSend open on the phone?",
        "/".join(candidates),
        last.protocol,
    )
    return last, None


def expand_paths(items) -> tuple[list[Path], list[str]]:
    """Turn what was selected into the files to send. Folders are sent as
    everything inside them; hidden files (.DS_Store and friends) and the
    contents of hidden folders are skipped. Returns (files, problems)."""
    files: list[Path] = []
    problems: list[str] = []
    seen: set[Path] = set()

    def add(path: Path) -> None:
        key = path.resolve()
        if key not in seen:
            seen.add(key)
            files.append(path)

    for item in items:
        path = Path(item).expanduser()
        if path.is_file():
            add(path)
        elif path.is_dir():
            inside = sorted(
                p
                for p in path.rglob("*")
                if p.is_file()
                and not any(part.startswith(".") for part in p.relative_to(path).parts)
            )
            if not inside:
                problems.append(f"folder has no files to send: {path}")
            for p in inside:
                add(p)
        else:
            problems.append(f"not a file: {path}")
    return files, problems


def describe(files: list[Path]) -> str:
    """'clip.mp4 (12.3 MB)' or '3 files (120 MB)', for notifications."""
    total = sum(p.stat().st_size for p in files)
    if len(files) == 1:
        return f"{files[0].name} ({macos.human_size(total)})"
    return f"{len(files)} files ({macos.human_size(total)})"


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Send files to the phone via LocalSend")
    parser.add_argument("files", nargs="*", help="file(s) or folder(s) to send")
    parser.add_argument("--config", default=None, help="config.json to use")
    parser.add_argument("--host", help="phone LAN IP (overrides config)")
    parser.add_argument(
        "--discover",
        action="store_true",
        help="kept for old scripts; finding the phone is automatic now",
    )
    parser.add_argument(
        "--find", action="store_true", help="find the phone and say where it is, send nothing"
    )
    parser.add_argument(
        "--notify", action="store_true", help="show macOS notifications (the right-click menu uses this)"
    )
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args(argv)
    if not args.files and not args.find:
        parser.error("give at least one file or folder to send (or --find)")

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(message)s",
    )

    def notify(message: str) -> None:
        if args.notify:
            macos.notify("Drawbridge", message)

    cfg = macos.load_config(args.config or macos.default_config_path())
    verify = cfg.get("transfer", {}).get("verify_sha256", True)
    mac_fp = cfg.get("mac", {}).get("fingerprint", "drawbridge-mac")
    alias = macos.mac_alias(cfg)

    valid, problems = expand_paths(args.files)
    for problem in problems:
        LOG.error(problem)
    if args.files and not valid:
        notify("Nothing to send: " + problems[0] if problems else "Nothing to send")
        return 1

    host, info = find_phone(cfg, mac_fp, alias, explicit_host=args.host or "")
    if not host:
        LOG.error(
            "No phone found. Open LocalSend on the phone (and keep it on screen), "
            "then try again, or pass --host <phone-ip>, or set phone.host in "
            "config.json."
        )
        notify("Could not find your phone. Open LocalSend on it and try again.")
        return 2

    if args.find:
        info = info or peer_info(host, cfg.get("phone", {}).get("port", localsend.MULTICAST_PORT))
        if not info:
            LOG.error("Nothing answered at %s. Is LocalSend open on the phone?", host)
            return 2
        print(f"Found '{info.get('alias', '?')}' at {host} ({info.get('deviceModel') or info.get('deviceType', '?')})")
        remember_phone(host, info)
        return 0

    # Probe which protocol the phone speaks (encryption on = https) and
    # confirm it is reachable before streaming a large video.
    client, peer = pick_client(cfg, host)
    phone_name = (peer or info or {}).get("alias") or "your phone"

    failures = len(problems)
    total = len(valid) + len(problems)
    delivered = 0
    LOG.info(
        "sending %s -> %s at %s (one batch, one prompt) ...",
        describe(valid),
        phone_name,
        host,
    )
    notify(f"Sending {describe(valid)} to {phone_name}...")
    try:
        # One LocalSend session for the whole selection: the phone sees a
        # single grouped transfer instead of N separate ones.
        results = client.send_files(valid, compute_sha256=verify)
    except Exception as exc:  # noqa: BLE001 - a batch-level failure (e.g.
        # prepare-upload transport error) must be reported, not raised at
        # the user from a right-click action.
        LOG.error("batch failed: %s", exc)
        notify(f"Could not send to {phone_name}. Is LocalSend open on it?")
        return 1

    for path, ok in results.items():
        if ok:
            delivered += 1
            LOG.info("  delivered: %s", path.name)
        else:
            LOG.error("  FAILED: %s", path.name)
            failures += 1

    if delivered:
        remember_phone(host, peer or info)

    if failures:
        LOG.error("%d of %d file(s) failed.", failures, total)
        if not delivered:
            notify(f"{phone_name} did not take the files. Check the phone, then try again.")
        else:
            notify(f"{failures} of {total} files did not send to {phone_name}. Details in send.log")
        return 1
    LOG.info("all %d file(s) delivered.", total)
    notify(f"Sent {describe(valid)} to {phone_name}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
