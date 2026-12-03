#!/usr/bin/env python3
"""Tests for Drawbridge's LocalSend v2 implementation.

Pure stdlib ``unittest``, no hardware, no network beyond loopback. Covers the
failure modes that were found the hard way against the real LocalSend app:
chunked uploads, interrupted and stalled transfers, same-name concurrency,
and single-session batching.

The large-file size is configurable:

    DRAWBRIDGE_TEST_LARGE_MB=5 python3 -m unittest discover tests
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import socket
import sys
import tempfile
import threading
import time
import types
import typing
import unittest
import unittest.mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "drawbridge"))

import localsend
import macos
import receive_on_mac
import send_to_phone

logging.getLogger("drawbridge").addHandler(logging.NullHandler())

LARGE_FILE_MB = int(os.environ.get("DRAWBRIDGE_TEST_LARGE_MB", "100"))


def write_random_file(path: Path, size_bytes: int, chunk_size: int = 1024 * 1024) -> str:
    """Write random bytes in bounded chunks, returning the sha256 hex."""
    hasher = hashlib.sha256()
    remaining = size_bytes
    with open(path, "wb") as fh:
        while remaining > 0:
            take = min(chunk_size, remaining)
            data = os.urandom(take)
            fh.write(data)
            hasher.update(data)
            remaining -= take
    return hasher.hexdigest()


def start_loopback_server(
    target_dir: Path,
    *,
    chunk_size: int = 65536,
    request_timeout: float = localsend.DEFAULT_TIMEOUT,
):
    info = localsend.make_info(
        "Test Mac", 0, device_model="Mac", device_type="desktop", fingerprint="test-mac"
    )
    server = localsend.LocalSendServer(
        info,
        target_dir,
        bind_host="127.0.0.1",
        port=0,
        chunk_size=chunk_size,
        enable_multicast=False,
        request_timeout=request_timeout,
        logger=logging.getLogger("drawbridge.test.server"),
    )
    server.start()
    return server


def make_loopback_client(server, *, chunk_size: int = 65536):
    info = localsend.make_info(
        "Test Peer", 0, device_model="generic", device_type="headless", fingerprint="test-peer"
    )
    return localsend.LocalSendClient(
        info,
        "127.0.0.1",
        server.actual_port,
        chunk_size=chunk_size,
        timeout=60,
        retries=2,
        backoff=0.1,
        logger=logging.getLogger("drawbridge.test.client"),
    )


class LoopbackCase(unittest.TestCase):
    """Shared setup: temp dir, loopback server, client."""

    server_kwargs: typing.ClassVar[dict] = {}

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="drawbridge-test-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.target_dir = self.tmp / "target"
        self.server = start_loopback_server(self.target_dir, **self.server_kwargs)
        self.addCleanup(self.server.stop)
        self.client = make_loopback_client(self.server)


class ProtocolBasicsTests(LoopbackCase):
    def test_register_returns_peer_info(self):
        info = self.client.register()
        self.assertEqual(info["fingerprint"], "test-mac")

    def test_prepare_upload_returns_session_and_token(self):
        resp = self.client.prepare_upload(
            {"f1": {"id": "f1", "fileName": "a.txt", "size": 3, "fileType": "text"}}
        )
        self.assertIn("sessionId", resp)
        self.assertIn("f1", resp["files"])

    def test_prepare_upload_empty_files_is_204(self):
        self.assertIsNone(self.client.prepare_upload({}))

    def test_small_file_roundtrip(self):
        src = self.tmp / "small.bin"
        expected = write_random_file(src, 12345)
        self.assertTrue(self.client.send_file(src))
        self.assertEqual(localsend.sha256_file(self.target_dir / "small.bin"), expected)
        self.assertFalse((self.target_dir / "small.bin.part").exists())

    def test_safe_filename_strips_path_components(self):
        self.assertEqual(localsend.safe_filename("../../etc/passwd"), "passwd")
        self.assertEqual(localsend.safe_filename(""), "upload.bin")
        self.assertEqual(localsend.safe_filename(".."), "upload.bin")

    def test_reserve_dest_is_atomic_under_contention(self):
        """Many threads reserving the same file name must each get a distinct
        destination; a check-then-open approach hands out duplicates and lets
        two uploads interleave into one corrupt file."""
        n = 40
        barrier = threading.Barrier(n)
        results = []
        lock = threading.Lock()

        def worker():
            barrier.wait()
            fd, _part, dest = localsend.reserve_dest(self.tmp, "clip.mp4")
            os.close(fd)
            with lock:
                results.append(dest)

        threads = [threading.Thread(target=worker) for _ in range(n)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)
        self.assertEqual(len(set(results)), n)


class LargeFileTests(LoopbackCase):
    def test_large_file_roundtrip_byte_for_byte(self):
        size = LARGE_FILE_MB * 1024 * 1024
        src = self.tmp / "movie.mp4"
        expected = write_random_file(src, size)
        self.assertTrue(self.client.send_file(src, compute_sha256=True))
        dest = self.target_dir / "movie.mp4"
        self.assertEqual(dest.stat().st_size, size)
        self.assertEqual(localsend.sha256_file(dest), expected)


class ChunkedUploadTests(LoopbackCase):
    """The official LocalSend app streams uploads with Transfer-Encoding:
    chunked and no Content-Length. Before this was supported, such uploads
    produced empty files."""

    def _prepare(self, filename: str, size: int):
        resp = self.client.prepare_upload(
            {"c1": {"id": "c1", "fileName": filename, "size": size, "fileType": "image"}}
        )
        return resp["sessionId"], resp["files"]["c1"]

    def test_chunked_upload_arrives_byte_for_byte(self):
        payload = os.urandom(3_000_000)
        session_id, token = self._prepare("IMG_0001.jpg", len(payload))
        sock = socket.create_connection(("127.0.0.1", self.server.actual_port), timeout=10)
        try:
            head = (
                f"POST /api/localsend/v2/upload?sessionId={session_id}&fileId=c1&token={token} HTTP/1.1\r\n"
                "Host: x\r\nTransfer-Encoding: chunked\r\n"
                "Content-Type: application/octet-stream\r\n\r\n"
            )
            sock.sendall(head.encode("ascii"))
            step = 128 * 1024
            for i in range(0, len(payload), step):
                part = payload[i : i + step]
                sock.sendall(f"{len(part):x}\r\n".encode("ascii") + part + b"\r\n")
            sock.sendall(b"0\r\n\r\n")
            status_line = sock.recv(4096).decode("ascii", "replace").split("\r\n")[0]
        finally:
            sock.close()
        self.assertIn("200", status_line)
        dest = self.target_dir / "IMG_0001.jpg"
        self.assertEqual(
            hashlib.sha256(dest.read_bytes()).hexdigest(),
            hashlib.sha256(payload).hexdigest(),
        )

    def test_truncated_chunked_upload_leaves_nothing(self):
        session_id, token = self._prepare("cut.jpg", 3_000_000)
        sock = socket.create_connection(("127.0.0.1", self.server.actual_port), timeout=10)
        try:
            head = (
                f"POST /api/localsend/v2/upload?sessionId={session_id}&fileId=c1&token={token} HTTP/1.1\r\n"
                "Host: x\r\nTransfer-Encoding: chunked\r\n\r\n"
            )
            sock.sendall(head.encode("ascii"))
            part = os.urandom(65536)
            sock.sendall(f"{len(part):x}\r\n".encode("ascii") + part + b"\r\n")
            # close without the terminating 0-chunk
        finally:
            sock.close()
        time.sleep(0.5)
        self.assertFalse((self.target_dir / "cut.jpg").exists())
        self.assertFalse((self.target_dir / "cut.jpg.part").exists())


class InterruptedTests(LoopbackCase):
    def _send_partial_and_die(self, filename: str, declared: int, actual: bytes):
        resp = self.client.prepare_upload(
            {"i1": {"id": "i1", "fileName": filename, "size": declared, "fileType": "video"}}
        )
        session_id, token = resp["sessionId"], resp["files"]["i1"]
        sock = socket.create_connection(("127.0.0.1", self.server.actual_port), timeout=5)
        try:
            head = (
                f"POST /api/localsend/v2/upload?sessionId={session_id}&fileId=i1&token={token} HTTP/1.1\r\n"
                f"Host: x\r\nContent-Length: {declared}\r\nConnection: close\r\n\r\n"
            )
            sock.sendall(head.encode("ascii"))
            sock.sendall(actual)
        finally:
            sock.close()

    def test_interrupted_upload_leaves_no_corrupt_file(self):
        self._send_partial_and_die("interrupted.mp4", 5 * 1024 * 1024, os.urandom(1024 * 1024))
        time.sleep(0.5)
        self.assertEqual(
            list(self.target_dir.iterdir()) if self.target_dir.exists() else [], []
        )

    def test_server_still_works_after_an_interrupted_upload(self):
        self._send_partial_and_die("dropped.mp4", 2 * 1024 * 1024, os.urandom(1000))
        time.sleep(0.3)
        src = self.tmp / "good.bin"
        expected = write_random_file(src, 300_000)
        self.assertTrue(self.client.send_file(src))
        self.assertEqual(localsend.sha256_file(self.target_dir / "good.bin"), expected)


class StalledConnectionTests(LoopbackCase):
    """A half-open connection must time out, clean up, and not wedge the
    server; without a per-socket timeout it hangs a worker forever."""

    server_kwargs: typing.ClassVar[dict] = {"request_timeout": 1.0}

    def test_stalled_upload_times_out_and_server_recovers(self):
        declared = 5 * 1024 * 1024
        resp = self.client.prepare_upload(
            {"s1": {"id": "s1", "fileName": "stalled.mp4", "size": declared, "fileType": "video"}}
        )
        session_id, token = resp["sessionId"], resp["files"]["s1"]
        sock = socket.create_connection(("127.0.0.1", self.server.actual_port), timeout=5)
        try:
            head = (
                f"POST /api/localsend/v2/upload?sessionId={session_id}&fileId=s1&token={token} HTTP/1.1\r\n"
                f"Host: x\r\nContent-Length: {declared}\r\nConnection: close\r\n\r\n"
            )
            sock.sendall(head.encode("ascii"))
            sock.sendall(os.urandom(64 * 1024))
            time.sleep(2.0)  # go silent past request_timeout, without closing
        finally:
            sock.close()
        self.assertFalse((self.target_dir / "stalled.mp4").exists())
        self.assertFalse((self.target_dir / "stalled.mp4.part").exists())
        src = self.tmp / "after.bin"
        expected = write_random_file(src, 250_000)
        self.assertTrue(self.client.send_file(src))
        self.assertEqual(localsend.sha256_file(self.target_dir / "after.bin"), expected)


class ConcurrencyTests(LoopbackCase):
    def test_two_concurrent_uploads_both_complete_correctly(self):
        src_a = self.tmp / "clip_a.mp4"
        src_b = self.tmp / "clip_b.mp4"
        sha_a = write_random_file(src_a, 4 * 1024 * 1024)
        sha_b = write_random_file(src_b, 6 * 1024 * 1024)
        errors = []

        def send(path):
            try:
                make_loopback_client(self.server).send_file(path)
            except Exception as exc:  # noqa: BLE001 - surfaced via assertion
                errors.append(exc)

        threads = [threading.Thread(target=send, args=(p,)) for p in (src_a, src_b)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
        self.assertEqual(errors, [])
        self.assertEqual(localsend.sha256_file(self.target_dir / "clip_a.mp4"), sha_a)
        self.assertEqual(localsend.sha256_file(self.target_dir / "clip_b.mp4"), sha_b)

    def test_two_concurrent_same_name_uploads_do_not_corrupt(self):
        dir_a = self.tmp / "a"
        dir_b = self.tmp / "b"
        dir_a.mkdir()
        dir_b.mkdir()
        sha_a = write_random_file(dir_a / "clip.mp4", 5 * 1024 * 1024)
        sha_b = write_random_file(dir_b / "clip.mp4", 7 * 1024 * 1024)
        errors = []

        def send(path):
            try:
                make_loopback_client(self.server).send_file(path, compute_sha256=True)
            except Exception as exc:  # noqa: BLE001 - surfaced via assertion
                errors.append(exc)

        threads = [
            threading.Thread(target=send, args=(p,))
            for p in (dir_a / "clip.mp4", dir_b / "clip.mp4")
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
        self.assertEqual(errors, [])
        received = sorted(p.name for p in self.target_dir.iterdir())
        self.assertEqual(received, ["clip.1.mp4", "clip.mp4"])
        got = {localsend.sha256_file(self.target_dir / n) for n in received}
        self.assertEqual(got, {sha_a, sha_b})


class BatchTests(LoopbackCase):
    def test_batch_uses_one_session_and_delivers_all(self):
        calls = []
        orig = self.client.prepare_upload
        self.client.prepare_upload = lambda metas: (calls.append(len(metas)) or orig(metas))

        shas = {}
        files = []
        for name, size in (("a.jpg", 2_000_000), ("b video.mp4", 4_000_000), ("c.pdf", 300_000)):
            p = self.tmp / name
            shas[name] = write_random_file(p, size)
            files.append(p)

        results = self.client.send_files(files, compute_sha256=True)
        self.assertEqual(calls, [3], "batch must declare all files in one prepare-upload")
        self.assertTrue(all(results.values()))
        for name, sha in shas.items():
            self.assertEqual(localsend.sha256_file(self.target_dir / name), sha)

    def test_one_failed_file_does_not_sink_the_batch(self):
        good = self.tmp / "good.jpg"
        bad = self.tmp / "bad.bin"
        write_random_file(good, 500_000)
        bad.write_bytes(os.urandom(1000))

        orig = self.client.upload_file

        def flaky(session_id, file_id, token, path, *, size):
            if Path(path).name == "bad.bin":
                raise RuntimeError("simulated per-file failure")
            return orig(session_id, file_id, token, path, size=size)

        self.client.upload_file = flaky
        results = self.client.send_files([good, bad])
        self.assertTrue(results[good])
        self.assertFalse(results[bad])
        self.assertTrue((self.target_dir / "good.jpg").exists())


class DiscoveryTests(unittest.TestCase):
    """Finding the phone. This is the half that broke in the field: the
    multicast listen quit after one quiet second, and nothing picked up
    the slack, so every send fell through to the router and failed."""

    def setUp(self):
        self.target_dir = Path(tempfile.mkdtemp(prefix="drawbridge-discovery-"))
        self.addCleanup(shutil.rmtree, self.target_dir, True)
        self.server = start_loopback_server(self.target_dir)
        self.addCleanup(self.server.stop)

    def test_peer_info_identifies_a_running_localsend_host(self):
        info = send_to_phone.peer_info("127.0.0.1", self.server.actual_port)
        self.assertIsNotNone(info)
        self.assertEqual(info["alias"], "Test Mac")
        self.assertEqual(info["fingerprint"], "test-mac")

    def test_peer_info_falls_back_to_register_without_a_get_route(self):
        """Older builds serve only the POST routes. Identifying those is
        what lets a scan find a peer that predates GET /info."""
        handler = self.server._httpd.RequestHandlerClass
        original = handler.do_GET
        handler.do_GET = lambda self: self._send_json(404, {"error": "not found"})
        self.addCleanup(setattr, handler, "do_GET", original)

        info = send_to_phone.peer_info("127.0.0.1", self.server.actual_port)
        self.assertIsNotNone(info)
        self.assertEqual(info["alias"], "Test Mac")

    def test_peer_info_ignores_something_that_is_not_localsend(self):
        junk = socket.socket()
        junk.bind(("127.0.0.1", 0))
        junk.listen(1)
        self.addCleanup(junk.close)
        port = junk.getsockname()[1]
        self.assertIsNone(send_to_phone.peer_info("127.0.0.1", port, timeout=1.0))

    def test_multicast_listen_survives_quiet_seconds(self):
        """A second with no traffic is not the end of the search. On the
        Python macOS ships, socket.timeout is its own class, so catching
        TimeoutError here dropped straight through to OSError and cut the
        listen short. The phone announces every few seconds, so giving up
        after the first silent read meant never finding it.

        Driven off a fake socket rather than the network, so the result
        does not depend on what else happens to be on the LAN."""
        announce = json.dumps(
            {"alias": "blubub", "deviceType": "mobile", "fingerprint": "phone-fp"}
        ).encode("utf-8")

        class QuietThenTalkingSocket:
            """Two silent reads, then the announce, the way a real phone
            that is not mid-broadcast looks."""

            def __init__(self):
                self.reads = 0

            def setsockopt(self, *args):
                pass

            def bind(self, addr):
                pass

            def settimeout(self, value):
                pass

            def close(self):
                pass

            def recvfrom(self, size):
                self.reads += 1
                if self.reads <= 2:
                    raise socket.timeout("timed out")
                return announce, ("192.168.1.64", 53317)

        fake = QuietThenTalkingSocket()
        shim = types.SimpleNamespace(
            **{name: getattr(socket, name) for name in dir(socket) if not name.startswith("_")}
        )
        shim.socket = lambda *args, **kwargs: fake

        with unittest.mock.patch.object(send_to_phone, "socket", shim), \
             unittest.mock.patch.object(send_to_phone, "local_ipv4", lambda: "192.168.1.67"), \
             unittest.mock.patch.object(send_to_phone, "announce_self", lambda *a, **k: None):
            result = send_to_phone.discover_by_multicast("test-mac", timeout=30.0)

        self.assertEqual(result, "192.168.1.64")
        self.assertEqual(
            fake.reads, 3, "discovery stopped reading before the phone spoke up"
        )



    def _multicast_with(self, announces, timeout=0.5):
        """Run discover_by_multicast against a fake socket that delivers
        ``announces`` as (payload_dict, ip) pairs, then goes quiet."""
        queue = [(json.dumps(a).encode("utf-8"), (ip, 53317)) for a, ip in announces]

        class FakeSocket:
            def setsockopt(self, *args):
                pass

            def bind(self, addr):
                pass

            def settimeout(self, value):
                pass

            def close(self):
                pass

            def recvfrom(self, size):
                if queue:
                    return queue.pop(0)
                time.sleep(0.05)
                raise socket.timeout("timed out")

        shim = types.SimpleNamespace(
            **{name: getattr(socket, name) for name in dir(socket) if not name.startswith("_")}
        )
        shim.socket = lambda *args, **kwargs: FakeSocket()
        others = []
        with unittest.mock.patch.object(send_to_phone, "socket", shim), \
             unittest.mock.patch.object(send_to_phone, "local_ipv4", lambda: "192.168.1.67"), \
             unittest.mock.patch.object(send_to_phone, "announce_self", lambda *a, **k: None):
            result = send_to_phone.discover_by_multicast(
                "drawbridge-mac", timeout=timeout, others=others
            )
        return result, others

    def test_multicast_skips_this_mac_and_other_computers(self):
        """Found in the field: an older receiver on this same Mac announces
        under a different fingerprint, and discovery took it for the phone,
        so Send to Phone tried to send to the Mac itself."""
        result, others = self._multicast_with(
            [
                ({"alias": "MacBook", "deviceType": "desktop", "fingerprint": "airdrop-bridge-mac"}, "192.168.1.67"),
                ({"alias": "Office PC", "deviceType": "desktop", "fingerprint": "pc"}, "192.168.1.20"),
                ({"alias": "blubub", "deviceType": "mobile", "fingerprint": "phone"}, "192.168.1.64"),
            ]
        )
        self.assertEqual(result, "192.168.1.64")
        self.assertEqual(others, ["192.168.1.20"])

    def test_multicast_never_returns_a_computer_as_the_phone(self):
        result, others = self._multicast_with(
            [({"alias": "Office PC", "deviceType": "desktop", "fingerprint": "pc"}, "192.168.1.20")]
        )
        self.assertIsNone(result)
        self.assertEqual(others, ["192.168.1.20"])


class ReceiverListenTests(unittest.TestCase):
    def test_receiver_multicast_listen_survives_quiet_seconds(self):
        """Same trap as the sender's discovery: on Python 3.9 a quiet
        second raises socket.timeout, which is not TimeoutError, so the
        receiver's listen thread used to exit after its first second."""

        class QuietSocket:
            def __init__(self):
                self.reads = 0

            def recvfrom(self, size):
                self.reads += 1
                if self.reads <= 2:
                    raise socket.timeout("timed out")
                raise OSError("closed")  # how stop() ends the loop

        tmp = Path(tempfile.mkdtemp(prefix="drawbridge-listen-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        server = localsend.LocalSendServer(
            localsend.make_info("Test Mac", 0), tmp, enable_multicast=False
        )
        fake = QuietSocket()
        server._announce_sock = fake
        server._listen_loop()
        self.assertEqual(fake.reads, 3, "listen loop gave up on a quiet second")


class SenderNameTests(LoopbackCase):
    def test_receiver_is_told_who_sent_each_file(self):
        got = []
        self.server.on_file_received_from = lambda path, sender: got.append((path.name, sender))
        src = self.tmp / "note.txt"
        src.write_bytes(b"hello")
        self.assertTrue(self.client.send_file(src))
        self.assertEqual(got, [("note.txt", "Test Peer")])


class BatchNotifierTests(unittest.TestCase):
    def test_a_burst_of_files_is_one_notification(self):
        shown = []
        notifier = receive_on_mac.BatchNotifier(lambda t, m: shown.append((t, m)), quiet=0.2)
        for name in ("a.jpg", "b.jpg", "c.jpg", "d.jpg"):
            notifier.add(Path(name), "blubub")
        time.sleep(0.6)
        self.assertEqual(shown, [("Received from blubub", "4 files: a.jpg, b.jpg and 2 more")])

    def test_single_file_names_the_file(self):
        title, message = receive_on_mac.BatchNotifier.describe([(Path("clip.mp4"), "")])
        self.assertEqual((title, message), ("Received from your phone", "clip.mp4"))


class SendHelperTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="drawbridge-send-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_folders_expand_and_hidden_files_are_skipped(self):
        trip = self.tmp / "Trip"
        (trip / "day1").mkdir(parents=True)
        (trip / ".hidden").mkdir()
        (trip / "a.jpg").write_bytes(b"a")
        (trip / "day1" / "b.jpg").write_bytes(b"b")
        (trip / ".DS_Store").write_bytes(b"junk")
        (trip / ".hidden" / "c.jpg").write_bytes(b"c")
        single = self.tmp / "single.mp4"
        single.write_bytes(b"s")

        files, problems = send_to_phone.expand_paths(
            [str(trip), str(single), str(single), str(self.tmp / "missing.txt")]
        )
        self.assertEqual([p.name for p in files], ["a.jpg", "b.jpg", "single.mp4"])
        self.assertEqual(len(problems), 1)
        self.assertIn("missing.txt", problems[0])

    def test_human_size(self):
        self.assertEqual(macos.human_size(500), "500 bytes")
        self.assertEqual(macos.human_size(1536), "1.5 KB")
        self.assertEqual(macos.human_size(120 * 1024 * 1024), "120 MB")

    def test_mac_alias_prefers_config_then_computer_name(self):
        self.assertEqual(macos.mac_alias({"mac": {"alias": "Desk"}}), "Desk")
        with unittest.mock.patch.object(macos, "computer_name", lambda: "Dean's Mac"):
            self.assertEqual(macos.mac_alias({"mac": {"alias": ""}}), "Dean's Mac")
            self.assertEqual(macos.mac_alias({}), "Dean's Mac")


class RememberedPhoneTests(unittest.TestCase):
    """The last phone is tried before any search, so a repeat send starts
    at once instead of after several seconds of discovery."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="drawbridge-remember-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        env = unittest.mock.patch.dict(os.environ, {"DRAWBRIDGE_STATE_DIR": str(self.tmp / "state")})
        env.start()
        self.addCleanup(env.stop)
        self.server = start_loopback_server(self.tmp / "target")
        self.addCleanup(self.server.stop)
        self.cfg = {"phone": {"port": self.server.actual_port}}
        # Any fall-through to a real search would be a test failure, and
        # must never touch the actual network.
        self.searched = []
        for name in ("discover_phone", "default_gateway"):
            patcher = unittest.mock.patch.object(
                send_to_phone, name, lambda *a, _n=name, **k: self.searched.append(_n)
            )
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_remembered_phone_is_used_without_searching(self):
        send_to_phone.remember_phone("127.0.0.1", {"alias": "Test Mac", "fingerprint": "test-mac"})
        host, info = send_to_phone.find_phone(self.cfg, "this-mac", "Me")
        self.assertEqual(host, "127.0.0.1")
        self.assertEqual(info["alias"], "Test Mac")
        self.assertEqual(self.searched, [])

    def test_a_different_device_at_the_old_address_is_not_trusted(self):
        send_to_phone.remember_phone("127.0.0.1", {"alias": "Old Phone", "fingerprint": "old-fp"})
        send_to_phone.find_phone(self.cfg, "this-mac", "Me")
        self.assertEqual(self.searched, ["discover_phone", "default_gateway"])

    def test_configured_host_is_tried_first(self):
        cfg = {"phone": {"host": "127.0.0.1", "port": self.server.actual_port}}
        host, info = send_to_phone.find_phone(cfg, "this-mac", "Me")
        self.assertEqual(host, "127.0.0.1")
        self.assertIsNotNone(info)
        self.assertEqual(self.searched, [])

    def test_a_full_send_remembers_the_phone(self):
        src = self.tmp / "clip.bin"
        src.write_bytes(os.urandom(4096))
        cfg_path = self.tmp / "config.json"
        cfg_path.write_text(json.dumps({"phone": {"protocol": "http", "port": self.server.actual_port}}))
        rc = send_to_phone.main(["--config", str(cfg_path), "--host", "127.0.0.1", str(src)])
        self.assertEqual(rc, 0)
        self.assertEqual(send_to_phone.last_phone()["host"], "127.0.0.1")
        self.assertEqual(send_to_phone.last_phone()["alias"], "Test Mac")
        self.assertTrue((self.tmp / "target" / "clip.bin").is_file())


if __name__ == "__main__":
    unittest.main()
