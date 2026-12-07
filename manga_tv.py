#!/usr/bin/env python3
"""Lightweight manga reader for TV browsers (LG webOS).

Usage:  python manga_tv.py "D:\\Manga"
Then open the printed address in the TV's web browser.
Reads image folders, .cbz/.zip files and MangaDex (needs internet).
Pillow is optional (resizes big local pages).
"""
import html, io, json, os, re, socket, sys, threading, time, zipfile
from functools import lru_cache
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, urlencode, urlparse
from urllib.request import Request, urlopen

try:
    from PIL import Image
except ImportError:
    Image = None

IMG = (".jpg", ".jpeg", ".png", ".gif", ".webp")
ARC = (".cbz", ".zip")
MAX_W, SLICE_H = 1600, 1800
ROOT = ""
CLOUD = "PORT" in os.environ             # set by hosts such as Render
KEY = os.environ.get("KEY", "")          # password for the hosted copy


def natural(s):
    return [(0, int(t), "") if t.isdecimal() else (1, 0, t.lower())
            for t in re.split(r"(\d+)", s) if t]


def safe(rel):
    path = os.path.realpath(os.path.join(ROOT, rel))
    if os.path.commonpath([ROOT, path]) != ROOT:
        raise FileNotFoundError(rel)
    return path


def entries(rel):
    """Sub-folders and archives inside a folder."""
    base = safe(rel)
    names = [n for n in os.listdir(base) if not n.startswith(".")
             and (os.path.isdir(os.path.join(base, n)) or n.lower().endswith(ARC))]
    return sorted(names, key=natural)


def pages(rel):
    path = safe(rel)
    if os.path.isdir(path):
        names = os.listdir(path)
    else:
        with zipfile.ZipFile(path) as z:
            names = z.namelist()
    return sorted((n for n in names if n.lower().endswith(IMG)
                   and not os.path.basename(n).startswith(".")
                   and "__MACOSX" not in n), key=natural)


def raw(rel, name):
    path = safe(rel)
    if os.path.isdir(path):
        with open(safe(os.path.join(rel, name)), "rb") as f:
            return f.read()
    with zipfile.ZipFile(path) as z:
        return z.read(name)


def slices(rel, name):
    """Very tall pages (webtoons) are cut up so the TV never decodes a huge image."""
    if not Image or name.lower().endswith(".gif"):
        return 1
    try:
        w, h = Image.open(io.BytesIO(raw(rel, name))).size
    except Exception:
        return 1
    h = h * min(w, MAX_W) // w
    return -(-h // SLICE_H) if h > SLICE_H * 2 else 1


@lru_cache(maxsize=32)
def picture(rel, index, part, total):
    name = pages(rel)[index]
    data = raw(rel, name)
    ext = os.path.splitext(name)[1].lower().lstrip(".")
    kind = "image/" + ("jpeg" if ext == "jpg" else ext)
    if not Image or ext == "gif":
        return data, kind
    try:
        im = Image.open(io.BytesIO(data))
        if total == 1 and im.width <= MAX_W and ext in ("jpg", "jpeg", "png"):
            return data, kind
        im = im.convert("RGB")
        if im.width > MAX_W:
            im = im.resize((MAX_W, im.height * MAX_W // im.width), Image.LANCZOS)
        if total > 1:
            im = im.crop((0, im.height * part // total,
                          im.width, im.height * (part + 1) // total))
        out = io.BytesIO()
        im.save(out, "JPEG", quality=85)
        return out.getvalue(), "image/jpeg"
    except Exception:
        return data, kind


# ---------- MangaDex source (https://api.mangadex.org/docs/) ----------
API = "https://api.mangadex.org"
LANG = "en"
AGENT = "MangaTV/1.0 (personal reader)"
ID = re.compile(r"^[0-9a-f-]{36}$")


def fetch(address):
    with urlopen(Request(address, headers={"User-Agent": AGENT}), timeout=20) as r:
        return r.read()


def api(path, params=()):
    return json.loads(fetch(API + path + ("?" + urlencode(params) if params else "")))


def check(i):
    if not ID.match(i):
        raise ValueError(i)
    return i


def pick(d):
    return (d or {}).get(LANG) or next(iter((d or {}).values()), "")


def md_search(q):
    params = [("limit", 20), ("includes[]", "cover_art"),
              ("availableTranslatedLanguage[]", LANG), ("hasAvailableChapters", "true"),
              ("contentRating[]", "safe"), ("contentRating[]", "suggestive")]
    params += ([("title", q), ("order[relevance]", "desc")] if q
               else [("order[followedCount]", "desc")])
    rows = ""
    for m in api("/manga", params)["data"]:
        cover = next((r["attributes"]["fileName"] for r in m["relationships"]
                      if r["type"] == "cover_art" and r.get("attributes")), "")
        pic = ('<img src="/md/cover?m=%s&amp;f=%s" alt="">' % (m["id"], quote(cover))
               if cover else "")
        rows += '<a class="m" href="/md/title?m=%s">%s%s</a>' % (
            m["id"], pic, html.escape(pick(m["attributes"]["title"])))
    form = ('<form action="/md"><input name="q" placeholder="Search MangaDex" value="%s">'
            '</form>' % html.escape(q))
    return page("MangaDex", ("" if CLOUD else '<a href="/">.. Back</a>') + form
                + (rows or "<h1>Nothing found</h1>"))


@lru_cache(maxsize=16)
def md_feed(mid, stamp):
    """One entry per chapter number. stamp makes the cache expire."""
    found, seen, offset = [], set(), 0
    while True:
        res = api("/manga/%s/feed" % mid, [
            ("limit", 500), ("offset", offset), ("translatedLanguage[]", LANG),
            ("order[volume]", "asc"), ("order[chapter]", "asc"),
            ("includes[]", "scanlation_group"), ("includeExternalUrl", 0),
            ("contentRating[]", "safe"), ("contentRating[]", "suggestive")])
        for c in res["data"]:
            a = c["attributes"]
            number = a.get("chapter") or c["id"]
            if a.get("externalUrl") or not a.get("pages") or number in seen:
                continue
            seen.add(number)
            group = ", ".join(r["attributes"]["name"] for r in c["relationships"]
                              if r["type"] == "scanlation_group" and r.get("attributes"))
            label = "Chapter " + a["chapter"] if a.get("chapter") else "Oneshot"
            if a.get("title"):
                label += " - " + a["title"]
            found.append((c["id"], label, group or "No group"))
        offset += 500
        if offset >= res["total"]:
            break
    found.sort(key=lambda c: natural(c[1].split(" - ")[0]))
    return tuple(found)


def chapters(mid):
    return md_feed(check(mid), int(time.time() // 600))


def md_title(mid):
    rows = "".join('<a href="/md/read?m=%s&amp;c=%s">%s <small>[%s]</small></a>'
                   % (mid, c, html.escape(label), html.escape(group))
                   for c, label, group in chapters(mid))
    return page("Chapters", '<a href="/md">.. Back</a>' + (
        rows or "<h1>No readable English chapters on MangaDex</h1>"))


@lru_cache(maxsize=8)
def at_home(cid, stamp):
    res = api("/at-home/server/" + cid)
    ch = res["chapter"]
    folder, files = (("data-saver", ch["dataSaver"]) if ch.get("dataSaver")
                     else ("data", ch["data"]))
    return tuple("%s/%s/%s/%s" % (res["baseUrl"], folder, ch["hash"], f) for f in files)


def images(cid):
    return at_home(check(cid), int(time.time() // 600))


def report(address, ok, size, started):
    """MangaDex asks readers to report how its volunteer image servers perform."""
    if urlparse(address).hostname.endswith("mangadex.org"):
        return
    body = json.dumps({"url": address, "success": ok, "bytes": size, "cached": False,
                       "duration": int((time.time() - started) * 1000)}).encode()

    def post():
        try:
            urlopen(Request("https://api.mangadex.network/report", body,
                            {"User-Agent": AGENT, "Content-Type": "application/json"}),
                    timeout=10).close()
        except OSError:
            pass
    threading.Thread(target=post, daemon=True).start()


@lru_cache(maxsize=24)
def md_image(cid, index):
    address = images(cid)[index]
    started = time.time()
    try:
        data = fetch(address)
    except OSError:
        report(address, False, 0, started)
        at_home.cache_clear()  # ask for a different image server next try
        address = images(cid)[index]
        data = fetch(address)
    else:
        report(address, True, len(data), started)
    return data, "image/png" if address.endswith(".png") else "image/jpeg"


def md_reader(mid, cid, last):
    ids = [c[0] for c in chapters(mid)]
    at = ids.index(cid) if cid in ids else -1
    link = "/md/read?m=%s&c=%s"
    back = "/md/title?m=" + mid
    after = link % (mid, ids[at + 1]) if 0 <= at < len(ids) - 1 else back
    before = link % (mid, ids[at - 1]) + "&last=1" if at > 0 else ""
    return show_reader(["/md/img?c=%s&i=%d" % (cid, i) for i in range(len(images(cid)))],
                       "pg:md:" + cid, after, before, last)


def url(rel, extra=""):
    return "/?p=" + quote(rel) + extra


STYLE = """<!doctype html><meta charset="utf-8"><title>Manga TV</title><style>
body{margin:0;background:#000;color:#eee;font:32px sans-serif}
h1{font-size:40px;margin:30px 40px}
a{display:block;margin:10px 40px;padding:18px 24px;background:#1c1c1c;color:#eee;
text-decoration:none;border:4px solid #1c1c1c;border-radius:8px}
a:focus,a:hover,input:focus{border-color:#fc0;outline:0}
input{display:block;box-sizing:border-box;width:calc(100% - 80px);margin:10px 40px;padding:18px;
font:inherit;background:#fff;color:#000;border:4px solid #fff}
.m img{width:80px;height:114px;vertical-align:middle;margin-right:24px}
footer{margin:30px 40px;font-size:22px;color:#888}
</style>"""


def library(rel):
    links = []
    if rel:
        links.append(('.. Back', url(os.path.dirname(rel))))
    for n in entries(rel):
        links.append((os.path.splitext(n)[0] if n.lower().endswith(ARC) else n,
                      url(os.path.join(rel, n))))
    body = "".join('<a href="%s">%s</a>' % (html.escape(u), html.escape(t))
                   for t, u in links)
    if not rel:
        body = '<a href="/md">MangaDex (online)</a>' + body
    return page(os.path.basename(rel) or "Library", body)


def page(title, body):
    return STYLE + """<h1>%s</h1>%s
<footer>Online manga from MangaDex. Translations belong to the credited groups.</footer><script>
var a=document.querySelectorAll('a,input'),i=0;if(a.length){a[0].focus()}
document.onkeydown=function(e){var k=e.keyCode;if(k!=38&&k!=40)return;
i=Array.prototype.indexOf.call(a,document.activeElement);
i=Math.max(0,Math.min(a.length-1,i+(k==40?1:-1)));a[i].focus();e.preventDefault()}
</script>""" % (html.escape(title), body)


READER = """<style>
#p{display:block;margin:0 auto}
#s{position:fixed;right:10px;bottom:8px;background:#000;padding:4px 12px;font-size:24px}
</style><img id="p" alt=""><div id="s"></div><script>
var D=__DATA__,img=document.getElementById('p'),info=document.getElementById('s');
var next=new Image(),n=0,timer;
function get(k){try{return localStorage.getItem(k)}catch(e){return null}}
function put(k,v){try{localStorage.setItem(k,v)}catch(e){}}
var wide=get('wide')=='1', rtl=get('rtl')!='0';
function fit(){var w=window.innerWidth,h=window.innerHeight;
 var full=wide||img.naturalHeight>img.naturalWidth*2.5;
 img.style.width=full?Math.round(w*0.7)+'px':'auto';
 img.style.height=full?'auto':h+'px';
 img.style.maxWidth=w+'px'}
function say(t){info.innerHTML=t;info.style.display='block';clearTimeout(timer);
 timer=setTimeout(function(){info.style.display='none'},2000)}
function show(i){n=i;img.src=D.pages[n];window.scrollTo(0,0);put(D.key,n);
 if(D.pages[n+1])next.src=D.pages[n+1];say((n+1)+' / '+D.pages.length)}
function go(d){var i=n+d;
 if(i>=D.pages.length){put(D.key,0);location.replace(D.after)}
 else if(i<0){if(D.before)location.replace(D.before)}
 else show(i)}
function down(){var h=window.innerHeight;
 if(window.pageYOffset+h<document.body.scrollHeight-5)window.scrollBy(0,h*0.8);else go(1)}
function up(){if(window.pageYOffset>0)window.scrollBy(0,-window.innerHeight*0.8);else go(-1)}
document.onkeydown=function(e){var k=e.keyCode;
 if(k==37)go(rtl?1:-1);
 else if(k==39)go(rtl?-1:1);
 else if(k==40)down();
 else if(k==38)up();
 else if(k==13){wide=!wide;put('wide',wide?'1':'0');fit();say(wide?'Fit width':'Fit screen')}
 else if(k==48){rtl=!rtl;put('rtl',rtl?'1':'0');say(rtl?'Right to left':'Left to right')}
 else return;
 e.preventDefault()};
img.onclick=function(e){var left=e.clientX<window.innerWidth/2;go(left==rtl?1:-1)};
window.onresize=fit;img.onload=fit;fit();
var start=D.last?D.pages.length-1:parseInt(get(D.key),10)||0;
show(Math.min(start,D.pages.length-1));
</script>"""


def reader(rel, last):
    srcs = []
    for i, name in enumerate(pages(rel)):
        total = slices(rel, name)
        srcs += ["/img?p=%s&i=%d&s=%d&t=%d" % (quote(rel), i, s, total)
                 for s in range(total)]
    if not srcs:
        return library(rel)
    parent = os.path.dirname(rel)
    sibs = entries(parent) if rel else []
    name = os.path.basename(rel)
    at = sibs.index(name) if name in sibs else -1
    after = url(os.path.join(parent, sibs[at + 1])) if 0 <= at < len(sibs) - 1 else url(parent)
    before = url(os.path.join(parent, sibs[at - 1]), "&last=1") if at > 0 else ""
    return show_reader(srcs, "pg:" + rel, after, before, last)


def show_reader(srcs, key, after, before, last):
    if not srcs:
        return page("No pages", '<a href="/">.. Back</a>')
    data = {"pages": srcs, "key": key, "after": after,
            "before": before, "last": last}
    return STYLE + READER.replace("__DATA__", json.dumps(data).replace("<", "\\u003c"))


class Handler(BaseHTTPRequestHandler):
    def send(self, data, kind, cache):
        self.send_response(200)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", cache)
        self.end_headers()
        self.wfile.write(data)

    def redirect(self, to, cookie=""):
        self.send_response(302)
        self.send_header("Location", to)
        if cookie:
            self.send_header("Set-Cookie", cookie)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_HEAD(self):  # host health checks
        self.send_response(200)
        self.end_headers()

    def do_GET(self):
        u = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        rel = q.get("p", "")
        if CLOUD:
            # Visiting /?key=PASSWORD once stores a cookie on that device.
            if KEY and q.get("key") == KEY:
                return self.redirect("/md", "key=%s; Max-Age=31536000; Path=/; HttpOnly"
                                     % quote(KEY))
            cookies = self.headers.get("Cookie", "").split("; ")
            if not KEY or "key=" + quote(KEY) not in cookies:
                return self.send_error(403, "Add ?key=YOUR_PASSWORD to the address")
            if u.path == "/":
                return self.redirect("/md")
        try:
            if u.path == "/img":
                data, kind = picture(rel, int(q["i"]), int(q["s"]), int(q["t"]))
                return self.send(data, kind, "max-age=86400")
            if u.path.startswith("/md"):
                return self.mangadex(u.path, q)
            if u.path != "/":
                return self.send_error(404)
            path = safe(rel)
            if os.path.isdir(path) and (entries(rel) or not pages(rel)):
                page = library(rel)
            else:
                page = reader(rel, "last" in q)
            self.send(page.encode("utf-8", "replace"),
                      "text/html; charset=utf-8", "no-cache")
        except (OSError, KeyError, IndexError, ValueError, zipfile.BadZipFile) as e:
            print("Error:", self.path, e)
            self.send_error(404, "Could not load. Check internet, then go back and retry.")

    def mangadex(self, path, q):
        if path == "/md/img":
            return self.send(*md_image(q["c"], int(q["i"])), "max-age=86400")
        if path == "/md/cover":
            if not re.match(r"^[\w-]+\.\w+$", q["f"]):
                raise ValueError(q["f"])
            return self.send(fetch("https://uploads.mangadex.org/covers/%s/%s.256.jpg"
                                   % (check(q["m"]), q["f"])), "image/jpeg", "max-age=86400")
        if path == "/md":
            out = md_search(q.get("q", ""))
        elif path == "/md/title":
            out = md_title(check(q["m"]))
        elif path == "/md/read":
            out = md_reader(check(q["m"]), check(q["c"]), "last" in q)
        else:
            return self.send_error(404)
        self.send(out.encode("utf-8", "replace"), "text/html; charset=utf-8", "no-cache")

    def log_message(self, *args):
        pass


def lan_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


if __name__ == "__main__":
    phone = ["/storage/emulated/0/Download/Manga", "/storage/emulated/0/Manga"]
    found = next((d for d in phone if os.path.isdir(d)), ".")
    ROOT = os.path.realpath(sys.argv[1] if len(sys.argv) > 1 else found)
    port = int(os.environ.get("PORT") or (sys.argv[2] if len(sys.argv) > 2 else 8000))
    server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    print("Serving", ROOT)
    print("On the TV open:  http://%s:%d" % (lan_ip(), port))
    if not Image:
        print("Tip: 'pip install pillow' to shrink big pages for smoother reading.")
    server.serve_forever()
