"""C6: web research actions for the researcher and coder roles.

web.fetch reads one public page as text; web.search uses the DuckDuckGo HTML
endpoint (no key needed). Private, loopback and link-local hosts are refused.
All network calls go through HttpTransport so tests can script the answers.
"""
from __future__ import annotations

import ipaddress
import json
import socket
import urllib.parse
from html.parser import HTMLParser
from typing import Any

from .providers import HttpTransport, ProviderError, UrllibTransport

WEB_OPS = ["search", "fetch"]
DDG_URL = "https://html.duckduckgo.com/html/?q="
USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Jarvis/0.1"


class WebError(RuntimeError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def _blocked_ip(ip: ipaddress._BaseAddress) -> bool:
    return bool(ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast or ip.is_unspecified)


def check_url(url: str) -> str:
    raw = str(url or "").strip()
    if not raw:
        raise WebError("bad_request", "A URL is required.")
    if len(raw) > 2000:
        raise WebError("bad_request", "The URL is too long.")
    parsed = urllib.parse.urlsplit(raw)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise WebError("bad_request", "Only http and https URLs can be fetched.")
    host = parsed.hostname.lower()
    if host == "localhost" or host.endswith((".local", ".internal", ".localhost")):
        raise WebError("blocked_host", "Private and local hosts cannot be fetched.")
    try:
        ip = ipaddress.ip_address(host)
        if _blocked_ip(ip):
            raise WebError("blocked_host", "Private and local hosts cannot be fetched.")
    except ValueError:
        pass
    return raw


def _check_resolved(url: str) -> None:
    """Block hostnames that resolve to a private address (DNS rebinding guard)."""
    host = urllib.parse.urlsplit(url).hostname or ""
    try:
        infos = socket.getaddrinfo(host, None)
    except OSError:
        return  # unreachable hosts are reported later as a network error
    for info in infos:
        try:
            ip = ipaddress.ip_address(info[4][0])
        except ValueError:
            continue
        if _blocked_ip(ip):
            raise WebError("blocked_host", "Private and local hosts cannot be fetched.")


class _TextParser(HTMLParser):
    """Collects title, visible text and links; skips script, style and svg."""

    SKIP = ("script", "style", "noscript", "template", "svg")
    BREAKS = ("p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "section", "article", "table")

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.title = ""
        self.parts: list[str] = []
        self.links: list[dict[str, str]] = []
        self._skip = 0
        self._in_title = False
        self._href: str | None = None
        self._anchor: list[str] = []

    def handle_starttag(self, tag: str, attrs: Any) -> None:
        tag = tag.lower()
        if tag in self.SKIP:
            self._skip += 1
        elif tag == "title":
            self._in_title = True
        elif tag == "a":
            self._href = dict(attrs).get("href") or ""
            self._anchor = []
        elif tag in self.BREAKS:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag in self.SKIP and self._skip:
            self._skip -= 1
        elif tag == "title":
            self._in_title = False
        elif tag == "a" and self._href is not None:
            text = " ".join("".join(self._anchor).split())
            if text and self._href:
                self.links.append({"text": text[:160], "href": self._href[:1000]})
            self._href = None
            self._anchor = []

    def handle_data(self, data: str) -> None:
        if self._skip:
            return
        if self._in_title:
            self.title += data
            return
        if self._href is not None:
            self._anchor.append(data)
        self.parts.append(data)

    def text(self) -> str:
        lines = [" ".join(line.split()) for line in "".join(self.parts).splitlines()]
        return "\n".join(line for line in lines if line)


def _unwrap_link(href: str) -> str:
    href = (href or "").strip()
    if href.startswith("//"):
        href = "https:" + href
    parsed = urllib.parse.urlsplit(href)
    if parsed.netloc.endswith("duckduckgo.com") and parsed.path.startswith("/l/"):
        target = urllib.parse.parse_qs(parsed.query).get("uddg")
        if target:
            return urllib.parse.unquote(target[0])
    return href


class _DdgParser(HTMLParser):
    """Reads result links and snippets from the DuckDuckGo HTML page."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.results: list[dict[str, str]] = []
        self._field: str | None = None
        self._buf: list[str] = []
        self._href = ""

    def handle_starttag(self, tag: str, attrs: Any) -> None:
        cls = dict(attrs).get("class") or ""
        classes = cls.split()
        if tag == "a" and "result__a" in classes:
            self._flush()
            self._field = "title"
            self._buf = []
            self._href = dict(attrs).get("href") or ""
        elif "result__snippet" in classes and self._field != "title":
            self._flush()
            self._field = "snippet"
            self._buf = []
        elif self._field:
            self._buf.append(" ")

    def handle_endtag(self, tag: str) -> None:
        if self._field == "title" and tag == "a":
            self._flush()

    def handle_data(self, data: str) -> None:
        if self._field:
            self._buf.append(data)

    def _flush(self) -> None:
        if not self._field:
            return
        text = " ".join("".join(self._buf).split())
        if self._field == "title" and text and self._href:
            self.results.append({"title": text[:200], "url": _unwrap_link(self._href)[:1000], "snippet": ""})
        elif self._field == "snippet" and self.results and not self.results[-1]["snippet"] and text:
            self.results[-1]["snippet"] = text[:400]
        self._field = None
        self._buf = []

    def finish(self) -> None:
        self._flush()


def fetch_page(url: str, max_chars: int = 4000, transport: HttpTransport | None = None, timeout: float = 20.0) -> dict[str, Any]:
    target = check_url(url)
    if transport is None or isinstance(transport, UrllibTransport):
        _check_resolved(target)
    http = transport or UrllibTransport()
    try:
        resp = http.request("GET", target, headers={"Accept": "text/html, text/plain;q=0.9, application/json;q=0.8", "User-Agent": USER_AGENT}, timeout=timeout)
    except ProviderError as exc:
        raise WebError("network", "The page could not be reached: " + exc.message) from exc
    if not (200 <= resp.status < 300):
        raise WebError("http_error", f"The page returned status {resp.status}.")
    links: list[dict[str, str]] = []
    if isinstance(resp.payload, (dict, list)):
        title = ""
        text = json.dumps(resp.payload, ensure_ascii=False)
    else:
        parser = _TextParser()
        parser.feed(resp.text or "")
        parser.close()
        title = " ".join(parser.title.split())[:200]
        text = parser.text()
        links = parser.links[:20]
    if len(text) > max_chars:
        text = text[:max_chars]
    return {"ok": True, "url": target, "status": resp.status, "title": title, "text": text, "chars": len(text), "links": links}


def search_web(query: str, max_results: int = 5, transport: HttpTransport | None = None, timeout: float = 20.0) -> dict[str, Any]:
    q = " ".join(str(query or "").split())
    if not q or len(q) > 400:
        raise WebError("bad_request", "A search query of 1 to 400 characters is required.")
    try:
        limit = max(1, min(10, int(max_results or 5)))
    except (TypeError, ValueError) as exc:
        raise WebError("bad_request", "max_results must be a number from 1 to 10.") from exc
    url = DDG_URL + urllib.parse.quote_plus(q)
    http = transport or UrllibTransport()
    try:
        resp = http.request("GET", url, headers={"Accept": "text/html", "User-Agent": USER_AGENT}, timeout=timeout)
    except ProviderError as exc:
        raise WebError("network", "The search page could not be reached: " + exc.message) from exc
    if not (200 <= resp.status < 300):
        raise WebError("http_error", f"The search page returned status {resp.status}.")
    parser = _DdgParser()
    parser.feed(resp.text or "")
    parser.close()
    parser.finish()
    results = parser.results[:limit]
    if not results:
        raise WebError("no_results", "The search returned no results. Try other words or use web.fetch on a known link.")
    return {"ok": True, "query": q, "results": results, "count": len(results), "source": "duckduckgo"}
