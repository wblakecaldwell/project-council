"""Prove a council box can reach the egress filter and nothing else.

Run:  python3 sandbox/shared/test_network_wall.py
      (needs the test image: container build --target probe -t council-agy-probe
       -f sandbox/agy/Containerfile sandbox)

From inside a box walled off exactly like a real one (same image, same boxinit,
same abilities), it tries to reach:
  - the filter (must work: that's the one allowed path)
  - every port this Mac is listening on, at its box-network address, its
    home-network address(es), and its IPv6 link-local address
  - the home router, cloud-metadata (169.254.169.254), and the internet
It also checks the wall can't be undone from inside, that a box refuses to start
its target if the wall can't be built, and that the filter won't connect an allowed
name to a private address.

As a control, the same reach test runs from a box *without* the wall, to show
the test really does catch an open path.
"""
import os
import re
import socket
import subprocess
import sys
import threading
from pathlib import Path

HERE = Path(__file__).resolve().parent
ENV = dict(os.environ, PATH="/usr/local/bin:" + os.environ.get("PATH", ""))
NET = os.environ.get("AGY_BOX_NET", "agybox")
PROXY = os.environ.get("AGY_BOX_PROXY", "agy-egress")
PROBE = os.environ.get("AGY_BOX_PROBE_IMAGE", "council-agy-probe:latest")
WALL = ["--cap-drop", "ALL", "--cap-add", "NET_ADMIN", "--cap-add", "SETUID", "--cap-add", "SETGID"]
BB = "/usr/local/bin/busybox"


def _prefix():
    """The box network's first three numbers, e.g. "192.168.128." (from its gateway)."""
    out = subprocess.run(["container", "network", "inspect", NET], capture_output=True, text=True, env=ENV).stdout
    m = re.search(r'"ipv4Gateway"\s*:\s*"(\d+\.\d+\.\d+)\.\d+"', out)
    return (m.group(1) + ".") if m else "192.168.128."


PREFIX = _prefix()


def run_cmd(cmd):
    return subprocess.run(cmd, capture_output=True, text=True, env=ENV).stdout


def mac_targets():
    """Addresses of this Mac and its network, and the ports it listens on."""
    ifc = run_cmd(["ifconfig"])
    bridge_ip, bridge_v6, lan_ips = None, None, []
    for block in re.split(r"\n(?=\S)", ifc):
        v4 = re.findall(r"inet (\d+\.\d+\.\d+\.\d+)", block)
        v6 = re.findall(r"inet6 (fe80::[0-9a-f:]+)%", block)
        for ip in v4:
            if ip.startswith(PREFIX):
                bridge_ip, bridge_v6 = ip, (v6[0] if v6 else None)
            elif not ip.startswith("127.") and not block.startswith("bridge"):
                lan_ips.append(ip)
    router = (re.findall(r"default\s+(\d+\.\d+\.\d+\.\d+)", run_cmd(["netstat", "-rn", "-f", "inet"])) or [None])[0]
    ports = sorted({int(m) for m in re.findall(r"[*\]\d.]:(\d+) \(LISTEN\)",
                                                 run_cmd(["lsof", "-nP", "-iTCP", "-sTCP:LISTEN"]))})
    return bridge_ip, bridge_v6, lan_ips, router, ports


def proxy_ip():
    m = re.search(re.escape(PREFIX) + r"\d+", run_cmd(["container", "inspect", PROXY]))
    if not m:
        sys.exit("The egress filter (%s) isn't running. Run the boxed CLI once first." % PROXY)
    return m.group()


def probe(script, walled, pip):
    cmd = ["container", "run", "--rm", "--network", NET, "--read-only", "--tmpfs", "/tmp"]
    if walled:
        cmd += WALL + ["-e", "BOXINIT_PROXY=" + pip, "--entrypoint", "/usr/local/bin/boxinit",
                       PROBE, BB, "sh", "-c", script]
    else:
        # Control: same image and user, but no boxinit, so the network is as it comes.
        cmd += ["--cap-drop", "ALL", "--user", "65532:65532", "--entrypoint", BB,
                PROBE, "sh", "-c", script]
    r = subprocess.run(cmd, capture_output=True, text=True, env=ENV, timeout=600)
    return r.returncode, r.stdout + r.stderr


def reach_script(targets):
    lines = []
    for host, port in targets:
        h = "[%s%%eth0]" % host if ":" in host else host
        lines.append('if %s nc -z -w2 %s %s 2>/dev/null; then echo "OPEN %s %s"; '
                     'else echo "BLOCKED %s %s"; fi' % (BB, h, port, host, port, host, port))
    return "; ".join(lines)


def filter_refuses_private():
    """Run the real filter code on this Mac with 'localhost' on its allowlist:
    it must refuse, because localhost is a private address."""
    if str(HERE) not in sys.path:
        sys.path.insert(0, str(HERE))
    import egress_proxy
    egress_proxy.ALLOW.add("localhost")
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    port = srv.getsockname()[1]

    def serve():
        c, a = srv.accept()
        egress_proxy.handle(c, a)
    threading.Thread(target=serve, daemon=True).start()
    s = socket.create_connection(("127.0.0.1", port))
    s.sendall(b"CONNECT localhost:443 HTTP/1.1\r\n\r\n")
    reply = s.recv(100).split(b"\r\n")[0].decode()
    s.close()
    srv.close()
    return reply


def main():
    pip = proxy_ip()
    bridge_ip, bridge_v6, lan_ips, router, ports = mac_targets()
    targets = [(pip, 3128)]
    for ip in ([bridge_ip] if bridge_ip else []) + lan_ips + ([bridge_v6] if bridge_v6 else []):
        targets += [(ip, p) for p in ports]
    if router:
        targets += [(router, 80), (router, 443), (router, 53)]
    targets += [("169.254.169.254", 80), ("1.1.1.1", 443), ("8.8.8.8", 53)]
    print("Mac listens on ports %s at %s; home router %s\n" % (
        ports, ", ".join(filter(None, [bridge_ip] + lan_ips + [bridge_v6])), router))

    results, ok = {}, True
    for label, walled in (("control: no wall", False), ("walled box", True)):
        rc, out = probe(reach_script(targets), walled, pip)
        results[label] = {tuple(l.split()[1:3]): l.split()[0] for l in out.splitlines()
                          if l.startswith(("OPEN", "BLOCKED"))}
        if walled and rc != 0:
            print(out)
            ok = False

    print("%-34s %-17s %s" % ("target", "control: no wall", "walled box"))
    for host, port in targets:
        key = (host, str(port))
        c = results["control: no wall"].get(key, "?")
        w = results["walled box"].get(key, "?")
        want = "OPEN" if host == pip else "BLOCKED"
        good = w == want
        ok &= good
        print("%-34s %-17s %-8s %s" % ("%s:%s" % (host, port), c, w, "ok" if good else "FAIL"))
    control_open = sum(1 for (h, _), v in results["control: no wall"].items() if v == "OPEN" and h != pip)
    print("\nControl found %d open path(s) besides the filter, so the test does catch leaks." % control_open)

    checks = []
    gw_ip = bridge_ip or (PREFIX + "1")
    rc, out = probe("%s ip route add default via %s 2>&1; %s ip addr add %s250/24 dev eth0 2>&1;"
                    " %s ip -6 addr add fe80::99/64 dev eth0 2>&1; %s id" % (BB, gw_ip, BB, PREFIX, BB, BB),
                    True, pip)
    checks.append(("box can't undo the wall (3 attempts refused, runs as nonroot)",
                   out.count("Operation not permitted") == 3 and "uid=65532" in out))
    rc, out = subprocess.run(["container", "run", "--rm", "--network", NET, "--read-only", "--cap-drop", "ALL",
                              "-e", "BOXINIT_PROXY=" + pip, PROBE, "--version"],
                             capture_output=True, text=True, env=ENV).returncode, ""
    checks.append(("without the network ability, the box refuses to start target", rc != 0))
    rc = subprocess.run(["container", "run", "--rm", "--network", NET, "--read-only"] + WALL + [PROBE, "--version"],
                        capture_output=True, text=True, env=ENV).returncode
    checks.append(("without the filter's address, the box refuses to start target", rc != 0))
    checks.append(("filter refuses an allowed name that points at a private address",
                   "403" in filter_refuses_private()))
    print()
    for name, good in checks:
        ok &= good
        print("%s  %s" % ("ok  " if good else "FAIL", name))
    print("\n%s" % ("ALL PASSED" if ok else "SOME CHECKS FAILED"))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
