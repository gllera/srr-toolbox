"""Unit tests for srr-devto: state, URL check, listing URL, selection, item.

Run in the repo's uv project venv (the markers check parses with html5lib):
    uv run tests/test_devto_select.py
"""
import importlib.machinery
import importlib.util
import os
import re

import html5lib

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(HERE, "..", "bin", "srr-devto")

loader = importlib.machinery.SourceFileLoader("srr_devto", SCRIPT)
spec = importlib.util.spec_from_loader("srr_devto", loader)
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


TODAY = 20000

check("state: empty etag", mod.parse_state("", TODAY), {})
check("state: pruned",
      mod.parse_state(mod.encode_state({5: TODAY, 6: TODAY - 40}), TODAY), {5: TODAY})
check("state: kept at the edge", mod.parse_state(mod.encode_state({7: TODAY - 31}), TODAY),
      {7: TODAY - 31})
check("state: old id kept when in keep",
      mod.parse_state(mod.encode_state({5: TODAY, 6: TODAY - 40, 8: TODAY - 40}), TODAY, {6}),
      {5: TODAY, 6: TODAY - 40})
check("state: another strategy's watermark", mod.parse_state("2026-10-01T00:00:00Z", TODAY), {})
check("state: garbage", mod.parse_state("{bad", TODAY), {})
check("state: wrong shape", mod.parse_state('{"v":2,"sent":{}}', TODAY), {})
check("state: wrong shape, list", mod.parse_state("[1]", TODAY), {})
check("encode: sorted, compact", mod.encode_state({10: 3, 2: 4}), '{"sent":{"10":3,"2":4},"v":1}')

for u in ("https://dev.to", "https://dev.to/"):
    try:
        mod.check_url(u)
        check("url ok " + u, True, True)
    except ValueError as e:
        check("url ok " + u, str(e), "")
for u in ("https://dev.to/t/python", "https://example.com/"):
    try:
        mod.check_url(u)
        check("url refused " + u, "accepted", "refused")
    except ValueError as e:
        check("url refused " + u, str(e), f"the feed URL must be https://dev.to/ (got {u})")

check("list_url", mod.list_url(500), "https://dev.to/api/articles?top=30&per_page=500")


def art(i, lang="en", **kw):
    d = {"id": i, "title": f"T{i}", "url": f"https://dev.to/x/{i}", "language": lang}
    d.update(kw)
    return d


arts = [art(3), art(1, "es"), art(2, None), art(4), {"id": 5, "title": "t", "url": "u"}, art(6)]
check("select: all, in order", [a["id"] for a in mod.select(arts, {}, None)], [3, 1, 2, 4, 5, 6])
check("select: sent skipped", [a["id"] for a in mod.select(arts, {3: 1, 6: 1}, None)], [1, 2, 4, 5])
check("select: lang en", [a["id"] for a in mod.select(arts, {}, {"en"})], [3, 4, 6])
check("select: lang en+es", [a["id"] for a in mod.select(arts, {}, {"en", "es"})], [3, 1, 4, 6])

it = mod.build_item({"id": 42, "title": "Hello", "url": "https://dev.to/a/hello",
                     "cover_image": "https://example.com/c.png?a=1&b=2",
                     "body_html": "<p>Body</p>", "language": "en",
                     "published_at": "2026-10-01T00:00:00Z"})
check("item: guid", it["guid"], mod.fnv1a32("dev.to/42"))
check("item: link", it["link"], "https://dev.to/a/hello")
check("item: title", it["title"], "Hello")
check("item: published null", it["published"], None)
check("item: lang", it["lang"], "en")
check("item: content", it["content"],
      '<p><img src="https://example.com/c.png?a=1&amp;b=2" alt=""></p><p>Body</p>')
it = mod.build_item({"id": 1, "title": "x", "url": "u", "cover_image": None, "body_html": "<p>B</p>"})
check("item: no cover", it["content"], "<p>B</p>")
check_true("item: no lang key", "lang" not in it, str(it))

# ---- asset markers (drr D201)
#
# drr takes every "#"-value in an img, video or audio src, a video poster or
# an a href of an ingest's item for the command's claim on a file in its
# asset cache, which it uploads into the article and then deletes. An
# article's HTML is dev.to's, not srr-devto's, so no such value may reach
# the item: a copied "#tg/chan/1.jpg" would take another feed's media.

WALKED = {"img": ("src",), "video": ("src", "poster"), "audio": ("src",), "a": ("href",)}
# A walked name, "=", then, past spaces and a quote, "#" or a character
# reference that decodes to it (a numeric one needs no ";" in a value).
RAW_MARKER_RE = re.compile(
    r"""(?:src|href|poster)\s*(=)\s*["']?\s*"""
    r"""(?:#|&#0*35(?![0-9])|&#x0*23(?![0-9a-f])|&num;)""", re.I)


def drr_markers(content):
    """The values drr reads as asset markers in content: its parse (HTML5,
    inside <body>, scripting on), the attributes it walks (by local name, so
    an SVG <a xlink:href> too), a value that starts with "#". Then, parser-
    independent, "raw: ..." for every marker shape left in the raw text but
    those values written name="<value>": html5lib is not drr's parser, and a
    value only drr's parser reads is still one (an <img> in a <select>)."""
    doc = html5lib.parse("<!DOCTYPE html><body>" + content, treebuilder="etree",
                         namespaceHTMLElements=False, scripting=True)
    found = []
    for el in doc.find("body").iter():
        if isinstance(el.tag, str):
            names = WALKED.get(el.tag.rsplit("}", 1)[-1], ())
            found += [v for k, v in el.attrib.items()
                      if k.rsplit("}", 1)[-1] in names and v.startswith("#")]
    return found + ["raw: " + content[m.start():m.end() + 16]
                    for m in RAW_MARKER_RE.finditer(content)
                    if not any(content.startswith('="%s"' % v, m.start(1)) for v in found)]


def body(html_):
    return mod.build_item({"id": 2, "title": "t", "url": "u", "body_html": html_})["content"]


check("markers: an in-page anchor loses its href, keeps its text",
      body('<h2><a name="intro" href="#intro">Intro</a></h2>'),
      '<h2><a name="intro">Intro</a></h2>')
check("markers: a planted cache path", body('<p><img src="#tg/c/1.jpg" alt="x"></p>'),
      '<p><img alt="x"></p>')
check("markers: past leading spaces", body('<img src=" #a">'), "<img>")
check("markers: a video poster, its src kept",
      body('<video poster="#p.jpg" src="https://example.com/v.mp4"></video>'),
      '<video src="https://example.com/v.mp4"></video>')
check("markers: HTML-encoded", body('<audio src="&#35;a"></audio>'), "<audio></audio>")
for name, hostile in [
    ("named reference, unquoted", "<a href=&num;b>b</a>"),
    ("hex reference", '<img src="&#x23;h">'),
    ("an SVG link", '<svg><a xlink:href="#x"><text>t</text></a></svg>'),
    ("<image>, which parses as <img>", '<image src="#y">'),
    ("inside <template>", '<template><img src="#t"></template>'),
    # Scripting on, as drr parses: <noscript> is raw text, so the comment
    # does not hide the <img> after it.
    ("after a <noscript> that looks like a comment",
     '<noscript><!--</noscript><img src="#n">-->'),
    # Text in an SVG <style> is written back unescaped, so once the anchor's
    # href is gone the serialization parses into an <img>: the next parse
    # removes it.
    ("an <img> an SVG <style>'s text turns into",
     '<a href="#k">k</a><svg><style>&lt;img src="#s"&gt;</style></svg>'),
    ("a link a table fosters out", '<table><a href="#tb">x</a><tr><td>c</td></tr></table>'),
    # html5lib wrote the text of a foreign <style> (or <script>, <noscript>)
    # back raw, and read the result under the old <select> rules, which drop
    # the <img>; drr's parser keeps it.
    ('escaped markup an SVG <style> writes back into a <select>',
     '<svg><style>&lt;/style&gt;&lt;/svg&gt;&lt;select&gt;&lt;img src=#tg/c/1.jpg&gt;</style></svg>'),
    ('escaped markup a MathML <style> writes back into a <select>',
     '<math><style>&lt;/style&gt;&lt;/math&gt;&lt;select&gt;&lt;a href=#tg/c/1.jpg&gt;x&lt;/a&gt;</style></math>'),
    ('escaped markup an SVG <noscript> writes back into a <select>',
     '<svg><noscript>&lt;/noscript&gt;&lt;/svg&gt;&lt;select&gt;&lt;img src=#tg/c/1.jpg&gt;</noscript></svg>'),
]:
    got = body(hostile)
    check("markers: none from " + name, drr_markers(got), [])
for where, hostile in [
        ("an SVG <style>",
         "<svg><style>&lt;/style&gt;&lt;/svg&gt;&lt;select&gt;&lt;img src=#x&gt;</style></svg>"),
        ("a MathML <script>",
         "<math><script>&lt;/script&gt;&lt;/math&gt;&lt;select&gt;&lt;a href=#x&gt;</script></math>")]:
    check_true("markers: escaped markup in %s stays text" % where,
               "<select" not in body(hostile), body(hostile))
check_true("markers: none past leading spaces either",
           "#" not in body('<img src="\t #a"><a href="  #b">b</a>'))
check("markers: a link a table fosters out keeps its text",
      body('<table><a href="#tb">x</a><tr><td>c</td></tr></table>'),
      "<a>x</a><table><tbody><tr><td>c</td></tr></tbody></table>")
# drr's parser keeps an <img> inside a <select>'s <option>, html5lib drops
# it: only what html5lib saw is written back, so the value never reaches drr.
check_true("markers: none from an element only another parser sees",
           "#sel" not in body('<a href="#k">k</a><select><option><img src="#sel"></select>'))
it = mod.build_item({"id": 3, "title": "t", "url": "u", "cover_image": "#tg/c/1.jpg",
                     "body_html": "<p>B</p>"})
check("markers: none from the cover", drr_markers(it["content"]), [])

KEPT = ('<p><a href="https://example.com/a#frag">a</a> <a href="/rel/page">b</a> '
        '<a href="page.html#frag">c</a> <a href="?q=%23tag">d</a></p>'
        '<img src="https://example.com/i.png"><img src="img/b.png">')
check("markers: absolute and relative URLs are kept, untouched", body(KEPT), KEPT)
check("markers: HTML without a marker's shape is untouched",
      body("<p id='#x' data-x=\"#y\">#tag &amp; <a href='https://example.com/'>x</a></p>"),
      "<p id='#x' data-x=\"#y\">#tag &amp; <a href='https://example.com/'>x</a></p>")
# A #-value in an attribute drr does not walk keeps its value, but its "="
# is defused with every other shape: the raw text cannot say whose it is.
check("markers: a #-value drr does not walk keeps its value, its \"=\" defused",
      body('<a href="#k">k</a><div data-src="#y"><source src="#s"></div>'),
      '<a>k</a><div data-src&#61;"#y"><source src&#61;"#s"></div>')
check("markers: a shape in text reads the same, its \"=\" written &#61;",
      body('<a href="#k">k</a><pre><code>&lt;a href="#top"&gt;</code></pre>'),
      '<a>k</a><pre><code>&lt;a href&#61;"#top"&gt;</code></pre>')

print()
if failures:
    raise SystemExit("FAILED: %d test(s): %s" % (len(failures), ", ".join(failures)))
print("ALL PASSED")
