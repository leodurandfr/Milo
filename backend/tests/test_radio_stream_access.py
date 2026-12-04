"""How the radio connects to each Infomaniak stream host.

Infomaniak's AIS9 server (Nova) plays no ad to `curl/`; its IcecastSC server
(Generations, Meuh) remembers a listener for minutes by the address and the
agent, and is the one that hands out an `IcecastId` cookie (measured
2026-12-02 to 2026-12-04). `StreamAccess` asks a host once which it is, keeps
that across restarts, and asks again as the answer grows old. The host's
answer is faked (the outside world); what is asserted is what the radio asked
and the agent it connects with.
"""
import time

import pytest

from backend.sources.radio.stream_access import (
    PLAYER_AGENT,
    Access,
    StreamAccess,
    hands_out_listener_cookie,
)
from backend.sources.radio.stream_agent import SPLICE_FREE_AGENT

GENERATIONS = "http://gene-wr05.ice.infomaniak.ch/gene-wr05.mp3"
NOVA = "https://nova-odn.ice.infomaniak.ch/nova-odn-256.aac"
ICECAST_ID = "IcecastId=1796228126-749988762; Expires=Fri, 01 Jan 2027 16:15:26 GMT; Domain=infomaniak.ch; Path=/"


class Host:
    """A host's answers to the radio's asks, and the agents it was asked under."""

    def __init__(self, lines):
        self.lines = lines
        self.asks = []

    async def __call__(self, url, agent):
        self.asks.append(agent)
        return list(self.lines)


class TestTellingTheServersApart:
    def test_icecastsc_hands_out_its_listener_cookie(self):
        assert hands_out_listener_cookie(["Other=1; Path=/", ICECAST_ID])

    def test_ais9s_session_cookie_is_not_it(self):
        assert not hands_out_listener_cookie(["AISSessionId=6ae5_2826429; Path=/"])

    def test_an_empty_value_is_not_it(self):
        assert not hands_out_listener_cookie(["IcecastId=; Path=/"])


class TestKeeping:
    async def test_hosts_outlive_a_restart(self):
        access = StreamAccess(fetch=Host([ICECAST_ID]))
        await access.access_for(GENERATIONS)
        access._fetch = Host([])
        await access.access_for(NOVA)
        await access.flush()

        after_restart = StreamAccess(fetch=Host([]))
        await after_restart.load()

        assert after_restart.known(GENERATIONS) == Access(agent=PLAYER_AGENT)
        assert after_restart.known(NOVA) == Access(agent=SPLICE_FREE_AGENT)
        assert await after_restart.access_for(GENERATIONS) == Access(agent=PLAYER_AGENT)
        assert after_restart._fetch.asks == []

    async def test_the_ask_is_sent_under_the_splice_free_agent(self):
        """Never the agent IcecastSC is tuned under: the ask, closed before
        its intro ends, must not be the listener the tune is remembered as."""
        host = Host([ICECAST_ID])

        await StreamAccess(fetch=host).access_for(GENERATIONS)

        assert host.asks == [SPLICE_FREE_AGENT]

    async def test_a_host_is_asked_again_after_a_month(self, monkeypatch):
        """A host can move from one server to the other."""
        host = Host([])
        access = StreamAccess(fetch=host)
        await access.access_for(NOVA)
        now = time.time()
        monkeypatch.setattr("backend.sources.radio.stream_access.time.time",
                            lambda: now + StreamAccess.HOST_RECHECK_S + 1)
        host.lines = [ICECAST_ID]

        assert await access.access_for(NOVA) == Access(agent=PLAYER_AGENT)
        assert len(host.asks) == 2

    async def test_a_station_elsewhere_is_never_asked(self):
        host = Host([ICECAST_ID])
        access = StreamAccess(fetch=host)

        assert await access.access_for("https://ice2.somafm.com/groovesalad-128-mp3") == Access()
        assert host.asks == []

    @pytest.mark.parametrize("content", [
        "{not json", "[]", '{"hosts": []}',
        '{"hosts": {"gene-wr05.ice.infomaniak.ch": {"kind": "cookie", "asked": 1}}}',
    ])
    async def test_an_unreadable_file_or_entry_is_asked_again(self, content):
        """Including a kind this release does not name: asked, never guessed."""
        StreamAccess.PATH.write_text(content)
        access = StreamAccess(fetch=Host([ICECAST_ID]))

        await access.load()

        assert access.known(GENERATIONS) == Access(agent=SPLICE_FREE_AGENT)
        assert await access.access_for(GENERATIONS) == Access(agent=PLAYER_AGENT)
