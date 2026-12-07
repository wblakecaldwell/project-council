"""Tiny HTTP helpers shared by every source. Standard library only, no API keys."""
import http.client
import ipaddress
import json
import re
import socket
import time
import urllib.error
import urllib.parse
import urllib.request

UA = "project-council/0.1 (self-hosted project idea tool)"
MAX_BYTES = 5_000_000
MAX_REDIRECTS = 5
_SENSITIVE_HEADERS = frozenset({"authorization", "proxy-authorization", "cookie"})


def _is_public(ip):
    """True only if ip (and any unwrapped IPv4-mapped/6to4/Teredo IPv4) is globally routable."""
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            return _is_public(ip.ipv4_mapped)
        if ip.sixtofour is not None and not _is_public(ip.sixtofour):
            return False
        if ip.teredo is not None and not all(_is_public(a) for a in ip.teredo):
            return False
    return bool(ip.is_global and not ip.is_private and not ip.is_loopback
                and not ip.is_link_local and not ip.is_multicast
                and not ip.is_reserved and not ip.is_unspecified)


def _check_url(url):
    """Reject non-http(s) URLs, embedded credentials, and non-public/internal IPs.

    Resolves DNS once and validates every returned address; returns (host, port, infos)
    so the connection layer can pin to the validated addresses without re-resolving DNS.
    """
    if not isinstance(url, str) or not url.strip():
        raise ValueError("invalid URL")
    p = urllib.parse.urlsplit(url)
    if p.scheme not in ("http", "https"):
        raise ValueError("blocked URL scheme: %r" % p.scheme)
    if p.username is not None or p.password is not None:
        raise ValueError("URL credentials are not allowed")
    host = p.hostname
    if not host:
        raise ValueError("URL has no hostname")
    port = p.port
    if port is None:
        port = 443 if p.scheme == "https" else 80
    elif not (1 <= port <= 65535):
        raise ValueError("invalid port: %r" % port)
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    if not infos:
        raise ValueError("could not resolve host: %s" % host)
    for info in infos:
        addr = info[4][0].split("%", 1)[0]
        ip = ipaddress.ip_address(addr)
        if not _is_public(ip):
            raise ValueError("blocked non-public IP %s for %s" % (ip, host))
    return host, port, infos


def _origin(url):
    p = urllib.parse.urlsplit(url)
    scheme = p.scheme.lower()
    host = (p.hostname or "").lower()
    port = p.port or (443 if scheme == "https" else 80)
    return (scheme, host, port)


def _connect_pinned(addrs, timeout, source_address=None):
    """Connect directly to one of the already-validated getaddrinfo tuples (no second DNS lookup)."""
    err = None
    for af, socktype, proto, _, sa in addrs:
        sock = None
        try:
            sock = socket.socket(af, socktype, proto)
            if timeout is not socket._GLOBAL_DEFAULT_TIMEOUT:
                sock.settimeout(timeout)
            if source_address:
                sock.bind(source_address)
            sock.connect(sa)
            err = None
            return sock
        except OSError as e:
            err = e
            if sock is not None:
                sock.close()
    if err is not None:
        raise err
    raise OSError("no validated addresses to connect to")


class _PinnedHTTPConnection(http.client.HTTPConnection):
    """HTTPConnection that connects directly to pre-validated IPs while keeping original Host."""

    def __init__(self, *args, pinned_addrs=None, **kwargs):
        super().__init__(*args, **kwargs)
        self._pinned_addrs = pinned_addrs

    def connect(self):
        if not self._pinned_addrs:
            raise ValueError("refusing unvalidated connection to %s" % self.host)
        self.sock = _connect_pinned(self._pinned_addrs, self.timeout, self.source_address)
        self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        if self._tunnel_host:
            self._tunnel()


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    """HTTPSConnection that connects to pre-validated IPs while keeping original Host & TLS SNI."""

    def __init__(self, *args, pinned_addrs=None, **kwargs):
        super().__init__(*args, **kwargs)
        self._pinned_addrs = pinned_addrs

    def connect(self):
        if not self._pinned_addrs:
            raise ValueError("refusing unvalidated connection to %s" % self.host)
        self.sock = _connect_pinned(self._pinned_addrs, self.timeout, self.source_address)
        self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        if self._tunnel_host:
            self._tunnel()
        server_hostname = self._tunnel_host or self.host
        self.sock = self._context.wrap_socket(self.sock, server_hostname=server_hostname)


def _pinned_for(req):
    pinned = getattr(req, "_pinned", None)
    if pinned and pinned[0] == req.full_url:
        return pinned[1]
    _, _, infos = _check_url(req.full_url)
    req._pinned = (req.full_url, infos)
    return infos


class _PinnedHTTPHandler(urllib.request.HTTPHandler):
    def http_open(self, req):
        addrs = _pinned_for(req)
        return self.do_open(_PinnedHTTPConnection, req, pinned_addrs=addrs)


class _PinnedHTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req):
        addrs = _pinned_for(req)
        kw = {"context": self._context, "pinned_addrs": addrs}
        if hasattr(self, "_check_hostname"):
            kw["check_hostname"] = self._check_hostname
        return self.do_open(_PinnedHTTPSConnection, req, **kw)


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    max_redirections = MAX_REDIRECTS

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        hops = getattr(req, "_redirect_hops", 0) + 1
        if hops > self.max_redirections:
            fp.close()
            raise ValueError("too many redirects (> %d)" % self.max_redirections)
        try:
            _, _, infos = _check_url(newurl)
        except Exception:
            fp.close()
            raise
        if code == 308 and req.get_method() not in ("GET", "HEAD"):
            raise urllib.error.HTTPError(req.full_url, code, msg, headers, fp)
        new = super().redirect_request(req, fp, 307 if code == 308 else code, msg, headers, newurl)
        if new is not None:
            if _origin(new.full_url) != _origin(req.full_url):
                for hdr_dict in (new.headers, new.unredirected_hdrs):
                    for k in [k for k in hdr_dict if k.lower() in _SENSITIVE_HEADERS]:
                        del hdr_dict[k]
            new._redirect_hops = hops
            new._pinned = (new.full_url, infos)
            if req.get_method() == "HEAD":
                new.method = "HEAD"
        return new

    def http_error_302(self, req, fp, code, msg, headers):
        loc = headers.get("location") or headers.get("uri")
        if loc:
            scheme = urllib.parse.urlsplit(loc).scheme.lower()
            if scheme and scheme not in ("http", "https"):
                fp.close()
                raise ValueError("blocked redirect scheme: %r" % scheme)
        return super().http_error_302(req, fp, code, msg, headers)

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302


_OPENER = urllib.request.build_opener(
    _PinnedHTTPHandler(),
    _PinnedHTTPSHandler(),
    _SafeRedirectHandler(),
)


def read_limited(resp, max_bytes=MAX_BYTES):
    data = resp.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise ValueError("response too large")
    return data


def get(url, retries=2, timeout=30, max_bytes=MAX_BYTES):
    last = None
    for attempt in range(retries + 1):
        try:
            _, _, infos = _check_url(url)
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            req._pinned = (req.full_url, infos)
            with _OPENER.open(req, timeout=timeout) as r:
                return read_limited(r, max_bytes).decode("utf-8", "replace")
        except ValueError:
            raise
        except Exception as e:  # noqa: BLE001 - networks are flaky; retry everything
            last = e
            if attempt < retries:
                time.sleep(3 * (attempt + 1))
    raise last


def get_json(url, **kw):
    return json.loads(get(url, **kw))


def url_ok(url):
    """True if the link loads. Used to check every citation the AI makes."""
    try:
        _, _, infos = _check_url(url)
        req = urllib.request.Request(url, headers={"User-Agent": UA}, method="HEAD")
        req._pinned = (req.full_url, infos)
        try:
            with _OPENER.open(req, timeout=20) as r:
                return r.status < 400
        except urllib.error.HTTPError as e:
            code = e.code
            e.close()
            if code not in (403, 405, 501):
                return False
            _, _, infos = _check_url(url)
            req = urllib.request.Request(url, headers={"User-Agent": UA}, method="GET")
            req._pinned = (req.full_url, infos)
            with _OPENER.open(req, timeout=20) as r:
                r.read(1)
                return r.status < 400
    except Exception:  # noqa: BLE001
        return False


def clip(s, n):
    s = " ".join(re.sub(r"<[^>]+>", " ", s or "").split())
    return s if len(s) <= n else s[:n - 1] + "…"


def slug(s, n=6):
    return (re.sub(r"[^a-z0-9]", "", (s or "").lower()) or "src")[:n]
