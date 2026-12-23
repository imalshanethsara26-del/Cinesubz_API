"""
CineSubz API — එක file එකේ.

  GET /dl?movie=<movie url>          <-- ඒ ෆිල්ම් එකේ හැම quality එකකම අවසාන ලින්ක්
  GET /search?q=ramayana
  GET /latest?page=1
  GET /movie?url=<movie url>
  GET /download?movie=|?zt=|?drive=
  GET /debug?drive=<drive url>

Run:  uvicorn main:app --host 0.0.0.0 --port ${PORT:-8000}
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import html as htmlmod
import logging
import os
import random
import re
import time
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator, Awaitable, Callable
from urllib.parse import urlparse

import httpx
from Crypto.Cipher import AES
from fastapi import FastAPI, HTTPException, Query

# ---------------------------------------------------------------- config
BASE = os.getenv("CINESUBZ_BASE_URL", "https://cinesubz.net").rstrip("/")
UA = os.getenv(
    "CINESUBZ_USER_AGENT",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
)
DIRECT_TTL = int(os.getenv("CINESUBZ_DIRECT_TTL", str(11 * 3600)))
BROWSER = os.getenv("ENABLE_BROWSER", "0") == "1"
PORT = int(os.getenv("PORT", "8000"))
QUALITIES = ("2160p", "1080p", "720p", "480p", "360p")
ALPHA = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/="

log = logging.getLogger("cinesubz")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

_NAV = {
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,"
              "image/webp,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
    "Upgrade-Insecure-Requests": "1",
    "sec-ch-ua": '"Chromium";v="131", "Not_A Brand";v="24", "Google Chrome";v="131"',
    "sec-ch-ua-mobile": "?0",
    "sec-ch-ua-platform": '"Windows"',
    "sec-fetch-dest": "document",
    "sec-fetch-mode": "navigate",
    "sec-fetch-site": "same-origin",
    "sec-fetch-user": "?1",
}
_XHR = {
    "Accept": "*/*",
    "Accept-Language": "en-US,en;q=0.9",
    "sec-ch-ua": _NAV["sec-ch-ua"],
    "sec-ch-ua-mobile": "?0",
    "sec-ch-ua-platform": '"Windows"',
    "sec-fetch-dest": "empty",
    "sec-fetch-mode": "cors",
    "sec-fetch-site": "same-origin",
}


# ---------------------------------------------------------------- cache
class TTLCache:
    def __init__(self) -> None:
        self._d: dict[str, tuple[float, Any]] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    def get(self, k: str) -> Any | None:
        v = self._d.get(k)
        if not v or v[0] < time.time():
            self._d.pop(k, None)
            return None
        return v[1]

    def set(self, k: str, v: Any, ttl: float) -> None:
        self._d[k] = (time.time() + ttl, v)

    def drop(self, k: str) -> None:
        self._d.pop(k, None)

    def sweep(self) -> None:
        now = time.time()
        for k in [k for k, v in self._d.items() if v[0] < now]:
            self._d.pop(k, None)
        for k in [k for k, v in self._locks.items() if not v.locked()]:
            self._locks.pop(k, None)

    async def get_or_compute(
        self, key: str, ttl: float, factory: Callable[[], Awaitable[Any]]
    ) -> tuple[Any, bool]:
        hit = self.get(key)
        if hit is not None:
            return hit, True
        lock = self._locks.setdefault(key, asyncio.Lock())
        async with lock:
            hit = self.get(key)
            if hit is not None:
                return hit, True
            value = await factory()
            self.set(key, value, ttl)
            self.sweep()
            return value, False


cache = TTLCache()
# keys page එකට වෙනස් වෙනවා -> මේක last-resort fallback එකක් විතරයි
_keys = {
    "hmac": os.getenv("CINESUBZ_HMAC_KEY", "QJUxDTbJL8c4GwGbbgZtz8mV"),
    "aes": os.getenv("CINESUBZ_AES_KEY", "nhjbd.Zcvrbg"),
}
_keys_lock = asyncio.Lock()
_client: httpx.AsyncClient | None = None


@asynccontextmanager
async def lifespan(_: FastAPI):
    global _client
    _client = httpx.AsyncClient(
        timeout=httpx.Timeout(30.0, connect=15.0),
        follow_redirects=True,
        http2=True,
        limits=httpx.Limits(max_connections=20, max_keepalive_connections=10),
        headers={"User-Agent": UA},
    )
    try:
        await _client.get(BASE + "/")          # cookie warm-up
    except Exception:                          # noqa: BLE001
        log.warning("warm-up failed")
    yield
    await _client.aclose()


app = FastAPI(title="CineSubz API", version="2.1", lifespan=lifespan)


def http() -> httpx.AsyncClient:
    assert _client is not None
    return _client


async def get_text(url: str, referer: str | None = None, tries: int = 3) -> str:
    hdrs = dict(_NAV)
    if referer:
        hdrs["Referer"] = referer
    last = ""
    for i in range(tries):
        r = await http().get(url, headers=hdrs)
        if r.status_code == 200:
            return r.text
        last = str(r.status_code)
        if r.status_code in (403, 429, 502, 503, 504):
            await asyncio.sleep(1.2 * (i + 1))
            continue
        break
    raise HTTPException(502, f"fetch failed ({last}): {url}")


# ---------------------------------------------------------------- crypto
def _evp(pw: bytes, salt: bytes, n: int = 48) -> bytes:
    out, prev = b"", b""
    while len(out) < n:
        prev = hashlib.md5(prev + pw + salt).digest()
        out += prev
    return out[:n]


def aes_decrypt(blob_b64: str, passphrase: str) -> str:
    raw = base64.b64decode(blob_b64)
    if raw[:8] != b"Salted__":
        raise ValueError("not openssl blob")
    kv = _evp(passphrase.encode(), raw[8:16])
    pt = AES.new(kv[:32], AES.MODE_CBC, kv[32:]).decrypt(raw[16:])
    pad = pt[-1]
    if not 1 <= pad <= 16:
        raise ValueError("bad padding")
    return pt[:-pad].decode()


def unmangle(text: str) -> str:
    t = text[::-1]
    t = "".join(c for i, c in enumerate(t) if i % 4 != 3)
    t = "".join(ALPHA[(ALPHA.index(c) - 26) % 65] if c in ALPHA else c for c in t)
    a = list(t)
    for i in range(0, len(a) - 1, 2):
        a[i], a[i + 1] = a[i + 1], a[i]
    return "".join(a)


async def pb_fields(buf: bytes) -> AsyncIterator[bytes]:
    """protobuf message එකේ හැම length-delimited field එකක්ම."""
    i, n = 0, len(buf)
    while i < n:
        tag, sh = 0, 0
        while i < n:
            b = buf[i]
            i += 1
            tag |= (b & 0x7F) << sh
            sh += 7
            if not b & 0x80:
                break
        wt = tag & 7
        if wt == 2:
            ln, sh = 0, 0
            while i < n:
                b = buf[i]
                i += 1
                ln |= (b & 0x7F) << sh
                sh += 7
                if not b & 0x80:
                    break
            yield buf[i:i + ln]
            i += ln
        elif wt == 0:
            while i < n and buf[i] & 0x80:
                i += 1
            i += 1
        elif wt == 5:
            i += 4
        elif wt == 1:
            i += 8
        else:
            return


def probe(key: str, bits: int = 0x80) -> str:
    msg = f"{bits}.{random.randint(400, 4000)}"
    return msg + "." + hmac.new(key.encode(), msg.encode(), hashlib.sha256).hexdigest()[:20]


_ALNUM_RE = re.compile(r"'([A-Za-z0-9._]{8,32})'")
_DOTTED_RE = re.compile(r"^[a-z]{3,12}\.[A-Za-z0-9]{4,16}$")
_MIXED_RE = re.compile(r"^(?=.*[A-Z])[A-Za-z0-9]{10,26}$")
_B64LIKE_RE = re.compile(r"^[A-Za-z0-9]{20,30}$")


def blobs_of(body: str) -> list[str]:
    return list(dict.fromkeys(re.findall(r"(0a91[0-9a-f]{200,})", body)))


def hmac_candidates(js: str) -> list[str]:
    raw = list(dict.fromkeys(_ALNUM_RE.findall(js)))
    picked = [x for x in raw if _MIXED_RE.match(x) and not _DOTTED_RE.match(x)]
    return list(dict.fromkeys([*picked, _keys["hmac"]]))


def aes_candidates(js: str) -> list[str]:
    raw = list(dict.fromkeys(_ALNUM_RE.findall(js)))
    picked = [x for x in raw if _DOTTED_RE.match(x)]
    return list(dict.fromkeys([*picked, _keys["aes"]]))


def split_extras(url: str) -> dict[str, Any]:
    mirrors, safe = [], None
    m = re.search(r"#m=([^#]*)$", url)
    if m:
        mirrors = [x for x in m.group(1).split(",") if x]
        url = url[: m.start()]
    s = re.search(r"#s=([^#]*)$", url)
    if s:
        safe = s.group(1)
        url = url[: s.start()]
    return {"url": url, "mirrors": mirrors, "safe_url": safe}


# ---------------------------------------------------------------- scrape
_CARD = re.compile(r'href="(https://cinesubz\.net/movies/[^"/]+/)"\s+title="([^"]*)"', re.S)
_ZT = re.compile(r'(/zt-links/[A-Za-z0-9_-]+/)"[^>]*>(.*?)</a>', re.S | re.I)
_TGO = re.compile(r'href="([^"]*(?:/tgo/|t\.me/|telegram\.me/)[^"]*)"', re.I)
_NONCE = re.compile(r'"nonce":"([A-Za-z0-9]{6,20})"')

_SRV = {f"https://google.com/server{n}/1:/": f"https://drive3.csplayer2.space/server{n}/"
        for n in range(1, 6)}
_SRV["https://google.com/server6/"] = "https://drive3.csplayer2.space/server6/"
_SRV["https://google.com/server7/"] = "https://drive3.csplayer2.space/server7/"


def _decode_tgo(url: str) -> str:
    m = re.search(r"/tgo/([A-Za-z0-9+/=_-]+)", url)
    if not m:
        return url
    p = m.group(1).replace("-", "+").replace("_", "/")
    p += "=" * (-len(p) % 4)
    try:
        d = base64.b64decode(p).decode("utf-8", "ignore").strip()
        return d if d.startswith("http") else url
    except Exception:                                          # noqa: BLE001
        return url


def cards(page: str) -> list[dict[str, Any]]:
    out, seen = [], set()
    for m in _CARD.finditer(page):
        url = m.group(1)
        if url in seen:
            continue
        seen.add(url)
        title = htmlmod.unescape(m.group(2))
        w = page[m.end(): m.end() + 1200]
        p = re.search(r'src="(https://cinesubz\.net/wp-content/uploads/[^"]+)"', w)
        im = re.search(r'imdb-score[^>]*>\s*([\d.]+)', w) or re.search(r"★\s*([\d.]+)", w)
        q = re.search(r'(?:data-quality|badge-quality)[^>]*>\s*([^<]{2,12})<', w)
        y = re.search(r"\((\d{4})\)", title)
        out.append({
            "title": title, "url": url,
            "slug": url.rstrip("/").rsplit("/", 1)[-1],
            "poster": p.group(1) if p else None,
            "imdb": float(im.group(1)) if im else None,
            "quality": q.group(1).strip() if q else None,
            "year": int(y.group(1)) if y else None,
        })
    return out


def movie_details(url: str, body: str) -> dict[str, Any]:
    t = re.search(r"<h3>(.*?)</h3>", body, re.S) or re.search(r"<h1[^>]*>(.*?)</h1>", body, re.S)
    d = re.search(r'<div[^>]*class="[^"]*details-desc[^"]*"[^>]*>(.*?)</div>', body, re.S)
    p = re.search(r'class="[^"]*poster-img[^"]*"[^>]*src="([^"]+)"', body)

    links, seen = [], set()
    for m in _ZT.finditer(body):
        zt = BASE + m.group(1)
        if zt in seen:
            continue
        seen.add(zt)
        meta = re.sub(r"\s+", " ", htmlmod.unescape(re.sub(r"<[^>]+>", " ", m.group(2)))).strip()
        q = next((x for x in QUALITIES if x in meta.lower()), None)
        size = re.search(r"([\d.]+\s*(?:GB|MB))", meta, re.I)
        links.append({"zt": zt, "quality": q,
                      "size": size.group(1) if size else None, "label": meta})

    tg = []
    for m in _TGO.finditer(body):
        dec = _decode_tgo(htmlmod.unescape(m.group(1)))
        if dec.startswith("http") and dec not in tg:
            tg.append(dec)

    return {
        "url": url,
        "title": htmlmod.unescape(re.sub(r"<[^>]+>", "", t.group(1)).strip()) if t else None,
        "poster": p.group(1) if p else None,
        "description": htmlmod.unescape(re.sub(r"<[^>]+>", "", d.group(1))).strip() if d else None,
        "links": links,
        "telegram_links": tg,
    }


def normalize_query(q: str) -> list[str]:
    cleaned = re.sub(r"\s+", " ", q).strip()
    stripped = re.sub(r"\b(sinhala|subtitles?|sub|cam|hdrip|web-?dl|bluray|\d{3,4}p)\b",
                      " ", cleaned, flags=re.I)
    stripped = re.sub(r"\(\d{4}\)", " ", stripped)
    stripped = re.sub(r"\s+", " ", stripped).strip(" -_/")
    out = [cleaned]
    if stripped and stripped.lower() != cleaned.lower():
        out.append(stripped)
    return list(dict.fromkeys(c for c in out if len(c) >= 2))


def parse_search(data: Any, query: str) -> list[dict[str, Any]]:
    entries = [(str(k), v) for k, v in data.items()
               if isinstance(v, dict) and str(k).isdigit()] if isinstance(data, dict) else []
    tokens = [t for t in re.findall(r"[a-z0-9]+", query.lower()) if len(t) > 1]
    items = []
    for pid, item in entries:
        extra = item.get("extra") or {}
        url = str(item.get("url") or "")
        title = htmlmod.unescape(str(item.get("title") or "")).strip()
        slug = url.rstrip("/").rsplit("/", 1)[-1] if url else ""
        try:
            imdb = float(str(extra.get("imdb")).strip()) if extra.get("imdb") else None
        except ValueError:
            imdb = None
        y = re.search(r"\d{4}", str(extra.get("date") or ""))
        items.append({
            "id": int(pid), "title": title, "url": url, "slug": slug,
            "poster": item.get("img"), "year": int(y.group(0)) if y else None,
            "imdb": imdb, "runtime": extra.get("runtime"), "genres": extra.get("genres"),
            "_s": sum(1 for t in tokens if t in f"{title} {slug}".lower()),
        })
    items.sort(key=lambda x: x["_s"], reverse=True)
    for it in items:
        it.pop("_s", None)
    return items


def rewrite_drive(url: str, js: str) -> str:
    pairs: dict[str, str] = {}
    for m in re.finditer(r'search:\[([^\]]*)\]\s*,\s*replace:"([^"]+)"', js):
        for s in re.findall(r'"([^"]+)"', m.group(1)):
            pairs[s] = m.group(2)
    for a, b in (pairs or _SRV).items():
        if url.startswith(a):
            url = b + url[len(a):]
            break
    else:
        url = url.replace("srilank222", "srilanka2222").replace(
            "https://tsadsdaas.me/", "http://tdsdfasdaddd.me/")
    for ext in ("mp4", "mkv"):
        mk = f".{ext}?bot=cscloud2bot&code="
        if mk in url:
            return url.replace(mk, f"?ext={ext}&bot=cscloud2bot&code=")
        if f".{ext}" in url:
            return url.replace(f".{ext}", f"?ext={ext}", 1)
    return url.replace(".zip", "?ext=zip", 1)


async def zt_to_drive(zt: str) -> str:
    body = await get_text(zt, referer=BASE + "/")
    m = re.search(r'id="link"[^>]*href="([^"]+)"', body)
    if not m:
        raise HTTPException(502, "no link on zt page")
    return rewrite_drive(m.group(1), body)


def allowed_drive(url: str) -> bool:
    return (urlparse(url).hostname or "").lower().endswith("csplayer2.space")


# ---------------------------------------------------------------- resolvers
async def resolve_http(drive_url: str, diag: dict[str, Any] | None = None) -> dict[str, Any]:
    body = await get_text(drive_url, referer=BASE + "/")
    blobs = blobs_of(body)
    if diag is not None:
        diag.update(blobs=len(blobs))
    if not blobs:
        raise HTTPException(502, "no download payloads (page changed or IP blocked)")

    hmac_try = hmac_candidates(body)
    aes_try = aes_candidates(body)
    if diag is not None:
        diag.update(hmac_try=hmac_try, aes_try=aes_try)

    origin = "{0.scheme}://{0.netloc}".format(urlparse(drive_url))
    hdrs = {**_XHR, "Content-Type": "text/plain", "Referer": drive_url, "Origin": origin}

    async def post(blob: str, key: str, bits: int = 0x80) -> httpx.Response:
        return await http().post(drive_url, content=bytes.fromhex(blob),
                                 headers={**hdrs, "X-CS-T": probe(key, bits)})

    async with _keys_lock:
        good = first = None
        denied = 0
        # 1) හරි HMAC key එකක් හොයනවා (401 = වැරදි key, දිගටම try)
        for bits in (0x80, 0x00):
            for hk in hmac_try:
                r = await post(blobs[0], hk, bits)
                if diag is not None and first is None:
                    diag.update(first_status=r.status_code, first_body=r.text[:200])
                if r.status_code == 200:
                    good, first = hk, r
                    if diag is not None:
                        diag.update(hmac_ok=hk, bits_ok=bits)
                    break
                if r.status_code == 401:
                    denied += 1
                    continue
                if r.status_code == 403:
                    try:
                        e = r.json()
                    except Exception:                          # noqa: BLE001
                        e = {}
                    if e.get("e") == "list":
                        raise HTTPException(403, "network blocked by origin")
                    if e.get("e") == "rate":
                        await asyncio.sleep(min(int(e.get("retryAfter", 10)), 12))
                    continue
                break
            if good:
                break

        if not good or first is None:
            raise HTTPException(
                401, f"probe rejected ({denied} keys tried) - keys rotated? see /debug")
        _keys["hmac"] = good

    # 2) හැම blob + හැම AES key එකක්ම try
    for idx, blob in enumerate(blobs):
        r = first if idx == 0 else await post(blob, good)
        if r.status_code != 200:
            continue
        async for field in pb_fields(r.content):
            try:
                inner = unmangle(field.decode())
            except Exception:                                  # noqa: BLE001
                continue
            for ak in aes_try:
                try:
                    url = base64.b64decode(aes_decrypt(inner, ak)).decode()
                except Exception:                              # noqa: BLE001
                    continue
                if url.startswith("http"):
                    _keys["aes"] = ak
                    return split_extras(url)
    raise HTTPException(502, "could not decode a direct link")


def _browser_sync(drive_url: str) -> dict[str, Any]:
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        b = p.chromium.launch(headless=True, args=[
            "--disable-blink-features=AutomationControlled",
            "--disable-dev-shm-usage", "--no-sandbox"])
        ctx = b.new_context(user_agent=UA, viewport={"width": 1366, "height": 900}, locale="en-US")
        ctx.add_init_script(
            "Object.defineProperty(navigator,'webdriver',{get:()=>undefined});"
            "window.__o=[];const _o=window.open;"
            "window.open=function(u,t,f){window.__o.push(u);return _o.call(window,u,t,f)};")
        pg = ctx.new_page()
        try:
            pg.goto(drive_url, wait_until="domcontentloaded", timeout=45000)
            pg.wait_for_selector("button.direct-download", timeout=20000)
            pg.click("button.direct-download", timeout=15000)
            pg.wait_for_timeout(3500)
            urls = pg.evaluate("window.__o") or []
        finally:
            ctx.close()
            b.close()
    if not urls:
        raise HTTPException(502, "browser got no link")
    return split_extras(urls[-1])


async def _resolve(drive_url: str, strategy: str) -> dict[str, Any]:
    if drive_url.startswith("https://t.me/") or "telegram" in drive_url:
        return {"kind": "telegram", "url": drive_url}
    order = {"http": ["http"], "browser": ["browser"],
             "auto": ["http", "browser"] if BROWSER else ["http"]}[strategy]
    errors: list[str] = []
    for mode in order:
        try:
            res = await (resolve_http(drive_url) if mode == "http"
                         else asyncio.to_thread(_browser_sync, drive_url))
            return {**res, "kind": "direct", "via": mode,
                    "expires_in": DIRECT_TTL, "source_page": drive_url}
        except HTTPException as e:
            errors.append(f"{mode}: {e.detail}")
            log.warning("%s failed %s -> %s", mode, drive_url, e.detail)
        except Exception as e:                                 # noqa: BLE001
            errors.append(f"{mode}: {type(e).__name__}: {e}")
            log.exception("%s crashed", mode)
    raise HTTPException(502, {"errors": errors})


def cache_key(target: str) -> str:
    return "dl:" + re.sub(r"\W+", "", target)[-32:]


async def _resolve_cached(zt: str, strategy: str) -> tuple[dict[str, Any], bool]:
    key = cache_key(zt)

    async def compute() -> dict[str, Any]:
        return await _resolve(await zt_to_drive(zt), strategy)

    return await cache.get_or_compute(key, DIRECT_TTL, compute)


# ---------------------------------------------------------------- endpoints
@app.get("/")
async def root():
    return {"ok": True, "browser": BROWSER,
            "endpoints": ["/health", "/latest", "/search", "/movie", "/dl", "/download", "/debug"]}


@app.get("/health")
async def health():
    return {"ok": True, "browser": BROWSER, "keys": dict(_keys)}


@app.get("/search")
async def search(q: str = Query(..., min_length=2), page: int = 1):
    last = "no results"
    for cand in normalize_query(q):
        n = cache.get("nonce")
        if not n:
            m = _NONCE.search(await get_text(BASE + "/"))
            if not m:
                raise HTTPException(502, "no nonce")
            n = m.group(1)
            cache.set("nonce", n, 600)
        r = await http().get(f"{BASE}/wp-json/zetaflix/search/",
                             params={"keyword": cand, "nonce": n})
        if r.status_code == 403:
            cache.drop("nonce")
            continue
        if r.status_code != 200:
            last = f"search failed ({r.status_code})"
            continue
        data = r.json()
        if isinstance(data, dict) and data.get("error"):
            cache.drop("nonce")
            last = str(data["error"])
            continue
        items = parse_search(data, q)
        if items:
            return {"query": q, "matched_query": cand, "page": page,
                    "count": len(items), "results": items}
    if last.startswith("search failed"):
        raise HTTPException(502, last)
    return {"query": q, "page": page, "count": 0, "results": []}


@app.get("/latest")
async def latest(page: int = Query(1, ge=1, le=500)):
    url = f"{BASE}/movies/" if page == 1 else f"{BASE}/movies/page/{page}/"
    return {"page": page, "results": cards(await get_text(url))}


@app.get("/movie")
async def movie(url: str):
    if not url.startswith(BASE + "/"):
        raise HTTPException(400, "must be a cinesubz.net url")
    return movie_details(url, await get_text(url))


@app.get("/dl")
async def dl(
    movie: str,
    quality: str | None = None,
    strategy: str = Query("auto", pattern="^(auto|http|browser)$"),
):
    """movie url එකක් දුන්නම ඒ ෆිල්ම් එකේ හැම quality එකකම අවසාන ලින්ක් එක දෙනවා."""
    if not movie.startswith(BASE + "/"):
        raise HTTPException(400, "movie must be a cinesubz.net url")

    details = movie_details(movie, await get_text(movie))
    links = [x for x in details["links"] if x.get("zt")]
    if not links:
        raise HTTPException(404, "no download links on that page")

    if quality:
        want = quality.lower()
        links = [x for x in links if want in (x.get("quality") or "").lower()] or links

    rank = {q: i for i, q in enumerate(QUALITIES)}
    links.sort(key=lambda x: rank.get(x.get("quality") or "", 99))

    downloads: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []

    for item in links:
        try:
            result, cached = await _resolve_cached(item["zt"], strategy)
            downloads.append({
                "quality": item.get("quality"),
                "size": item.get("size"),
                "label": item.get("label"),
                "url": result.get("url"),
                "mirrors": result.get("mirrors", []),
                "safe_url": result.get("safe_url"),
                "via": result.get("via"),
                "expires_in": result.get("expires_in"),
                "zt_page": item["zt"],
                "cached": cached,
            })
        except HTTPException as e:
            failed.append({"quality": item.get("quality"), "error": e.detail})
        except Exception as e:                                 # noqa: BLE001
            failed.append({"quality": item.get("quality"), "error": f"{type(e).__name__}: {e}"})
        await asyncio.sleep(0.4)

    if not downloads:
        return {
            "status": False, "movie": movie, "title": details.get("title"),
            "count": 0, "downloads": [], "failed": failed,
            "telegram_links": details.get("telegram_links", []),
        }

    return {
        "status": True,
        "movie": movie,
        "title": details.get("title"),
        "poster": details.get("poster"),
        "count": len(downloads),
        "downloads": downloads,
        "failed": failed,
        "telegram_links": details.get("telegram_links", []),
    }


@app.get("/download")
async def download(zt: str | None = None, drive: str | None = None,
                   movie: str | None = None, quality: str | None = None,
                   strategy: str = Query("auto", pattern="^(auto|http|browser)$")):
    if movie and not zt and not drive:
        return await dl(movie=movie, quality=quality, strategy=strategy)
    if zt:
        if not zt.startswith(BASE + "/zt-links/"):
            raise HTTPException(400, "bad zt url")
        result, cached = await _resolve_cached(zt, strategy)
        return {**result, "cached": cached}
    if drive:
        if not allowed_drive(drive):
            raise HTTPException(400, "bad drive url")
        key = cache_key(drive)

        async def compute() -> dict[str, Any]:
            return await _resolve(drive, strategy)

        result, cached = await cache.get_or_compute(key, DIRECT_TTL, compute)
        return {**result, "cached": cached}
    raise HTTPException(400, "give ?movie=, ?zt= or ?drive=")


@app.get("/debug")
async def debug(drive: str):
    """fail වෙනවා නම් හේතුව පෙන්නනවා."""
    if not allowed_drive(drive):
        raise HTTPException(400, "bad drive url")
    diag: dict[str, Any] = {"drive": drive}
    try:
        diag["resolved"] = await resolve_http(drive, diag)
        diag["ok"] = True
    except HTTPException as e:
        diag["resolve_error"] = e.detail
    except Exception as e:                                     # noqa: BLE001
        diag["fatal"] = f"{type(e).__name__}: {e}"
    return diag


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("main:app", host="0.0.0.0", port=PORT)
