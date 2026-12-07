"""A tiny allowlisting web proxy shared by the council boxes.

The box has no direct route to the internet. The CLI inside is told to send all
web traffic here (HTTPS_PROXY). This proxy only opens tunnels to the hosts in
ALLOW and port 443; anything else gets "403 Forbidden". Every decision is logged
to stdout so you can see exactly what the box tried to reach.

It also refuses any allowed name that resolves to a non-public, multicast,
reserved, or unspecified address (including IPv4-embedded IPv6 addresses such
as IPv4-mapped, 6to4, Teredo, and NAT64), so it can never be used to reach the
Mac or the home network.

It never sees the content of the traffic (it's encrypted end to end); it only
sees which host the box asked for.

Run:  python3 egress_proxy.py [listen_host|internal] [port]

Passing "internal" as listen_host binds only to the non-default (box-only)
network interface when detectable on Linux (or the interface matching
EGRESS_BIND_PREFIX if set), falling back to 0.0.0.0 if ambiguous or unavailable.
"""
import fcntl
import ipaddress
import os
import selectors
import socket
import struct
import sys
import threading
import time

ALLOW = {
    "cloudcode-pa.googleapis.com",   # the model calls (your Antigravity quota)
    "daily-cloudcode-pa.googleapis.com",  # same service, the endpoint agy actually uses
    "oauth2.googleapis.com",         # refreshing the sign-in
    "accounts.google.com",           # sign-in
    "www.googleapis.com",            # who-am-I lookup after sign-in
}
# Another box can reuse this filter with its own list: EGRESS_ALLOW="host1,host2"
# replaces the list above (the Claude box sets it to api.anthropic.com).
if os.environ.get("EGRESS_ALLOW"):
    ALLOW = {h.strip().lower() for h in os.environ["EGRESS_ALLOW"].split(",") if h.strip()}


LOG_FILE = os.environ.get("EGRESS_LOG")  # optional: also append every line to this file
LOG_MAX_BYTES = int(os.environ.get("EGRESS_LOG_MAX_BYTES", str(10 * 1024 * 1024)))
MAX_CONNS = int(os.environ.get("EGRESS_MAX_CONNS", "64"))
HEADER_TIMEOUT = float(os.environ.get("EGRESS_HEADER_TIMEOUT", "15"))
PIPE_IO_TIMEOUT = float(os.environ.get("EGRESS_PIPE_IO_TIMEOUT", "60"))
PIPE_IDLE_TIMEOUT = float(os.environ.get("EGRESS_PIPE_IDLE_TIMEOUT", "300"))
_lock = threading.Lock()
_conn_sem = threading.BoundedSemaphore(MAX_CONNS)
_NAT64_WELL_KNOWN = ipaddress.IPv6Network("64:ff9b::/96")
_NAT64_LOCAL = ipaddress.IPv6Network("64:ff9b:1::/48")
_SIOCGIFADDR = 0x8915  # Linux ioctl to fetch an interface's IPv4 address


def _safe(s):
    """Escape any character outside printable ASCII 32..126 so log lines cannot be forged."""
    out = []
    for ch in str(s):
        o = ord(ch)
        if 32 <= o <= 126:
            out.append(ch)
        elif o <= 0xFF:
            out.append("\\x%02x" % o)
        elif o <= 0xFFFF:
            out.append("\\u%04x" % o)
        else:
            out.append("\\U%08x" % o)
    return "".join(out)


def _is_public_addr(ip):
    """True only for globally routable unicast IPv4/IPv6 addresses."""
    return (
        ip.is_global
        and not ip.is_private
        and not ip.is_loopback
        and not ip.is_link_local
        and not ip.is_multicast
        and not ip.is_reserved
        and not ip.is_unspecified
    )


def is_public_ip(ip_str):
    """True only for globally routable unicast addresses (no private, multicast, reserved, or unspecified).

    Unwraps IPv4-embedded IPv6 forms (IPv4-mapped, 6to4, Teredo, NAT64) so
    addresses like ::ffff:127.0.0.1 or 2002:7f00:1:: are rejected.
    """
    try:
        ip = ipaddress.ip_address(str(ip_str).split("%", 1)[0])
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            return _is_public_addr(ip.ipv4_mapped)
        if ip.sixtofour is not None:
            return _is_public_addr(ip.sixtofour)
        if ip.teredo is not None:
            server_ip, client_ip = ip.teredo
            if not (_is_public_addr(server_ip) and _is_public_addr(client_ip)):
                return False
            return _is_public_addr(ip)
        if ip in _NAT64_LOCAL:
            return False
        if ip in _NAT64_WELL_KNOWN:
            embedded = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
            return _is_public_addr(embedded)
    return _is_public_addr(ip)


def _linux_iface_ipv4(iface):
    """Return the IPv4 address string for a Linux interface, or None."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        packed = struct.pack("256s", iface.encode("ascii")[:15])
        res = fcntl.ioctl(s.fileno(), _SIOCGIFADDR, packed)
        return socket.inet_ntoa(res[20:24])
    except OSError:
        return None
    finally:
        s.close()


def detect_internal_listen_ip(route_text=None, iface_ip_fn=None, bind_prefix=None):
    """Find the proxy's IPv4 on the internal (non-default) network interface.

    Reads Linux /proc/net/route to identify the default-route interface and
    returns the IPv4 of the non-default interface (preferring bind_prefix if set).
    Returns None when unavailable or ambiguous.
    """
    if bind_prefix is None:
        bind_prefix = os.environ.get("EGRESS_BIND_PREFIX", "")
    if route_text is None:
        try:
            with open("/proc/net/route", "r", encoding="ascii") as f:
                route_text = f.read()
        except OSError:
            return None
    if iface_ip_fn is None:
        iface_ip_fn = _linux_iface_ipv4

    default_ifaces = set()
    all_ifaces = []
    for line in route_text.splitlines()[1:]:
        parts = line.split()
        if len(parts) < 8:
            continue
        iface, dst, mask = parts[0], parts[1], parts[7]
        if iface == "lo":
            continue
        if iface not in all_ifaces:
            all_ifaces.append(iface)
        if dst == "00000000" and mask == "00000000":
            default_ifaces.add(iface)

    candidates = []
    for iface in all_ifaces:
        if iface in default_ifaces:
            continue
        ip = iface_ip_fn(iface)
        if ip:
            candidates.append(ip)

    if bind_prefix:
        matched = [ip for ip in candidates if ip.startswith(bind_prefix)]
        if len(matched) == 1:
            return matched[0]
        # Also check all interfaces if the internal interface has a default metric quirk
        for iface in all_ifaces:
            ip = iface_ip_fn(iface)
            if ip and ip.startswith(bind_prefix):
                return ip
        return None

    return candidates[0] if len(candidates) == 1 else None


def resolve_listen_host(host, wait_sec=2.0):
    """Resolve 'internal' to the non-default interface IPv4, falling back to 0.0.0.0."""
    if host != "internal":
        return host
    deadline = time.monotonic() + wait_sec
    while True:
        ip = detect_internal_listen_ip()
        if ip:
            return ip
        if time.monotonic() >= deadline:
            log("WARN  could not detect internal interface IP; falling back to 0.0.0.0")
            return "0.0.0.0"
        time.sleep(0.1)


def log(msg, client="-"):
    """One line per decision: time, which box asked (its address), and what happened."""
    line = "%s %s %s" % (time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime()), _safe(client), _safe(msg))
    with _lock:
        print(line, flush=True)
        if LOG_FILE:
            try:
                if os.path.exists(LOG_FILE) and os.path.getsize(LOG_FILE) >= LOG_MAX_BYTES:
                    os.replace(LOG_FILE, LOG_FILE + ".1")
            except OSError:
                pass
            with open(LOG_FILE, "a", encoding="utf-8") as f:
                f.write(line + "\n")


def pipe(a, b):
    sel = selectors.DefaultSelector()
    try:
        # Enforce a bounded I/O timeout so a stalled peer cannot hold a
        # semaphore slot forever inside sendall() when its TCP window closes.
        a.settimeout(PIPE_IO_TIMEOUT)
        b.settimeout(PIPE_IO_TIMEOUT)
        sel.register(a, selectors.EVENT_READ, b)
        sel.register(b, selectors.EVENT_READ, a)
        while True:
            events = sel.select(timeout=PIPE_IDLE_TIMEOUT)
            if not events:
                return
            for key, _ in events:
                data = key.fileobj.recv(65536)
                if not data:
                    return
                key.data.sendall(data)
    finally:
        sel.close()
        for sock in (a, b):
            try:
                sock.close()
            except OSError:
                pass


def _read_header(c, addr):
    """Read HTTP CONNECT headers within a strict total deadline.

    Returns header bytes on success, b"" on clean EOF before any data,
    or None if the request timed out or was malformed (response already sent).
    """
    deadline = time.monotonic() + HEADER_TIMEOUT
    head = b""
    while b"\r\n\r\n" not in head and len(head) < 8192:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            log("DENY  (header read timeout)", addr[0])
            try:
                c.settimeout(2)
                c.sendall(b"HTTP/1.1 408 Request Timeout\r\n\r\n")
            except OSError:
                pass
            return None
        c.settimeout(remaining)
        try:
            chunk = c.recv(4096)
        except socket.timeout:
            log("DENY  (header read timeout)", addr[0])
            try:
                c.settimeout(2)
                c.sendall(b"HTTP/1.1 408 Request Timeout\r\n\r\n")
            except OSError:
                pass
            return None
        if not chunk:
            break
        head += chunk
    if b"\r\n\r\n" not in head:
        if not head:
            return b""
        first = head.split(b"\r\n", 1)[0].decode("latin-1")[:120]
        log("DENY  %s (malformed header)" % (first or "-"), addr[0])
        c.settimeout(2)
        c.sendall(b"HTTP/1.1 400 Bad Request\r\n\r\n")
        return None
    return head


def handle(c, addr):
    try:
        head = _read_header(c, addr)
        if not head:
            return
        c.settimeout(15)
        header_bytes, extra = head.split(b"\r\n\r\n", 1)
        first = header_bytes.split(b"\r\n", 1)[0].decode("latin-1")
        parts = first.split()
        if len(parts) < 2 or parts[0].upper() != "CONNECT":
            log("DENY  %s (not a CONNECT tunnel)" % first[:120], addr[0])
            c.sendall(b"HTTP/1.1 403 Forbidden\r\n\r\n")
            return
        host, _, port = parts[1].rpartition(":")
        host = host.strip("[]").lower()
        if host not in ALLOW or port != "443":
            log("DENY  %s:%s" % (host, port), addr[0])
            c.sendall(b"HTTP/1.1 403 Forbidden\r\n\r\n")
            return
        # Even an allowed name must point at a public internet address. If DNS ever
        # said "accounts.google.com is 192.168.1.1" (or the Mac, or a cloud
        # metadata address), refuse rather than connect into the local network.
        ips = [ai[4][0] for ai in socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)]
        public = [ip for ip in ips if is_public_ip(ip)]
        if not public:
            log("DENY  %s:443 (resolves to non-public address %s)" % (host, ",".join(ips)), addr[0])
            c.sendall(b"HTTP/1.1 403 Forbidden\r\n\r\n")
            return
        up, err = None, None
        for ip in public:  # IPv4 or IPv6, whichever works first
            try:
                up = socket.create_connection((ip, 443), timeout=15)
                break
            except OSError as e:
                err = e
        if up is None:
            raise err
        log("ALLOW %s:443 (%s)" % (host, up.getpeername()[0]), addr[0])
        c.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
        if extra:
            up.settimeout(15)
            up.sendall(extra)
        pipe(c, up)
    except Exception as e:  # noqa: BLE001 - a proxy must not die on one bad client
        log("ERROR %s" % e, addr[0])
    finally:
        try:
            c.close()
        except OSError:
            pass


def _serve_client(c, addr):
    try:
        handle(c, addr)
    finally:
        _conn_sem.release()


def main():
    raw_host = sys.argv[1] if len(sys.argv) > 1 else "0.0.0.0"
    port = int(sys.argv[2]) if len(sys.argv) > 2 else 3128
    host = resolve_listen_host(raw_host)
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind((host, port))
    s.listen(64)
    log("egress proxy on %s:%d, allowing: %s" % (host, port, ", ".join(sorted(ALLOW))))
    while True:
        c, addr = s.accept()
        if not _conn_sem.acquire(blocking=False):
            log("DENY  (too many concurrent connections)", addr[0])
            try:
                c.settimeout(2)
                c.sendall(b"HTTP/1.1 503 Service Unavailable\r\n\r\n")
            except OSError:
                pass
            finally:
                c.close()
            continue
        try:
            threading.Thread(target=_serve_client, args=(c, addr), daemon=True).start()
        except Exception:
            _conn_sem.release()
            c.close()
            raise


if __name__ == "__main__":
    main()
