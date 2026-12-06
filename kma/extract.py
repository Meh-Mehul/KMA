"""Fetch a page and extract clean markdown text + image references (no browser needed)."""
from __future__ import annotations

import hashlib
import logging
import re
from pathlib import Path
from urllib.parse import urljoin, urlparse

import requests

log = logging.getLogger("kma.extract")

UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"
HEADERS = {"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9"}
IMG_MD_RE = re.compile(r"!\[([^\]]*)\]\(\s*<?([^)\s>]+)>?(?:\s+\"[^\"]*\")?\s*\)")
SKIP_IMG_HINTS = ("logo", "avatar", "icon", "badge", "emoji", "gravatar", "favicon", "sprite", "pixel",
                  "tracking", "banner", "header-bg", "share", "twitter", "facebook", "linkedin", "subscribe",
                  "profile", "author", "spinner", "loading", "1x1", "blank.gif")
IMG_EXT = {"image/png": "png", "image/jpeg": "jpg", "image/gif": "gif", "image/webp": "webp", "image/svg+xml": "svg"}


def fetch_html(url: str, timeout: int = 25) -> str | None:
    try:
        r = requests.get(url, headers=HEADERS, timeout=timeout, allow_redirects=True)
        ctype = r.headers.get("content-type", "")
        if r.status_code != 200 or "html" not in ctype:
            log.info("skip %s: status=%s type=%s", url, r.status_code, ctype[:40])
            return None
        r.encoding = r.encoding or r.apparent_encoding
        return r.text
    except requests.RequestException as e:
        log.info("fetch failed %s: %s", url, e)
        return None


def _title(html: str) -> str:
    m = re.search(r'<meta[^>]+property=["\']og:title["\'][^>]+content=["\']([^"\']+)', html, re.I)
    if m:
        return m.group(1).strip()
    m = re.search(r"<title[^>]*>(.*?)</title>", html, re.I | re.S)
    return re.sub(r"\s+", " ", m.group(1)).strip() if m else ""


def _html_images(html: str, url: str) -> list[dict]:
    """Images inside the main content: src, lazy data-src, largest srcset entry, data: URIs."""
    try:
        from bs4 import BeautifulSoup
    except ImportError:
        return []
    soup = BeautifulSoup(html, "html.parser")
    for t in soup(["header", "nav", "footer", "aside", "script", "style", "noscript"]):
        t.decompose()
    root = soup.find("article") or soup.find("main") or soup.body or soup
    out = []
    for img in root.find_all("img"):
        src = img.get("data-src") or img.get("data-lazy-src") or img.get("data-original") or img.get("src") or ""
        srcset = img.get("data-srcset") or img.get("srcset") or ""
        if srcset:
            best, best_w = None, -1
            for part in srcset.split(","):
                bits = part.strip().split()
                if not bits:
                    continue
                w = int(re.sub(r"\D", "", bits[1]) or 0) if len(bits) > 1 else 0
                if w > best_w:
                    best, best_w = bits[0], w
            if best and not src.startswith("data:"):
                src = best
        if not src:
            continue
        try:
            if int(re.sub(r"\D", "", str(img.get("width", "999"))) or 999) < 120:
                continue  # icons / avatars
        except ValueError:
            pass
        alt = img.get("alt", "") or ""
        fig = img.find_parent("figure")
        if fig and fig.find("figcaption"):
            alt = alt or fig.find("figcaption").get_text(" ", strip=True)
        full = src if src.startswith("data:") else urljoin(url, src)
        out.append({"url": full, "alt": alt.strip()[:200]})
    return out


def extract(url: str) -> dict | None:
    """Return {url, title, text(markdown), images:[{url, alt}]} or None."""
    html = fetch_html(url)
    if not html:
        return None
    text = None
    try:
        import trafilatura
        text = trafilatura.extract(
            html, url=url, output_format="markdown", include_images=True, include_formatting=True,
            include_tables=True, include_links=False, include_comments=False, favor_recall=True,
        )
    except Exception as e:
        log.info("trafilatura failed on %s: %s", url, e)
    if not text:
        try:
            from bs4 import BeautifulSoup
            soup = BeautifulSoup(html, "html.parser")
            for t in soup(["script", "style", "nav", "header", "footer", "aside", "form"]):
                t.decompose()
            node = soup.find("article") or soup.find("main") or soup.body
            text = node.get_text("\n", strip=True) if node else ""
        except Exception:
            text = ""
    if not text or len(text) < 1500:
        log.info("skip %s: too little content (%d chars)", url, len(text or ""))
        return None

    images, seen = [], set()
    found = [{"url": urljoin(url, src), "alt": alt} for alt, src in IMG_MD_RE.findall(text)] + _html_images(html, url)
    for im in found:
        full = im["url"]
        key = full[:300]
        if key in seen or not full.startswith(("http://", "https://", "data:image/")):
            continue
        seen.add(key)
        if not full.startswith("data:") and any(h in full.lower() for h in SKIP_IMG_HINTS):
            continue
        images.append({"url": full, "alt": im["alt"].strip()[:200]})
    # Strip image markdown from the text body: the LLM gets a separate catalog.
    clean = IMG_MD_RE.sub(lambda m: f"[image: {m.group(1).strip()[:80]}]" if m.group(1).strip() else "", text)
    clean = re.sub(r"\n{3,}", "\n\n", clean).strip()
    return {"url": url, "title": _title(html) or urlparse(url).path, "text": clean, "images": images[:15]}


def download_image(url: str, dest_dir: Path, prefix: str, max_bytes: int = 2_000_000) -> str | None:
    """Download (or decode a data: URI) an image; return the relative filename (images/xxx.ext) or None."""
    if url.startswith("data:image/"):
        m = re.match(r"data:(image/[a-z+.-]+)(;charset=[^;,]+)?(;base64)?,(.*)", url, re.S | re.I)
        if not m or m.group(1).lower() not in IMG_EXT:
            return None
        ctype = m.group(1).lower()
        try:
            import base64
            from urllib.parse import unquote_to_bytes
            data = base64.b64decode(m.group(4)) if m.group(3) else unquote_to_bytes(m.group(4))
        except Exception:
            return None
        if len(data) > max_bytes:
            return None
        return _save(data, ctype, url, dest_dir, prefix)
    try:
        with requests.get(url, headers=HEADERS, timeout=20, stream=True) as r:
            ctype = r.headers.get("content-type", "").split(";")[0].strip().lower()
            if r.status_code != 200 or ctype not in IMG_EXT:
                return None
            data = b""
            for chunk in r.iter_content(65536):
                data += chunk
                if len(data) > max_bytes:
                    return None
    except requests.RequestException:
        return None
    return _save(data, ctype, url, dest_dir, prefix)


def _save(data: bytes, ctype: str, url: str, dest_dir: Path, prefix: str) -> str | None:
    if len(data) < 4000 and ctype != "image/svg+xml":  # icons / spacers
        return None
    if ctype == "image/svg+xml" and (len(data) < 1500 or re.search(rb"<script|\son\w+\s*=|javascript:", data, re.I)):
        return None  # tiny icon SVGs, or scriptable SVGs
    dest_dir.mkdir(parents=True, exist_ok=True)
    name = f"{prefix}_{hashlib.sha1(url.encode()).hexdigest()[:10]}.{IMG_EXT[ctype]}"
    (dest_dir / name).write_bytes(data)
    return f"images/{name}"
