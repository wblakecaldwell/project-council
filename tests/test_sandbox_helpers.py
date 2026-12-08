"""Unit tests for sandbox security helpers, egress proxy, and lockdown scripts."""
import datetime
import errno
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

    def _run_handle(self, raw_request, client_addr=("10.0.0.2", 54321)):
        """Send raw_request over a socketpair to egress_proxy.handle() and return (response_bytes, log_output)."""
        c_cli, c_srv = socket.socketpair()
        buf = io.StringIO()
        try:
            c_cli.sendall(raw_request)
            c_cli.shutdown(socket.SHUT_WR)
            with redirect_stdout(buf):
                egress_proxy.handle(c_srv, client_addr)
            c_cli.settimeout(1.0)
            chunks = []
            while True:
                data = c_cli.recv(4096)
                if not data:
                    break
                chunks.append(data)
            return b"".join(chunks), buf.getvalue()
        finally:
            for s in (c_cli, c_srv):
                try:
                    s.close()
                except OSError:
                    pass

    def test_handle_rejects_non_connect_method(self):
        resp, logs = self._run_handle(b"GET http://accounts.google.com/ HTTP/1.1\r\nHost: accounts.google.com\r\n\r\n")
        self.assertIn(b"403 Forbidden", resp)
        self.assertIn("not a CONNECT tunnel", logs)

    def test_handle_rejects_disallowed_host(self):
        resp, logs = self._run_handle(b"CONNECT evil.example:443 HTTP/1.1\r\nHost: evil.example:443\r\n\r\n")
        self.assertIn(b"403 Forbidden", resp)
        self.assertIn("DENY  evil.example:443", logs)

    def test_handle_rejects_non_443_port(self):
        for req in (
            b"CONNECT accounts.google.com:80 HTTP/1.1\r\n\r\n",
            b"CONNECT accounts.google.com:8443 HTTP/1.1\r\n\r\n",
            b"CONNECT accounts.google.com HTTP/1.1\r\n\r\n",
        ):
            with self.subTest(req=req):
                resp, logs = self._run_handle(req)
                self.assertIn(b"403 Forbidden", resp)
                self.assertIn("DENY", logs)

    def test_handle_rejects_dns_resolving_to_non_public_ip(self):
        for bad_ip in ("127.0.0.1", "192.168.1.1", "169.254.169.254", "::1", "::ffff:10.0.0.1"):
            with self.subTest(ip=bad_ip):
                fake_ai = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (bad_ip, 443))]
                with mock.patch.object(egress_proxy.socket, "getaddrinfo", return_value=fake_ai), \
                        mock.patch.object(egress_proxy.socket, "create_connection") as mock_conn:
                    resp, logs = self._run_handle(
                        b"CONNECT accounts.google.com:443 HTTP/1.1\r\nHost: accounts.google.com:443\r\n\r\n"
                    )
                self.assertIn(b"403 Forbidden", resp)
                self.assertIn("resolves to non-public address", logs)
                mock_conn.assert_not_called()

    def test_handle_allows_public_ip_and_forwards_extra_bytes(self):
        c_cli, c_srv = socket.socketpair()
        u_proxy, u_peer = socket.socketpair()

        class _FakeUpstream:
            def __init__(self, sock, peer_ip):
                self._sock = sock
                self._peer_ip = peer_ip

            def fileno(self):
                return self._sock.fileno()

            def recv(self, n):
                return self._sock.recv(n)

            def sendall(self, data):
                return self._sock.sendall(data)

            def settimeout(self, t):
                return self._sock.settimeout(t)

            def getpeername(self):
                return (self._peer_ip, 443)

            def close(self):
                return self._sock.close()

        fake_up = _FakeUpstream(u_proxy, "142.250.80.46")
        fake_ai = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("142.250.80.46", 443))]
        logs = io.StringIO()
        try:
            with mock.patch.object(egress_proxy.socket, "getaddrinfo", return_value=fake_ai), \
                    mock.patch.object(egress_proxy.socket, "create_connection", return_value=fake_up) as mock_conn:
                def run_handle():
                    with redirect_stdout(logs):
                        egress_proxy.handle(c_srv, ("10.0.0.2", 54321))

                t = threading.Thread(target=run_handle, daemon=True)
                t.start()

                c_cli.sendall(
                    b"CONNECT accounts.google.com:443 HTTP/1.1\r\n"
                    b"Host: accounts.google.com:443\r\n\r\n"
                    b"EXTRA-TLS-CLIENTHELLO"
                )
                c_cli.settimeout(2.0)
                u_peer.settimeout(2.0)

                resp = c_cli.recv(256)
                self.assertEqual(resp, b"HTTP/1.1 200 Connection Established\r\n\r\n")
                self.assertEqual(u_peer.recv(256), b"EXTRA-TLS-CLIENTHELLO")

                c_cli.sendall(b"ping")
                self.assertEqual(u_peer.recv(64), b"ping")
                u_peer.sendall(b"pong")
                self.assertEqual(c_cli.recv(64), b"pong")

                c_cli.shutdown(socket.SHUT_WR)
                t.join(timeout=2.0)
                self.assertFalse(t.is_alive())
                mock_conn.assert_called_once_with(("142.250.80.46", 443), timeout=15)
                self.assertIn("ALLOW accounts.google.com:443 (142.250.80.46)", logs.getvalue())
        finally:
            for s in (c_cli, c_srv, u_proxy, u_peer):
                try:
                    s.close()
                except OSError:
                    pass

    def test_max_conns_503_backpressure(self):
        c_cli, c_srv = socket.socketpair()
        full_sem = threading.BoundedSemaphore(1)
        full_sem.acquire()

        class _StopLoop(Exception):
            pass

        fake_srv = mock.MagicMock()
        fake_srv.accept.side_effect = [(c_srv, ("10.0.0.9", 40000)), _StopLoop()]
        logs = io.StringIO()
        try:
            with mock.patch.object(egress_proxy, "_conn_sem", full_sem), \
                    mock.patch.object(egress_proxy.socket, "socket", return_value=fake_srv), \
                    mock.patch.object(egress_proxy.sys, "argv", ["egress_proxy.py", "127.0.0.1", "3128"]), \
                    redirect_stdout(logs):
                with self.assertRaises(_StopLoop):
                    egress_proxy.main()

            c_cli.settimeout(1.0)
            resp = c_cli.recv(256)
            self.assertIn(b"503 Service Unavailable", resp)
            self.assertIn("DENY  (too many concurrent connections)", logs.getvalue())
        finally:
            for s in (c_cli, c_srv):
                try:
                    s.close()
                except OSError:
                    pass

    def test_egress_allow_env_override(self):
        with mock.patch.dict(os.environ, {"EGRESS_ALLOW": " api.anthropic.com , Example.COM , "}):
            mod = _load_module("sandbox_egress_proxy_override", "sandbox/shared/egress_proxy.py")
        self.assertEqual(mod.ALLOW, {"api.anthropic.com", "example.com"})
        self.assertNotIn("accounts.google.com", mod.ALLOW)

    def test_safe_escapes_control_and_non_ascii_chars(self):
        self.assertEqual(egress_proxy._safe("ok-ASCII 123!~"), "ok-ASCII 123!~")
        self.assertEqual(
            egress_proxy._safe("fake\r\n2026-01-01T00:00:00 1.2.3.4 ALLOW evil:443"),
            "fake\\x0d\\x0a2026-01-01T00:00:00 1.2.3.4 ALLOW evil:443",
        )
        self.assertEqual(egress_proxy._safe("\x00\x1b\x7f\xe9"), "\\x00\\x1b\\x7f\\xe9")
        self.assertEqual(egress_proxy._safe("\u2028\u2603"), "\\u2028\\u2603")
        self.assertEqual(egress_proxy._safe("\U0001f600"), "\\U0001f600")

    def test_log_rotation_when_max_bytes_exceeded(self):
        with tempfile.TemporaryDirectory(prefix="council-egress-log-") as td:
            log_path = os.path.join(td, "egress.log")
            with mock.patch.object(egress_proxy, "LOG_FILE", log_path), \
                    mock.patch.object(egress_proxy, "LOG_MAX_BYTES", 50), \
                    redirect_stdout(io.StringIO()):
                egress_proxy.log("first-entry-" + "a" * 50, client="10.0.0.1")
                self.assertTrue(os.path.exists(log_path))
                self.assertFalse(os.path.exists(log_path + ".1"))

                egress_proxy.log("second-entry", client="10.0.0.1")
                self.assertTrue(os.path.exists(log_path + ".1"))

            rotated = Path(log_path + ".1").read_text(encoding="utf-8")
            current = Path(log_path).read_text(encoding="utf-8")
            self.assertIn("first-entry-", rotated)
            self.assertIn("second-entry", current)
            self.assertNotIn("first-entry-", current)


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

    def test_safe_read_and_write_path_escape_and_invalid_relpath(self):
        for bad_rel in ("", "/etc/passwd", ".", "..", "antigravity-cli/./cli.log", "antigravity-cli/../outside"):
            with self.subTest(rel=bad_rel):
                with self.assertRaises(box_helpers.UnsafeFileError):
                    box_helpers.safe_read_bytes(str(self.call_dir), bad_rel, max_bytes=1024)
                with self.assertRaises(box_helpers.UnsafeFileError):
                    box_helpers.safe_write_bytes(str(self.call_dir), bad_rel, b"x")

        with self.assertRaises(box_helpers.UnsafeFileError):
            box_helpers._assert_inside_base(str(self.call_dir), str(self.call_dir))
        with self.assertRaises(box_helpers.UnsafeFileError):
            box_helpers._assert_inside_base(str(self.call_dir), str(self.outside))
        with mock.patch.object(box_helpers.os.path, "commonpath", side_effect=ValueError("different drives")):
            with self.assertRaises(box_helpers.UnsafeFileError):
                box_helpers._assert_inside_base(str(self.call_dir), str(self.call_dir / "a"))

    def test_safe_read_bytes_toctou_eloop_growth_and_directory(self):
        # Directory is not a regular file
        with self.assertRaises(box_helpers.UnsafeFileError):
            box_helpers.safe_read_bytes(str(self.call_dir), "antigravity-cli", max_bytes=1024)

        # Simulated TOCTOU symlink swap caught by O_NOFOLLOW (ELOOP)
        real_open = os.open

        def fake_open(path, flags, *args, **kwargs):
            if path == "cli.log" and "dir_fd" in kwargs:
                raise OSError(errno.ELOOP, "Too many levels of symbolic links")
            return real_open(path, flags, *args, **kwargs)

        with mock.patch.object(box_helpers.os, "open", side_effect=fake_open):
            with self.assertRaises(box_helpers.UnsafeFileError):
                box_helpers.safe_read_bytes(str(self.call_dir), "antigravity-cli/cli.log", max_bytes=1024)

        # File grows beyond max_bytes between fstat() and os.read()
        target = self.call_dir / "antigravity-cli" / "growing.log"
        target.write_bytes(b"small")
        with mock.patch.object(box_helpers.os, "read", return_value=b"x" * 17):
            with self.assertRaises(box_helpers.UnsafeFileError):
                box_helpers.safe_read_bytes(str(self.call_dir), "antigravity-cli/growing.log", max_bytes=16)

    def test_safe_write_bytes_toctou_eloop_and_non_regular_with_reader(self):
        # Simulated TOCTOU symlink swap caught by O_NOFOLLOW (ELOOP)
        real_open = os.open

        def fake_open(path, flags, *args, **kwargs):
            if path == "tok.json" and "dir_fd" in kwargs:
                raise OSError(errno.ELOOP, "Too many levels of symbolic links")
            return real_open(path, flags, *args, **kwargs)

        with mock.patch.object(box_helpers.os, "open", side_effect=fake_open):
            with self.assertRaises(box_helpers.UnsafeFileError):
                box_helpers.safe_write_bytes(str(self.call_dir), "antigravity-cli/tok.json", b"data")

        # FIFO with an active reader opens without ENXIO, so fstat S_ISREG must reject it
        fifo = self.call_dir / "antigravity-cli" / "open-fifo"
        os.mkfifo(str(fifo))
        reader_fd = os.open(str(fifo), os.O_RDONLY | os.O_NONBLOCK)
        try:
            with self.assertRaises(box_helpers.UnsafeFileError):
                box_helpers.safe_write_bytes(str(self.call_dir), "antigravity-cli/open-fifo", b"nope")
        finally:
            os.close(reader_fd)

    def test_safe_copy_out_rejects_malformed_token_json(self):
        cases = (
            ("invalid_utf8", b"\xff\xfe\x00"),
            ("invalid_json", b"{not valid json"),
            ("json_list", b"[1, 2, 3]"),
            ("missing_token_key", b'{"access_token": "abc"}'),
            ("token_not_dict", b'{"token": "not-an-object"}'),
        )
        for name, payload in cases:
            with self.subTest(case=name):
                tok = self.call_dir / "antigravity-cli" / ("%s.json" % name)
                tok.write_bytes(payload)
                dst = self.root / "out" / ("%s.json" % name)
                with self.assertRaises(box_helpers.UnsafeFileError):
                    box_helpers.safe_copy_out(
                        str(self.call_dir),
                        "antigravity-cli/%s.json" % name,
                        str(dst),
                        max_bytes=1024,
                        require_json_token=True,
                    )
                self.assertFalse(dst.exists())

        # Valid token JSON succeeds via CLI --json-token
        good = self.call_dir / "antigravity-cli" / "good.json"
        good.write_text(json.dumps({"token": {"access_token": "ok"}}), encoding="utf-8")
        good_dst = self.root / "out" / "good.json"
        rc = box_helpers.main([
            "safe-copy-out", "--base", str(self.call_dir), "--max-bytes", "1024", "--json-token",
            "antigravity-cli/good.json", str(good_dst),
        ])
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(good_dst.read_text(encoding="utf-8"))["token"]["access_token"], "ok")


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

    def test_tok_mark_expired_cli(self):
        with tempfile.TemporaryDirectory(prefix="council-tok-exp-") as td:
            root = Path(td)
            master = root / "master.json"
            master.write_text(json.dumps({
                "token": {
                    "access_token": "stub-short-val",
                    "refresh_token": "stub-long-val",
                    "expiry": "2099-01-01T00:00:00Z",
                }
            }), encoding="utf-8")
            call = root / "call"
            (call / "antigravity-cli").mkdir(parents=True)

            rc = box_helpers.main([
                "tok-mark-expired", "--mode", "600", str(master), str(call), "antigravity-cli/antigravity-oauth-token"
            ])
            self.assertEqual(rc, 0)
            written_path = call / "antigravity-cli" / "antigravity-oauth-token"
            written = json.loads(written_path.read_text(encoding="utf-8"))
            self.assertEqual(written["token"]["expiry"], "2000-01-01T00:00:00Z")
            self.assertEqual(written["token"]["refresh_token"], "stub-long-val")
            self.assertEqual(stat.S_IMODE(os.stat(str(written_path)).st_mode), 0o600)

            out = io.StringIO()
            with redirect_stdout(out):
                rc = box_helpers.main(["tok-minutes-left", "--base", str(call), "antigravity-cli/antigravity-oauth-token"])
            self.assertEqual(rc, 0)
            self.assertLess(int(out.getvalue().strip()), 0)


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

    def _call_ensure_proxy(self, state, fake_run, allow=None, wait_timeout=0.05):
        return box_helpers.ensure_proxy(
            state_dir=str(state),
            net="agybox",
            proxy="agy-egress",
            proxy_script=str(ROOT / "sandbox/shared/egress_proxy.py"),
            allow=allow,
            wait_timeout=wait_timeout,
            poll_interval=0.01,
            run_fn=fake_run,
        )

    def test_ensure_proxy_system_start_failure(self):
        with tempfile.TemporaryDirectory(prefix="council-proxy-fail-") as td:
            def fake_run(cmd):
                if cmd[:3] == ["container", "system", "status"]:
                    return subprocess.CompletedProcess(cmd, 1, "", "stopped")
                if cmd[:3] == ["container", "system", "start"]:
                    return subprocess.CompletedProcess(cmd, 1, "", "daemon broken")
                raise AssertionError("unexpected command: %r" % (cmd,))

            with self.assertRaisesRegex(RuntimeError, "container system start failed: daemon broken"):
                self._call_ensure_proxy(Path(td), fake_run)

    def test_ensure_proxy_network_create_failure(self):
        with tempfile.TemporaryDirectory(prefix="council-proxy-netfail-") as td:
            def fake_run(cmd):
                if cmd[:3] == ["container", "system", "status"]:
                    return subprocess.CompletedProcess(cmd, 0, "running\n", "")
                if cmd[:3] == ["container", "network", "inspect"]:
                    return subprocess.CompletedProcess(cmd, 1, "", "not found")
                if cmd[:3] == ["container", "network", "create"]:
                    return subprocess.CompletedProcess(cmd, 1, "", "subnet exhausted")
                raise AssertionError("unexpected command: %r" % (cmd,))

            with self.assertRaisesRegex(RuntimeError, "container network create agybox failed: subnet exhausted"):
                self._call_ensure_proxy(Path(td), fake_run)

    def test_ensure_proxy_run_failure_and_allow_env(self):
        with tempfile.TemporaryDirectory(prefix="council-proxy-runfail-") as td:
            seen_run = []

            def fake_run(cmd):
                if cmd[:3] == ["container", "system", "status"]:
                    return subprocess.CompletedProcess(cmd, 0, "running\n", "")
                if cmd[:3] == ["container", "network", "inspect"]:
                    return subprocess.CompletedProcess(cmd, 0, '{"ipv4Gateway": "192.168.128.1"}\n', "")
                if cmd[:2] == ["container", "ls"]:
                    return subprocess.CompletedProcess(cmd, 0, "ID IMAGE\n", "")
                if cmd[:2] == ["container", "run"]:
                    seen_run.append(cmd)
                    return subprocess.CompletedProcess(cmd, 1, "", "image pull failed")
                raise AssertionError("unexpected command: %r" % (cmd,))

            with self.assertRaisesRegex(RuntimeError, "failed to start egress proxy agy-egress: image pull failed"):
                self._call_ensure_proxy(Path(td), fake_run, allow="api.anthropic.com")
            self.assertIn("EGRESS_ALLOW=api.anthropic.com", seen_run[0])

    def test_ensure_proxy_early_exit(self):
        with tempfile.TemporaryDirectory(prefix="council-proxy-exit-") as td:
            def fake_run(cmd):
                if cmd[:3] == ["container", "system", "status"]:
                    return subprocess.CompletedProcess(cmd, 0, "running\n", "")
                if cmd[:3] == ["container", "network", "inspect"]:
                    return subprocess.CompletedProcess(cmd, 0, '{"ipv4Gateway": "192.168.128.1"}\n', "")
                if cmd[:2] == ["container", "ls"]:
                    return subprocess.CompletedProcess(cmd, 0, "ID IMAGE\n", "")
                if cmd[:2] == ["container", "run"]:
                    return subprocess.CompletedProcess(cmd, 0, "started\n", "")
                raise AssertionError("unexpected command: %r" % (cmd,))

            with self.assertRaisesRegex(RuntimeError, "exited before becoming ready"):
                self._call_ensure_proxy(Path(td), fake_run)

    def test_ensure_proxy_timeout_waiting_for_ready_log(self):
        with tempfile.TemporaryDirectory(prefix="council-proxy-timeout-") as td:
            started = [False]

            def fake_run(cmd):
                if cmd[:3] == ["container", "system", "status"]:
                    return subprocess.CompletedProcess(cmd, 0, "running\n", "")
                if cmd[:3] == ["container", "network", "inspect"]:
                    return subprocess.CompletedProcess(cmd, 0, '{"ipv4Gateway": "192.168.128.1"}\n', "")
                if cmd[:2] == ["container", "ls"]:
                    if started[0]:
                        return subprocess.CompletedProcess(cmd, 0, "ID IMAGE\nagy-egress python:3.12-alpine\n", "")
                    return subprocess.CompletedProcess(cmd, 0, "ID IMAGE\n", "")
                if cmd[:2] == ["container", "run"]:
                    started[0] = True
                    return subprocess.CompletedProcess(cmd, 0, "started\n", "")
                if cmd[:2] == ["container", "inspect"]:
                    return subprocess.CompletedProcess(cmd, 0, '{"ip": "192.168.128.2"}\n', "")
                if cmd[:2] == ["container", "logs"]:
                    return subprocess.CompletedProcess(cmd, 0, "starting...\n", "")
                raise AssertionError("unexpected command: %r" % (cmd,))

            with self.assertRaisesRegex(RuntimeError, "timed out waiting for egress proxy agy-egress"):
                self._call_ensure_proxy(Path(td), fake_run, wait_timeout=0.05)

    def test_ensure_proxy_cli_success_and_error(self):
        with tempfile.TemporaryDirectory(prefix="council-proxy-cli-") as td:
            out = io.StringIO()
            with mock.patch.object(box_helpers, "ensure_proxy", return_value="192.168.128.2"), redirect_stdout(out):
                rc = box_helpers.main([
                    "ensure-proxy", "--state", td, "--net", "agybox", "--proxy", "agy-egress",
                    "--proxy-script", str(ROOT / "sandbox/shared/egress_proxy.py"),
                ])
            self.assertEqual(rc, 0)
            self.assertEqual(out.getvalue().strip(), "192.168.128.2")

            err = io.StringIO()
            with mock.patch.object(box_helpers, "ensure_proxy", side_effect=RuntimeError("boom")), redirect_stderr(err):
                rc = box_helpers.main([
                    "ensure-proxy", "--state", td, "--net", "agybox", "--proxy", "agy-egress",
                    "--proxy-script", str(ROOT / "sandbox/shared/egress_proxy.py"),
                ])
            self.assertEqual(rc, 1)
            self.assertIn("boom", err.getvalue())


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
