/*
 * boxinit: the first thing that runs inside a locked-down council box.
 *
 * It starts as root inside the box's own tiny VM (never on the Mac), walls off
 * the network, then permanently becomes the unprivileged "nonroot" user and
 * starts the target CLI (agy, claude, etc.). After that nothing in the box can
 * change the network again.
 *
 * The wall: the box's network card keeps exactly one route, to the egress
 * filter's address. Every other route is deleted (so the Mac, the home network,
 * link-local / cloud-metadata addresses and the internet have no path at all),
 * and IPv6 addresses and routes on every non-loopback interface are removed
 * (so the Mac's IPv6 link-local address can't be reached either).
 * If any step fails, boxinit refuses to start the target ("fail closed").
 *
 * Usage (set up by agy-boxed / claude-boxed; not meant to be run by hand):
 *   BOXINIT_PROXY=<filter IPv4> boxinit /usr/local/bin/agy [args...]
 *
 * Reusable for any box: nothing here is CLI-specific.
 * Optional BOXINIT_UID / BOXINIT_GID pick the unprivileged user to become
 * (default 65532, distroless "nonroot"); 0 is refused. See README "Reusing the wall".
 */
#define _GNU_SOURCE
#include <arpa/inet.h>
#include <ctype.h>
#include <errno.h>
#include <grp.h>
#include <net/if.h>
#include <net/route.h>
#include <netinet/in.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/prctl.h>
#include <sys/socket.h>
#include <unistd.h>

#define DEFAULT_UID 65532
#define DEFAULT_GID 65532
#define IFACE "eth0"

static void die(const char *what);

static unsigned env_id(const char *name, unsigned dflt) {
    const char *v = getenv(name);
    if (!v || !*v) return dflt;
    char *end;
    unsigned long n = strtoul(v, &end, 10);
    if (*end || n == 0 || n > 4294967294UL) { errno = EINVAL; die(name); }
    return (unsigned)n;
}

static void die(const char *what) {
    fprintf(stderr, "boxinit: %s: %s (refusing to start target)\n", what, strerror(errno));
    exit(111);
}

static void set_sin(struct sockaddr *sa, in_addr_t addr) {
    struct sockaddr_in *s = (struct sockaddr_in *)sa;
    memset(s, 0, sizeof(*s));
    s->sin_family = AF_INET;
    s->sin_addr.s_addr = addr;
}

/* The kernel's IPv6 ioctl structs (glibc doesn't export them). */
struct box_in6_ifreq { struct in6_addr addr; uint32_t prefixlen; int ifindex; };
struct box_in6_rtmsg {
    struct in6_addr dst, src, gateway;
    uint32_t type; uint16_t dst_len, src_len; uint32_t metric;
    unsigned long info; uint32_t flags; int ifindex;
};

static int hex16(const char *h, unsigned char out[16]) {
    if (!h || strlen(h) != 32) return -1;
    for (int i = 0; i < 16; i++) {
        unsigned v;
        if (!isxdigit((unsigned char)h[2 * i]) || !isxdigit((unsigned char)h[2 * i + 1])) return -1;
        if (sscanf(h + 2 * i, "%2x", &v) != 1) return -1;
        out[i] = (unsigned char)v;
    }
    return 0;
}

/* Remove every IPv6 address and route on all non-lo interfaces, then check none are left. */
static void wipe_ipv6(void) {
    /* Best-effort: disable IPv6 stack-wide if /proc/sys is writable (non-fatal if read-only). */
    FILE *sysf = fopen("/proc/sys/net/ipv6/conf/all/disable_ipv6", "w");
    if (sysf) {
        (void)fputs("1\n", sysf);
        fclose(sysf);
    }

    int fd = socket(AF_INET6, SOCK_DGRAM, 0);
    if (fd < 0) { if (errno == EAFNOSUPPORT) return; die("ipv6 socket"); }
    char line[512], addr[33], dst[33], src[33], nh[33], ifn[IFNAMSIZ + 1];
    unsigned idx, plen, scope, flags, dlen, slen, metric, ref, use, rflags;
    FILE *f = fopen("/proc/net/if_inet6", "r");
    if (f) {
        while (fgets(line, sizeof line, f)) {
            if (sscanf(line, "%32s %x %x %x %x %15s", addr, &idx, &plen, &scope, &flags, ifn) != 6) continue;
            if (strcmp(ifn, "lo") == 0) continue;
            unsigned ifindex = if_nametoindex(ifn);
            if (!ifindex) die(ifn);
            struct box_in6_ifreq r;
            memset(&r, 0, sizeof r);
            if (hex16(addr, r.addr.s6_addr)) continue;
            r.prefixlen = plen;
            r.ifindex = (int)ifindex;
            if (ioctl(fd, SIOCDIFADDR, &r) != 0) die("remove ipv6 address");
        }
        fclose(f);
    }
    f = fopen("/proc/net/ipv6_route", "r");
    if (f) {
        while (fgets(line, sizeof line, f)) {
            if (sscanf(line, "%32s %x %32s %x %32s %x %x %x %x %15s", dst, &dlen, src, &slen,
                       nh, &metric, &ref, &use, &rflags, ifn) != 10) continue;
            if (strcmp(ifn, "lo") == 0) continue;
            if (strncmp(dst, "ff00", 4) == 0) continue;  /* multicast-only route; see below */
            unsigned ifindex = if_nametoindex(ifn);
            if (!ifindex) continue;
            struct box_in6_rtmsg rt;
            memset(&rt, 0, sizeof rt);
            if (hex16(dst, rt.dst.s6_addr) || hex16(nh, rt.gateway.s6_addr)) continue;
            rt.dst_len = (uint16_t)dlen;
            rt.metric = metric;
            rt.flags = rflags;
            rt.ifindex = (int)ifindex;
            if (ioctl(fd, SIOCDELRT, &rt) != 0)
                fprintf(stderr, "boxinit: couldn't delete ipv6 route %s/%u on %s: %s\n",
                        dst, dlen, ifn, strerror(errno));
        }
        fclose(f);
    }
    close(fd);
    /* Check: no IPv6 address and no IPv6 route left on any non-lo interface. */
    int left = 0;
    if ((f = fopen("/proc/net/if_inet6", "r"))) {
        while (fgets(line, sizeof line, f)) {
            if (sscanf(line, "%32s %x %x %x %x %15s", addr, &idx, &plen, &scope, &flags, ifn) != 6) continue;
            if (strcmp(ifn, "lo") != 0) {
                left++;
                fprintf(stderr, "boxinit: left: %s", line);
            }
        }
        fclose(f);
    }
    /* The kernel's built-in multicast route (ff00::/8) can't be removed this way.
     * It's harmless here: with no IPv6 address the card has nothing to send from,
     * and it gives no path to any normal (unicast) address. */
    if ((f = fopen("/proc/net/ipv6_route", "r"))) {
        while (fgets(line, sizeof line, f)) {
            if (sscanf(line, "%32s %x %32s %x %32s %x %x %x %x %15s", dst, &dlen, src, &slen,
                       nh, &metric, &ref, &use, &rflags, ifn) != 10) continue;
            if (strcmp(ifn, "lo") != 0 && strncmp(dst, "ff00", 4) != 0) {
                left++;
                fprintf(stderr, "boxinit: left: %s", line);
            }
        }
        fclose(f);
    }
    if (left) { errno = EPERM; die("ipv6 still present on non-lo interface"); }
}

/* Delete every IPv4 route the kernel has (they're listed in /proc/net/route). */
static void delete_all_routes(int fd) {
    for (int pass = 0; pass < 8; pass++) {
        FILE *f = fopen("/proc/net/route", "r");
        if (!f) die("read routes");
        char line[512], ifn[IFNAMSIZ + 1];
        unsigned dst, gw, flags, refcnt, use, metric, mask;
        int any = 0;
        if (!fgets(line, sizeof line, f)) { fclose(f); return; }  /* header */
        while (fgets(line, sizeof line, f)) {
            if (sscanf(line, "%16s %x %x %x %u %u %u %x", ifn, &dst, &gw, &flags,
                       &refcnt, &use, &metric, &mask) != 8) continue;
            struct rtentry rt;
            memset(&rt, 0, sizeof rt);
            set_sin(&rt.rt_dst, dst);
            set_sin(&rt.rt_gateway, gw);
            set_sin(&rt.rt_genmask, mask);
            rt.rt_flags = (unsigned short)flags;
            rt.rt_metric = (short)(metric + 1);
            rt.rt_dev = ifn;
            if (ioctl(fd, SIOCDELRT, &rt) == 0) any = 1;
        }
        fclose(f);
        if (!any) return;
    }
}

/* Count the routes left, and check the only one is "proxy/32 on eth0". */
static void check_routes(in_addr_t proxy) {
    FILE *f = fopen("/proc/net/route", "r");
    if (!f) die("read routes");
    char line[512], ifn[IFNAMSIZ + 1];
    unsigned dst, gw, flags, refcnt, use, metric, mask;
    int n = 0, good = 0;
    if (!fgets(line, sizeof line, f)) { fclose(f); errno = EPERM; die("empty route table"); }
    while (fgets(line, sizeof line, f)) {
        if (sscanf(line, "%16s %x %x %x %u %u %u %x", ifn, &dst, &gw, &flags,
                   &refcnt, &use, &metric, &mask) != 8) continue;
        n++;
        if (dst == proxy && mask == 0xffffffffu && gw == 0 && strcmp(ifn, IFACE) == 0) good++;
    }
    fclose(f);
    if (n != 1 || good != 1) { errno = EPERM; die("routes are not exactly 'filter only'"); }
}

int main(int argc, char **argv) {
    if (argc < 2) { fprintf(stderr, "usage: boxinit PROGRAM [ARGS...]\n"); return 2; }
    if (getuid() != 0) { errno = EPERM; die("must start as root inside the box"); }

    const char *p = getenv("BOXINIT_PROXY");
    struct in_addr proxy;
    if (!p || inet_pton(AF_INET, p, &proxy) != 1) { errno = EINVAL; die("BOXINIT_PROXY"); }

    /* 1. No IPv6 on the network card: remove its addresses and routes. */
    wipe_ipv6();

    int fd = socket(AF_INET, SOCK_DGRAM, 0);
    if (fd < 0) die("socket");

    /* 2. Shrink the box's own address to a /32 so it has no "local network". */
    struct ifreq ifr;
    memset(&ifr, 0, sizeof ifr);
    strncpy(ifr.ifr_name, IFACE, IFNAMSIZ - 1);
    set_sin(&ifr.ifr_netmask, htonl(0xffffffffu));
    if (ioctl(fd, SIOCSIFNETMASK, &ifr) != 0) die("set netmask");

    /* 3. Delete every route, then add back only the one to the filter. */
    delete_all_routes(fd);
    struct rtentry rt;
    memset(&rt, 0, sizeof rt);
    set_sin(&rt.rt_dst, proxy.s_addr);
    set_sin(&rt.rt_genmask, htonl(0xffffffffu));
    set_sin(&rt.rt_gateway, 0);
    rt.rt_flags = RTF_UP | RTF_HOST;
    rt.rt_dev = IFACE;
    if (ioctl(fd, SIOCADDRT, &rt) != 0) die("add route to filter");
    close(fd);
    check_routes(proxy.s_addr);

    /* 4. Become nonroot for good: no groups, no capabilities, no way back up. */
    unsigned uid = env_id("BOXINIT_UID", DEFAULT_UID), gid = env_id("BOXINIT_GID", DEFAULT_GID);
    if (setgroups(0, NULL) != 0) die("setgroups");
    if (setresgid(gid, gid, gid) != 0) die("setgid");
    if (setresuid(uid, uid, uid) != 0) die("setuid");
    if (prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) != 0) die("no_new_privs");
    if (setuid(0) == 0) { errno = EPERM; die("could regain root"); }
    unsetenv("BOXINIT_PROXY"); unsetenv("BOXINIT_UID"); unsetenv("BOXINIT_GID");

    execv(argv[1], argv + 1);
    die("start program");
    return 111;
}
