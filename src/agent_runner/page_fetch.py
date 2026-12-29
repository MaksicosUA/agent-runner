"""Open one public web page for the posting check: politely, without credentials, never inside the local network.

- http and https on their usual ports only, no login in the address;
- every address of the host must be public, and the connection goes to the very address that was checked, so a
  second DNS answer cannot lead elsewhere. The same holds for every redirect;
- robots.txt is respected (RFC 9309); a refusal of the site is an answer, not something to work around;
- one request at a time per host with a pause between them; limits on time, size and redirects.
"""

from collections.abc import Callable, Sequence
from dataclasses import dataclass
import ipaddress
import re
import socket
import time
from urllib.parse import urljoin, urlsplit

import httpx2

USER_AGENT = "Mozilla/5.0 (compatible; posting-check/1)"
ROBOTS_NAME = "posting-check"
TIMEOUT = 15.0
MAX_BYTES = 3 * 1024 * 1024
MAX_LIST_BYTES = 12 * 1024 * 1024  # the public job list of a large company
MAX_ROBOTS_BYTES = 512 * 1024
MAX_REDIRECTS = 3
HOST_PAUSE = 2.0
_PORTS = {"http": 80, "https": 443}
_HTML = frozenset({"text/html", "application/xhtml+xml"})
_JSON = frozenset({"application/json"})
_REDIRECTS = frozenset({301, 302, 303, 307, 308})

Resolver = Callable[[str], Sequence[str]]


@dataclass(frozen=True, slots=True)
class Page:
    """`status` is None when no answer was read; `problem` says why in a fixed code."""

    url: str
    status: int | None = None
    text: str = ""
    problem: str | None = None  # bad_url, private_address, unreachable, robots, too_large, not_html, redirects


class PageFetcher:
    """Keeps robots.txt and the time of the last request per host. One instance per check run, one thread per host."""

    def __init__(self, *, resolve: Resolver | None = None, transport: httpx2.BaseTransport | None = None,
                 sleep: Callable[[float], None] = time.sleep, monotonic: Callable[[], float] = time.monotonic) -> None:
        self._resolve = resolve or resolve_host
        self._transport = transport
        self._sleep = sleep
        self._monotonic = monotonic
        self._robots: dict[str, Robots | None] = {}
        self._last: dict[str, float] = {}

    def get(self, url: str, *, json: bool = False) -> Page:
        """`json` accepts a JSON document instead of a page, for the public job lists of hiring systems."""
        for _ in range(MAX_REDIRECTS + 1):
            parts = _split(url)
            if parts is None:
                return Page(url, problem="bad_url")
            robots = self._robots_of(parts.scheme, parts.hostname)
            if robots is None:
                return Page(url, problem="unreachable")
            target = parts.path or "/"
            if not robots.allows(f"{target}?{parts.query}" if parts.query else target):
                return Page(url, problem="robots")
            page, location = self._request(url, MAX_LIST_BYTES if json else MAX_BYTES,
                                           kinds=_JSON if json else _HTML)
            if location is None:
                return page
            url = urljoin(url, location)
        return Page(url, problem="redirects")

    def _robots_of(self, scheme: str, host: str) -> "Robots | None":
        """None when the rules cannot be read now: then the site is left alone."""
        key = f"{scheme}://{host}"
        if key not in self._robots:
            url = f"{key}/robots.txt"
            page, location = self._request(url, MAX_ROBOTS_BYTES, kinds=None)
            for _ in range(MAX_REDIRECTS):
                if location is None or _split(url := urljoin(url, location)) is None:
                    break
                page, location = self._request(url, MAX_ROBOTS_BYTES, kinds=None)
            if page.status == 200:
                self._robots[key] = Robots(page.text)
            elif page.status is not None and page.status < 500 and page.status != 429:
                self._robots[key] = Robots("")  # no rules
            else:
                self._robots[key] = None
        return self._robots[key]

    def _request(self, url: str, limit: int, *, kinds: frozenset[str] | None) -> tuple[Page, str | None]:
        """One request: the page and, for a redirect, its target."""
        parts = _split(url)
        if parts is None:
            return Page(url, problem="bad_url"), None
        host = parts.hostname
        try:
            addresses = self._resolve(host)
        except OSError:
            return Page(url, problem="unreachable"), None
        if not addresses:
            return Page(url, problem="unreachable"), None
        if not all(is_public(address) for address in addresses):
            return Page(url, problem="private_address"), None
        self._pause(host)
        address = min(addresses, key=lambda item: ":" in item)  # IPv4 first
        pinned = httpx2.URL(url).copy_with(host=address)
        deadline = self._monotonic() + TIMEOUT
        try:
            with httpx2.Client(timeout=TIMEOUT, trust_env=False, follow_redirects=False,
                               transport=self._transport) as client:
                request = client.build_request(
                    "GET", pinned, extensions={"sni_hostname": host},
                    headers={"Host": host, "User-Agent": USER_AGENT, "Accept": "text/html,application/xhtml+xml,text/plain"})
                response = client.send(request, stream=True)
                try:
                    if response.status_code in _REDIRECTS and "location" in response.headers:
                        return Page(url, response.status_code), response.headers["location"]
                    kind = response.headers.get("content-type", "text/html").split(";")[0].strip().lower()
                    if kinds is not None and response.is_success and kind not in kinds:
                        return Page(url, response.status_code, problem="not_html"), None
                    chunks: list[bytes] = []
                    size = 0
                    for chunk in response.iter_bytes():
                        size += len(chunk)
                        if size > limit:
                            return Page(url, response.status_code, problem="too_large"), None
                        if self._monotonic() > deadline:
                            return Page(url, problem="unreachable"), None
                        chunks.append(chunk)
                    text = b"".join(chunks).decode(response.charset_encoding or "utf-8", errors="replace")
                    return Page(url, response.status_code, text), None
                finally:
                    response.close()
        except (httpx2.HTTPError, httpx2.InvalidURL, LookupError):
            return Page(url, problem="unreachable"), None
        finally:
            self._last[host] = self._monotonic()

    def _pause(self, host: str) -> None:
        last = self._last.get(host)
        if last is not None:
            wait = HOST_PAUSE - (self._monotonic() - last)
            if wait > 0:
                self._sleep(wait)


class Robots:
    """The rules of robots.txt for this client: the longest matching path wins, `allow` wins a tie."""

    def __init__(self, text: str) -> None:
        groups: list[tuple[list[str], list[tuple[bool, str]]]] = []
        open_agents = False
        for line in text.splitlines():
            key, colon, value = line.partition("#")[0].partition(":")
            key, value = key.strip().lower(), value.strip()
            if not colon:
                continue
            if key == "user-agent":
                if not open_agents:
                    groups.append(([], []))
                groups[-1][0].append(value.lower())
                open_agents = True
            elif key in ("allow", "disallow"):
                open_agents = False
                if groups and value:
                    groups[-1][1].append((key == "allow", value))
        own = [rules for agents, rules in groups if ROBOTS_NAME in agents]
        chosen = own or [rules for agents, rules in groups if "*" in agents]
        self._rules = [rule for rules in chosen for rule in rules]

    def allows(self, target: str) -> bool:
        best = (-1, True)
        for allowed, pattern in self._rules:
            if _robots_match(pattern, target):
                best = max(best, (len(pattern), allowed))
        return best[1]


def resolve_host(host: str) -> list[str]:
    return sorted({entry[4][0] for entry in socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)})


def is_public(address: str) -> bool:
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return False
    return ip.is_global and not ip.is_multicast


def _split(url: str):
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return None
    if parts.scheme not in _PORTS or not parts.hostname or parts.username is not None or parts.password is not None:
        return None
    return parts if port in (None, _PORTS[parts.scheme]) else None


def _robots_match(pattern: str, target: str) -> bool:
    end = pattern.endswith("$")
    body = ".*".join(re.escape(part) for part in (pattern[:-1] if end else pattern).split("*"))
    return re.match(body + ("$" if end else ""), target) is not None
