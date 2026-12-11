"""Citation verification: never trust a Gemini citation until code has fetched the page and found
the quote in it.

Why: developers report Gemini returning real-sounding but fabricated URLs even with Search grounding
(discuss.ai.google.dev, 2025-2026); grounding links are vertexaisearch redirect URLs, not the page
itself; and grounding metadata can be missing when search runs during thinking (Jul 2026 report).

Steps, all deterministic except the optional support check:
  1. fetch the URL (follow redirects -> real page), record final URL + HTTP status
  2. mark trusted / untrusted by domain allowlist (config [verify].trusted_domains)
  3. turn HTML into text, normalise, and look for the quote: exact -> 'verified',
     fuzzy >= threshold -> 'near_match', else 'quote_not_found'
  4. optional model pass (a different, cheap model): does the verified quote support the claim?
Nothing is silently dropped: every citation gets a status and goes into the ledger.
"""
from __future__ import annotations

import difflib
import html
import re
import unicodedata
from dataclasses import dataclass
from html.parser import HTMLParser
from typing import Callable
from urllib.parse import urlparse


class _TextOnly(HTMLParser):
    SKIP = {"script", "style", "noscript", "svg", "head"}

    def __init__(self):
        super().__init__()
        self.out: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in self.SKIP:
            self._skip += 1
        elif tag in ("p", "br", "div", "li", "tr", "h1", "h2", "h3", "h4", "section"):
            self.out.append("\n")

    def handle_endtag(self, tag):
        if tag in self.SKIP and self._skip:
            self._skip -= 1

    def handle_data(self, data):
        if not self._skip:
            self.out.append(data)


def html_to_text(raw: str) -> str:
    p = _TextOnly()
    p.feed(raw)
    return html.unescape("".join(p.out))


def normalise(s: str) -> str:
    s = unicodedata.normalize("NFKC", s).lower()
    s = s.replace("’", "'").replace("‘", "'").replace("“", '"').replace("”", '"')
    s = re.sub(r"[^\w\s]", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def find_quote(quote: str, page_text: str, threshold: float = 0.9) -> tuple[str, float]:
    q, t = normalise(quote), normalise(page_text)
    if not q:
        return "no_quote", 0.0
    if q in t:
        return "verified", 1.0
    # Fuzzy: slide a window of the quote's length over the page, in word steps.
    qw, tw = q.split(), t.split()
    n = len(qw)
    best = 0.0
    if n:
        # Small pages: every word position. Big pages: a cheap filter first, on words the quote shares.
        qset = set(qw)
        step = 1 if len(tw) < 20000 else max(1, n // 4)
        for i in range(0, max(1, len(tw) - n + 2), step):
            if len(tw) >= 20000 and sum(w in qset for w in tw[i:i + n]) < n // 2:
                continue
            for size in (n - 1, n, n + 1):   # the quote may drop or add a word
                if size < 1:
                    continue
                r = difflib.SequenceMatcher(None, q, " ".join(tw[i:i + size])).ratio()
                if r > best:
                    best = r
            if best >= 0.99:
                break
    return ("near_match" if best >= threshold else "quote_not_found"), round(best, 3)


def is_trusted(url: str, trusted: tuple[str, ...]) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return any(host == d or host.endswith("." + d) for d in trusted)


@dataclass
class Fetched:
    final_url: str
    status: int
    text: str
    error: str = ""


def http_fetch(url: str, timeout_s: int = 30, user_agent: str = "research-harness/0.1") -> Fetched:
    import httpx  # installed with google-genai
    try:
        r = httpx.get(url, follow_redirects=True, timeout=timeout_s, headers={"User-Agent": user_agent})
    except Exception as e:
        return Fetched(url, 0, "", f"{type(e).__name__}: {e}")
    ctype = r.headers.get("content-type", "")
    if "pdf" in ctype:
        return Fetched(str(r.url), r.status_code, "", "PDF: extract text before checking (not built yet)")
    text = html_to_text(r.text) if "html" in ctype or r.text.lstrip().startswith("<") else r.text
    return Fetched(str(r.url), r.status_code, text)


def verify_findings(findings: list[dict], *, trusted: tuple[str, ...], threshold: float = 0.9,
                    fetch: Callable[[str], Fetched] | None = None) -> list[dict]:
    """findings: [{claim, source_url, quote, ...}] -> same dicts plus verification fields."""
    fetch = fetch or http_fetch
    cache: dict[str, Fetched] = {}
    out = []
    for f in findings:
        url = f.get("source_url") or f.get("url") or ""
        rec = {"claim": f.get("claim"), "url": url, "quote": f.get("quote", ""),
               "trusted": is_trusted(url, trusted)}
        if url not in cache:
            cache[url] = fetch(url)
        page = cache[url]
        rec.update(final_url=page.final_url, http_status=page.status)
        rec["trusted"] = rec["trusted"] or is_trusted(page.final_url, trusted)
        if page.error or page.status >= 400 or not page.text:
            rec.update(status="fetch_failed", score=0.0, error=page.error or f"HTTP {page.status}")
        else:
            st, score = find_quote(rec["quote"], page.text, threshold)
            rec.update(status=st, score=score)
        rec["support"] = "unchecked"
        out.append(rec)
    return out


def summarise(checked: list[dict]) -> dict:
    total = len(checked)
    by = {}
    for c in checked:
        by[c["status"]] = by.get(c["status"], 0) + 1
    usable = [c for c in checked if c["status"] in ("verified", "near_match")]
    return {
        "total": total,
        "by_status": by,
        "usable": len(usable),
        "untrusted_domains": sorted({urlparse(c["final_url"] or c["url"]).hostname or "" for c in checked
                                     if not c["trusted"]}),
        "needs_human_review": total == 0 or len(usable) < total or any(not c["trusted"] for c in usable),
    }
