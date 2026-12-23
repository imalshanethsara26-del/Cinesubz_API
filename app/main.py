"""
CineSubz API v6.3 (Redirect Resolver Edition) — single file.

  GET /dl?movie=<url>&trace=1&strategy=auto
  GET /trace?movie=<url>
  GET /movie?url=<url>&deep=1
  GET /search?q=ramayana
  GET /latest?page=1
  GET /download?movie=|?zt=|?drive=&trace=1
  GET /debug?drive=<drive url>
  GET /health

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
from urllib.parse import parse_qs, urljoin, urlparse

import httpx
from Crypto.Cipher import AES
from fastapi import FastAPI, HTTPException, Query

# ---------------------------------------------------------------- config
DEFAULT_BASE = "https://cinesubz.lk"
BASE = (os.getenv("CINESUBZ_BASE_URL") or DEFAULT_BASE).strip().rstrip("/")
ALLOWED_HOSTS = {"cinesubz.lk", "www.cinesubz.lk", "cinesubz.net", "www.cinesubz.net"}
PROBE_URL_OVERRIDE = (os.getenv("CINESUBZ_PROBE_URL") or "").strip()
PROXY_URL = (os.getenv("CINESUBZ_PROXY_URL") or "").strip() or None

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

_UI_NOISE = {
    "loadingcontainer", "errorcontainer", "errormessage", "downloadcontainer",
    "directdownload", "progresscontainer", "statusmessage", "contentwrapper",
    "domcontentloaded", "readystatechange", "xmlhttprequest", "addeventlistener",
}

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
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
    "sec-ch-ua": _NAV["sec-ch-ua"],
    "sec-ch-ua-mobile": "?0",
    "sec-ch-ua-platform": '"Windows"',
    "sec-fetch-dest": "empty",
    "sec-fetch-mode": "cors",
    "sec-fetch-site": "same-origin",
}


class TraceLog:
    def __init__(self) -> None:
        self._t0 = time.monotonic()
        self.events: list[dict[str, Any]] = []

    def add(self, step: str, **data: Any) -> None:
        self.events.append({
            "ms": round((time.monotonic() - self._t0) * 1000, 1),
            "step": step,
            **data,
        })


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
_keys = {
    "hmac": os.getenv("CINESUBZ_HMAC_KEY", "QJUxDTbJL8c4GwGbbgZtz8mV"),
    "aes": os.getenv("CINESUBZ_AES_KEY", "nhjbd.Zcvrbg"),
}
_keys_lock = asyncio.Lock()
_client: httpx.AsyncClient | None = None


@asynccontextmanager
async def lifespan(_: FastAPI):
    global _client
    kwargs: dict[str, Any] = {
        "timeout": httpx.Timeout(30.0, connect=15.0),
        "follow_redirects": True,
        "http2": True,
        "limits": httpx.Limits(max_connections=25, max_keepalive_connections=12),
        "headers": {"User-Agent": UA},
    }
    if PROXY_URL:
        kwargs["proxy"] = PROXY_URL
    _client = httpx.AsyncClient(**kwargs)
    for host_base in (BASE, "https://cinesubz.lk", "https://cinesubz.net"):
        try:
            r = await _client.get(host_base + "/")
            log.info("warm-up %s -> %s", host_base, r.status_code)
            break
        except Exception as e:  # noqa: BLE001
            log.warning("warm-up failed %s: %s", host_base, e)
    yield
    await _client.aclose()


app = FastAPI(title="CineSubz API", version="6.3-redirect-resolver", lifespan=lifespan)


def http() -> httpx.AsyncClient:
    assert _client is not None
    return _client


def is_cinesubz_url(url: str) -> bool:
    parsed = urlparse((url or "").strip())
    host = (parsed.hostname or "").lower()
    return parsed.scheme in ("http", "https") and (
        host in ALLOWED_HOSTS or host.endswith(".cinesubz.lk") or host.endswith(".cinesubz.net")
    )


def site_origin(url: str) -> str:
    p = urlparse(url)
    if p.scheme and p.netloc:
        return f"{p.scheme}://{p.netloc}"
    return BASE


async def get_text(
    url: str,
    referer: str | None = None,
    tries: int = 3,
    trace: TraceLog | None = None,
) -> tuple[str, str]:
    hdrs = dict(_NAV)
    if referer:
        hdrs["Referer"] = referer
    last = ""
    for i in range(tries):
        t0 = time.monotonic()
        r = await http().get(url, headers=hdrs)
        elapsed = round((time.monotonic() - t0) * 1000, 1)
        final_url = str(r.url)
        if trace:
            trace.add(
                "http_get",
                attempt=i + 1,
                url=url,
                final_url=final_url,
                status=r.status_code,
                elapsed_ms=elapsed,
                bytes=len(r.content),
                referer=referer,
            )
        if r.status_code == 200:
            return r.text, final_url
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


def blobs_of(body: str) -> list[str]:
    return list(dict.fromkeys(re.findall(r"(0a91[0-9a-f]{200,})", body)))


def hmac_candidates(js: str) -> list[str]:
    raw = list(dict.fromkeys(_ALNUM_RE.findall(js)))
    picked = [
        x for x in raw
        if _MIXED_RE.match(x) and not _DOTTED_RE.match(x) and x.lower() not in _UI_NOISE
    ]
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


# ---------------------------------------------------------------- scrape (multi-source)
_CARD = re.compile(
    r'href="(https?://(?:www\.)?cinesubz\.(?:lk|net)/movies/[^"/]+/)"\s+title="([^"]*)"',
    re.S,
)
_ZT_ANY = re.compile(
    r"""(?:href|data-href|data-url|data-link)\s*=\s*["']([^"']*zt-links[^"']*)["']""",
    re.I,
)
_ZT_RAW = re.compile(
    r"""https?\\?/\\?/[^"'\\\s<>]*zt-links\\?/[A-Za-z0-9_-]+\\?/?|\\?/zt-links\\?/[A-Za-z0-9_-]+\\?/?""",
    re.I,
)
_DRIVE_ANY = re.compile(
    r"""https?\\?/\\?/[^"'\\\s<>]*(?:csplayer2\.space|cscloud|pixeldrain|gofile|mediafire|mega\.nz|workers\.dev|r2\.dev)[^"'\\\s<>]*""",
    re.I,
)
_TGO = re.compile(r'href="([^"]*(?:/tgo/|t\.me/|telegram\.me/)[^"]*)"', re.I)
_NONCE = re.compile(r'"nonce":"([A-Za-z0-9]{6,20})"')
_POST_ID = re.compile(r'(?:post_id|data-post|postid)["\']?\s*[:=]\s*["\']?(\d{2,10})', re.I)

_SRV = {
    f"https://google.com/server{n}/1:/": f"https://drive3.csplayer2.space/server{n}/"
    for n in range(1, 6)
}
_SRV["https://google.com/server6/"] = "https://drive3.csplayer2.space/server6/"
_SRV["https://google.com/server7/"] = "https://drive3.csplayer2.space/server7/"


def _clean_url(raw: str, origin: str) -> str:
    u = htmlmod.unescape(raw).replace("\\/", "/").replace("\\u0026", "&").strip()
    if u.startswith("//"):
        u = "https:" + u
    elif u.startswith("/"):
        u = urljoin(origin + "/", u.lstrip("/"))
    return u


def _decode_tgo(url: str) -> str:
    m = re.search(r"/tgo/([A-Za-z0-9+/=_-]+)", url)
    if not m:
        return url
    p = m.group(1).replace("-", "+").replace("_", "/")
    p += "=" * (-len(p) % 4)
    try:
        d = base64.b64decode(p).decode("utf-8", "ignore").strip()
        return d if d.startswith("http") else url
    except Exception:  # noqa: BLE001
        return url


def _detect_quality(text: str) -> str | None:
    low = text.lower()
    for q in QUALITIES:
        if q in low:
            return q
    if "4k" in low or "uhd" in low:
        return "2160p"
    if "fhd" in low or "full hd" in low:
        return "1080p"
    if "hd" in low:
        return "720p"
    return None


def cards(page: str) -> list[dict[str, Any]]:
    out, seen = [], set()
    for m in _CARD.finditer(page):
        url = m.group(1)
        if url in seen:
            continue
        seen.add(url)
        title = htmlmod.unescape(m.group(2))
        w = page[m.end(): m.end() + 1200]
        p = re.search(r'src="(https?://[^"]*cinesubz\.(?:lk|net)/wp-content/uploads/[^"]+)"', w)
        im = re.search(r'imdb-score[^>]*>\s*([\d.]+)', w) or re.search(r"★\s*([\d.]+)", w)
        q = re.search(r'(?:data-quality|badge-quality)[^>]*>\s*([^<]{2,12})<', w)
        y = re.search(r"\((\d{4})\)", title)
        out.append({
            "title": title,
            "url": url,
            "slug": url.rstrip("/").rsplit("/", 1)[-1],
            "poster": p.group(1) if p else None,
            "imdb": float(im.group(1)) if im else None,
            "quality": q.group(1).strip() if q else None,
            "year": int(y.group(1)) if y else None,
        })
    return out


def movie_details(url: str, body: str) -> dict[str, Any]:
    origin = site_origin(url)
    t = re.search(r"<h3>(.*?)</h3>", body, re.S) or re.search(r"<h1[^>]*>(.*?)</h1>", body, re.S)
    d = re.search(r'<div[^>]*class="[^"]*details-desc[^"]*"[^>]*>(.*?)</div>', body, re.S)
    p = re.search(r'class="[^"]*poster-img[^"]*"[^>]*src="([^"]+)"', body)

    links, seen = [], set()

    def add_link(raw_u: str, label: str, kind: str) -> None:
        u = _clean_url(raw_u, origin)
        if not u.startswith("http") or u in seen:
            return
        seen.add(u)
        meta = re.sub(r"\s+", " ", htmlmod.unescape(re.sub(r"<[^>]+>", " ", label))).strip()
        size = re.search(r"([\d.]+\s*(?:GB|MB))", meta, re.I)
        links.append({
            "kind": kind,
            "zt": u if "/zt-links/" in u else None,
            "drive": u if "/zt-links/" not in u else None,
            "quality": _detect_quality(meta + " " + u),
            "size": size.group(1) if size else None,
            "label": meta[:160] or kind,
        })

    for m in re.finditer(
        r"""<a\b[^>]*?(?:href|data-href|data-url)=["']([^"']*zt-links[^"']*)["'][^>]*>(.*?)</a>""",
        body,
        re.S | re.I,
    ):
        add_link(m.group(1), m.group(2), "zt")

    for m in _ZT_ANY.finditer(body):
        add_link(m.group(1), m.group(1), "zt")

    for m in _ZT_RAW.finditer(body):
        add_link(m.group(0), m.group(0), "zt_raw")

    for m in _DRIVE_ANY.finditer(body):
        u = _clean_url(m.group(0), origin)
        if "csplayer2.space" in u:
            add_link(u, u, "drive")

    tg: list[str] = []
    for m in _TGO.finditer(body):
        dec = _decode_tgo(htmlmod.unescape(m.group(1)))
        if dec.startswith("http") and dec not in tg:
            tg.append(dec)

    post_m = _POST_ID.search(body)
    nonce_m = _NONCE.search(body)
    snippets = [
        re.sub(r"\s+", " ", m.group(0))[:200]
        for m in re.finditer(r".{0,30}(?:zt-links|csplayer2|download-link).{0,100}", body, re.I | re.S)
    ][:8]

    return {
        "url": url,
        "title": htmlmod.unescape(re.sub(r"<[^>]+>", "", t.group(1)).strip()) if t else None,
        "poster": p.group(1) if p else None,
        "description": htmlmod.unescape(re.sub(r"<[^>]+>", "", d.group(1))).strip() if d else None,
        "post_id": int(post_m.group(1)) if post_m else None,
        "nonce": nonce_m.group(1) if nonce_m else None,
        "links": links,
        "telegram_links": tg,
        "debug_snippets": snippets,
    }


async def try_wp_ajax_links(
    movie_url: str,
    details: dict[str, Any],
    trace: TraceLog | None = None,
) -> list[dict[str, Any]]:
    post_id = details.get("post_id")
    if not post_id:
        return []
    origin = site_origin(movie_url)
    nonce = details.get("nonce") or ""
    found: list[dict[str, Any]] = []
    actions = ("doo_player_ajax", "cinesubz_download_links", "get_download_links", "load_download_box")
    for act in actions:
        ajax_url = f"{origin}/wp-admin/admin-ajax.php"
        try:
            t0 = time.monotonic()
            r = await http().post(
                ajax_url,
                data={"action": act, "post": str(post_id), "post_id": str(post_id), "nonce": nonce},
                headers={**_XHR, "Referer": movie_url, "Origin": origin},
            )
            if trace:
                trace.add(
                    "wp_ajax_probe",
                    action=act,
                    status=r.status_code,
                    bytes=len(r.content),
                    ms=round((time.monotonic() - t0) * 1000, 1),
                )
            if r.status_code == 200 and len(r.text) > 20:
                sub = movie_details(movie_url, r.text)
                for lk in sub["links"]:
                    if lk not in found:
                        found.append(lk)
                if found:
                    break
        except Exception as e:  # noqa: BLE001
            if trace:
                trace.add("wp_ajax_error", action=act, error=str(e))
    return found


def normalize_query(q: str) -> list[str]:
    cleaned = re.sub(r"\s+", " ", q).strip()
    stripped = re.sub(
        r"\b(sinhala|subtitles?|sub|cam|hdrip|web-?dl|bluray|\d{3,4}p)\b",
        " ",
        cleaned,
        flags=re.I,
    )
    stripped = re.sub(r"\(\d{4}\)", " ", stripped)
    stripped = re.sub(r"\s+", " ", stripped).strip(" -_/")
    out = [cleaned]
    if stripped and stripped.lower() != cleaned.lower():
        out.append(stripped)
    return list(dict.fromkeys(c for c in out if len(c) >= 2))


def parse_search(data: Any, query: str) -> list[dict[str, Any]]:
    entries = [
        (str(k), v)
        for k, v in data.items()
        if isinstance(v, dict) and str(k).isdigit()
    ] if isinstance(data, dict) else []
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
            "id": int(pid),
            "title": title,
            "url": url,
            "slug": slug,
            "poster": item.get("img"),
            "year": int(y.group(0)) if y else None,
            "imdb": imdb,
            "runtime": extra.get("runtime"),
            "genres": extra.get("genres"),
            "_s": sum(1 for t in tokens if t in f"{title} {slug}".lower()),
        })
    items.sort(key=lambda x: x["_s"], reverse=True)
    for it in items:
        it.pop("_s", None)
    return items


def rewrite_drive(url: str, js: str, trace: TraceLog | None = None) -> str:
    orig = url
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
            "https://tsadsdaas.me/", "http://tdsdfasdaddd.me/"
        )
    for ext in ("mp4", "mkv"):
        mk = f".{ext}?bot=cscloud2bot&code="
        if mk in url:
            url = url.replace(mk, f"?ext={ext}&bot=cscloud2bot&code=")
            break
        if f".{ext}" in url:
            url = url.replace(f".{ext}", f"?ext={ext}", 1)
            break
    else:
        url = url.replace(".zip", "?ext=zip", 1)

    if trace:
        trace.add("rewrite_drive", from_url=orig, to_url=url, used_js_pairs=bool(pairs))
    return url


async def zt_to_drive(zt: str, trace: TraceLog | None = None) -> tuple[str, str]:
    origin = site_origin(zt)
    body, final_zt = await get_text(zt, referer=origin + "/", trace=trace)
    m = re.search(r'id="link"[^>]*href="([^"]+)"', body)
    if not m:
        m = re.search(r'href="(https?://[^"]*csplayer2\.space[^"]*)"', body, re.I)
    if not m:
        raise HTTPException(502, "no link on zt page")
    raw_drive = htmlmod.unescape(m.group(1))
    drive = rewrite_drive(raw_drive, body, trace=trace)
    return drive, final_zt


def allowed_drive(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return host.endswith("csplayer2.space") or "cinesubz" in host


# ---------------------------------------------------------------- master resolvers
def extract_direct_candidates(body: str) -> list[str]:
    found = re.findall(
        r'https?://[^\s"\'<>]+(?:\.mp4|\.mkv|\.zip|\?ext=(?:mp4|mkv|zip)|r2\.dev|cloudflarestorage|csplayer2)[^\s"\'<>]*',
        body,
        re.I,
    )
    return list(dict.fromkeys(htmlmod.unescape(x) for x in found))


def discover_js_endpoints(base_url: str, js: str) -> list[str]:
    raw_paths = re.findall(
        r"""(?:fetch|axios\.(?:post|get)|open)\s*\(\s*["'`]([^"'`\s)]+)["'`]|["'](/[^"'`\s]{3,100}(?:api|dl|get|file|stream|token|probe|resolve|download)[^"'\s]{0,60})["']""",
        js,
        re.I,
    )
    out: list[str] = []
    for pair in raw_paths:
        u = pair[0] or pair[1]
        if not u:
            continue
        full = urljoin(base_url, u)
        if full.startswith("http") and full not in out:
            out.append(full)
    return out[:12]


async def discover_from_scripts(base_url: str, body: str, trace: TraceLog | None = None) -> tuple[str, list[str]]:
    srcs = re.findall(r'<script[^>]+src=["\']([^"\']+)["\']', body, re.I)
    script_urls = [urljoin(base_url, htmlmod.unescape(s)) for s in srcs[:6]]
    combined = body
    for su in script_urls:
        try:
            r = await http().get(su, headers={**_XHR, "Referer": base_url}, timeout=10.0)
            if r.status_code == 200 and len(r.text) < 400_000:
                combined += "\n" + r.text
        except Exception:  # noqa: BLE001
            continue
    endpoints = discover_js_endpoints(base_url, combined)
    if trace:
        trace.add("js_discovery", scripts_checked=len(script_urls), endpoints=endpoints[:8])
    return combined, endpoints


def _extract_urls_from_payload(obj: Any) -> list[str]:
    found: list[str] = []
    if isinstance(obj, str):
        for m in re.findall(r'https?://[^\s"\'<>]+', obj):
            found.append(m)
        if re.fullmatch(r"[A-Za-z0-9+/=]{24,}", obj.strip()):
            try:
                dec = base64.b64decode(obj.strip() + "===").decode("utf-8", "ignore")
                for m in re.findall(r'https?://[^\s"\'<>]+', dec):
                    found.append(m)
            except Exception:  # noqa: BLE001
                pass
    elif isinstance(obj, dict):
        for v in obj.values():
            found.extend(_extract_urls_from_payload(v))
    elif isinstance(obj, list):
        for v in obj:
            found.extend(_extract_urls_from_payload(v))
    return list(dict.fromkeys(found))


async def _follow_redirect_url(
    redirect_url: str,
    referer: str,
    trace: TraceLog | None = None,
) -> tuple[str, int, str | None]:
    hdrs = {**_NAV, "Referer": referer}
    try:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(20.0, connect=10.0),
            follow_redirects=False,
            http2=True,
            headers={"User-Agent": UA},
            proxy=PROXY_URL,
        ) as cli:
            cur = redirect_url
            last_status = 0
            last_ct = None
            for hop in range(6):
                r = await cli.get(cur, headers=hdrs)
                last_status = r.status_code
                last_ct = r.headers.get("content-type")
                loc = r.headers.get("location")
                if trace:
                    trace.add(
                        "redirect_hop",
                        hop=hop + 1,
                        url=cur,
                        status=r.status_code,
                        location=loc,
                        content_type=last_ct,
                    )
                if loc:
                    cur = urljoin(cur, loc)
                    continue
                return cur, last_status, last_ct
            return cur, last_status, last_ct
    except Exception as e:  # noqa: BLE001
        if trace:
            trace.add("redirect_hop_error", url=redirect_url, error=str(e))
        return redirect_url, 0, None


async def _try_api_download_data(
    endpoints: list[str],
    final_drive: str,
    trace: TraceLog | None = None,
) -> dict[str, Any] | None:
    parsed = urlparse(final_drive)
    origin = site_origin(final_drive)
    current_path = parsed.path + (f"?{parsed.query}" if parsed.query else "")

    base_api = (PROBE_URL_OVERRIDE or f"{origin}/api/download-data").rstrip("/")
    target = f"{base_api}{current_path}"
    hdrs = {**_XHR, "Referer": final_drive, "Origin": origin}

    redirects: list[str] = []
    extra_meta: dict[str, Any] = {}

    for attempt in range(2):
        try:
            t0 = time.monotonic()
            r = await http().get(target, headers=hdrs, timeout=20.0)
            ms = round((time.monotonic() - t0) * 1000, 1)
            if trace:
                trace.add(
                    "api_download_data_resp",
                    attempt=attempt + 1,
                    ep=target,
                    status=r.status_code,
                    bytes=len(r.content),
                    ms=ms,
                    body=r.text[:260],
                )
            if r.status_code == 200:
                try:
                    data = r.json()
                except Exception:  # noqa: BLE001
                    data = None
                if isinstance(data, dict):
                    for k in ("filename", "size", "quality"):
                        if data.get(k) and k not in extra_meta:
                            extra_meta[k] = data[k]
                    redir = data.get("redirect") or data.get("url") or data.get("download_url")
                    if isinstance(redir, str) and redir.strip():
                        full_r = urljoin(origin + "/", redir.strip().lstrip("/")) if redir.startswith("/") else redir.strip()
                        if full_r not in redirects:
                            redirects.append(full_r)
                    for m in (data.get("mirrors") or data.get("links") or []):
                        if isinstance(m, str) and m.strip():
                            full_m = urljoin(origin + "/", m.strip().lstrip("/")) if m.startswith("/") else m.strip()
                            if full_m not in redirects:
                                redirects.append(full_m)
                urls = _extract_urls_from_payload(data if data is not None else r.text)
                for u in urls:
                    if any(k in u.lower() for k in (".mp4", ".mkv", ".zip", "r2.dev", "cloudflare")) and u not in redirects:
                        redirects.append(u)
        except Exception as e:  # noqa: BLE001
            if trace:
                trace.add("api_download_data_err", attempt=attempt + 1, ep=target, error=str(e))

    if not redirects:
        return None

    primary = redirects[0]
    resolved_url, hop_status, content_type = await _follow_redirect_url(primary, final_drive, trace=trace)
    return {
        "url": resolved_url,
        "redirect_url": primary,
        "redirect_status": hop_status,
        "content_type": content_type,
        "mirrors": redirects[1:],
        "safe_url": None,
        **extra_meta,
    }


async def resolve_http(
    drive_url: str,
    diag: dict[str, Any] | None = None,
    trace: TraceLog | None = None,
) -> dict[str, Any]:
    origin = site_origin(drive_url)
    body, final_drive = await get_text(drive_url, referer=origin + "/", trace=trace)

    direct_hints = extract_direct_candidates(body)
    blobs = blobs_of(body)
    combined_js, discovered_eps = await discover_from_scripts(final_drive, body, trace=trace)

    hmac_try = hmac_candidates(combined_js)
    aes_try = aes_candidates(combined_js)

    probe_targets: list[str] = []
    for u in (PROBE_URL_OVERRIDE, final_drive, *discovered_eps):
        if u and u not in probe_targets:
            probe_targets.append(u)

    if diag is not None:
        diag.update(
            final_drive=final_drive,
            blobs=len(blobs),
            hmac_try=hmac_try,
            aes_try=aes_try,
            direct_hints=direct_hints[:10],
            discovered_endpoints=discovered_eps[:10],
        )
    if trace:
        trace.add(
            "inspect_drive_page",
            blobs=len(blobs),
            hmac_candidates=hmac_try,
            aes_candidates=aes_try,
            direct_hints=direct_hints[:5],
            probe_targets=probe_targets[:5],
        )

    # Tier 1: Path-concatenated /api/download-data (current JS flow)
    api_endpoints = [u for u in (PROBE_URL_OVERRIDE, *discovered_eps) if u]
    if not api_endpoints:
        api_endpoints = [urljoin(site_origin(final_drive), "/api/download-data")]
    api_hit = await _try_api_download_data(api_endpoints, final_drive, trace=trace)
    if api_hit:
        return api_hit

    # Tier 2: Legacy hex blob + HMAC/AES protobuf
    if blobs:
        hdrs = {
            **_XHR,
            "Content-Type": "text/plain",
            "Referer": final_drive,
            "Origin": site_origin(final_drive),
        }

        async def post(target_url: str, blob: str, key: str, bits: int = 0x80) -> httpx.Response:
            t0 = time.monotonic()
            token = probe(key, bits)
            resp = await http().post(
                target_url,
                content=bytes.fromhex(blob),
                headers={**hdrs, "X-CS-T": token},
            )
            if trace:
                trace.add(
                    "probe_post",
                    url=target_url,
                    key_masked=f"{key[:3]}***{key[-2:]}",
                    bits=hex(bits),
                    status=resp.status_code,
                    elapsed_ms=round((time.monotonic() - t0) * 1000, 1),
                    resp_bytes=len(resp.content),
                )
            return resp

        async with _keys_lock:
            good = first = good_target = None
            for target_url in probe_targets[:4]:
                for bits in (0x80, 0x00):
                    for hk in hmac_try:
                        r = await post(target_url, blobs[0], hk, bits)
                        if diag is not None and first is None:
                            diag.update(first_status=r.status_code, first_body=r.text[:200])
                        if r.status_code == 200:
                            good, first, good_target = hk, r, target_url
                            if diag is not None:
                                diag.update(hmac_ok=hk, bits_ok=bits, target_ok=target_url)
                            break
                        if r.status_code == 401:
                            continue
                        if r.status_code == 403:
                            try:
                                e = r.json()
                            except Exception:  # noqa: BLE001
                                e = {}
                            if e.get("e") == "list":
                                raise HTTPException(403, "network blocked by origin")
                            if e.get("e") == "rate":
                                await asyncio.sleep(min(int(e.get("retryAfter", 10)), 12))
                            continue
                        break
                    if good:
                        break
                if good:
                    break

            if good and first is not None and good_target is not None:
                _keys["hmac"] = good
                for idx, blob in enumerate(blobs):
                    r = first if idx == 0 else await post(good_target, blob, good)
                    if r.status_code != 200:
                        continue
                    async for field in pb_fields(r.content):
                        try:
                            inner = unmangle(field.decode())
                        except Exception:  # noqa: BLE001
                            continue
                        for ak in aes_try:
                            try:
                                url = base64.b64decode(aes_decrypt(inner, ak)).decode()
                            except Exception:  # noqa: BLE001
                                continue
                            if url.startswith("http"):
                                _keys["aes"] = ak
                                if trace:
                                    trace.add("decoded_direct_url", blob_index=idx, aes_key=ak, url=url)
                                return split_extras(url)

    js_ctx = [
        re.sub(r"\s+", " ", m.group(0))[:450]
        for m in re.finditer(r".{0,140}(?:download-data|fetch\(|axios).{0,260}", body, re.I | re.S)
    ][:3]
    if trace:
        trace.add("js_context_download_data", matches=js_ctx)

    # Tier 3: Direct media hints inside HTML
    media_hints = [u for u in direct_hints if any(k in u.lower() for k in (".mp4", ".mkv", ".zip", "r2.dev"))]
    if media_hints:
        if trace:
            trace.add("direct_hint_hit", url=media_hints[0])
        return split_extras(media_hints[0])

    preview = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", body)).strip()[:220]
    if diag is not None:
        diag["body_preview"] = preview
        diag["js_context"] = js_ctx
    raise HTTPException(502, {
        "error": "no download payloads (API/JS token required or IP blocked)",
        "preview": preview,
        "discovered_endpoints": discovered_eps[:8],
        "js_context": js_ctx,
    })


def _browser_sync(drive_url: str) -> dict[str, Any]:
    from playwright.sync_api import sync_playwright

    captured_urls: list[str] = []
    with sync_playwright() as p:
        b = p.chromium.launch(
            headless=True,
            args=[
                "--disable-blink-features=AutomationControlled",
                "--disable-dev-shm-usage",
                "--no-sandbox",
            ],
        )
        ctx = b.new_context(user_agent=UA, viewport={"width": 1366, "height": 900}, locale="en-US")
        ctx.add_init_script(
            "Object.defineProperty(navigator,'webdriver',{get:()=>undefined});"
            "window.__o=[];const _o=window.open;"
            "window.open=function(u,t,f){window.__o.push(u);return _o.call(window,u,t,f)};"
        )
        pg = ctx.new_page()

        def on_response(resp):
            u = resp.url
            if any(k in u.lower() for k in (".mp4", ".mkv", ".zip", "r2.dev", "ext=mp4", "ext=mkv")):
                captured_urls.append(u)

        pg.on("response", on_response)
        try:
            pg.goto(drive_url, wait_until="domcontentloaded", timeout=45000)
            for sel in ("button.direct-download", "a[href*='.mp4']", "a[href*='.mkv']", "button"):
                loc = pg.locator(sel).first
                if loc.count() > 0:
                    try:
                        loc.click(timeout=5000)
                        break
                    except Exception:  # noqa: BLE001
                        continue
            pg.wait_for_timeout(4000)
            opened = pg.evaluate("window.__o") or []
        finally:
            ctx.close()
            b.close()

    urls = [*captured_urls, *opened]
    if not urls:
        raise HTTPException(502, "browser got no link")
    return split_extras(urls[-1])


async def _resolve(
    drive_url: str,
    strategy: str,
    trace: TraceLog | None = None,
) -> dict[str, Any]:
    if drive_url.startswith("https://t.me/") or "telegram" in drive_url:
        return {"kind": "telegram", "url": drive_url}
    order = {
        "http": ["http"],
        "browser": ["browser"],
        "auto": ["http", "browser"] if BROWSER else ["http"],
    }[strategy]
    errors: list[str] = []
    for mode in order:
        try:
            res = await (
                resolve_http(drive_url, trace=trace)
                if mode == "http"
                else asyncio.to_thread(_browser_sync, drive_url)
            )
            return {
                **res,
                "kind": "direct",
                "via": mode,
                "expires_in": DIRECT_TTL,
                "source_page": drive_url,
            }
        except HTTPException as e:
            errors.append(f"{mode}: {e.detail}")
            if trace:
                trace.add("resolve_error", mode=mode, detail=e.detail)
            log.warning("%s failed %s -> %s", mode, drive_url, e.detail)
        except Exception as e:  # noqa: BLE001
            errors.append(f"{mode}: {type(e).__name__}: {e}")
            if trace:
                trace.add("resolve_crash", mode=mode, error=f"{type(e).__name__}: {e}")
            log.exception("%s crashed", mode)
    raise HTTPException(502, {"errors": errors, "trace": trace.events if trace else []})


def cache_key(target: str) -> str:
    return "dl:" + re.sub(r"\W+", "", target)[-32:]


async def _resolve_cached(
    zt: str,
    strategy: str,
    trace: TraceLog | None = None,
) -> tuple[dict[str, Any], bool]:
    key = cache_key(zt)

    async def compute() -> dict[str, Any]:
        drive, _ = await zt_to_drive(zt, trace=trace)
        return await _resolve(drive, strategy, trace=trace)

    return await cache.get_or_compute(key, DIRECT_TTL, compute)


# ---------------------------------------------------------------- endpoints
@app.get("/")
async def root():
    return {
        "ok": True,
        "version": "6.3-redirect-resolver",
        "base": BASE,
        "proxy_enabled": bool(PROXY_URL),
        "browser": BROWSER,
        "endpoints": ["/health", "/latest", "/search", "/movie", "/dl", "/trace", "/download", "/debug"],
    }


@app.get("/health")
async def health():
    return {
        "ok": True,
        "version": "6.3-redirect-resolver",
        "base": BASE,
        "probe_override": PROBE_URL_OVERRIDE or None,
        "proxy_enabled": bool(PROXY_URL),
        "browser": BROWSER,
        "keys": dict(_keys),
    }


@app.get("/search")
async def search(q: str = Query(..., min_length=2), page: int = 1):
    last = "no results"
    for cand in normalize_query(q):
        n = cache.get("nonce")
        if not n:
            body, _ = await get_text(BASE + "/")
            m = _NONCE.search(body)
            if not m:
                raise HTTPException(502, "no nonce")
            n = m.group(1)
            cache.set("nonce", n, 600)
        r = await http().get(
            f"{BASE}/wp-json/zetaflix/search/",
            params={"keyword": cand, "nonce": n},
        )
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
            return {
                "query": q,
                "matched_query": cand,
                "page": page,
                "count": len(items),
                "results": items,
            }
    if last.startswith("search failed"):
        raise HTTPException(502, last)
    return {"query": q, "page": page, "count": 0, "results": []}


@app.get("/latest")
async def latest(page: int = Query(1, ge=1, le=500)):
    url = f"{BASE}/movies/" if page == 1 else f"{BASE}/movies/page/{page}/"
    body, _ = await get_text(url)
    return {"page": page, "results": cards(body)}


@app.get("/movie")
async def movie(url: str, deep: bool = False):
    if not is_cinesubz_url(url):
        raise HTTPException(400, "must be a cinesubz.lk or cinesubz.net url")
    tlog = TraceLog()
    body, final_url = await get_text(url, trace=tlog)
    details = movie_details(final_url, body)
    if deep and not details["links"]:
        extra_links = await try_wp_ajax_links(final_url, details, trace=tlog)
        details["links"].extend(extra_links)
    return {**details, "requested_url": url, "trace": tlog.events}


@app.get("/trace")
async def trace_endpoint(
    movie: str,
    strategy: str = Query("auto", pattern="^(auto|http|browser)$"),
):
    return await dl(movie=movie, quality=None, strategy=strategy, trace=True)


@app.get("/dl")
async def dl(
    movie: str,
    quality: str | None = None,
    strategy: str = Query("auto", pattern="^(auto|http|browser)$"),
    trace: bool = False,
):
    if not is_cinesubz_url(movie):
        raise HTTPException(400, "movie must be a cinesubz.lk or cinesubz.net url")

    tlog = TraceLog()
    body, final_movie = await get_text(movie, trace=tlog)
    details = movie_details(final_movie, body)
    links = [x for x in details["links"] if x.get("zt") or x.get("drive")]

    if not links:
        ajax_links = await try_wp_ajax_links(final_movie, details, trace=tlog)
        links.extend(ajax_links)

    tg_links = details.get("telegram_links", [])
    if not links:
        payload: dict[str, Any] = {
            "status": False,
            "movie": final_movie,
            "title": details.get("title"),
            "post_id": details.get("post_id"),
            "count": 0,
            "downloads": [],
            "fallback_links": tg_links,
            "telegram_links": tg_links,
            "debug_snippets": details.get("debug_snippets", []),
            "reason": "no zt/drive links found in HTML or WP AJAX",
        }
        if trace:
            payload["trace"] = tlog.events
        return payload

    if quality:
        want = quality.lower()
        links = [x for x in links if want in (x.get("quality") or "").lower()] or links

    rank = {q: i for i, q in enumerate(QUALITIES)}
    links.sort(key=lambda x: rank.get(x.get("quality") or "", 99))

    downloads: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []

    for item in links:
        item_trace = TraceLog()
        target = item.get("zt") or item.get("drive")
        try:
            if item.get("zt"):
                result, cached = await _resolve_cached(item["zt"], strategy, trace=item_trace)
            else:
                drv = item["drive"]
                result, cached = await cache.get_or_compute(
                    cache_key(drv), DIRECT_TTL, lambda d=drv: _resolve(d, strategy, trace=item_trace)
                )
            entry = {
                "quality": item.get("quality"),
                "size": item.get("size"),
                "label": item.get("label"),
                "url": result.get("url"),
                "redirect_url": result.get("redirect_url"),
                "content_type": result.get("content_type"),
                "mirrors": result.get("mirrors", []),
                "safe_url": result.get("safe_url"),
                "via": result.get("via"),
                "expires_in": result.get("expires_in"),
                "zt_page": target,
                "cached": cached,
            }
            if trace:
                entry["trace"] = item_trace.events
            downloads.append(entry)
        except HTTPException as e:
            err = {
                "quality": item.get("quality"),
                "zt_page": target,
                "fallback_url": target,
                "error": e.detail,
            }
            if trace:
                err["trace"] = item_trace.events
            failed.append(err)
        except Exception as e:  # noqa: BLE001
            err = {
                "quality": item.get("quality"),
                "zt_page": target,
                "fallback_url": target,
                "error": f"{type(e).__name__}: {e}",
            }
            if trace:
                err["trace"] = item_trace.events
            failed.append(err)
        await asyncio.sleep(0.4)

    out: dict[str, Any] = {
        "status": bool(downloads),
        "movie": final_movie,
        "title": details.get("title"),
        "poster": details.get("poster"),
        "count": len(downloads),
        "downloads": downloads,
        "failed": failed,
        "fallback_links": [f["zt_page"] for f in failed if f.get("zt_page")] or tg_links,
        "telegram_links": tg_links,
    }
    if trace:
        out["movie_trace"] = tlog.events
    return out


@app.get("/download")
async def download(
    zt: str | None = None,
    drive: str | None = None,
    movie: str | None = None,
    quality: str | None = None,
    strategy: str = Query("auto", pattern="^(auto|http|browser)$"),
    trace: bool = False,
):
    if movie and not zt and not drive:
        return await dl(movie=movie, quality=quality, strategy=strategy, trace=trace)
    tlog = TraceLog()
    if zt:
        if not is_cinesubz_url(zt) or "/zt-links/" not in zt:
            raise HTTPException(400, "bad zt url")
        result, cached = await _resolve_cached(zt, strategy, trace=tlog)
        out = {**result, "cached": cached}
        if trace:
            out["trace"] = tlog.events
        return out
    if drive:
        if not allowed_drive(drive):
            raise HTTPException(400, "bad drive url")
        key = cache_key(drive)

        async def compute() -> dict[str, Any]:
            return await _resolve(drive, strategy, trace=tlog)

        result, cached = await cache.get_or_compute(key, DIRECT_TTL, compute)
        out = {**result, "cached": cached}
        if trace:
            out["trace"] = tlog.events
        return out
    raise HTTPException(400, "give ?movie=, ?zt= or ?drive=")


@app.get("/debug")
async def debug(drive: str):
    if not allowed_drive(drive):
        raise HTTPException(400, "bad drive url")
    tlog = TraceLog()
    diag: dict[str, Any] = {"drive": drive}
    try:
        diag["resolved"] = await resolve_http(drive, diag, trace=tlog)
        diag["ok"] = True
    except HTTPException as e:
        diag["resolve_error"] = e.detail
    except Exception as e:  # noqa: BLE001
        diag["fatal"] = f"{type(e).__name__}: {e}"
    diag["trace"] = tlog.events
    return diag


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("main:app", host="0.0.0.0", port=PORT)
