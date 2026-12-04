# backend/sources/radio/stream_access.py
"""
How the radio connects to a station on a host that plays an intro or an ad to
a listener it does not know: which User-Agent.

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
  address and the agent when it sends none. The overnight ladder of
  2026-12-03 (each connection heard 35 s) bounds the memory: 5 min after the
  last connection, the live stream; after 10, 20, 40, 80, 160 and 320 min,
  the intro on the first connection and the live stream on the next, 3 s
  later. Over 24 h on 2026-12-03/04, 38 pairs of connections 3 s apart after
  10-60 min of silence, each sent at random as mpv with the unit's cookie,
  as mpv with none, or as an agent never sent before: the first opened on
  the intro 33 times out of 38 whatever it sent (9 of 11, 12 of 14, 12 of 13
  - the five live ones fell in all three alike); the second got the live
  stream 10 times out of 10 when it sent what the first had (the same
  cookie, or mpv's agent with no cookie after mpv's), and the intro 28 times
  out of 28 otherwise (a cookie the first had not sent, or another agent).
  Only an intro heard to its end is remembered: one cut at 16 and 17 s
  (2026-12-02) played again at the next tune.

So nothing spares the intro to the first tune after a silence of 10 minutes
or more - not a cookie, not the agent - and that tune plays it once. A tune
within 5 minutes of the last (a stop and its resume, a station and back)
opens on the live programme, remembered by the address and the agent. Until
2026-12-04 the radio kept the cookie and sent it back on every tune; mpv's
agent with no cookie was remembered as well, so the cookie is no longer kept
or sent. What the agent must be is the same on every connection to the
host: IcecastSC hosts are tuned as `libmpv` (mpv's own default, named so a
Shazam capture - ffmpeg, whose own is `Lavf/...` - is the same listener).
`curl/` will not do: on 2026-12-02 it got the intro 19 times out of 21, with
fresh cookies. Spending the intro on a silent connection before the tune
would play its 20-30 s as silence (the server sends ~8 s at once, then in
real time), and keeping the unit known by connecting every few minutes would
count it as a listener around the clock: neither is done.

The server is told apart by asking: the first time a host under the domain is
tuned, Milō asks it for its answer's headers as `curl/` (which AIS9 plays no
ad to) and closes the connection before any audio. A host that hands out
`IcecastId` is IcecastSC, tuned as `libmpv`; one that does not is AIS9, tuned
as `curl/`. What each host is is kept, and asked again after 30 days. The ask
is a connection under another agent than the tune's, closed before its
intro ends: it spares nothing and costs nothing to the tune that follows.

A host that cannot be asked is tuned as AIS9 is: `curl/`, which is what every
Infomaniak station was tuned under before.

A disposable derived cache (`shared/cache_file.py`): no `schema_version`, safe
to delete (the next tune asks again).
"""
import asyncio
import logging
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Awaitable, Callable, Dict, List, Optional, Tuple
from urllib.parse import urlparse

import aiohttp

from backend.config.constants import RADIO_STREAM_ACCESS_FILE
from backend.shared.cache_file import CacheFile
from backend.sources.radio.stream_agent import SPLICE_FREE_AGENT, agent_for, splicing_domain

logger = logging.getLogger("source.radio.stream_access")

# The cookie only IcecastSC hands out: what tells the two servers apart.
COOKIE_NAME = "IcecastId"

# mpv's own default agent, sent by name so ffmpeg's captures send it too.
PLAYER_AGENT = "libmpv"

# A host's kind, as its answer showed it.
ICECASTSC = "icecastsc"     # hands out IcecastId: remembers address + agent
AIS9 = "ais9"               # hands out none: plays no ad to curl/

# The headers a stream answers before its audio: Set-Cookie lines.
Fetch = Callable[[str, str], Awaitable[List[str]]]


@dataclass(frozen=True)
class Access:
    """What a connection to a station carries: None is the player's own agent."""
    agent: Optional[str] = None


def default_access(url: str) -> Access:
    """Without asking anything: the agent `stream_agent` names."""
    return Access(agent=agent_for(url))


async def fetch_set_cookies(url: str, agent: str) -> List[str]:
    """Connect to `url` under `agent`, read the answer's headers, close.

    The body (the audio) is never read: leaving the response closes the
    connection."""
    headers = {"Icy-MetaData": "1", "User-Agent": agent}
    async with aiohttp.ClientSession(
        cookie_jar=aiohttp.DummyCookieJar(),
        timeout=aiohttp.ClientTimeout(total=StreamAccess.FETCH_TIMEOUT_S),
    ) as session:
        async with session.get(url, headers=headers) as response:
            return response.headers.getall("Set-Cookie", [])


def hands_out_listener_cookie(lines: List[str]) -> bool:
    """Whether a response's Set-Cookie lines carry IcecastSC's `IcecastId`."""
    for line in lines:
        name, _, value = line.split(";", 1)[0].partition("=")
        if name.strip() == COOKIE_NAME and value.strip():
            return True
    return False


def _host(url: str) -> str:
    return (urlparse(url).hostname or "").lower().rstrip(".")


class StreamAccess:
    """Each host's kind, kept across restarts."""

    PATH: Path = RADIO_STREAM_ACCESS_FILE
    FETCH_TIMEOUT_S = 3.0
    # A host's kind is asked again after this.
    HOST_RECHECK_S = 30 * 86400
    # After a failed ask, the domain's hosts are not asked for this long (in memory).
    RETRY_AFTER_FAILURE_S = 600

    def __init__(self, fetch: Fetch = fetch_set_cookies) -> None:
        self._fetch = fetch
        # Host -> (its kind, when it was asked, wall clock).
        self._hosts: Dict[str, Tuple[str, float]] = {}
        self._failed_until: Dict[str, float] = {}   # domain -> monotonic
        self._lock = asyncio.Lock()
        self._file = CacheFile(lambda: self.PATH, self._payload, logger, "radio_stream_access")

    async def load(self) -> None:
        data = await self._file.read() or {}
        hosts = data.get("hosts")
        self._hosts = {
            host: (entry["kind"], float(entry["asked"]))
            for host, entry in (hosts if isinstance(hosts, dict) else {}).items()
            if isinstance(entry, dict) and entry.get("kind") in (ICECASTSC, AIS9)
            and isinstance(entry.get("asked"), (int, float))
        }

    def known(self, url: str) -> Access:
        """The access for `url` from what is held, asking nothing (the Shazam
        captures: the tune before them asked)."""
        if splicing_domain(url) is None:
            return Access()
        kind = self._hosts.get(_host(url), (None, 0.0))[0]
        return Access(agent=PLAYER_AGENT if kind == ICECASTSC else SPLICE_FREE_AGENT)

    async def access_for(self, url: str) -> Access:
        """The access to tune `url` with, asking the host first when its kind
        is not known or due a recheck."""
        domain = splicing_domain(url)
        if domain is None:
            return Access()
        async with self._lock:
            if not self._due(url):
                return self.known(url)
            if time.monotonic() < self._failed_until.get(domain, float("-inf")):
                return self.known(url)
            await self._ask(url, domain)
            return self.known(url)

    def _due(self, url: str) -> bool:
        kind, asked = self._hosts.get(_host(url), (None, float("-inf")))
        return kind is None or time.time() - asked >= self.HOST_RECHECK_S

    async def _ask(self, url: str, domain: str) -> None:
        host = _host(url)
        try:
            lines = await self._fetch(url, SPLICE_FREE_AGENT)
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as e:
            self._failed_until[domain] = time.monotonic() + self.RETRY_AFTER_FAILURE_S
            logger.warning(
                f"{host} could not be asked which server it is ({type(e).__name__}): "
                f"its stations tune as {SPLICE_FREE_AGENT} for {self.RETRY_AFTER_FAILURE_S // 60} min, "
                f"and may open on an intro"
            )
            return
        if hands_out_listener_cookie(lines):
            self._hosts[host] = (ICECASTSC, time.time())
            logger.info(f"{host} hands out {COOKIE_NAME} (IcecastSC): tuned as {PLAYER_AGENT}")
        else:
            self._hosts[host] = (AIS9, time.time())
            logger.info(f"{host} hands out no {COOKIE_NAME} (AIS9): tuned as {SPLICE_FREE_AGENT}")
        self._file.schedule_write()

    async def flush(self) -> None:
        await self._file.flush()

    async def cleanup(self) -> None:
        await self._file.cleanup()

    def _payload(self):
        return {"hosts": {h: {"kind": k, "asked": a} for h, (k, a) in self._hosts.items()}}
