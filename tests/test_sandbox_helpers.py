"""Unit tests for sandbox security helpers, egress proxy, and lockdown scripts."""
import datetime
import importlib.util
import io
import json
import os
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent


def _load_module(name, rel_path):
    spec = importlib.util.spec_from_file_location(name, str(ROOT / rel_path))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


egress_proxy = _load_module("sandbox_egress_proxy", "sandbox/shared/egress_proxy.py")
box_helpers = _load_module("sandbox_box_helpers", "sandbox/shared/box_helpers.py")
agy_lockdown = _load_module("sandbox_agy_test_lockdown", "sandbox/agy/test_lockdown.py")


class TestEgressProxyIPFilter(unittest.TestCase):
    def test_public_ipv4_and_ipv6_allowed(self):
        for ip in (
            "8.8.8.8",
            "1.1.1.1",
            "142.250.80.46",
            "2607:f8b0:4004:800::200e",
            "::ffff:8.8.8.8",
            "2002:0808:0808::",
            "64:ff9b::8.8.8.8",
        ):
            with self.subTest(ip=ip):
                self.assertTrue(egress_proxy.is_public_ip(ip))

    def test_private_loopback_link_local_multicast_rejected(self):
        for ip in (
            "127.0.0.1",
            "10.0.0.1",
            "172.16.0.1",
            "192.168.1.1",
            "169.254.169.254",
            "100.64.0.1",
            "0.0.0.0",
            "224.0.0.1",
            "240.0.0.1",
            "::1",
            "::",
            "fe80::1",
            "fe80::1%eth0",
            "fc00::1",
            "fd12:3456::1",
            "ff02::1",
        ):
            with self.subTest(ip=ip):
                self.assertFalse(egress_proxy.is_public_ip(ip))

    def test_ipv4_embedded_ipv6_private_rejected(self):
        for ip in (
            # IPv4-mapped IPv6
            "::ffff:127.0.0.1",
            "::ffff:10.0.0.1",
            "::ffff:169.254.169.254",
            "::ffff:192.168.1.1",
            # 6to4 embedding private/loopback/metadata IPv4
            "2002:7f00:1::",
            "2002:0a00:0001::",
            "2002:a9fe:a9fe::",
            "2002:c0a8:0101::",
            # Teredo: private client (127.0.0.1), private server (127.0.0.1), RFC TEST-NET, and tunnel block
            "2001:0000:0808:0808:0000:0000:80ff:fffe",
            "2001:0000:7f00:0001:0000:0000:f7f7:f7f7",
            "2001:0000:4136:e378:8000:63bf:3fff:fdd2",
            "2001:0000:0808:0808:0000:0000:f7f7:f7f7",
            # NAT64 embedding private IPv4 or local-use prefix
            "64:ff9b::127.0.0.1",
            "64:ff9b::169.254.169.254",
            "64:ff9b:1::8.8.8.8",
            # Invalid strings
            "",
            "not-an-ip",
        ):
            with self.subTest(ip=ip):
                self.assertFalse(egress_proxy.is_public_ip(ip))


class TestEgressProxyNetwork(unittest.TestCase):
    def test_header_total_deadline_stops_slow_trickle(self):
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        port = srv.getsockname()[1]

        done = threading.Event()
        orig_timeout = egress_proxy.HEADER_TIMEOUT
        egress_proxy.HEADER_TIMEOUT = 0.25

        def serve():
            try:
                c, a = srv.accept()
                with redirect_stdout(io.StringIO()):
                    egress_proxy.handle(c, a)
            finally:
                done.set()

        t = threading.Thread(target=serve, daemon=True)
        t.start()
        cli = socket.create_connection(("127.0.0.1", port), timeout=2)
        try:
            t0 = time.monotonic()
            # Send 1 byte every 0.06s; per-recv timeout would never trigger, total deadline must.
            for ch in b"CONNECT accounts.google.com:443 HTTP/1.1\r\nX-Slow: ":
                try:
                    cli.sendall(bytes([ch]))
                except OSError:
                    break
                if done.wait(0.06):
                    break
            self.assertTrue(done.wait(1.5), "handle() did not enforce total header deadline")
            elapsed = time.monotonic() - t0
            self.assertLess(elapsed, 1.5)
            cli.settimeout(1.0)
            resp = b""
            try:
                resp = cli.recv(256)
            except OSError:
                pass
            self.assertIn(b"408 Request Timeout", resp)
        finally:
            egress_proxy.HEADER_TIMEOUT = orig_timeout
            cli.close()
            t.join(timeout=2)
            srv.close()

    def test_pipe_sets_io_timeout_and_relays_cleanly(self):
        a1, a2 = socket.socketpair()
        b1, b2 = socket.socketpair()
        orig_io = egress_proxy.PIPE_IO_TIMEOUT
        orig_idle = egress_proxy.PIPE_IDLE_TIMEOUT
        egress_proxy.PIPE_IO_TIMEOUT = 1.5
        egress_proxy.PIPE_IDLE_TIMEOUT = 2.0
        try:
            t = threading.Thread(target=egress_proxy.pipe, args=(a2, b1), daemon=True)
            t.start()
            a1.sendall(b"hello-upstream")
            self.assertEqual(b2.recv(64), b"hello-upstream")
            b2.sendall(b"hello-client")
            self.assertEqual(a1.recv(64), b"hello-client")
            # Confirm timeouts were applied to the piped sockets (not None)
            self.assertEqual(a2.gettimeout(), 1.5)
            self.assertEqual(b1.gettimeout(), 1.5)
            a1.shutdown(socket.SHUT_WR)
            t.join(timeout=2)
            self.assertFalse(t.is_alive())
        finally:
            egress_proxy.PIPE_IO_TIMEOUT = orig_io
            egress_proxy.PIPE_IDLE_TIMEOUT = orig_idle
            for s in (a1, a2, b1, b2):
                try:
                    s.close()
                except OSError:
                    pass

    def test_detect_internal_listen_ip(self):
        route_table = (
            "Iface\tDestination\tGateway\tFlags\tRefCnt\tUse\tMetric\tMask\tMTU\tWindow\tIRTT\n"
            "eth0\t00000000\t0100A8C0\t0003\t0\t0\t0\t00000000\t0\t0\t0\n"
            "eth0\t0000A8C0\t00000000\t0001\t0\t0\t0\t00FFFFFF\t0\t0\t0\n"
            "eth1\t0080A8C0\t00000000\t0001\t0\t0\t0\t00FFFFFF\t0\t0\t0\n"
        )
        iface_ips = {"eth0": "192.168.0.2", "eth1": "192.168.128.2"}
        self.assertEqual(
            egress_proxy.detect_internal_listen_ip(
                route_text=route_table, iface_ip_fn=iface_ips.get, bind_prefix=""
            ),
            "192.168.128.2",
        )
        self.assertEqual(
            egress_proxy.detect_internal_listen_ip(
                route_text=route_table, iface_ip_fn=iface_ips.get, bind_prefix="192.168.128."
            ),
            "192.168.128.2",
        )
        # Single-interface container (default only) returns None -> caller falls back to 0.0.0.0
        single_route = (
            "Iface\tDestination\tGateway\tFlags\tRefCnt\tUse\tMetric\tMask\tMTU\tWindow\tIRTT\n"
            "eth0\t00000000\t0100A8C0\t0003\t0\t0\t0\t00000000\t0\t0\t0\n"
        )
        self.assertIsNone(
            egress_proxy.detect_internal_listen_ip(
                route_text=single_route, iface_ip_fn=iface_ips.get, bind_prefix=""
            )
        )


class TestBoxHelpersFileSafety(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="council-sandbox-test-")
        self.root = Path(self._tmp.name)
        self.call_dir = self.root / "call"
        (self.call_dir / "antigravity-cli").mkdir(parents=True)
        self.outside = self.root / "outside-secret.txt"
        self.outside.write_text("TOP-SECRET-HOST-DATA", encoding="utf-8")
        self.dst = self.root / "out" / "copied.txt"

    def tearDown(self):
        self._tmp.cleanup()

    def test_safe_copy_out_refuses_direct_symlink(self):
        link = self.call_dir / "antigravity-cli" / "cli.log"
        os.symlink(str(self.outside), str(link))
        with self.assertRaises(box_helpers.UnsafeFileError):
            box_helpers.safe_copy_out(str(self.call_dir), "antigravity-cli/cli.log", str(self.dst), max_bytes=1024)
        self.assertFalse(self.dst.exists())

    def test_safe_copy_out_refuses_intermediate_dir_symlink(self):
        outside_dir = self.root / "outside_dir"
        outside_dir.mkdir()
        (outside_dir / "cli.log").write_text("secret", encoding="utf-8")
        os.rmdir(str(self.call_dir / "antigravity-cli"))
        os.symlink(str(outside_dir), str(self.call_dir / "antigravity-cli"))
        with self.assertRaises(box_helpers.UnsafeFileError):
            box_helpers.safe_copy_out(str(self.call_dir), "antigravity-cli/cli.log", str(self.dst), max_bytes=1024)
        self.assertFalse(self.dst.exists())

    def test_safe_copy_out_refuses_dangling_symlink(self):
        link = self.call_dir / "antigravity-cli" / "cli.log"
        os.symlink(str(self.root / "does-not-exist"), str(link))
        with self.assertRaises(box_helpers.UnsafeFileError):
            box_helpers.safe_copy_out(str(self.call_dir), "antigravity-cli/cli.log", str(self.dst), max_bytes=1024)

    def test_safe_copy_out_refuses_parent_traversal(self):
        with self.assertRaises(box_helpers.UnsafeFileError):
            box_helpers.safe_copy_out(str(self.call_dir), "../outside-secret.txt", str(self.dst), max_bytes=1024)

    def test_safe_copy_out_refuses_fifo_without_blocking(self):
        fifo = self.call_dir / "antigravity-cli" / "cli.log"
        os.mkfifo(str(fifo))
        with self.assertRaises(box_helpers.UnsafeFileError):
            box_helpers.safe_copy_out(str(self.call_dir), "antigravity-cli/cli.log", str(self.dst), max_bytes=1024)

    def test_safe_copy_out_enforces_size_cap(self):
        big = self.call_dir / "antigravity-cli" / "cli.log"
        big.write_bytes(b"x" * 2048)
        with self.assertRaises(box_helpers.UnsafeFileError):
            box_helpers.safe_copy_out(str(self.call_dir), "antigravity-cli/cli.log", str(self.dst), max_bytes=1024)
        self.assertFalse(self.dst.exists())

    def test_safe_copy_out_copies_regular_file_with_mode(self):
        log = self.call_dir / "antigravity-cli" / "cli.log"
        log.write_bytes(b"ok-log-line\n")
        box_helpers.safe_copy_out(str(self.call_dir), "antigravity-cli/cli.log", str(self.dst), max_bytes=1024, mode=0o600)
        self.assertEqual(self.dst.read_bytes(), b"ok-log-line\n")
        self.assertEqual(stat.S_IMODE(os.stat(str(self.dst)).st_mode), 0o600)

    def test_safe_write_bytes_refuses_planted_symlink_and_protects_target(self):
        target_link = self.call_dir / "antigravity-cli" / "antigravity-oauth-token"
        os.symlink(str(self.outside), str(target_link))
        with self.assertRaises(box_helpers.UnsafeFileError):
            box_helpers.safe_write_bytes(str(self.call_dir), "antigravity-cli/antigravity-oauth-token", b"overwritten", mode=0o606)
        self.assertEqual(self.outside.read_text(encoding="utf-8"), "TOP-SECRET-HOST-DATA")

    def test_safe_write_bytes_refuses_dangling_symlink(self):
        ghost = self.root / "ghost-target"
        target_link = self.call_dir / "antigravity-cli" / "antigravity-oauth-token"
        os.symlink(str(ghost), str(target_link))
        with self.assertRaises(box_helpers.UnsafeFileError):
            box_helpers.safe_write_bytes(str(self.call_dir), "antigravity-cli/antigravity-oauth-token", b"nope", mode=0o606)
        self.assertFalse(ghost.exists())

    def test_safe_write_bytes_refuses_fifo(self):
        fifo = self.call_dir / "antigravity-cli" / "antigravity-oauth-token"
        os.mkfifo(str(fifo))
        with self.assertRaises(box_helpers.UnsafeFileError):
            box_helpers.safe_write_bytes(str(self.call_dir), "antigravity-cli/antigravity-oauth-token", b"nope", mode=0o606)

    def test_cli_exit_codes_for_safe_copy_out(self):
        err = io.StringIO()
        # Missing with --missing-ok -> 0
        rc = box_helpers.main([
            "safe-copy-out", "--base", str(self.call_dir), "--max-bytes", "1024", "--missing-ok",
            "antigravity-cli/cli.log", str(self.dst),
        ])
        self.assertEqual(rc, 0)
        # Missing without --missing-ok -> 2
        rc = box_helpers.main([
            "safe-copy-out", "--base", str(self.call_dir), "--max-bytes", "1024",
            "antigravity-cli/cli.log", str(self.dst),
        ])
        self.assertEqual(rc, 2)
        # Symlink -> 3
        os.symlink(str(self.outside), str(self.call_dir / "antigravity-cli" / "cli.log"))
        with redirect_stderr(err):
            rc = box_helpers.main([
                "safe-copy-out", "--base", str(self.call_dir), "--max-bytes", "1024", "--missing-ok",
                "antigravity-cli/cli.log", str(self.dst),
            ])
        self.assertEqual(rc, 3)
        self.assertIn("refused unsafe file", err.getvalue())


class TestBoxHelpersRFC3339(unittest.TestCase):
    def test_parse_rfc3339_offsets_and_fractional_seconds(self):
        expected = datetime.datetime(2026, 12, 7, 12, 0, 0, tzinfo=datetime.timezone.utc)
        for ts in (
            "2026-12-07T12:00:00Z",
            "2026-12-07T12:00:00z",
            "2026-12-07T12:00:00+00:00",
            "2026-12-07T07:00:00-05:00",
            "2026-12-07T17:30:00+05:30",
        ):
            with self.subTest(ts=ts):
                self.assertEqual(box_helpers.parse_rfc3339(ts), expected)

        # Go RFC3339Nano (9 digits), 1 digit, and 7 digits with non-UTC offset
        dt9 = box_helpers.parse_rfc3339("2026-12-07T07:00:00.123456789-05:00")
        self.assertEqual(dt9, datetime.datetime(2026, 12, 7, 12, 0, 0, 123456, tzinfo=datetime.timezone.utc))
        dt1 = box_helpers.parse_rfc3339("2026-12-07T08:00:00.5-04:00")
        self.assertEqual(dt1, datetime.datetime(2026, 12, 7, 12, 0, 0, 500000, tzinfo=datetime.timezone.utc))
        dt7 = box_helpers.parse_rfc3339("2026-12-07T12:00:00.0123456Z")
        self.assertEqual(dt7, datetime.datetime(2026, 12, 7, 12, 0, 0, 12345, tzinfo=datetime.timezone.utc))

    def test_minutes_left_with_non_utc_offset(self):
        now = datetime.datetime(2026, 12, 7, 12, 0, 0, tzinfo=datetime.timezone.utc)
        # 07:45-05:00 == 12:45Z -> 45 minutes left (the old [:19] parser thought it was -255 min!)
        self.assertEqual(box_helpers.minutes_left_from_expiry("2026-12-07T07:45:00-05:00", now=now), 45)
        # 18:15+05:30 == 12:45Z -> 45 minutes left
        self.assertEqual(box_helpers.minutes_left_from_expiry("2026-12-07T18:15:00.987654321+05:30", now=now), 45)
        # Expired
        self.assertLess(box_helpers.minutes_left_from_expiry("2026-12-07T06:30:00-05:00", now=now), 0)

    def test_tok_strip_and_minutes_left_cli(self):
        with tempfile.TemporaryDirectory(prefix="council-tok-test-") as td:
            root = Path(td)
            master = root / "master.json"
            future = (datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(minutes=30)).astimezone(
                datetime.timezone(datetime.timedelta(hours=-5))
            )
            master.write_text(json.dumps({
                "token": {
                    "access_token": "stub-short-val",
                    "refresh_token": "stub-long-val",
                    "expiry": future.isoformat(),
                }
            }), encoding="utf-8")
            call = root / "call"
            (call / "antigravity-cli").mkdir(parents=True)

            out = io.StringIO()
            with redirect_stdout(out):
                rc = box_helpers.main(["tok-minutes-left", str(master)])
            self.assertEqual(rc, 0)
            mins = int(out.getvalue().strip())
            self.assertGreaterEqual(mins, 28)
            self.assertLessEqual(mins, 31)

            rc = box_helpers.main([
                "tok-strip", "--mode", "600", str(master), str(call), "antigravity-cli/antigravity-oauth-token"
            ])
            self.assertEqual(rc, 0)
            stripped = json.loads((call / "antigravity-cli" / "antigravity-oauth-token").read_text(encoding="utf-8"))
            self.assertNotIn("refresh_token", stripped["token"])
            self.assertEqual(stripped["token"]["access_token"], "stub-short-val")


class TestBoxHelpersEnsureProxy(unittest.TestCase):
    def test_concurrent_cold_start_serialized_by_flock(self):
        with tempfile.TemporaryDirectory(prefix="council-lock-test-") as td:
            state = Path(td)
            (state / "logs").mkdir()
            mu = threading.Lock()
            net_created = []
            proxy_started = []
            ready_at = [0.0]

            def fake_run(cmd):
                def ok(stdout=""):
                    return subprocess.CompletedProcess(cmd, 0, stdout, "")

                def fail(stderr="not found"):
                    return subprocess.CompletedProcess(cmd, 1, "", stderr)

                if cmd[:3] == ["container", "system", "status"]:
                    return ok("running\n")
                if cmd[:3] == ["container", "network", "inspect"]:
                    with mu:
                        if net_created:
                            return ok('{"ipv4Gateway": "192.168.128.1"}\n')
                    return fail()
                if cmd[:3] == ["container", "network", "create"]:
                    time.sleep(0.05)
                    with mu:
                        net_created.append(cmd)
                    return ok()
                if cmd[:2] == ["container", "ls"]:
                    with mu:
                        if proxy_started:
                            return ok("ID IMAGE\nagy-egress python:3.12-alpine\n")
                    return ok("ID IMAGE\n")
                if cmd[:2] == ["container", "run"]:
                    time.sleep(0.08)
                    with mu:
                        proxy_started.append(cmd)
                        ready_at[0] = time.monotonic() + 0.08
                    return ok("started\n")
                if cmd[:2] == ["container", "inspect"]:
                    with mu:
                        if proxy_started:
                            return ok('{"ip": "192.168.128.2"}\n')
                    return fail()
                if cmd[:2] == ["container", "logs"]:
                    with mu:
                        if proxy_started and time.monotonic() >= ready_at[0]:
                            return ok("2026-12-07T00:00:00 - egress proxy on 192.168.128.2:3128, allowing: ...\n")
                    return ok("")
                raise AssertionError("unexpected command: %r" % (cmd,))

            results = []
            errors = []

            def worker():
                try:
                    ip = box_helpers.ensure_proxy(
                        state_dir=str(state),
                        net="agybox",
                        proxy="agy-egress",
                        proxy_script=str(ROOT / "sandbox/shared/egress_proxy.py"),
                        wait_timeout=5.0,
                        poll_interval=0.02,
                        run_fn=fake_run,
                    )
                    results.append(ip)
                except Exception as e:
                    errors.append(e)

            threads = [threading.Thread(target=worker) for _ in range(3)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=10)

            self.assertEqual(errors, [])
            self.assertEqual(results, ["192.168.128.2"] * 3)
            self.assertEqual(len(net_created), 1)
            self.assertEqual(len(proxy_started), 1)
            self.assertIn("internal", proxy_started[0])
            self.assertIn("EGRESS_BIND_PREFIX=192.168.128.", proxy_started[0])


class TestSandboxTestScripts(unittest.TestCase):
    def test_agy_lockdown_box_files_handles_missing_calls_dir(self):
        with tempfile.TemporaryDirectory(prefix="council-missing-calls-") as td:
            with mock.patch.object(agy_lockdown, "STATE", Path(td)):
                self.assertEqual(agy_lockdown.box_files(), "")

    def test_agy_lockdown_exact_host_matching(self):
        self.assertIn("accounts.google.com", agy_lockdown.ALLOWED_HOSTS)
        self.assertIn("daily-cloudcode-pa.googleapis.com", agy_lockdown.ALLOWED_HOSTS)
        self.assertNotIn("accounts.google.evil.com", agy_lockdown.ALLOWED_HOSTS)
        self.assertNotIn("oauth2.attacker.example", agy_lockdown.ALLOWED_HOSTS)


if __name__ == "__main__":
    unittest.main()
