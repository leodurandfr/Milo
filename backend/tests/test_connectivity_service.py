"""
Unit tests for ConnectivityService's startup connectivity read.

The level (NONE / PORTAL / LIMITED / FULL) is published whole, never flattened:
the state machine crosses it with the active source's NETWORK_REQUIREMENT, and
a boolean cannot say "LAN reachable, no internet" — which is the difference
between a broken Spotify and a working AirPlay.

initialize() must stay fast (cached property, no blocking network probe)
since it runs inside the backend's startup gather — but the cached value can
still be UNKNOWN right after boot, before NM's own periodic/interface-triggered
check has run, which produced a false "offline" banner on every reboot. A
background re-check forces one fresh NM probe and corrects + broadcasts if it
disagrees, without holding up startup.
"""
import asyncio

import aiohttp
import pytest

from unittest.mock import AsyncMock, MagicMock, patch

from backend.core.connectivity.service import (
    HOLD_RECHECK_MAX_S,
    INCONCLUSIVE_STRIKES,
    PROBE_FAILED,
    PROBE_INCONCLUSIVE,
    PROBE_OK,
    ConnectivityService,
)
from backend.core.models.audio_state import ConnectivityLevel
from backend.tests.conftest import closing_spawn

NM_FULL = 4
NM_NONE = 1
NM_LIMITED = 3


def make_nm_iface(check_connectivity=None, get_connectivity=None) -> MagicMock:
    iface = MagicMock()
    iface.call_check_connectivity = check_connectivity or AsyncMock(return_value=NM_FULL)
    iface.get_connectivity = get_connectivity or AsyncMock(return_value=NM_FULL)
    return iface


def make_service() -> ConnectivityService:
    service = ConnectivityService()
    service._state_machine = MagicMock()
    service._state_machine.publish_state = AsyncMock()
    return service


def _patch_dbus(nm_iface: MagicMock):
    """Patch MessageBus/introspect/proxy plumbing so initialize() reaches
    the connectivity read with our fake NM + properties interfaces."""
    bus = MagicMock()
    bus.connect = AsyncMock(return_value=bus)
    bus.introspect = AsyncMock(return_value=MagicMock())

    proxy = MagicMock()
    properties_iface = MagicMock()
    properties_iface.on_properties_changed = MagicMock()

    def get_interface(name):
        return nm_iface if name == "org.freedesktop.NetworkManager" else properties_iface

    proxy.get_interface = MagicMock(side_effect=get_interface)
    bus.get_proxy_object = MagicMock(return_value=proxy)

    return patch("backend.core.connectivity.service.MessageBus", return_value=bus), properties_iface


# Bound before the autouse fixture below can shadow it, so the tests that
# examine the probe itself call the real thing. Without this they assert
# against the stub and pass green having tested nothing.
_REAL_CONFIRM_IPV4 = ConnectivityService._confirm_ipv4


@pytest.fixture(autouse=True)
def ipv4_probe_succeeds():
    """Keep every test that is *not* about the probe off the network.

    Adopting FULL now costs one IPv4 request, so without this the suite would
    reach nmcheck.gnome.org from CI — and fail closed on a build host with no
    IPv4, turning an infrastructure fact into a red test.
    """
    with patch.object(ConnectivityService, "_confirm_ipv4", AsyncMock(return_value=PROBE_OK)):
        yield


async def _settle(service: ConnectivityService, max_yields: int = 50) -> None:
    """Let a spawned adoption task finish, without a wall-clock budget.

    Adoption moved off the synchronous D-Bus callback when it gained an await,
    so a single `sleep(0)` no longer covers the whole chain.
    """
    for _ in range(max_yields):
        if not service._bg._tasks:
            return
        await asyncio.sleep(0)


async def test_initialize_reads_cached_property_without_forcing_a_probe():
    """initialize() must not block the startup gather on a network probe."""
    nm_iface = make_nm_iface(get_connectivity=AsyncMock(return_value=NM_FULL))
    message_bus_patch, properties_iface = _patch_dbus(nm_iface)

    service = make_service()
    with patch.object(service._bg, "spawn", closing_spawn()) as spawn_mock:
        with message_bus_patch:
            ok = await service.initialize()

    assert ok is True
    assert service.level is ConnectivityLevel.FULL
    nm_iface.get_connectivity.assert_awaited_once()
    nm_iface.call_check_connectivity.assert_not_awaited()
    properties_iface.on_properties_changed.assert_called_once()
    # Both background jobs are armed here and neither is awaited: the forced
    # re-check that corrects a stale boot value, and the loop that is the only
    # thing able to see a grey failure.
    assert {c.kwargs["label"] for c in spawn_mock.call_args_list} == {
        "initial_recheck",
        "ipv4_probe_loop",
    }


async def test_initialize_keeps_the_level_nm_reports():
    """The level is what the source's NETWORK_REQUIREMENT is crossed with, so
    flattening it back to a boolean here would erase the LAN-up/no-internet
    distinction the whole feature turns on."""
    nm_iface = make_nm_iface(get_connectivity=AsyncMock(return_value=NM_NONE))
    message_bus_patch, _properties_iface = _patch_dbus(nm_iface)

    service = make_service()
    with patch.object(service._bg, "spawn", closing_spawn()):
        with message_bus_patch:
            ok = await service.initialize()

    assert ok is True
    assert service.level is ConnectivityLevel.NONE


async def test_initialize_tells_level_listeners_the_level_nm_reports():
    """A unit that booted with its link up never sees a level change: the
    installs waiting for full connectivity (core/installs/) hear it here."""
    nm_iface = make_nm_iface(get_connectivity=AsyncMock(return_value=NM_FULL))
    message_bus_patch, _properties_iface = _patch_dbus(nm_iface)
    service = make_service()
    heard = []
    service.add_level_listener(heard.append)

    with patch.object(service._bg, "spawn", closing_spawn()):
        with message_bus_patch:
            assert await service.initialize() is True

    assert heard == [ConnectivityLevel.FULL]


async def test_initialize_tells_no_listener_a_level_it_does_not_know():
    """D-Bus unavailable: the level stays unknown, which is no answer to
    announce — the installs' own grace decides when unknown fails open."""
    service = make_service()
    heard = []
    service.add_level_listener(heard.append)
    with patch("backend.core.connectivity.service.MessageBus", side_effect=OSError("no bus")):
        assert await service.initialize() is False

    assert service.level is ConnectivityLevel.UNKNOWN
    assert heard == []


async def test_initialize_fails_open_when_dbus_unavailable():
    with patch(
        "backend.core.connectivity.service.MessageBus",
        side_effect=RuntimeError("no system bus"),
    ):
        service = make_service()
        ok = await service.initialize()

    assert ok is False
    assert service.level is ConnectivityLevel.UNKNOWN


async def test_recheck_fresh_corrects_stale_offline_and_broadcasts():
    """Cached read said offline (e.g. still UNKNOWN at boot); the forced
    re-check finds FULL and must flip state + broadcast the correction."""
    service = make_service()
    service._level = ConnectivityLevel.NONE
    nm_iface = make_nm_iface(check_connectivity=AsyncMock(return_value=NM_FULL))

    await service._recheck_fresh(nm_iface)

    assert service.level is ConnectivityLevel.FULL
    # The state is republished: the level decides every source's
    # `availability`, which changed without any source changing.
    service._state_machine.publish_state.assert_awaited_once()


async def test_recheck_fresh_no_broadcast_when_unchanged():
    service = make_service()
    service._level = ConnectivityLevel.FULL
    nm_iface = make_nm_iface(check_connectivity=AsyncMock(return_value=NM_FULL))

    await service._recheck_fresh(nm_iface)

    assert service.level is ConnectivityLevel.FULL
    service._state_machine.publish_state.assert_not_awaited()


async def test_recheck_fresh_leaves_state_unchanged_on_probe_failure():
    service = make_service()
    service._level = ConnectivityLevel.NONE
    nm_iface = make_nm_iface(check_connectivity=AsyncMock(side_effect=RuntimeError("denied")))

    await service._recheck_fresh(nm_iface)

    assert service.level is ConnectivityLevel.NONE
    service._state_machine.publish_state.assert_not_awaited()


async def test_recheck_fresh_bounded_by_timeout():
    async def hang(*_args, **_kwargs):
        await asyncio.sleep(10)
        return NM_FULL

    service = make_service()
    service._level = ConnectivityLevel.NONE
    nm_iface = make_nm_iface(check_connectivity=AsyncMock(side_effect=hang))

    with patch("backend.core.connectivity.service.NM_CHECK_CONNECTIVITY_TIMEOUT", 0.01):
        await service._recheck_fresh(nm_iface)

    assert service.level is ConnectivityLevel.NONE
    service._state_machine.publish_state.assert_not_awaited()


async def test_limited_is_kept_distinct_from_none():
    """LIMITED must not collapse into NONE: AirPlay/Mac keep working on a
    router with no route out, and only the level says so."""
    nm_iface = make_nm_iface(get_connectivity=AsyncMock(return_value=NM_LIMITED))
    message_bus_patch, _properties_iface = _patch_dbus(nm_iface)

    service = make_service()
    with patch.object(service._bg, "spawn", closing_spawn()):
        with message_bus_patch:
            await service.initialize()

    assert service.level is ConnectivityLevel.LIMITED
    assert service.get_state() == {"connectivity": "limited"}


async def test_unknown_nm_value_fails_open():
    """A level NM gained after this was written must read as UNKNOWN, which
    every consumer treats as FULL — never report a problem we cannot name."""
    nm_iface = make_nm_iface(get_connectivity=AsyncMock(return_value=99))
    message_bus_patch, _properties_iface = _patch_dbus(nm_iface)

    service = make_service()
    with patch.object(service._bg, "spawn", closing_spawn()):
        with message_bus_patch:
            await service.initialize()

    assert service.level is ConnectivityLevel.UNKNOWN


# ============================================================================
# The signal callback and the teardown — both at zero.
#
# `_on_properties_changed` is the whole point of this service: NM probes on its
# own schedule and on every interface state change, and this callback is the
# only thing that turns a probe into a Milō event. `cleanup` is what stops the
# D-Bus session outliving the process.
#
# The callback is synchronous — dbus-next calls it from the signal dispatcher —
# so it hands the broadcast to the task set rather than awaiting it.
# ============================================================================

async def test_a_property_change_publishes_the_new_level():
    """NM's own probe is the only thing that notices the internet coming back.

    Nothing polls: without this the appliance keeps whatever level it read at
    boot for as long as it runs, so a router rebooted at 3 a.m. leaves the
    offline banner up until the next backend restart.
    """
    from dbus_next.signature import Variant

    service = make_service()
    service._level = ConnectivityLevel.NONE

    service._on_properties_changed(
        "org.freedesktop.NetworkManager",
        {"Connectivity": Variant("u", NM_FULL)},
        [],
    )
    await _settle(service)
    await service._bg.cancel_all()

    assert service._level is ConnectivityLevel.FULL
    service._state_machine.publish_state.assert_awaited()


async def test_a_raw_integer_value_is_read_the_same_as_a_variant():
    """Both shapes reach this callback depending on the dbus-next path.

    Unwrapped, a `Variant` is not a key of `NM_LEVELS`, so every signal would
    map to UNKNOWN — which every consumer treats as FULL, i.e. the offline
    banner would never appear again.
    """
    service = make_service()
    service._level = ConnectivityLevel.NONE

    service._on_properties_changed(
        "org.freedesktop.NetworkManager", {"Connectivity": NM_FULL}, []
    )
    await _settle(service)
    await service._bg.cancel_all()

    assert service._level is ConnectivityLevel.FULL


async def test_a_signal_from_another_interface_is_ignored():
    """`PropertiesChanged` is a bus-wide signal; the listener is attached to the
    object, not to one interface. Unfiltered, a property of some other NM
    interface named `Connectivity` would drive the banner."""
    service = make_service()
    service._level = ConnectivityLevel.FULL

    service._on_properties_changed(
        "org.freedesktop.NetworkManager.Device", {"Connectivity": NM_NONE}, []
    )
    await _settle(service)
    await service._bg.cancel_all()

    assert service._level is ConnectivityLevel.FULL
    service._state_machine.publish_state.assert_not_awaited()


async def test_a_signal_about_another_property_is_ignored():
    """NM emits PropertiesChanged for many of its properties. Reading them all
    would index `NM_LEVELS` with whatever changed and land on UNKNOWN."""
    service = make_service()
    service._level = ConnectivityLevel.FULL

    service._on_properties_changed(
        "org.freedesktop.NetworkManager", {"WirelessEnabled": True}, []
    )
    await _settle(service)
    await service._bg.cancel_all()

    assert service._level is ConnectivityLevel.FULL
    service._state_machine.publish_state.assert_not_awaited()


async def test_an_unchanged_level_is_not_re_broadcast():
    """NM re-emits its connectivity property on every interface state change,
    and a wifi card renegotiating emits several a second. Broadcast each time,
    the state is recomposed and every client woken for nothing."""
    service = make_service()
    service._level = ConnectivityLevel.FULL

    service._on_properties_changed(
        "org.freedesktop.NetworkManager", {"Connectivity": NM_FULL}, []
    )
    await _settle(service)
    await service._bg.cancel_all()

    service._state_machine.publish_state.assert_not_awaited()


async def test_a_level_listener_hears_each_published_level_once():
    """The installs a unit makes for itself (core/installs/) run again when the
    link comes back: told nothing, a unit flashed and started offline would
    keep its sources' components missing until the next backend start."""
    service = make_service()
    service._level = ConnectivityLevel.NONE
    heard = []
    service.add_level_listener(heard.append)

    for _ in range(2):
        service._on_properties_changed(
            "org.freedesktop.NetworkManager", {"Connectivity": NM_FULL}, []
        )
        await _settle(service)
    await service._bg.cancel_all()

    assert heard == [ConnectivityLevel.FULL]


async def test_a_listener_that_raises_does_not_stop_the_next_one():
    service = make_service()
    service._level = ConnectivityLevel.NONE
    heard = []

    def broken(level):
        raise RuntimeError("boom")

    service.add_level_listener(broken)
    service.add_level_listener(heard.append)
    service._on_properties_changed(
        "org.freedesktop.NetworkManager", {"Connectivity": NM_FULL}, []
    )
    await _settle(service)
    await service._bg.cancel_all()

    assert heard == [ConnectivityLevel.FULL]


async def test_an_unknown_nm_value_arriving_by_signal_fails_open():
    """A value NM gained after this was written must read as UNKNOWN, which
    every consumer treats as FULL — never report a problem we have not
    observed. Mapped to NONE instead, an NM upgrade would black out the UI."""
    service = make_service()
    service._level = ConnectivityLevel.FULL

    service._on_properties_changed(
        "org.freedesktop.NetworkManager", {"Connectivity": 99}, []
    )
    await _settle(service)
    await service._bg.cancel_all()

    assert service._level is ConnectivityLevel.UNKNOWN


async def test_the_broadcast_is_skipped_when_no_state_machine_is_wired():
    """The service is constructed before `set_state_machine` runs, and NM can
    signal in that window. Unguarded it is an AttributeError inside a background
    task, which `BackgroundTaskSet` logs and nothing else notices."""
    service = ConnectivityService()
    service._level = ConnectivityLevel.NONE

    await service._broadcast()


class TestCleanup:
    """Teardown — `main.py` lists this service in the shutdown table."""

    def _wired(self):
        service = make_service()
        service._properties_iface = MagicMock()
        service._listener_attached = True
        service._bus = MagicMock()
        return service

    async def test_cleanup_detaches_the_listener_and_drops_the_bus(self):
        """A D-Bus session left open holds a name on the system bus; the
        restarted backend then attaches a second listener to the same signal and
        every NM property change is handled twice."""
        service = self._wired()
        bus = service._bus

        await service.cleanup()

        service._properties_iface.off_properties_changed.assert_called_once_with(
            service._on_properties_changed
        )
        bus.disconnect.assert_called_once()
        assert service._bus is None
        assert service._listener_attached is False

    async def test_cleanup_drains_the_task_set_first(self):
        """The forced-probe correction lives in it and can still be in flight at
        shutdown; it would broadcast through a state machine that is already
        being torn down."""
        service = self._wired()
        drained = []
        service._bg.cancel_all = AsyncMock(side_effect=lambda: drained.append(1))

        await service.cleanup()

        assert drained == [1]

    async def test_a_listener_that_was_never_attached_is_not_detached(self):
        """On a dev host with no NetworkManager, `initialize` fails open and
        leaves `_listener_attached` False. Detaching anyway raises inside a
        teardown entry, which `run_teardown` logs and moves past — so the bus
        below it would never be disconnected."""
        service = make_service()
        service._properties_iface = MagicMock()
        service._listener_attached = False
        service._bus = MagicMock()

        await service.cleanup()

        service._properties_iface.off_properties_changed.assert_not_called()
        assert service._bus is None

    async def test_a_detach_that_raises_still_lets_go_of_the_bus(self):
        """dbus-next raises if the signal was never matched. The bus disconnect
        below is the part that matters, and it must not be denied by it."""
        service = self._wired()
        service._properties_iface.off_properties_changed.side_effect = RuntimeError("no match")
        bus = service._bus

        await service.cleanup()

        bus.disconnect.assert_called_once()
        assert service._bus is None

    async def test_a_disconnect_that_raises_still_drops_the_reference(self):
        """A bus already gone raises here — the normal case when NM restarted.

        Keeping the reference means the next `initialize` finds a truthy `_bus`
        and the service believes it is still subscribed to a session that is dead.
        """
        service = self._wired()
        service._bus.disconnect.side_effect = RuntimeError("already closed")

        await service.cleanup()

        assert service._bus is None

    async def test_cleanup_on_a_service_that_never_initialised_is_a_no_op(self):
        """Fail-open means a dev host reaches shutdown with nothing attached."""
        service = ConnectivityService()

        await service.cleanup()

        assert service._bus is None


# ============================================================================
# The IPv4 confirmation.
#
# NM's connectivity probe is address-family agnostic. On a dual-stack host it
# can succeed over IPv6 while IPv4 is dead, and this appliance streams over
# IPv4-only hosts (icecast.radiofrance.fr has no AAAA). Measured 2026-09-20:
# the wired gateway stopped answering ARP, IPv6 failed over to wifi by itself,
# NM went LIMITED then back to FULL 2.5 minutes later, and Milo published
# "internet is back" for the remaining 18 minutes while every podcast feed
# logged `Connect call failed`.
#
# So FULL — and only FULL — is confirmed before it is believed.
# ============================================================================

class _RaisingSession:
    """A ClientSession whose request raises. Written as a real class, not a
    MagicMock: magic methods are looked up on the *type*, so an instance-level
    `__aenter__` is silently ignored and `async with` hands back a fresh auto
    mock that raises nothing. That is how three probe tests sat green while
    exercising no error path at all — caught only when the probe stopped
    returning the same value for success and for silence."""

    def __init__(self, exc):
        self._exc = exc

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_a):
        return False

    def get(self, *_a, **_k):
        raise self._exc


def _session_raising(exc):
    """Stand in for the outside world: a session whose request raises `exc`."""
    return patch.multiple(
        "backend.core.connectivity.service.aiohttp",
        ClientSession=MagicMock(side_effect=lambda **_kw: _RaisingSession(exc)),
        TCPConnector=MagicMock(),
    )


async def test_nm_reporting_full_over_ipv6_alone_publishes_limited():
    """The incident, in one test.

    Without this the appliance tells the user the internet is back while every
    IPv4-only stream times out, and the status card drops its "No internet
    access" phrase mid-outage.
    """
    service = make_service()
    service._level = ConnectivityLevel.LIMITED

    with patch.object(
        ConnectivityService, "_confirm_ipv4", AsyncMock(return_value=PROBE_FAILED)
    ):
        await service._adopt(NM_FULL, "changed")

    assert service.level is ConnectivityLevel.LIMITED
    service._state_machine.publish_state.assert_not_awaited()


async def test_a_confirmed_full_is_published():
    """The downgrade must not become permanent pessimism: a healthy IPv4 path
    publishes FULL exactly as before."""
    service = make_service()
    service._level = ConnectivityLevel.LIMITED

    await service._adopt(NM_FULL, "changed")  # autouse fixture: probe succeeds

    assert service.level is ConnectivityLevel.FULL
    service._state_machine.publish_state.assert_awaited()


async def test_a_degraded_level_is_never_second_guessed():
    """NM reporting a problem is an observation we have no reason to doubt, and
    confirming bad news would spend a request to learn nothing."""
    service = make_service()
    service._level = ConnectivityLevel.FULL
    probe = AsyncMock(return_value=PROBE_OK)

    with patch.object(ConnectivityService, "_confirm_ipv4", probe):
        await service._adopt(NM_LIMITED, "changed")

    assert service.level is ConnectivityLevel.LIMITED
    probe.assert_not_awaited()


async def test_a_probe_that_times_out_trusts_nm():
    """Fail open stays fail open.

    A timeout is not evidence that IPv4 is down — it is evidence we could not
    tell. Holding LIMITED here would block Spotify, Tidal, Qobuz, Radio and
    Podcast in the UI on a failure we never attributed. Note asyncio.TimeoutError
    subclasses OSError on Python 3.11+, so an `except OSError` in the probe would
    land it in the downgrade branch.
    """
    service = make_service()

    with _session_raising(asyncio.TimeoutError()):
        assert await _REAL_CONFIRM_IPV4(service) == PROBE_INCONCLUSIVE


async def test_a_dns_failure_is_not_an_ipv4_verdict():
    """Name resolution failing says nothing about IPv4 reachability, and it is
    a subclass of the error that *does* — so it must be caught first."""
    service = make_service()
    exc = aiohttp.ClientConnectorDNSError(MagicMock(), OSError("no resolver"))

    with _session_raising(exc):
        assert await _REAL_CONFIRM_IPV4(service) == PROBE_INCONCLUSIVE


async def test_a_refused_ipv4_connection_is_a_verdict():
    """A TCP connect failure is the one positive observation that downgrades."""
    service = make_service()
    exc = aiohttp.ClientConnectorError(MagicMock(), OSError("unreachable"))

    with _session_raising(exc):
        assert await _REAL_CONFIRM_IPV4(service) == PROBE_FAILED


async def test_a_silent_grey_failure_is_caught_by_the_loop_alone():
    """The failure that emits nothing, and the reason the loop exists.

    Measured on the unit 2026-09-20: gateway silent, link and lease both intact.
    NM logged nothing in 100 seconds and nothing in 7 minutes — its own probe
    kept succeeding over IPv6, so its value never changed, and NM signals only
    on change. No event means no `_on_properties_changed` and no `recheck`, so
    without this pass the outage is invisible for ever, not for one interval.
    """
    service = make_service()
    service._level = ConnectivityLevel.FULL
    service._nm_level = ConnectivityLevel.FULL

    with patch.object(
        ConnectivityService, "_confirm_ipv4", AsyncMock(return_value=PROBE_FAILED)
    ):
        await service._periodic_check()

    assert service.level is ConnectivityLevel.LIMITED
    service._state_machine.publish_state.assert_awaited()


async def test_a_held_downgrade_lifts_itself_when_ipv4_returns():
    """Same loop, the other direction. NM has no reason to emit while we
    contradict it, so nothing else can lift the downgrade and the unit would
    stay 'no internet' until the backend restarted."""
    service = make_service()
    service._level = ConnectivityLevel.LIMITED
    service._nm_level = ConnectivityLevel.FULL

    await service._periodic_check()  # autouse fixture: probe succeeds

    assert service.level is ConnectivityLevel.FULL
    service._state_machine.publish_state.assert_awaited()


async def test_the_loop_does_not_probe_while_nm_already_reports_a_problem():
    """We never upgrade on our own evidence, and confirming bad news spends a
    request to learn nothing. NM will signal when it clears."""
    service = make_service()
    service._level = ConnectivityLevel.NONE
    service._nm_level = ConnectivityLevel.NONE
    probe = AsyncMock(return_value=PROBE_OK)

    with patch.object(ConnectivityService, "_confirm_ipv4", probe):
        await service._periodic_check()

    assert service.level is ConnectivityLevel.NONE
    probe.assert_not_awaited()


async def test_the_backoff_grows_only_while_the_contradiction_holds():
    """What the loop waits for — IPv4 returning on a link NM calls healthy —
    takes minutes, so a fixed fast cadence would spend requests for nothing.
    A pass that resolves the contradiction must reset it, or the next outage
    inherits the previous one's delay."""
    service = make_service()
    service._level = ConnectivityLevel.LIMITED
    service._nm_level = ConnectivityLevel.FULL

    with patch.object(
        ConnectivityService, "_confirm_ipv4", AsyncMock(return_value=PROBE_FAILED)
    ):
        first = service._hold_backoff
        await service._periodic_check()
        grown = service._hold_backoff
        await service._periodic_check()

    assert grown > first
    assert service._hold_backoff > grown

    await service._periodic_check()  # probe succeeds, contradiction resolved
    assert service._hold_backoff == first


async def test_the_backoff_is_capped():
    """Unbounded doubling would leave a recovered link undetected for hours."""
    service = make_service()
    service._level = ConnectivityLevel.LIMITED
    service._nm_level = ConnectivityLevel.FULL
    service._hold_backoff = HOLD_RECHECK_MAX_S

    with patch.object(
        ConnectivityService, "_confirm_ipv4", AsyncMock(return_value=PROBE_FAILED)
    ):
        await service._periodic_check()

    assert service._hold_backoff == HOLD_RECHECK_MAX_S


async def test_recheck_re_evaluates_without_waiting_for_nm_to_speak():
    """NM only emits when its own verdict moves, and its verdict is
    family-agnostic. Measured 2026-09-20: the cable was pulled, the unit spent
    43 seconds with no IPv4 default route, and NM stayed FULL throughout
    because wlan0 carries its own IPv6 default. Without this entry point the
    IPv4 confirmation never runs for that failure."""
    service = make_service()
    service._level = ConnectivityLevel.FULL
    service._nm_iface = make_nm_iface(get_connectivity=AsyncMock(return_value=NM_FULL))

    with patch.object(
        ConnectivityService, "_confirm_ipv4", AsyncMock(return_value=PROBE_FAILED)
    ):
        await service.recheck("link change")

    assert service.level is ConnectivityLevel.LIMITED
    service._state_machine.publish_state.assert_awaited()


async def test_recheck_before_the_bus_is_up_is_a_no_op():
    """initialize() can fail (dev host, NM down) and link events still arrive."""
    service = make_service()
    service._level = ConnectivityLevel.UNKNOWN

    await service.recheck("link change")

    assert service.level is ConnectivityLevel.UNKNOWN
    service._state_machine.publish_state.assert_not_awaited()


async def test_silence_alone_is_not_a_verdict():
    """The trap that made the first version of this loop useless on the unit.

    A blackholed path and a merely slow link produce the *same* signal —
    nothing. Measured 2026-09-20: with the gateway's ARP entry poisoned the
    probe raises TimeoutError, exactly as a link under load would, and the
    original code read that as "could not tell" and trusted NM. Ten minutes of
    a dead IPv4 path went unreported.

    One silence must still not condemn a slow link, so the rule is repetition.
    """
    service = make_service()
    service._level = ConnectivityLevel.FULL
    service._nm_level = ConnectivityLevel.FULL

    with patch.object(
        ConnectivityService, "_confirm_ipv4", AsyncMock(return_value=PROBE_INCONCLUSIVE)
    ):
        for _ in range(INCONCLUSIVE_STRIKES - 1):
            await service._periodic_check()
            assert service.level is ConnectivityLevel.FULL
            service._state_machine.publish_state.assert_not_awaited()

        await service._periodic_check()

    assert service.level is ConnectivityLevel.LIMITED


async def test_one_answer_clears_the_silence_count():
    """A link that stutters and recovers must not accumulate strikes across
    unrelated episodes, or the third stutter in a day reads as an outage."""
    service = make_service()
    service._level = ConnectivityLevel.FULL
    service._nm_level = ConnectivityLevel.FULL

    with patch.object(
        ConnectivityService, "_confirm_ipv4", AsyncMock(return_value=PROBE_INCONCLUSIVE)
    ):
        for _ in range(INCONCLUSIVE_STRIKES - 1):
            await service._periodic_check()
    assert service._inconclusive == INCONCLUSIVE_STRIKES - 1

    await service._periodic_check()  # autouse fixture: the probe answers
    assert service._inconclusive == 0
    assert service.level is ConnectivityLevel.FULL


async def test_a_refusal_condemns_on_the_first_pass():
    """A connect failure is an answer, not silence — it needs no repetition.
    This is what the cable-out path produces (`Network is unreachable`)."""
    service = make_service()
    service._level = ConnectivityLevel.FULL
    service._nm_level = ConnectivityLevel.FULL

    with patch.object(
        ConnectivityService, "_confirm_ipv4", AsyncMock(return_value=PROBE_FAILED)
    ):
        await service._periodic_check()

    assert service.level is ConnectivityLevel.LIMITED


# ============================================================================
# One writer at a time.
#
# `_adopt` is reached from the D-Bus signal, from `recheck` and from the forced
# boot re-check, each in its own task, while `_periodic_check` runs in the loop.
# A probe takes up to IPV4_PROBE_TIMEOUT, so an adoption that publishes what it
# read *before* its probe can land after a newer NM verdict, or undo the
# downgrade the loop reached by repetition. These drive the real probe over a
# stand-in session, so the race is the code's and not a stub's.
# ============================================================================

class _GatedSession:
    """A ClientSession whose request answers only once `gate` is set.

    A real class for the same reason as `_RaisingSession`: `async with` looks
    the magic methods up on the type. `entered` is set when the probe is
    parked on the gate, so a test can act while it is in flight."""

    def __init__(self):
        self.gate = asyncio.Event()
        self.entered = asyncio.Event()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_a):
        return False

    def get(self, *_a, **_k):
        return _GatedRequest(self)


class _GatedRequest:
    def __init__(self, session: _GatedSession):
        self._session = session

    async def __aenter__(self):
        self._session.entered.set()
        await self._session.gate.wait()
        return MagicMock()  # a response whose release() does nothing

    async def __aexit__(self, *_a):
        return False


def _recording_service() -> tuple[ConnectivityService, list]:
    service = make_service()
    published: list = []
    service._state_machine.publish_state.side_effect = lambda: published.append(service.level)
    return service, published


async def test_a_late_full_probe_does_not_overwrite_a_newer_nm_verdict():
    """NM's last word wins over a probe that started before it.

    Without this, a link change probes for up to 3 s, NM meanwhile reports
    LIMITED, and the probe's adoption then publishes the FULL it read before
    the wait: the unit says internet while NM says none, and the loop, which
    only probes while NM says FULL, never comes back to correct it. Spotify,
    Tidal, Qobuz, Radio and Podcast stay offered for the whole outage.
    """
    from dbus_next.signature import Variant

    service, published = _recording_service()
    service._level = ConnectivityLevel.FULL
    service._nm_level = ConnectivityLevel.FULL
    service._nm_iface = make_nm_iface(get_connectivity=AsyncMock(return_value=NM_FULL))
    session = _GatedSession()

    with patch.object(ConnectivityService, "_confirm_ipv4", _REAL_CONFIRM_IPV4), patch.multiple(
        "backend.core.connectivity.service.aiohttp",
        ClientSession=MagicMock(return_value=session),
        TCPConnector=MagicMock(),
    ):
        first = asyncio.create_task(service.recheck("link change"))
        await session.entered.wait()

        service._on_properties_changed(
            "org.freedesktop.NetworkManager",
            {"Connectivity": Variant("u", NM_LIMITED)},
            [],
        )
        await _settle(service)

        session.gate.set()  # the stale probe answers OK
        await first
        await _settle(service)
        await service._bg.cancel_all()

    assert service.level is ConnectivityLevel.LIMITED
    assert ConnectivityLevel.FULL not in published


async def test_an_inconclusive_adopt_keeps_the_strike_downgrade():
    """One more silence is not evidence that the silence ended.

    The loop reaches LIMITED after INCONCLUSIVE_STRIKES silent probes. Without
    this, the next link change re-reads NM's FULL, probes into the same
    silence and publishes FULL again, and the following pass takes it back:
    every source needing internet flickers available at each link event.
    """
    service, published = _recording_service()
    service._level = ConnectivityLevel.FULL
    service._nm_level = ConnectivityLevel.FULL
    service._nm_iface = make_nm_iface(get_connectivity=AsyncMock(return_value=NM_FULL))

    with patch.object(ConnectivityService, "_confirm_ipv4", _REAL_CONFIRM_IPV4), _session_raising(
        asyncio.TimeoutError()
    ):
        for _ in range(INCONCLUSIVE_STRIKES):
            await service._periodic_check()
        assert service.level is ConnectivityLevel.LIMITED

        published.clear()
        await service.recheck("link change")

    assert service.level is ConnectivityLevel.LIMITED
    assert ConnectivityLevel.FULL not in published


async def test_a_burst_of_silent_adoptions_is_not_repetition():
    """Only the loop's spaced silences add up to a verdict.

    At boot the forced re-check, a link change and NM's first signal arrive
    within seconds, while DNS may not answer yet. If each adoption counted as
    a strike, that burst alone would publish LIMITED and block every source
    needing internet on a link that is merely slow to come up.
    """
    service, published = _recording_service()
    service._level = ConnectivityLevel.FULL
    service._nm_iface = make_nm_iface(get_connectivity=AsyncMock(return_value=NM_FULL))

    with patch.object(ConnectivityService, "_confirm_ipv4", _REAL_CONFIRM_IPV4), _session_raising(
        asyncio.TimeoutError()
    ):
        for _ in range(INCONCLUSIVE_STRIKES):
            await service.recheck("link change")

    assert service.level is ConnectivityLevel.FULL
    assert published == []


def _refused():
    return aiohttp.ClientConnectorError(MagicMock(), OSError("Connect call failed"))


@pytest.mark.parametrize("condemned_by", ["loop", "adoption"])
async def test_an_inconclusive_adopt_keeps_a_refusal_downgrade(condemned_by):
    """A refusal condemns at once, and one silence after it does not acquit.

    IPv4 is refused while NM stays FULL over IPv6, so a probe — the loop's
    pass, or a link change's adoption — publishes LIMITED and leaves the
    silence count at 0. Without this, the next link change's probe times out
    instead of failing and the adoption publishes FULL: Spotify, Tidal, Qobuz,
    Radio and Podcast are offered again over a dead IPv4 path until a later
    probe is refused again.
    """
    service, published = _recording_service()
    service._level = ConnectivityLevel.FULL
    service._nm_level = ConnectivityLevel.FULL
    service._nm_iface = make_nm_iface(get_connectivity=AsyncMock(return_value=NM_FULL))

    with patch.object(ConnectivityService, "_confirm_ipv4", _REAL_CONFIRM_IPV4):
        with _session_raising(_refused()):
            if condemned_by == "loop":
                await service._periodic_check()
            else:
                await service.recheck("link change")
        assert service.level is ConnectivityLevel.LIMITED

        published.clear()
        with _session_raising(asyncio.TimeoutError()):
            await service.recheck("link change")
            await service._periodic_check()

    assert service.level is ConnectivityLevel.LIMITED
    assert ConnectivityLevel.FULL not in published


async def test_an_answer_ends_the_hold_and_silence_fails_open_again():
    """The hold lasts until a probe answers, never past it.

    Without this the downgrade would outlive the outage: after IPv4 came back
    and a probe said so, a later silent adoption — DNS slow at the next link
    change — would put LIMITED back on a working path.
    """
    service, published = _recording_service()
    service._level = ConnectivityLevel.FULL
    service._nm_level = ConnectivityLevel.FULL
    service._nm_iface = make_nm_iface(get_connectivity=AsyncMock(return_value=NM_FULL))

    with patch.object(ConnectivityService, "_confirm_ipv4", _REAL_CONFIRM_IPV4):
        with _session_raising(_refused()):
            await service._periodic_check()
        assert service.level is ConnectivityLevel.LIMITED

    await service._periodic_check()  # autouse fixture: the probe answers
    assert service.level is ConnectivityLevel.FULL

    published.clear()
    with patch.object(ConnectivityService, "_confirm_ipv4", _REAL_CONFIRM_IPV4), _session_raising(
        asyncio.TimeoutError()
    ):
        await service.recheck("link change")

    assert service.level is ConnectivityLevel.FULL
    assert published == []


async def test_nm_reporting_a_problem_ends_the_hold():
    """A refusal on one link does not condemn the next one NM calls FULL.

    IPv4 is refused (cable out, NM still FULL over IPv6), so LIMITED. Then
    every link drops and NM says NONE itself; it comes back FULL on another
    network, and the adoption's first probe, right after link-up, times out.
    Without this the refusal seen on the old link would publish LIMITED there,
    blocking the network sources on evidence never gathered on that network
    until the loop's next pass, up to PROBE_INTERVAL_S later.
    """
    service, published = _recording_service()
    service._level = ConnectivityLevel.FULL
    service._nm_level = ConnectivityLevel.FULL
    service._nm_iface = make_nm_iface(get_connectivity=AsyncMock(return_value=NM_FULL))

    with patch.object(ConnectivityService, "_confirm_ipv4", _REAL_CONFIRM_IPV4):
        with _session_raising(_refused()):
            await service._periodic_check()
        assert service.level is ConnectivityLevel.LIMITED

        await service._adopt(NM_NONE, "NM signal")
        assert service.level is ConnectivityLevel.NONE

        with _session_raising(asyncio.TimeoutError()):
            await service._adopt(NM_FULL, "NM signal")

    assert service.level is ConnectivityLevel.FULL


async def test_an_nm_blip_during_a_black_hole_keeps_the_strike_downgrade():
    """NM reporting a problem ends a refusal, never the silence counted before it.

    The loop reaches LIMITED after INCONCLUSIVE_STRIKES silent probes (the
    black hole measured 2026-09-20). NM then blips to LIMITED and back to FULL
    on the same link, and the adoption's probe times out into the same hole.
    Without this the adoption publishes FULL: Spotify, Tidal, Qobuz, Radio and
    Podcast are offered again over a dead IPv4 path, and the loop needs
    INCONCLUSIVE_STRIKES more passes, about 3 minutes, to take it back.
    """
    service, published = _recording_service()
    service._level = ConnectivityLevel.FULL
    service._nm_level = ConnectivityLevel.FULL
    service._nm_iface = make_nm_iface(get_connectivity=AsyncMock(return_value=NM_FULL))

    with patch.object(ConnectivityService, "_confirm_ipv4", _REAL_CONFIRM_IPV4), _session_raising(
        asyncio.TimeoutError()
    ):
        for _ in range(INCONCLUSIVE_STRIKES):
            await service._periodic_check()
        assert service.level is ConnectivityLevel.LIMITED

        await service._adopt(NM_LIMITED, "NM signal")
        published.clear()
        await service._adopt(NM_FULL, "NM signal")

    assert service.level is ConnectivityLevel.LIMITED
    assert ConnectivityLevel.FULL not in published
