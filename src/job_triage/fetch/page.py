"""Read the vacancy's own page when a Telegram post links one.

Deterministic code, synchronous, read-only: one GET per job, no cookies, no login, no
form posts. The URL comes from an untrusted post, so before every request, and for every
redirect hop, `PageFetcher` refuses:
- anything that is not http(s);
- hosts in the deny list of `config/page_fetch.yaml` (hh.ru, LinkedIn, Habr Career:
  CLAUDE.md rule 5; Telegram; application forms);
- hosts that resolve to a non-public address (localhost, private networks, cloud
  metadata), so a post cannot make the worker call internal services.
The check resolves the name separately from the connection that follows (in httpx and in
the browser alike), so a hostile DNS server could still answer differently the second
time; acceptable for a worker that has nothing private next to it.

A page whose main text is too short is usually rendered by JavaScript: one attempt with
headless Chromium (Playwright) follows, under the same host rules. A 401/403/429 answer
or a captcha / login wall is `blocked`: there is no bypass. `fetch` never raises.

Docs: https://www.python-httpx.org/advanced/transports/ ,
https://trafilatura.readthedocs.io/en/latest/corefunctions.html ,
https://playwright.dev/python/docs/network
"""

import contextlib
import ipaddress
import socket
from collections.abc import Callable
from pathlib import Path
from typing import Self
from urllib.parse import urljoin, urlparse

import httpx
import structlog
import trafilatura
import yaml
from pydantic import BaseModel

from job_triage.models import PageResult

log = structlog.get_logger(__name__)

DEFAULT_PATH = Path("config/page_fetch.yaml")
BLOCKED_STATUSES = (401, 403, 429)

type Resolver = Callable[[str], list[str]]
# (url, may_request) -> rendered HTML, or None when the browser could not load the page.
type Browser = Callable[[str, Callable[[str], bool]], str | None]


class PageFetchConfig(BaseModel):
    denied_hosts: list[str]
    user_agent: str
    timeout_seconds: float
    max_redirects: int
    max_bytes: int
    min_text_chars: int
    browser_enabled: bool
    max_text_chars: int
    wall_markers: list[str]

    @classmethod
    def from_yaml(cls, path: Path = DEFAULT_PATH) -> Self:
        with path.open(encoding="utf-8") as f:
            return cls.model_validate(yaml.safe_load(f))

    def denies(self, url: str) -> bool:
        parsed = urlparse(url)
        host = (parsed.hostname or "").lower().rstrip(".")
        for entry in self.denied_hosts:
            denied_host, _, denied_path = entry.lower().partition("/")
            if host != denied_host and not host.endswith(f".{denied_host}"):
                continue
            if not denied_path or parsed.path.lstrip("/").lower().startswith(denied_path):
                return True
        return False


def resolve_host(host: str) -> list[str]:
    """All addresses the name resolves to; [] when it does not resolve."""
    try:
        return sorted({str(info[4][0]) for info in socket.getaddrinfo(host, None)})
    except (socket.gaierror, UnicodeError):
        return []


def html_to_text(html: str | bytes) -> str:
    """Main text of a page, without menus and footers ('' when there is none)."""
    return (trafilatura.extract(html, include_comments=False, favor_recall=True) or "").strip()


class PageFetcher:
    def __init__(
        self,
        config: PageFetchConfig,
        *,
        transport: httpx.BaseTransport | None = None,
        resolve: Resolver = resolve_host,
        browser: Browser | None = None,
    ) -> None:
        """`transport`, `resolve` and `browser` are replaced in tests (no network)."""
        self._config = config
        self._transport = transport
        self._resolve = resolve
        self._browser = browser or self._playwright
        self._public: dict[str, bool] = {}  # host -> resolves to public addresses only

    def fetch(self, url: str) -> PageResult:
        try:
            return self._fetch(url)
        except httpx.HTTPError as e:
            return PageResult(status="failed", detail=type(e).__name__)
        except Exception as e:
            log.exception("page_fetch_error")
            return PageResult(status="failed", detail=type(e).__name__)

    def refusal(self, url: str) -> str | None:
        """Why this URL must not be requested, or None when it may be."""
        parsed = urlparse(url)
        host = parsed.hostname
        if parsed.scheme not in ("http", "https") or not host:
            return "not an http(s) URL"
        if self._config.denies(url):
            return f"denied host: {host}"
        if host not in self._public:
            addresses = self._resolve(host)
            self._public[host] = bool(addresses) and all(
                ipaddress.ip_address(a).is_global for a in addresses
            )
        if not self._public[host]:
            return f"not a public address: {host}"
        return None

    def _fetch(self, url: str) -> PageResult:
        cfg = self._config
        with httpx.Client(
            transport=self._transport,
            headers={"User-Agent": cfg.user_agent},
            timeout=cfg.timeout_seconds,
            follow_redirects=False,  # every hop is checked below
        ) as client:
            for _ in range(cfg.max_redirects + 1):
                if reason := self.refusal(url):
                    return PageResult(status="denied", detail=reason)
                with client.stream("GET", url) as response:
                    if response.is_redirect and "location" in response.headers:
                        url = urljoin(url, response.headers["location"])
                        continue
                    outcome = self._read(response)
                break
            else:
                return PageResult(status="failed", detail="too many redirects")
        if isinstance(outcome, PageResult):
            return outcome
        return self._to_result(url, outcome)

    def _read(self, response: httpx.Response) -> PageResult | bytes:
        """The body, or the reason there is nothing to read."""
        if response.status_code in BLOCKED_STATUSES:
            return PageResult(status="blocked", detail=f"HTTP {response.status_code}")
        if response.status_code >= 400:
            return PageResult(status="failed", detail=f"HTTP {response.status_code}")
        content_type = response.headers.get("content-type", "").lower()
        if "html" not in content_type and not content_type.startswith("text/plain"):
            return PageResult(status="failed", detail=f"not HTML: {content_type or 'no type'}")
        body = b""
        for chunk in response.iter_bytes():
            body += chunk
            if len(body) > self._config.max_bytes:
                return PageResult(status="failed", detail="response too large")
        return body

    def _to_result(self, url: str, body: bytes) -> PageResult:
        cfg = self._config
        text = html_to_text(body)
        if len(text) >= cfg.min_text_chars:
            return PageResult(status="ok", text=text[: cfg.max_text_chars], via="http")
        if self._is_wall(body.decode("utf-8", errors="replace")):
            return PageResult(status="blocked", detail="captcha or login wall")
        if not cfg.browser_enabled:
            return PageResult(status="empty", detail="no usable text")

        html = self._browser(url, lambda u: self.refusal(u) is None)
        if html is None:
            return PageResult(status="empty", detail="no usable text; browser unavailable")
        html = html[: cfg.max_bytes]
        text = html_to_text(html)
        if len(text) >= cfg.min_text_chars:
            return PageResult(status="ok", text=text[: cfg.max_text_chars], via="browser")
        if self._is_wall(html):
            return PageResult(status="blocked", detail="captcha or login wall", via="browser")
        return PageResult(status="empty", detail="no usable text", via="browser")

    def _is_wall(self, html: str) -> bool:
        lowered = html.lower()
        return any(marker.lower() in lowered for marker in self._config.wall_markers)

    def _playwright(self, url: str, may_request: Callable[[str], bool]) -> str | None:
        """Load the page in headless Chromium and return its HTML after scripts ran.

        A fresh context per page: no cookies, no storage, no downloads. Every request the
        page makes goes through `may_request`, so scripts cannot reach denied or
        non-public hosts either; images, media and fonts are skipped. `route()` does not
        see WebSockets, so all of them are mocked: none reaches a server.
        Docs: https://playwright.dev/python/docs/mock#mock-websockets
        """
        from playwright.sync_api import Error, Route, sync_playwright
        from playwright.sync_api import TimeoutError as PlaywrightTimeout

        timeout_ms = self._config.timeout_seconds * 1000

        def guard(route: Route) -> None:
            request = route.request
            if request.resource_type in ("image", "media", "font") or not may_request(request.url):
                route.abort()
            else:
                route.continue_()

        try:
            with sync_playwright() as p:
                browser = p.chromium.launch(headless=True)
                try:
                    context = browser.new_context(accept_downloads=False, service_workers="block")
                    context.route("**/*", guard)
                    context.route_web_socket(lambda _url: True, lambda _ws: None)
                    page = context.new_page()
                    page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
                    # A page that keeps polling never goes idle: take what has rendered.
                    with contextlib.suppress(PlaywrightTimeout):
                        page.wait_for_load_state("networkidle", timeout=timeout_ms)
                    return page.content()
                finally:
                    browser.close()
        except Error as e:
            # Also when Chromium is not installed: `uv run playwright install chromium`.
            log.warning("browser_failed", error=str(e).splitlines()[0][:200])
            return None
