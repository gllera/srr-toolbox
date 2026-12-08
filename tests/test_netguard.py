"""Tests for bin/srr_netguard.py, the guard against fetching private
addresses, and for every script that fetches refusing one by default and
fetching it with --allow-private-fetch.

  1. the address set, against drr's blockedIP (backend/mod/helper_ssrf.go);
  2. urllib and httpx against real local servers: a loopback server refused
     directly and through a redirect from an allowed origin, the same
     requests let through by the flag, one resolution per connection (no
     DNS-rebinding window), every answer checked and only the allowed ones
     connected to, a redirect to anything but http(s) refused, no proxy; the
     self-checks that stop a script when a stack no longer goes through the
     guard;
  3. each script's entry point refusing a loopback (or loopback-resolving)
     feed URL, as drr runs it (stdin JSON, the stored command through
     /bin/sh -c) and by hand; and what a refused page or media file leaves.

The redirect case needs an origin the guard allows without the network: the
origin listens on 127.0.0.2, and the test (never a script's CLI) swaps
netguard.blocked_ip for one that lets 127.0.0.2 alone through. Binding
127.0.0.2 needs all of 127/8 on loopback, as Linux has it; elsewhere (macOS)
add the alias first (`sudo ifconfig lo0 alias 127.0.0.2`). Hosts that must
resolve to loopback (dev.to, t.me, ...) go through a stand-in
socket.getaddrinfo in-process.

Run in the repo's uv project venv (httpx comes from pyproject.toml):
    uv run tests/test_netguard.py
"""
import contextlib
import http.client
import http.server
import importlib.machinery
import importlib.util
import io
import json
import os
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import urllib.error
from datetime import datetime, timezone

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


def load(script):
    name = script.replace("-", "_")
    loader = importlib.machinery.SourceFileLoader(name, os.path.join(BIN, script))
    mod = importlib.util.module_from_spec(importlib.util.spec_from_loader(name, loader))
    loader.exec_module(mod)
    return mod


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
    # not an IP address at all: fail closed; an IPv6 zone, which drr's
    # net.ParseIP rejects as not an IP address, even on a public address
    "not-an-ip", "", "2001:db8::1%eth0", "2001:db8::1%1", "fe80::1%lo",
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
r = g.RefusedRedirect("www.example.com", "ftp://www.example.com/" + "x" * 200)
check("RefusedRedirect: names both, the URL cut, and offers no flag (none allows it)",
      str(r), "refusing the redirect from www.example.com to 'ftp://www.example.com/%s': "
               "not an http(s) URL" % ("x" * 78))
check_true("RefusedRedirect: a Refused, so refusal() finds it", g.refusal(urllib.error.URLError(r)) is r)

# A zone comes back from getaddrinfo as the socket address's scope id, not in
# the address string: the zoned public address is refused (no network: a
# numeric host is no DNS query).
try:
    g.checked_addresses("2001:db8::1%1", 80)
    check_true("zone: a zoned public address is refused", False)
except g.Refused as e:
    check("zone: a zoned public address is refused", e.address, "2001:db8::1%1")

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
    raise SystemExit("could not bind 127.0.0.1 and 127.0.0.2 on one port (127.0.0.2 must "
                     "be on loopback: see the docstring)")
P = origin.port
TARGET = "http://127.0.0.1:%d" % P
ORIGIN = "http://127.0.0.2:%d" % P

TARGET_ROUTES["/secret"] = (200, {}, b"secret")
TARGET_ROUTES["/ok"] = (200, {}, b"loopback twin")    # what a second resolution would read
ORIGIN_ROUTES["/ok"] = (200, {}, b"public")
ORIGIN_ROUTES["/hop"] = (302, {"Location": TARGET + "/secret"}, b"")
ORIGIN_ROUTES["/ftp"] = (302, {"Location": "ftp://127.0.0.1:%d/secret" % P}, b"")
ORIGIN_ROUTES["/file"] = (301, {"Location": "file:///etc/hostname"}, b"")
ORIGIN_ROUTES["/data"] = (307, {"Location": "data:,secret"}, b"")

REAL_BLOCKED = g.blocked_ip


def public_origin(on):
    """The test seam: 127.0.0.2 counts as public while on."""
    g.blocked_ip = (lambda ip: str(ip) != "127.0.0.2" and REAL_BLOCKED(ip)) if on else REAL_BLOCKED


REAL_GAI = socket.getaddrinfo
DNS = {}        # host -> callable returning the addresses of one lookup
LOOKUPS = []


def fake_getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
    """DNS[host]'s answer: addresses, or (address, port) to send the
    connection to another port."""
    if host not in DNS:
        return REAL_GAI(host, port, family, type, proto, flags)
    LOOKUPS.append(host)
    return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "",
             a if isinstance(a, tuple) else (a, int(port or 0)))
            for a in DNS[host]()]


socket.getaddrinfo = fake_getaddrinfo


def answers(*seq):
    """Successive lookups get successive answers; the last one repeats."""
    seq = list(seq)
    return lambda: seq.pop(0) if len(seq) > 1 else seq[0]


def urllib_get(url):
    with g.urlopen(url, timeout=5) as r:
        return r.read()


def urllib_try(url):
    """The body, or the failure's one-line message."""
    try:
        return urllib_get(url)
    except urllib.error.URLError as e:
        return g.describe(e)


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
# A redirect to anything but http(s) is a refusal, so a script takes it as
# one (a media file stays hotlinked) instead of as a network failure.
for path, scheme in (("/ftp", "ftp:"), ("/file", "file:"), ("/data", "data:")):
    r = urllib_refusal(ORIGIN + path)
    check_true("urllib: a redirect to %s is a RefusedRedirect" % scheme,
               isinstance(r, g.RefusedRedirect) and r.host == "127.0.0.2"
               and r.address.startswith(scheme), r)
check("urllib: nor did one reach the loopback server", len(target.hits), n)
try:
    urllib_get("file:///etc/hostname")
    check_true("urllib: file: is not opened", False)
except urllib.error.URLError as e:
    check_true("urllib: file: is not opened", "unknown url type" in str(e), e)

# One lookup per connection, the connection to what it answered: a name that
# answers the allowed origin first and loopback after reaches the origin.
# The name is localhost, so a connection that resolved it again by any road
# (the stand-in, or the system's resolver behind a connect by name) would
# land on the loopback twin on the same port.
DNS["localhost"] = answers(["127.0.0.2"], ["127.0.0.1"])
del LOOKUPS[:]
check("urllib: a rebinding name connects to the address it was checked at",
      urllib_get("http://localhost:%d/ok" % P), b"public")
check("urllib: resolved once", LOOKUPS, ["localhost"])
check("urllib: the loopback twin never asked", len(target.hits), n)
del DNS["localhost"]

# Like drr's dialer: a blocked answer is dropped, an allowed one is used, and
# only a name with no allowed answer is refused, naming its first blocked one.
DNS["mixed.example"] = answers(["127.0.0.1", "127.0.0.2"])
check("urllib: a name with a private and a public answer reaches the public one",
      urllib_try("http://mixed.example:%d/ok" % P), b"public")
check("urllib: never the private one", len(target.hits), n)
DNS["private.example"] = answers(["10.0.0.1", "127.0.0.1"])
r = urllib_refusal("http://private.example:%d/ok" % P)
check_true("urllib: a name with private answers only is refused, naming the first",
           r is not None and (r.host, r.address) == ("private.example", "10.0.0.1"), r)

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
check_true("urllib --allow-private-fetch: a redirect to ftp: is still refused",
           isinstance(urllib_refusal(ORIGIN + "/ftp"), g.RefusedRedirect))
g.ALLOW_PRIVATE = False

# The self-check: an http.client that kept _create_connection but stopped
# calling it (here, a connect() of its own) stops the script before any
# request, whatever the flag says.
real_connect = http.client.HTTPConnection.connect


def unhooked_connect(self):
    self.sock = socket.create_connection((self.host, self.port), self.timeout)


for allow in (False, True):
    g.ALLOW_PRIVATE = allow
    http.client.HTTPConnection.connect = unhooked_connect
    g._OPENER = None
    try:
        g.opener()
        check_true("urllib self-check (flag %s): an unhooked http.client stops the script" % allow,
                   False)
    except RuntimeError as e:
        check_true("urllib self-check (flag %s): an unhooked http.client stops the script" % allow,
                   "does not connect through the guard" in str(e), e)
    http.client.HTTPConnection.connect = real_connect
    g._OPENER = None
    check_true("urllib self-check (flag %s): the real one passes" % allow, g.opener() is not None)
    check("urllib self-check (flag %s): and leaves the flag as it was" % allow, g.ALLOW_PRIVATE, allow)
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
DNS["localhost"] = answers(["127.0.0.2"], ["127.0.0.1"])
with client() as c:
    check("httpx: a rebinding name connects to the address it was checked at",
          c.get("http://localhost:%d/ok" % P).content, b"public")
check("httpx: resolved once", LOOKUPS, ["localhost"])
check("httpx: the loopback twin never asked", len(target.hits), n)
del DNS["localhost"]
DNS["mixed.example"] = answers(["127.0.0.1", "127.0.0.2"])
with client() as c:
    try:
        got = c.get("http://mixed.example:%d/ok" % P).content
    except httpx.HTTPError as e:
        got = g.describe(e)
    check("httpx: a name with a private and a public answer reaches the public one", got, b"public")
check("httpx: never the private one", len(target.hits), n)
r = httpx_refusal("http://private.example:%d/ok" % P)
check_true("httpx: a name with private answers only is refused, naming the first",
           r is not None and (r.host, r.address) == ("private.example", "10.0.0.1"), r)
with client() as c:
    try:
        c.get(ORIGIN + "/ftp")
        check_true("httpx: a redirect to ftp: is not followed", False)
    except httpx.HTTPError as e:
        check_true("httpx: a redirect to ftp: is not followed", True, e)
check("httpx: nor did it reach the loopback server", len(target.hits), n)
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

# The self-check: an httpcore that kept the attribute but stopped reading it
# (here, connections built on the default backend) stops the script.
import httpcore  # noqa: E402

real_create = httpcore.ConnectionPool.create_connection
httpcore.ConnectionPool.create_connection = lambda self, origin: httpcore.HTTPConnection(origin=origin)
g._HTTPX_CHECKED = False
try:
    g.transport(http2=True)
    check_true("httpx self-check: a pool that ignores the backend stops the script", False)
except RuntimeError as e:
    check_true("httpx self-check: a pool that ignores the backend stops the script",
               "does not connect through the guard" in str(e), e)
httpcore.ConnectionPool.create_connection = real_create
check_true("httpx self-check: the real one passes", g.transport(http2=True) is not None)
check("httpx self-check: once a process", g._HTTPX_CHECKED, True)

# No proxy= or uds=: through either the guard would never see the
# destination's address.
for kw in ({"proxy": ORIGIN}, {"uds": "/nonexistent.sock"}):
    try:
        g.transport(**kw)
        got = None
    except Exception as e:
        got = e
    check_true("httpx: transport(%s=) refused with a TypeError" % next(iter(kw)),
               isinstance(got, TypeError), repr(got))


# ============================================================ 3. entry points

def run(script, args, stdin="", shell=False):
    """The script as drr runs it: argv from the stored command (through
    /bin/sh -c with shell=True, as drr does), the request on stdin."""
    cmd = [sys.executable, os.path.join(BIN, script)] + args
    if shell:
        cmd = ["/bin/sh", "-c", " ".join(shlex.quote(c) for c in cmd)]
    return subprocess.run(cmd, input=stdin, capture_output=True, text=True, timeout=120)


def last_line(p):
    lines = [l for l in p.stderr.splitlines() if l.strip()]
    return lines[-1] if lines else ""


def refused_feed(name, p, host="127.0.0.1", address="127.0.0.1"):
    """A refused feed: a non-zero exit whose last stderr line (what drr
    shows as the fetch error) names the host and the address."""
    line = last_line(p)
    check_true(name, p.returncode != 0 and "refusing %s" % host in line and address in line
               and "--allow-private-fetch" in line, (p.returncode, p.stderr[-600:]))


NOW = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
TARGET_ROUTES["/sitemap.xml"] = (200, {"Content-Type": "application/xml"}, (
    '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
    '<url><loc>%s/page</loc><lastmod>%s</lastmod></url></urlset>' % (TARGET, NOW)).encode())
TARGET_ROUTES["/page"] = (200, {"Content-Type": "text/html"},
                          b'<html><head><meta property="og:title" content="Local page"></head></html>')
TARGET_ROUTES["/feed.xml"] = (200, {}, b'<feed xmlns="http://www.w3.org/2005/Atom"></feed>')
TARGET_ROUTES["/NASA/rss"] = (200, {}, b"<rss><channel></channel></rss>")
with open(os.path.join(HERE, "fixtures_xstatus", "text.json"), "rb") as fh:
    TARGET_ROUTES["/tweet-result"] = (200, {"Content-Type": "application/json"}, fh.read())

# --- srr-sitemap
n = len(target.hits)
req = json.dumps({"url": TARGET + "/sitemap.xml"})
refused_feed("sitemap: a loopback sitemap URL fails the run", run("srr-sitemap", [], req))
refused_feed("sitemap: by hand too", run("srr-sitemap", [TARGET + "/sitemap.xml"]))
check("sitemap: nothing reached the loopback server", len(target.hits), n)
p = run("srr-sitemap", ["--allow-private-fetch"], req, shell=True)
check_true("sitemap --allow-private-fetch (the stored command): sitemap and page read",
           p.returncode == 0 and [i["title"] for i in json.loads(p.stdout)["items"]] == ["Local page"],
           p.stderr[-600:])
p = run("srr-sitemap", ["--allow-private-fetch", TARGET + "/sitemap.xml"])
check_true("sitemap --allow-private-fetch: by hand too",
           p.returncode == 0 and "Local page" in p.stdout, p.stderr[-600:])

# A page at a host with no public address is skipped for good, like a 404:
# the batch goes on and the watermark passes it (a retry would refuse it
# again and stop every batch).
public_origin(True)
ORIGIN_ROUTES["/mixed.xml"] = (200, {}, (
    '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
    '<url><loc>%s/page</loc><lastmod>2099-01-01T00:00:00Z</lastmod></url>'
    '<url><loc>%s/page</loc><lastmod>2099-01-02T00:00:00Z</lastmod></url></urlset>'
    % (TARGET, ORIGIN)).encode())
ORIGIN_ROUTES["/page"] = TARGET_ROUTES["/page"]
sm = load("srr-sitemap")
sm_now = datetime(2099, 1, 3, tzinfo=timezone.utc)
real_select = sm.select_entries
sm.select_entries = lambda entries, wm: real_select(entries, wm, now=sm_now)
n = len(target.hits)
err = io.StringIO()
with contextlib.redirect_stderr(err):
    out = sm.run_ingest({"url": ORIGIN + "/mixed.xml"})
check("sitemap: a refused page is skipped, the public one kept", len(out["items"]), 1)
check("sitemap: the watermark passes the refused page", out["etag"], "2099-01-02T00:00:00.000Z")
check_true("sitemap: and says why, naming the address",
           "refusing 127.0.0.1" in err.getvalue() and "skipped" in err.getvalue(), err.getvalue())
check("sitemap: the refused page never asked", len(target.hits), n)

# A page refused at a host this run reached at a public address (the
# sitemap's own) met a DNS answer that changed under the run: the batch
# stops there and the watermark stays before it, so the next run retries it.
FLIP = "http://flip.example:%d" % P
ORIGIN_ROUTES["/flip.xml"] = (200, {}, (
    '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
    '<url><loc>%s/page</loc><lastmod>2099-01-01T00:00:00Z</lastmod></url>'
    '<url><loc>%s/page2</loc><lastmod>2099-01-02T00:00:00Z</lastmod></url></urlset>'
    % (FLIP, FLIP)).encode())
DNS["flip.example"] = answers(["127.0.0.2"], ["127.0.0.2"], ["127.0.0.1"])
err = io.StringIO()
with contextlib.redirect_stderr(err):
    out = sm.run_ingest({"url": FLIP + "/flip.xml"})
check("sitemap: a page refused at a host the run reached stops the batch there",
      [i["link"] for i in out["items"]], [FLIP + "/page"])
check("sitemap: the watermark stays before it", out["etag"], "2099-01-01T00:00:00.000Z")
check_true("sitemap: and says it is retried next run",
           "refusing flip.example" in err.getvalue() and "retried next run" in err.getvalue(),
           err.getvalue())
DNS["flip.example"] = answers(["127.0.0.2"], ["127.0.0.1"])
try:
    with contextlib.redirect_stderr(io.StringIO()):
        sm.run_ingest({"url": FLIP + "/flip.xml"})
    check_true("sitemap: with nothing before it, the run fails (the feed records why)", False)
except sm.BatchStopped as e:
    check_true("sitemap: with nothing before it, the run fails (the feed records why)",
               "refusing flip.example" in str(e) and "retried next run" in str(e), e)
check("sitemap: the private answer never asked", len(target.hits), n)

# A page redirecting to ftp: is skipped for good, even at a host the run
# reached: the redirect is the page's, and a retry would meet it again.
ORIGIN_ROUTES["/redir.xml"] = (200, {}, (
    '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
    '<url><loc>%s/ftp</loc><lastmod>2099-01-01T00:00:00Z</lastmod></url>'
    '<url><loc>%s/page</loc><lastmod>2099-01-02T00:00:00Z</lastmod></url></urlset>'
    % (ORIGIN, ORIGIN)).encode())
err = io.StringIO()
try:
    with contextlib.redirect_stderr(err):
        out = sm.run_ingest({"url": ORIGIN + "/redir.xml"})
except sm.BatchStopped as e:
    out = {"items": [], "etag": str(e)}
check("sitemap: a page redirecting to ftp: is skipped, the next one kept",
      (len(out["items"]), out["etag"]), (1, "2099-01-02T00:00:00.000Z"))
check_true("sitemap: and says why", "not an http(s) URL; skipped" in err.getvalue(), err.getvalue())
public_origin(False)

# --- srr-youtube
req = json.dumps({"url": TARGET + "/feed.xml"})
refused_feed("youtube: a loopback feed URL fails the run", run("srr-youtube", [], req))
p = run("srr-youtube", ["--allow-private-fetch"], req, shell=True)
check("youtube --allow-private-fetch (the stored command): the feed is read",
      (p.returncode, json.loads(p.stdout or "{}").get("items")), (0, []))
yt = load("srr-youtube")
tmp = tempfile.mkdtemp(prefix="srr-netguard-test-")
check("youtube: a refused thumbnail download is 'refused'",
      yt.download("https://127.0.0.1:%d/t.jpg" % P, os.path.join(tmp, "t.jpg"), 0), "refused")
check_true("youtube: and leaves the other downloads on", yt.probing)
public_origin(True)
with contextlib.redirect_stderr(io.StringIO()):
    check("youtube: a thumbnail redirecting to ftp: is 'refused' too",
          yt.download(ORIGIN + "/ftp", os.path.join(tmp, "t.jpg"), 0), "refused")
public_origin(False)
check_true("youtube: which leaves the other downloads on", yt.probing)

# --- srr-x
req = json.dumps({"url": "@NASA"})
refused_feed("x: a loopback --instance fails the run",
             run("srr-x", ["--instance", TARGET], req))
p = run("srr-x", ["--allow-private-fetch", "--instance", TARGET], req, shell=True)
check("x --allow-private-fetch (the stored command): the instance's RSS is read",
      (p.returncode, json.loads(p.stdout or "{}").get("items")), (0, []))
p = run("srr-x", ["--instance", TARGET, "--allow-private-fetch", "@NASA"])
check_true("x --allow-private-fetch: by hand too", p.returncode == 0 and '"items": []' in p.stdout,
           p.stderr[-600:])
sx = load("srr-x")
err = io.StringIO()
with contextlib.redirect_stderr(err):
    got = sx.selfhost_media("https://127.0.0.1:%d/m.jpg" % P, tmp, 0)
check("x: a refused media file stays hotlinked", got, None)
check_true("x: without turning the other downloads off", sx.probing)
check_true("x: and says why", "refusing 127.0.0.1" in err.getvalue(), err.getvalue())
public_origin(True)
with contextlib.redirect_stderr(io.StringIO()):
    check("x: a media file redirecting to ftp: is 'refused' too",
          sx.download(ORIGIN + "/ftp", os.path.join(tmp, "x", "m.jpg"), 0), "refused")
public_origin(False)

# --- srr-xstatus (a pipe step: a refusal leaves the stub, exit 0)
stub = '<p>[<a href="https://x.com/u/status/222"><b>u</b></a>]</p>'
item = json.dumps({"guid": 1, "title": "t", "content": stub, "link": "https://example.com/a",
                   "published": None})
p = run("srr-xstatus", ["--endpoint", TARGET + "/tweet-result"], item)
check("xstatus: a loopback endpoint leaves the item (exit 0, nothing on stdout)",
      (p.returncode, p.stdout), (0, ""))
check_true("xstatus: and names the host and the address", "refusing 127.0.0.1" in p.stderr, p.stderr)
p = run("srr-xstatus", ["--endpoint", TARGET + "/tweet-result", "--allow-private-fetch"], item, shell=True)
check_true("xstatus --allow-private-fetch (the stored command): the post is expanded",
           p.returncode == 0 and "First line" in json.loads(p.stdout or "{}").get("content", ""),
           p.stderr[-600:])
p = run("srr-xstatus", ["--endpoint", TARGET + "/tweet-result", "https://x.com/u/status/222"])
refused_feed("xstatus: a manual run fails loudly", p)

# --- the scripts whose hosts are fixed or derived: their names resolve to
# loopback through the stand-in resolver, in-process.


def main_of(mod, argv, stdin=""):
    """mod.main() with argv and stdin -> (exit message or None, stdout, stderr)."""
    saved = sys.argv, sys.stdin
    sys.argv = [mod.__name__] + argv
    sys.stdin = io.TextIOWrapper(io.BytesIO(stdin.encode()), encoding="utf-8")
    out, err, code = io.StringIO(), io.StringIO(), None
    try:
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            mod.main()
    except SystemExit as e:
        code = e.code
    finally:
        sys.argv, sys.stdin = saved
    return code, out.getvalue(), err.getvalue()


# The stand-in answers send the connection to a port bound but never
# listening, so with --allow-private-fetch the connect itself is refused
# ("Connection refused") without touching any real service: that error,
# rather than a refusal, shows the flag let the request through.
dead = socket.socket()
dead.bind(("127.0.0.1", 0))
DEAD = dead.getsockname()[1]


def loopback_dns(*hosts):
    for h in hosts:
        DNS[h] = answers([("127.0.0.1", DEAD)])


def let_through(name, text):
    check_true(name, "refusing" not in text and "Connection refused" in text, text[-600:])


loopback_dns("dev.to", "t.me", "www-example-com.translate.goog", "huggingface.co", "i.ytimg.com")

dv = load("srr-devto")
code, out, err = main_of(dv, [], json.dumps({"url": "https://dev.to/"}))
check_true("devto: dev.to resolving to loopback fails the run, naming both",
           isinstance(code, str) and "refusing dev.to: it resolves to 127.0.0.1" in code, code)
code, out, err = main_of(dv, ["--allow-private-fetch"], json.dumps({"url": "https://dev.to/"}))
g.ALLOW_PRIVATE = False
let_through("devto --allow-private-fetch: the guard lets dev.to through", str(code))

tg = load("srr-telegram")
code, out, err = main_of(tg, ["--no-auth"], json.dumps({"url": "https://t.me/s/example"}))
check_true("telegram --no-auth: t.me resolving to loopback fails the run, naming both",
           isinstance(code, str) and "refusing t.me: it resolves to 127.0.0.1" in code, code)
code, out, err = main_of(tg, ["--no-auth", "--allow-private-fetch"],
                         json.dumps({"url": "https://t.me/s/example"}))
g.ALLOW_PRIVATE = False
let_through("telegram --no-auth --allow-private-fetch: the guard lets t.me through", str(code))
dest = os.path.join(tmp, "tg.jpg")
check("telegram: a refused media file is a failed download (open-in-Telegram link)",
      tg.web_download("https://127.0.0.1:%d/m.jpg" % P, dest, 0), "error")

gt = load("srr-gtproxy")
code, out, err = main_of(gt, [], json.dumps({"guid": 1, "title": "t", "content": "<p>teaser</p>",
                                             "link": "https://www.example.com/a", "published": None}))
check("gtproxy: a proxy host resolving to loopback keeps the item (exit 0, nothing out)",
      (code, out), (None, ""))
check_true("gtproxy: and names the host and the address",
           "refusing www-example-com.translate.goog: it resolves to 127.0.0.1" in err, err)
code, out, err = main_of(gt, ["https://www.example.com/a"])
check_true("gtproxy: a manual run fails loudly",
           isinstance(code, str) and "refusing www-example-com.translate.goog" in code, code)
code, out, err = main_of(gt, ["--allow-private-fetch"],
                         json.dumps({"guid": 1, "title": "t", "content": "<p>teaser</p>",
                                     "link": "https://www.example.com/a", "published": None}))
g.ALLOW_PRIVATE = False
check("gtproxy --allow-private-fetch: the item is kept on the failed connect", (code, out), (None, ""))
let_through("gtproxy --allow-private-fetch: the guard lets the proxy host through", err)

# srr-youtube's size probes: a refused HEAD counts as a missing size, so the
# feed's own thumbnail is used and the probes stay on for the next item.
check("youtube: refused size probes fall back to the feed's thumbnail",
      yt.best_thumb("abcdefghijk", "https://example.com/t.jpg"), "https://example.com/t.jpg")
check_true("youtube: without turning the probes off", yt.probing)

# piper downloads the voice itself, with urllib.request.urlopen: the step
# routes that through the guard, and a refused download passes the item through.
tts = load("srr-tts")
page = os.path.join(tmp, "a.html")
with open(page, "w") as fh:
    fh.write("<p>Hello there.</p>")
code, out, err = main_of(tts, ["--voice", "en_US-lessac-medium", "--voices-dir", os.path.join(tmp, "v"),
                               "--asset-dir", os.path.join(tmp, "store"), page])
check_true("tts: a voice host resolving to loopback is refused, naming both",
           "refusing huggingface.co: it resolves to 127.0.0.1" in err, err[-600:])
check_true("tts: and the item passes through unchanged",
           code is None and "<audio" not in out and "Hello there." in out, out)
code, out, err = main_of(tts, ["--allow-private-fetch", "--voice", "en_US-lessac-medium",
                               "--voices-dir", os.path.join(tmp, "v"),
                               "--asset-dir", os.path.join(tmp, "store"), page])
g.ALLOW_PRIVATE = False
let_through("tts --allow-private-fetch: the guard lets the voice host through", err)
check_true("tts --allow-private-fetch: the item passes through the failed download",
           code is None and "Hello there." in out, out)

socket.getaddrinfo = REAL_GAI
dead.close()

# --- through the real shebang and srr-uvrun, from a symlinked PATH dir as
# drr-update lays them out: srr_netguard.py is found beside the real file.
links = os.path.join(tmp, "links")
os.makedirs(links)
os.symlink(os.path.join(BIN, "srr-sitemap"), os.path.join(links, "srr-sitemap"))
env = dict(os.environ, PATH=os.pathsep.join([links, BIN, os.environ.get("PATH", "")]))
check_true("shebang: uv is on PATH", shutil.which("uv", path=env["PATH"]) is not None)
p = subprocess.run(["srr-sitemap", TARGET + "/sitemap.xml"], capture_output=True, text=True,
                   env=env, cwd="/", timeout=300)
refused_feed("shebang: srr-uvrun through a symlink loads the guard and refuses", p)

shutil.rmtree(tmp, ignore_errors=True)
print()
if failures:
    raise SystemExit("FAILED: %d test(s): %s" % (len(failures), ", ".join(failures)))
print("ALL PASSED")
