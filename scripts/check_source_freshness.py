#!/usr/bin/env python3
"""Check that pinned official sources still match the manifest, and that no newer
IRS inflation revenue procedure or Hacienda publication is missing from the catalog.

The OpenAPI drift script does not watch tax sources. This one does. It runs on the
weekly ``drift-check`` job, not on pull requests.

Each request is tried up to three times (2 s, then 5 s apart). A host that still times
out or drops the connection is unreachable: it is printed as ``⚠️ unreachable`` and its
other URLs are skipped. A source that returns HTTP 201, 202, 403, 429, or any 5xx is also
reported as ``⚠️ unreachable`` (that URL only; other URLs on the same host are still
fetched). HTTP 201 and 202 on GET are treated as WAF or bot-challenge answers.
``--previous-state`` reads the hosts the last run could not reach and ``--state-out``
writes this run's (a JSON list of host names).

A redirect (HTTP 301, 302, 303, 307 or 308 with a ``Location``) is followed, at most five
hops, when every hop stays on the same site as the manifest URL. Same site means the host
is unchanged after dropping one leading ``www.`` label from each side (a www/apex swap), or
every label except the last one matches (the same name under another top-level domain,
such as ``www.ksrevisor.org`` to ``ksrevisor.gov``). Each hop is checked like the first
request: HTTPS only, and the same SSRF guard, so a private or reserved address is still
refused. A redirect that ends on another host is printed as ``⚠️ moved`` with the new URL,
and the body found there is checked against the recorded hash as usual. A redirect off
the site, to plain http, to a non-default port, or past five hops fails the monitor
(exit 2), the same as an unexpected HTTP status.

Exit 0 means fresh (warnings allowed, including unreachable or blocked sources). Exit 1
means at least one ``❌`` line (a pinned file changed or disappeared, or a newer
publication is missing from the catalog). Exit 2 means the monitor itself failed (a
malformed state or watch file, an unexpected HTTP status, a watcher page that could not
be parsed, or a state file that cannot be read or written); that is printed as
``::error::``. Its ``❌`` lines are dropped so it is not reported as a changed source.
The summary line is
``checked N, changed N, gone N, unpinned N, newer N, unreachable N``.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import re
import stat
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlparse

import httpx

from taxcode_mcp.client import SSRFSafeAsyncTransport
from taxcode_mcp.errors import TemplateError
from taxcode_mcp.ssrf import SSRFValidationError, validate_outbound_url

REPO = Path(__file__).resolve().parent.parent
DEFAULT_DATA = REPO / "src" / "taxcode_mcp" / "data"
DEFAULT_WATCH = Path(__file__).resolve().parent / "source_watch.json"

_WATCH_FIELDS = (
    "irs_newsroom_url",
    "hacienda_listing_url",
    "hacienda_since",
    "hacienda_seen",
)
_SINCE_RE = re.compile(r"^\d{2}-\d{2}$")
_SHA_RE = re.compile(r"^[0-9a-f]{64}$")
_NOT_RECORDED = "not_recorded"
_NOT_FOUND_PATH = "/pagina-no-encontrada"
_CANONICAL_RE = re.compile(
    r"""<link[^>]*rel=["']canonical["'][^>]*href=["']([^"']+)["']"""
    r"""|<link[^>]*href=["']([^"']+)["'][^>]*rel=["']canonical["']""",
    re.IGNORECASE,
)
_IRS_LINK_RE = re.compile(
    r"""href=["']([^"']*?/newsroom/irs-releases-tax-inflation-adjustments-for-tax-year-(\d{4})[^"']*)["']""",
    re.IGNORECASE,
)
_ANY_NEWSROOM_RE = re.compile(r"""href=["']([^"']*?/newsroom/[^"']*)["']""", re.IGNORECASE)
_HACIENDA_SLUG_RE = re.compile(
    r"""href=["']([^"']*?/publicaciones/"""
    r"""(carta-circular-de-rentas-internas|boletin-informativo-de-rentas-internas|"""
    r"""determinacion-administrativa)-num-(\d{2})-(\d{2})[^"']*)["']""",
    re.IGNORECASE,
)
_HACIENDA_KIND = {
    "carta-circular-de-rentas-internas": "CC RI",
    "boletin-informativo-de-rentas-internas": "BI RI",
    "determinacion-administrativa": "DA",
}
_FETCH_TIMEOUT = httpx.Timeout(30.0, connect=10.0)
_GLOBAL_CONCURRENCY = 4
_ATTEMPTS = 3
_BACKOFF_SECONDS = (2.0, 5.0)
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_MAX_REDIRECTS = 5
# The wait between attempts. Tests replace this so retries do not sleep.
_sleep = asyncio.sleep


def _today() -> date:
    """The calendar day the backstop uses. Tests replace this."""
    return date.today()


@dataclass(frozen=True)
class Pinned:
    """One manifest record whose bytes are hashed."""

    manifest_id: str
    url: str
    sha256: str
    retrieved: str
    body_class: str


@dataclass(frozen=True)
class Unpinned:
    manifest_id: str
    url: str


@dataclass
class FetchResult:
    status: int | None = None
    body: bytes = b""
    error: str | None = None
    unreachable: bool = False
    # Where a followed redirect ended, when that is not the requested URL.
    final_url: str | None = None
    # The host whose connection failed, when a followed redirect ended unreachable.
    unreachable_host: str | None = None


@dataclass
class Report:
    lines: list[str]
    checked: int = 0
    changed: int = 0
    gone: int = 0
    unpinned: int = 0
    newer: int = 0
    unreachable: int = 0
    failed: str | None = None

    def summary(self) -> str:
        return (
            f"checked {self.checked}, changed {self.changed}, gone {self.gone}, "
            f"unpinned {self.unpinned}, newer {self.newer}, unreachable {self.unreachable}"
        )


def _fail(report: Report, reason: str) -> int:
    """Exit 2. ``❌`` lines are dropped so a monitor failure is not a changed source."""
    print(f"::error::freshness monitor failed: {reason}")
    kept = [line for line in report.lines if not line.startswith("❌")]
    for line in kept:
        print(line)
    print(report.summary())
    return 2


def _body_class(url: str) -> str:
    """``pdf`` and ``bytes`` fail on any byte change. ``html`` only warns."""
    parsed = urlparse(url)
    path = parsed.path.lower()
    host = parsed.netloc.lower()
    if path.endswith(".pdf"):
        return "pdf"
    if path.endswith((".zip", ".xml")) or host == "raw.githubusercontent.com":
        return "bytes"
    return "html"


def _load_watch(path: Path) -> tuple[Mapping[str, Any] | None, str | None]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return None, f"malformed source_watch.json: {exc}"
    if not isinstance(raw, dict) or set(raw) != set(_WATCH_FIELDS):
        return None, f"malformed source_watch.json: fields must be exactly {list(_WATCH_FIELDS)}"
    for key in ("irs_newsroom_url", "hacienda_listing_url"):
        if not (isinstance(raw[key], str) and raw[key].startswith("https://")):
            return None, f"malformed source_watch.json: {key} must be an https URL"
    since = raw["hacienda_since"]
    if not (isinstance(since, str) and _SINCE_RE.fullmatch(since)):
        return None, "malformed source_watch.json: hacienda_since must be NN-NN"
    seen = raw["hacienda_seen"]
    if not isinstance(seen, list) or not all(isinstance(item, str) for item in seen):
        return None, "malformed source_watch.json: hacienda_seen must be a list of strings"
    return raw, None


def _iter_manifest(data_dir: Path) -> tuple[list[Pinned], list[Unpinned]]:
    pinned: list[Pinned] = []
    unpinned: list[Unpinned] = []
    folder = data_dir / "manifest"
    if not folder.is_dir():
        return pinned, unpinned
    for path in sorted(folder.glob("*.json")):
        document = json.loads(path.read_text(encoding="utf-8"))
        for entry in document.get("entries", []):
            if not isinstance(entry, dict):
                continue
            entry_id = str(entry.get("id", path.stem))
            retrieved = str(entry.get("retrieved", _NOT_RECORDED))
            _take(
                entry_id,
                entry.get("url", ""),
                entry.get("content_sha256"),
                pinned,
                unpinned,
                retrieved=retrieved,
            )
            for source in entry.get("year_sources") or []:
                if isinstance(source, dict):
                    _take(
                        entry_id,
                        source.get("url", ""),
                        source.get("content_sha256"),
                        pinned,
                        unpinned,
                        retrieved=str(source.get("retrieved", _NOT_RECORDED)),
                    )
            french = entry.get("french_source")
            if isinstance(french, dict):
                _take(
                    entry_id,
                    french.get("url", ""),
                    french.get("content_sha256"),
                    pinned,
                    unpinned,
                    retrieved=retrieved,
                )
    return pinned, unpinned


def _take(
    manifest_id: str,
    url: Any,
    sha: Any,
    pinned: list[Pinned],
    unpinned: list[Unpinned],
    retrieved: str | None = None,
) -> None:
    if not isinstance(url, str) or not url:
        return
    if sha == _NOT_RECORDED or not isinstance(sha, str) or not _SHA_RE.fullmatch(sha):
        unpinned.append(Unpinned(manifest_id, url))
        return
    pinned.append(
        Pinned(
            manifest_id=manifest_id,
            url=url,
            sha256=sha,
            retrieved=retrieved if retrieved is not None else _NOT_RECORDED,
            body_class=_body_class(url),
        )
    )


def _newest_federal_year(data_dir: Path) -> int | None:
    path = data_dir / "federal" / "standard_deduction.json"
    if not path.is_file():
        return None
    document = json.loads(path.read_text(encoding="utf-8"))
    years = [
        row["tax_year"]
        for row in document.get("years", [])
        if isinstance(row, dict) and isinstance(row.get("tax_year"), int)
    ]
    return max(years) if years else None


def _known_hacienda_numbers(data_dir: Path) -> set[str]:
    path = data_dir / "publications" / "pr.json"
    if not path.is_file():
        return set()
    document = json.loads(path.read_text(encoding="utf-8"))
    known: set[str] = set()
    for row in document.get("publications", []):
        if not isinstance(row, dict):
            continue
        number = row.get("doc_number")
        if not isinstance(number, str):
            continue
        known.add(number.strip())
        known.add(number.split(" / ", 1)[0].strip())
    return known


def _seen_numbers(lines: list[str]) -> set[str]:
    seen: set[str] = set()
    for line in lines:
        head = line.split("#", 1)[0].strip()
        if head:
            seen.add(head)
    return seen


def _canonical_path(body: bytes) -> str | None:
    match = _CANONICAL_RE.search(body.decode("utf-8", "replace"))
    if match is None:
        return None
    href = match.group(1) or match.group(2)
    if href.startswith("http://") or href.startswith("https://"):
        return urlparse(href).path
    if href.startswith("/"):
        return href.split("?", 1)[0]
    return "/" + href.split("?", 1)[0]


def _is_not_found_page(body: bytes) -> bool:
    path = _canonical_path(body)
    return path is not None and path.rstrip("/") == _NOT_FOUND_PATH


def _abs_irs(href: str) -> str:
    if href.startswith("http://") or href.startswith("https://"):
        return href
    if href.startswith("/"):
        return "https://www.irs.gov" + href
    return "https://www.irs.gov/" + href


def _hacienda_link(href: str) -> tuple[str, str, tuple[int, int]] | None:
    """``(doc number, absolute publicaciones URL, (year, number))`` from one href."""
    absolute = href if href.startswith("http") else "https://hacienda.pr.gov" + href
    match = _HACIENDA_SLUG_RE.search(f"href='{absolute}'")
    if match is None:
        return None
    kind, year_s, number_s = match.group(2), match.group(3), match.group(4)
    slug = urlparse(absolute).path.split("/publicaciones/", 1)[1]
    doc_number = f"{_HACIENDA_KIND[kind]} {year_s}-{number_s}"
    return doc_number, f"https://hacienda.pr.gov/publicaciones/{slug}", (int(year_s), int(number_s))


def _host(url: str) -> str:
    return urlparse(url).hostname or ""


def _is_server_error_status(status: int | None) -> bool:
    """True for a 5xx, HTTP 500 through 599 inclusive."""
    return status is not None and 500 <= status <= 599


def _is_blocked_status(status: int | None) -> bool:
    """True for HTTP 201, 202, 403, 429, or a 5xx (500-599).

    201 and 202 on GET are treated as WAF or bot-challenge answers, not as a
    successful fetch. Status 600 and above is not a 5xx.
    """
    return status in (201, 202, 403, 429) or _is_server_error_status(status)


def _is_unreachable_result(result: FetchResult) -> bool:
    """Connection failure, or a blocked HTTP status (201, 202, 403, 429, or a 5xx)."""
    return result.unreachable or _is_blocked_status(result.status)


def _site_labels(host: str) -> tuple[str, ...]:
    """The host's labels, lowercased, without one leading ``www`` label."""
    labels = tuple(host.lower().rstrip(".").split("."))
    if len(labels) > 2 and labels[0] == "www":
        return labels[1:]
    return labels


def _same_site(origin: str, target: str) -> bool:
    """True for the same host, a www/apex swap, or the same name under another TLD.

    The standard library has no public suffix list and the monitor adds no dependency,
    so "site" is kept narrow: after dropping one leading ``www`` label, either every
    label matches, or the label count matches and only the last (top-level) label
    differs (``www.ksrevisor.org`` and ``ksrevisor.gov``). Any other host is off the site.
    """
    a, b = _site_labels(origin), _site_labels(target)
    return a == b or (len(a) == len(b) >= 2 and a[:-1] == b[:-1])


def _redirect_target(origin: str, current: str, location: str) -> tuple[str, str | None]:
    """The absolute URL a redirect points to, or a reason it must not be followed."""
    shown = location.strip()
    try:
        target = urljoin(current, shown)
        parsed = urlparse(target)
        port = parsed.port
    except ValueError:
        # A malformed Location, such as an unclosed IPv6 bracket, cannot be resolved.
        return shown, f"bad redirect: invalid Location {shown}"
    if parsed.scheme.lower() != "https":
        return target, f"redirect to a non-https URL: {target}"
    if port not in (None, 443):
        return target, f"redirect to another port: {target}"
    if not _same_site(_host(origin), parsed.hostname or ""):
        return target, f"redirect off the site: {target}"
    return target, None


def _is_bad_location(exc: Exception) -> bool:
    """httpx reports a Location header it cannot parse as a protocol error with this text."""
    return isinstance(exc, httpx.RemoteProtocolError) and str(exc).startswith(
        "Invalid URL in location header"
    )


async def _get_hop(
    client: httpx.AsyncClient, url: str, origin_host: str, probed: set[str]
) -> tuple[FetchResult, str | None]:
    """GET one URL with retries. The second item is a redirect's ``Location``, if any.

    The origin host and the host of ``url`` (a redirect target, on later hops) are added to
    ``probed`` as soon as any response arrives, before a 5xx retry waits, so a run cancelled
    during that wait still counts them as answered, and a recovered target loses its outage.
    A 5xx is retried and the last answer kept. A timeout or transport error on the last
    attempt makes the URL unreachable. An SSRF refusal, or a Location header httpx cannot
    parse, is returned at once as an error.
    """
    try:
        safe = validate_outbound_url(url)
    except SSRFValidationError as exc:
        return FetchResult(error=f"refused: {exc}"), None
    last_error = "connection failed"
    for attempt in range(_ATTEMPTS):
        if attempt:
            await _sleep(_BACKOFF_SECONDS[attempt - 1])
        try:
            response = await client.get(safe)
        except (httpx.TimeoutException, httpx.TransportError) as exc:
            if _is_bad_location(exc):
                # The host answered, but its Location header is not a URL: fail, not retry.
                probed.add(origin_host)
                probed.add(_host(url))
                return FetchResult(error=f"bad redirect: {exc}"), None
            last_error = f"connection failed: {exc}"
            continue
        except TemplateError as exc:
            return FetchResult(error=f"refused: {exc}"), None
        probed.add(origin_host)
        probed.add(_host(url))
        if _is_server_error_status(response.status_code) and attempt < _ATTEMPTS - 1:
            continue
        location = response.headers.get("location", "").strip()
        if response.status_code in _REDIRECT_STATUSES and location:
            return FetchResult(status=response.status_code), location
        return FetchResult(status=response.status_code, body=response.content), None
    return FetchResult(error=last_error, unreachable=True), None


async def _get_once(client: httpx.AsyncClient, url: str, probed: set[str]) -> FetchResult:
    """GET ``url``, following same-site redirects for at most ``_MAX_REDIRECTS`` hops.

    Each hop is validated and retried on its own (see ``_get_hop``). A redirect that
    must not be followed (off the site, not https, another port, or one hop too many) is
    an error, which fails the monitor. ``final_url`` is set when the answer came from
    another URL.
    """
    origin_host = _host(url)
    current = url
    for _hop in range(_MAX_REDIRECTS + 1):
        result, location = await _get_hop(client, current, origin_host, probed)
        if location is None:
            if current != url:
                result.final_url = current
                if result.unreachable:
                    # The redirect target failed, not the host that answered the redirect.
                    result.unreachable_host = _host(current)
            return result
        current, problem = _redirect_target(url, current, location)
        if problem is not None:
            return FetchResult(error=problem)
    return FetchResult(error=f"more than {_MAX_REDIRECTS} redirects")


async def _fetch_all(urls: list[str], dead: set[str], probed: set[str]) -> dict[str, FetchResult]:
    """GET each URL. At most four at a time, and one at a time per host.

    A host that ends up unreachable is added to ``dead``; its remaining URLs, in this
    call or a later one sharing ``dead``, are marked unreachable without a request. A host
    is added to ``probed`` as soon as it sends any response (even a 5xx that is then
    retried) or one of its requests returns, so a run cancelled mid-fetch keeps the outage
    history of every host it never heard back from.
    """
    global_sem = asyncio.Semaphore(_GLOBAL_CONCURRENCY)
    host_sems: dict[str, asyncio.Semaphore] = {}

    async def one(client: httpx.AsyncClient, url: str) -> tuple[str, FetchResult]:
        host = _host(url)
        host_sem = host_sems.setdefault(host, asyncio.Semaphore(1))
        async with host_sem:
            if host in dead:
                return url, FetchResult(error=f"skipped: {host} unreachable", unreachable=True)
            async with global_sem:
                result = await _get_once(client, url, probed)
            probed.add(host)
            if result.unreachable:
                dead.add(result.unreachable_host or host)
            return url, result

    async with httpx.AsyncClient(
        transport=SSRFSafeAsyncTransport(verify=True),
        timeout=_FETCH_TIMEOUT,
        follow_redirects=False,
        trust_env=False,
    ) as client:
        pairs = await asyncio.gather(*(one(client, url) for url in urls))
    return dict(pairs)


def _classify_pinned(record: Pinned, fetched: FetchResult, report: Report) -> None:
    if fetched.error is not None or fetched.status is None:
        return
    report.checked += 1
    status = fetched.status
    if status in (404, 410):
        report.gone += 1
        report.lines.append(f"❌ Source gone: {record.manifest_id} {record.url} ({status})")
        return
    if status != 200:
        report.failed = f"unexpected HTTP {status} for {record.url}"
        return
    if record.body_class == "pdf" and not fetched.body.startswith(b"%PDF"):
        report.gone += 1
        report.lines.append(f"❌ Source gone: {record.manifest_id} {record.url} (not a pdf)")
        return
    if record.body_class == "html" and _is_not_found_page(fetched.body):
        report.gone += 1
        report.lines.append(
            f"❌ Source gone: {record.manifest_id} {record.url} (canonical {_NOT_FOUND_PATH})"
        )
        return
    digest = hashlib.sha256(fetched.body).hexdigest()
    if digest == record.sha256:
        return
    recorded, now = record.sha256[:16], digest[:16]
    if record.body_class == "html":
        report.lines.append(
            f"⚠️ HTML changed: {record.manifest_id} {record.url} (recorded {recorded}, now {now})"
        )
        return
    report.changed += 1
    report.lines.append(
        f"❌ Source changed: {record.manifest_id} {record.url} "
        f"(recorded {recorded}, now {now}, retrieved {record.retrieved})"
    )


def _check_irs(body: bytes, newest: int, report: Report) -> str | None:
    text = body.decode("utf-8", "replace")
    if not _ANY_NEWSROOM_RE.search(text):
        return "zero matching links parsed from the IRS newsroom"
    seen: set[int] = set()
    for href, year_s in _IRS_LINK_RE.findall(text):
        year = int(year_s)
        if year <= newest or year in seen:
            continue
        seen.add(year)
        report.newer += 1
        report.lines.append(
            "❌ Newer publication: IRS inflation adjustments for tax year "
            f"{year} ({_abs_irs(href)})"
        )
    return None


def _check_hacienda(
    pages: list[bytes],
    since: tuple[int, int],
    known: set[str],
    excluded: set[str],
    report: Report,
) -> str | None:
    found = False
    emitted: set[str] = set()
    for body in pages:
        if _is_not_found_page(body):
            return f"watcher page canonical is {_NOT_FOUND_PATH}"
        text = body.decode("utf-8", "replace")
        for href, *_rest in _HACIENDA_SLUG_RE.findall(text):
            parsed = _hacienda_link(href)
            if parsed is None:
                continue
            doc_number, link, key = parsed
            found = True
            if key < since or doc_number in known or doc_number in excluded:
                continue
            if doc_number in emitted:
                continue
            emitted.add(doc_number)
            report.newer += 1
            report.lines.append(f"❌ Newer publication: Hacienda {doc_number} ({link})")
    if not found:
        return "zero matching slugs parsed from the Hacienda listing"
    return None


def _calendar_backstop(newest: int, report: Report) -> None:
    """From 1 December of year Y, tax year Y+1 should be in the table; before that, tax year Y."""
    today = _today()
    expected = today.year + 1 if today.month == 12 else today.year
    if newest < expected:
        report.newer += 1
        report.lines.append(
            "❌ Expected publication missing: IRS inflation revenue procedure "
            f"for tax year {expected}"
        )


def _warn_unreachable(report: Report, label: str, url: str, result: FetchResult) -> None:
    """Name the host that failed: the redirect target when a followed redirect failed.

    That covers a target that could not be reached and one that answered 201, 202, 403,
    429, or a 5xx, so the host is taken from the target URL rather than from
    ``unreachable_host``.
    """
    report.unreachable += 1
    target = result.final_url
    if target is not None:
        report.lines.append(f"⚠️ unreachable: {label} {url} -> {target} ({_host(target)})")
        return
    report.lines.append(f"⚠️ unreachable: {label} {url} ({_host(url)})")


def _warn_moved(report: Report, label: str, url: str, result: FetchResult) -> None:
    """A same-site redirect that ended on another host: update the manifest URL."""
    final = result.final_url
    if final is not None and _host(final) != _host(url):
        report.lines.append(f"⚠️ moved: {label} {url} -> {final} (host {_host(final)})")


def _load_state(path: Path | None) -> tuple[set[str] | None, str | None]:
    """Hosts the previous run could not reach. A missing file means none.

    Only a missing file reads as empty. Anything else that is not a readable regular file
    is malformed: treating it as missing would silently erase the outage history. The
    path is checked before it is opened, so a named pipe cannot block the run.
    """
    if path is None:
        return set(), None
    try:
        mode = path.stat().st_mode
    except FileNotFoundError:
        return set(), None
    except OSError as exc:
        return None, f"malformed previous state: {exc}"
    if not stat.S_ISREG(mode):
        return None, f"malformed previous state: not a regular file: {path}"
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        # OSError covers an unreadable file; ValueError covers bad JSON and bytes that
        # are not UTF-8.
        return None, f"malformed previous state: {exc}"
    if not isinstance(raw, list) or not all(isinstance(item, str) for item in raw):
        return None, "malformed previous state: must be a JSON list of host names"
    return set(raw), None


def _write_state(path: Path, hosts: set[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(sorted(hosts)) + "\n", encoding="utf-8")


def _watcher_pages(watch: Mapping[str, Any]) -> list[str]:
    listing = str(watch["hacienda_listing_url"])
    joiner = "&" if "?" in listing else "?"
    return [
        str(watch["irs_newsroom_url"]),
        f"{listing}{joiner}page=0",
        f"{listing}{joiner}page=1",
    ]


async def run_check(
    data_dir: Path,
    watch_path: Path,
    previous_state: Path | None = None,
    state_out: Path | None = None,
) -> int:
    """Run the check and, when ``state_out`` is given, save the hosts still unreachable.

    A run that probes every URL saves only the hosts it could not reach. A run that stops
    before then also keeps every previous host it never probed, so an early failure does not
    erase outage history it did not get to re-check. A malformed previous state has
    nothing valid to carry over, so only this run's unreachable hosts are written.
    """
    previous, state_problem = _load_state(previous_state)
    dead: set[str] = set()
    probed: set[str] = set()
    done: list[bool] = []
    try:
        code = await _run_check(data_dir, watch_path, previous, state_problem, dead, probed, done)
    finally:
        if state_out is not None:
            kept = dead if done or previous is None else dead | (previous - probed)
            try:
                _write_state(state_out, kept)
            except OSError as exc:
                print(f"::error::freshness monitor failed: could not write state: {exc}")
                code = 2
    return code


async def _run_check(
    data_dir: Path,
    watch_path: Path,
    previous: set[str] | None,
    state_problem: str | None,
    dead: set[str],
    probed: set[str],
    done: list[bool],
) -> int:
    """The check itself. ``done`` gets an entry once every URL has been probed."""
    watch, problem = _load_watch(watch_path)
    report = Report(lines=[])
    if watch is None:
        return _fail(report, problem or "malformed source_watch.json")
    if previous is None:
        return _fail(report, state_problem or "malformed previous state")
    newest = _newest_federal_year(data_dir)
    if newest is None:
        return _fail(report, "federal standard deduction table is missing")
    pinned, unpinned = _iter_manifest(data_dir)
    for open_row in unpinned:
        report.unpinned += 1
        report.lines.append(f"⚠️ unpinned: {open_row.manifest_id} {open_row.url}")
    pages = _watcher_pages(watch)
    labels = ("irs_newsroom_url", "hacienda_listing_url", "hacienda_listing_url")
    fetched = await _fetch_all(pages, dead, probed)
    for label, url in zip(labels, pages, strict=True):
        result = fetched[url]
        if _is_unreachable_result(result):
            _warn_unreachable(report, label, url, result)
            continue
        if result.error is not None or result.status != 200:
            detail = result.error or f"HTTP {result.status}"
            return _fail(report, f"watcher page fetch failed: {url} ({detail})")
        if _is_not_found_page(result.body):
            return _fail(report, f"watcher page canonical is {_NOT_FOUND_PATH}: {url}")
        _warn_moved(report, label, url, result)
    if not _is_unreachable_result(fetched[pages[0]]):
        irs_problem = _check_irs(fetched[pages[0]].body, newest, report)
        if irs_problem:
            return _fail(report, irs_problem)
    # Parse every reachable listing page; skip the Hacienda check only when none answered.
    hacienda_bodies = [
        fetched[url].body for url in pages[1:] if not _is_unreachable_result(fetched[url])
    ]
    if hacienda_bodies:
        since_text = str(watch["hacienda_since"])
        since = tuple(int(part) for part in since_text.split("-"))
        excluded = _seen_numbers(list(watch["hacienda_seen"]))
        known = _known_hacienda_numbers(data_dir)
        hacienda_problem = _check_hacienda(
            hacienda_bodies,
            (since[0], since[1]),
            known,
            excluded,
            report,
        )
        if hacienda_problem:
            return _fail(report, hacienda_problem)
    _calendar_backstop(newest, report)
    unique = list(dict.fromkeys(row.url for row in pinned))
    bodies = await _fetch_all(unique, dead, probed) if unique else {}
    done.append(True)
    for url, result in bodies.items():
        if result.error is not None and not result.unreachable:
            return _fail(report, f"request failed: {url} ({result.error})")
    for row in pinned:
        result = bodies[row.url]
        if _is_unreachable_result(result):
            _warn_unreachable(report, row.manifest_id, row.url, result)
            continue
        _warn_moved(report, row.manifest_id, row.url, result)
        _classify_pinned(row, result, report)
        if report.failed:
            return _fail(report, report.failed)
    for line in report.lines:
        print(line)
    print(report.summary())
    return 1 if any(line.startswith("❌") for line in report.lines) else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--data-dir", type=Path, default=DEFAULT_DATA)
    parser.add_argument("--watch", type=Path, default=DEFAULT_WATCH)
    parser.add_argument(
        "--previous-state",
        type=Path,
        default=None,
        help="JSON list of hosts the previous run could not reach (missing file: none)",
    )
    parser.add_argument(
        "--state-out",
        type=Path,
        default=None,
        help=(
            "write this run's unreachable hosts here as a JSON list (an early failure "
            "also keeps previous hosts it never probed)"
        ),
    )
    args = parser.parse_args(argv)
    return asyncio.run(run_check(args.data_dir, args.watch, args.previous_state, args.state_out))


if __name__ == "__main__":
    sys.exit(main())
