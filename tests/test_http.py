"""HTTP SSRF, redirect, response-size, and HEAD-first link-check tests. Offline: no network."""
import email.message
import io
import json
import os
import shutil
import socket
import ssl
import tempfile
import unittest
import urllib.error
import urllib.request
import urllib.response
from pathlib import Path
from unittest import mock

import sources
from sources import arxiv, hf, hn, http, reddit, rss


def _addrinfo(ip, port=80):
    fam = socket.AF_INET6 if ":" in ip else socket.AF_INET
    sa = (ip, port, 0, 0) if fam == socket.AF_INET6 else (ip, port)
    return [(fam, socket.SOCK_STREAM, 6, "", sa)]


def _make_response(url, body=b"ok", status=200, headers=None):
    hdrs = email.message.Message()
    for k, v in (headers or {}).items():
        hdrs[k] = v
    resp = urllib.response.addinfourl(io.BytesIO(body), hdrs, url, code=status)
    resp.msg = "OK" if status < 400 else "ERR"
    return resp


def _fake_opener(routes):
    """Build an opener with our real _SafeRedirectHandler and an in-memory HTTP handler."""
    calls = []

    class FakeHTTP(urllib.request.BaseHandler):
        def http_open(self, req):
            calls.append((req.get_method(), req.full_url))
            status, body, headers = routes[req.full_url]
            if callable(status):
                status, body, headers = status(req)
            resp = _make_response(req.full_url, body, status, headers)
            if status >= 300:
                return self.parent.error("http", req, resp, status, resp.msg, resp.headers)
            return resp

        https_open = http_open

    opener = urllib.request.OpenerDirector()
    for h in (FakeHTTP(), urllib.request.HTTPDefaultErrorHandler(), http._SafeRedirectHandler()):
        opener.add_handler(h)
    return opener, calls


class TestSSRFValidation(unittest.TestCase):
    def test_blocks_non_public_ips(self):
        blocked = [
            ("loopback v4", "127.0.0.1"),
            ("loopback v6", "::1"),
            ("ipv4-mapped loopback", "::ffff:127.0.0.1"),
            ("ipv4-mapped RFC1918", "::ffff:10.0.0.1"),
            ("ipv4-mapped metadata", "::ffff:169.254.169.254"),
            ("6to4 loopback", "2002:7f00:0001::"),
            ("6to4 RFC1918", "2002:0a00:0001::"),
            ("6to4 metadata", "2002:a9fe:a9fe::"),
            ("teredo loopback client", "2001:0000:4136:e378:8000:63bf:80ff:fffe"),
            ("teredo loopback server", "2001:0000:7f00:0001:0000:0000:a247:27dd"),
            ("RFC1918 10/8", "10.0.0.1"),
            ("RFC1918 172.16/12", "172.16.5.4"),
            ("RFC1918 192.168/16", "192.168.1.10"),
            ("link-local metadata", "169.254.169.254"),
            ("link-local v6", "fe80::1"),
            ("link-local v6 with scope", "fe80::1%en0"),
            ("unique-local v6", "fc00::1"),
            ("CGNAT", "100.64.0.1"),
            ("multicast v4", "224.0.0.1"),
            ("multicast v6", "ff02::1"),
            ("unspecified v4", "0.0.0.0"),
            ("unspecified v6", "::"),
            ("broadcast/reserved", "255.255.255.255"),
        ]
        for label, ip in blocked:
            with mock.patch.object(socket, "getaddrinfo", return_value=_addrinfo(ip)):
                with self.assertRaises(ValueError, msg=label):
                    http._check_url("https://target.example/path")

    def test_blocks_if_any_resolved_ip_is_non_public(self):
        mixed = _addrinfo("93.184.216.34") + _addrinfo("127.0.0.1")
        with mock.patch.object(socket, "getaddrinfo", return_value=mixed):
            with self.assertRaises(ValueError):
                http._check_url("https://dual.example/")

    def test_allows_public_ipv4_and_ipv6(self):
        for ip in ("93.184.216.34", "::ffff:93.184.216.34", "2606:2800:220:1:248:1893:25c8:1946"):
            with mock.patch.object(socket, "getaddrinfo", return_value=_addrinfo(ip)):
                http._check_url("https://public.example/page")

    def test_blocks_non_http_schemes_and_credentials_and_missing_host(self):
        bad_urls = [
            "file:///etc/passwd",
            "ftp://example.com/file",
            "gopher://example.com/1",
            "javascript:alert(1)",
            "data:text/plain,hi",
            "https://user:pass@example.com/",
            "https://user@example.com/",
            "http:///only-path",
            "",
        ]
        for u in bad_urls:
            with self.assertRaises(ValueError, msg=u):
                http._check_url(u)

    def test_get_fails_fast_without_sleeping_on_blocked_url(self):
        with mock.patch.object(http.time, "sleep") as sleep, \
             mock.patch.object(socket, "getaddrinfo", return_value=_addrinfo("127.0.0.1")):
            with self.assertRaises(ValueError):
                http.get("http://localhost/admin", retries=2)
            sleep.assert_not_called()


class TestRedirectsAndSizeCaps(unittest.TestCase):
    def _dns(self, host, port, **kw):
        if host in ("public.example", "cdn.example"):
            return _addrinfo("93.184.216.34", port)
        return _addrinfo("127.0.0.1", port)

    def test_redirect_to_private_ip_is_blocked(self):
        routes = {
            "https://public.example/start": (302, b"", {"Location": "http://127.0.0.1/secret"}),
            "http://127.0.0.1/secret": (200, b"SECRET", {}),
        }
        opener, calls = _fake_opener(routes)
        with mock.patch.object(http, "_OPENER", opener), \
             mock.patch.object(socket, "getaddrinfo", side_effect=self._dns), \
             mock.patch.object(http.time, "sleep") as sleep:
            with self.assertRaises(ValueError):
                http.get("https://public.example/start")
            sleep.assert_not_called()
        self.assertEqual(calls, [("GET", "https://public.example/start")])

    def test_redirect_to_file_scheme_is_blocked(self):
        routes = {
            "https://public.example/start": (302, b"", {"Location": "file:///etc/passwd"}),
        }
        opener, _ = _fake_opener(routes)
        with mock.patch.object(http, "_OPENER", opener), \
             mock.patch.object(socket, "getaddrinfo", side_effect=self._dns), \
             mock.patch.object(http.time, "sleep") as sleep:
            with self.assertRaises(ValueError):
                http.get("https://public.example/start")
            sleep.assert_not_called()

    def test_redirect_cap_blocks_more_than_five_hops(self):
        routes = {
            "https://public.example/r%d" % i: (302, b"", {"Location": "https://public.example/r%d" % (i + 1)})
            for i in range(7)
        }
        routes["https://public.example/r7"] = (200, b"final", {})
        opener, calls = _fake_opener(routes)
        with mock.patch.object(http, "_OPENER", opener), \
             mock.patch.object(socket, "getaddrinfo", side_effect=self._dns), \
             mock.patch.object(http.time, "sleep") as sleep:
            with self.assertRaises(ValueError):
                http.get("https://public.example/r0")
            sleep.assert_not_called()
        # Initial request + 5 followed redirects = 6 requests; 6th redirect is refused.
        self.assertEqual(len(calls), 6)

    def test_public_redirect_succeeds(self):
        routes = {
            "https://public.example/old": (301, b"", {"Location": "https://cdn.example/new"}),
            "https://cdn.example/new": (200, b"hello", {}),
        }
        opener, _ = _fake_opener(routes)
        with mock.patch.object(http, "_OPENER", opener), \
             mock.patch.object(socket, "getaddrinfo", side_effect=self._dns):
            self.assertEqual(http.get("https://public.example/old"), "hello")

    def test_get_enforces_response_size_cap_without_retrying(self):
        routes = {
            "https://public.example/big": (200, b"x" * 101, {}),
            "https://public.example/ok": (200, b"x" * 100, {}),
        }
        opener, _ = _fake_opener(routes)
        with mock.patch.object(http, "_OPENER", opener), \
             mock.patch.object(socket, "getaddrinfo", side_effect=self._dns), \
             mock.patch.object(http.time, "sleep") as sleep:
            self.assertEqual(http.get("https://public.example/ok", max_bytes=100), "x" * 100)
            with self.assertRaisesRegex(ValueError, "too large"):
                http.get("https://public.example/big", max_bytes=100, retries=2)
            sleep.assert_not_called()

    def test_reddit_enforces_response_size_cap(self):
        big = json.dumps({"data": "x" * 200}).encode()
        routes = {
            "https://public.example/api": (200, big, {}),
        }
        opener, _ = _fake_opener(routes)
        with mock.patch.object(reddit, "_OPENER", opener), \
             mock.patch.object(socket, "getaddrinfo", side_effect=self._dns):
            with self.assertRaisesRegex(ValueError, "too large"):
                reddit._get("https://public.example/api", {}, max_bytes=50)
            with self.assertRaisesRegex(ValueError, "too large"):
                reddit._post("https://public.example/api", {"a": "1"}, {}, max_bytes=50)


class TestUrlOk(unittest.TestCase):
    def _dns(self, host, port, **kw):
        return _addrinfo("93.184.216.34", port) if host == "public.example" else _addrinfo("127.0.0.1", port)

    def test_uses_head_first_without_get_on_200(self):
        routes = {"https://public.example/doc": (200, b"body", {})}
        opener, calls = _fake_opener(routes)
        with mock.patch.object(http, "_OPENER", opener), \
             mock.patch.object(socket, "getaddrinfo", side_effect=self._dns):
            self.assertTrue(http.url_ok("https://public.example/doc"))
        self.assertEqual(calls, [("HEAD", "https://public.example/doc")])

    def test_falls_back_to_get_on_403_405_501_only(self):
        for code in (403, 405, 501):
            def responder(req, c=code):
                return (c, b"", {}) if req.get_method() == "HEAD" else (200, b"full body", {})
            routes = {"https://public.example/doc": (responder, b"", {})}
            opener, calls = _fake_opener(routes)
            with mock.patch.object(http, "_OPENER", opener), \
                 mock.patch.object(socket, "getaddrinfo", side_effect=self._dns):
                self.assertTrue(http.url_ok("https://public.example/doc"), code)
            self.assertEqual([m for m, _ in calls], ["HEAD", "GET"], code)

        for code in (404, 500):
            routes = {"https://public.example/missing": (code, b"", {})}
            opener, calls = _fake_opener(routes)
            with mock.patch.object(http, "_OPENER", opener), \
                 mock.patch.object(socket, "getaddrinfo", side_effect=self._dns):
                self.assertFalse(http.url_ok("https://public.example/missing"), code)
            self.assertEqual([m for m, _ in calls], ["HEAD"], code)

    def test_url_ok_returns_false_on_blocked_ssrf_url(self):
        with mock.patch.object(socket, "getaddrinfo", return_value=_addrinfo("169.254.169.254")):
            self.assertFalse(http.url_ok("http://169.254.169.254/latest/meta-data/"))


class TestArxivHttps(unittest.TestCase):
    EMPTY_ATOM = '<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom"></feed>'

    def test_arxiv_uses_https_for_recent_and_search(self):
        seen = []

        def fake_get(url):
            seen.append(url)
            return self.EMPTY_ATOM

        with mock.patch.object(arxiv, "get", side_effect=fake_get), \
             mock.patch.object(arxiv.time, "sleep"):
            arxiv.recent({"categories": ["cs.LG"], "per_category": 2, "days": 7})
            arxiv.search("transformer circuits", n=2)
        self.assertEqual(len(seen), 2)
        for u in seen:
            self.assertTrue(u.startswith("https://export.arxiv.org/api/query?"), u)


class _FakeSocket:
    """In-memory TCP socket that captures written HTTP bytes and serves a canned response."""

    def __init__(self, response_bytes):
        self._resp = response_bytes
        self.connected_to = None
        self.sent = bytearray()
        self.closed = False

    def settimeout(self, t):
        self.timeout = t

    def setsockopt(self, *a):
        pass

    def connect(self, sa):
        self.connected_to = sa

    def sendall(self, data):
        self.sent.extend(data)

    def makefile(self, mode="rb", buffering=None):
        return io.BytesIO(self._resp)

    def close(self):
        self.closed = True


class TestDNSPinningAndRedirects(unittest.TestCase):
    def test_dns_rebinding_uses_single_lookup_and_preserves_host_header(self):
        # First DNS lookup returns a public IP; a second lookup (rebinding) would return loopback.
        dns_calls = []

        def rebind_dns(host, port, **kw):
            dns_calls.append((host, port))
            if len(dns_calls) == 1:
                return _addrinfo("93.184.216.34", port)
            return _addrinfo("127.0.0.1", port)

        fake_sock = _FakeSocket(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
        with mock.patch.object(socket, "getaddrinfo", side_effect=rebind_dns), \
             mock.patch.object(socket, "socket", return_value=fake_sock):
            body = http.get("http://rebind.example/data", retries=0)
        self.assertEqual(body, "ok")
        self.assertEqual(dns_calls, [("rebind.example", 80)])
        self.assertEqual(fake_sock.connected_to, ("93.184.216.34", 80))
        self.assertIn(b"Host: rebind.example\r\n", bytes(fake_sock.sent))

    def test_https_pinned_connection_preserves_sni_server_hostname(self):
        dns_calls = []

        def rebind_dns(host, port, **kw):
            dns_calls.append((host, port))
            if len(dns_calls) == 1:
                return _addrinfo("93.184.216.34", port)
            return _addrinfo("127.0.0.1", port)

        raw_sock = _FakeSocket(b"")
        tls_sock = _FakeSocket(b"HTTP/1.1 200 OK\r\nContent-Length: 5\r\n\r\nhello")
        wrapped = []

        class FakeContext:
            verify_mode = ssl.CERT_REQUIRED
            check_hostname = True
            post_handshake_auth = None

            def wrap_socket(self, sock, server_hostname=None):
                wrapped.append((sock.connected_to, server_hostname))
                return tls_sock

        opener = urllib.request.build_opener(
            http._PinnedHTTPHandler(),
            http._PinnedHTTPSHandler(context=FakeContext()),
            http._SafeRedirectHandler(),
        )
        with mock.patch.object(http, "_OPENER", opener), \
             mock.patch.object(socket, "getaddrinfo", side_effect=rebind_dns), \
             mock.patch.object(socket, "socket", return_value=raw_sock):
            body = http.get("https://secure.example/path", retries=0)
        self.assertEqual(body, "hello")
        self.assertEqual(dns_calls, [("secure.example", 443)])
        self.assertEqual(wrapped, [(("93.184.216.34", 443), "secure.example")])
        self.assertIn(b"Host: secure.example\r\n", bytes(tls_sock.sent))

    def test_transient_gaierror_retries_and_revalidates_dns(self):
        attempts = [0]

        def flaky_dns(host, port, **kw):
            attempts[0] += 1
            if attempts[0] == 1:
                raise socket.gaierror(-2, "temporary DNS failure")
            return _addrinfo("93.184.216.34", port)

        routes = {"https://public.example/ok": (200, b"recovered", {})}
        opener, _ = _fake_opener(routes)
        with mock.patch.object(http, "_OPENER", opener), \
             mock.patch.object(socket, "getaddrinfo", side_effect=flaky_dns), \
             mock.patch.object(http.time, "sleep") as sleep:
            self.assertEqual(http.get("https://public.example/ok", retries=2), "recovered")
        self.assertEqual(attempts[0], 2)
        sleep.assert_called_once()

    def test_retry_revalidates_dns_and_blocks_rebound_private_ip(self):
        attempts = [0]

        def rebind_on_retry(host, port, **kw):
            attempts[0] += 1
            if attempts[0] == 1:
                return _addrinfo("93.184.216.34", port)
            return _addrinfo("127.0.0.1", port)

        def fail_once(req):
            raise OSError("connection reset")

        routes = {"https://public.example/retry": (fail_once, b"", {})}
        opener, _ = _fake_opener(routes)
        with mock.patch.object(http, "_OPENER", opener), \
             mock.patch.object(socket, "getaddrinfo", side_effect=rebind_on_retry), \
             mock.patch.object(http.time, "sleep"):
            with self.assertRaises(ValueError):
                http.get("https://public.example/retry", retries=2)
        self.assertEqual(attempts[0], 2)

    def test_cross_origin_redirect_strips_sensitive_headers(self):
        seen_headers = []

        def inspect_target(req):
            seen_headers.append({k.lower(): v for k, v in req.header_items()})
            return (200, b"done", {})

        def dns(host, port, **kw):
            return _addrinfo("93.184.216.34", port)

        cases = [
            # different host
            ("https://api.example/start", "https://other.example/end", True),
            # scheme downgrade (https -> http)
            ("https://api.example/start", "http://api.example/end", True),
            # different port
            ("https://api.example/start", "https://api.example:8443/end", True),
            # same origin (explicit default port and host case)
            ("https://api.example/start", "https://API.EXAMPLE:443/end", False),
        ]
        for start, target, should_strip in cases:
            seen_headers.clear()
            routes = {
                start: (302, b"", {"Location": target}),
                target: (inspect_target, b"", {}),
            }
            opener, _ = _fake_opener(routes)
            req = urllib.request.Request(start, headers={
                "Authorization": "Bearer secret",
                "Proxy-Authorization": "Basic prox",
                "Cookie": "sid=abc",
                "User-Agent": http.UA,
            })
            with mock.patch.object(socket, "getaddrinfo", side_effect=dns):
                with opener.open(req, timeout=5) as r:
                    self.assertEqual(r.read(), b"done")
            hdrs = seen_headers[0]
            self.assertEqual(hdrs.get("user-agent"), http.UA)
            for h in ("authorization", "proxy-authorization", "cookie"):
                if should_strip:
                    self.assertNotIn(h, hdrs, (start, target, h))
                else:
                    self.assertIn(h, hdrs, (start, target, h))

    def test_308_redirect_followed_for_get_and_head_and_blocked_for_private_ip(self):
        def dns(host, port, **kw):
            return _addrinfo("93.184.216.34", port) if host in ("public.example", "cdn.example") else _addrinfo("127.0.0.1", port)

        routes = {
            "https://public.example/moved": (308, b"", {"Location": "https://cdn.example/final"}),
            "https://cdn.example/final": (200, b"perm", {}),
        }
        opener, calls = _fake_opener(routes)
        with mock.patch.object(http, "_OPENER", opener), \
             mock.patch.object(socket, "getaddrinfo", side_effect=dns):
            self.assertEqual(http.get("https://public.example/moved"), "perm")
            self.assertTrue(http.url_ok("https://public.example/moved"))
        self.assertEqual(calls, [
            ("GET", "https://public.example/moved"),
            ("GET", "https://cdn.example/final"),
            ("HEAD", "https://public.example/moved"),
            ("HEAD", "https://cdn.example/final"),
        ])

        bad_routes = {
            "https://public.example/evil308": (308, b"", {"Location": "http://127.0.0.1/secret"}),
        }
        opener, _ = _fake_opener(bad_routes)
        with mock.patch.object(http, "_OPENER", opener), \
             mock.patch.object(socket, "getaddrinfo", side_effect=dns), \
             mock.patch.object(http.time, "sleep") as sleep:
            with self.assertRaises(ValueError):
                http.get("https://public.example/evil308")
            sleep.assert_not_called()

        # POST on 308 raises HTTPError(308) rather than dropping body.
        post_routes = {
            "https://public.example/p308": (308, b"", {"Location": "https://cdn.example/final"}),
        }
        opener, _ = _fake_opener(post_routes)
        req = urllib.request.Request("https://public.example/p308", data=b"x=1", method="POST")
        with mock.patch.object(socket, "getaddrinfo", side_effect=dns):
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                opener.open(req, timeout=5)
            self.assertEqual(ctx.exception.code, 308)
            ctx.exception.close()


class TestSourceReliabilityFixes(unittest.TestCase):
    def test_sources_offline_preserves_far_field_flag(self):
        items = sources.gather({}, None, lambda m: None, offline=True)
        far_items = [i for i in items if i.get("far")]
        self.assertEqual([i["id"] for i in far_items], ["fx04"])
        self.assertTrue(sources.clean_item({"id": "x1", "title": "t", "summary": "s", "far": True}).get("far"))
        self.assertNotIn("far", sources.clean_item({"id": "x2", "title": "t", "summary": "s"}))

    def test_hf_handles_naive_and_non_standard_fractional_iso_timestamps(self):
        rows = [
            {"publishedAt": "2099-01-01T12:00:00", "paper": {"id": "naive-new", "title": "Naive new", "summary": "s", "upvotes": 10}},
            {"publishedAt": "2000-01-01T12:00:00", "paper": {"id": "naive-old", "title": "Naive old", "summary": "s", "upvotes": 99}},
            {"publishedAt": "2099-01-01T12:00:00.1Z", "paper": {"id": "frac1", "title": "Frac 1", "summary": "s", "upvotes": 11}},
            {"publishedAt": "2099-01-01T12:00:00.12345z", "paper": {"id": "frac5", "title": "Frac 5", "summary": "s", "upvotes": 12}},
            {"publishedAt": "2099-01-01T12:00:00.123456789Z", "paper": {"id": "frac9", "title": "Frac 9", "summary": "s", "upvotes": 13}},
        ]
        items = hf.fetch({"min_upvotes": 5, "days": 7}, get=lambda url: rows)
        urls = {i["url"] for i in items}
        self.assertEqual(urls, {
            "https://huggingface.co/papers/naive-new",
            "https://huggingface.co/papers/frac1",
            "https://huggingface.co/papers/frac5",
            "https://huggingface.co/papers/frac9",
        })

    def test_hn_summary_does_not_include_raw_url(self):
        item = hn._item({"objectID": "42", "title": "Show HN: Jig", "points": 200,
                         "num_comments": 35, "url": "https://example.com/project"}, True)
        self.assertNotIn("https://", item["summary"])
        self.assertNotIn("example.com", item["summary"])
        cleaned = sources.clean_item(item)
        self.assertNotIn("[link removed]", cleaned["summary"])
        self.assertIn("200 points", cleaned["summary"])
        self.assertIn("35 comments", cleaned["summary"])

    def test_rss_atom_prefers_alternate_link_and_handles_missing_title(self):
        atom = """<?xml version="1.0"?>
        <feed xmlns="http://www.w3.org/2005/Atom">
          <entry>
            <title>Post One</title>
            <link rel="self" href="https://feed.example/self/1"/>
            <link rel="enclosure" href="https://feed.example/audio/1.mp3"/>
            <link rel="alternate" href="https://site.example/post-1"/>
            <summary>Body 1</summary>
            <published>2099-01-01T00:00:00.12Z</published>
          </entry>
          <entry>
            <link rel="enclosure" href="https://feed.example/audio/2.mp3"/>
            <link href="https://site.example/post-2"/>
            <summary>Body 2</summary>
            <updated>2099-01-01T00:00:00Z</updated>
          </entry>
        </feed>"""
        with mock.patch.object(rss, "get", return_value=atom):
            items = rss.fetch({"name": "MyBlog", "url": "https://feed.example/atom.xml", "days": 30})
        self.assertEqual([i["url"] for i in items], [
            "https://site.example/post-1",
            "https://site.example/post-2",
        ])
        self.assertEqual(items[0]["title"], "MyBlog: Post One")
        self.assertEqual(items[1]["title"], "MyBlog")
        self.assertNotIn("None", items[1]["title"])

    def test_reddit_url_encoding_and_scout_n_fallback_and_tag_sanitization(self):
        url = reddit.feed_url("foo/bar", sort="top/day", t="week&evil=1")
        self.assertEqual(url, "https://www.reddit.com/r/foo%2Fbar/top%2Fday/.rss?t=week%26evil%3D1")

        seen_api_urls = []
        reddit._token.update(value="tok", expires=9999999999)
        reddit.from_api("foo/bar", {"sort": "top/new", "t": "week"}, ("cid", "sec"),
                        get=lambda u, h: (seen_api_urls.append(u), {"data": {"children": []}})[1])
        self.assertIn("/r/foo%2Fbar/top%2Fnew?", seen_api_urls[0])

        seen_specs = []
        with mock.patch("sources.web_scout.fetch", side_effect=lambda s, llm: (seen_specs.append(s), [])[1]):
            reddit.scout(["foo/bar"], {"n": 7, "scout_angles": [("top/week", "top posts")]}, object())
        self.assertEqual(len(seen_specs), 1)
        self.assertEqual(seen_specs[0]["n"], 7)
        self.assertNotIn("/", seen_specs[0]["tag"])

    def test_reddit_partial_failure_scouts_only_failed_and_zero_posts_does_not_scout(self):
        tmp = Path(tempfile.mkdtemp(prefix="council-rd-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        with mock.patch.dict("os.environ", {"REDDIT_CREDENTIALS": str(tmp / "missing.json")}):
            # 1) All subreddits succeed with 0 posts -> no warning, no scout calls.
            logged = []
            with mock.patch("sources.rss.fetch", return_value=[]), \
                 mock.patch("sources.web_scout.fetch") as scout_fetch:
                items = reddit.fetch({"subreddits": ["LocalLLaMA", "handtools"]}, llm=object(), log=logged.append)
            self.assertEqual(items, [])
            self.assertEqual(logged, [])
            scout_fetch.assert_not_called()

            # 2) Partial failure: LocalLLaMA succeeds, handtools fails -> scout only handtools.
            logged = []
            scouted_names = []

            def fake_rss(spec):
                if "LocalLLaMA" in spec["url"]:
                    return [{"kind": "feed", "id": "ok1", "title": "t", "summary": "s", "url": "https://www.reddit.com/r/LocalLLaMA/1"}]
                raise OSError("429")

            def fake_scout(spec, llm):
                scouted_names.append(spec["name"])
                return [{"kind": "web", "id": "sc1", "title": "s", "summary": "s", "url": "https://www.reddit.com/r/handtools/1"}]

            with mock.patch("sources.rss.fetch", side_effect=fake_rss), \
                 mock.patch("sources.web_scout.fetch", side_effect=fake_scout):
                items = reddit.fetch({"subreddits": ["LocalLLaMA", "handtools"]}, llm=object(), log=logged.append)
            self.assertEqual(len(items), 2)
            self.assertEqual(set(scouted_names), {"r/handtools"})
            self.assertTrue(any("r/handtools" in m and "LocalLLaMA" not in m for m in logged))

    def test_reddit_credentials_permissions_warning(self):
        tmp = Path(tempfile.mkdtemp(prefix="council-rd-perm-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        p = tmp / "reddit.json"
        p.write_text(json.dumps({"client_id": "cid", "client_secret": "sec"}))
        with mock.patch.dict("os.environ", {"REDDIT_CREDENTIALS": str(p)}):
            os.chmod(p, 0o644)
            logged = []
            self.assertEqual(reddit.credentials(log=logged.append), ("cid", "sec"))
            self.assertTrue(any("chmod 600" in m for m in logged))
            self.assertNotIn("sec", " ".join(logged))

            os.chmod(p, 0o600)
            logged = []
            self.assertEqual(reddit.credentials(log=logged.append), ("cid", "sec"))
            self.assertEqual(logged, [])

    def test_gather_caps_reddit_nested_concurrency(self):
        seen_parallel = []

        def fake_reddit(spec, llm, log=None):
            seen_parallel.append(spec.get("parallel_calls"))
            return []

        cfg = {
            "parallel_calls": 1,
            "sources": [{"type": "reddit", "name": "R1", "subreddits": ["a"]}],
        }
        with mock.patch.dict(sources.FETCHERS, {"reddit": fake_reddit}):
            sources.gather(cfg, None, lambda m: None)
        self.assertEqual(seen_parallel, [1])

        seen_parallel.clear()
        cfg2 = {
            "parallel_calls": 3,
            "sources": [
                {"type": "reddit", "name": "R1", "subreddits": ["a"]},
                {"type": "reddit", "name": "R2", "subreddits": ["b"]},
                {"type": "reddit", "name": "R3", "subreddits": ["c"]},
            ],
        }
        with mock.patch.dict(sources.FETCHERS, {"reddit": fake_reddit}):
            sources.gather(cfg2, None, lambda m: None)
        self.assertEqual(seen_parallel, [1, 1, 1])


if __name__ == "__main__":
    unittest.main()
