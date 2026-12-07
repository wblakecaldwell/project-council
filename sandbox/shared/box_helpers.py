"""Host-side helpers shared by sandbox/agy/agy-boxed and sandbox/claude/claude-boxed.

Python >= 3.9 standard library only. Provides:
  - RFC3339 token expiry parsing (UTC, non-UTC offsets, arbitrary fractional seconds)
  - Symlink-safe, bounded-size reads/writes/copies for untrusted container folders
  - Serialized network and egress-proxy startup with fcntl.flock and readiness wait
"""
import argparse
import datetime
import errno
import fcntl
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import time

TOKEN_MAX_BYTES = 1 * 1024 * 1024      # 1 MiB cap for OAuth token JSON
LOG_MAX_BYTES = 50 * 1024 * 1024       # 50 MiB cap for untrusted cli.log copies
_FRAC_RE = re.compile(r"\.(\d+)(?=[Zz]|[+-]\d{2}:\d{2}|$)")


class UnsafeFileError(RuntimeError):
    """Raised when an untrusted path is a symlink, non-regular file, escapes base_dir, or exceeds size caps."""


def parse_rfc3339(raw):
    """Parse an RFC3339 timestamp (including non-UTC offsets and 1..9 fractional digits) into UTC."""
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("empty timestamp")
    s = raw.strip()
    if s.endswith(("Z", "z")):
        s = s[:-1] + "+00:00"
    # Python 3.9 fromisoformat accepts only 0, 3, or 6 fractional digits; normalize any length to 6.
    s = _FRAC_RE.sub(lambda m: "." + m.group(1)[:6].ljust(6, "0"), s, count=1)
    dt = datetime.datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return dt.astimezone(datetime.timezone.utc)


def minutes_left_from_expiry(expiry_str, now=None):
    """Return whole minutes remaining until an RFC3339 expiry timestamp."""
    exp = parse_rfc3339(expiry_str)
    if now is None:
        now = datetime.datetime.now(datetime.timezone.utc)
    elif now.tzinfo is None:
        now = now.replace(tzinfo=datetime.timezone.utc)
    return int((exp - now).total_seconds() // 60)


def _split_safe_relpath(rel_path):
    """Validate and split a relative path into clean components (no '..', '.', or absolute paths)."""
    if not rel_path or os.path.isabs(rel_path):
        raise UnsafeFileError("path must be relative: %r" % (rel_path,))
    norm = rel_path.replace("\\", "/")
    parts = [p for p in norm.split("/") if p != ""]
    if not parts or any(p in (".", "..") for p in parts):
        raise UnsafeFileError("invalid relative path: %r" % (rel_path,))
    return parts


def _assert_inside_base(base_dir, target_path):
    """Verify target_path resolves strictly inside base_dir."""
    real_base = os.path.realpath(base_dir)
    real_target = os.path.realpath(target_path)
    try:
        common = os.path.commonpath([real_base, real_target])
    except ValueError as e:
        raise UnsafeFileError("path escapes base directory: %r" % (target_path,)) from e
    if common != real_base or real_target == real_base:
        raise UnsafeFileError("path escapes base directory: %r" % (target_path,))


def _open_dir_chain(base_dir, dir_parts):
    """Open base_dir and traverse dir_parts without following symlinks. Caller must close returned fd."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    if hasattr(os, "O_CLOEXEC"):
        flags |= os.O_CLOEXEC
    # base_dir itself may sit under /var -> /private/var on macOS, so resolve base_dir once,
    # then disallow any symlinks for every component *inside* base_dir.
    real_base = os.path.realpath(base_dir)
    cur_fd = os.open(real_base, flags)
    try:
        for part in dir_parts:
            try:
                next_fd = os.open(part, flags, dir_fd=cur_fd)
            except OSError as e:
                if e.errno in (errno.ELOOP, errno.ENOTDIR):
                    raise UnsafeFileError("refusing symlink or non-directory component %r" % (part,)) from e
                raise
            os.close(cur_fd)
            cur_fd = next_fd
        return cur_fd
    except Exception:
        os.close(cur_fd)
        raise


def safe_read_bytes(base_dir, rel_path, max_bytes):
    """Safely read a regular file inside base_dir without following symlinks, capped at max_bytes."""
    parts = _split_safe_relpath(rel_path)
    full_path = os.path.join(base_dir, *parts)
    # Check lexical/resolved containment first, then enforce with O_NOFOLLOW dir_fd traversal.
    if os.path.islink(full_path):
        raise UnsafeFileError("refusing symlink: %r" % (rel_path,))
    dir_fd = _open_dir_chain(base_dir, parts[:-1])
    fd = -1
    try:
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        if hasattr(os, "O_CLOEXEC"):
            flags |= os.O_CLOEXEC
        try:
            fd = os.open(parts[-1], flags, dir_fd=dir_fd)
        except OSError as e:
            if e.errno == errno.ELOOP:
                raise UnsafeFileError("refusing symlink: %r" % (rel_path,)) from e
            raise
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise UnsafeFileError("refusing non-regular file: %r" % (rel_path,))
        if st.st_size > max_bytes:
            raise UnsafeFileError("file exceeds %d byte limit: %r (%d bytes)" % (max_bytes, rel_path, st.st_size))
        _assert_inside_base(base_dir, full_path)
        chunks = []
        total = 0
        while True:
            chunk = os.read(fd, min(65536, max_bytes - total + 1))
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise UnsafeFileError("file exceeds %d byte limit while reading: %r" % (max_bytes, rel_path))
            chunks.append(chunk)
        return b"".join(chunks)
    finally:
        if fd >= 0:
            os.close(fd)
        os.close(dir_fd)


def safe_write_bytes(base_dir, rel_path, data, mode=0o600):
    """Safely write bytes to a regular file inside base_dir without following symlinks."""
    parts = _split_safe_relpath(rel_path)
    full_path = os.path.join(base_dir, *parts)
    if os.path.islink(full_path):
        raise UnsafeFileError("refusing to write through symlink: %r" % (rel_path,))
    dir_fd = _open_dir_chain(base_dir, parts[:-1])
    fd = -1
    try:
        # Open without O_TRUNC and with O_NONBLOCK first so a planted FIFO cannot block
        # and a non-regular file is never truncated before fstat verifies S_ISREG.
        flags = os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK
        if hasattr(os, "O_CLOEXEC"):
            flags |= os.O_CLOEXEC
        try:
            fd = os.open(parts[-1], flags, mode, dir_fd=dir_fd)
        except OSError as e:
            if e.errno == errno.ELOOP:
                raise UnsafeFileError("refusing to write through symlink: %r" % (rel_path,)) from e
            if e.errno == errno.ENXIO:
                raise UnsafeFileError("refusing non-regular target (FIFO): %r" % (rel_path,)) from e
            raise
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise UnsafeFileError("refusing to write to non-regular file: %r" % (rel_path,))
        _assert_inside_base(base_dir, full_path)
        os.ftruncate(fd, 0)
        view = memoryview(data)
        written = 0
        while written < len(view):
            n = os.write(fd, view[written:])
            if n <= 0:
                raise OSError("short write")
            written += n
        os.fchmod(fd, mode)
    finally:
        if fd >= 0:
            os.close(fd)
        os.close(dir_fd)


def safe_read_host_file(path, max_bytes=TOKEN_MAX_BYTES):
    """Read a host-owned file (e.g. MASTER token) without following symlinks, capped at max_bytes."""
    parent = os.path.dirname(os.path.abspath(path))
    name = os.path.basename(os.path.abspath(path))
    return safe_read_bytes(parent, name, max_bytes)


def atomic_write_file(dst_path, data, mode=0o600):
    """Atomically write data to dst_path with explicit permissions."""
    dst_abs = os.path.abspath(dst_path)
    dst_dir = os.path.dirname(dst_abs)
    os.makedirs(dst_dir, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".tmp-", dir=dst_dir)
    try:
        os.fchmod(fd, mode)
        view = memoryview(data)
        written = 0
        while written < len(view):
            n = os.write(fd, view[written:])
            if n <= 0:
                raise OSError("short write")
            written += n
        os.close(fd)
        fd = -1
        os.replace(tmp_path, dst_abs)
    except Exception:
        if fd >= 0:
            os.close(fd)
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def safe_copy_out(base_dir, rel_path, dst_path, max_bytes, mode=0o600, require_json_token=False):
    """Copy a regular file out of an untrusted box directory without dereferencing symlinks."""
    data = safe_read_bytes(base_dir, rel_path, max_bytes)
    if require_json_token:
        try:
            parsed = json.loads(data.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as e:
            raise UnsafeFileError("token file is not valid UTF-8 JSON") from e
        if not isinstance(parsed, dict) or not isinstance(parsed.get("token"), dict):
            raise UnsafeFileError("token file is missing expected 'token' object")
    atomic_write_file(dst_path, data, mode=mode)


def _container_ls_names(run_fn):
    r = run_fn(["container", "ls"])
    if r.returncode != 0:
        return set()
    names = set()
    for line in r.stdout.splitlines():
        parts = line.split()
        if parts:
            names.add(parts[0])
    return names


def _network_gateway(net, run_fn):
    r = run_fn(["container", "network", "inspect", net])
    if r.returncode != 0:
        return ""
    m = re.search(r'"ipv4Gateway"\s*:\s*"([0-9.]+)"', r.stdout)
    return m.group(1) if m else ""


def _proxy_ip(proxy, gw, run_fn):
    if not gw:
        return ""
    prefix = gw.rsplit(".", 1)[0]
    r = run_fn(["container", "inspect", proxy])
    if r.returncode != 0:
        return ""
    pat = re.compile(re.escape(prefix) + r"\.[0-9]+")
    for ip in pat.findall(r.stdout):
        if ip != gw:
            return ip
    return ""


def _proxy_is_ready(proxy, run_fn):
    r = run_fn(["container", "logs", proxy])
    if r.returncode != 0:
        return False
    combined = (r.stdout or "") + "\n" + (r.stderr or "")
    return "egress proxy on " in combined


def ensure_proxy(
    state_dir,
    net,
    proxy,
    proxy_script,
    allow=None,
    wait_timeout=20.0,
    poll_interval=0.25,
    run_fn=None,
):
    """Serialize container network and egress proxy cold-start with fcntl.flock.

    Returns the proxy's IPv4 address on `net` once the proxy is running and listening.
    """
    if run_fn is None:
        def run_fn(cmd):
            return subprocess.run(cmd, capture_output=True, text=True)

    lock_path = os.path.join(state_dir, "proxy.lock")
    lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)

        if run_fn(["container", "system", "status"]).returncode != 0:
            r = run_fn(["container", "system", "start"])
            if r.returncode != 0:
                raise RuntimeError("container system start failed: %s" % (r.stderr.strip() or r.stdout.strip()))

        if run_fn(["container", "network", "inspect", net]).returncode != 0:
            r = run_fn(["container", "network", "create", "--internal", net])
            if r.returncode != 0 and run_fn(["container", "network", "inspect", net]).returncode != 0:
                raise RuntimeError("container network create %s failed: %s" % (net, r.stderr.strip() or r.stdout.strip()))

        gw = _network_gateway(net, run_fn)
        prefix = (gw.rsplit(".", 1)[0] + ".") if gw else ""

        started_now = False
        if proxy not in _container_ls_names(run_fn):
            cmd = [
                "container", "run", "-d", "--rm", "--name", proxy,
                "--network", "default", "--network", net,
                "--read-only", "--cap-drop", "ALL", "--user", "65534:65534",
                "-m", "256M", "-c", "1",
                "-v", "%s:/proxy.py:ro" % os.path.abspath(proxy_script),
                "-v", "%s:/logs" % os.path.join(state_dir, "logs"),
                "-e", "EGRESS_LOG=/logs/egress.log",
            ]
            if prefix:
                cmd += ["-e", "EGRESS_BIND_PREFIX=%s" % prefix]
            if allow:
                cmd += ["-e", "EGRESS_ALLOW=%s" % allow]
            cmd += ["python:3.12-alpine", "python3", "-u", "/proxy.py", "internal", "3128"]
            r = run_fn(cmd)
            if r.returncode != 0 and proxy not in _container_ls_names(run_fn):
                raise RuntimeError("failed to start egress proxy %s: %s" % (proxy, r.stderr.strip() or r.stdout.strip()))
            started_now = True

        deadline = time.monotonic() + wait_timeout
        pip = ""
        while True:
            if not gw:
                gw = _network_gateway(net, run_fn)
            names = _container_ls_names(run_fn)
            if proxy not in names:
                raise RuntimeError("egress proxy %s exited before becoming ready" % proxy)
            pip = _proxy_ip(proxy, gw, run_fn)
            if pip and (not started_now or _proxy_is_ready(proxy, run_fn)):
                return pip
            if time.monotonic() >= deadline:
                raise RuntimeError(
                    "timed out waiting for egress proxy %s on network %s (gateway '%s', ip '%s')"
                    % (proxy, net, gw or "none", pip or "none")
                )
            time.sleep(poll_interval)
    finally:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
        finally:
            os.close(lock_fd)


def _cmd_tok_minutes_left(args):
    if args.base:
        raw = safe_read_bytes(args.base, args.path, TOKEN_MAX_BYTES)
    else:
        raw = safe_read_host_file(args.path, TOKEN_MAX_BYTES)
    data = json.loads(raw.decode("utf-8"))
    print(minutes_left_from_expiry(data["token"]["expiry"]))
    return 0


def _cmd_tok_mark_expired(args):
    raw = safe_read_host_file(args.master, TOKEN_MAX_BYTES)
    data = json.loads(raw.decode("utf-8"))
    data["token"]["expiry"] = "2000-01-01T00:00:00Z"
    payload = json.dumps(data).encode("utf-8")
    safe_write_bytes(args.dst_base, args.dst_rel, payload, mode=int(args.mode, 8))
    return 0


def _cmd_tok_strip(args):
    raw = safe_read_host_file(args.master, TOKEN_MAX_BYTES)
    data = json.loads(raw.decode("utf-8"))
    data["token"].pop("refresh_token", None)
    payload = json.dumps(data).encode("utf-8")
    safe_write_bytes(args.dst_base, args.dst_rel, payload, mode=int(args.mode, 8))
    return 0


def _cmd_safe_copy_out(args):
    try:
        safe_copy_out(
            args.base,
            args.rel,
            args.dst,
            max_bytes=args.max_bytes,
            mode=int(args.mode, 8),
            require_json_token=args.json_token,
        )
    except FileNotFoundError:
        if args.missing_ok:
            return 0
        return 2
    return 0


def _cmd_ensure_proxy(args):
    pip = ensure_proxy(
        state_dir=args.state,
        net=args.net,
        proxy=args.proxy,
        proxy_script=args.proxy_script,
        allow=args.allow or None,
        wait_timeout=args.wait_timeout,
    )
    print(pip)
    return 0


def main(argv=None):
    p = argparse.ArgumentParser(prog="box_helpers.py")
    sub = p.add_subparsers(dest="cmd", required=True)

    sp = sub.add_parser("tok-minutes-left")
    sp.add_argument("--base", default="")
    sp.add_argument("path")
    sp.set_defaults(fn=_cmd_tok_minutes_left)

    sp = sub.add_parser("tok-mark-expired")
    sp.add_argument("--mode", default="606")
    sp.add_argument("master")
    sp.add_argument("dst_base")
    sp.add_argument("dst_rel")
    sp.set_defaults(fn=_cmd_tok_mark_expired)

    sp = sub.add_parser("tok-strip")
    sp.add_argument("--mode", default="606")
    sp.add_argument("master")
    sp.add_argument("dst_base")
    sp.add_argument("dst_rel")
    sp.set_defaults(fn=_cmd_tok_strip)

    sp = sub.add_parser("safe-copy-out")
    sp.add_argument("--base", required=True)
    sp.add_argument("--max-bytes", type=int, required=True)
    sp.add_argument("--mode", default="600")
    sp.add_argument("--json-token", action="store_true")
    sp.add_argument("--missing-ok", action="store_true")
    sp.add_argument("rel")
    sp.add_argument("dst")
    sp.set_defaults(fn=_cmd_safe_copy_out)

    sp = sub.add_parser("ensure-proxy")
    sp.add_argument("--state", required=True)
    sp.add_argument("--net", required=True)
    sp.add_argument("--proxy", required=True)
    sp.add_argument("--proxy-script", required=True)
    sp.add_argument("--allow", default="")
    sp.add_argument("--wait-timeout", type=float, default=20.0)
    sp.set_defaults(fn=_cmd_ensure_proxy)

    args = p.parse_args(argv)
    try:
        return args.fn(args)
    except UnsafeFileError as e:
        print("box_helpers: refused unsafe file: %s" % e, file=sys.stderr)
        return 3
    except Exception as e:
        print("box_helpers: %s" % e, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
