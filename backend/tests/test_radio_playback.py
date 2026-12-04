# backend/tests/test_radio_playback.py
"""`play_station` — the path every "play this station" takes — and what stops it.

`POST /api/radio/play` is pinned by `tests/contracts/milo_mac_contract.json`
(`MiloAPIService.playRadioStation`), so this is a surface with two consumers
besides the web UI. Also covers `on_shazam_setting_changed`, the live half of
`PUT /api/settings/radio-settings`.

Each scenario drives the outside world only (mpv simulated, the station store
and the directory faked, a real state machine) and reads what the clients read:
the command's answer, the state's `session`/`details`, the `source/error` banners,
and what mpv was told to load.
"""
import asyncio
from unittest.mock import AsyncMock, Mock

import pytest

from backend.tests.golden.harness import settle
from backend.tests.golden.test_wire_radio import FIP, NOVA
from backend.sources.radio.stream_access import PLAYER_AGENT
from backend.sources.radio.stream_agent import SPLICE_FREE_AGENT, agent_for
from backend.tests.radio_world import RadioWorld

# A station from a search: not a favorite, carried in the request body.
STATION = {"id": "s1", "name": "Jazz Radio", "url": "http://stream.example/jazz.mp3"}


@pytest.fixture
def radio(monkeypatch):
    return RadioWorld(monkeypatch)


def play(station_id: str, station=None) -> dict:
    data = {"station_id": station_id}
    if station is not None:
        data["station"] = station
    return data


class TestResolutionChain:
    """Three rungs, in order: local favorite → the body the caller sent → the
    directory. The order is what keeps a favorite the user renamed (or gave a
    stream URL that works from this LAN) from being silently replaced by the
    directory's copy on every play."""

    async def test_a_favorite_is_read_from_local_data_and_the_directory_is_not_asked(
        self, radio
    ):
        local = {"id": "s1", "name": "Jazz (renamed)", "url": "http://local/jazz"}
        radio.favorites(local)
        await radio.select()

        result = await radio.command("play_station", play("s1", STATION))

        assert result["success"] is True
        assert radio.loads()[-1][1] == "http://local/jazz"
        assert radio.details()["station"]["name"] == "Jazz (renamed)"
        radio.api.get_station_by_id.assert_not_awaited()

    async def test_the_body_the_caller_sent_is_used_before_the_directory(self, radio):
        await radio.select()

        result = await radio.command("play_station", play("s1", STATION))

        assert result["success"] is True
        assert radio.loads()[-1][1] == STATION["url"]
        radio.api.get_station_by_id.assert_not_awaited()

    async def test_a_favorite_with_no_local_record_falls_through_to_the_body(self, radio):
        """`is_favorite` and "we hold its record" are two different questions."""
        radio.data.is_favorite = Mock(return_value=True)
        radio.data.get_local_station = Mock(return_value=None)
        await radio.select()

        result = await radio.command("play_station", play("s1", STATION))

        assert result["success"] is True
        assert radio.loads()[-1][1] == STATION["url"]

    async def test_a_bare_id_is_resolved_through_the_directory(self, radio):
        radio.api.get_station_by_id = AsyncMock(return_value=STATION)
        await radio.select()

        result = await radio.command("play_station", play("s1"))

        assert result["success"] is True
        radio.api.get_station_by_id.assert_awaited_once_with("s1")
        assert radio.loads()[-1][1] == STATION["url"]

    async def test_a_station_no_rung_resolves_is_refused_before_mpv_is_touched(
        self, radio
    ):
        """Handing mpv a `None` URL is a load that can only fail later; refusing
        here names the failure straight away, and leaves no spinner up."""
        await radio.select()

        result = await radio.command("play_station", play("ghost"))

        assert result["success"] is False
        assert "ghost" in result["error"]
        assert radio.loads() == []
        assert not radio.active()
        assert not radio.buffering()

    async def test_a_directory_that_fails_is_reported_and_leaves_no_spinner(self, radio):
        """The one arm that catches the unexpected: the directory lookup
        raising. The answer names the failure, the banner says playback
        failed, and nothing is left loading."""
        radio.api.get_station_by_id = AsyncMock(side_effect=RuntimeError("directory down"))
        await radio.select()

        result = await radio.command("play_station", play("s1"))

        assert result["success"] is False
        assert "directory down" in result["error"]
        assert radio.errors() == ["playback_failed"]
        assert radio.loads() == []
        assert not radio.buffering()

    async def test_the_click_counter_does_not_stand_between_the_tap_and_the_sound(
        self, radio
    ):
        """radio-browser's ranking counter is best effort: awaited inline, a
        slow directory would hold the load of every station behind it."""
        counted = asyncio.Event()
        held = asyncio.Event()

        async def slow_count(station_id):
            counted.set()
            await held.wait()

        radio.api.increment_station_clicks = AsyncMock(side_effect=slow_count)
        await radio.select()

        tapped = asyncio.create_task(radio.source.command("play_station", play("s1", STATION)))
        await settle()

        assert counted.is_set()
        assert tapped.done() and tapped.result()["success"] is True
        assert radio.loads()[-1][1] == STATION["url"]
        held.set()
        await settle()


class TestSwitchingStations:
    """What the station being left must not leak onto the one being tuned."""

    async def test_the_previous_stations_recognition_loop_is_stopped(self, radio):
        """Shazam holds the *previous* stream URL and its own timer. Left
        running, it keeps pushing the old station's titles onto the new one."""
        await radio.select()
        await radio.tune(NOVA)                 # no in-band titles
        await radio.tick(8)                    # past the in-band grace
        assert radio.shazam_running()

        await radio.tune(FIP)

        assert not radio.shazam_running()

    async def test_the_new_stream_replaces_the_old_one_in_mpv(self, radio):
        """One stream at a time: the load replaces the playing entry rather
        than queueing beside it (two overlapping streams on a slow switch),
        and the old entry's end does not end the new session."""
        await radio.select()
        await radio.tune(NOVA)

        await radio.tune(FIP)

        assert radio.loads()[-1][2] == "replace"
        assert [entry.url for entry in radio.mpv.playlist] == [FIP["url"]]
        assert radio.active()
        assert radio.station() == "fip"
        assert radio.playing()
        assert radio.errors() == []

    async def test_the_in_band_state_of_the_previous_station_is_not_inherited(self, radio):
        """A station that named its tracks in-band suppresses the Shazam
        fallback; carried over, that suppression leaves the next station — one
        that carries no titles — with no title source at all, and its old
        title on screen."""
        radio.stream_title("Gil Evans - Snibor")
        await radio.select()
        await radio.tune(FIP)
        await radio.tick(4)
        assert radio.track_title() == "Snibor"

        radio.stream_title(None)
        await radio.tune(NOVA)
        assert radio.track_title() is None
        await radio.tick(8)

        assert radio.shazam_running()

    async def test_the_spinner_is_up_the_moment_the_station_is_tapped(self, monkeypatch):
        """A station can take seconds to open; the card must show it is
        loading from the tap, not only once the sound starts."""
        radio = RadioWorld(monkeypatch, clock=True)
        await radio.select()

        await radio.tune(FIP)

        assert radio.active()
        assert radio.station() == "fip"
        assert radio.phase() == "loading"


class TestStationAgent:
    """The agent a tune connects with. A station on a host measured to splice
    an ad over a player's first seconds (Infomaniak) loads with the agent
    `stream_agent.agent_for` names; every other station on mpv's own default.
    One agent for all was measured to cost the stations that refuse it
    (SomaFM answers `curl/` with a 403)."""

    INFOMANIAK = {**NOVA, "id": "nova-odn", "url": "https://nova-odn.ice.infomaniak.ch/nova-odn-256.aac"}

    async def test_a_splicing_host_is_loaded_with_the_splice_free_agent(self, radio):
        agent = agent_for(self.INFOMANIAK["url"])
        assert agent is not None, "the fixture must name a host stream_agent knows"
        radio.favorites(FIP, self.INFOMANIAK)
        await radio.select()

        await radio.tune(self.INFOMANIAK)

        assert radio.mpv.current.url == self.INFOMANIAK["url"]
        assert radio.mpv.current.options.get("user-agent") == agent

    async def test_the_next_station_is_back_on_mpvs_default(self, radio):
        """The agent is the entry's, not mpv's: the station tuned next, on a
        host that may refuse it, must not inherit it."""
        radio.favorites(FIP, self.INFOMANIAK)
        await radio.select()
        await radio.tune(self.INFOMANIAK)
        assert "user-agent" in radio.mpv.current.options

        await radio.tune(FIP)

        assert radio.mpv.current.url == FIP["url"]

        assert "user-agent" not in radio.mpv.current.options


class TestStreamAccess:
    """Infomaniak's two servers go by different things: AIS9 (Nova) plays no
    ad to `curl/` (measured 2026-12-02), IcecastSC (Generations, Meuh) plays
    its intro to a listener it has not heard within 5-10 minutes and
    remembers one by the address and the agent (measured over 24 h,
    2026-12-03/04) - so a tune within minutes of the last opens live only
    under the agent the last one sent, and `curl/` mostly got the intro. The
    radio asks each new host once which server it is (by whether it hands
    out `IcecastId`), keeps that, and tunes it its way; a station elsewhere
    is never asked, and no cookie is ever sent."""

    GENERATIONS = {
        **FIP, "id": "gene-funk", "name": "Generations Funk",
        "url": "http://gene-wr05.ice.infomaniak.ch/gene-wr05.mp3",
    }
    GENERATIONS_RAP = {
        **FIP, "id": "gene-rap", "name": "Generations Rap",
        "url": "http://generationfm-rap.ice.infomaniak.ch/generationfm-rap-high.mp3",
    }
    NOVA_AIS9 = {**NOVA, "id": "nova-odn", "url": "https://nova-odn.ice.infomaniak.ch/nova-odn-256.aac"}
    HANDED_OUT = [
        "IcecastId=1796228126-749988762; Expires=Fri, 01 Jan 2099 16:15:26 GMT; Domain=infomaniak.ch; Path=/",
    ]

    async def test_an_icecastsc_host_is_tuned_under_the_players_agent(self, radio):
        """Named, not left to mpv's default: the Shazam captures (ffmpeg)
        must send the same one to be the same listener."""
        radio.set_cookie_lines = self.HANDED_OUT
        radio.favorites(FIP, self.GENERATIONS)
        await radio.select()

        await radio.tune(self.GENERATIONS)

        assert radio.mpv.current.options == {"user-agent": PLAYER_AGENT}

    async def test_each_new_host_is_asked_once(self, radio):
        """Asked as `curl/`, an agent the tune does not send: the ask is not
        the listener the server remembers."""
        radio.set_cookie_lines = self.HANDED_OUT
        radio.favorites(FIP, self.GENERATIONS, self.GENERATIONS_RAP)
        await radio.select()

        await radio.tune(self.GENERATIONS)
        await radio.tune(self.GENERATIONS_RAP)
        await radio.tune(self.GENERATIONS)
        await radio.tune(self.GENERATIONS_RAP)

        assert radio.mpv.current.options == {"user-agent": PLAYER_AGENT}
        assert radio.host_asks == [
            (self.GENERATIONS["url"], SPLICE_FREE_AGENT),
            (self.GENERATIONS_RAP["url"], SPLICE_FREE_AGENT),
        ]

    async def test_a_host_that_hands_out_none_is_tuned_by_agent_and_asked_once(self, radio):
        """AIS9 hands out a session cookie that is not IcecastSC's."""
        radio.set_cookie_lines = ["AISSessionId=6ae5_2826429; Path=/"]
        radio.favorites(FIP, self.NOVA_AIS9)
        await radio.select()

        await radio.tune(self.NOVA_AIS9)
        await radio.tune(FIP)
        await radio.tune(self.NOVA_AIS9)

        assert radio.mpv.current.options == {"user-agent": SPLICE_FREE_AGENT}
        assert len(radio.host_asks) == 1

    async def test_a_station_elsewhere_is_never_asked_and_keeps_mpvs_default(self, radio):
        radio.set_cookie_lines = self.HANDED_OUT
        radio.favorites(FIP, self.GENERATIONS)
        await radio.select()
        await radio.tune(self.GENERATIONS)

        await radio.tune(FIP)

        assert "user-agent" not in radio.mpv.current.options
        assert len(radio.host_asks) == 1

    async def test_a_host_that_cannot_be_asked_is_tuned_as_before(self, radio):
        """The stream is reached by mpv anyway: an intro at worst, never a
        station that does not play, and no second wait at the next tune."""
        radio.host_ask_error = asyncio.TimeoutError()
        radio.favorites(FIP, self.GENERATIONS)
        await radio.select()

        await radio.tune(self.GENERATIONS)
        assert radio.mpv.current.url == self.GENERATIONS["url"]
        assert radio.mpv.current.options == {"user-agent": SPLICE_FREE_AGENT}
        await radio.tune(self.GENERATIONS)

        assert len(radio.host_asks) == 1

    async def test_each_tune_of_such_a_host_says_how_soon_a_title_came(self, radio, caplog):
        """The line that tells, over days, which tunes open on the intro: a
        title within a poll is the live programme, ~20 s is the intro."""
        radio.set_cookie_lines = self.HANDED_OUT
        radio.favorites(FIP, self.GENERATIONS)
        radio.stream_title("Back To Life - Soul II Soul")
        await radio.select()

        with caplog.at_level("INFO", logger="source.radio"):
            await radio.tune(self.GENERATIONS)
            await radio.tick(4)
            await radio.tune(FIP)
            await radio.tick(4)

        checks = [r.getMessage() for r in caplog.records if "Tune check" in r.getMessage()]
        assert checks == [
            f"Tune check: 'Generations Funk' on gene-wr05.ice.infomaniak.ch, agent={PLAYER_AGENT}: "
            "first title within 4 s of sound"
        ]

    async def test_a_tune_that_opened_on_the_intro_says_how_long_it_ran(self, radio, caplog):
        """Measured 2026-12-04: the line read the count of untitled polls after
        the first title had reset it, so a 24 s intro was reported as 4 s - the
        tune the line exists to catch looked like a live start."""
        radio.set_cookie_lines = self.HANDED_OUT
        radio.favorites(FIP, self.GENERATIONS)
        radio.stream_title(None)                    # the intro
        await radio.select()

        with caplog.at_level("INFO", logger="source.radio"):
            await radio.tune(self.GENERATIONS)
            await radio.tick(20)
            radio.stream_title("Back To Life - Soul II Soul")
            await radio.tick(4)

        checks = [r.getMessage() for r in caplog.records if "Tune check" in r.getMessage()]
        assert checks == [
            f"Tune check: 'Generations Funk' on gene-wr05.ice.infomaniak.ch, agent={PLAYER_AGENT}: "
            "first title within 24 s of sound"
        ]

    async def test_a_tune_left_before_its_first_title_says_so(self, radio, caplog):
        """The intro zapped: a station known to name its songs left before it
        named one. Without this line the tune that heard the intro leaves no
        trace at all."""
        radio.set_cookie_lines = self.HANDED_OUT
        radio.favorites(FIP, self.GENERATIONS)
        radio.stream_title("Back To Life - Soul II Soul")
        await radio.select()
        await radio.tune(self.GENERATIONS)
        await radio.tick(4)                         # learned: it names its songs
        radio.stream_title(None)                    # the intro
        caplog.clear()

        with caplog.at_level("INFO", logger="source.radio"):
            await radio.tune(self.GENERATIONS)
            await radio.tick(10)
            await radio.tune(FIP)

        checks = [r.getMessage() for r in caplog.records if "Tune check" in r.getMessage()]
        assert checks == [
            f"Tune check: 'Generations Funk' on gene-wr05.ice.infomaniak.ch, agent={PLAYER_AGENT}: "
            "no title in 10 s of sound, then left"
        ]

    async def test_a_station_that_names_nothing_writes_no_check(self, radio, caplog):
        """Nova names no song: \"no title\" would be every one of its tunes."""
        radio.favorites(FIP, self.NOVA_AIS9)
        await radio.select()

        with caplog.at_level("INFO", logger="source.radio"):
            await radio.tune(self.NOVA_AIS9)
            await radio.tick(10)
            await radio.tune(FIP)

        assert not [r for r in caplog.records if "Tune check" in r.getMessage()]


class TestStreamRefusedByMpv:
    """mpv answering no entry means it refused the load outright."""

    async def test_the_failure_is_named_and_the_station_is_kept(self, radio):
        """The answer and the banner name it at once; the station stays on
        the card, since a Retry is what the banner offers."""
        await radio.select()
        radio.mpv.accept = False

        result = await radio.command("play_station", play("s1", STATION))

        assert result["success"] is False
        assert result["error"] == "Unable to load stream: Jazz Radio"
        assert radio.errors() == ["stream_load_failed"]
        assert not radio.active()
        assert radio.station() == "s1"
        assert not radio.buffering()


class TestNowPlayingGates:
    """Which of the two title feeds a station may use.

    The per-station opt-out gates *both* in-band and Shazam (it means "show no
    track at all"); the Shazam fallback additionally needs the global toggle.
    Confusing the two shows a title on a station the user muted, or leaves the
    fallback dead on every station.
    """

    async def test_the_per_station_opt_out_hides_every_title(self, radio):
        radio.data.is_station_shazam_enabled = Mock(return_value=False)
        radio.stream_title("Some Artist - Some Song")
        await radio.select()

        await radio.tune(FIP)
        await radio.tick(16)

        radio.data.is_station_shazam_enabled.assert_called_with("fip")
        assert radio.track_title() is None
        assert not radio.shazam_running()

    async def test_the_fallback_starts_after_the_grace_when_both_gates_are_open(
        self, radio
    ):
        """Both sides of the edge: started at once, Shazam records every
        station that names its tracks in-band a few seconds later anyway;
        never started, stations with no in-band titles show none."""
        await radio.select()
        await radio.tune(NOVA)

        await radio.tick(7)
        assert not radio.shazam_running()
        await radio.tick(1)
        assert radio.shazam_running()

    async def test_the_global_toggle_alone_disarms_the_fallback_not_in_band(self, radio):
        """In-band needs neither toggle: a station naming its tracks keeps
        showing them with recognition off."""
        radio.shazam_enabled = False
        await radio.select()
        await radio.tune(NOVA)
        await radio.tick(16)
        assert not radio.shazam_running()

        radio.stream_title("Miles Davis - So What")
        await radio.tune(FIP)
        await radio.tick(4)
        assert radio.track_title() == "So What"


class TestStopPlayback:
    """`stop` must leave nothing running and still know what to re-tune."""

    async def test_stop_shuts_the_recognition_loop_down(self, radio):
        await radio.select()
        await radio.tune(NOVA)
        await radio.tick(8)
        assert radio.shazam_running()

        result = await radio.command("stop")

        assert result["success"] is True
        assert not radio.shazam_running()
        assert not radio.active()
        assert ("stop",) in radio.mpv.sent

    async def test_backend_teardown_closes_the_recognition_service(self, radio):
        """`shutdown()` ends the mailbox without running `_cleanup`. Radio
        playing at teardown otherwise leaves the loop running and the HTTP
        session shazamio 0.9 pools unclosed."""
        await radio.select()
        await radio.tune(NOVA)
        await radio.tick(8)
        shazam = radio.shazams[-1]
        assert shazam.is_running

        await radio.source.shutdown()

        assert getattr(shazam, "closed", False)
        assert not shazam.is_running

    async def test_every_recognition_service_spends_from_one_budget(self, radio):
        """Shazam throttles a unit, not a service: a budget rebuilt with each
        service (one per source start) would let a source switch or a
        multiroom toggle send a refused unit straight back to Shazam."""
        await radio.select()
        await radio.leave()
        await radio.select()

        first, second = radio.shazams
        assert first.quota is not None
        assert second.quota is first.quota

    async def test_stop_keeps_the_station_so_resume_can_retune_it(self, radio):
        """A live stream has no unpause: the play button after a stop
        re-tunes, and it has to know which station."""
        await radio.select()
        await radio.tune(FIP)
        await radio.command("stop")
        assert radio.station() == "fip"

        result = await radio.command("resume_playback")

        assert result["success"] is True
        assert radio.loads()[-1][1] == FIP["url"]
        assert radio.active()

    async def test_stop_with_mpv_unreachable_still_ends_the_session(self, radio):
        """`stop` also comes from the idle timeout and the lock screen; mpv not
        answering must not leave the card claiming a station plays."""
        await radio.select()
        await radio.tune(FIP)
        radio.mpv.accept = False

        result = await radio.command("stop")

        assert result["success"] is True
        assert not radio.active()
        assert not radio.playing()


class TestResumeDispatch:
    """`resume_playback` re-tunes the station on screen."""

    async def test_resume_with_nothing_ever_tuned_is_refused(self, radio):
        await radio.select()

        result = await radio.command("resume_playback")

        assert result["success"] is False
        assert radio.loads() == []

    async def test_resume_of_a_station_without_an_id_is_refused(self, radio):
        """A station body with no id (a custom stream played once) cannot be
        looked up again; resuming it is refused rather than loading nothing."""
        await radio.select()
        await radio.command("play_station", play("anon", {"name": "No ID", "url": "http://x/anon"}))
        await radio.command("stop")

        result = await radio.command("resume_playback")

        assert result["success"] is False
        assert len(radio.loads()) == 1


class TestFavoriteSteps:
    """`prev` / `next` step between favorites, from a favorite playing or
    stopped on.

    The order is the one every client shows the favorites in (`favorite_ids`),
    round the list. The steps are listed in `controls` only while they can run
    — the station on screen is a favorite among at least two — so the player
    draws them enabled exactly then; the rotary and the IR remote send the same
    commands. Stopped, a step chooses the station a play re-tunes, and plays
    nothing.
    """

    LAST = {"id": "zzz", "name": "Zebra FM", "url": "http://stream.example/zebra.mp3"}

    async def test_next_tunes_the_following_favorite_and_wraps_past_the_last(self, radio):
        radio.favorites(FIP, NOVA, self.LAST)
        await radio.select()
        await radio.tune(NOVA)

        await radio.command("next")
        assert radio.loads()[-1][1] == self.LAST["url"]

        await radio.command("next")
        assert radio.loads()[-1][1] == FIP["url"]
        assert radio.station() == "fip"

    async def test_prev_tunes_the_favorite_before_and_wraps_past_the_first(self, radio):
        radio.favorites(FIP, NOVA, self.LAST)
        await radio.select()
        await radio.tune(FIP)

        await radio.command("prev")

        assert radio.loads()[-1][1] == self.LAST["url"]

    async def test_a_favorite_among_several_lists_its_steps(self, radio):
        radio.favorites(FIP, NOVA)
        await radio.select()
        await radio.tune(FIP)

        assert radio.state()["controls"] == ["stop", "prev", "next"]

    async def test_a_station_that_is_not_a_favorite_takes_no_step(self, radio):
        """Played from a search: the steps are not listed, and one sent anyway
        (the remote, a stale client) is refused with mpv left alone."""
        radio.favorites(FIP, NOVA)
        await radio.select()
        await radio.command("play_station", play("s1", STATION))
        loads = len(radio.loads())

        result = await radio.command("next")

        assert radio.state()["controls"] == ["stop"]
        assert result["success"] is False
        assert len(radio.loads()) == loads

    async def test_a_lone_favorite_has_nowhere_to_step(self, radio):
        radio.favorites(FIP)
        await radio.select()
        await radio.tune(FIP)

        assert radio.state()["controls"] == ["stop"]

    async def test_a_stopped_radio_steps_without_playing(self, radio):
        """Stopped on a favorite, the arrows browse the favorites and nothing
        sounds in the room: the station on screen moves, mpv loads nothing,
        and the play re-tunes the one chosen."""
        radio.favorites(FIP, NOVA, self.LAST)
        await radio.select()
        await radio.tune(FIP)
        await radio.command("stop")
        loads = len(radio.loads())
        assert radio.state()["controls"] == ["resume_playback", "prev", "next"]

        result = await radio.command("next")

        assert result["success"] is True
        assert len(radio.loads()) == loads
        assert radio.state()["session"] is None
        assert radio.state()["details"]["station"]["name"] == NOVA["name"]

        await radio.command("next")
        await radio.command("resume_playback")
        assert radio.loads()[-1][1] == self.LAST["url"]

    async def test_a_stopped_station_that_is_not_a_favorite_takes_no_step(self, radio):
        """Stopped on a station played from a search: the arrows stay off, and
        one sent anyway (the remote, a stale client) neither loads nor moves
        the station a play re-tunes."""
        radio.favorites(FIP, NOVA)
        await radio.select()
        await radio.command("play_station", play("s1", STATION))
        await radio.command("stop")
        loads = len(radio.loads())

        result = await radio.command("next")

        assert radio.state()["controls"] == ["resume_playback"]
        assert result["success"] is False
        assert len(radio.loads()) == loads
        assert radio.state()["details"]["station"]["name"] == STATION["name"]

    async def test_prev_while_stopped_passes_over_a_favorite_with_nothing_to_load(self, radio):
        """The stopped arrows walk the same order as the playing ones, round
        the list and past a favorite no record names."""
        ghost = {"id": "ghost", "name": "Ghost FM"}
        radio.favorites(FIP, NOVA, ghost)
        radio.data.get_local_station = Mock(
            side_effect=lambda sid: {"fip": FIP, "nova": NOVA}.get(sid)
        )
        radio.data.get_station_metadata = AsyncMock(return_value=None)
        await radio.select()
        await radio.tune(FIP)
        await radio.command("stop")

        result = await radio.command("prev")

        assert result["success"] is True
        assert radio.state()["details"]["station"]["name"] == NOVA["name"]

    async def test_a_stopped_step_that_fails_raises_no_playback_banner(self, radio):
        """Nothing was playing or asked to play: the press is refused, and no
        client is told playback failed."""
        radio.favorites(FIP, NOVA)
        await radio.select()
        await radio.tune(FIP)
        await radio.command("stop")
        radio.data.get_local_station = Mock(side_effect=RuntimeError("store unreadable"))

        result = await radio.command("next")

        assert result["success"] is False
        assert radio.errors() == []

    async def test_a_radio_left_for_another_source_keeps_its_station(self, radio):
        """Another source plays: a step sent to radio (a stale client) is
        refused, and selecting radio again offers the station it was left on."""
        radio.favorites(FIP, NOVA)
        await radio.select()
        await radio.tune(FIP)
        await radio.leave()

        result = await radio.command("next")
        await radio.select()

        assert result["success"] is False
        assert radio.state()["details"]["station"]["name"] == FIP["name"]

    async def test_a_station_chosen_stopped_never_plays_on_its_own(self, radio):
        """A reroute whose restart failed leaves the point it would restore
        playing; a station browsed onto from there must wait for a press, not
        start with the radio's next start."""
        radio.favorites(FIP, NOVA)
        await radio.select()
        await radio.tune(FIP)
        radio.systemd.start.return_value = False
        await radio.reroute()
        assert radio.state()["session"] is None
        await radio.command("next")
        loads = len(radio.loads())

        radio.systemd.start.return_value = True
        await radio.leave()
        await radio.select()

        assert len(radio.loads()) == loads
        assert radio.state()["details"]["station"]["name"] == NOVA["name"]

    async def test_favoriting_the_playing_station_lists_its_steps_at_once(
        self, radio, tmp_path
    ):
        """The heart is pressed on the player itself: its arrows must come on
        without waiting for the next state the stream happens to send. Through
        the real station store, which tells the source it was handed at
        construction — the path the favorites route takes."""
        data = radio.real_station_data
        data._data_file = tmp_path / "radio_data.json"
        radio.source._station_data = data
        await radio.select()
        await data.add_favorite("fip", FIP)
        await radio.command("play_station", play("s1", STATION))
        assert radio.state()["controls"] == ["stop"]

        await data.add_favorite("s1", STATION)
        await settle()
        assert radio.state()["controls"] == ["stop", "prev", "next"]

        await data.remove_favorite("fip")
        await settle()
        assert radio.state()["controls"] == ["stop"]

    async def test_a_favorite_with_nothing_to_load_is_passed_over(self, radio):
        """A favorite neither cached nor in the directory (gone, or the
        directory down) would otherwise answer every press, and the favorites
        past it could never be reached."""
        ghost = {"id": "ghost", "name": "Ghost FM"}
        radio.favorites(FIP, ghost, self.LAST)
        radio.data.get_local_station = Mock(
            side_effect=lambda sid: {"fip": FIP, "zzz": self.LAST}.get(sid)
        )
        radio.data.get_station_metadata = AsyncMock(return_value=None)
        await radio.select()
        await radio.tune(FIP)

        result = await radio.command("next")

        assert result["success"] is True
        assert radio.loads()[-1][1] == self.LAST["url"]

    async def test_a_step_that_fails_says_so_like_a_tap_on_the_grid(self, radio):
        """The banner a failed tune from the grid raises: a step that fails the
        same way must not fail in silence."""
        radio.favorites(FIP, NOVA)
        radio.data.get_local_station = Mock(side_effect=RuntimeError("store unreadable"))
        await radio.select()
        await radio.command("play_station", play("fip", FIP))

        result = await radio.command("next")

        assert result["success"] is False
        assert radio.errors() == ["playback_failed"]


class TestStationRecordMoved:
    """The source holds the station on screen by value. An edit, a restore or
    the deletion of an added station can delete the image that copy names; the
    image route then answers 404 to every client still drawing the state — the
    kiosk, the lock screen, the widget — until another station is tuned.
    Through the real station store and the callback it was handed at
    construction, the path the routes take."""

    UPLOAD = "/api/radio/images/upload.webp"

    @pytest.fixture
    async def data(self, radio, tmp_path, monkeypatch):
        from backend.sources.radio.data import ImageManager
        monkeypatch.setattr(ImageManager, "IMAGES_DIR", tmp_path / "radio_images")
        data = radio.real_station_data
        data._data_file = tmp_path / "radio_data.json"
        await data.initialize()
        radio.source._station_data = data
        return data

    async def edit(self, data, station: dict, **changes) -> None:
        fields = {k: station[k] for k in ("name", "url")}
        await data.modify_favorite_metadata(station["id"], **{**fields, **changes})

    def shown(self, radio) -> tuple:
        """What the clients draw: the line's artwork and the station's logo."""
        state = radio.state()
        line = state["session"] or state["resume"]
        return line["artwork"], radio.details()["station"]["favicon"]

    async def test_a_favorite_removed_while_it_plays_keeps_its_edit(self, radio, data):
        """A tap on the wrong heart: the image the user chose stays, on screen
        and in the store, and a second tap finds the station as it was."""
        upload = data.image_manager.IMAGES_DIR / "upload.webp"
        upload.parent.mkdir()
        upload.write_bytes(b"webp")
        await data.add_favorite("fip", FIP)
        await self.edit(data, FIP, name="FIP (mine)", image_filename="upload.webp")
        await radio.select()
        await radio.tune(FIP)

        await data.remove_favorite("fip")
        await settle()

        assert self.shown(radio) == (self.UPLOAD, self.UPLOAD)
        assert upload.exists()
        await data.add_favorite("fip", FIP)
        assert data.get_local_station("fip")["favicon"] == self.UPLOAD

    async def test_an_edit_kept_without_its_favorite_is_what_a_play_tunes(
        self, radio, data
    ):
        """Played again from the search, the station is the user's: their
        stream URL, their name — not the directory's record the caller sent."""
        await data.add_favorite("fip", FIP)
        await self.edit(data, FIP, name="FIP (mine)", url="http://stream.example/fip-hifi.aac")
        await data.remove_favorite("fip")
        await radio.select()

        await radio.command("play_station", play("fip", FIP))

        assert radio.loads()[-1][1] == "http://stream.example/fip-hifi.aac"
        assert radio.details()["station"]["name"] == "FIP (mine)"

    async def test_a_restore_while_stopped_on_it_shows_the_directory_logo(
        self, radio, data
    ):
        """The station kept for a re-tune is drawn as much as a playing one,
        and is what the next play would tune."""
        await data.add_favorite("fip", FIP)
        await self.edit(data, FIP, name="FIP (mine)", image_filename="upload.webp")
        await radio.select()
        await radio.tune(FIP)
        await radio.command("stop")

        await data.restore_favorite_metadata("fip")
        await settle()

        assert self.shown(radio)[1] == FIP["favicon"]
        assert radio.details()["station"]["name"] == "FIP"
        await radio.command("resume_playback")
        assert radio.details()["station"]["name"] == "FIP"

    async def test_an_edit_of_the_playing_station_is_shown_at_once(self, radio, data):
        await data.add_favorite("fip", FIP)
        await radio.select()
        await radio.tune(FIP)

        await self.edit(data, FIP, name="FIP (mine)", image_filename="upload.webp")
        await settle()

        assert self.shown(radio) == (self.UPLOAD, self.UPLOAD)
        assert radio.details()["station"]["name"] == "FIP (mine)"

    async def test_an_added_station_removed_while_it_plays_loses_its_image(
        self, radio, data
    ):
        """No directory to fall back on: no logo, rather than a dead link."""
        station = await data.add_custom_station(
            name="Mine", url="http://stream.example/mine.mp3", image_filename="upload.webp"
        )
        await radio.select()
        await radio.tune(station)
        assert self.shown(radio) == (self.UPLOAD, self.UPLOAD)

        await data.remove_custom_station(station["id"])
        await settle()

        assert self.shown(radio) == (None, None)
        assert radio.details()["station"]["name"] == "Mine"

    async def test_a_source_switch_right_after_a_restore_keeps_the_update(
        self, radio, data
    ):
        """The update is queued when the switch's STOP lands: the STOP ends the
        session, but the resume point it leaves is what the next selection of
        radio draws, so the update must outlive it."""
        await data.add_favorite("fip", FIP)
        await self.edit(data, FIP, image_filename="upload.webp")
        await radio.select()
        await radio.tune(FIP)

        await data.restore_favorite_metadata("fip")
        await radio.leave()
        await radio.select()

        assert self.shown(radio)[1] == FIP["favicon"]

    async def test_an_edited_url_is_the_next_tune_not_the_stream_playing(
        self, radio, data
    ):
        """Recognition fingerprints the stream that sounds; the edit is what a
        re-tune plays."""
        await data.add_favorite("fip", FIP)
        await radio.select()
        await radio.tune(FIP)
        shazam, fingerprinted = radio.shazams[-1], []
        start = shazam.start

        async def recording_start(stream_url):
            fingerprinted.append(stream_url)
            await start(stream_url)

        shazam.start = recording_start

        await self.edit(data, FIP, url="http://stream.example/fip-hifi.aac")
        await radio.tick(8)

        assert fingerprinted == [FIP["url"]]
        await radio.command("stop")
        await radio.command("resume_playback")
        assert radio.loads()[-1][1] == "http://stream.example/fip-hifi.aac"

    async def test_another_stations_edit_leaves_the_one_on_screen(self, radio, data):
        await data.add_favorite("fip", FIP)
        await data.add_favorite("nova", NOVA)
        await radio.select()
        await radio.tune(FIP)

        await self.edit(data, NOVA, name="Nova (mine)", image_filename="upload.webp")
        await settle()

        assert radio.details()["station"]["name"] == "FIP"
        assert self.shown(radio)[1] == FIP["favicon"]


class TestShazamSettingChanged:
    """`PUT /api/settings/radio-settings` → `on_shazam_setting_changed`.

    The setting is persisted by the route either way; this method is the only
    thing that acts on it *now*. Losing it means the toggle takes effect only
    at the next station change.
    """

    async def toggle(self, radio, enabled: bool) -> bool:
        radio.shazam_enabled = enabled
        answer = await radio.source.on_shazam_setting_changed(enabled)
        await settle()
        return answer

    async def test_turning_it_off_stops_a_running_loop_for_good(self, radio):
        await radio.select()
        await radio.tune(NOVA)
        await radio.tick(8)
        assert radio.shazam_running()

        assert await self.toggle(radio, False) is True
        assert not radio.shazam_running()

        await radio.tick(16)
        assert not radio.shazam_running()

    async def test_turning_it_on_restarts_the_grace_for_the_playing_station(self, radio):
        """The grace restarts from the toggle, not from where the station's
        empty polls had got to — otherwise Shazam fires the instant it is
        re-enabled, over a station that may be about to name its track."""
        radio.shazam_enabled = False
        await radio.select()
        await radio.tune(NOVA)
        await radio.tick(12)

        assert await self.toggle(radio, True) is True
        await radio.tick(4)
        assert not radio.shazam_running()
        await radio.tick(4)
        assert radio.shazam_running()

    async def test_turning_it_on_does_not_rearm_when_in_band_already_won(self, radio):
        """In-band stays primary. Re-arming here starts a second title feed on
        a station that is already naming its own tracks."""
        radio.shazam_enabled = False
        radio.stream_title("Miles Davis - So What")
        await radio.select()
        await radio.tune(FIP)
        await radio.tick(4)

        await self.toggle(radio, True)
        radio.stream_title(None)
        await radio.tick(16)

        assert not radio.shazam_running()

    async def test_turning_it_on_respects_the_per_station_opt_out(self, radio):
        radio.shazam_enabled = False
        radio.data.is_station_shazam_enabled = Mock(return_value=False)
        await radio.select()
        await radio.tune(NOVA)

        await self.toggle(radio, True)
        await radio.tick(16)

        assert not radio.shazam_running()

    async def test_turning_it_on_with_nothing_playing_arms_nothing(self, radio):
        await radio.select()

        assert await self.toggle(radio, True) is True
        await radio.tick(16)

        assert not radio.shazam_running()

    async def test_the_toggle_succeeds_while_the_source_is_stopped(self, radio):
        """Settings are editable with radio off, when no recognition service
        exists. Reporting failure there paints the red banner on a settings
        save that worked."""
        assert await self.toggle(radio, False) is True
