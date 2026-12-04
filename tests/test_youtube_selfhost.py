"""Unit tests for srr-youtube's thumbnail handling: the hotlink quality ladder,
--selfhost downloads into the store (partial-download protection, asset-size
cap, cache reuse), and the fallback-to-hotlink rules.

Run in the repo's uv project venv (plain python3 works too — the script
under test has no third-party deps):
    uv run tests/test_youtube_selfhost.py
"""
import http.client
import importlib.machinery
import importlib.util
import os
import shutil
import tempfile
import urllib.error

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(HERE, "..", "bin", "srr-youtube")

loader = importlib.machinery.SourceFileLoader("srr_youtube", SCRIPT)
spec = importlib.util.spec_from_loader("srr_youtube", loader)
mod = importlib.util.module_from_spec(spec)
loader.exec_module(mod)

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


# --- fake i.ytimg.com --------------------------------------------------------
#
# routes: url -> ("body", bytes)              200, Content-Length = len(bytes)
#                ("clen", bytes, "<n>")       200 with a lying Content-Length
#                ("nolen", bytes)             200 without Content-Length
#                "404" | "neterr"
# Unrouted URLs 404. Every request is recorded as (method, url).

CALLS = []
ROUTES = {}


class FakeResp:
    def __init__(self, body, headers):
        self._body, self._pos, self.headers = body, 0, headers

    def read(self, n=-1):
        if n is None or n < 0:
            n = len(self._body) - self._pos
        chunk = self._body[self._pos:self._pos + n]
        self._pos += len(chunk)
        return chunk

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def fake_urlopen(req_obj, timeout=None):
    url = req_obj.full_url
    CALLS.append((req_obj.get_method(), url))
    r = ROUTES.get(url, "404")
    if r == "404":
        raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)
    if r == "neterr":
        raise urllib.error.URLError("connection reset")
    kind, body = r[0], r[1]
    if kind == "body":
        return FakeResp(body, {"Content-Length": str(len(body))})
    if kind == "clen":
        return FakeResp(body, {"Content-Length": r[2]})
    return FakeResp(body, {})


mod.urllib.request.urlopen = fake_urlopen


def reset(routes, selfhost):
    CALLS.clear()
    ROUTES.clear()
    ROUTES.update(routes)
    mod.probing = True
    mod.SELFHOST = selfhost


VID = "vidA0000001"
MAXRES = f"https://i.ytimg.com/vi/{VID}/maxresdefault.jpg"
SD = f"https://i.ytimg.com/vi/{VID}/sddefault.jpg"
HQ = f"https://i.ytimg.com/vi/{VID}/hqdefault.jpg"   # what the feed declares
MARKER = f"#/yt/{VID}.jpg"

STORE = tempfile.mkdtemp(prefix="srr-youtube-test-")


def store():
    shutil.rmtree(STORE, ignore_errors=True)
    os.makedirs(STORE)
    return STORE


def dest():
    return os.path.join(STORE, "yt", VID + ".jpg")


# --- hotlink mode (the default): HEAD ladder, no bytes downloaded -------------

reset({MAXRES: ("body", b"x")}, selfhost=False)
check("hotlink: maxres exists -> maxres URL",
      mod.thumb_src(VID, HQ, store(), 0), MAXRES)
check("hotlink: only HEAD requests", [m for m, _ in CALLS], ["HEAD"])
check_true("hotlink: nothing written to the store",
           not os.path.exists(os.path.join(STORE, "yt")))

reset({SD: ("body", b"x")}, selfhost=False)
check("hotlink: maxres 404 -> sd", mod.thumb_src(VID, HQ, "", 0), SD)

reset({}, selfhost=False)
check("hotlink: no variants -> feed URL", mod.thumb_src(VID, HQ, "", 0), HQ)

reset({MAXRES: "neterr"}, selfhost=False)
check("hotlink: network error -> feed URL", mod.thumb_src(VID, HQ, "", 0), HQ)
CALLS.clear()
check("hotlink: probing latched off after network error",
      (mod.thumb_src(VID, HQ, "", 0), CALLS), (HQ, []))


# --- --selfhost: download into the store --------------------------------------

reset({MAXRES: ("body", b"MAXRES-BYTES")}, selfhost=True)
check("selfhost: marker returned", mod.thumb_src(VID, HQ, store(), 0), MARKER)
check("selfhost: GET, not HEAD", [m for m, _ in CALLS], ["GET"])
with open(dest(), "rb") as fh:
    check("selfhost: best variant stored", fh.read(), b"MAXRES-BYTES")
check_true("selfhost: no .part left behind", not os.path.exists(dest() + ".part"))

# Cache: a stored file is reused without any request, and its mtime refreshed
# (srr's age-based cache sweep must never delete a file a live feed consumes).
os.utime(dest(), (1, 1))
CALLS.clear()
check("selfhost: cache hit -> marker, no request",
      (mod.thumb_src(VID, HQ, STORE, 0), CALLS), (MARKER, []))
check_true("selfhost: cache hit refreshes mtime", os.path.getmtime(dest()) > 1)

reset({SD: ("body", b"SD")}, selfhost=True)
check("selfhost: maxres 404 -> sd downloaded",
      mod.thumb_src(VID, HQ, store(), 0), MARKER)
with open(dest(), "rb") as fh:
    check("selfhost: sd bytes stored", fh.read(), b"SD")

reset({HQ: ("body", b"HQ")}, selfhost=True)
check("selfhost: all variants 404 -> feed URL downloaded",
      mod.thumb_src(VID, HQ, store(), 0), MARKER)
with open(dest(), "rb") as fh:
    check("selfhost: feed-declared bytes stored", fh.read(), b"HQ")

# Asset cap: an over-cap variant is skipped, a smaller one may still fit; when
# nothing fits, the remote URL is left in place (the external-ingest contract).
reset({MAXRES: ("clen", b"BIG", "9999"), SD: ("body", b"SD-FITS")}, selfhost=True)
check("selfhost: over-cap maxres -> sd fits",
      mod.thumb_src(VID, HQ, store(), 100), MARKER)
with open(dest(), "rb") as fh:
    check("selfhost: under-cap bytes stored", fh.read(), b"SD-FITS")

reset({MAXRES: ("clen", b"BIG", "9999"), SD: ("nolen", b"Z" * 300),
       HQ: ("clen", b"BIG", "9999")}, selfhost=True)
check("selfhost: everything over cap (header or streamed) -> hotlink fallback "
      "(best existing variant)",
      mod.thumb_src(VID, HQ, store(), 100), MAXRES)
check_true("selfhost: over-cap leaves no file, no .part",
           not os.path.exists(dest()) and not os.path.exists(dest() + ".part"))

# Partial-download protection: a truncated body (fewer bytes than advertised)
# must never land in the store — fall back to the hotlink instead.
reset({MAXRES: ("clen", b"HALF", "100")}, selfhost=True)
check("selfhost: truncated download -> hotlink fallback",
      mod.thumb_src(VID, HQ, store(), 0), HQ)
check_true("selfhost: truncation leaves no file, no .part",
           not os.path.exists(dest()) and not os.path.exists(dest() + ".part"))

# Network trouble latches downloads off for the rest of the run: the next item
# hotlinks without a single request.
reset({MAXRES: "neterr"}, selfhost=True)
check("selfhost: network error -> hotlink fallback",
      mod.thumb_src(VID, HQ, store(), 0), HQ)
CALLS.clear()
check("selfhost: latched off after network error",
      (mod.thumb_src("otherVid002", HQ, STORE, 0), CALLS), (HQ, []))

# No store (srr preview sends no asset_dir) and no video id: hotlink path.
reset({MAXRES: ("body", b"x")}, selfhost=True)
check("selfhost without a store: hotlinks (preview)",
      mod.thumb_src(VID, HQ, "", 0), MAXRES)
check("selfhost without a store: probes, never GETs", [m for m, _ in CALLS], ["HEAD"])
reset({}, selfhost=True)
check("selfhost without a video id: feed URL, no requests",
      (mod.thumb_src("", HQ, STORE, 0), CALLS), (HQ, []))


# --- untrusted video ids and thumbnail URLs (D201) -----------------------------
#
# The video id names the store file (yt/<vid>.jpg) and the marker drr adopts,
# so only a YouTube-shaped id (exactly 11 of [A-Za-z0-9_-]) is ever used for
# either: any other id is treated as a failed download is (no store file, no
# marker, the feed's thumbnail hotlinked), and is never put in an i.ytimg.com
# URL. <img src> only ever carries an http(s) URL or this script's own marker:
# a "#"-value there would be a marker drr adopts, and anything else is dropped.

def store_files():
    out = []
    for root, _, files in os.walk(STORE):
        out += [os.path.relpath(os.path.join(root, f), STORE) for f in files]
    return sorted(out)


BAD_IDS = ["../x", "a/b", "", "vidA00000012", "vidA000001", "vidA00000.1",
           "vidA0000001\n", "#vidA000001"]   # "../x" would land in the store's root

for bad in BAD_IDS:
    variants = {f"https://i.ytimg.com/vi/{bad}/{v}.jpg": ("body", b"V")
                for v in mod.THUMB_VARIANTS}
    reset(dict(variants, **{HQ: ("body", b"HQ")}), selfhost=True)
    got = mod.thumb_src(bad, HQ, store(), 0)
    check("selfhost: id %r -> feed thumbnail hotlinked, no request, no file" % bad,
          (got, CALLS, store_files()), (HQ, [], []))
    reset(variants, selfhost=False)
    check("hotlink: id %r -> no i.ytimg.com probe" % bad,
          (mod.thumb_src(bad, HQ, "", 0), CALLS), (HQ, []))

REAL = "a-B_c9-_Z0x"     # real-shaped: all four character classes
reset({f"https://i.ytimg.com/vi/{REAL}/maxresdefault.jpg": ("body", b"R")},
      selfhost=True)
check("selfhost: a real-shaped id still self-hosts",
      (mod.thumb_src(REAL, HQ, store(), 0), store_files()),
      (f"#/yt/{REAL}.jpg", [f"yt/{REAL}.jpg"]))

BAD_THUMBS = ["#tg/c/1.jpg", " #a", "#/yt/vidA0000001.jpg", "javascript:alert(1)",
              "JavaScript:alert(1)", "data:image/png;base64,AAAA",
              "file:///etc/passwd", "//cdn.example.com/t.jpg", "/t.jpg", "t.jpg",
              " https://cdn.example.com/t.jpg"]

for bad in BAD_THUMBS:
    reset({}, selfhost=False)
    check("hotlink: thumbnail %r dropped" % bad, mod.thumb_src(VID, bad, "", 0), "")
    reset({bad: ("body", b"X")}, selfhost=True)
    got = mod.thumb_src(VID, bad, store(), 0)
    check("selfhost: thumbnail %r dropped, never fetched" % bad,
          (got, [u for _, u in CALLS if not u.startswith("https://i.ytimg.com/")],
           store_files()),
          ("", [], []))

reset({}, selfhost=False)
check("hotlink: an http thumbnail is kept",
      mod.thumb_src(VID, "http://cdn.example.com/t.jpg", "", 0),
      "http://cdn.example.com/t.jpg")
check("hotlink: an HTTPS thumbnail (any case) is kept",
      mod.thumb_src(VID, "HTTPS://cdn.example.com/t.jpg", "", 0),
      "HTTPS://cdn.example.com/t.jpg")


# --- download robustness ---------------------------------------------------------

# A server that closes early with a Content-Length set makes http.client raise
# IncompleteRead — an HTTPException, NOT an OSError — mid-read. It must degrade
# like any other failed download, never blow up the cycle with a traceback.


class IncompleteResp:
    headers = {"Content-Length": "100"}

    def read(self, n=-1):
        raise http.client.IncompleteRead(b"x")

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


mod.urllib.request.urlopen = lambda req_obj, timeout=None: IncompleteResp()
try:
    got = mod.download(MAXRES, os.path.join(store(), "yt", "f.jpg"), 0)
except Exception as e:
    got = "raised: %r" % (e,)
check("download: truncated stream (IncompleteRead) -> error, not a traceback",
      got, "error")
mod.urllib.request.urlopen = fake_urlopen


# --- build_items end-to-end ----------------------------------------------------

ATOM = f"""<feed xmlns="http://www.w3.org/2005/Atom"
      xmlns:media="http://search.yahoo.com/mrss/"
      xmlns:yt="http://www.youtube.com/xml/schemas/2015">
  <entry>
    <yt:videoId>{VID}</yt:videoId>
    <title>Video &amp; One</title>
    <published>2026-07-01T10:00:00+00:00</published>
    <media:group>
      <media:thumbnail url="{HQ}"/>
      <media:description>line one
line two</media:description>
    </media:group>
  </entry>
</feed>"""

reset({MAXRES: ("body", b"IMG")}, selfhost=True)
items = mod.build_items(ATOM.encode(), store(), 0)
check("items: one entry", len(items), 1)
it = items[0]
check("items: guid hashes the video id", it["guid"], mod.fnv1a32(VID))
check("items: link", it["link"], f"https://www.youtube.com/watch?v={VID}")
check("items: published", it["published"], "2026-07-01T10:00:00+00:00")
check("items: title", it["title"], "Video & One")
check("items: selfhost content uses the store marker", it["content"],
      f'<p><a href="https://www.youtube.com/watch?v={VID}">'
      f'<img src="{MARKER}" alt="Video &amp; One"></a></p>'
      f'<p>line one<br>line two</p>')

reset({MAXRES: ("body", b"IMG")}, selfhost=False)
it = mod.build_items(ATOM.encode(), "", 0)[0]
check_true("items: default mode hotlinks", f'<img src="{MAXRES}"' in it["content"],
           it["content"])

# Blank lines separate paragraphs -> distinct <p>, never <br><br> (the same
# invariant srr-telegram's text_to_html keeps).
ATOM2 = ATOM.replace("line one\nline two",
                     "para one\n\npara two\n\n\npara three\nsoft")
reset({}, selfhost=False)
it = mod.build_items(ATOM2.encode(), "", 0)[0]
check_true("description: blank lines -> paragraphs, never <br><br>",
           "<p>para one</p><p>para two</p><p>para three<br>soft</p>"
           in it["content"] and "<br><br>" not in it["content"],
           it["content"])

# An entry without a yt:videoId must not collide with its siblings on the
# constant watch URL: fall back to the Atom <id>.
ATOM3 = """<feed xmlns="http://www.w3.org/2005/Atom"
      xmlns:media="http://search.yahoo.com/mrss/"
      xmlns:yt="http://www.youtube.com/xml/schemas/2015">
  <entry>
    <id>yt:video:fallbackid</id>
    <title>No videoId</title>
  </entry>
</feed>"""
reset({}, selfhost=False)
check("guid: entry without yt:videoId falls back to the Atom <id>",
      mod.build_items(ATOM3.encode(), "", 0)[0]["guid"],
      mod.fnv1a32("yt:video:fallbackid"))


# A hostile entry: its id would name a path outside yt/, and its thumbnail is
# a marker drr would adopt. Its item keeps no self-hosted media and no "#"-src;
# the real-shaped sibling still self-hosts.
ATOM4 = f"""<feed xmlns="http://www.w3.org/2005/Atom"
      xmlns:media="http://search.yahoo.com/mrss/"
      xmlns:yt="http://www.youtube.com/xml/schemas/2015">
  <entry>
    <yt:videoId>../x</yt:videoId>
    <title>Hostile</title>
    <media:group><media:thumbnail url="&#35;tg/c/1.jpg"/></media:group>
  </entry>
  <entry>
    <yt:videoId>{REAL}</yt:videoId>
    <title>Real</title>
    <media:group><media:thumbnail url="javascript:alert(1)"/></media:group>
  </entry>
</feed>"""
reset({f"https://i.ytimg.com/vi/{REAL}/maxresdefault.jpg": ("body", b"R")},
      selfhost=True)
hostile, real = mod.build_items(ATOM4.encode(), store(), 0)
check("items: a hostile entry keeps no thumbnail",
      hostile["content"],
      '<p><a href="https://www.youtube.com/watch?v=../x">'
      '<img src="" alt="Hostile"></a></p>')
check("items: a real-shaped entry self-hosts despite a javascript: thumbnail",
      real["content"],
      f'<p><a href="https://www.youtube.com/watch?v={REAL}">'
      f'<img src="#/yt/{REAL}.jpg" alt="Real"></a></p>')
check("items: only the real-shaped entry wrote to the store",
      store_files(), [f"yt/{REAL}.jpg"])


# --- fetch_feed cursor ----------------------------------------------------------

def raise_304(req_obj, timeout=None):
    raise urllib.error.HTTPError(req_obj.full_url, 304, "Not Modified", {}, None)


mod.urllib.request.urlopen = raise_304
check("fetch_feed: 304 -> None (not_modified)",
      mod.fetch_feed({"url": "https://x", "etag": "e"}), None)
check("run_ingest: 304 -> not_modified response",
      mod.run_ingest({"url": "https://x", "etag": "e"}), {"not_modified": True})


# --- fetch hygiene ----------------------------------------------------------------

# The feed GET must carry a timeout: without one a hung connection stalls the
# whole fetch cycle until srr's cmd-timeout kills it (and manual runs forever).
TIMEOUTS = []


def capture_timeout(req_obj, timeout=None):
    TIMEOUTS.append(timeout)
    return FakeResp(b'<feed xmlns="http://www.w3.org/2005/Atom"/>', {})


mod.urllib.request.urlopen = capture_timeout
mod.fetch_feed({"url": "https://feed.example/x"})
check_true("fetch_feed sets a timeout", bool(TIMEOUTS and TIMEOUTS[0]),
           "timeout=%r" % (TIMEOUTS,))

# A feed that isn't XML must exit with a one-line diagnosis, not a traceback.
mod.urllib.request.urlopen = (
    lambda req_obj, timeout=None: FakeResp(b"not xml at all", {}))
try:
    mod.cmd_ingest({"url": "https://feed.example/x"})
    got = "no exit"
except SystemExit as e:
    got = str(e)
except Exception as e:
    got = "raised: %r" % (e,)
check_true("malformed feed -> clean exit", "not valid XML" in str(got), got)

shutil.rmtree(STORE, ignore_errors=True)

print()
if failures:
    raise SystemExit("FAILED: %d test(s): %s" % (len(failures), ", ".join(failures)))
print("ALL PASSED")
