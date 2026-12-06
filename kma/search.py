"""Find candidate technical blog posts for a topic with a real web search."""
from __future__ import annotations

import logging
import time
from urllib.parse import urlparse

log = logging.getLogger("kma.search")

DENY_DOMAINS = {
    "youtube.com", "youtu.be", "reddit.com", "quora.com", "facebook.com", "twitter.com", "x.com",
    "linkedin.com", "pinterest.com", "tiktok.com", "instagram.com", "geeksforgeeks.org",
    "w3schools.com", "tutorialspoint.com", "javatpoint.com", "programiz.com", "simplilearn.com",
    "educba.com", "guru99.com", "coursera.org", "udemy.com", "amazon.com", "stackoverflow.com",
    "stackexchange.com", "slideshare.net", "scribd.com", "researchgate.net", "chegg.com",
    "brainly.com", "byjus.com", "studocu.com", "techtarget.com", "spiceworks.com", "baeldung.com",
    "interviewbit.com", "naukri.com", "upgrad.com", "analyticsvidhya.com", "herovired.com",
    "wikipedia.org",
    # paywalled / bot-blocking (403 or abstract-only stubs)
    "medium.com", "link.springer.com", "mdpi.com", "sciencedirect.com", "ieeexplore.ieee.org",
    "dl.acm.org", "tandfonline.com", "wiley.com", "numberanalytics.com", "semanticscholar.org",
}

BOOST_DOMAINS = {
    "brendangregg.com", "lwn.net", "jvns.ca", "aphyr.com", "danluu.com", "eli.thegreenplace.net",
    "preshing.com", "fgiesen.wordpress.com", "travisdowns.github.io", "lemire.me", "rachelbythebay.com",
    "blog.cloudflare.com", "netflixtechblog.com", "engineering.fb.com", "research.google",
    "martinfowler.com", "muratbuffalo.blogspot.com", "jack-vanlightly.com", "smalldatum.blogspot.com",
    "justinjaffray.com", "fly.io", "tigerbeetle.com", "cockroachlabs.com", "planetscale.com",
    "sqlite.org", "kernel.org", "docs.kernel.org", "ebpf.io", "cilium.io", "arxiv.org",
    "queue.acm.org", "cacm.acm.org", "usenix.org", "nullprogram.com", "matklad.github.io",
    "without.boats", "fasterthanli.me", "ciechanow.ski", "cp-algorithms.com", "codeforces.com",
    "usaco.guide", "timilearning.com", "blog.acolyer.org", "highscalability.com", "jepsen.io",
    "lucumr.pocoo.org", "drewdevault.com", "eatonphil.com", "notes.eatonphil.com", "huonw.github.io",
    "mechanical-sympathy.blogspot.com", "randomascii.wordpress.com", "chipsandcheese.com",
    "developer.nvidia.com", "siboehm.com", "horace.io", "lilianweng.github.io", "colah.github.io",
    "jalammar.github.io", "karpathy.github.io", "distill.pub", "dropbox.tech", "slack.engineering",
    "discord.com", "uber.com", "stripe.com", "github.blog", "aws.amazon.com", "databricks.com",
}

BAD_PATH_HINTS = ("/tag/", "/tags/", "/category/", "/search", "/login", "/signup", "/jobs", ".pdf")


def domain_of(url: str) -> str:
    host = (urlparse(url).hostname or "").lower()
    return host[4:] if host.startswith("www.") else host


def _matches(host: str, domains: set[str]) -> bool:
    return any(host == d or host.endswith("." + d) for d in domains)


def is_allowed(url: str) -> bool:
    if not url.startswith(("http://", "https://")):
        return False
    host = domain_of(url)
    if _matches(host, DENY_DOMAINS):
        return False
    low = url.lower()
    return not any(h in low for h in BAD_PATH_HINTS)


def boost(url: str) -> float:
    return 1.0 if _matches(domain_of(url), BOOST_DOMAINS) else 0.0


def _ddg(query: str, n: int) -> list[dict]:
    try:
        from ddgs import DDGS
    except ImportError:
        try:
            from duckduckgo_search import DDGS  # older package name
        except ImportError:
            log.error("ddgs not installed: pip install ddgs")
            return []
    for attempt in range(3):
        try:
            res = list(DDGS().text(query, max_results=n))
            return [{"url": r.get("href") or r.get("url"), "title": r.get("title", ""), "snippet": r.get("body", "")} for r in res]
        except Exception as e:
            log.warning("search failed for %r (attempt %d): %s", query, attempt + 1, e)
            time.sleep(3 * (attempt + 1))
    return []


def search_candidates(topic: str, exclude_urls: set[str] | None = None, wide: bool = False, limit: int = 20) -> list[dict]:
    exclude_urls = exclude_urls or set()
    queries = [f"{topic}", f"{topic} internals deep dive", f"{topic} engineering blog"]
    if wide:
        queries += [f"{topic} explained in depth", f"{topic} implementation", f"how {topic} works under the hood"]
    seen, out = set(), []
    for q in queries:
        for r in _ddg(q, 10):
            url = (r["url"] or "").split("#")[0]
            if not url or url in seen or url in exclude_urls or not is_allowed(url):
                continue
            seen.add(url)
            r["url"] = url
            r["boost"] = boost(url)
            out.append(r)
        time.sleep(1.0)  # be polite to the search endpoint
    # Prefer boosted domains, then keep search order; max 2 per domain for diversity.
    per_domain: dict[str, int] = {}
    ranked = []
    for r in sorted(out, key=lambda r: -r["boost"]):
        d = domain_of(r["url"])
        if per_domain.get(d, 0) >= 2:
            continue
        per_domain[d] = per_domain.get(d, 0) + 1
        ranked.append(r)
    log.info("search: %d candidates for %r", len(ranked), topic)
    return ranked[:limit]
