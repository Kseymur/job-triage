"""The job-page fetcher without network: httpx.MockTransport, a fake resolver and a fake
browser stand in for the outside world."""

from collections.abc import Callable

import httpx
import pytest

from job_triage.fetch.page import PageFetchConfig, PageFetcher
from tests.conftest import ROOT

PAGES = ROOT / "tests/fixtures/pages"
CONFIG = PageFetchConfig.from_yaml(ROOT / "config/page_fetch.yaml")
JOB_URL = "https://neurolab.example/jobs/ai-engineer"

PUBLIC, PRIVATE = "93.184.216.34", "10.0.0.5"
DNS = {
    "neurolab.example": [PUBLIC],
    "short.example": [PUBLIC],
    "intranet.example": [PRIVATE],
    "mixed.example": [PUBLIC, "127.0.0.1"],  # one private address is enough to refuse
    "hh.ru": [PUBLIC],
    "career.habr.com": [PUBLIC],
    "www.linkedin.com": [PUBLIC],
    "docs.google.com": [PUBLIC],
}


def page(name: str) -> bytes:
    return (PAGES / name).read_bytes()


def html(body: bytes, status: int = 200) -> httpx.Response:
    return httpx.Response(status, content=body, headers={"content-type": "text/html"})


def redirect(to: str) -> httpx.Response:
    return httpx.Response(302, headers={"location": to})


class Site:
    """Answers per URL and records what was requested."""

    def __init__(self, routes: dict[str, httpx.Response]) -> None:
        self.routes = routes
        self.requested: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requested.append(str(request.url))
        return self.routes[str(request.url)]


def no_browser(url: str, may_request: Callable[[str], bool]) -> str | None:
    raise AssertionError(f"the browser must not be used for {url}")


def fetcher(
    site: Site,
    browser: Callable[[str, Callable[[str], bool]], str | None] = no_browser,
    config: PageFetchConfig = CONFIG,
) -> PageFetcher:
    return PageFetcher(
        config,
        transport=httpx.MockTransport(site),
        resolve=lambda host: DNS.get(host, []),
        browser=browser,
    )


def test_normal_page_gives_main_text() -> None:
    site = Site({JOB_URL: html(page("job_page.html"))})

    result = fetcher(site).fetch(JOB_URL)

    assert (result.status, result.via) == ("ok", "http")
    assert result.text is not None
    assert "только кандидатов с гражданством РФ" in result.text  # what the post left out
    assert "Все права защищены" not in result.text  # footer dropped
    assert site.requested == [JOB_URL]  # one request, nothing else


def test_request_carries_the_generic_user_agent() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return html(page("job_page.html"))

    PageFetcher(CONFIG, transport=httpx.MockTransport(handler), resolve=lambda h: [PUBLIC]).fetch(
        JOB_URL
    )

    assert seen[0].headers["user-agent"] == CONFIG.user_agent
    assert "cookie" not in seen[0].headers
    assert "@" not in CONFIG.user_agent  # no email address (rule 7)


def test_text_is_truncated_to_the_configured_length() -> None:
    config = CONFIG.model_copy(update={"max_text_chars": 500})
    result = fetcher(Site({JOB_URL: html(page("job_page.html"))}), config=config).fetch(JOB_URL)
    assert result.status == "ok" and result.text is not None and len(result.text) == 500


@pytest.mark.parametrize(
    "url",
    [
        "https://hh.ru/vacancy/123",
        "https://career.habr.com/vacancies/1",
        "https://www.linkedin.com/jobs/view/1",  # subdomain of a denied host
        "https://docs.google.com/forms/d/e/abc/viewform",  # denied by path
        "https://intranet.example/jobs/1",  # resolves to a private address
        "https://mixed.example/jobs/1",
        "http://127.0.0.1:5433/",
        "http://[::1]/",
        "http://169.254.169.254/latest/meta-data/",  # cloud metadata
        "https://no-such-host.example/job",  # does not resolve
        "ftp://neurolab.example/job.html",
        "file:///etc/passwd",
        "not a url",
    ],
)
def test_refused_urls_are_never_requested(url: str) -> None:
    site = Site({})

    result = fetcher(site).fetch(url)

    assert result.status == "denied"
    assert site.requested == []


def test_path_rule_denies_only_that_path() -> None:
    assert CONFIG.denies("https://docs.google.com/forms/d/1")
    assert not CONFIG.denies("https://docs.google.com/document/d/1")
    assert not CONFIG.denies("https://nothh.ru/vacancy/1")  # a different host, not a subdomain


@pytest.mark.parametrize(
    "target", ["https://hh.ru/vacancy/123", "http://10.0.0.5/admin", "https://intranet.example/"]
)
def test_redirect_to_a_refused_address_stops_there(target: str) -> None:
    short = "https://short.example/abc"
    site = Site({short: redirect(target)})

    result = fetcher(site).fetch(short)

    assert result.status == "denied"
    assert site.requested == [short]  # the hop was not followed


def test_redirects_are_followed_within_the_limit() -> None:
    short = "https://short.example/abc"
    site = Site({short: redirect("/jobs/1"), "https://short.example/jobs/1": redirect(JOB_URL)})
    site.routes[JOB_URL] = html(page("job_page.html"))

    assert fetcher(site).fetch(short).status == "ok"
    assert site.requested == [short, "https://short.example/jobs/1", JOB_URL]


def test_redirect_loop_fails() -> None:
    site = Site({JOB_URL: redirect(JOB_URL)})

    result = fetcher(site).fetch(JOB_URL)

    assert (result.status, result.detail) == ("failed", "too many redirects")
    assert len(site.requested) == CONFIG.max_redirects + 1


def test_oversized_response_is_dropped() -> None:
    config = CONFIG.model_copy(update={"max_bytes": 1000})
    site = Site({JOB_URL: html(page("job_page.html"))})

    result = fetcher(site, config=config).fetch(JOB_URL)

    assert (result.status, result.text, result.detail) == ("failed", None, "response too large")


@pytest.mark.parametrize(
    ("response", "status"),
    [
        (httpx.Response(403), "blocked"),
        (httpx.Response(401), "blocked"),
        (httpx.Response(429), "blocked"),
        (httpx.Response(404), "failed"),
        (httpx.Response(500), "failed"),
        (
            httpx.Response(200, content=b"%PDF-1.7", headers={"content-type": "application/pdf"}),
            "failed",
        ),
    ],
)
def test_refusals_and_errors_from_the_site(response: httpx.Response, status: str) -> None:
    assert fetcher(Site({JOB_URL: response})).fetch(JOB_URL).status == status


def test_network_error_fails_without_raising() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("slow", request=request)

    result = PageFetcher(
        CONFIG, transport=httpx.MockTransport(handler), resolve=lambda h: [PUBLIC]
    ).fetch(JOB_URL)

    assert (result.status, result.detail) == ("failed", "ConnectTimeout")


def test_captcha_page_is_blocked_without_a_browser_attempt() -> None:
    result = fetcher(Site({JOB_URL: html(page("captcha.html"))})).fetch(JOB_URL)
    assert result.status == "blocked"  # no_browser would have raised


def test_empty_page_is_rendered_in_the_browser_once() -> None:
    rendered: list[str] = []

    def browser(url: str, may_request: Callable[[str], bool]) -> str | None:
        rendered.append(url)
        # The page's own scripts are held to the same rules as the first request.
        assert may_request("https://neurolab.example/static/app.js")
        assert not may_request("http://10.0.0.5/internal")
        assert not may_request("https://hh.ru/vacancy/1")
        return page("job_page.html").decode()

    result = fetcher(Site({JOB_URL: html(page("spa_shell.html"))}), browser).fetch(JOB_URL)

    assert (result.status, result.via) == ("ok", "browser")
    assert rendered == [JOB_URL]


@pytest.mark.parametrize(
    ("rendered", "status"),
    [
        ("spa_shell.html", "empty"),  # still nothing after scripts ran
        ("captcha.html", "blocked"),  # the browser hit a challenge: no bypass
        (None, "empty"),  # Chromium not installed or the page did not load
    ],
)
def test_browser_that_finds_no_text(rendered: str | None, status: str) -> None:
    def browser(url: str, may_request: Callable[[str], bool]) -> str | None:
        return page(rendered).decode() if rendered else None

    result = fetcher(Site({JOB_URL: html(page("spa_shell.html"))}), browser).fetch(JOB_URL)

    assert (result.status, result.text) == (status, None)


def test_empty_page_with_the_browser_disabled() -> None:
    config = CONFIG.model_copy(update={"browser_enabled": False})
    result = fetcher(Site({JOB_URL: html(page("spa_shell.html"))}), config=config).fetch(JOB_URL)
    assert result.status == "empty"
