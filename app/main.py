#!/usr/bin/env python3
"""
CineSubz API v8.7  —  single file (app/main.py)
movie -> /zt-links -> drive3/4 landing -> /api/download-data -> landing(2)
      -> CS probe (X-CS-T = bits.ms.HMAC) -> protobuf -> unmangle -> AES -> R2 URL
Deps: fastapi uvicorn httpx cachetools pycryptodome
"""
import os, re, json, time, hmac, random, base64, hashlib, asyncio
from urllib.parse import quote, unquote, urlsplit
from typing import Any, Optional, Callable

import httpx
from fastapi import FastAPI, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, HTMLResponse
from cachetools import TTLCache

try:
    from Crypto.Cipher import AES
    from Crypto.Util.Padding import unpad
    _AES = "pycryptodome"
except Exception:                                    # pragma: no cover
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    _AES = "cryptography"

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

BASE_HEADERS = {
    "user-agent": UA,
    "accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    "accept-language": "en-US,en;q=0.9,si;q=0.8",
    "accept-encoding": "gzip, deflate, br",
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

app = FastAPI(title="CineSubz API", version="8.7.0")
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])


# --------------------------------------------------------------------------- utils
def _new_client(bare: bool = False) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        follow_redirects=True, timeout=httpx.Timeout(40.0, connect=12.0),
        http2=not bare, headers={} if bare else BASE_HEADERS,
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


# --------------------------------------------------------------------------- deobfuscation
def _unescape(s: str) -> str:
    def rep(m):
        t = m.group(1)
        if t[0] == "x":
            try:
                return chr(int(t[1:], 16))
            except Exception:
                return ""
        return {"n": "\n", "t": "\t", "r": "\r", "\\": "\\", "'": "'",
                '"': '"', "0": "\0"}.get(t[0], t)
    return re.sub(r"\\(x[0-9a-fA-F]{2}|.)", rep, s)


def _eval_expr(expr: str, arr: list, base: int):
    """Evaluate the checksum expression with JS parseInt semantics."""
    def sub(m):
        i = int(m.group(1), 16) - base
        if not (0 <= i < len(arr)):
            return "0"
        mm = re.match(r"\s*(-?\d+)", arr[i] or "")
        return mm.group(1) if mm else "0"
    s = re.sub(r"parseInt\(\w+\((0x[0-9a-fA-F]+)\)\)", sub, expr)
    s = s.replace("parseInt", "int")
    try:
        return eval(s, {"__builtins__": {}}, {})
    except Exception:
        return None


def _resolve_array(js: str):
    """Rebuild the rotated string table exactly like the page does."""
    m = re.search(r"function (\w+)\(\)\{const \w+=\[((?:'(?:[^'\\]|\\.)*'\s*,?\s*)+)\];", js, re.S)
    if not m:
        return None, None, False
    fn = m.group(1)
    arr = [_unescape(x) for x in re.findall(r"'((?:[^'\\]|\\.)*)'", m.group(2))]
    mb = re.search(r"=\w+-0x([0-9a-fA-F]+);", js[m.end():m.end() + 400])
    base = int(mb.group(1), 16) if mb else 0
    tail = js[m.end():]
    mt = re.search(r"\(" + re.escape(fn) + r",(0x[0-9a-fA-F]+)\)\)", tail)
    mr = re.search(r"while\(!!\[\]\)\{try\{const \w+=([^;]+);if\(\w+===", tail)
    if not (mt and mr):
        return arr, base, False
    target, expr = int(mt.group(1), 16), mr.group(1)
    for _ in range(len(arr) + 4):
        if _eval_expr(expr, arr, base) == target:
            return arr, base, True
        arr.append(arr.pop(0))
    return arr, base, False


def _probe_keys(js: str):
    arr, base, ok = _resolve_array(js)
    pks, xorkeys, aeskeys = [], [], []
    if arr is not None and base is not None:
        m = re.search(r"csPk\s*=\s*\w+\((0x[0-9a-fA-F]+)\)", js)
        if m:
            i = int(m.group(1), 16) - base
            for off in (0, 1, -1, 2, -2):
                j = i + off
                if 0 <= j < len(arr) and arr[j] and arr[j] not in pks:
                    pks.append(arr[j])
        m = re.search(r"_aa4abd1df7\(_d55720b6e3\([^)]*\),\w+\((0x[0-9a-fA-F]+)\)\)", js)
        if m:
            i = int(m.group(1), 16) - base
            if 0 <= i < len(arr):
                xorkeys.insert(0, arr[i])
        xorkeys += [s for s in arr if re.fullmatch(r"[A-Za-z0-9]{8,24}", s or "")]
    aeskeys = re.findall(r"decrypt\(\w+,'([A-Za-z0-9]{12,40})'\)", js)
    aeskeys += re.findall(r"decrypt\([^,']*,'([A-Za-z0-9]{12,40})'\)", js)

    def uniq(seq, cap):
        out = []
        for s in seq:
            if s and s not in out:
                out.append(s)
        return out[:cap]
    return uniq(pks, 3), uniq(xorkeys, 14), uniq(aeskeys, 4), ok


PAYLOAD_RE = re.compile(r"data\s*:\s*['\"]([0-9a-fA-F]{100,})['\"]")
PAYLOAD_ANY = re.compile(r"\b(0a9[0-9a-fA-F]{150,})\b")


def _payloads(html: str):
    found = [m.group(1) for m in PAYLOAD_RE.finditer(html)]
    if not found:
        found = [m.group(1) for m in PAYLOAD_ANY.finditer(html)]
    out = []
    for p in found:
        p = p.lower()
        if len(p) % 2 == 0 and p not in out:
            out.append(p)
    return out[:10]


# --------------------------------------------------------------------------- crypto
def _read_varint(b, i):
    shift = val = 0
    while i < len(b):
        c = b[i]; i += 1
        val |= (c & 0x7F) << shift
        if not c & 0x80:
            return val, i
        shift += 7
        if shift > 35:
            break
    return None, i


def _pb_fields(buf, depth=0):
    out, i = [], 0
    while i < len(buf):
        tag = buf[i]; i += 1
        if tag == 0:
            break
        wt = tag & 7
        if wt == 2:
            ln, i = _read_varint(buf, i)
            if not ln or i + ln > len(buf):
                break
            val = buf[i:i + ln]; i += ln
            out.append(val)
            if depth < 2:
                out.extend(_pb_fields(val, depth + 1))
        elif wt == 0:
            _, i = _read_varint(buf, i)
        elif wt == 5:
            i += 4
        elif wt == 1:
            i += 8
        else:
            break
    return out


def _unmangle(hexstr: str, key: str):
    rev = hexstr[::-1]
    out = bytearray()
    for i in range(0, len(rev) - 1, 2):
        try:
            b = int(rev[i:i + 2], 16)
        except ValueError:
            b = 0
        out.append(b ^ ord(key[(i // 2) % len(key)]))
    return out.decode("latin-1", "ignore")


def _openssl(data: bytes, password: bytes):
    if not data.startswith(b"Salted__") or len(data) < 32:
        return None
    salt, ct = data[8:16], data[16:]
    d, prev = b"", b""
    while len(d) < 48:
        prev = hashlib.md5(prev + password + salt).digest()
        d += prev
    key, iv = d[:32], d[32:48]
    try:
        if _AES == "pycryptodome":
            pt = AES.new(key, AES.MODE_CBC, iv).decrypt(ct)
        else:
            dec = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
            pt = dec.update(ct) + dec.finalize()
        return unpad(pt, 16)
    except Exception:
        return None


def _try_decrypt(candidate: str, aeskeys) -> Optional[str]:
    if not candidate:
        return None
    variants = []
    if re.fullmatch(r"[0-9a-fA-F]{60,}", candidate):
        variants.append(("hex", candidate))
    if "U2FsdGVkX1" in candidate:
        variants.append(("b64", candidate[candidate.index("U2FsdGVkX1"):]))
    for kind, val in variants:
        for xk in (aeskeys if kind == "hex" else [None]):
            body = _unmangle(val, xk) if xk else val
            try:
                raw = base64.b64decode(body, validate=False)
            except Exception:
                continue
            for ak in aeskeys:
                pt = _openssl(raw, ak.encode())
                if not pt:
                    continue
                try:
                    url = base64.b64decode(pt, validate=False).decode("utf-8", "ignore").strip()
                except Exception:
                    continue
                if url.startswith("http") or url.startswith("/"):
                    return url
    return None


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


# --------------------------------------------------------------------------- probe
BITS = [0x98, 0x80, 0x18, 0x00, 0x10, 0x08]


def _probe_header(bits: int, pk: str) -> str:
    ms = random.randint(150, 2800)
    msg = f"{bits}.{ms}"
    sig = hmac.new(pk.encode(), msg.encode(), hashlib.sha256).hexdigest()[:20]
    return f"{msg}.{sig}"


async def _probe_page(client, page_url, html, trace):
    pks, xorkeys, aeskeys, rot_ok = _probe_keys(html)
    payloads = _payloads(html)
    trace.append({"step": "probe_scan", "pks": pks, "rot_ok": rot_ok,
                  "payloads": len(payloads), "xor_keys": len(xorkeys),
                  "aes_keys": len(aeskeys)})
    if not pks or not payloads:
        return None
    aeskeys = aeskeys or ["NMa97nmUu1C4PE04H6n7rSCk"]

    origin = f"{urlsplit(page_url).scheme}://{urlsplit(page_url).netloc}"
    for pk in pks:
        for bits in BITS:
            for p in payloads:
                hdr = _probe_header(bits, pk)
                try:
                    r = await fetch(
                        client, page_url, method="POST", referer=page_url, attempts=2,
                        extra={"content-type": "application/octet-stream", "x-cs-t": hdr,
                               "origin": origin, "accept": "*/*",
                               "sec-fetch-dest": "empty", "sec-fetch-mode": "cors"},
                        data=bytes.fromhex(p))
                except Exception as e:
                    trace.append({"step": "probe_err", "pk": pk, "bits": bits, "err": str(e)})
                    continue
                if r.status_code == 401:
                    trace.append({"step": "probe_401", "pk": pk, "bits": bits})
                    continue
                if r.status_code != 200:
                    trace.append({"step": "probe_status", "pk": pk, "bits": bits,
                                  "status": r.status_code})
                    continue
                if not r.content or r.content[:1] in (b"{", b"["):
                    continue
                trace.append({"step": "probe_200", "pk": pk, "bits": bits,
                              "bytes": len(r.content)})
                for field in _pb_fields(r.content) + [r.content]:
                    url = _try_decrypt(field.decode("latin-1", "ignore"), aeskeys)
                    if url:
                        trace.append({"step": "decoded", "url": url[:90]})
                        return url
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
    return u


def _api_of(page_url: str) -> str:
    p = urlsplit(page_url)
    q = f"?{p.query}" if p.query else ""
    return f"{p.scheme}://{p.netloc}/api/download-data{p.path}{q}"


async def resolve(client, zt_url: str, trace=None):
    trace = trace if trace is not None else []
    html, src, tried = await _race(client, zt_url, lambda t: _drive_from_zt(t))
    trace.append({"step": "zt", "source": src, "tried": tried, "bytes": len(html)})
    drive = _drive_from_zt(html)
    if not drive:
        raise RuntimeError("no drive link on zt page")
    trace.append({"step": "drive", "url": drive[:110]})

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
            url = await _probe_page(client, page_url, html, trace)
            if url:
                return _clean_url(url), trace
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
            trace.append({"step": "api_empty", "status": ar.status_code})
            break
        p = urlsplit(page_url)
        page_url = nxt if nxt.startswith("http") else f"{p.scheme}://{p.netloc}{nxt}"
        nr = await fetch(client, page_url, referer=page_url)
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
<h2>CineSubz API v8.7</h2>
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
    if "/zt-links/" in target:
        links = [{"quality": _quality(target), "zt_page": target}]
        html, source = "", "zt"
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
    return {"ok": True, "crypto": _AES, "time": int(time.time())}
