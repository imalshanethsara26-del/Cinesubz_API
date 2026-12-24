#!/usr/bin/env python3
"""
CineSubz API v9.0 — single file (app/main.py)

Features:
  - /dl              : movie details + 1 R2 download link per quality (with quality + size)
  - /movie           : movie details + available qualities (fast, no link resolving)
  - /search          : movie search (?q=&type=movie|tv|all) with posters
  - /latest          : latest movies (?page=&type=movie|tv) with posters
  - /tv              : TV series details + seasons & episode list (+ /tv/details alias)
  - /tv/search       : TV series only search with posters
  - /tv/latest       : latest TV series with posters
  - /tv/dl           : TV episode download links (series URL + season & episode, OR episode URL)
  - /ep/dl           : alias for episode URL download
  - /download        : resolve a single /zt-links or /api- link page -> drive URL

Deps (pip install -r requirements.txt):
  fastapi uvicorn[standard] httpx cachetools pycryptodome beautifulsoup4 quickjs>=1.19.4
"""
import os, re, json, time, hmac, random, base64, hashlib, asyncio
from urllib.parse import quote, unquote, urlsplit, urljoin
from typing import Any, Callable, Optional

import httpx
import quickjs
from bs4 import BeautifulSoup
from fastapi import FastAPI, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, HTMLResponse
from cachetools import TTLCache

BASE = "https://cinesubz.net"
HOSTS_OK = ("cinesubz.net", "cinesubz.lk", "cinesubz.co", "csplayer2.space")
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
GOOGLEBOT = "Mozilla/5.0 (compatible; Googlebot/2.1; +http://www.google.com/bot.html)"
PLAIN = "curl/8.5.0"
JINA = "https://r.jina.ai/"
PROXIES = (
    ("codetabs", "https://api.codetabs.com/v1/proxy?quest="),
    ("allorigins", "https://api.allorigins.win/raw?url="),
    ("corsproxy", "https://corsproxy.io/?url="),
)

DEFAULT_CJS_URL = "https://cdnjs.cloudflare.com/ajax/libs/crypto-js/4.2.0/crypto-js.min.js"
DEFAULT_PB_URL = "https://cdn.jsdelivr.net/npm/protobufjs@7.2.5/dist/protobuf.min.js"
JS_PROBE_BITS = (0, 0x80)     # 0x100 bit triggers server bot flag {"e":"auto"}
PROBE_BATCH = 4

BASE_HEADERS = {
    "user-agent": UA,
    "accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    "accept-language": "en-US,en;q=0.9,si;q=0.8",
    "accept-encoding": "gzip, deflate",
    "sec-ch-ua": '"Chromium";v="131", "Not_A Brand";v="24", "Google Chrome";v="131"',
    "sec-ch-ua-mobile": "?0",
    "sec-ch-ua-platform": '"Windows"',
    "sec-fetch-dest": "document",
    "sec-fetch-mode": "navigate",
    "sec-fetch-site": "same-origin",
    "sec-fetch-user": "?1",
    "upgrade-insecure-requests": "1",
}

MAX_HOPS = 4
CACHE: TTLCache = TTLCache(maxsize=256, ttl=1200)       # resolved links cache (20 min < 12h R2 expiry)
HTML_CACHE: TTLCache = TTLCache(maxsize=256, ttl=300)   # page HTML cache (5 min)
LOCKS: dict[str, asyncio.Lock] = {}

app = FastAPI(title="CineSubz API", version="9.0.0")
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])


# --------------------------------------------------------------------------- utils
def _new_client(bare: bool = False) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        follow_redirects=True, timeout=httpx.Timeout(40.0, connect=12.0),
        http2=False, headers={} if bare else BASE_HEADERS,
        limits=httpx.Limits(max_connections=32),
    )


def _host_ok(u: str) -> bool:
    try:
        h = urlsplit(u).netloc.lower()
    except Exception:
        return False
    return any(h.endswith(x) for x in HOSTS_OK)


def _first(pat: str, text: str, flags=re.S | re.I):
    m = re.search(pat, text, flags)
    return m.group(1).strip() if m else None


def _strip(s: str) -> str:
    return re.sub(r"\s+", " ", s or "").strip()


def _clean_text(s: str) -> str:
    s = re.sub(r"https?://\S+", "", s or "")
    return re.sub(r"\s+", " ", s).strip()


def _quality(blob: str) -> str:
    m = re.search(r"(\d{3,4})\s*[pP]\b", blob or "")
    return f"{m.group(1)}p" if m else ""


def _q_sort_key(item: dict):
    q = item.get("quality") or ""
    m = re.match(r"(\d+)p$", q)
    return (0, int(m.group(1))) if m else (1, 0)


def _norm_url(u: str) -> str:
    u = (u or "").strip()
    if not u:
        return u
    if not re.match(r"^https?://", u, re.I):
        u = BASE + "/" + u.lstrip("/") if u.startswith("/") else "https://" + u.lstrip("/")
    return u


def _pick_img(el) -> str:
    if not el:
        return ""
    for k in ("data-src", "data-original", "src"):
        v = (el.get(k) or "").strip()
        if v and not v.startswith("data:"):
            return v
    return ""


async def fetch(client, url, *, method="GET", referer=None, extra=None,
                data=None, attempts=3):
    last = None
    for i in range(attempts):
        h = {}
        if referer:
            h["referer"] = referer
        if extra:
            h.update(extra)
        try:
            r = await client.request(method, url, headers=h, content=data)
        except Exception as e:
            last = e
            await asyncio.sleep(0.6)
            continue
        if r.status_code in (403, 429):
            try:
                j = json.loads(r.text[:300])
            except Exception:
                j = {}
            if j.get("e") == "rate":
                await asyncio.sleep(min(int(j.get("retryAfter") or 6), 12))
                continue
            if j.get("e") == "list":
                raise RuntimeError("network blocked by origin")
        return r
    raise RuntimeError(f"{method} {url} failed: {last}")


async def fetch_html(client, url, *, referer=None) -> str:
    """5-minute in-memory HTML cache for page parses."""
    now_key = f"{url}#ref={referer or ''}"
    if now_key in HTML_CACHE:
        return HTML_CACHE[now_key]
    r = await fetch(client, url, referer=referer, attempts=3)
    if r.status_code != 200:
        raise RuntimeError(f"HTTP {r.status_code} fetching {url[:90]}")
    HTML_CACHE[now_key] = r.text
    return r.text


# --------------------------------------------------------------------------- racing fallback (only on direct failure)
def _jobs(url: str):
    p = urlsplit(url)
    stamp = int(time.time() * 1000)
    alt = (p.netloc.replace("cinesubz.net", "cinesubz.lk") if "cinesubz.net" in p.netloc
           else p.netloc.replace("cinesubz.lk", "cinesubz.net"))
    path = p.path + (f"?{p.query}" if p.query else "")
    sep = "&" if p.query else "?"
    enc = quote(url, safe="")
    jobs = [
        ("plain", url, {"user-agent": PLAIN, "accept": "*/*"}, True),
        ("googlebot", url, {"user-agent": GOOGLEBOT}, True),
        ("direct", url, {}, False),
        ("nocache", f"{p.scheme}://{p.netloc}{path}{sep}_={stamp}",
         {"cache-control": "no-cache", "pragma": "no-cache"}, True),
        ("althost", f"{p.scheme}://{alt}{p.path}?_={stamp}{'&' + p.query if p.query else ''}", {}, True),
        ("jina", JINA + url, {"accept": "text/plain", "x-respond-with": "markdown"}, True),
    ]
    return jobs


async def _candidate(client, url, headers, bare):
    cl = _new_client(bare=True) if bare else client
    try:
        r = await fetch(cl, url, referer=BASE + "/", extra=headers, attempts=1)
        return r.text
    except Exception:
        return ""
    finally:
        if bare:
            await cl.aclose()


async def _race(client, url, ok: Callable[[str], Any]):
    jobs = _jobs(url)
    tasks = {asyncio.create_task(_candidate(client, u, h, b)): n for n, u, h, b in jobs}
    tried, best = [], ("", "")
    pending = set(tasks)
    while pending:
        done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
        for t in done:
            name = tasks[t]
            try:
                text = t.result()
            except Exception:
                text = ""
            tried.append({"source": name, "len": len(text)})
            if text and ok(text):
                for p in pending:
                    p.cancel()
                return text, name, tried
            if len(text) > len(best[0]):
                best = (text, name)
    return best[0], best[1], tried


# --------------------------------------------------------------------------- probe payload extraction
PAYLOAD_HEX = re.compile(r'''["']([0-9a-fA-F]{80,})["']''')
PAYLOAD_DATA = re.compile(r"data\s*:\s*['\"]([0-9a-fA-F]{100,})['\"]")


def _payloads(html: str):
    found = [m.group(1) for m in PAYLOAD_DATA.finditer(html or "")]
    found += [m.group(1) for m in PAYLOAD_HEX.finditer(html or "")]
    out = []
    for p in found:
        p = p.lower()
        if len(p) % 2 == 0 and p not in out:
            out.append(p)
    return out[:40]


# --------------------------------------------------------------------------- live JS decoder (quickjs)
_JS_POLYFILL = r"""
globalThis.self = globalThis;
if (typeof window === 'undefined') globalThis.window = globalThis;
if (typeof atob === 'undefined') {
  globalThis.atob = function(input) {
    var chars = 'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/';
    var s = String(input).replace(/[^A-Za-z0-9+/=]/g, '');
    var out = '';
    for (var i = 0; i < s.length; i += 4) {
      var a = chars.indexOf(s[i]), b = chars.indexOf(s[i+1]);
      var c = chars.indexOf(s[i+2]), d = chars.indexOf(s[i+3]);
      var n = (a << 18) | ((b & 63) << 12) | ((c & 63) << 6) | (d & 63);
      out += String.fromCharCode((n >> 16) & 255);
      if (s[i+2] !== '=') out += String.fromCharCode((n >> 8) & 255);
      if (s[i+3] !== '=') out += String.fromCharCode(n & 255);
    }
    return out;
  };
}
if (typeof TextDecoder === 'undefined') {
  globalThis.TextDecoder = function(){};
  globalThis.TextDecoder.prototype.decode = function(bytes) {
    var out = '', i = 0;
    while (i < bytes.length) {
      var c = bytes[i++];
      if (c < 128) out += String.fromCharCode(c);
      else if (c < 224) { out += String.fromCharCode(((c & 31) << 6) | (bytes[i++] & 63)); }
      else if (c < 240) { out += String.fromCharCode(((c & 15) << 12) | ((bytes[i++] & 63) << 6) | (bytes[i++] & 63)); }
      else { out += String.fromCharCode(((c & 7) << 18) | ((bytes[i++] & 63) << 12) | ((bytes[i++] & 63) << 6) | (bytes[i++] & 63)); }
    }
    return out;
  };
}
"""

_JS_CALL_TMPL = (
    "(function(b){try{var s=atob(b),u=new Uint8Array(s.length);"
    "for(var i=0;i<s.length;i++)u[i]=s.charCodeAt(i);"
    "return __decodeResp(u);}catch(e){return '';}})(%s)"
)
_JS_KEYWORDS = {'if', 'for', 'while', 'switch', 'catch', 'function', 'return', 'new', 'typeof'}

_JS_LIBS: Optional[tuple[str, str]] = None
_JS_LIBS_LOCK = asyncio.Lock()


async def _get_js_libs(html: str) -> tuple[str, str]:
    global _JS_LIBS
    if _JS_LIBS is not None:
        return _JS_LIBS
    async with _JS_LIBS_LOCK:
        if _JS_LIBS is not None:
            return _JS_LIBS
        srcs = re.findall(r'<script[^>]+src=["\']([^"\']+)["\']', html or "", re.I)
        cjs_url = next((u for u in srcs if "crypto-js" in u), DEFAULT_CJS_URL)
        pb_url = next((u for u in srcs if "protobuf" in u), DEFAULT_PB_URL)
        if cjs_url.startswith("//"):
            cjs_url = "https:" + cjs_url
        if pb_url.startswith("//"):
            pb_url = "https:" + pb_url
        async with httpx.AsyncClient(timeout=30.0, follow_redirects=True) as c:
            rc, rp = await asyncio.gather(c.get(cjs_url), c.get(pb_url))
        _JS_LIBS = (rc.text, rp.text)
        return _JS_LIBS


def _extract_balanced(js: str, start: int):
    depth, in_s, esc = 0, None, False
    i = start
    while i < len(js):
        c = js[i]
        if in_s:
            if esc:
                esc = False
            elif c == "\\":
                esc = True
            elif c == in_s:
                in_s = None
        else:
            if c in "'\"":
                in_s = c
            elif c == "{":
                depth += 1
            elif c == "}":
                depth -= 1
                if depth == 0:
                    return js[start:i + 1], i + 1
        i += 1
    raise ValueError("unbalanced braces")


def _extract_fn(js: str, sig_start: int):
    b = js.index("{", sig_start)
    _, end = _extract_balanced(js, b)
    return js[sig_start:end], end


def _build_js_decoder(html: str, cjs_src: str, pb_src: str):
    scripts = re.findall(r"<script[^>]*>(.*?)</script>", html or "", re.S | re.I)
    cands = [s for s in scripts if "csPk" in s and "base64ToUtf8(decrypt(" in s]
    if not cands:
        raise RuntimeError("probe decoder script not found on landing page")
    mjs = max(cands, key=len)

    m = re.search(r"function (\w+)\(\)\{(?:var|const|let) \w+=\[", mjs)
    if not m:
        raise RuntimeError("string array fn not found")
    arr_name = m.group(1)
    arr_src, _ = _extract_fn(mjs, m.start())

    dm = re.search(r"function (\w+)\(\w+,\w+\)\{(?:var|const|let) \w+=" + re.escape(arr_name) + r"\(\);", mjs)
    if not dm:
        raise RuntimeError("string decoder fn not found")
    dec_name = dm.group(1)
    dec_src, _ = _extract_fn(mjs, dm.start())

    cm = re.search(r"\(" + re.escape(arr_name) + r",(0x[0-9a-fA-F]+)\)", mjs)
    if not cm:
        raise RuntimeError("array rotation call not found")
    iife_start = mjs.rfind("(function(", 0, cm.start())
    iife_src = mjs[iife_start:cm.end()] + ",0)"

    ctx = quickjs.Context()
    ctx.eval(_JS_POLYFILL)
    ctx.eval("var module = undefined; var exports = undefined;")
    ctx.eval(cjs_src)
    ctx.eval(pb_src)
    ctx.eval(arr_src + "\n" + dec_src + "\n" + iife_src + ";")

    pairs = re.findall(r"(?<![.\w])(\w+)\s*=\s*(\w+)\b(?!\s*[=>])", mjs)
    aliases = {dec_name}
    changed = True
    while changed:
        changed = False
        for a, b in pairs:
            if b in aliases and a not in aliases and not a.isdigit():
                aliases.add(a)
                changed = True
    for a in aliases:
        if a != dec_name:
            ctx.eval(f"var {a} = {dec_name};")

    cm2 = re.search(r"csPk\s*=\s*([^,;\n]+)", mjs)
    cs_pk = ctx.eval(cm2.group(1).strip()) if cm2 else None

    for fname in ("base64ToUtf8", "decrypt"):
        fm = re.search(r"\bfunction\s+" + fname + r"\([^)]*\)\{", mjs)
        if not fm:
            raise RuntimeError(f"{fname} fn missing")
        fsrc, _ = _extract_fn(mjs, fm.start())
        ctx.eval(f"globalThis.{fname} = ({fsrc});")

    resp_name = resp_src = None
    for fm in re.finditer(r"function (\w+)\(\w+\)\{", mjs):
        src, _ = _extract_fn(mjs, fm.start())
        if "base64ToUtf8(decrypt(" in src and "return " in src:
            resp_name, resp_src = fm.group(1), src
            break
    if not resp_src:
        raise RuntimeError("response decode fn missing")

    pvm = re.search(r"(?<![.\w])(\w+)\s*=\s*protobuf(?:\[|\.)", mjs)
    if not pvm:
        raise RuntimeError("protobuf schema var not found")
    proto_var = pvm.group(1)
    eq_end = mjs.index("=", pvm.start()) + 1
    semi = mjs.index(";", eq_end)
    proto_expr = mjs[eq_end:semi]

    idents = set(re.findall(r"(?<![.\w])(\w+)\s*\(", resp_src))
    for hn in idents - _JS_KEYWORDS:
        if ctx.eval(f"typeof {hn} === 'function'"):
            continue
        m1 = re.search(r"(?<![.\w])" + re.escape(hn) + r"\s*=\s*function\([^)]*\)\{", mjs)
        m2 = re.search(r"\bfunction\s+" + re.escape(hn) + r"\([^)]*\)\{", mjs)
        if m1:
            hsrc, _ = _extract_fn(mjs, m1.start())
            ctx.eval(f"globalThis.{hn} = ({hsrc[hsrc.index('function'):]});")
        elif m2:
            hsrc, _ = _extract_fn(mjs, m2.start())
            ctx.eval(f"globalThis.{hn} = ({hsrc});")

    ctx.eval(f"globalThis.{proto_var} = ({proto_expr});")
    ctx.eval(f"globalThis.__decodeResp = ({resp_src});")
    if not isinstance(cs_pk, str) or not cs_pk:
        raise RuntimeError("csPk resolve failed")
    return cs_pk, ctx


def _decode_with_js(ctx, content: bytes) -> Optional[str]:
    b64 = base64.b64encode(content).decode()
    try:
        u = ctx.eval(_JS_CALL_TMPL % json.dumps(b64))
    except Exception:
        return None
    if isinstance(u, str) and (u.startswith("http://") or u.startswith("https://") or u.startswith("/")):
        return u
    return None


async def _probe_page(client, page_url, html, trace):
    try:
        cjs_src, pb_src = await _get_js_libs(html)
        cs_pk, ctx = _build_js_decoder(html, cjs_src, pb_src)
    except Exception as e:
        trace.append({"step": "js_build_err", "err": str(e)})
        return None

    payloads = _payloads(html)
    trace.append({"step": "probe_scan", "payloads": len(payloads)})
    if not payloads:
        return None

    origin = f"{urlsplit(page_url).scheme}://{urlsplit(page_url).netloc}"
    found: list[str] = []

    for bits in JS_PROBE_BITS:
        for start in range(0, len(payloads), PROBE_BATCH):
            batch = list(enumerate(payloads))[start:start + PROBE_BATCH]

            async def _post(item):
                idx, p = item
                ms = random.randint(150, 2800)
                msg = f"{bits}.{ms}"
                sig = hmac.new(cs_pk.encode(), msg.encode(), hashlib.sha256).hexdigest()[:20]
                try:
                    r = await fetch(
                        client, page_url, method="POST", referer=page_url, attempts=2,
                        extra={"content-type": "application/octet-stream", "x-cs-t": f"{msg}.{sig}",
                               "origin": origin, "accept": "*/*",
                               "sec-fetch-dest": "empty", "sec-fetch-mode": "cors"},
                        data=bytes.fromhex(p))
                    return idx, r.status_code, r.content
                except Exception as e:
                    return idx, -1, str(e)[:120].encode()

            results = await asyncio.gather(*(_post(it) for it in batch))
            for idx, status, body in sorted(results, key=lambda x: x[0]):
                if status != 200 or not body or body[:1] in (b"{", b"["):
                    trace.append({"step": "probe_skip", "pi": idx, "bits": bits, "status": status})
                    continue
                u = _decode_with_js(ctx, body)
                if u and u not in found:
                    found.append(u)
                    trace.append({"step": "decoded", "pi": idx, "url": u[:100]})
            r2 = next((u for u in found if "r2.cloudflarestorage.com" in u), None)
            if r2:
                return r2, [u for u in found if u != r2]

    if found:
        return found[0], found[1:]
    return None


# --------------------------------------------------------------------------- zt / api-wrapper resolver
ZT_SELF = re.compile(r'<a[^>]+id=["\']link["\'][^>]+href=["\']([^"\']+)', re.I)
ZT_GOOGLE = re.compile(r'href=["\'](https://google\.com/server[^"\']+)', re.I)
ZT_DRIVE = re.compile(r'(https://drive\d?\.csplayer2\.space/[^"\'\s<>\)\]\},]+)')
URL_MAP_BLOCK = re.compile(r"urlMappings\s*=\s*\[(.*?)\]\s*;", re.S)
URL_MAP_ENTRY = re.compile(r'''search\s*:\s*\[([^\]]*)\]\s*,\s*replace\s*:\s*(["'])(.*?)\2''', re.S)
URL_STR = re.compile(r'''["']([^"']+)["']''')


def _drive_from_zt(html: str):
    if not html:
        return None
    soup = BeautifulSoup(html, "html.parser")
    a = soup.find("a", id="link")
    orig = (a.get("href") or "").strip() if a else ""
    if not orig:
        m = ZT_GOOGLE.search(html) or ZT_SELF.search(html)
        orig = m.group(1).strip() if m else ""
    if not orig:
        m = ZT_DRIVE.search(html)
        return m.group(1) if m else None
    if orig.startswith("https://drive") and "csplayer2.space" in orig and "ext=" in orig:
        return orig

    # Apply page's own urlMappings exactly like browser JS
    mm = URL_MAP_BLOCK.search(html)
    if mm:
        for em in URL_MAP_ENTRY.finditer(mm.group(1)):
            searches = URL_STR.findall(em.group(1))
            repl = em.group(3)
            matched = next((s for s in searches if s in orig), None)
            if matched:
                u = orig.replace(matched, repl, 1)
                for old, new in [
                    (".mp4?bot=cscloud2bot&code=", "?ext=mp4&bot=cscloud2bot&code="),
                    (".mp4", "?ext=mp4"),
                    (".mkv?bot=cscloud2bot&code=", "?ext=mkv&bot=cscloud2bot&code="),
                    (".mkv", "?ext=mkv"),
                    (".zip", "?ext=zip"),
                ]:
                    if old in u:
                        u = u.replace(old, new, 1)
                        break
                return u

    # Fallback mapping if urlMappings absent
    u = re.sub(r"^https://google\.com/server(\d+)(?:/1:)?/",
               r"https://drive3.csplayer2.space/server\1/", orig)
    if "ext=" not in u:
        u = re.sub(r"\.mp4(\?|$)", r"?ext=mp4\1", u)
        u = re.sub(r"\.mkv(\?|$)", r"?ext=mkv\1", u)
        u = u.replace("?ext=mp4?", "?ext=mp4&").replace("?ext=mkv?", "?ext=mkv&")
    return u


def _api_of(page_url: str) -> str:
    p = urlsplit(page_url)
    q = f"?{p.query}" if p.query else ""
    return f"{p.scheme}://{p.netloc}/api/download-data{p.path}{q}"


async def resolve(client, zt_url: str, trace=None):
    trace = trace if trace is not None else []
    r0 = await fetch(client, zt_url, referer=BASE + "/", attempts=2)
    html = r0.text
    drive = _drive_from_zt(html)
    if not drive:
        html, src, tried = await _race(client, zt_url, lambda t: _drive_from_zt(t))
        trace.append({"step": "link_race", "source": src, "tried": tried})
        drive = _drive_from_zt(html)
    if not drive:
        raise RuntimeError("no drive link on download button page")
    trace.append({"step": "drive", "url": drive[:140]})

    r = await fetch(client, drive, referer="https://drive3.csplayer2.space/")
    page_url, html = str(r.url), r.text

    for hop in range(MAX_HOPS):
        trace.append({"step": "hop", "n": hop, "url": page_url[:150],
                      "bytes": len(html), "payloads": len(_payloads(html))})
        if _is_probe_page(html):
            got = await _probe_page(client, page_url, html, trace)
            if got:
                best, others = got
                u, mirrors, safe = _clean_url(best)
                merged = list(dict.fromkeys(list(mirrors) + [x for x in others if x != u]))
                return (u, merged, safe), trace
            trace.append({"step": "probe_failed_on_page", "url": page_url[:120]})
            break

        api = _api_of(page_url)
        try:
            ar = await fetch(client, api, referer=page_url, attempts=2,
                             extra={"accept": "application/json",
                                    "x-requested-with": "XMLHttpRequest",
                                    "sec-fetch-dest": "empty", "sec-fetch-mode": "cors"})
        except Exception as e:
            trace.append({"step": "api_err", "err": str(e)})
            break
        try:
            nxt = json.loads(ar.text).get("redirect")
        except Exception:
            nxt = None
        trace.append({"step": "api", "status": ar.status_code, "has_redirect": bool(nxt)})
        if not nxt:
            trace.append({"step": "api_empty", "status": ar.status_code, "body": ar.text[:120]})
            break
        p = urlsplit(page_url)
        nxt_url = nxt if nxt.startswith("http") else f"{p.scheme}://{p.netloc}{nxt}"
        nr = await fetch(client, nxt_url, referer=page_url)
        html = nr.text
        page_url = str(nr.url)

    raise RuntimeError("resolve failed before getting download URL (use trace=1 for details)")


def _clean_url(u: str):
    mirrors, safe = [], None
    m = re.search(r"#m=([^#]*)$", u)
    if m:
        mirrors = [unquote(x) for x in m.group(1).split(",") if x]
        u = u[:m.start()]
    m = re.search(r"#s=([^#]*)$", u)
    if m:
        safe = unquote(m.group(1))
        u = u[:m.start()]
    return u, mirrors, safe


async def resolve_cached(link_url: str, trace=None):
    if link_url in CACHE:
        return CACHE[link_url]
    lock = LOCKS.setdefault(link_url, asyncio.Lock())
    async with lock:
        if link_url in CACHE:
            return CACHE[link_url]
        async with _new_client() as c:
            out = await resolve(c, link_url, trace)
        CACHE[link_url] = out
        return out


# --------------------------------------------------------------------------- BeautifulSoup parsers
GENRE_JUNK = {".new", "new", "webupdated", "web", "hd", "sd", "cinesubz", "baiscope"}


def _info_row_values(soup, label: str):
    label = label.lower()
    for p in soup.select(".details-info p"):
        st = p.find("strong")
        if not st:
            continue
        name = st.get_text(strip=True).rstrip(":").strip().lower()
        if name.startswith(label):
            links = [a.get_text(" ", strip=True) for a in p.find_all("a") if a.get_text(" ", strip=True)]
            if links:
                return links
            txt = p.get_text(" ", strip=True)
            txt = re.sub(r"^[^:]*:\s*", "", txt).strip()
            parts = [x.strip() for x in txt.split(",") if x.strip()]
            if parts:
                return parts
    return []


def _parse_details(html: str, page_url: str) -> dict:
    soup = BeautifulSoup(html or "", "html.parser")
    is_tv = "/tvshows/" in page_url or "/episodes/" in page_url

    t_el = soup.select_one(".details-title h3")
    og = soup.find("meta", attrs={"property": "og:title"})
    title = (t_el.get_text(" ", strip=True) if t_el else "") or \
            ((og.get("content") or "").strip() if og else "")
    if (not title) and og and og.get("content"):
        title = og["content"]
    if not title and soup.title and soup.title.string:
        title = soup.title.string.strip()

    poster = _pick_img(soup.select_one(".content-poster img.poster-img") or
                       soup.select_one("img.poster-img") or
                       soup.select_one('img[itemprop="image"]'))
    if not poster:
        og_img = soup.find("meta", attrs={"property": "og:image"})
        poster = (og_img.get("content") or "").strip() if og_img else ""

    imdb_rating = None
    imdb_votes = ""
    im_el = soup.select_one(".data-imdb")
    if im_el:
        m = re.search(r"IMDb:\s*([\d.]+)", im_el.get_text(" ", strip=True))
        if m:
            try:
                imdb_rating = float(m.group(1))
            except ValueError:
                imdb_rating = None
        v_el = im_el.select_one(".data-imdb-votes")
        if v_el:
            imdb_votes = v_el.get_text(" ", strip=True).strip("()").strip()

    imdb_id = ""
    im_data = soup.find(attrs={"data-imdb": True})
    if im_data and re.fullmatch(r"tt\d+", str(im_data["data-imdb"]).strip()):
        imdb_id = str(im_data["data-imdb"]).strip()
    else:
        m = re.search(r"tt\d{6,}", html or "")
        if m:
            imdb_id = m.group(0)

    genres = []
    for a in soup.select(".details-genre a"):
        g = a.get_text(" ", strip=True)
        if g and not g.startswith("#") and g.lower() not in GENRE_JUNK and g not in genres:
            genres.append(g)

    cast = []
    for c in soup.select(".zt-cast-card"):
        n_el = c.select_one(".zt-cast-name")
        r_el = c.select_one(".zt-cast-role")
        name = n_el.get_text(" ", strip=True) if n_el else ""
        role = r_el.get_text(" ", strip=True) if r_el else ""
        if name and not any(x["name"] == name for x in cast):
            item = {"name": name}
            if role:
                item["role"] = role
            cast.append(item)
        if len(cast) >= 30:
            break

    st_el = soup.select_one(".details-desc")
    story = _clean_text(st_el.get_text(" ", strip=True)) if st_el else ""

    country_vals = _info_row_values(soup, "country")
    country = ", ".join(dict.fromkeys(country_vals))
    year_vals = _info_row_values(soup, "year")
    year = year_vals[0] if year_vals else (_first(r"/release/(\d{4})/", html or "") or "")
    dir_vals = _info_row_values(soup, "director") or _info_row_values(soup, "creator")
    director = ", ".join(dict.fromkeys(dir_vals))
    sub_vals = _info_row_values(soup, "subtitle by")
    subtitle_by = ", ".join(dict.fromkeys(sub_vals))

    duration = ""
    dur_el = soup.find(attrs={"itemprop": "duration"})
    if dur_el and "display:none" not in (dur_el.get("style") or "").replace(" ", ""):
        duration = dur_el.get_text(" ", strip=True)
    if not duration:
        for dv in soup.select(".data-views"):
            if "display:none" in (dv.get("style") or "").replace(" ", ""):
                continue
            t = dv.get_text(" ", strip=True)
            if re.search(r"\d+\s*min\b", t, re.I):
                duration = t
                break

    lang = ", ".join(a.get_text(" ", strip=True) for a in soup.select(".data-keywords-inline a") if a.get_text(strip=True))
    q_el = soup.select_one(".data-quality")
    quality_label = q_el.get_text(" ", strip=True) if q_el else ""

    return {
        "type": "tv" if is_tv else "movie",
        "title": _strip(title),
        "poster": poster,
        "imdb_rating": imdb_rating,
        "imdb_id": imdb_id,
        "imdb_votes": imdb_votes,
        "year": year,
        "duration": duration,
        "country": country,
        "language": lang,
        "director": director,
        "subtitle_by": subtitle_by,
        "quality_label": quality_label,
        "genres": genres,
        "cast": cast,
        "story": story,
    }


def _parse_cards(html: str) -> list[dict]:
    soup = BeautifulSoup(html or "", "html.parser")
    out, seen = [], set()
    for card in soup.select("div.display-item"):
        a = card.select_one("a[data-ptype]") or card.find("a", href=True)
        if not a or not a.get("href"):
            continue
        href = urljoin(BASE + "/", a["href"])
        if "/movies/" not in href and "/tvshows/" not in href:
            continue
        if href in seen:
            continue
        seen.add(href)
        ptype = (a.get("data-ptype") or "").lower()
        kind = "tv" if (ptype == "tvshows" or "/tvshows/" in href) else "movie"
        t_el = card.select_one(".item-desc-title h3")
        img = card.select_one("img.thumb") or card.find("img")
        title = (t_el.get_text(" ", strip=True) if t_el else "") or \
                (a.get("title") or "") or (img.get("alt") if img else "") or ""
        im = card.select_one(".imdb-score")
        imdb = None
        if im:
            try:
                imdb = float(im.get_text(strip=True))
            except ValueError:
                pass
        ym = re.search(r"\((\d{4})\)", title)
        b_el = card.select_one(".badge-season-corner") or card.select_one(".item-quality")
        out.append({
            "title": _strip(title),
            "url": href,
            "poster": _pick_img(img),
            "type": kind,
            "year": ym.group(1) if ym else "",
            "imdb": imdb,
            "badge": b_el.get_text(" ", strip=True) if b_el else "",
        })
    return out


def _parse_seasons(html: str, base_url: str) -> list[dict]:
    soup = BeautifulSoup(html or "", "html.parser")
    by_season: dict[int, dict[int, dict]] = {}

    for ul in soup.select("ul.episodes-list"):
        s_attr = ul.get("data-season")
        uid = ul.get("id") or ""
        sm = re.search(r"(\d+)$", uid)
        default_s = None
        if s_attr and str(s_attr).isdigit():
            default_s = int(s_attr)
        elif sm:
            default_s = int(sm.group(1))

        for a in ul.select("li a[href*='/episodes/']"):
            href = urljoin(base_url, a["href"])
            ep = None
            for cand in (a.get("data-episode"),):
                if cand and str(cand).isdigit():
                    ep = int(cand)
            if ep is None:
                num_el = a.select_one(".ep-num")
                txt = num_el.get_text(strip=True) if num_el else ""
                if txt.isdigit():
                    ep = int(txt)
            if ep is None:
                xm = re.search(r"(\d+)x(\d+)", href)
                if xm:
                    ep = int(xm.group(2))
                    if default_s is None:
                        default_s = int(xm.group(1))
            s_num = None
            if a.get("data-season") and str(a["data-season"]).isdigit():
                s_num = int(a["data-season"])
            else:
                s_num = default_s
            if s_num is None or ep is None:
                continue

            t_el = a.select_one(".ep-title")
            d_el = a.select_one(".ep-date")
            title = t_el.get_text(" ", strip=True) if t_el else (a.get("title") or "")
            date = d_el.get_text(" ", strip=True) if d_el else ""
            item = {"episode": ep, "title": title, "url": href}
            if date:
                item["date"] = date
            by_season.setdefault(s_num, {})[ep] = item

    seasons = []
    for s in sorted(by_season):
        eps = [by_season[s][e] for e in sorted(by_season[s])]
        seasons.append({"season": s, "count": len(eps), "episodes": eps})
    return seasons


def _parse_download_items(html: str, page_url: str) -> list[dict]:
    soup = BeautifulSoup(html or "", "html.parser")
    blocks = soup.select(".movie-download-link-item, .download-link-item")
    anchors = []
    for b in blocks:
        a = b.find("a", href=True)
        if a:
            anchors.append((b, a))
    if not anchors:
        for a in soup.select("a.download-button[href], a.movie-download-button[href], a[href*='/zt-links/']"):
            anchors.append((a.parent or a, a))

    raw, seen_links = [], set()
    for box, a in anchors:
        href = urljoin(page_url, a["href"]).strip()
        if href in seen_links or not _host_ok(href):
            continue
        path = urlsplit(href).path
        is_button = "download-button" in " ".join(a.get("class") or [])
        if not ("/zt-links/" in path or path.startswith("/api-") or is_button):
            continue
        if "t.me" in href or href.startswith("javascript:"):
            continue
        seen_links.add(href)

        m_el = box.select_one(".movie-download-meta, .download-meta") if box else None
        meta = m_el.get_text(" ", strip=True) if m_el else (box.get_text(" ", strip=True) if box else "")
        q = _quality(meta)
        sm = re.search(r"(\d+(?:\.\d+)?)\s*(GB|MB|KB|TB)\b", meta, re.I)
        size = f"{sm.group(1)} {sm.group(2).upper()}" if sm else ""
        raw.append({"quality": q, "size": size, "link_page": href})

    # 1 link per quality (keep first in page order)
    out, seen_q = [], set()
    for it in sorted(raw, key=lambda x: (_quality(x["quality"]) == "", _q_sort_key(x))):
        q = it["quality"]
        if q and q in seen_q:
            continue
        if q:
            seen_q.add(q)
        out.append(it)
    out.sort(key=_q_sort_key)
    return out


def _is_probe_page(html: str) -> bool:
    return bool(html) and "csPk" in html and "hexToBytes" in html and bool(_payloads(html))


async def _resolve_items(items: list[dict], trace: int):
    async def one(it):
        tr: list = []
        try:
            (u, mirrors, safe), t = await resolve_cached(it["link_page"], tr)
            entry = {"quality": it["quality"], "size": it["size"], "url": u}
            if trace:
                entry["trace"] = t
            return entry
        except Exception as e:
            bad = {"quality": it["quality"], "size": it["size"],
                   "link_page": it["link_page"], "error": str(e)}
            if trace:
                bad["trace"] = tr
            return bad

    results = await asyncio.gather(*(one(it) for it in items))
    ok = [r for r in results if r.get("url")]
    bad = [r for r in results if not r.get("url")]
    ok.sort(key=_q_sort_key)
    return ok, bad


def _norm_type(t: str) -> str:
    t = (t or "movie").strip().lower()
    if t in ("tv", "tvshow", "tvshows", "series", "tv-series"):
        return "tv"
    if t == "all":
        return "all"
    return "movie"


# --------------------------------------------------------------------------- page loaders
async def _load_html_smart(url: str, ok_pred: Callable[[str], bool]):
    async with _new_client() as c:
        html = ""
        try:
            html = await fetch_html(c, url)
        except Exception:
            html = ""
        if html and ok_pred(html):
            return html, "direct"
        alt, src, _ = await _race(c, url, ok_pred)
        if alt and ok_pred(alt):
            return alt, src
        if html:
            return html, "direct"
        return alt or html, src or "failed"


# --------------------------------------------------------------------------- endpoints
FORM_HTML = """<!doctype html><html lang="si"><head><meta charset=utf-8><title>CineSubz API v9</title>
<style>body{background:#0a0a0a;color:#eee;font:15px system-ui;padding:32px;max-width:820px;margin:auto;line-height:1.6}
input{padding:10px;border-radius:8px;border:1px solid #333;background:#141414;color:#fff;width:340px;max-width:100%}
button{padding:10px 18px;border:0;border-radius:8px;background:#dc2626;color:#fff;font-weight:600;cursor:pointer}
code{background:#1a1a1a;padding:2px 7px;border-radius:5px;color:#fca5a5}a{color:#ef4444}</style></head><body>
<h2>CineSubz API v9.0</h2>
<p>මූවි පේජ් URL එක දාන්න (details + quality එකකට download link 1ක්):</p>
<form action="/dl" method="get"><input name="url" placeholder="https://cinesubz.net/movies/..." autofocus><button>Get links</button></form>
<h3>Endpoints</h3>
<ul>
<li><code>/dl?url=&lt;movie_url&gt;</code> — movie details + download links</li>
<li><code>/movie?url=&lt;movie_url&gt;</code> — movie details + available qualities (fast)</li>
<li><code>/search?q=&lt;name&gt;</code> — movie search (<code>&amp;type=all</code> හෝ <code>tv</code> දාන්නත් පුළුවන්)</li>
<li><code>/latest?page=1</code> — latest movies (<code>&amp;type=tv</code> දාන්නත් පුළුවන්)</li>
<li><code>/tv?url=&lt;series_url&gt;</code> — TV series details + seasons/episodes</li>
<li><code>/tv/dl?url=&lt;series_url&gt;&amp;season=1&amp;episode=1</code> — episode download links (හෝ <code>url=&lt;episode_url&gt;</code> කෙලින්ම දාන්නත් පුළුවන්)</li>
<li><code>/tv/search?q=&lt;name&gt;</code> · <code>/tv/latest?page=1</code></li>
</ul>
<p style="color:#888;font-size:13px">විස්තර දැනගන්න <code>&amp;trace=1</code> දාන්න. R2 links පැය 12ක් විතර valid වෙනවා.</p>
</body></html>"""


@app.get("/", response_class=HTMLResponse)
async def root():
    return HTMLResponse(FORM_HTML)


@app.get("/health")
async def health():
    return {"ok": True, "engine": "quickjs", "version": "9.0.0", "time": int(time.time())}


# ---------------- search & latest
async def _do_search(q: str, type_filter: str):
    t = _norm_type(type_filter)
    if t == "all":
        pass
    url = f"{BASE}/?s={quote(q)}"
    html, source = await _load_html_smart(url, lambda h: bool(_parse_cards(h)))
    cards = _parse_cards(html)
    if t != "all":
        cards = [c for c in cards if c["type"] == t]
    return {"status": True, "query": q, "type": t, "count": len(cards),
            "results": cards, "source": source}


@app.get("/search")
async def search(q: str = Query(..., min_length=2), type: str = "movie"):
    return await _do_search(q, type)


@app.get("/tv/search")
async def tv_search(q: str = Query(..., min_length=2)):
    return await _do_search(q, "tv")


async def _do_latest(page: int, type_filter: str):
    t = _norm_type(type_filter)
    if t == "all":
        t = "movie"
    base_path = "/tvshows/" if t == "tv" else "/movies/"
    url = f"{BASE}{base_path}" if page <= 1 else f"{BASE}{base_path}page/{page}/"
    html, source = await _load_html_smart(url, lambda h: bool(_parse_cards(h)))
    cards = [c for c in _parse_cards(html) if c["type"] == t]
    return {"status": bool(cards), "type": t, "page": page, "count": len(cards),
            "results": cards, "source": source}


@app.get("/latest")
async def latest(page: int = 1, type: str = "movie"):
    return await _do_latest(page, type)


@app.get("/tv/latest")
async def tv_latest(page: int = 1):
    return await _do_latest(page, "tv")


# ---------------- movie details & download
async def _do_movie_details(target: str):
    html, source = await _load_html_smart(target, lambda h: bool(_parse_details(h, target)["poster"]) or bool(_parse_download_items(h, target)))
    details = _parse_details(html, target)
    items = _parse_download_items(html, target)
    out = {"status": bool(details["title"] or items), **details, "movie": target,
           "qualities": [{"quality": it["quality"], "size": it["size"]} for it in items],
           "source": source}
    if "/tvshows/" in target or "/episodes/" in target:
        out["type"] = "tv"
        out["seasons"] = _parse_seasons(html, target)
    return out


@app.get("/movie")
async def movie(url: Optional[str] = None, u: Optional[str] = None, link: Optional[str] = None):
    target = _norm_url(url or u or link or "")
    if not target:
        return JSONResponse(status_code=400, content={"status": False, "error": "url required"})
    if not _host_ok(target):
        return JSONResponse(status_code=400, content={"status": False, "error": "unsupported host", "url": target})
    return await _do_movie_details(target)


async def _dl_core(target: str, trace: int):
    target = _norm_url(target)
    if not target:
        return JSONResponse(status_code=400, content={"status": False, "error": "url required"})
    if not _host_ok(target):
        return JSONResponse(status_code=400, content={"status": False, "error": "unsupported host", "url": target})

    # Direct single download-button page (/zt-links/... or /api-...)
    p = urlsplit(target)
    if "/zt-links/" in p.path or p.path.startswith("/api-"):
        items = [{"quality": _quality(target), "size": "", "link_page": target}]
        ok, bad = await _resolve_items(items, trace)
        return {"status": bool(ok), "type": "link", "url": target,
                "count": len(ok), "downloads": ok,
                **({"failed": bad} if bad else {})}

    html, source = await _load_html_smart(
        target, lambda h: bool(_parse_download_items(h, target)))
    details = _parse_details(html, target)
    items = _parse_download_items(html, target)

    base_info = {"movie": target, **details}
    if not items:
        return JSONResponse(status_code=404, content={
            "status": False, "type": details.get("type", "movie"), **base_info,
            "count": 0, "downloads": [], "error": "no download buttons found on this page"})

    ok, bad = await _resolve_items(items, trace)
    out = {"status": bool(ok), "type": "movie", **base_info,
           "count": len(ok), "downloads": ok}
    if bad:
        out["failed"] = bad
    return out


@app.get("/dl")
async def dl(url: Optional[str] = None, u: Optional[str] = None,
             link: Optional[str] = None, trace: int = 0):
    target = url or u or link
    if not target:
        return HTMLResponse(FORM_HTML)
    return await _dl_core(target, trace)


@app.get("/dl/{full:path}")
async def dl_path(full: str, trace: int = 0):
    return await _dl_core(full, trace)


# ---------------- TV series details & episode download
def _find_season_block(seasons: list[dict], s: int):
    return next((x for x in seasons if x["season"] == s), None)


async def _do_tv_details(target: str):
    html, source = await _load_html_smart(
        target, lambda h: bool(_parse_details(h, target)["title"]))
    details = _parse_details(html, target)
    details["type"] = "tv"
    seasons = _parse_seasons(html, target)
    ep_count = sum(s["count"] for s in seasons)
    return {"status": bool(details["title"] or seasons), "series": target,
            **details, "season_count": len(seasons), "episode_count": ep_count,
            "seasons": seasons, "source": source}


@app.get("/tv")
async def tv_details(url: Optional[str] = None, u: Optional[str] = None):
    target = _norm_url(url or u or "")
    if not target:
        return JSONResponse(status_code=400, content={"status": False, "error": "url required"})
    if not _host_ok(target):
        return JSONResponse(status_code=400, content={"status": False, "error": "unsupported host", "url": target})
    return await _do_tv_details(target)


@app.get("/tv/details")
async def tv_details_alias(url: Optional[str] = None, u: Optional[str] = None):
    return await tv_details(url, u)


async def _tv_dl_core(target: str, season: Optional[int], episode: Optional[int], trace: int):
    target = _norm_url(target)
    if not target:
        return JSONResponse(status_code=400, content={"status": False, "error": "url required"})
    if not _host_ok(target):
        return JSONResponse(status_code=400, content={"status": False, "error": "unsupported host", "url": target})

    series_url = ""
    ep_url = ""
    ep_title = ""
    details = {}
    ep_html = ""

    if "/episodes/" in urlsplit(target).path:
        # Case A: episode URL given directly
        ep_url = target
        async with _new_client() as c:
            try:
                ep_html = await fetch_html(c, ep_url)
            except Exception as e:
                return JSONResponse(status_code=404, content={"status": False, "error": str(e), "url": ep_url})
            soup = BeautifulSoup(ep_html, "html.parser")
            nav = soup.select_one("a.nav-all[href*='/tvshows/']") or \
                soup.select_one("a[href*='/tvshows/']")
            series_url = nav["href"] if nav and nav.get("href") else ""
            # locate season/episode from sidebar list
            seasons_here = _parse_seasons(ep_html, ep_url)
            norm_target = ep_url.rstrip("/")
            for s_blk in seasons_here:
                for e in s_blk["episodes"]:
                    if e["url"].rstrip("/") == norm_target:
                        season = season if season is not None else s_blk["season"]
                        episode = episode if episode is not None else e["episode"]
                        ep_title = e.get("title", "")
                        break
            if not ep_title:
                nt_el = soup.select_one(".now-playing-button")
                ep_title = nt_el.get_text(" ", strip=True) if nt_el else ""
            if season is None or episode is None:
                xm = re.search(r"(\d+)x(\d+)", target)
                if xm:
                    season = season or int(xm.group(1))
                    episode = episode or int(xm.group(2))

            # series metadata from parent series page if available
            if series_url:
                try:
                    sh = await fetch_html(c, series_url, referer=ep_url)
                    details = _parse_details(sh, series_url)
                except Exception:
                    pass
            if not details:
                details = _parse_details(ep_html, ep_url)
    else:
        # Case B: series URL given -> pick episode from season list
        series_url = target
        async with _new_client() as c:
            try:
                sh = await fetch_html(c, series_url)
            except Exception as e:
                return JSONResponse(status_code=404, content={"status": False, "error": str(e), "url": series_url})
            details = _parse_details(sh, series_url)
            seasons = _parse_seasons(sh, series_url)
            if not seasons:
                return JSONResponse(status_code=404, content={
                    "status": False, "series": series_url,
                    "error": "no seasons/episodes list found on this TV series page"})
            if season is None:
                if len(seasons) == 1:
                    season = seasons[0]["season"]
                else:
                    return JSONResponse(status_code=400, content={
                        "status": False, "series": series_url,
                        "error": "This TV series has multiple seasons. Pass season and episode (e.g. &season=1&episode=1).",
                        "available_seasons": [s["season"] for s in seasons]})
            s_blk = _find_season_block(seasons, season)
            if not s_blk:
                return JSONResponse(status_code=404, content={
                    "status": False, "series": series_url, "season": season,
                    "error": "season not found", "available_seasons": [s["season"] for s in seasons]})
            if episode is None:
                return JSONResponse(status_code=400, content={
                    "status": False, "series": series_url, "season": season,
                    "error": "Pass episode number (e.g. &episode=1).",
                    "available_episodes": [e["episode"] for e in s_blk["episodes"]]})
            ep_info = next((e for e in s_blk["episodes"] if e["episode"] == episode), None)
            if not ep_info:
                return JSONResponse(status_code=404, content={
                    "status": False, "series": series_url, "season": season, "episode": episode,
                    "error": "episode not found", "available_episodes": [e["episode"] for e in s_blk["episodes"]]})
            ep_url = ep_info["url"]
            ep_title = ep_info.get("title", "")
            try:
                ep_html = await fetch_html(c, ep_url, referer=series_url)
            except Exception as e:
                return JSONResponse(status_code=404, content={"status": False, "error": str(e), "episode_url": ep_url})

    details["type"] = "tv"
    items = _parse_download_items(ep_html, ep_url)
    base_info = {
        "series": series_url or None, "title": details.get("title", ""),
        "poster": details.get("poster", ""), "imdb_rating": details.get("imdb_rating"),
        "imdb_id": details.get("imdb_id", ""), "year": details.get("year", ""),
        "country": details.get("country", ""), "language": details.get("language", ""),
        "genres": details.get("genres", []), "cast": details.get("cast", []),
        "story": details.get("story", ""),
        "season": season, "episode": episode,
        "episode_title": ep_title, "episode_url": ep_url,
    }
    if not items:
        return JSONResponse(status_code=404, content={
            "status": False, "type": "tv", **base_info, "count": 0, "downloads": [],
            "error": "no download links found on this episode page yet"})

    ok, bad = await _resolve_items(items, trace)
    out = {"status": bool(ok), "type": "tv", **base_info, "count": len(ok), "downloads": ok}
    if bad:
        out["failed"] = bad
    return out


@app.get("/tv/dl")
async def tv_dl(url: Optional[str] = None, u: Optional[str] = None,
                season: Optional[int] = None, episode: Optional[int] = None,
                trace: int = 0):
    return await _tv_dl_core(url or u or "", season, episode, trace)


@app.get("/ep/dl")
async def ep_dl(url: Optional[str] = None, u: Optional[str] = None, trace: int = 0):
    return await _tv_dl_core(url or u or "", None, None, trace)


@app.get("/download")
async def download(url: Optional[str] = None, u: Optional[str] = None):
    target = _norm_url(url or u or "")
    if not target:
        return JSONResponse(status_code=400, content={"error": "url required"})
    async with _new_client() as c:
        html, _, _ = await _race(c, target, lambda t: _drive_from_zt(t))
        drive = _drive_from_zt(html)
    return {"url": drive, "direct": bool(drive)}
