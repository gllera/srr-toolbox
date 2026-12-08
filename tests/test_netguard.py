"""Tests for bin/srr_netguard.py, the guard against fetching private
addresses:

  1. the address set, against drr's blockedIP (backend/mod/helper_ssrf.go);
  2. urllib and httpx against real local servers: a loopback server refused
     directly and through a redirect from an allowed origin, the same
     requests let through by the flag, one resolution per connection (no
     DNS-rebinding window), every answer checked, http(s) only, no proxy.

The redirect case needs an origin the guard allows without the network: the
origin listens on 127.0.0.2, and the test (never a script's CLI) swaps
netguard.blocked_ip for one that lets 127.0.0.2 alone through. Names that
must resolve to chosen addresses go through a stand-in socket.getaddrinfo.

Run in the repo's uv project venv (httpx comes from pyproject.toml):
    uv run tests/test_netguard.py
"""
import http.server
import os
import socket
import sys
import threading
import urllib.error

import httpx

HERE = os.path.dirname(os.path.abspath(__file__))
BIN = os.path.normpath(os.path.join(HERE, "..", "bin"))
sys.path.insert(0, BIN)
import srr_netguard as g  # noqa: E402

failures = []


def check(name, got, want):
    ok = got == want
    print(("PASS" if ok else "FAIL"), name)
    if not ok:
        print("   want:", repr(want))
        print("   got :", repr(got))
        failures.append(name)


def check_true(name, cond, detail=""):
    print(("PASS" if cond else "FAIL"), name)
    if not cond:
        print("   ", detail)
        failures.append(name)


# =============================================================== 1. addresses

BLOCKED = [
    # loopback, unspecified, "this network" (0/8 reaches loopback on Linux)
    "127.0.0.1", "127.255.255.254", "::1", "0.0.0.0", "::", "0.1.2.3",
    # RFC 1918
    "10.0.0.1", "10.255.255.255", "172.16.0.1", "172.31.255.255",
    "192.168.0.1", "192.168.255.255",
    # link-local, cloud metadata among it; CGNAT, another cloud's metadata
    "169.254.0.1", "169.254.169.254", "fe80::1", "febf::1",
    "100.64.0.1", "100.100.100.200", "100.127.255.255",
    # IETF protocol assignments, benchmarking, reserved, broadcast
    "192.0.0.1", "198.18.0.1", "198.19.255.255", "240.0.0.1", "255.255.255.255",
    # multicast, unique-local
    "224.0.0.1", "239.255.255.250", "ff02::1", "ff01::1", "ff0e::1",
    "fc00::1", "fd12:3456::1",
    # IPv4-mapped IPv6: judged as the IPv4 inside
    "::ffff:127.0.0.1", "::ffff:10.0.0.1", "::ffff:169.254.169.254",
    "::ffff:192.168.1.1", "::ffff:0.0.0.0", "::ffff:100.100.100.200",
    # transition formats carrying a blocked IPv4: 6to4 (127.0.0.1,
    # 169.254.169.254), Teredo (client 127.0.0.1, XORed), NAT64's well-known
    # prefix (whole) and a local NAT64 prefix (10.0.0.1)
    "2002:7f00:1::1", "2002:a9fe:a9fe::", "2001:0:4136:e378:8000:63bf:80ff:fffe",
    "64:ff9b::808:808", "64:ff9b:1::a00:1",
    # not an IP address at all: fail closed
    "not-an-ip", "",
]
ALLOWED = [
    # documentation ranges are global unicast to drr's set (Go's) as here
    "192.0.2.1", "198.51.100.7", "203.0.113.9", "2001:db8::1",
    # just outside the blocked ranges
    "172.15.255.255", "172.32.0.1", "100.63.255.255", "100.128.0.1",
    "169.253.255.255", "11.0.0.1", "192.0.1.255", "198.20.0.1", "223.255.255.255",
    # the same public address behind the mapped and transition forms
    "::ffff:192.0.2.1", "2002:c000:201::", "2001:0:4136:e378:8000:63bf:3fff:fdfe",
    "64:ff9b:1::c000:201",
]
for a in BLOCKED:
    check("blocked: %r" % a, g.blocked_ip(a), True)
for a in ALLOWED:
    check("allowed: %r" % a, g.blocked_ip(a), False)

# ------------------------------------------------------- refusals and the flag

r = g.Refused("127.0.0.1", "127.0.0.1")
check("Refused: an address alone",
      str(r), "refusing 127.0.0.1: not a public address (--allow-private-fetch allows it)")
r = g.Refused("feeds.example.com", "10.0.0.1")
check("Refused: names the host and the address",
      str(r), "refusing feeds.example.com: it resolves to 10.0.0.1, not a public address "
              "(--allow-private-fetch allows it)")
check_true("Refused: an OSError, so every failed-request handler catches it",
           isinstance(r, OSError))
wrapped = urllib.error.URLError(r)
check("refusal: found behind a URLError", g.refusal(wrapped), r)
check("describe: the refusal's message, not the URLError's", g.describe(wrapped), str(r))
try:
    try:
        raise r
    except OSError as e:
        raise httpx.ConnectError(str(e)) from e
except httpx.ConnectError as e:
    check("refusal: found behind an httpx error's cause", g.refusal(e), r)
check("refusal: none behind another failure",
      g.refusal(urllib.error.URLError(ConnectionRefusedError(111, "refused"))), None)

check("take_flag: off by default", g.ALLOW_PRIVATE, False)
check("take_flag: removes the flag", g.take_flag(["--a", "--allow-private-fetch", "x"]), ["--a", "x"])
check("take_flag: and sets it", g.ALLOW_PRIVATE, True)
g.ALLOW_PRIVATE = False
check("take_flag: argv without it is untouched", g.take_flag(["x"]), ["x"])
check("take_flag: and leaves the guard on", g.ALLOW_PRIVATE, False)


# ============================================================ 2. local servers

class Server:
    """A ThreadingHTTPServer on (host, port) answering ROUTES[path] =
    (status, headers, body), recording each request's path."""

    def __init__(self, host, port, routes):
        hits = self.hits = []

        class H(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                hits.append(self.path)
                status, headers, body = routes.get(self.path.split("?")[0], (404, {}, b""))
                self.send_response(status)
                for k, v in headers.items():
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a):
                pass

        self.srv = http.server.ThreadingHTTPServer((host, port), H)
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()


# The allowed origin on 127.0.0.2 and the loopback target on 127.0.0.1 share
# one port, so a connection that resolved a name a second time would land on
# the target: the rebinding check below sees it.
ORIGIN_ROUTES, TARGET_ROUTES = {}, {}
for _ in range(20):
    origin = Server("127.0.0.2", 0, ORIGIN_ROUTES)
    try:
        target = Server("127.0.0.1", origin.port, TARGET_ROUTES)
        break
    except OSError:
        origin.srv.server_close()
else:
    raise SystemExit("could not bind 127.0.0.1 and 127.0.0.2 on one port")
P = origin.port
TARGET = "http://127.0.0.1:%d" % P
ORIGIN = "http://127.0.0.2:%d" % P

TARGET_ROUTES["/secret"] = (200, {}, b"secret")
TARGET_ROUTES["/ok"] = (200, {}, b"loopback twin")    # what a second resolution would read
ORIGIN_ROUTES["/ok"] = (200, {}, b"public")
ORIGIN_ROUTES["/hop"] = (302, {"Location": TARGET + "/secret"}, b"")
ORIGIN_ROUTES["/ftp"] = (302, {"Location": "ftp://127.0.0.1:%d/secret" % P}, b"")

REAL_BLOCKED = g.blocked_ip


def public_origin(on):
    """The test seam: 127.0.0.2 counts as public while on."""
    g.blocked_ip = (lambda ip: str(ip) != "127.0.0.2" and REAL_BLOCKED(ip)) if on else REAL_BLOCKED


REAL_GAI = socket.getaddrinfo
DNS = {}        # host -> callable returning the addresses of one lookup
LOOKUPS = []


def fake_getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
    if host not in DNS:
        return REAL_GAI(host, port, family, type, proto, flags)
    LOOKUPS.append(host)
    return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (ip, int(port or 0)))
            for ip in DNS[host]()]


socket.getaddrinfo = fake_getaddrinfo


def answers(*seq):
    """Successive lookups get successive answers; the last one repeats."""
    seq = list(seq)
    return lambda: seq.pop(0) if len(seq) > 1 else seq[0]


def urllib_get(url):
    with g.urlopen(url, timeout=5) as r:
        return r.read()


def urllib_refusal(url):
    try:
        urllib_get(url)
    except urllib.error.URLError as e:
        return g.refusal(e)
    return None


# ---------------------------------------------------------------- urllib

n = len(target.hits)
r = urllib_refusal(TARGET + "/secret")
check_true("urllib: a loopback server is refused", isinstance(r, g.Refused), r)
check("urllib: the refusal names the address", (r.host, r.address), ("127.0.0.1", "127.0.0.1"))
r = urllib_refusal("http://localhost:%d/secret" % P)
check_true("urllib: a name that resolves to loopback is refused, naming both",
           r is not None and r.host == "localhost" and r.address in ("127.0.0.1", "::1"), r)
check("urllib: nothing reached the loopback server", len(target.hits), n)
check_true("urllib: the allowed origin is refused without the seam",
           isinstance(urllib_refusal(ORIGIN + "/ok"), g.Refused))

public_origin(True)
check("urllib: the allowed origin answers", urllib_get(ORIGIN + "/ok"), b"public")
r = urllib_refusal(ORIGIN + "/hop")
check_true("urllib: a redirect from it to loopback is refused", isinstance(r, g.Refused), r)
check("urllib: the redirect was asked, its target never", (origin.hits[-1], len(target.hits)), ("/hop", n))
try:
    urllib_get(ORIGIN + "/ftp")
    check_true("urllib: a redirect to ftp: is not followed", False)
except urllib.error.URLError as e:
    check_true("urllib: a redirect to ftp: is not followed", "unknown url type" in str(e), e)
check("urllib: nor did it reach the loopback server", len(target.hits), n)
try:
    urllib_get("file:///etc/hostname")
    check_true("urllib: file: is not opened", False)
except urllib.error.URLError as e:
    check_true("urllib: file: is not opened", "unknown url type" in str(e), e)

# One lookup per connection, the connection to what it answered: a name that
# answers the allowed origin first and loopback after reaches the origin.
DNS["rebind.example"] = answers(["127.0.0.2"], ["127.0.0.1"])
del LOOKUPS[:]
check("urllib: a rebinding name connects to the address it was checked at",
      urllib_get("http://rebind.example:%d/ok" % P), b"public")
check("urllib: resolved once", LOOKUPS, ["rebind.example"])
check("urllib: the loopback twin never asked", len(target.hits), n)
DNS["mixed.example"] = answers(["127.0.0.2", "127.0.0.1"])
r = urllib_refusal("http://mixed.example:%d/ok" % P)
check_true("urllib: one private answer among public ones refuses the name",
           r is not None and r.address == "127.0.0.1", r)

# The environment's proxy is not used: through one, the guard would see the
# proxy's address, never the destination's.
saved_env = {k: os.environ.pop(k) for k in list(os.environ) if k.lower() in ("http_proxy", "no_proxy")}
os.environ["http_proxy"] = ORIGIN
o = len(origin.hits)
check_true("urllib: http_proxy is not used", isinstance(urllib_refusal(TARGET + "/secret"), g.Refused))
check("urllib: nothing asked of the proxy", len(origin.hits), o)
del os.environ["http_proxy"]

g.ALLOW_PRIVATE = True
check("urllib --allow-private-fetch: the loopback server answers",
      urllib_get(TARGET + "/secret"), b"secret")
check("urllib --allow-private-fetch: and through the redirect",
      urllib_get(ORIGIN + "/hop"), b"secret")
g.ALLOW_PRIVATE = False

# ---------------------------------------------------------------- httpx


def client():
    return httpx.Client(transport=g.transport(), follow_redirects=True, timeout=5)


def httpx_refusal(url):
    with client() as c:
        try:
            c.get(url)
        except httpx.HTTPError as e:
            return g.refusal(e)
    return None


check("httpx: the guarded backend is in the pool (httpx's private attribute, pinned)",
      type(g.transport()._pool._network_backend).__name__, "_Backend")
n = len(target.hits)
public_origin(False)
r = httpx_refusal(TARGET + "/secret")
check_true("httpx: a loopback server is refused", isinstance(r, g.Refused), r)
with client() as c:
    try:
        c.get(TARGET + "/secret")
    except httpx.ConnectError as e:
        check("httpx: an httpx.ConnectError naming host and address", str(e), str(r))
public_origin(True)
with client() as c:
    check("httpx: the allowed origin answers", c.get(ORIGIN + "/ok").content, b"public")
r = httpx_refusal(ORIGIN + "/hop")
check_true("httpx: a redirect from it to loopback is refused", isinstance(r, g.Refused), r)
check("httpx: nothing reached the loopback server", len(target.hits), n)
del LOOKUPS[:]
DNS["rebind.example"] = answers(["127.0.0.2"], ["127.0.0.1"])
with client() as c:
    check("httpx: a rebinding name connects to the address it was checked at",
          c.get("http://rebind.example:%d/ok" % P).content, b"public")
check("httpx: resolved once", LOOKUPS, ["rebind.example"])
check("httpx: the loopback twin never asked", len(target.hits), n)
os.environ["http_proxy"] = ORIGIN
o = len(origin.hits)
check_true("httpx: http_proxy is not used", isinstance(httpx_refusal(TARGET + "/secret"), g.Refused))
check("httpx: nothing asked of the proxy", len(origin.hits), o)
del os.environ["http_proxy"]
os.environ.update(saved_env)

g.ALLOW_PRIVATE = True
with client() as c:
    check("httpx --allow-private-fetch: the loopback server answers",
          c.get(TARGET + "/secret").content, b"secret")
    check("httpx --allow-private-fetch: and through the redirect",
          c.get(ORIGIN + "/hop").content, b"secret")
g.ALLOW_PRIVATE = False

real_transport = httpx.HTTPTransport
httpx.HTTPTransport = lambda **kw: object()
try:
    g.transport()
    check_true("httpx: no pool backend to guard -> no transport (fail closed)", False)
except RuntimeError:
    check_true("httpx: no pool backend to guard -> no transport (fail closed)", True)
httpx.HTTPTransport = real_transport
socket.getaddrinfo = REAL_GAI

print()
if failures:
    raise SystemExit("FAILED: %d test(s): %s" % (len(failures), ", ".join(failures)))
print("ALL PASSED")
