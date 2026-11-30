"""A request the source's own stop cuts is "Spotify stopped", not "Spotify is
not reachable".

Measured 2026-11-30 15:44: Spotify selected from the iPhone and Radio selected
back 1 s later. The kiosk was loading the Spotify home, and closing the library
cut its requests to go-librespot and to Spotify's home service. Each one was
logged at warning as an unreachable Spotify, so errors.log and the logs page
reported a network fault that was really the user's own switch.

go-librespot here is a real HTTP server on localhost, because what is under
test is aiohttp's own behaviour: what a request raises when the session it was
sent on closes under it. A fake session would only test the fake.
"""
import asyncio
import logging
import socket

import pytest
from aiohttp import web

from backend.sources.spotify import library as library_module
from backend.sources.spotify.library import (
    SpotifyLibrary, SpotifyLibraryError, SpotifyStopped, SpotifyUnavailable,
)


class Librespot:
    """go-librespot's API, on a local port: /token answers at once unless told
    to hang, and every other path hangs until the test lets it go, so a
    request is in flight when the library closes."""

    def __init__(self, token_hangs: bool) -> None:
        self.token_hangs = token_hangs
        self.received = asyncio.Event()
        self.release = asyncio.Event()
        self._runner = None
        self.url = None

    async def _hang(self, request: web.Request) -> web.Response:
        self.received.set()
        await self.release.wait()
        return web.json_response({})

    async def _token(self, request: web.Request) -> web.Response:
        if self.token_hangs:
            return await self._hang(request)
        return web.json_response({"token": "a-token"})

    async def __aenter__(self) -> "Librespot":
        app = web.Application()
        app.router.add_post("/token", self._token)
        app.router.add_route("*", "/{tail:.*}", self._hang)
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        site = web.TCPSite(self._runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        self.url = f"http://127.0.0.1:{port}"
        return self

    async def __aexit__(self, *exc) -> None:
        self.release.set()
        await self._runner.cleanup()


async def _cut_by_stop(library: SpotifyLibrary, daemon: Librespot, call):
    """Run `call` until the daemon holds it, close the library as the source's
    stop does, and return what `call` raised."""
    task = asyncio.create_task(call)
    await asyncio.wait_for(daemon.received.wait(), 5)
    await library.close()
    with pytest.raises(Exception) as raised:
        await asyncio.wait_for(task, 5)
    return raised.value


async def test_a_daemon_request_cut_by_the_stop_is_a_stop():
    """The followed artists the home was reading when Radio was selected back."""
    async with Librespot(token_hangs=False) as daemon:
        library = SpotifyLibrary()
        library.open(daemon.url)
        error = await _cut_by_stop(library, daemon, library.followed_artists())
    assert isinstance(error, SpotifyStopped)
    assert str(error) == "Spotify stopped"


async def test_a_daemon_that_refuses_is_still_unreachable():
    """A refused connection is not a stop: the library is still open, and the
    daemon is really gone (a crash, a profile switch restarting it)."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    library = SpotifyLibrary()
    library.open(f"http://127.0.0.1:{port}")
    try:
        with pytest.raises(SpotifyUnavailable) as raised:
            await library.followed_artists()
    finally:
        await library.close()
    assert not isinstance(raised.value, SpotifyStopped)
    assert str(raised.value) == "Spotify is not reachable"


async def test_spotifys_service_cut_by_the_stop_is_a_stop_not_a_refusal(monkeypatch):
    """The home service read through the internet session. Before, a stop
    there was a SpotifyLibraryError, "Spotify's home service unreachable:
    ClientConnectionError", which reads as Spotify's servers failing."""
    async with Librespot(token_hangs=False) as daemon:
        monkeypatch.setattr(library_module, "HOME_URL", f"{daemon.url}/homeview")
        library = SpotifyLibrary()
        library.open(daemon.url)
        error = await _cut_by_stop(library, daemon, library.home("fr"))
    assert isinstance(error, SpotifyStopped)
    assert not isinstance(error, SpotifyLibraryError)


async def test_a_shelf_title_cut_by_the_stop_is_logged_at_info(caplog):
    """The 15:44 line, "Spotify artists: Spotify is not reachable; their
    shelves keep plain titles". It went to errors.log at warning. A stop now
    stays below the level errors.log and the logs page read."""
    caplog.set_level(logging.DEBUG, logger="source.spotify.library")
    async with Librespot(token_hangs=True) as daemon:
        library = SpotifyLibrary()
        library.open(daemon.url)
        task = asyncio.create_task(library.artist_summaries(["5iUnvXddCpOrbWKm7QMr6o"]))
        await asyncio.wait_for(daemon.received.wait(), 5)
        await library.close()
        assert await asyncio.wait_for(task, 5) == {}
    records = [r for r in caplog.records if r.name == "source.spotify.library"]
    assert [(r.levelno, r.getMessage()) for r in records] == [
        (logging.INFO, "Spotify artists: Spotify stopped; their shelves keep plain titles"),
    ]
