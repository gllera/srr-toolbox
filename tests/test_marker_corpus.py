"""The asset-marker corpus (tests/fixture_markers.json) through every script
that copies third-party HTML into what drr reads: srr-devto (an article),
srr-gtproxy (a proxied page), srr-x (a description, with a self-hosted image
of its own) and srr-telegram (a web post's text).

drr (its D201) takes every "#"-value in an img, video or audio src, a video
poster or an a href for the command's claim on a file in its asset cache,
which it uploads into the article and then deletes, so a copied one would
take another feed's media. Every output gets two checks:

  raw     parser-independent: the raw text holds no walked name, "=" and a
          "#" (or a character reference to one) but the script's own
          markers, written name="<marker>". The checker's parser is not
          drr's, and a parse differential is how values got through before
          (round 3: an <img> in a <select>, which html5lib drops and drr's
          parser keeps).
  parsed  html5lib's read of the attributes drr walks: nothing but the
          script's own markers.

Run in the repo's uv project venv:
    uv run tests/test_marker_corpus.py
"""
import importlib.machinery
import importlib.util
import itertools
import json
import os
import re
import shutil
import signal
import tempfile
import time
import urllib.error

import html5lib

HERE = os.path.dirname(os.path.abspath(__file__))


def load(name):
    loader = importlib.machinery.SourceFileLoader(
        name.replace("-", "_"), os.path.join(HERE, "..", "bin", name))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


failures = []


def check(name, got, want):
    ok = got == want
    print(("PASS" if ok else "FAIL"), name)
    if not ok:
        print("   want:", repr(want))
        print("   got :", repr(got)[:2000])
        failures.append(name)


# A walked name, "=", then, past spaces and a quote, "#" or a character
# reference that decodes to it (a numeric one needs no ";" in a value).
RAW_MARKER_RE = re.compile(
    r"""(?:src|href|poster)\s*(=)\s*["']?\s*"""
    r"""(?:#|&#0*35(?![0-9])|&#x0*23(?![0-9a-f])|&num;)""", re.I)
WALKED = {"img": ("src",), "video": ("src", "poster"), "audio": ("src",), "a": ("href",)}


def raw_markers(content, own=()):
    return [content[max(0, m.start() - 12):m.end() + 16]
            for m in RAW_MARKER_RE.finditer(content)
            if not any(content.startswith('="%s"' % o, m.start(1)) for o in own)]


def parsed_markers(content):
    doc = html5lib.parse("<!DOCTYPE html><body>" + content, treebuilder="etree",
                         namespaceHTMLElements=False, scripting=True)
    found = []
    for el in doc.find("body").iter():
        if isinstance(el.tag, str):
            names = WALKED.get(el.tag.rsplit("}", 1)[-1], ())
            found += [v for k, v in el.attrib.items()
                      if k.rsplit("}", 1)[-1] in names and v.startswith("#")]
    return found


# The oracle itself: what it must catch, and what it must let through.
check("oracle: catches every spelling of a marker shape",
      [len(raw_markers(s)) for s in [
          '<img src="#a">', "<img src=#a>", "<a href='#a'>", '<video poster = " #a">',
          '<img SRC="&#35;a">', '<img src="&#0035;a">', '<img src="&#35a">',
          '<img src="&#x23;a">', '<img src="&#X0023;a">', '<img src="&#x23/a">',
          '<a href="&num;a">', "<p>text: src=#a</p>", "<!-- href=#a -->"]],
      [1] * 13)
check("oracle: lets through what is no marker, and the script's own",
      [raw_markers(s, ("#/x/1.jpg",)) for s in [
          '<a href="https://example.com/a#b">', '<img src="&#350;a">', '<img src="&#x234;a">',
          '<a href&#61;"#a">', '<a href="&number;">', '<img src="#/x/1.jpg">']],
      [[]] * 6)

with open(os.path.join(HERE, "fixture_markers.json"), encoding="utf-8") as fh:
    CORPUS = {k: v for k, v in json.load(fh).items() if not k.startswith("_")}
check("corpus: every section is there",
      {k: len(v) for k, v in CORPUS.items()},
      {"round1": 78, "review": 96, "own": 24, "select": 60})


def no_network(req_obj, timeout=None):
    raise urllib.error.URLError("no network in this test")


# --- the scripts --------------------------------------------------------------

devto = load("srr-devto")
gtproxy = load("srr-gtproxy")
srrx = load("srr-x")
tg = load("srr-telegram")

STORE = tempfile.mkdtemp(prefix="srr-markers-test-")
PIC = "https://example.com/media/AAAA.jpg"
X_OWN = "#/" + srrx.asset_rel(PIC)
os.makedirs(os.path.join(STORE, "x"))
with open(os.path.join(STORE, srrx.asset_rel(PIC)), "wb") as fh:
    fh.write(b"IMG")                          # cached: self-hosting asks nothing
srrx.SELFHOST = True
srrx.resolving = False                        # no syndication lookups
srrx.urllib.request.urlopen = no_network


def run_gtproxy(c):
    try:
        return gtproxy.clean("<!DOCTYPE html><html><head><title>T</title></head>"
                             "<body><p>text</p>" + c + "</body></html>") or ""
    except ValueError:
        return ""                             # the step keeps the teaser


def run_telegram(c):
    soup = tg.BeautifulSoup('<div class="tgme_widget_message_text">' + c + "</div>",
                            "html.parser")
    return tg.widget_text_html(soup.div)


SCRIPTS = {
    "srr-devto": (devto.strip_markers, ()),
    "srr-gtproxy": (run_gtproxy, ()),
    "srr-x": (lambda c: srrx.build_content('<p><img src="%s"></p>' % PIC + c, "nitter.example.com",
                                           "", False, "", STORE, 0), (X_OWN,)),
    "srr-telegram": (run_telegram, ()),
}
NOT_OURS = "#/x/00000000.jpg"     # a marker shape that is no script's own

for script, (run, own) in SCRIPTS.items():
    for section, cases in CORPUS.items():
        raw, parsed = [], []
        for i, c in enumerate(cases):
            out = run(c.replace("@OWN@", own[0] if own else NOT_OURS))
            if raw_markers(out, own):
                raw.append((i, raw_markers(out, own)))
            if [v for v in parsed_markers(out) if v not in own]:
                parsed.append((i, parsed_markers(out)))
        check("%s, %s (%d): no marker in the raw text" % (script, section, len(cases)), raw, [])
        check("%s, %s (%d): no marker in a parse" % (script, section, len(cases)), parsed, [])

check("srr-x: its own marker still reaches the item",
      parsed_markers(srrx.build_content('<p><img src="%s"></p>' % PIC, "nitter.example.com", "",
                                        False, "", STORE, 0)), [X_OWN])


# --- linear time ---------------------------------------------------------------
#
# The marker regexes read the whole raw text, a page of up to 8 MB in
# srr-gtproxy. A walked name and "=" before a long run of spaces that never
# reaches a "#" must cost time linear in the run: "\s*["']?\s*" split it
# between its two "\s*" every way first, quadratic (40,000 spaces took ~4 s).

LIMIT = 1.0       # seconds; linear is a few milliseconds
WS = " " * 200_000
MIXED = " \t\n\r\f\v\xa0\u3000" * 25_000      # spaces of several kinds, all \s
HOSTILE = {}
for name in ("src", "href", "poster", "SRC"):
    HOSTILE[name + "=, spaces"] = "<p>%s=%sx</p>" % (name, WS)
    HOSTILE[name + '=", spaces'] = '<p>%s="%sx</p>' % (name, WS)
    HOSTILE[name + "=, spaces, ', spaces"] = "<p>%s=%s'%sx</p>" % (name, WS, WS)
HOSTILE["src, mixed spaces, =, mixed spaces"] = "<p>src%s=%sx</p>" % (MIXED, MIXED)
HOSTILE["src=, mixed spaces, \", mixed spaces"] = '<p>src=%s"%sx</p>' % (MIXED, MIXED)
MARKED = '<p><img src="#a"></p>'      # a marker first: the parse, then the defuse, runs


def on_alarm(signum, frame):
    raise TimeoutError


signal.signal(signal.SIGALRM, on_alarm)


def slow(fn, prefix=""):
    """The HOSTILE cases fn(prefix + case) takes LIMIT or more over, as
    "label: seconds". The alarm cuts one short at LIMIT: CPython's re checks
    for signals as it runs, so the old regexes' minutes are not waited out."""
    out = []
    for label, case in HOSTILE.items():
        start = time.perf_counter()
        signal.setitimer(signal.ITIMER_REAL, LIMIT)
        try:
            fn(prefix + case)
            signal.setitimer(signal.ITIMER_REAL, 0)
        except TimeoutError:
            pass
        took = time.perf_counter() - start
        if took >= LIMIT:
            out.append("%s: %.2fs" % (label, took))
    return out


for script, mod, own in (("srr-devto", devto, None), ("srr-gtproxy", gtproxy, None),
                         ("srr-x", srrx, frozenset({X_OWN}))):
    args = () if own is None else (own,)
    check("%s: MARKER_SHAPE_RE in linear time" % script,
          slow(mod.MARKER_SHAPE_RE.search), [])
    check("%s: MARKER_SHAPE_RE in linear time, through strip_markers" % script,
          slow(lambda c: mod.strip_markers(c, *args)), [])
    check("%s: RAW_MARKER_RE in linear time" % script,
          slow(mod.RAW_MARKER_RE.search), [])
    check("%s: RAW_MARKER_RE in linear time, through defuse_markers" % script,
          slow(lambda c: mod.defuse_markers(c, *args)), [])
    check("%s: RAW_MARKER_RE in linear time, through strip_markers after a marker" % script,
          slow(lambda c: mod.strip_markers(c, *args), MARKED), [])
check("srr-gtproxy: both in linear time, through the whole step (clean)",
      slow(run_gtproxy, MARKED), [])
check("srr-telegram: RAW_MARKER_RE in linear time", slow(tg.RAW_MARKER_RE.search), [])
check("srr-telegram: RAW_MARKER_RE in linear time, through defuse_markers",
      slow(tg.defuse_markers), [])


# --- the same matches ----------------------------------------------------------
#
# The linear regexes match exactly what the quadratic ones did: every match,
# at the same place, its "=" (group 1) included. Checked over the corpus and
# every string of a walked name and up to five pieces after it.

OLD_SHAPE_RE = re.compile(r"""(?:src|href|poster)\s*=\s*["']?\s*[#&]""", re.I)
OLD_RAW_RE = re.compile(r"""(?:src|href|poster)\s*(=)\s*["']?\s*"""
                        r"""(?:#|&#0*35(?![0-9])|&#x0*23(?![0-9a-f])|&num;)""", re.I)
PIECES = [" ", "\t\xa0", '"', "'", "=", "#", "&#35;", "&", "x"]
SAMPLES = [c for cases in CORPUS.values() for c in cases] + [
    name + "".join(tail) for name in ("src", "HREF", "poster")
    for k in range(6) for tail in itertools.product(PIECES, repeat=k)]


def matches(rx, s):
    return [(m.span(), m.regs[1:]) for m in rx.finditer(s)]


def differ(old, new):
    """The SAMPLES old and new match differently, the first three."""
    out = []
    for s in SAMPLES:
        if matches(old, s) != matches(new, s):
            out.append((s, matches(old, s), matches(new, s)))
            if len(out) == 3:
                break
    return out


DIFFER = {}       # (pattern, flags) -> differ's answer; the scripts share them
for script, mod in (("srr-devto", devto), ("srr-gtproxy", gtproxy), ("srr-x", srrx),
                    ("srr-telegram", tg)):
    for attr, old in (("MARKER_SHAPE_RE", OLD_SHAPE_RE), ("RAW_MARKER_RE", OLD_RAW_RE)):
        new = getattr(mod, attr, None)
        if new is None:                       # srr-telegram only defuses
            continue
        key = (new.pattern, new.flags)
        if key not in DIFFER:
            DIFFER[key] = differ(old, new)
        check("%s: %s matches what it did (%d samples)" % (script, attr, len(SAMPLES)),
              DIFFER[key], [])

shutil.rmtree(STORE, ignore_errors=True)

print()
if failures:
    raise SystemExit("FAILED: %d test(s): %s" % (len(failures), ", ".join(failures)))
print("ALL PASSED")
