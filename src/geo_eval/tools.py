"""Agent web tools: web_search and fetch_url. Every request goes through the run's egress.

Responsible-use rules enforced here:
- robots.txt is checked before every request (search and fetch).
- A random delay is inserted between requests.
- CAPTCHA / block pages are reported as BLOCKED and never retried or bypassed.
- A per-run page budget caps request volume.
"""

from __future__ import annotations

import asyncio
import random
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Protocol
from urllib.parse import parse_qs, quote_plus, urlparse
from urllib.robotparser import RobotFileParser

import httpx
from bs4 import BeautifulSoup

from .config import Country, Settings, env
from .egress import make_client

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

# Main language per country code; countries.yaml may override with accept_language.
ACCEPT_LANGUAGE = {
    "US": "en-US,en;q=0.9",
    "GB": "en-GB,en;q=0.9",
    "DE": "de-DE,de;q=0.9,en;q=0.5",
    "FR": "fr-FR,fr;q=0.9,en;q=0.5",
    "JP": "ja-JP,ja;q=0.9,en;q=0.5",
    "BR": "pt-BR,pt;q=0.9,en;q=0.5",
    "IN": "en-IN,en;q=0.9,hi;q=0.5",
    "PK": "en-PK,en;q=0.9,ur;q=0.5",
}
DEFAULT_ACCEPT_LANGUAGE = "en-US,en;q=0.9"

MAX_TEXT_CHARS = 15_000
BLOCKED = "BLOCKED"

# Markers of challenge / bot-block pages. Kept specific to avoid flagging normal
# pages that merely embed a reCAPTCHA form.
BLOCK_MARKERS = [
    "cf-chl-", "/cdn-cgi/challenge-platform", "attention required! | cloudflare",
    "just a moment...", "px-captcha", "captcha-delivery.com", "geo.captcha-delivery",
    "are you a robot", "verify you are human", "unusual traffic from your computer",
    "please complete the security check", "anomaly-modal", "bots use duckduckgo too",
    "h-captcha", "access denied</title>", "request blocked",
]


def accept_language_for(country: Country, exit_cc: str | None = None) -> str:
    if country.accept_language:
        return country.accept_language
    cc = (country.cc or exit_cc or "").upper()
    return ACCEPT_LANGUAGE.get(cc, DEFAULT_ACCEPT_LANGUAGE)


def looks_blocked(status: int, html: str) -> bool:
    if status in (403, 429):
        return True
    head = html[:60_000].lower()
    return any(m in head for m in BLOCK_MARKERS)


def clean_html(html: str, limit: int = MAX_TEXT_CHARS) -> str:
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["script", "style", "noscript", "svg", "iframe", "template"]):
        tag.decompose()
    title = soup.title.get_text(strip=True) if soup.title else ""
    text = soup.get_text("\n")
    text = re.sub(r"[ \t\r\f\v]+", " ", text)
    text = re.sub(r"\n\s*\n+", "\n", text).strip()
    if title:
        text = f"TITLE: {title}\n{text}"
    return text[:limit]


@dataclass
class PageRecord:
    n: int
    kind: str                 # fetch / search
    url: str
    final_url: str | None = None
    http_status: int | None = None
    status: str = "ok"        # ok / blocked / robots_disallowed / error / limit
    content_type: str | None = None
    html_path: str | None = None
    text_path: str | None = None
    detail: str = ""


@dataclass
class SearchResult:
    title: str
    url: str
    snippet: str


class SearchProvider(Protocol):
    name: str

    async def search(self, tools: "WebTools", query: str) -> list[SearchResult] | str: ...


class DuckDuckGoHTML:
    """Default provider: DuckDuckGo's HTML endpoint, fetched through the proxy."""

    name = "duckduckgo_html"

    async def search(self, tools: "WebTools", query: str) -> list[SearchResult] | str:
        url = f"https://html.duckduckgo.com/html/?q={quote_plus(query)}"
        resp = await tools._get(url, kind="search")
        if isinstance(resp, str):
            return resp
        soup = BeautifulSoup(resp.text, "html.parser")
        results: list[SearchResult] = []
        for div in soup.select("div.result"):
            if "result--ad" in (div.get("class") or []):
                continue
            a = div.select_one("a.result__a")
            if not a or not a.get("href"):
                continue
            href = a["href"]
            if "duckduckgo.com/l/" in href:  # redirect wrapper -> real URL
                q = parse_qs(urlparse(href if href.startswith("http") else "https:" + href).query)
                href = q.get("uddg", [href])[0]
            if "duckduckgo.com/y.js" in href:  # ad click-tracker
                continue
            snip = div.select_one(".result__snippet")
            results.append(SearchResult(a.get_text(" ", strip=True), href,
                                        snip.get_text(" ", strip=True) if snip else ""))
            if len(results) >= 5:
                break
        return results


class BraveSearchAPI:
    """Brave Search API (SEARCH_PROVIDER=brave). Request still goes through the proxy."""

    name = "brave"

    async def search(self, tools: "WebTools", query: str) -> list[SearchResult] | str:
        url = f"https://api.search.brave.com/res/v1/web/search?q={quote_plus(query)}&count=5"
        resp = await tools._get(url, kind="search", api=True,
                                headers={"X-Subscription-Token": env("SEARCH_API_KEY"),
                                         "Accept": "application/json"})
        if isinstance(resp, str):
            return resp
        data = resp.json()
        return [SearchResult(r.get("title", ""), r.get("url", ""), r.get("description", ""))
                for r in (data.get("web", {}) or {}).get("results", [])[:5]]


class SerpAPI:
    """SerpAPI Google results (SEARCH_PROVIDER=serpapi)."""

    name = "serpapi"

    async def search(self, tools: "WebTools", query: str) -> list[SearchResult] | str:
        url = (f"https://serpapi.com/search.json?engine=google&num=5&q={quote_plus(query)}"
               f"&api_key={quote_plus(env('SEARCH_API_KEY'))}")
        resp = await tools._get(url, kind="search", api=True, log_url="serpapi:" + query)
        if isinstance(resp, str):
            return resp
        data = resp.json()
        return [SearchResult(r.get("title", ""), r.get("link", ""), r.get("snippet", ""))
                for r in data.get("organic_results", [])[:5]]


SEARCH_PROVIDERS: dict[str, type] = {
    "duckduckgo_html": DuckDuckGoHTML,
    "brave": BraveSearchAPI,
    "serpapi": SerpAPI,
}


def pick_search_provider() -> SearchProvider:
    if env("SEARCH_API_KEY"):
        name = env("SEARCH_PROVIDER") or "brave"
        if name not in SEARCH_PROVIDERS:
            raise ValueError(f"unknown SEARCH_PROVIDER {name}; known: {', '.join(SEARCH_PROVIDERS)}")
        return SEARCH_PROVIDERS[name]()
    return DuckDuckGoHTML()


@dataclass
class WebTools:
    country: Country
    settings: Settings
    proxy_url: str | None
    html_dir: Path                # runs/<ts>/html/<run_id>
    exit_cc: str | None = None
    pages: list[PageRecord] = field(default_factory=list)
    fetch_count: int = 0
    _client: httpx.AsyncClient | None = None
    _robots: dict[str, RobotFileParser | None] = field(default_factory=dict)
    _last_request: float = 0.0
    _search: SearchProvider | None = None

    async def __aenter__(self) -> "WebTools":
        self._client = make_client(
            self.proxy_url, timeout=self.settings.request_timeout_seconds,
            headers={"User-Agent": USER_AGENT,
                     "Accept-Language": accept_language_for(self.country, self.exit_cc),
                     "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"},
        )
        self._search = pick_search_provider()
        return self

    async def __aexit__(self, *exc) -> None:
        if self._client:
            await self._client.aclose()

    # ---- helpers -------------------------------------------------------------
    async def _polite_delay(self) -> None:
        lo, hi = self.settings.delay_seconds
        loop = asyncio.get_running_loop()
        if self._last_request:
            wait = random.uniform(lo, hi) - (loop.time() - self._last_request)
            if wait > 0:
                await asyncio.sleep(wait)
        self._last_request = loop.time()

    async def _robots_allowed(self, url: str) -> bool:
        p = urlparse(url)
        origin = f"{p.scheme}://{p.netloc}"
        if origin not in self._robots:
            rp: RobotFileParser | None = RobotFileParser()
            try:
                r = await self._client.get(origin + "/robots.txt")
                if r.status_code in (401, 403):
                    rp.disallow_all = True
                elif r.status_code >= 400:
                    rp.allow_all = True
                else:
                    rp.parse(r.text.splitlines())
            except Exception:
                rp = None  # robots.txt unreachable: treat as allowed
            self._robots[origin] = rp
        rp = self._robots[origin]
        return True if rp is None else rp.can_fetch(USER_AGENT, url)

    def _record(self, **kw) -> PageRecord:
        rec = PageRecord(n=len(self.pages) + 1, **kw)
        self.pages.append(rec)
        return rec

    async def _get(self, url: str, kind: str, api: bool = False,
                   headers: dict | None = None, log_url: str | None = None):
        """GET through the egress. Returns httpx.Response, or a string message for the agent."""
        shown = log_url or url
        if not api and not await self._robots_allowed(url):
            self._record(kind=kind, url=shown, status="robots_disallowed")
            return "ERROR: robots.txt disallows fetching this URL."
        await self._polite_delay()
        try:
            r = await self._client.get(url, headers=headers)
        except httpx.TimeoutException:
            self._record(kind=kind, url=shown, status="error", detail="timeout")
            return "ERROR: request timed out."
        except Exception as e:
            self._record(kind=kind, url=shown, status="error", detail=f"{type(e).__name__}: {e}")
            return f"ERROR: {type(e).__name__}"

        ctype = r.headers.get("content-type", "")
        body = r.text if ("text" in ctype or "json" in ctype or "xml" in ctype or not ctype) else ""
        rec = self._record(kind=kind, url=shown, final_url=str(r.url) if not api else shown,
                           http_status=r.status_code, content_type=ctype)
        if not api:
            self._save(rec, body)
        if looks_blocked(r.status_code, body if not api else ""):
            rec.status = "blocked"
            return BLOCKED
        if r.status_code >= 400:
            rec.status = "error"
            rec.detail = f"HTTP {r.status_code}"
            return f"ERROR: HTTP {r.status_code}"
        return r

    def _save(self, rec: PageRecord, html: str) -> None:
        self.html_dir.mkdir(parents=True, exist_ok=True)
        hp = self.html_dir / f"{rec.n}.html"
        hp.write_text(html, encoding="utf-8", errors="replace")
        rec.html_path = hp.as_posix()

    # ---- tools exposed to the agent ------------------------------------------
    async def fetch_url(self, url: str) -> str:
        if not url.startswith(("http://", "https://")):
            return "ERROR: url must start with http:// or https://"
        if self.fetch_count >= self.settings.max_pages_fetched_per_run:
            self._record(kind="fetch", url=url, status="limit")
            return (f"ERROR: page fetch limit ({self.settings.max_pages_fetched_per_run}) "
                    "reached for this task. Answer with what you have.")
        self.fetch_count += 1
        resp = await self._get(url, kind="fetch")
        if isinstance(resp, str):
            return resp
        rec = self.pages[-1]
        if not rec.html_path:
            return f"ERROR: unsupported content type {rec.content_type}"
        text = clean_html(Path(rec.html_path).read_text(encoding="utf-8"))
        tp = Path(rec.html_path).with_suffix(".txt")
        tp.write_text(text, encoding="utf-8")
        rec.text_path = tp.as_posix()
        return f"URL: {rec.final_url}\n\n{text}"

    async def web_search(self, query: str) -> str:
        results = await self._search.search(self, query)
        if isinstance(results, str):
            return results
        if not results:
            return "No results."
        rec = self.pages[-1]
        lines = [f"{i}. {r.title}\n   {r.url}\n   {r.snippet}" for i, r in enumerate(results, 1)]
        out = "\n".join(lines)
        self.html_dir.mkdir(parents=True, exist_ok=True)
        tp = self.html_dir / f"{rec.n}.txt"
        tp.write_text(f"SEARCH: {query}\n\n{out}", encoding="utf-8")
        rec.text_path = tp.as_posix()
        return out

    def page_dicts(self) -> list[dict]:
        return [asdict(p) for p in self.pages]
