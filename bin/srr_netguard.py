"""The toolbox's guard against fetching private addresses (SSRF), shared by
every bin/ script that makes an HTTP request. Not a command: it has no
shebang and no exec bit, so neither drr's PATH mirror nor a shell runs it.

drr refuses to dial private, loopback and link-local addresses from its own
HTTP client unless the operator passes --allow-private-fetch. A command
fetches on its own, outside that guard, and drr's docs put the same duty on
it: a command that fetches URLs must refuse private addresses itself. This
module is the toolbox's half. Its address set (blocked_ip) mirrors drr's
blockedIP (backend/mod/helper_ssrf.go) predicate for predicate, so the two
agree on what "private" means.

HOW AN ADDRESS IS CHECKED
-------------------------
Every connection resolves its host once and drops each answer that is
blocked, as drr's dialer refuses each private address it is about to dial
and moves on to the next one. It connects only to an answer that passed,
the IP itself, never the name again, and is refused when none is left. A
DNS answer that changes between the check and the connect (rebinding)
therefore cannot slip a private address past it. TLS still sends SNI for,
and verifies the certificate against, the URL's host name, and the Host
header is the URL's. Each redirect hop is a connection of its own, so every
hop is checked.

  * urllib: urlopen() opens through an opener whose HTTP and HTTPS
    connections connect through create_connection() below. It speaks http(s)
    only: file: and data: URLs answer "unknown url type", and a redirect to
    anything but http(s) (ftp:, which the stock opener follows over a
    connection this check would never see, file:, data:) is a
    RefusedRedirect, whatever the flag says, so a script treats it as the
    refusal it is rather than as a network failure.
  * httpx: transport() is an httpx.HTTPTransport whose connection pool
    connects through a checked httpcore network backend. httpx has no public
    hook for that: the backend goes on the pool's private attribute, which
    uv.lock pins and tests/test_netguard.py checks. transport() takes no
    proxy= and no uds=: through either, the address connected to is never
    the destination's.

Neither stack uses a proxy from the environment (http_proxy & co.): through
a proxy the address connected to is the proxy's, and the destination's is
resolved where this check cannot see it. drr's guarded client uses none
either.

Both stacks rest on a private hook: http.client's _create_connection and
httpcore's pool backend. Before the first request each stack makes, a
self-check sends one to 127.0.0.1 through it with the guard forced on, and
raises RuntimeError unless the guard refuses it. A Python or httpx release
that drops the hook, or keeps it and stops calling it, then stops the
script instead of letting it fetch unguarded. The check needs no network: a
working guard refuses before connecting, and a broken one dials loopback's
discard port.

THE OPT-OUT
-----------
Each script that fetches takes --allow-private-fetch (drr's flag name), on
its command line or in the command drr stores, and passes its argv through
take_flag(), which sets ALLOW_PRIVATE: connections then resolve and connect
as the standard library does. Everything else above stays. There is no
environment variable: one explicit flag per mode. drr's own flag and its
DRR_ALLOW_PRIVATE_FETCH do not carry over: a command never reads them.

A refusal is a Refused, an OSError naming the host and the address: urllib
wraps it in a URLError (its reason), httpx in an httpx.ConnectError (its
cause), so every handler that already catches a failed request catches it.
refusal() finds it behind either; describe() is the one-line message.

WHAT IT DOES NOT COVER
----------------------
  * A request made some other way: srr-tts's voice download is covered only
    while piper calls urllib.request.urlopen (install() swaps its opener),
    and srr-telegram's account mode speaks MTProto to Telegram's servers.
  * An IPv4-compatible ::a.b.c.d is in neither set, as in drr; Linux does not
    route it to the IPv4 host.
  * A refused media URL stays in the content as a hotlink: the reader's
    browser may fetch it, the server never does.
"""
import functools
import http.client
import ipaddress
import socket
import urllib.error
import urllib.parse
import urllib.request

FLAG = "--allow-private-fetch"

# Set by take_flag() from a script's argv; read at every connection.
ALLOW_PRIVATE = False


def take_flag(argv):
    """argv without --allow-private-fetch; sets ALLOW_PRIVATE when it was there."""
    global ALLOW_PRIVATE
    if FLAG in argv:
        ALLOW_PRIVATE = True
    return [a for a in argv if a != FLAG]


# ---------------------------------------------------------------- addresses

# The ranges drr's extraBlockedCIDRs adds to the standard predicates, each for
# the same reason: "this network" (connect() to 0.x.y.z reaches 127.0.0.x on
# Linux), CGNAT (some clouds' metadata endpoints live there), the IETF
# protocol assignments, the benchmarking range and the reserved 240/4. The
# NAT64 well-known prefix 64:ff9b::/96 is blocked whole, as drr blocks it: a
# NAT64 gateway is infrastructure whatever address it embeds.
_EXTRA_V4 = tuple(ipaddress.IPv4Network(c) for c in (
    "0.0.0.0/8", "100.64.0.0/10", "192.0.0.0/24", "198.18.0.0/15", "240.0.0.0/4"))
_NAT64 = ipaddress.IPv6Network("64:ff9b::/96")


def _embedded_ipv4(b):
    """The IPv4 address a non-mapped IPv6 address's 16 bytes carry in a
    transition format, else None (drr's embeddedIPv4): 6to4 2002::/16 in
    bytes 2-5, Teredo 2001::/32 in the last 4 XORed with 0xff, NAT64
    64:ff9b::/32 in the last 4. Connecting to one reaches that IPv4 host."""
    if b[:2] == b"\x20\x02":
        return ipaddress.IPv4Address(b[2:6])
    if b[:4] == b"\x20\x01\x00\x00":
        return ipaddress.IPv4Address(bytes(x ^ 0xFF for x in b[12:16]))
    if b[:4] == b"\x00\x64\xff\x9b":
        return ipaddress.IPv4Address(b[12:16])
    return None


def blocked_ip(ip) -> bool:
    """True for an address an SSRF probe would target: unspecified, loopback,
    link-local (cloud metadata's 169.254.169.254 among them), multicast,
    broadcast, RFC 1918 and unique-local, the ranges above, and an IPv4 one
    of those behind an IPv4-mapped (::ffff:a.b.c.d) or transition-format
    IPv6 address. Mirrors drr's blockedIP: deny unless global unicast (Go's
    IsGlobalUnicast), then the private and extra ranges, then the embedded
    IPv4. A string that is not an IP address is blocked (fail closed), and
    so is an IPv6 address with a zone (fe80::1%eth0), which drr's
    net.ParseIP rejects as not an IP address."""
    if not isinstance(ip, (ipaddress.IPv4Address, ipaddress.IPv6Address)):
        try:
            ip = ipaddress.ip_address(ip)
        except ValueError:
            return True
    if getattr(ip, "scope_id", None):
        return True
    # Go's To4: an IPv4 address, or the IPv4 inside ::ffff:a.b.c.d, is judged
    # as IPv4 by every predicate.
    v4 = ip if ip.version == 4 else ip.ipv4_mapped
    if v4 is not None:
        b = v4.packed
        return (b in (b"\x00\x00\x00\x00", b"\xff\xff\xff\xff")  # unspecified, broadcast
                or b[0] == 127                                    # loopback
                or b[0] & 0xF0 == 0xE0                            # multicast
                or b[:2] == b"\xa9\xfe"                           # link-local 169.254/16
                or b[0] == 10                                     # RFC 1918
                or (b[0] == 172 and b[1] & 0xF0 == 16)
                or b[:2] == b"\xc0\xa8"
                or any(v4 in n for n in _EXTRA_V4))
    b = ip.packed
    if (b == bytes(16) or b == bytes(15) + b"\x01"     # unspecified, loopback
            or b[0] == 0xFF                             # multicast
            or (b[0] == 0xFE and b[1] & 0xC0 == 0x80)   # link-local fe80::/10
            or b[0] & 0xFE == 0xFC                      # unique-local fc00::/7
            or ip in _NAT64):
        return True
    inner = _embedded_ipv4(b)
    return inner is not None and blocked_ip(inner)


# ---------------------------------------------------------------- refusals

class Refused(OSError):
    """A connection the guard would not make. str() names the host and the
    address; .host and .address hold them."""

    def __init__(self, host, address, why="not a public address"):
        self.host, self.address = host, str(address)
        if host == self.address:
            msg = "refusing %s: %s" % (host, why)
        else:
            msg = "refusing %s: it resolves to %s, %s" % (host, self.address, why)
        super().__init__(msg + " (%s allows it)" % FLAG)


class RefusedRedirect(Refused):
    """A redirect to a URL that is not http(s), refused whatever the flag
    says: nothing here opens one. .host is the redirecting host, .address
    the target URL, cut to 100 characters."""

    def __init__(self, host, url):
        self.host, self.address = host, url[:100]
        OSError.__init__(self, "refusing the redirect from %s to %r: not an http(s) URL"
                         % (host, self.address))


def refusal(exc):
    """The Refused behind exc (itself, a URLError's reason, an httpx error's
    cause), else None."""
    seen = set()
    while isinstance(exc, BaseException) and id(exc) not in seen:
        seen.add(id(exc))
        if isinstance(exc, Refused):
            return exc
        reason = getattr(exc, "reason", None)
        exc = reason if isinstance(reason, BaseException) else (exc.__cause__ or exc.__context__)
    return None


def describe(exc) -> str:
    """exc's one-line message: the refusal's when there is one behind it."""
    r = refusal(exc)
    return str(r if r is not None else exc)


# ---------------------------------------------------------------- connecting

def _blocked_answer(sa):
    """None for a getaddrinfo socket address the guard connects to, else
    (the address as named, why it is refused)."""
    try:
        ip = ipaddress.ip_address(sa[0])
    except ValueError:
        return sa[0], "not an IP address"
    if blocked_ip(ip):
        return str(ip), "not a public address"
    if len(sa) > 3 and sa[3]:
        # A zone comes back as the scope id, not in the address string.
        return "%s%%%s" % (sa[0], sa[3]), "an IPv6 address with a zone"
    return None


def checked_addresses(host, port):
    """getaddrinfo's TCP answers for host that are not blocked, in its order.
    Raises Refused, naming the first blocked answer, when none is left."""
    allowed, refused = [], None
    for info in socket.getaddrinfo(host, port, 0, socket.SOCK_STREAM):
        bad = _blocked_answer(info[4])
        if bad is None:
            allowed.append(info)
        elif refused is None:
            refused = bad
    if not allowed:
        if refused is None:
            raise OSError("%s: no address to connect to" % host)
        raise Refused(host, *refused)
    return allowed


def create_connection(address, timeout=socket._GLOBAL_DEFAULT_TIMEOUT,
                      source_address=None, *, allow_private=None):
    """socket.create_connection, connecting only to checked addresses: the
    host is resolved once (checked_addresses) and each answer that passed is
    tried in turn by its own socket address, so nothing resolves the name
    again. allow_private overrides ALLOW_PRIVATE (the self-check's)."""
    host, port = address[:2]
    if ALLOW_PRIVATE if allow_private is None else allow_private:
        return socket.create_connection(address, timeout, source_address)
    err = None
    for family, type_, proto, _, sa in checked_addresses(host, port):
        sock = None
        try:
            sock = socket.socket(family, type_, proto)
            if timeout is not socket._GLOBAL_DEFAULT_TIMEOUT:
                sock.settimeout(timeout)
            if source_address:
                sock.bind(source_address)
            sock.connect(sa)
            return sock
        except OSError as e:
            err = e
            if sock is not None:
                sock.close()
    raise err


# The self-checks' request: loopback's discard port, which a working guard
# refuses before connecting and a broken one dials harmlessly.
_CANARY = ("127.0.0.1", 9)


def _not_in_force(what, got):
    return RuntimeError("srr_netguard: %s does not connect through the guard (a test "
                        "request to 127.0.0.1 ended in %r, not a refusal); refusing to "
                        "fetch unguarded" % (what, got))


# ---------------------------------------------------------------- urllib

class _HTTPConnection(http.client.HTTPConnection):
    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self._create_connection = create_connection


class _HTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self._create_connection = create_connection


class _HTTPHandler(urllib.request.HTTPHandler):
    def do_open(self, http_class, req, **kw):
        return super().do_open(_HTTPConnection, req, **kw)


class _HTTPSHandler(urllib.request.HTTPSHandler):
    # do_open, not https_open: whatever context arguments this Python's
    # https_open passes ride through unchanged.
    def do_open(self, http_class, req, **kw):
        return super().do_open(_HTTPSConnection, req, **kw)


class _RedirectHandler(urllib.request.HTTPRedirectHandler):
    """The stock handler, except that a redirect to anything but http(s) is a
    RefusedRedirect in a URLError, like every refusal here. The stock one
    follows ftp: and turns file: or data: into an HTTPError, which a script
    cannot tell from a network failure or a server's own error."""

    def http_error_302(self, req, fp, code, msg, headers):
        target = headers.get("location") or headers.get("uri")
        if target is not None:
            try:
                scheme = urllib.parse.urlsplit(urllib.parse.urljoin(req.full_url, target)).scheme
            except ValueError:
                scheme = ""
            if scheme not in ("http", "https"):
                fp.close()
                host = urllib.parse.urlsplit(req.full_url).hostname or req.host
                raise urllib.error.URLError(RefusedRedirect(host, target))
        return super().http_error_302(req, fp, code, msg, headers)

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302


def _self_check_urllib():
    """Raise RuntimeError unless a connection of each guarded class goes
    through create_connection and is refused. http.client's
    _create_connection is private: a release that stopped calling it would
    otherwise turn the guard off without a word."""
    for cls in (_HTTPConnection, _HTTPSConnection):
        conn = cls(*_CANARY, timeout=2)
        hooked = conn._create_connection is create_connection
        conn._create_connection = functools.partial(create_connection, allow_private=False)
        got = None
        try:
            conn.connect()
        except Exception as e:
            got = e
        finally:
            conn.close()
        if not hooked or not isinstance(got, Refused):
            raise _not_in_force("http.client's " + cls.__mro__[1].__name__, got)


_OPENER = None


def opener():
    """The guarded urllib opener: build_opener's handlers minus the proxy,
    ftp:, file: and data: ones, with checked HTTP(S) connections and
    redirects. The first call runs the self-check."""
    global _OPENER
    if _OPENER is None:
        _self_check_urllib()
        o = urllib.request.OpenerDirector()
        for h in (urllib.request.UnknownHandler(), _HTTPHandler(), _HTTPSHandler(),
                  urllib.request.HTTPDefaultErrorHandler(), _RedirectHandler(),
                  urllib.request.HTTPErrorProcessor()):
            o.add_handler(h)
        _OPENER = o
    return _OPENER


def urlopen(url, timeout=socket._GLOBAL_DEFAULT_TIMEOUT):
    """urllib.request.urlopen through the guarded opener."""
    return opener().open(url, timeout=timeout)


def install():
    """Make the guarded opener urllib.request.urlopen's, for library code
    that calls it itself (piper's voice download)."""
    urllib.request.install_opener(opener())


# ---------------------------------------------------------------- httpx

_BACKEND = None
_HTTPX_CHECKED = False


def _backend(allow_private=None):
    """A checked httpcore network backend; allow_private overrides
    ALLOW_PRIVATE (the self-check's)."""
    global _BACKEND
    if _BACKEND is None:
        import httpcore

        class _Backend(httpcore.SyncBackend):
            def __init__(self, allow_private=None):
                self.allow_private = allow_private

            def connect_tcp(self, host, port, timeout=None, local_address=None,
                            socket_options=None):
                allow = ALLOW_PRIVATE if self.allow_private is None else self.allow_private
                if allow:
                    return super().connect_tcp(host, port, timeout, local_address, socket_options)
                try:
                    infos = checked_addresses(host, port)
                except OSError as e:     # Refused, or the name does not resolve
                    raise httpcore.ConnectError(str(e)) from e
                err = None
                for *_, sa in infos:
                    try:
                        # An IP literal: create_connection's lookup of it is no DNS query.
                        return super().connect_tcp(sa[0], port, timeout, local_address,
                                                   socket_options)
                    except (httpcore.ConnectError, httpcore.ConnectTimeout) as e:
                        err = e
                raise err

        _BACKEND = _Backend
    return _BACKEND(allow_private)


def _guarded_transport(kw, allow_private=None):
    import httpcore
    import httpx

    t = httpx.HTTPTransport(**kw)
    pool = getattr(t, "_pool", None)
    if type(pool) is not httpcore.ConnectionPool or not hasattr(pool, "_network_backend"):
        raise RuntimeError("srr_netguard: this httpx has no connection pool backend to "
                           "guard; refusing to build an unguarded transport")
    pool._network_backend = _backend(allow_private)
    return t


def _self_check_httpx(kw):
    """Raise RuntimeError unless a request through a transport built as
    transport(**kw) builds it is refused, as an httpx.HTTPError: the pool
    backend is a private attribute, and an httpcore that kept it but stopped
    reading it would otherwise turn the guard off without a word."""
    import httpx

    t = _guarded_transport(kw, allow_private=False)
    got = None
    try:
        t.handle_request(httpx.Request(
            "GET", "http://%s:%d/" % _CANARY,
            extensions={"timeout": dict.fromkeys(("connect", "read", "write", "pool"), 2)}))
    except Exception as e:
        got = e
    finally:
        t.close()
    if not (isinstance(got, httpx.HTTPError) and refusal(got) is not None):
        raise _not_in_force("httpcore's connection pool", got)


def transport(**kw):
    """An httpx.HTTPTransport(**kw) whose connections are checked. Pass it as
    httpx.Client(transport=...), which also leaves the environment's proxies
    unused (http2= goes here, not to the Client). The first call runs the
    self-check. Raises TypeError for proxy= or uds=."""
    global _HTTPX_CHECKED
    for k in ("proxy", "uds"):
        if kw.get(k) is not None:
            raise TypeError("srr_netguard.transport() takes no %s=: through it the guard "
                            "would never see the destination's address" % k)
    if not _HTTPX_CHECKED:
        _self_check_httpx(kw)
        _HTTPX_CHECKED = True
    return _guarded_transport(kw)
