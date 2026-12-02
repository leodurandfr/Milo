"""How the radio connects to each Infomaniak stream host.

Infomaniak's AIS9 server (Nova) goes by the agent, its IcecastSC server
(Generations) by the `IcecastId` cookie it hands out (measured 2026-12-02).
`StreamAccess` asks a host once what it is, keeps that and the cookie across
restarts, and asks again - sending the cookie - as the cookie nears its expiry
or the host's answer grows old. The host's answer is faked (the outside
world); what is asserted is what the radio asked and how it connects.
"""
import time

import pytest

from backend.sources.radio.stream_access import Access, StreamAccess, parse_set_cookie
from backend.sources.radio.stream_agent import SPLICE_FREE_AGENT

GENERATIONS = "http://gene-wr05.ice.infomaniak.ch/gene-wr05.mp3"
NOVA = "https://nova-odn.ice.infomaniak.ch/nova-odn-256.aac"
DAY = 86400


class Host:
    """A host's answers to the radio's asks, and the cookies it was sent."""

    def __init__(self, lines):
        self.lines = lines
        self.asks = []

    async def __call__(self, url, agent, cookie):
        self.asks.append(cookie)
        return list(self.lines)


def handed_out(value: str, expires_in_s: float) -> str:
    expires = time.strftime("%a, %d %b %Y %H:%M:%S GMT", time.gmtime(time.time() + expires_in_s))
    return f"IcecastId={value}; Expires={expires}; Domain=infomaniak.ch; Path=/"


class TestParseSetCookie:
    def test_the_cookie_and_its_expiry(self):
        line = "IcecastId=1796228126-749988762; Expires=Fri, 01 Jan 2027 16:15:26 GMT; Domain=infomaniak.ch; Path=/"

        value, expires = parse_set_cookie([line], now=0)

        assert value == "IcecastId=1796228126-749988762"
        assert time.gmtime(expires)[:6] == (2027, 1, 1, 16, 15, 26)

    def test_another_cookie_is_not_it(self):
        """AIS9's session cookie is new at every connection: keeping it buys nothing."""
        assert parse_set_cookie(["AISSessionId=6ae5_2826429; Path=/"], now=0) is None

    def test_max_age_counts_from_now(self):
        assert parse_set_cookie(["IcecastId=1-2; Max-Age=60"], now=1000) == ("IcecastId=1-2", 1060)

    def test_no_expiry_is_trusted_for_a_day_only(self):
        assert parse_set_cookie(["IcecastId=1-2"], now=1000) == ("IcecastId=1-2", 1000 + DAY)


class TestKeeping:
    async def test_hosts_and_cookie_outlive_a_restart(self):
        cookie_host = Host([handed_out("1-2", 30 * DAY)])
        access = StreamAccess(fetch=cookie_host)
        await access.access_for(GENERATIONS)
        access._fetch = Host([])
        await access.access_for(NOVA)
        await access.flush()

        after_restart = StreamAccess(fetch=Host([]))
        await after_restart.load()

        assert after_restart.known(GENERATIONS) == Access(agent=None, cookie="IcecastId=1-2")
        assert after_restart.known(NOVA) == Access(agent=SPLICE_FREE_AGENT)
        assert await after_restart.access_for(GENERATIONS) == Access(cookie="IcecastId=1-2")
        assert after_restart._fetch.asks == []

    async def test_near_its_expiry_the_cookie_is_asked_again_sending_it(self):
        """Sent back, the cookie is a known listener's: the refresh starts no
        intro, and the server's answer extends it."""
        host = Host([handed_out("1-2", 3 * DAY)])
        access = StreamAccess(fetch=host)
        await access.access_for(GENERATIONS)
        host.lines = [handed_out("1-2", 30 * DAY)]

        assert (await access.access_for(GENERATIONS)).cookie == "IcecastId=1-2"
        assert await access.access_for(GENERATIONS) == Access(cookie="IcecastId=1-2")

        assert host.asks == [None, "IcecastId=1-2"]

    async def test_a_host_is_asked_again_after_a_month(self, monkeypatch):
        """A host can move from one server to the other."""
        host = Host([])
        access = StreamAccess(fetch=host)
        await access.access_for(NOVA)
        now = time.time()
        monkeypatch.setattr("backend.sources.radio.stream_access.time.time",
                            lambda: now + StreamAccess.HOST_RECHECK_S + 1)
        host.lines = [handed_out("1-2", 400 * DAY)]

        assert await access.access_for(NOVA) == Access(cookie="IcecastId=1-2")
        assert len(host.asks) == 2

    async def test_an_expired_cookie_is_never_sent(self):
        access = StreamAccess(fetch=Host([handed_out("1-2", -60)]))

        await access.access_for(GENERATIONS)

        assert access.known(GENERATIONS) == Access(agent=SPLICE_FREE_AGENT)

    async def test_a_station_elsewhere_gets_neither(self):
        host = Host([handed_out("1-2", 30 * DAY)])
        access = StreamAccess(fetch=host)

        assert await access.access_for("https://ice2.somafm.com/groovesalad-128-mp3") == Access()
        assert host.asks == []

    @pytest.mark.parametrize("content", ["{not json", "[]", '{"cookies": 3, "hosts": []}'])
    async def test_an_unreadable_file_starts_empty(self, content):
        StreamAccess.PATH.write_text(content)
        access = StreamAccess(fetch=Host([handed_out("1-2", 30 * DAY)]))

        await access.load()

        assert access.known(GENERATIONS) == Access(agent=SPLICE_FREE_AGENT)
        assert await access.access_for(GENERATIONS) == Access(cookie="IcecastId=1-2")
