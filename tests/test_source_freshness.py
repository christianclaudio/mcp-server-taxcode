"""Offline tests for the official-source freshness check.

HTTP is the fake socket layer. Nothing here opens a real connection.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import sys
from datetime import date
from pathlib import Path
from typing import Any

import httpcore
import httpx
import pytest

from tests.fake_network import FakeNetwork, answer

scripts_dir = Path(__file__).parent.parent / "scripts"
sys.path.insert(0, str(scripts_dir))

import check_source_freshness as freshness  # noqa: E402

PUBLIC_IP = "93.184.215.14"
# Each test host resolves to its own address, so one host can be made unreachable.
HOST_IPS = {
    "files.vendor.test": PUBLIC_IP,
    "pages.vendor.test": "93.184.215.15",
    "news.vendor.test": "93.184.215.16",
    "hacienda.vendor.test": "93.184.215.17",
    # A same-site name that resolves to a private address: the SSRF guard must refuse it.
    "www.inside.vendor.test": "10.0.0.7",
    # The same-site .gov name of files.vendor.test, on its own address.
    "files.vendor.gov": "93.184.215.18",
}
FILES_IP = HOST_IPS["files.vendor.test"]
NEWS_IP = HOST_IPS["news.vendor.test"]
GOV_IP = HOST_IPS["files.vendor.gov"]
PDF_URL = "https://files.vendor.test/sample.pdf"
HTML_URL = "https://pages.vendor.test/guide"
OPEN_URL = "https://files.vendor.test/unpinned.pdf"
NEWS_URL = "https://news.vendor.test/newsroom/news-releases-for-current-month"
LIST_URL = "https://hacienda.vendor.test/publicaciones-oficiales"
SECOND_URL = "https://files.vendor.test/second.pdf"
PDF_BODY = b"%PDF-1.4\nfreshness-match\n"
OTHER_PDF = b"%PDF-1.4\nfreshness-other\n"


def _resolve(host: str, *args: Any, **kwargs: Any) -> Any:
    return answer(HOST_IPS.get(host, PUBLIC_IP))


class RoutedNetwork(FakeNetwork):
    """One canned response per path, optionally a sequence so a retry can be seen."""

    def __init__(self, routes: dict[str, list[tuple[int, bytes]]]) -> None:
        super().__init__()
        self.routes = routes
        self.hits: dict[str, int] = {}
        # A ``Location`` header to send with a path's answers, for redirects.
        self.locations: dict[str, str] = {}

    def _on_write(self, written: bytearray, buffer: bytes, pending: bytearray) -> None:
        line = buffer.split(b"\r\n", 1)[0]
        if line.endswith(b" HTTP/1.1"):
            path = line.split(b" ", 2)[1].decode()
            sequence = self.routes.get(path, [(404, b"missing")])
            index = min(self.hits.get(path, 0), len(sequence) - 1)
            self.hits[path] = self.hits.get(path, 0) + 1
            status, body = sequence[index]
            reason = b"OK" if status == 200 else b"Error"
            location = self.locations.get(path)
            extra = b"Location: %s\r\n" % location.encode() if location else b""
            self.response = (
                b"HTTP/1.1 %d %s\r\n%sContent-Length: %d\r\nConnection: close\r\n\r\n"
                % (status, reason, extra, len(body))
            ) + body
        super()._on_write(written, buffer, pending)


def _sha(body: bytes) -> str:
    return hashlib.sha256(body).hexdigest()


def _watch(**overrides: Any) -> dict[str, Any]:
    document: dict[str, Any] = {
        "irs_newsroom_url": NEWS_URL,
        "hacienda_listing_url": LIST_URL,
        "hacienda_since": "26-01",
        "hacienda_seen": [],
    }
    document.update(overrides)
    return document


def _newsroom(year: int | None = 2027) -> bytes:
    link = ""
    if year is not None:
        link = (
            f'<a href="/newsroom/irs-releases-tax-inflation-adjustments-for-tax-year-{year}">'
            "adjustments</a>"
        )
    return (f'<html><a href="/newsroom/some-other-release">other</a>{link}</html>').encode()


def _listing(slug: str | None) -> bytes:
    if slug is None:
        return b"<html><p>no publications</p></html>"
    return f'<html><a href="/publicaciones/{slug}">row</a></html>'.encode()


def _not_found() -> bytes:
    return b'<html><link rel="canonical" href="/pagina-no-encontrada"></html>'


KNOWN_SLUG = "boletin-informativo-de-rentas-internas-num-26-01-bi-ri-26-01"


def _tree(
    tmp_path: Path,
    *,
    sha: str | None = None,
    extra_entries: list[dict[str, Any]] | None = None,
    publications: list[dict[str, Any]] | None = None,
    watch: dict[str, Any] | None = None,
    watch_text: str | None = None,
    newest: int = 2027,
) -> tuple[Path, Path]:
    data = tmp_path / "data"
    (data / "manifest").mkdir(parents=True, exist_ok=True)
    (data / "federal").mkdir(exist_ok=True)
    (data / "publications").mkdir(exist_ok=True)
    digest = sha if sha is not None else _sha(PDF_BODY)
    entries: list[dict[str, Any]] = [
        {
            "kind": "publication",
            "id": "us-sample",
            "url": PDF_URL,
            "content_sha256": digest,
            "retrieved": "2026-11-18",
        }
    ]
    if extra_entries:
        entries.extend(extra_entries)
    (data / "manifest" / "us.json").write_text(
        json.dumps({"schema": 1, "jurisdiction": "US", "entries": entries}),
        encoding="utf-8",
    )
    (data / "federal" / "standard_deduction.json").write_text(
        json.dumps({"years": [{"tax_year": newest}]}),
        encoding="utf-8",
    )
    rows = publications if publications is not None else [{"doc_number": "BI RI 26-01"}]
    (data / "publications" / "pr.json").write_text(
        json.dumps({"publications": rows}),
        encoding="utf-8",
    )
    watch_path = tmp_path / "source_watch.json"
    if watch_text is not None:
        watch_path.write_text(watch_text, encoding="utf-8")
    else:
        payload = json.dumps(watch if watch is not None else _watch())
        watch_path.write_text(payload, encoding="utf-8")
    return data, watch_path


def _routes(
    pdf: list[tuple[int, bytes]] | None = None,
    news: bytes | None = None,
    page0: bytes | None = None,
    page1: bytes | None = None,
    html: list[tuple[int, bytes]] | None = None,
) -> dict[str, list[tuple[int, bytes]]]:
    news_body = news if news is not None else _newsroom()
    first = page0 if page0 is not None else _listing(KNOWN_SLUG)
    second = page1 if page1 is not None else _listing(KNOWN_SLUG)
    routes = {
        "/sample.pdf": pdf or [(200, PDF_BODY)],
        "/newsroom/news-releases-for-current-month": [(200, news_body)],
        "/publicaciones-oficiales?page=0": [(200, first)],
        "/publicaciones-oficiales?page=1": [(200, second)],
    }
    if html is not None:
        routes["/guide"] = html
    return routes


# A fixed date so results never depend on the real calendar (the backstop reads it).
DEFAULT_TODAY = date(2026, 11, 18)


def _run(
    tmp_path: Path,
    routes: dict[str, list[tuple[int, bytes]]],
    *,
    sha: str | None = None,
    extra_entries: list[dict[str, Any]] | None = None,
    publications: list[dict[str, Any]] | None = None,
    watch: dict[str, Any] | None = None,
    watch_text: str | None = None,
    today: date = DEFAULT_TODAY,
    fail: set[str] | None = None,
    net: RoutedNetwork | None = None,
    state_args: list[str] | None = None,
) -> tuple[int, str, RoutedNetwork]:
    data, watch_path = _tree(
        tmp_path,
        sha=sha,
        extra_entries=extra_entries,
        publications=publications,
        watch=watch,
        watch_text=watch_text,
    )
    if net is None:
        net = RoutedNetwork(routes)
    if fail:
        net.fail = set(fail)
    freshness._today = lambda: today  # type: ignore[method-assign]
    argv = ["--data-dir", str(data), "--watch", str(watch_path), *(state_args or [])]
    try:
        with net.patches(), pytest.MonkeyPatch.context() as monkey:
            monkey.setattr("socket.getaddrinfo", _resolve)
            code = freshness.main(argv)
    finally:
        freshness._today = date.today  # type: ignore[method-assign]
    return code, "", net


@pytest.fixture(autouse=True)
def waits(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """Retries record their backoff here instead of sleeping."""
    recorded: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        recorded.append(seconds)

    monkeypatch.setattr(freshness, "_sleep", fake_sleep)
    return recorded


def _output(capsys: pytest.CaptureFixture[str]) -> str:
    captured = capsys.readouterr()
    return captured.out + captured.err


def test_matching_hash_is_fresh(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    code, _, net = _run(tmp_path, _routes())
    text = _output(capsys)
    assert code == 0
    assert text.splitlines()[-1] == (
        "checked 1, changed 0, gone 0, unpinned 0, newer 0, unreachable 0"
    )
    assert "❌" not in text
    assert net.hits["/sample.pdf"] == 1


def test_changed_pdf_byte_is_stale(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    code, _, _net = _run(tmp_path, _routes(pdf=[(200, OTHER_PDF)]))
    text = _output(capsys)
    assert code == 1
    assert "❌ Source changed: us-sample https://files.vendor.test/sample.pdf" in text
    recorded = _sha(PDF_BODY)[:16]
    now = _sha(OTHER_PDF)[:16]
    assert f"recorded {recorded}, now {now}, retrieved 2026-11-18" in text


def test_pdf_404_is_gone(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    code, _, _net = _run(tmp_path, _routes(pdf=[(404, b"missing")]))
    text = _output(capsys)
    assert code == 1
    assert "❌ Source gone: us-sample https://files.vendor.test/sample.pdf (404)" in text
    assert "⚠️ unreachable" not in text
    assert text.splitlines()[-1].endswith("unreachable 0")


def test_pdf_410_is_gone(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    code, _, _net = _run(tmp_path, _routes(pdf=[(410, b"gone")]))
    text = _output(capsys)
    assert code == 1
    assert "❌ Source gone: us-sample https://files.vendor.test/sample.pdf (410)" in text
    assert "⚠️ unreachable" not in text
    assert text.splitlines()[-1].endswith("unreachable 0")


def test_not_found_canonical_is_gone(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    extra = [
        {
            "kind": "publication",
            "id": "us-page",
            "url": HTML_URL,
            "content_sha256": _sha(b"old-page"),
            "retrieved": "2026-11-18",
        }
    ]
    code, _, _net = _run(
        tmp_path,
        _routes(html=[(200, _not_found())]),
        extra_entries=extra,
    )
    text = _output(capsys)
    assert code == 1
    assert (
        "❌ Source gone: us-page https://pages.vendor.test/guide (canonical /pagina-no-encontrada)"
        in text
    )


def test_html_hash_change_is_a_warning(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    extra = [
        {
            "kind": "publication",
            "id": "us-page",
            "url": HTML_URL,
            "content_sha256": _sha(b"old-page"),
            "retrieved": "2026-11-18",
        }
    ]
    code, _, _net = _run(
        tmp_path,
        _routes(html=[(200, b"<html><p>new chrome</p></html>")]),
        extra_entries=extra,
    )
    text = _output(capsys)
    assert code == 0
    assert "⚠️" in text
    assert "❌" not in text


def test_unpinned_record_is_never_fetched(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    extra = [
        {
            "kind": "publication",
            "id": "us-open",
            "url": OPEN_URL,
            "content_sha256": "not_recorded",
            "retrieved": "not_recorded",
        }
    ]
    code, _, net = _run(tmp_path, _routes(), extra_entries=extra)
    text = _output(capsys)
    assert code == 0
    assert "⚠️ unpinned: us-open https://files.vendor.test/unpinned.pdf" in text
    assert text.splitlines()[-1] == (
        "checked 1, changed 0, gone 0, unpinned 1, newer 0, unreachable 0"
    )
    assert "/unpinned.pdf" not in net.hits


def test_newer_irs_year_is_stale(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    code, _, _net = _run(tmp_path, _routes(news=_newsroom(2028)))
    text = _output(capsys)
    assert code == 1
    assert "❌ Newer publication: IRS inflation adjustments for tax year 2028 (" in text


def test_calendar_backstop_december_and_november(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, _, _net = _run(tmp_path, _routes(), today=date(2027, 12, 2))
    text = _output(capsys)
    assert code == 1
    assert (
        "❌ Expected publication missing: IRS inflation revenue procedure for tax year 2028" in text
    )
    code, _, _net = _run(tmp_path, _routes(), today=date(2027, 11, 30))
    text = _output(capsys)
    assert code == 0
    assert "Expected publication missing" not in text
    code, _, _net = _run(tmp_path, _routes(), today=date(2028, 1, 1))
    text = _output(capsys)
    assert code == 1
    assert (
        "❌ Expected publication missing: IRS inflation revenue procedure for tax year 2028" in text
    )


def test_unknown_hacienda_bulletin_is_newer(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    slug = "boletin-informativo-de-rentas-internas-num-26-07-bi-ri-26-07"
    code, _, _net = _run(tmp_path, _routes(page0=_listing(slug), page1=_listing(KNOWN_SLUG)))
    text = _output(capsys)
    assert code == 1
    assert (
        f"❌ Newer publication: Hacienda BI RI 26-07 (https://hacienda.pr.gov/publicaciones/{slug})"
    ) in text


@pytest.mark.parametrize(
    ("blocked_path", "ok_path"),
    [
        ("/publicaciones-oficiales?page=0", "/publicaciones-oficiales?page=1"),
        ("/publicaciones-oficiales?page=1", "/publicaciones-oficiales?page=0"),
    ],
)
def test_a_blocked_hacienda_page_does_not_hide_a_new_publication(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], blocked_path: str, ok_path: str
) -> None:
    slug = "boletin-informativo-de-rentas-internas-num-26-07-bi-ri-26-07"
    routes = _routes()
    routes[blocked_path] = [(403, b"blocked")]
    routes[ok_path] = [(200, _listing(slug))]
    code, _, _net = _run(tmp_path, routes)
    text = _output(capsys)
    assert code == 1
    assert (
        f"❌ Newer publication: Hacienda BI RI 26-07 (https://hacienda.pr.gov/publicaciones/{slug})"
    ) in text
    blocked_url = f"{LIST_URL}?{blocked_path.split('?', 1)[1]}"
    assert f"⚠️ unreachable: hacienda_listing_url {blocked_url} (hacienda.vendor.test)" in text
    assert "::error::" not in text


def test_known_hacienda_doc_number_is_fresh(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, _, _net = _run(tmp_path, _routes())
    assert code == 0
    assert "Newer publication" not in _output(capsys)


def test_hacienda_seen_exclusion_is_fresh(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    slug = "boletin-informativo-de-rentas-internas-num-26-07-bi-ri-26-07"
    watch = _watch(hacienda_seen=["BI RI 26-07  # excluded: outside the catalog on purpose"])
    code, _, _net = _run(
        tmp_path,
        _routes(page0=_listing(slug), page1=_listing(KNOWN_SLUG)),
        watch=watch,
    )
    assert code == 0
    assert "Newer publication" not in _output(capsys)


def test_compound_doc_number_matches_on_its_first_part(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    slug = "determinacion-administrativa-num-26-01-da-26-01"
    code, _, _net = _run(
        tmp_path,
        _routes(page0=_listing(slug), page1=_listing(KNOWN_SLUG)),
        publications=[{"doc_number": "DA 26-01 / OA DDEC 2026-01"}, {"doc_number": "BI RI 26-01"}],
    )
    assert code == 0
    assert "Newer publication" not in _output(capsys)


def test_number_below_since_is_fresh(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    slug = "boletin-informativo-de-rentas-internas-num-25-08-bi-ri-25-08"
    code, _, _net = _run(tmp_path, _routes(page0=_listing(slug), page1=_listing(KNOWN_SLUG)))
    assert code == 0
    assert "Newer publication" not in _output(capsys)


def test_listing_not_found_page_fails_the_monitor(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, _, _net = _run(tmp_path, _routes(page0=_not_found()))
    text = _output(capsys)
    assert code == 2
    assert "::error::freshness monitor failed:" in text
    assert "❌ Source changed" not in text


def test_zero_slugs_fail_the_monitor(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    code, _, _net = _run(tmp_path, _routes(page0=_listing(None), page1=_listing(None)))
    text = _output(capsys)
    assert code == 2
    assert "zero matching slugs" in text


def test_every_connection_error_is_unreachable(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, _, _net = _run(tmp_path, _routes(), fail=set(HOST_IPS.values()))
    text = _output(capsys)
    assert code == 0
    assert "::error::" not in text
    assert "❌" not in text
    assert f"⚠️ unreachable: irs_newsroom_url {NEWS_URL} (news.vendor.test)" in text
    assert "⚠️ unreachable: us-sample https://files.vendor.test/sample.pdf" in text
    assert text.splitlines()[-1].endswith("unreachable 4")


def test_malformed_watch_file_fails_before_the_network(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    data, watch_path = _tree(tmp_path, watch_text="{")
    net = RoutedNetwork(_routes())
    with net.patches(), pytest.MonkeyPatch.context() as monkey:
        monkey.setattr("socket.getaddrinfo", _resolve)
        code = freshness.main(["--data-dir", str(data), "--watch", str(watch_path)])
    text = _output(capsys)
    assert code == 2
    assert "malformed source_watch.json" in text
    assert net.attempts == []


def test_a_5xx_is_retried(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], waits: list[float]
) -> None:
    code, _, net = _run(tmp_path, _routes(pdf=[(503, b"busy"), (200, PDF_BODY)]))
    assert code == 0
    assert net.hits["/sample.pdf"] == 2
    assert waits == [2.0]
    assert "❌" not in _output(capsys)


def test_a_5xx_on_every_attempt_is_unreachable(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, _, net = _run(tmp_path, _routes(pdf=[(503, b"busy")]))
    text = _output(capsys)
    assert code == 0
    assert net.hits["/sample.pdf"] == 3
    assert (
        "⚠️ unreachable: us-sample https://files.vendor.test/sample.pdf (files.vendor.test)" in text
    )
    assert text.splitlines()[-1] == (
        "checked 0, changed 0, gone 0, unpinned 0, newer 0, unreachable 1"
    )
    assert "::error::" not in text


@pytest.mark.parametrize("status", [403, 429])
def test_http_403_or_429_is_unreachable(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], status: int, waits: list[float]
) -> None:
    code, _, net = _run(tmp_path, _routes(pdf=[(status, b"blocked")]))
    text = _output(capsys)
    assert code == 0
    assert net.hits["/sample.pdf"] == 1
    assert waits == []
    assert (
        "⚠️ unreachable: us-sample https://files.vendor.test/sample.pdf (files.vendor.test)" in text
    )
    assert text.splitlines()[-1] == (
        "checked 0, changed 0, gone 0, unpinned 0, newer 0, unreachable 1"
    )
    assert "::error::" not in text
    assert "❌" not in text


@pytest.mark.parametrize("status", [201, 202])
def test_http_201_or_202_is_unreachable(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], status: int, waits: list[float]
) -> None:
    code, _, net = _run(tmp_path, _routes(pdf=[(status, b"challenge")]))
    text = _output(capsys)
    assert code == 0
    assert net.hits["/sample.pdf"] == 1
    assert waits == []
    assert (
        "⚠️ unreachable: us-sample https://files.vendor.test/sample.pdf (files.vendor.test)" in text
    )
    assert text.splitlines()[-1] == (
        "checked 0, changed 0, gone 0, unpinned 0, newer 0, unreachable 1"
    )
    assert "::error::" not in text
    assert "❌" not in text


@pytest.mark.parametrize("status", [301, 401, 451, 600])
def test_unexpected_http_status_fails_the_monitor(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], status: int, waits: list[float]
) -> None:
    code, _, net = _run(tmp_path, _routes(pdf=[(status, b"nope")]))
    text = _output(capsys)
    assert code == 2
    assert f"::error::freshness monitor failed: unexpected HTTP {status} for {PDF_URL}" in text
    assert net.hits["/sample.pdf"] == 1
    assert waits == []
    assert "⚠️ unreachable" not in text


def test_a_blocked_url_does_not_skip_other_urls_on_the_same_host(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    extra = [
        {
            "kind": "publication",
            "id": "us-second",
            "url": SECOND_URL,
            "content_sha256": _sha(PDF_BODY),
            "retrieved": "2026-11-18",
        }
    ]
    routes = _routes(pdf=[(403, b"blocked")])
    routes["/second.pdf"] = [(200, PDF_BODY)]
    code, _, net = _run(tmp_path, routes, extra_entries=extra)
    text = _output(capsys)
    assert code == 0
    assert net.hits["/sample.pdf"] == 1
    assert net.hits["/second.pdf"] == 1
    assert "⚠️ unreachable: us-sample" in text
    assert "⚠️ unreachable: us-second" not in text
    assert text.splitlines()[-1] == (
        "checked 1, changed 0, gone 0, unpinned 0, newer 0, unreachable 1"
    )
    assert "::error::" not in text


@pytest.mark.parametrize("status", [201, 202])
def test_a_201_or_202_url_does_not_skip_other_urls_on_the_same_host(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], status: int
) -> None:
    extra = [
        {
            "kind": "publication",
            "id": "us-second",
            "url": SECOND_URL,
            "content_sha256": _sha(PDF_BODY),
            "retrieved": "2026-11-18",
        }
    ]
    routes = _routes(pdf=[(status, b"challenge")])
    routes["/second.pdf"] = [(200, PDF_BODY)]
    code, _, net = _run(tmp_path, routes, extra_entries=extra)
    text = _output(capsys)
    assert code == 0
    assert net.hits["/sample.pdf"] == 1
    assert net.hits["/second.pdf"] == 1
    assert "⚠️ unreachable: us-sample" in text
    assert "⚠️ unreachable: us-second" not in text
    assert text.splitlines()[-1] == (
        "checked 1, changed 0, gone 0, unpinned 0, newer 0, unreachable 1"
    )
    assert "::error::" not in text


@pytest.mark.parametrize("status", [201, 202])
def test_a_201_or_202_does_not_hide_a_changed_source(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], status: int
) -> None:
    extra = [
        {
            "kind": "publication",
            "id": "us-second",
            "url": SECOND_URL,
            "content_sha256": _sha(PDF_BODY),
            "retrieved": "2026-11-18",
        }
    ]
    routes = _routes(pdf=[(status, b"challenge")])
    routes["/second.pdf"] = [(200, OTHER_PDF)]
    code, _, net = _run(tmp_path, routes, extra_entries=extra)
    text = _output(capsys)
    assert code == 1
    assert net.hits["/sample.pdf"] == 1
    assert net.hits["/second.pdf"] == 1
    assert "⚠️ unreachable: us-sample" in text
    assert f"❌ Source changed: us-second {SECOND_URL}" in text
    assert "::error::" not in text
    assert text.splitlines()[-1] == (
        "checked 1, changed 1, gone 0, unpinned 0, newer 0, unreachable 1"
    )


class FlakyNetwork(RoutedNetwork):
    """The first connect to each listed address fails; later ones succeed."""

    def __init__(self, routes: dict[str, list[tuple[int, bytes]]], flaky: set[str]) -> None:
        super().__init__(routes)
        self.flaky = set(flaky)

    def _connect(self, host: str, port: int) -> bytearray:
        if host in self.flaky:
            self.flaky.discard(host)
            self.attempts.append((host, port))
            raise httpcore.ConnectError(f"connect to {host} failed")
        return super()._connect(host, port)


def _state(tmp_path: Path, previous: list[str] | None) -> tuple[list[str], Path]:
    out = tmp_path / "state" / "freshness-state.json"
    args = ["--state-out", str(out)]
    if previous is not None:
        before = tmp_path / "previous.json"
        before.write_text(json.dumps(previous), encoding="utf-8")
        args += ["--previous-state", str(before)]
    return args, out


def _hosts(path: Path) -> list[str]:
    hosts: list[str] = json.loads(path.read_text(encoding="utf-8"))
    return hosts


def test_one_unreachable_host_warns_and_is_saved(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], waits: list[float]
) -> None:
    args, out = _state(tmp_path, None)
    code, _, net = _run(tmp_path, _routes(), fail={FILES_IP}, state_args=args)
    text = _output(capsys)
    assert code == 0
    assert (
        "⚠️ unreachable: us-sample https://files.vendor.test/sample.pdf (files.vendor.test)" in text
    )
    assert text.splitlines()[-1] == (
        "checked 0, changed 0, gone 0, unpinned 0, newer 0, unreachable 1"
    )
    assert "::error::" not in text
    assert _hosts(out) == ["files.vendor.test"]
    assert [host for host, _ in net.attempts].count(FILES_IP) == 3
    assert waits == [2.0, 5.0]


def test_the_same_host_unreachable_twice_in_a_row_still_warns(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    args, out = _state(tmp_path, ["files.vendor.test"])
    code, _, _net = _run(tmp_path, _routes(), fail={FILES_IP}, state_args=args)
    text = _output(capsys)
    assert code == 0
    assert "::error::" not in text
    assert (
        "⚠️ unreachable: us-sample https://files.vendor.test/sample.pdf (files.vendor.test)" in text
    )
    assert _hosts(out) == ["files.vendor.test"]


def test_a_recovered_host_is_cleared(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    args, out = _state(tmp_path, ["files.vendor.test"])
    code, _, _net = _run(tmp_path, _routes(), state_args=args)
    text = _output(capsys)
    assert code == 0
    assert "unreachable 0" in text.splitlines()[-1]
    assert _hosts(out) == []


def test_different_hosts_in_a_row_do_not_chain(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    args, out = _state(tmp_path, ["pages.vendor.test"])
    code, _, _net = _run(tmp_path, _routes(), fail={FILES_IP}, state_args=args)
    text = _output(capsys)
    assert code == 0
    assert "::error::" not in text
    assert _hosts(out) == ["files.vendor.test"]


def test_a_change_with_an_unreachable_host_is_stale(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, _, _net = _run(tmp_path, _routes(news=_newsroom(2028)), fail={FILES_IP})
    text = _output(capsys)
    assert code == 1
    assert "❌ Newer publication: IRS inflation adjustments for tax year 2028 (" in text
    assert "⚠️ unreachable: us-sample" in text


def test_success_on_the_second_attempt_is_fresh(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], waits: list[float]
) -> None:
    net = FlakyNetwork(_routes(), {FILES_IP})
    args, out = _state(tmp_path, None)
    code, _, _net = _run(tmp_path, _routes(), net=net, state_args=args)
    text = _output(capsys)
    assert code == 0
    assert "unreachable:" not in text
    assert net.hits["/sample.pdf"] == 1
    assert waits == [2.0]
    assert _hosts(out) == []


def test_a_dead_host_is_not_asked_for_its_other_urls(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    extra = [
        {
            "kind": "publication",
            "id": "us-second",
            "url": SECOND_URL,
            "content_sha256": _sha(PDF_BODY),
            "retrieved": "2026-11-18",
        }
    ]
    code, _, net = _run(tmp_path, _routes(), extra_entries=extra, fail={FILES_IP})
    text = _output(capsys)
    assert code == 0
    assert [host for host, _ in net.attempts].count(FILES_IP) == 3
    assert "⚠️ unreachable: us-second https://files.vendor.test/second.pdf" in text
    assert text.splitlines()[-1].endswith("unreachable 2")


def test_an_unreachable_watcher_page_warns(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    args, out = _state(tmp_path, None)
    code, _, _net = _run(tmp_path, _routes(), fail={NEWS_IP}, state_args=args)
    text = _output(capsys)
    assert code == 0
    assert f"⚠️ unreachable: irs_newsroom_url {NEWS_URL} (news.vendor.test)" in text
    assert text.splitlines()[-1] == (
        "checked 1, changed 0, gone 0, unpinned 0, newer 0, unreachable 1"
    )
    assert _hosts(out) == ["news.vendor.test"]


def test_a_malformed_previous_state_fails_the_monitor(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    args, out = _state(tmp_path, None)
    (tmp_path / "previous.json").write_text("{", encoding="utf-8")
    args += ["--previous-state", str(tmp_path / "previous.json")]
    code, _, net = _run(tmp_path, _routes(), state_args=args)
    text = _output(capsys)
    assert code == 2
    assert "malformed previous state" in text
    assert net.attempts == []
    assert _hosts(out) == []


def test_a_missing_previous_state_is_empty(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    args, out = _state(tmp_path, None)
    args += ["--previous-state", str(tmp_path / "absent.json")]
    code, _, _net = _run(tmp_path, _routes(), fail={FILES_IP}, state_args=args)
    assert code == 0
    assert _hosts(out) == ["files.vendor.test"]
    _output(capsys)


def test_a_repeated_unreachable_host_keeps_a_change_visible(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    args, out = _state(tmp_path, ["files.vendor.test"])
    routes = _routes(news=_newsroom(2028))
    code, _, _net = _run(tmp_path, routes, fail={FILES_IP}, state_args=args)
    text = _output(capsys)
    assert code == 1
    assert "::error::" not in text
    assert "unreachable in consecutive runs" not in text
    assert "⚠️ unreachable: us-sample" in text
    assert "❌ Newer publication: IRS inflation adjustments for tax year 2028 (" in text
    assert text.splitlines()[-1] == (
        "checked 0, changed 0, gone 0, unpinned 0, newer 1, unreachable 1"
    )
    assert _hosts(out) == ["files.vendor.test"]


def test_a_previous_state_that_is_not_utf8_fails_the_monitor(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    args, out = _state(tmp_path, None)
    (tmp_path / "previous.json").write_bytes(b"\xff\xfe")
    args += ["--previous-state", str(tmp_path / "previous.json")]
    code, _, net = _run(tmp_path, _routes(), state_args=args)
    text = _output(capsys)
    assert code == 2
    assert "malformed previous state" in text
    assert net.attempts == []
    assert _hosts(out) == []


def test_a_previous_state_path_that_is_a_directory_fails_the_monitor(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    args, out = _state(tmp_path, None)
    (tmp_path / "previous-dir").mkdir()
    args += ["--previous-state", str(tmp_path / "previous-dir")]
    code, _, net = _run(tmp_path, _routes(), state_args=args)
    text = _output(capsys)
    assert code == 2
    assert "malformed previous state: not a regular file" in text
    assert net.attempts == []
    assert _hosts(out) == []


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs named pipes")
def test_a_previous_state_that_is_a_named_pipe_fails_without_blocking(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    args, out = _state(tmp_path, None)
    pipe = tmp_path / "previous.fifo"
    os.mkfifo(pipe)
    args += ["--previous-state", str(pipe)]
    code, _, net = _run(tmp_path, _routes(), state_args=args)
    text = _output(capsys)
    assert code == 2
    assert "malformed previous state: not a regular file" in text
    assert net.attempts == []
    assert _hosts(out) == []


def test_a_previous_state_path_that_cannot_be_checked_fails_the_monitor(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    args, out = _state(tmp_path, None)
    blocker = tmp_path / "blocker"
    blocker.write_text("not a directory", encoding="utf-8")
    args += ["--previous-state", str(blocker / "previous.json")]
    code, _, net = _run(tmp_path, _routes(), state_args=args)
    text = _output(capsys)
    assert code == 2
    assert "malformed previous state:" in text
    assert net.attempts == []
    assert _hosts(out) == []


def test_a_cancelled_fetch_keeps_the_hosts_it_was_probing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def cancelled(urls: list[str], dead: set[str], probed: set[str]) -> dict[str, Any]:
        raise asyncio.CancelledError

    monkeypatch.setattr(freshness, "_fetch_all", cancelled)
    args, out = _state(tmp_path, ["news.vendor.test"])
    with pytest.raises(asyncio.CancelledError):
        _run(tmp_path, _routes(), state_args=args)
    _output(capsys)
    # No request came back, so the newsroom host was never really probed.
    assert _hosts(out) == ["news.vendor.test"]


def test_a_cancelled_fetch_clears_hosts_that_already_answered(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    real_get_once = freshness._get_once
    answered: list[str] = []

    async def get_once(client: Any, url: str, probed: set[str]) -> Any:
        if "news.vendor.test" in url:
            # Cancelled only after the Hacienda host has answered.
            while not answered:
                await asyncio.sleep(0)
            raise asyncio.CancelledError
        result = await real_get_once(client, url, probed)
        answered.append(url)
        return result

    monkeypatch.setattr(freshness, "_get_once", get_once)
    args, out = _state(tmp_path, ["hacienda.vendor.test", "news.vendor.test"])
    with pytest.raises(asyncio.CancelledError):
        _run(tmp_path, _routes(), state_args=args)
    _output(capsys)
    # Hacienda answered before the cancel, so it is cleared; the newsroom never did.
    assert _hosts(out) == ["news.vendor.test"]


def test_a_host_that_answered_a_5xx_is_probed_even_if_the_retry_wait_is_cancelled(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def cancelled_sleep(seconds: float) -> None:
        raise asyncio.CancelledError

    monkeypatch.setattr(freshness, "_sleep", cancelled_sleep)
    routes = _routes()
    routes["/newsroom/news-releases-for-current-month"] = [(503, b"busy")]
    args, out = _state(tmp_path, ["news.vendor.test"])
    with pytest.raises(asyncio.CancelledError):
        _run(tmp_path, routes, state_args=args)
    _output(capsys)
    # The newsroom answered with a 503 before the retry wait was cancelled, so it is cleared.
    assert _hosts(out) == []


def test_a_host_with_no_response_is_kept_if_the_retry_wait_is_cancelled(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def cancelled_sleep(seconds: float) -> None:
        raise asyncio.CancelledError

    monkeypatch.setattr(freshness, "_sleep", cancelled_sleep)
    args, out = _state(tmp_path, ["news.vendor.test"])
    with pytest.raises(asyncio.CancelledError):
        _run(tmp_path, _routes(), fail={NEWS_IP}, state_args=args)
    _output(capsys)
    # The newsroom connection failed and the retry wait was cancelled, so it is kept.
    assert _hosts(out) == ["news.vendor.test"]


def test_an_early_failure_keeps_hosts_it_never_probed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    args, out = _state(tmp_path, ["files.vendor.test", "news.vendor.test"])
    routes = _routes()
    routes["/newsroom/news-releases-for-current-month"] = [(400, b"bad")]
    code, _, net = _run(tmp_path, routes, state_args=args)
    text = _output(capsys)
    assert code == 2
    assert "watcher page fetch failed" in text
    assert FILES_IP not in [host for host, _ in net.attempts]
    # The newsroom host answered, so it is cleared; the pinned host was never probed.
    assert _hosts(out) == ["files.vendor.test"]


def test_a_blocked_watcher_page_warns_and_still_checks_sources(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    args, out = _state(tmp_path, ["files.vendor.test", "news.vendor.test"])
    routes = _routes()
    routes["/newsroom/news-releases-for-current-month"] = [(403, b"blocked")]
    code, _, net = _run(tmp_path, routes, state_args=args)
    text = _output(capsys)
    assert code == 0
    assert f"⚠️ unreachable: irs_newsroom_url {NEWS_URL} (news.vendor.test)" in text
    assert "::error::" not in text
    assert FILES_IP in [host for host, _ in net.attempts]
    # The newsroom answered with 403, so it is not a connection outage; files recovered.
    assert _hosts(out) == []


def test_a_malformed_watch_file_keeps_the_previous_hosts(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    args, out = _state(tmp_path, ["files.vendor.test"])
    code, _, net = _run(tmp_path, _routes(), watch_text="{", state_args=args)
    _output(capsys)
    assert code == 2
    assert net.attempts == []
    assert _hosts(out) == ["files.vendor.test"]


def test_a_state_file_that_cannot_be_written_fails_the_monitor(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    blocker = tmp_path / "blocker"
    blocker.write_text("not a directory", encoding="utf-8")
    args = ["--state-out", str(blocker / "freshness-state.json")]
    code, _, _net = _run(tmp_path, _routes(), state_args=args)
    text = _output(capsys)
    assert code == 2
    assert "checked 1, changed 0, gone 0, unpinned 0, newer 0, unreachable 0" in text
    assert text.splitlines()[-1].startswith(
        "::error::freshness monitor failed: could not write state:"
    )


# Redirects. Same site means the same host after dropping one leading "www." label, or
# the same labels under another top-level domain; anything else fails the monitor.

REVISOR_ORG = "https://www.revisor.vendor.org/statutes/ch79.pdf"
REVISOR_GOV = "https://revisor.vendor.gov/statutes/chapters/ch79.pdf"


def _revisor_entry() -> list[dict[str, Any]]:
    return [
        {
            "kind": "publication",
            "id": "ks-revisor",
            "url": REVISOR_ORG,
            "content_sha256": _sha(PDF_BODY),
            "retrieved": "2026-11-02",
        }
    ]


@pytest.mark.parametrize(
    ("origin", "target", "same"),
    [
        ("files.vendor.test", "files.vendor.test", True),
        ("www.ksrevisor.org", "ksrevisor.org", True),
        ("ksrevisor.org", "www.ksrevisor.org", True),
        ("www.ksrevisor.org", "ksrevisor.gov", True),
        ("WWW.KSREVISOR.ORG.", "ksrevisor.gov", True),
        ("www.ksrevisor.org", "evil.gov", False),
        ("www.ksrevisor.org", "ksrevisor.gov.evil.test", False),
        ("legis.state.pa.us", "other.state.pa.us", False),
        ("files.vendor.test", "cdn.files.vendor.test", False),
        ("www.gov", "gov", False),
    ],
)
def test_same_site(origin: str, target: str, same: bool) -> None:
    assert freshness._same_site(origin, target) is same


def test_a_same_host_redirect_is_followed_quietly(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    routes = _routes(pdf=[(301, b"")])
    routes["/moved.pdf"] = [(200, PDF_BODY)]
    net = RoutedNetwork(routes)
    net.locations["/sample.pdf"] = "/moved.pdf"
    code, _, _net = _run(tmp_path, routes, net=net)
    text = _output(capsys)
    assert code == 0
    assert net.hits["/sample.pdf"] == 1
    assert net.hits["/moved.pdf"] == 1
    assert "⚠️ moved" not in text
    assert "❌" not in text
    assert text.splitlines()[-1] == (
        "checked 1, changed 0, gone 0, unpinned 0, newer 0, unreachable 0"
    )


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
def test_a_host_change_on_the_same_site_warns_and_still_checks_the_bytes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], status: int
) -> None:
    routes = _routes()
    routes["/statutes/ch79.pdf"] = [(status, b"")]
    routes["/statutes/chapters/ch79.pdf"] = [(200, PDF_BODY)]
    net = RoutedNetwork(routes)
    net.locations["/statutes/ch79.pdf"] = REVISOR_GOV
    code, _, _net = _run(tmp_path, routes, net=net, extra_entries=_revisor_entry())
    text = _output(capsys)
    assert code == 0
    assert f"⚠️ moved: ks-revisor {REVISOR_ORG} -> {REVISOR_GOV} (host revisor.vendor.gov)" in text
    assert net.tls_server_names.count("revisor.vendor.gov") == 1
    assert "::error::" not in text
    assert "❌" not in text
    assert text.splitlines()[-1] == (
        "checked 2, changed 0, gone 0, unpinned 0, newer 0, unreachable 0"
    )


def test_a_changed_file_behind_a_same_site_redirect_is_stale(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    routes = _routes()
    routes["/statutes/ch79.pdf"] = [(301, b"")]
    routes["/statutes/chapters/ch79.pdf"] = [(200, OTHER_PDF)]
    net = RoutedNetwork(routes)
    net.locations["/statutes/ch79.pdf"] = REVISOR_GOV
    code, _, _net = _run(tmp_path, routes, net=net, extra_entries=_revisor_entry())
    text = _output(capsys)
    assert code == 1
    assert f"⚠️ moved: ks-revisor {REVISOR_ORG} -> {REVISOR_GOV}" in text
    assert f"❌ Source changed: ks-revisor {REVISOR_ORG}" in text


def test_a_www_swap_warns_as_a_host_change(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    routes = _routes(pdf=[(302, b"")])
    routes["/files/sample.pdf"] = [(200, PDF_BODY)]
    net = RoutedNetwork(routes)
    net.locations["/sample.pdf"] = "https://www.files.vendor.test/files/sample.pdf"
    code, _, _net = _run(tmp_path, routes, net=net)
    text = _output(capsys)
    assert code == 0
    assert (
        f"⚠️ moved: us-sample {PDF_URL} -> https://www.files.vendor.test/files/sample.pdf "
        "(host www.files.vendor.test)"
    ) in text
    assert "www.files.vendor.test" in net.tls_server_names


def test_a_moved_watcher_page_warns(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    routes = _routes()
    routes["/newsroom/news-releases-for-current-month"] = [(301, b"")]
    routes["/newsroom/current"] = [(200, _newsroom())]
    net = RoutedNetwork(routes)
    moved = "https://www.news.vendor.test/newsroom/current"
    net.locations["/newsroom/news-releases-for-current-month"] = moved
    code, _, _net = _run(tmp_path, routes, net=net)
    text = _output(capsys)
    assert code == 0
    assert f"⚠️ moved: irs_newsroom_url {NEWS_URL} -> {moved} (host www.news.vendor.test)" in text
    assert "::error::" not in text


@pytest.mark.parametrize(
    ("location", "reason"),
    [
        ("https://elsewhere.test/sample.pdf", "redirect off the site"),
        ("https://cdn.files.vendor.test/sample.pdf", "redirect off the site"),
        ("http://files.vendor.test/sample.pdf", "redirect to a non-https URL"),
        ("ftp://files.vendor.test/sample.pdf", "redirect to a non-https URL"),
        ("https://files.vendor.test:8443/sample.pdf", "redirect to another port"),
    ],
)
def test_a_redirect_that_must_not_be_followed_fails_the_monitor(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], location: str, reason: str
) -> None:
    routes = _routes(pdf=[(301, b"")])
    net = RoutedNetwork(routes)
    net.locations["/sample.pdf"] = location
    code, _, _net = _run(tmp_path, routes, net=net)
    text = _output(capsys)
    assert code == 2
    assert f"::error::freshness monitor failed: request failed: {PDF_URL} ({reason}: " in text
    assert net.hits["/sample.pdf"] == 1
    assert net.tls_server_names.count("files.vendor.test") == 1
    assert "elsewhere.test" not in net.tls_server_names
    assert "cdn.files.vendor.test" not in net.tls_server_names
    assert "⚠️ moved" not in text


def test_a_redirect_target_with_a_bad_port_is_not_followed() -> None:
    target, problem = freshness._redirect_target(PDF_URL, PDF_URL, "https://files.vendor.test:x/a")
    assert target == "https://files.vendor.test:x/a"
    assert problem == "bad redirect: invalid Location https://files.vendor.test:x/a"


def test_a_location_httpx_cannot_parse_fails_the_monitor(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # httpx rejects the header itself (RemoteProtocolError "Invalid URL in location
    # header"). The host answered, so this is a bad redirect, not an outage: no retry.
    routes = _routes(pdf=[(301, b"")])
    net = RoutedNetwork(routes)
    net.locations["/sample.pdf"] = "https://files.vendor.test:bad/sample.pdf"
    args, out = _state(tmp_path, ["files.vendor.test"])
    code, _, _net = _run(tmp_path, routes, net=net, state_args=args)
    text = _output(capsys)
    assert code == 2
    assert (
        f"::error::freshness monitor failed: request failed: {PDF_URL} "
        "(bad redirect: Invalid URL in location header"
    ) in text
    assert net.hits["/sample.pdf"] == 1
    assert "⚠️ unreachable" not in text
    assert "⚠️ moved" not in text
    assert _hosts(out) == []


def test_other_protocol_errors_are_not_treated_as_a_bad_location() -> None:
    plain = httpx.RemoteProtocolError("Server disconnected without sending a response.")
    assert not freshness._is_bad_location(plain)
    assert not freshness._is_bad_location(httpx.ConnectError("Invalid URL in location header"))


def test_a_same_site_redirect_to_a_private_address_is_refused(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    routes = _routes()
    routes["/inside.pdf"] = [(301, b"")]
    routes["/private.pdf"] = [(200, PDF_BODY)]
    net = RoutedNetwork(routes)
    net.locations["/inside.pdf"] = "https://www.inside.vendor.test/private.pdf"
    extra = [
        {
            "kind": "publication",
            "id": "us-inside",
            "url": "https://inside.vendor.test/inside.pdf",
            "content_sha256": _sha(PDF_BODY),
            "retrieved": "2026-11-18",
        }
    ]
    code, _, _net = _run(tmp_path, routes, net=net, extra_entries=extra)
    text = _output(capsys)
    assert code == 2
    assert "request failed: https://inside.vendor.test/inside.pdf (refused: " in text
    assert "/private.pdf" not in net.hits
    assert ("10.0.0.7", 443) not in net.attempts


def test_too_many_redirects_fail_the_monitor(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    routes = _routes(pdf=[(307, b"")])
    net = RoutedNetwork(routes)
    net.locations["/sample.pdf"] = "/sample.pdf"
    code, _, _net = _run(tmp_path, routes, net=net)
    text = _output(capsys)
    assert code == 2
    assert f"request failed: {PDF_URL} (more than 5 redirects)" in text
    assert net.hits["/sample.pdf"] == 6


def test_five_redirects_are_followed(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    routes = _routes(pdf=[(301, b"")])
    net = RoutedNetwork(routes)
    net.locations["/sample.pdf"] = "/hop1"
    for hop in range(1, 5):
        routes[f"/hop{hop}"] = [(302, b"")]
        net.locations[f"/hop{hop}"] = f"/hop{hop + 1}"
    routes["/hop5"] = [(200, PDF_BODY)]
    code, _, _net = _run(tmp_path, routes, net=net)
    assert code == 0
    assert net.hits["/hop5"] == 1
    assert "❌" not in _output(capsys)


def test_a_redirect_clears_the_origin_host_from_the_previous_state(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    args, out = _state(tmp_path, ["revisor.vendor.org", "www.revisor.vendor.org"])
    routes = _routes()
    routes["/statutes/ch79.pdf"] = [(301, b"")]
    routes["/statutes/chapters/ch79.pdf"] = [(200, PDF_BODY)]
    net = RoutedNetwork(routes)
    net.locations["/statutes/ch79.pdf"] = REVISOR_GOV
    code, _, _net = _run(tmp_path, routes, net=net, extra_entries=_revisor_entry(), state_args=args)
    assert code == 0
    # The previous state was read (no failure) and the host that answered is cleared.
    assert _hosts(out) == []
    assert "malformed previous state" not in _output(capsys)


def test_an_unreachable_redirect_target_marks_the_target_host(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    args, out = _state(tmp_path, None)
    routes = _routes()
    routes["/statutes/ch79.pdf"] = [(301, b"")]
    net = RoutedNetwork(routes)
    net.locations["/statutes/ch79.pdf"] = "https://news.vendor.test/statutes/chapters/ch79.pdf"
    extra = [
        {
            "kind": "publication",
            "id": "ks-revisor",
            "url": "https://www.news.vendor.test/statutes/ch79.pdf",
            "content_sha256": _sha(PDF_BODY),
            "retrieved": "2026-11-02",
        }
    ]
    code, _, _net = _run(
        tmp_path,
        routes,
        net=net,
        extra_entries=extra,
        fail={NEWS_IP},
        state_args=args,
    )
    text = _output(capsys)
    assert code == 0
    assert "⚠️ unreachable: ks-revisor https://www.news.vendor.test/statutes/ch79.pdf" in text
    # The target that failed to connect is dead; the origin that answered the 301 is not.
    assert _hosts(out) == ["news.vendor.test"]


MOVED_PDF = "https://files.vendor.gov/moved.pdf"


def _moved_entry() -> list[dict[str, Any]]:
    return [
        {
            "kind": "publication",
            "id": "us-moved",
            "url": PDF_URL,
            "content_sha256": _sha(PDF_BODY),
            "retrieved": "2026-11-18",
        },
        {
            "kind": "publication",
            "id": "us-second",
            "url": SECOND_URL,
            "content_sha256": _sha(PDF_BODY),
            "retrieved": "2026-11-18",
        },
    ]


def _redirect_to_dead_target(second: bytes) -> RoutedNetwork:
    """`/sample.pdf` answers 301 to files.vendor.gov, which cannot be reached."""
    routes = _routes()
    routes["/sample.pdf"] = [(301, b"")]
    routes["/second.pdf"] = [(200, second)]
    net = RoutedNetwork(routes)
    net.locations["/sample.pdf"] = MOVED_PDF
    return net


def test_an_unreachable_redirect_target_does_not_skip_the_origins_other_urls(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    args, out = _state(tmp_path, ["files.vendor.test"])
    net = _redirect_to_dead_target(PDF_BODY)
    code, _, _net = _run(
        tmp_path, net.routes, net=net, extra_entries=_moved_entry(), fail={GOV_IP}, state_args=args
    )
    text = _output(capsys)
    assert code == 0
    assert f"⚠️ unreachable: us-moved {PDF_URL} -> {MOVED_PDF} (files.vendor.gov)" in text
    assert f"⚠️ unreachable: us-moved {PDF_URL} (files.vendor.test)" not in text
    assert "skipped: files.vendor.test unreachable" not in text
    assert net.hits["/second.pdf"] == 1
    assert [host for host, _ in net.attempts].count(GOV_IP) == 3
    # The origin answered, so its previous outage is cleared; only the target is saved.
    assert _hosts(out) == ["files.vendor.gov"]
    # us-sample and us-moved share the redirected URL, so it counts twice.
    assert text.splitlines()[-1] == (
        "checked 1, changed 0, gone 0, unpinned 0, newer 0, unreachable 2"
    )


@pytest.mark.parametrize(("status", "hits"), [(201, 1), (202, 1), (403, 1), (429, 1), (503, 3)])
def test_a_blocked_redirect_target_is_named_in_the_warning(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    waits: list[float],
    status: int,
    hits: int,
) -> None:
    """A target that answers 201, 202, 403, 429, or a 5xx is named, and no host is saved."""
    routes = _routes()
    routes["/sample.pdf"] = [(301, b"")]
    routes["/moved.pdf"] = [(status, b"")]
    routes["/second.pdf"] = [(200, PDF_BODY)]
    net = RoutedNetwork(routes)
    net.locations["/sample.pdf"] = MOVED_PDF
    args, out = _state(tmp_path, None)
    code, _, _net = _run(
        tmp_path, net.routes, net=net, extra_entries=_moved_entry(), state_args=args
    )
    text = _output(capsys)
    assert code == 0
    assert f"⚠️ unreachable: us-moved {PDF_URL} -> {MOVED_PDF} (files.vendor.gov)" in text
    assert f"⚠️ unreachable: us-moved {PDF_URL} (files.vendor.test)" not in text
    assert net.hits["/moved.pdf"] == hits
    assert _hosts(out) == []


def test_a_redirect_target_that_answers_is_cleared_even_if_the_run_is_cancelled(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def cancelled_sleep(seconds: float) -> None:
        raise asyncio.CancelledError

    monkeypatch.setattr(freshness, "_sleep", cancelled_sleep)
    routes = _routes()
    routes["/sample.pdf"] = [(301, b"")]
    routes["/moved.pdf"] = [(503, b"busy")]
    net = RoutedNetwork(routes)
    net.locations["/sample.pdf"] = MOVED_PDF
    args, out = _state(tmp_path, ["files.vendor.gov"])
    with pytest.raises(asyncio.CancelledError):
        _run(tmp_path, net.routes, net=net, extra_entries=_moved_entry(), state_args=args)
    _output(capsys)
    # The redirect target answered (a 503) before the retry wait was cancelled, so its
    # previous outage is cleared even though the run never finished.
    assert net.hits["/moved.pdf"] == 1
    assert _hosts(out) == []


def test_a_failed_redirect_does_not_hide_a_change_on_the_origin(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # Without the redirect, a changed /second.pdf is exit 1 whatever /sample.pdf answers.
    plain = _routes(pdf=[(200, PDF_BODY)])
    plain["/second.pdf"] = [(200, OTHER_PDF)]
    base_code, _, _base = _run(tmp_path / "plain", plain, extra_entries=_moved_entry())
    base_text = _output(capsys)
    net = _redirect_to_dead_target(OTHER_PDF)
    code, _, _net = _run(
        tmp_path / "moved", net.routes, net=net, extra_entries=_moved_entry(), fail={GOV_IP}
    )
    text = _output(capsys)
    assert base_code == 1
    assert f"❌ Source changed: us-second {SECOND_URL}" in base_text
    assert code >= base_code
    assert code == 1
    assert f"❌ Source changed: us-second {SECOND_URL}" in text
    assert net.hits["/second.pdf"] == 1


def test_a_malformed_location_fails_the_monitor_with_a_bad_redirect(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # httpx passes this header through; resolving it raises ValueError (bad IPv6 URL).
    routes = _routes(pdf=[(301, b"")])
    net = RoutedNetwork(routes)
    net.locations["/sample.pdf"] = "https://[broken"
    code, _, _net = _run(tmp_path, routes, net=net)
    text = _output(capsys)
    assert code == 2
    assert (
        f"::error::freshness monitor failed: request failed: {PDF_URL} "
        "(bad redirect: invalid Location https://[broken)"
    ) in text
    assert net.hits["/sample.pdf"] == 1
    assert "Traceback" not in text
    assert text.splitlines()[-1].startswith("checked ")


def test_a_malformed_location_is_a_bad_redirect() -> None:
    target, problem = freshness._redirect_target(PDF_URL, PDF_URL, "https://[broken")
    assert target == "https://[broken"
    assert problem == "bad redirect: invalid Location https://[broken"
