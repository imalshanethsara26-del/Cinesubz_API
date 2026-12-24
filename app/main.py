#!/usr/bin/env python3
"""
CineSubz API v8.8 — fixed resolver (app/main.py)
movie -> /zt-links -> drive3/4 landing -> /api/download-data -> landing(2)
      -> CS probe (X-CS-T = bits.ms.HMAC) -> page's own protobuf+AES decoder (via quickjs) -> R2 URL

Deps:
    pip install fastapi uvicorn httpx cachetools pycryptodome quickjs

NOTE:
  - Pycryptodome is optional now for decoding (page JS runs inside quickjs),
    but keeping it doesn't hurt.
  - quickjs.Context is created per page load inside a single coroutine (no cross-thread sharing).
"""
import os, re, json, time, hmac, random, base64, hashlib, asyncio
from urllib.parse import quote, unquote, urlsplit
from typing import Any, Callable, Optional

import httpx
from fastapi import FastAPI, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, HTMLResponse
from cachetools import TTLCache

try:
    import quickjs
except ImportError as e:                                # pragma: no cover
    raise RuntimeError("Install quickjs first: pip install quickjs") from e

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
JS_PROBE_BITS = (0, 0x80)     # never set 0x100 -> server flags as {"e":"auto"} bot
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

MAX_HOPS = 3
CACHE: TTLCache = TTLCache(maxsize=256, ttl=1200)
LOCKS: dict[str, asyncio.Lock] = {}

app = FastAPI(title="CineSubz API", version="8.8.0")
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])


# --------------------------------------------------------------------------- utils
def _new_client(bare: bool = False) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        follow_redirects=True, timeout=httpx.Timeout(40.0, connect=12.0),
        http2=False, headers={} if bare else BASE_HEADERS,
        limits=httpx.Limits(max_connections=24),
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
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", s or "")).strip()


def _quality(blob: str) -> str:
    m = re.search(r"(\d{3,4})\s*p\b", blob or "", re.I)
    return f"{m.group(1)}p" if m else ""


def _norm_url(u: str) -> str:
    u = unquote((u or "").strip())
    if not u:
        return u
    if not re.match(r"^https?://", u, re.I):
        u = "https://" + u.lstrip("/")
    return u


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


# --------------------------------------------------------------------------- racing transport
def _jobs(url: str):
    p = urlsplit(url)
    stamp = int(time.time() * 1000)
    alt = (p.netloc.replace("cinesubz.net", "cinesubz.lk") if "cinesubz.net" in p.netloc
           else p.netloc.replace("cinesubz.lk", "cinesubz.net"))
    path = p.path + (f"?{p.query}" if p.query else "")
    enc = quote(url, safe="")
    jobs = [
        ("plain", url, {"user-agent": PLAIN, "accept": "*/*",
                        "accept-language": "en-US,en;q=0.9"}, True),
        ("googlebot", url, {"user-agent": GOOGLEBOT}, True),
        ("direct", url, {}, False),
        ("nocache", f"{p.scheme}://{p.netloc}{path}?_={stamp}",
         {"cache-control": "no-cache", "pragma": "no-cache"}, True),
        ("althost", f"{p.scheme}://{alt}{path}?_={stamp}", {}, True),
        ("jina", JINA + url, {"accept": "text/plain", "x-respond-with": "markdown"}, True),
    ]
    for name, base in PROXIES:
        jobs.append((name, base + enc, {"accept": "*/*"}, True))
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


PAYLOAD_RE = re.compile(r"data\s*:\s*['\"]([0-9a-fA-F]{100,})['\"]")
PAYLOAD_ANY = re.compile(r"\b(0a9[0-9a-fA-F]{150,})")


def _payloads(html: str):
    found = [m.group(1) for m in PAYLOAD_RE.finditer(html or "")]
    found += [m.group(1) for m in PAYLOAD_ANY.finditer(html or "")]
    out = []
    for p in found:
        p = p.lower()
        if len(p) % 2 == 0 and p not in out:
            out.append(p)
    return out[:40]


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


# --------------------------------------------------------------------------- live JS decoder
# Site rotates string-table, helper names, unmangle order/params and AES key on every load.
# So we run the page's OWN protobuf + CryptoJS + decode function inside an embedded JS VM.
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

    # resolve all local/global aliases of decoder and bind them on globalThis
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
        # finished all payloads for this bits value

    if found:
        return found[0], found[1:]
    return None


# --------------------------------------------------------------------------- resolver
ZT_SELF = re.compile(r'<a[^>]+id=["\']link["\'][^>]+href=["\']([^"\']+)', re.I)
ZT_SELF2 = re.compile(r'href=["\'](https://google\.com/server[^"\']+)', re.I)
ZT_SELF3 = re.compile(r'(https://drive\d?\.csplayer2\.space/[^"\'\s<>\)\]\},]+)')


def _drive_from_zt(html: str):
    href = None
    for rx in (ZT_SELF, ZT_SELF2, ZT_SELF3):
        m = rx.search(html or "")
        if m:
            href = m.group(1)
            break
    if not href:
        return None
    u = href.strip().rstrip(")』],.")
    u = re.sub(r"^https://google\.com/server(\d+)(?:/1:)?/",
               r"https://drive3.csplayer2.space/server\1/", u)
    if "ext=" not in u:
        u = re.sub(r"\.mp4(\?|$)", r"?ext=mp4\1", u)
        u = re.sub(r"\.mkv(\?|$)", r"?ext=mkv\1", u)
        u = u.replace("?ext=mp4?", "?ext=mp4&")
        u = u.replace("?ext=mkv?", "?ext=mkv&")
    return u


def _api_of(page_url: str) -> str:
    p = urlsplit(page_url)
    q = f"?{p.query}" if p.query else ""
    return f"{p.scheme}://{p.netloc}/api/download-data{p.path}{q}"


async def resolve(client, zt_url: str, trace=None):
    trace = trace if trace is not None else []
    try:
        r0 = await fetch(client, zt_url, referer=BASE + "/", attempts=2)
        html = r0.text
    except Exception:
        html = ""
    drive = _drive_from_zt(html)
    if not drive:
        html, src, tried = await _race(client, zt_url, lambda t: _drive_from_zt(t))
        trace.append({"step": "zt_race", "source": src, "tried": tried})
        drive = _drive_from_zt(html)
    if not drive:
        raise RuntimeError("no drive link on zt page")
    trace.append({"step": "drive", "url": drive[:120]})

    r = await fetch(client, drive, referer="https://drive3.csplayer2.space/")
    page_url, html = str(r.url), r.text
    if not _payloads(html):
        alt, src2, _ = await _race(client, page_url, lambda t: _payloads(t))
        if alt:
            html = alt
            trace.append({"step": "landing_retry", "source": src2})

    for hop in range(MAX_HOPS):
        trace.append({"step": "hop", "n": hop, "url": page_url[:110], "bytes": len(html)})
        if _payloads(html):
            got = await _probe_page(client, page_url, html, trace)
            if got:
                best, others = got
                u, mirrors, safe = _clean_url(best)
                merged = list(dict.fromkeys(list(mirrors) + [x for x in others if x != u]))
                return (u, merged, safe), trace
            # probe failed on this page: do NOT blindly loop forever without noting it
            trace.append({"step": "probe_failed_on_page", "url": page_url[:90]})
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
        if not nxt:
            trace.append({"step": "api_empty", "status": ar.status_code, "body": ar.text[:120]})
            break
        p = urlsplit(page_url)
        nxt_url = nxt if nxt.startswith("http") else f"{p.scheme}://{p.netloc}{nxt}"
        nr = await fetch(client, nxt_url, referer=page_url)
        html = nr.text
        page_url = str(nr.url)

    raise RuntimeError("resolve exhausted without R2 url")


async def resolve_cached(zt_url: str, trace=None):
    if zt_url in CACHE:
        return CACHE[zt_url]
    lock = LOCKS.setdefault(zt_url, asyncio.Lock())
    async with lock:
        if zt_url in CACHE:
            return CACHE[zt_url]
        async with _new_client() as c:
            out = await resolve(c, zt_url, trace)
        CACHE[zt_url] = out
        return out


# --------------------------------------------------------------------------- site parsers
def _cards(html: str):
    out = []
    for block in re.findall(r"<article.*?</article>", html, re.S | re.I):
        href = _first(r'href=["\']([^"\']+)["\']', block)
        title = _first(r'<h2[^>]*>(.*?)</h2>', block) or _first(r'title=["\']([^"\']+)', block)
        poster = _first(r'(?:src|data-src)=["\']([^"\']+\.(?:jpg|jpeg|png|webp))', block)
        if href:
            out.append({"title": _strip(title or ""), "url": href,
                        "poster": poster or "", "quality": _quality(block)})
    return out


ZT_HREF = re.compile(r'<a[^>]+href=["\']([^"\']*?/zt-links/[^"\']+)["\'][^>]*>(.*?)</a>', re.S | re.I)
ZT_ANY = re.compile(r'(?:https?://[^"\'\s<>()\]]+)?/zt-links/([A-Za-z0-9]{4,})/?', re.I)


def _zt_links(html: str):
    out, seen = [], set()
    for m in ZT_HREF.finditer(html):
        href, inner = m.group(1), _strip(m.group(2))
        q = _quality(inner) or _quality(html[max(0, m.start() - 300):m.start()])
        if href not in seen:
            seen.add(href)
            out.append({"quality": q, "zt_page": href})
    if not out:
        for m in ZT_ANY.finditer(html):
            url = f"{BASE}/zt-links/{m.group(1)}/"
            if url in seen:
                continue
            seen.add(url)
            out.append({"quality": _quality(html[max(0, m.start() - 300):m.start() + 40]),
                        "zt_page": url})
    return out


def _title_of(html: str) -> str:
    return _strip(_first(r'<meta property="og:title" content="([^"]+)"', html) or
                  _first(r'^Title:\s*(.+)$', html) or
                  _first(r'<h1[^>]*>(.*?)</h1>', html) or "")


def _poster_of(html: str) -> str:
    return _first(r'<meta property="og:image" content="([^"]+)"', html) or ""


# --------------------------------------------------------------------------- endpoints
FORM_HTML = """<!doctype html><meta charset=utf-8>
<title>CineSubz API</title>
<style>body{background:#0a0a0a;color:#eee;font:16px system-ui;padding:40px;max-width:640px;margin:auto}
input{width:100%;padding:12px;border-radius:8px;border:1px solid #333;background:#141414;color:#fff}
button{margin-top:12px;padding:12px 22px;border:0;border-radius:8px;background:#dc2626;color:#fff;font-weight:600;cursor:pointer}
a{color:#ef4444}code{background:#1a1a1a;padding:2px 6px;border-radius:4px}</style>
<h2>CineSubz API v8.8</h2>
<p>මූවි පේජ් URL එක දාන්න:</p>
<form action="/dl" method="get"><input name="url" placeholder="https://cinesubz.net/movies/..." autofocus><button>Get links</button></form>
<p style="margin-top:24px;font-size:13px;color:#888">වෙනත්: <code>/search?q=</code> · <code>/latest</code> · <code>/movie?url=</code> · <code>/dl?url=&amp;trace=1</code></p>"""


@app.get("/", response_class=HTMLResponse)
async def root():
    return HTMLResponse(FORM_HTML)


@app.get("/search")
async def search(q: str = Query(..., min_length=2)):
    async with _new_client() as c:
        r = await fetch(c, f"{BASE}/?s={quote(q)}", referer=BASE + "/")
        return {"query": q, "count": len(_cards(r.text)), "results": _cards(r.text)}


@app.get("/latest")
async def latest(page: int = 1):
    url = f"{BASE}/movies/page/{page}/" if page > 1 else f"{BASE}/movies/"
    async with _new_client() as c:
        r = await fetch(c, url, referer=BASE + "/")
        return {"page": page, "count": len(_cards(r.text)), "results": _cards(r.text)}


@app.get("/movie")
async def movie(url: Optional[str] = None, u: Optional[str] = None, link: Optional[str] = None):
    target = _norm_url(url or u or link or "")
    if not target:
        return JSONResponse(status_code=400, content={"error": "url required"})
    async with _new_client() as c:
        html, source, tried = await _race(c, target, lambda t: _zt_links(t))
    links = _zt_links(html)
    return {"status": bool(links), "movie": target, "title": _title_of(html),
            "poster": _poster_of(html), "count": len(links), "qualities": links,
            "source": source, "tried": tried, "html_len": len(html)}


async def _dl_core(target: str, trace: int):
    target = _norm_url(target)
    if not target:
        return JSONResponse(status_code=400, content={"error": "url required"})
    if not _host_ok(target):
        return JSONResponse(status_code=400, content={"error": "unsupported host", "url": target})

    tried: list = []
    html, source = "", ""
    if "/zt-links/" in target:
        links = [{"quality": _quality(target), "zt_page": target}]
        source = "zt"
    else:
        async with _new_client() as c:
            html, source, tried = await _race(c, target, lambda t: _zt_links(t))
        links = _zt_links(html)

    if not links:
        snippet = ""
        m = re.search(r"Links", html or "")
        if m:
            snippet = re.sub(r"\s+", " ", (html or "")[m.start():m.start() + 300])
        return JSONResponse(status_code=404, content={
            "status": False, "movie": target, "error": "no zt-links on page",
            "source": source, "tried": tried, "html_len": len(html), "snippet": snippet})

    async def one(item):
        zt = item["zt_page"]
        if not zt.startswith("http"):
            zt = BASE + zt
        tr: list[Any] = []
        try:
            (u, mirrors, safe), t = await resolve_cached(zt, tr)
            return {"quality": item["quality"] or _quality(u),
                    "url": u, "r2_url": u if "r2.cloudflarestorage.com" in u else None,
                    "mirrors": mirrors, "safe_url": safe,
                    **({"trace": t} if trace else {})}
        except Exception as e:
            return {"quality": item["quality"], "zt_page": zt,
                    "error": str(e), **({"trace": tr} if trace else {})}

    results = await asyncio.gather(*(one(i) for i in links))
    ok = [x for x in results if x.get("url")]
    bad = [x for x in results if not x.get("url")]
    return {"status": bool(ok), "movie": target, "title": _title_of(html),
            "poster": _poster_of(html), "source": source, "count": len(ok),
            "downloads": ok, "failed": bad,
            "fallback_links": [i["zt_page"] for i in links]}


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


@app.get("/download")
async def download(url: Optional[str] = None, u: Optional[str] = None):
    target = _norm_url(url or u or "")
    if not target:
        return JSONResponse(status_code=400, content={"error": "url required"})
    async with _new_client() as c:
        html, src, _ = await _race(c, target, lambda t: _drive_from_zt(t))
        drive = _drive_from_zt(html)
    return {"url": drive, "direct": bool(drive), "source": src}


@app.get("/health")
async def health():
    return {"ok": True, "engine": "quickjs", "time": int(time.time())}
