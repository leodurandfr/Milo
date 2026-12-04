# backend/sources/radio/stream_access.py
"""
How the radio connects to a station on a host that plays an intro or an ad to
a listener it does not know: which User-Agent, which listener cookie.

Infomaniak runs two streaming servers under one domain, and they go by
different things (measured 2026-12-02, each connection judged by the stream's
own metadata - IcecastSC runs its intro under `StreamTitle=''`, about 20 s,
checked against the audio; AIS9 announces its ad, `insertionType='preroll'`):

* **AIS9** (Nova) goes by the agent: `curl/` got the live stream 24 times out
  of 24, `libmpv` the ad every time (`stream_agent.py`). It hands out only a
  session cookie, new at every connection, that changes nothing.
* **IcecastSC** (Generations, Radio Meuh) plays its intro (~20 s; ~30 s on
  Meuh about half the time) to a listener it does not remember, and
  remembers one for 5-10 minutes only: by its listener cookie (`IcecastId`,
  30 days, domain infomaniak.ch) when the connection sends one, by the
  address and the agent when it sends none. Sent back from the unit's own
  mpv under mpv's own agent, a cookie it issued got the live stream 28 times
  out of 28 in tunes minutes apart (2026-12-02); under `curl/8.7.1` fresh
  cookies got the intro 19 times out of 21. A cookie it did not issue is
  refused. The overnight ladder of 2026-12-03 (each connection as the radio
  sends it, heard 35 s) bounds the memory: 5 min after the last connection,
  the live stream; after 10, 20, 40, 80, 160 and 320 min, the intro on the
  first connection and the live stream on the next, 3 s later. Over 24 h on
  2026-12-03/04, 38 pairs of connections 3 s apart after 10-60 min of
  silence, each sent at random as mpv with the unit's cookie, as mpv with
  none, or as an agent never sent before: the first opened on the intro 33
  times out of 38 whatever it sent (9 of 11, 12 of 14, 12 of 13 - the five
  live ones fell in all three alike); the second got the live stream 10
  times out of 10 when it sent what the first had (the same cookie, or
  mpv's agent with no cookie after mpv's), and the intro 28 times out of 28
  otherwise (a cookie the first had not sent, or another agent). Only an
  intro heard to its end is remembered: one cut at 16 and 17 s (2026-12-02)
  played again at the next tune.

So nothing spares the intro to the first tune after a silence of 10 minutes
or more - not the cookie, not the agent - and that tune plays it once. A
tune within 5 minutes of the last (a stop and its resume, a station and
back) opens on the live programme. The cookie holds that memory on the
unit's cookie; mpv's agent with no cookie held it as well, on the address.
Spending the intro on a silent connection before the tune would play its
20-30 s as silence (the server sends ~8 s at once, then in real time), and
keeping the unit known by connecting every few minutes would count it as a
listener around the clock: neither is done.

The server is told apart by asking: the first time a host under the domain is
tuned, Milō asks it for its answer's headers and closes the connection before
any audio, as `curl/` (which AIS9 plays no ad to) and sending the cookie it
holds. A host that hands out `IcecastId` is IcecastSC: it is tuned under mpv's
own agent with the cookie. One that does not is AIS9: under `curl/`, no
cookie. What each host is, and the cookie, are kept; a host is asked again
after 30 days, and the cookie a week before it expires, sending it. Before
any cookie is held, that first ask is an intro started for nobody, once.

A host that cannot be asked is tuned as AIS9 is: `curl/`, which is what every
Infomaniak station was tuned under before.

A disposable derived cache (`shared/cache_file.py`): no `schema_version`, safe
to delete (the next tune asks again). The cookie identifies this unit to
Infomaniak, so it is never logged.
"""
import asyncio
import logging
import time
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Awaitable, Callable, Dict, List, Optional, Tuple
from urllib.parse import urlparse

import aiohttp

from backend.config.constants import RADIO_STREAM_ACCESS_FILE
from backend.shared.cache_file import CacheFile
from backend.sources.radio.stream_agent import SPLICE_FREE_AGENT, agent_for, splicing_domain

logger = logging.getLogger("source.radio.stream_access")

# The one cookie measured to matter.
COOKIE_NAME = "IcecastId"

# A host's kind, as its answer showed it.
COOKIE_SERVER = "cookie"        # hands out IcecastId (IcecastSC)
AGENT_SERVER = "agent"          # hands out none (AIS9)

# The headers a stream answers before its audio: Set-Cookie lines.
Fetch = Callable[[str, Optional[str], Optional[str]], Awaitable[List[str]]]


@dataclass(frozen=True)
class Access:
    """What a connection to a station carries: None is the player's own."""
    agent: Optional[str] = None
    cookie: Optional[str] = None


def default_access(url: str) -> Access:
    """Without asking anything: the agent `stream_agent` names, no cookie."""
    return Access(agent=agent_for(url))


async def fetch_set_cookies(url: str, agent: Optional[str], cookie: Optional[str]) -> List[str]:
    """Connect to `url` as the radio would, read the answer's headers, close.

    The body (the audio) is never read: leaving the response closes the
    connection."""
    headers = {"Icy-MetaData": "1"}
    if agent is not None:
        headers["User-Agent"] = agent
    if cookie is not None:
        headers["Cookie"] = cookie
    async with aiohttp.ClientSession(
        cookie_jar=aiohttp.DummyCookieJar(),
        timeout=aiohttp.ClientTimeout(total=StreamAccess.FETCH_TIMEOUT_S),
    ) as session:
        async with session.get(url, headers=headers) as response:
            return response.headers.getall("Set-Cookie", [])


def parse_set_cookie(lines: List[str], now: float) -> Optional[Tuple[str, float]]:
    """`IcecastId=…` and when it expires, from a response's Set-Cookie lines.

    No `Expires` (or `Max-Age`) reads as a day: the cookie is asked for again
    rather than trusted for a month."""
    for line in lines:
        parts = [part.strip() for part in line.split(";")]
        name, _, value = parts[0].partition("=")
        if name.strip() != COOKIE_NAME or not value.strip():
            continue
        expires = now + 86400
        for attribute in parts[1:]:
            key, _, raw = attribute.partition("=")
            key = key.strip().lower()
            try:
                if key == "max-age":
                    expires = now + int(raw)
                    break
                if key == "expires":
                    expires = parsedate_to_datetime(raw.strip()).timestamp()
            except (TypeError, ValueError):
                continue
        return f"{COOKIE_NAME}={value.strip()}", expires
    return None


def _host(url: str) -> str:
    return (urlparse(url).hostname or "").lower().rstrip(".")


class StreamAccess:
    """Each host's kind and each domain's listener cookie, kept across restarts."""

    PATH: Path = RADIO_STREAM_ACCESS_FILE
    FETCH_TIMEOUT_S = 3.0
    # The cookie is asked for again this long before it expires, sending it.
    REFRESH_BEFORE_S = 7 * 86400
    # A host's kind is asked again after this.
    HOST_RECHECK_S = 30 * 86400
    # After a failed ask, the domain's hosts are not asked for this long (in memory).
    RETRY_AFTER_FAILURE_S = 600

    def __init__(self, fetch: Fetch = fetch_set_cookies) -> None:
        self._fetch = fetch
        # Domain -> (the cookie, when it expires, wall clock).
        self._cookies: Dict[str, Tuple[str, float]] = {}
        # Host -> (its kind, when it was asked, wall clock).
        self._hosts: Dict[str, Tuple[str, float]] = {}
        self._failed_until: Dict[str, float] = {}   # domain -> monotonic
        self._lock = asyncio.Lock()
        self._file = CacheFile(lambda: self.PATH, self._payload, logger, "radio_stream_access")

    async def load(self) -> None:
        data = await self._file.read() or {}
        cookies, hosts = data.get("cookies"), data.get("hosts")
        self._cookies = {
            domain: (entry["value"], float(entry["expires"]))
            for domain, entry in (cookies if isinstance(cookies, dict) else {}).items()
            if isinstance(entry, dict) and isinstance(entry.get("value"), str)
            and isinstance(entry.get("expires"), (int, float))
        }
        self._hosts = {
            host: (entry["kind"], float(entry["asked"]))
            for host, entry in (hosts if isinstance(hosts, dict) else {}).items()
            if isinstance(entry, dict) and entry.get("kind") in (COOKIE_SERVER, AGENT_SERVER)
            and isinstance(entry.get("asked"), (int, float))
        }

    def known(self, url: str) -> Access:
        """The access for `url` from what is held, asking nothing (the Shazam
        captures: the tune before them asked)."""
        domain = splicing_domain(url)
        if domain is None:
            return Access()
        kind = self._hosts.get(_host(url), (None, 0.0))[0]
        cookie = self._held_cookie(domain)
        if kind == COOKIE_SERVER and cookie is not None:
            return Access(agent=None, cookie=cookie)
        return Access(agent=SPLICE_FREE_AGENT)

    async def access_for(self, url: str) -> Access:
        """The access to tune `url` with, asking the host first when its kind
        is not known (or due a recheck) or its cookie nears its expiry."""
        domain = splicing_domain(url)
        if domain is None:
            return Access()
        async with self._lock:
            if not self._due(url, domain):
                return self.known(url)
            if time.monotonic() < self._failed_until.get(domain, float("-inf")):
                return self.known(url)
            await self._ask(url, domain)
            return self.known(url)

    def _held_cookie(self, domain: str) -> Optional[str]:
        held = self._cookies.get(domain)
        return held[0] if held is not None and held[1] > time.time() else None

    def _due(self, url: str, domain: str) -> bool:
        now = time.time()
        kind, asked = self._hosts.get(_host(url), (None, float("-inf")))
        if kind is None or now - asked >= self.HOST_RECHECK_S:
            return True
        if kind == COOKIE_SERVER:
            held = self._cookies.get(domain)
            return held is None or held[1] - now <= self.REFRESH_BEFORE_S
        return False

    async def _ask(self, url: str, domain: str) -> None:
        host = _host(url)
        held = self._held_cookie(domain)
        try:
            lines = await self._fetch(url, SPLICE_FREE_AGENT, held)
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as e:
            self._failed_until[domain] = time.monotonic() + self.RETRY_AFTER_FAILURE_S
            logger.warning(
                f"{host} could not be asked how it knows its listeners ({type(e).__name__}): "
                f"its stations tune as before for {self.RETRY_AFTER_FAILURE_S // 60} min, "
                f"and may open on an intro"
            )
            return
        now = time.time()
        parsed = parse_set_cookie(lines, now)
        if parsed is None:
            self._hosts[host] = (AGENT_SERVER, now)
            logger.info(f"{host} hands out no {COOKIE_NAME} cookie: tuned as {SPLICE_FREE_AGENT}")
        else:
            self._hosts[host] = (COOKIE_SERVER, now)
            if held != parsed[0]:
                logger.info(
                    f"Listener cookie from {domain} (via {host}), valid until "
                    f"{time.strftime('%Y-%m-%d', time.localtime(parsed[1]))}"
                )
            self._cookies[domain] = parsed
        self._file.schedule_write()

    async def flush(self) -> None:
        await self._file.flush()

    async def cleanup(self) -> None:
        await self._file.cleanup()

    def _payload(self):
        return {
            "cookies": {d: {"value": v, "expires": e} for d, (v, e) in self._cookies.items()},
            "hosts": {h: {"kind": k, "asked": a} for h, (k, a) in self._hosts.items()},
        }
