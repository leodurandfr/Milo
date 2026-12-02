"""
mpv controller via IPC socket, shared by the four mpv sources
"""
import asyncio
import contextlib
import json
import logging
import re
import time
from typing import Any, Callable, Dict, List, NamedTuple, Optional, Union
from pathlib import Path

from backend.shared.pidfd import ProcessWatch


# Reply deadline for a normal command.
COMMAND_TIMEOUT = 5.0

# Reply deadline for the liveness probe in connect(). A property read on an
# idle mpv answers immediately or not at all — waiting COMMAND_TIMEOUT for it
# only inflates the connect budget.
PROBE_TIMEOUT = 1.0

# How long connect() gives a *live* mpv to publish its socket on a start. It is
# not the latency of a cold start, which has no bound to give: mpv's socket
# comes once its 51 MB of libraries are read, 0.27 s warm, 1.08 s cold, 7.8 s
# with four other readers on the SD card. At 6.0 it killed the first radio of
# the boot of 2026-11-15 — mpv still alive, no socket yet, 6.1 s after exec,
# while the kiosk started and Navidrome scanned — and the retry took 0.0 s.
#
# So the wait follows the process (connect's `pid`) and ends the moment it
# exits; this only bounds one that lives and never answers, and is what the
# caller can spare: _do_start runs under AudioStateMachine.TRANSITION_TIMEOUT,
# of which _start_service_and_wait spends its settle delay and the last
# attempt a PROBE_TIMEOUT. A previous source slow to stop leaves less, and the
# transition's own guard then cuts first: the same failure, as start_timeout.
CONNECT_TIMEOUT = 12.0

# Budget for the deliberate re-attach in ensure_connected(). Distinct from
# CONNECT_TIMEOUT, which buys patience for a cold start where mpv was forked half
# a second ago and its socket may not exist yet. A play command has nothing to
# wait for: either mpv is listening now or systemd has not restarted it yet, and
# an honest immediate failure beats a frozen button.
#
# "One attempt" is spent, not inferred: ensure_connected passes this as the retry
# delay as well, so can_retry's `retry_delay + attempt_cost < timeout` is false on
# the first pass for every branch and for any attempt cost. It used to rest on
# PROBE_TIMEOUT being the reserve on all three branches, which stopped being true
# the moment the cheap branch got the reserve it actually costs.
RECONNECT_TIMEOUT = PROBE_TIMEOUT

# The longest line the link reads whole. asyncio's default (64 KiB) is what
# cut a Music Library queue past ~375 tracks: every queue edit reads mpv's
# `playlist` back, and that reply grows ~174 bytes an entry (measured on the
# unit 2026-11-22: 300 tracks read, 500 tracks were an 87 kB reply that never
# reached its caller, so the edit ended as a lost stream). 16 MiB is ~96,000
# entries, past any queue the unit opens one loadfile at a time. It is a
# ceiling, not an allocation: the reader holds only what mpv has sent. A queue
# past it is still read, entry by entry (get_playlist).
READ_LIMIT = 16 * 1024 * 1024

# The error a caller is answered with when mpv's reply was over READ_LIMIT:
# mpv answered, and the answer could not be taken in. Never one of mpv's own.
REPLY_OVER_LIMIT = "reply over the read limit"

# How much of a line over the limit is kept to tell what it was: its head
# names an event, its tail the request a reply answers.
_KEPT = 128
_EVENT_HEAD = re.compile(rb'^\s*\{\s*"event"\s*:\s*"([^"]*)"')
_REQUEST_ID = re.compile(rb'"request_id"\s*:\s*(\d+)')

# How many playlist entries get_playlist's fallback reads at once (two
# requests each): enough to keep the link busy, few enough that the replies
# of one batch arrive well inside COMMAND_TIMEOUT.
_ENTRY_BATCH = 500

# The event subscribers receive when a link ends, whoever ended it. mpv never
# sends it; nothing more arrives on that link afterwards.
LINK_LOST = "link-lost"

EventCallback = Callable[[Dict[str, Any], "MpvLink"], None]


class _OverLimit(NamedTuple):
    """A line longer than READ_LIMIT, read through to its end and not kept:
    its first and last bytes, and its length."""
    head: bytes
    tail: bytes
    size: int


async def _read_line(reader: asyncio.StreamReader) -> Union[bytes, _OverLimit]:
    """The next line, b"" at the end of the link.

    A line over the reader's limit is consumed to its newline, so the next
    one is intact, and comes back as an _OverLimit. readline() would discard
    the bytes it holds and leave the rest of the line to be read as the next
    one, with nothing left to say whose reply it was.
    """
    try:
        return await reader.readuntil(b"\n")
    except asyncio.IncompleteReadError as e:
        return e.partial
    except asyncio.LimitOverrunError as e:
        chunk = await reader.readexactly(e.consumed)
    head, tail, size = chunk[:_KEPT], chunk[-_KEPT:], len(chunk)
    while True:
        try:
            chunk = await reader.readuntil(b"\n")
        except asyncio.LimitOverrunError as e:
            chunk = await reader.readexactly(e.consumed)
            tail, size = (tail + chunk)[-_KEPT:], size + len(chunk)
            continue
        except asyncio.IncompleteReadError:
            return b""
        return _OverLimit(head, (tail + chunk)[-_KEPT:], size + len(chunk))


class MpvLink:
    """One IPC connection to mpv.

    Its identity is the generation token: every connect makes a new one, so an
    event or a reply is only as current as the link that carried it. Compare
    with `is`, never by value.
    """

    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        self.reader = reader
        self.writer = writer
        self.pending: Dict[int, asyncio.Future] = {}
        self.closed = False
        self.reader_task: Optional[asyncio.Task] = None


class MpvController:
    """
    Controls mpv via its JSON IPC socket.

    One reader task per link reads every line mpv sends: a reply resolves the
    future its `request_id` names, an event goes to every subscriber. Commands
    therefore never wait on each other, and events are delivered whether or not
    a command is in flight.
    """

    def __init__(self, ipc_socket_path: str = "/tmp/milo-radio-ipc.sock"):
        self.ipc_socket_path = ipc_socket_path
        self.logger = logging.getLogger(__name__)
        self._link: Optional[MpvLink] = None
        self._request_id = 0
        self._subscribers: List[EventCallback] = []
        # observe id -> property name, re-issued on every new link: mpv forgets
        # observations with the connection that made them.
        self._observed: Dict[int, str] = {}
        self._observe_id = 0
        # Launch-time --stream-lavf-o (HTTP reconnect options), captured on
        # first connect and toggled off for HLS in loadfile. None until captured.
        self._default_stream_lavf_o: Optional[Any] = None
        # Which scope (HLS or not) the current link's stream options are set
        # for: a queue appends one entry per track, and re-sending an
        # unchanged option doubled the round-trips before its first sound.
        self._stream_options_hls: Optional[bool] = None

    async def connect(
        self,
        timeout: float = CONNECT_TIMEOUT,
        retry_delay: float = 0.5,
        pid: Optional[int] = None,
    ) -> bool:
        """
        Connects to mpv IPC socket, retrying until `timeout` elapses.

        Bounded by a wall-clock deadline, not an attempt count: an attempt
        against a socket that exists but never answers costs a whole probe
        timeout, so counting attempts gave no usable upper bound (10 attempts
        could run for ~55s under a 10s caller budget). What the caller has is
        time, so that is what this spends.

        And by the process, when the caller names it: a dead mpv publishes no
        socket, so the wait ends the moment it exits rather than at the
        deadline, and the deadline only bounds a live one that never answers.

        Running out of that time is a warning, not an error. It is the one log
        line on this path under the `backend` hierarchy, which is what
        WebSocketLogHandler forwards to the UI banner wholesale (main.py) -- the
        source's own logger is rooted at `source` and raises nothing. So an
        ERROR here is a *second* user-facing report of a failure the state
        machine already reports as `service: failed` in the state, and being a
        raw log line it would reach App.vue's banner on top of it. The same
        reasoning, and the same conclusion, as AudioStateMachine's own
        "Transition failed" warning. What is genuinely broken still shouts: the
        unexpected-exception arm below stays an error.

        Every give-up says how long it actually waited, because that number is
        the only evidence from which the budget could ever be re-sized, and it
        is only produced by the boots that fail.

        Args:
            timeout: Total budget for the whole retry loop (seconds)
            retry_delay: Delay between attempts (seconds)
            pid: The mpv process the socket will be published by, as systemd
                names it (0: the unit has no process any more), or None when
                it cannot be named, which leaves the deadline alone.

        Returns:
            True if connection successful
        """
        started = time.monotonic()
        deadline = started + timeout

        # A connect over a live link replaces it rather than opening a second
        # socket beside it: each link carries a reader task, so a leaked link
        # would be a leaked task still delivering events.
        if self._link is not None:
            await self.disconnect()

        exited = asyncio.Event()
        watch: Optional[ProcessWatch] = None
        if pid == 0:
            exited.set()
        elif pid is not None:
            watch = ProcessWatch(pid, exited.set)

        def can_retry(attempt_cost: float) -> bool:
            """Room for another delay plus what the *next* attempt will cost.

            Per branch, not one reserve for all of them. An attempt that opens
            the socket and waits on mpv can burn a whole PROBE_TIMEOUT, so those
            branches keep it — and they are not the rare case: mpv does not
            unlink its IPC socket on SIGTERM and the unit carries
            RuntimeDirectoryPreserve=yes, so every restart that is not a first
            boot finds the previous file sitting there and is refused by it.

            The branch that only asks whether a path exists costs a stat. Made
            to reserve a probe as well, it stopped polling a whole PROBE_TIMEOUT
            early and gave up holding budget it was never going to spend: on the
            boot of 2026-09-01 the connect abandoned a cold mpv 5.08s into a
            6.0s budget. Same constants, the whole of them.
            """
            return time.monotonic() + retry_delay + attempt_cost < deadline

        async def pause() -> None:
            """`retry_delay`, cut short by the process exiting."""
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(exited.wait(), retry_delay)

        try:
            while True:
                if exited.is_set():
                    self.logger.warning(
                        f"mpv exited {time.monotonic() - started:.1f}s into the "
                        f"connect, before its IPC socket answered: {self.ipc_socket_path}"
                    )
                    return False
                try:
                    if not Path(self.ipc_socket_path).exists():
                        if can_retry(0.0):
                            await pause()
                            continue
                        self.logger.warning(
                            f"IPC socket never appeared in "
                            f"{time.monotonic() - started:.1f}s: {self.ipc_socket_path}"
                        )
                        return False

                    reader, writer = await asyncio.open_unix_connection(
                        self.ipc_socket_path, limit=READ_LIMIT
                    )
                    self._open_link(reader, writer)

                    # Verify mpv responds to commands before declaring connected
                    # Use get_property with idle-active (always available even when idle)
                    test_response = await self._send_command(
                        "get_property", "idle-active", timeout=PROBE_TIMEOUT
                    )
                    if test_response is None:
                        self.logger.debug("mpv socket connected but not responding, retrying...")
                        await self.disconnect()
                        if can_retry(PROBE_TIMEOUT):
                            await pause()
                            continue
                        self.logger.warning(
                            f"mpv never answered a command in "
                            f"{time.monotonic() - started:.1f}s"
                        )
                        return False

                    for observe_id, name in self._observed.items():
                        response = await self._send_command(
                            "observe_property", observe_id, name, timeout=PROBE_TIMEOUT
                        )
                        if response is None or response.get("error") != "success":
                            self.logger.warning(f"mpv did not re-observe '{name}' on the new link")

                    # Capture the launch-time reconnect options once, while mpv is
                    # pristine — loadfile clears them for HLS and restores this.
                    if self._default_stream_lavf_o is None:
                        self._default_stream_lavf_o = await self.get_property(
                            "stream-lavf-o", timeout=PROBE_TIMEOUT
                        )

                    self.logger.info(
                        f"Connected to mpv IPC socket in "
                        f"{time.monotonic() - started:.1f}s: {self.ipc_socket_path}"
                    )
                    return True

                except (ConnectionRefusedError, FileNotFoundError) as e:
                    if can_retry(PROBE_TIMEOUT):
                        self.logger.debug(f"Retry: {e}")
                        await pause()
                        continue
                    self.logger.warning(
                        f"Failed to connect to mpv in "
                        f"{time.monotonic() - started:.1f}s: {e}"
                    )
                    return False
                except Exception as e:
                    self.logger.error(f"Unexpected error connecting to mpv: {e}")
                    return False
        finally:
            if watch is not None:
                watch.close()

    def _open_link(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> MpvLink:
        """Make `reader`/`writer` the current link and start its reader task."""
        link = MpvLink(reader, writer)
        link.reader_task = asyncio.get_running_loop().create_task(self._read_loop(link))
        self._link = link
        self._stream_options_hls = None
        return link

    async def _read_loop(self, link: MpvLink) -> None:
        """Route every line mpv sends on `link`, until the link ends.

        A reply resolves the future its `request_id` names; a reply nobody waits
        for any more (its caller timed out) is dropped. An event goes to every
        subscriber. This is the link's only reader, so the end of this loop is
        the end of the link, whatever ended it.
        """
        try:
            while True:
                line = await _read_line(link.reader)
                if isinstance(line, _OverLimit):
                    self._over_limit(line, link)
                    continue
                if not line:
                    return
                try:
                    message = json.loads(line)
                except ValueError:
                    message = None
                if not isinstance(message, dict):
                    self.logger.warning(f"mpv sent a line that is not a JSON object: {line[:80]!r}")
                    continue
                if "event" in message:
                    self._dispatch(message, link)
                    continue
                future = link.pending.get(message.get("request_id"))
                if future is not None and not future.done():
                    future.set_result(message)
        except ConnectionError as e:
            self.logger.debug(f"mpv IPC read ended: {e}")
        except Exception as e:
            self.logger.error(f"mpv IPC reader failed, link dropped: {e}")
        finally:
            self._close_link(link)

    def _over_limit(self, line: _OverLimit, link: MpvLink) -> None:
        """A line over READ_LIMIT: answer the request it replied to, at once.

        Left to its deadline, the caller read the silence as a dead mpv — a
        queue edit on a long queue ended as a lost stream while mpv played on.
        mpv's input/ipc.c adds a reply's `data` before its `request_id` (read
        in the source, not measured on the unit), so the id is looked for in
        the tail; the head is searched too, should that order differ.
        An event over the limit is skipped: nobody waits on it.
        """
        event = _EVENT_HEAD.match(line.head)
        ids = _REQUEST_ID.findall(line.tail)[-1:] or _REQUEST_ID.findall(line.head)[:1]
        if event is not None or not ids:
            what = (
                f"a '{event.group(1).decode(errors='replace')}' event" if event
                else "a line naming no request"
            )
            self.logger.warning(
                f"mpv sent {what} of {line.size} bytes, over the "
                f"{READ_LIMIT}-byte read limit; skipped"
            )
            return
        request_id = int(ids[0])
        future = link.pending.get(request_id)
        if future is None or future.done():
            self.logger.debug(
                f"mpv's reply to request {request_id} was {line.size} bytes, over "
                f"the {READ_LIMIT}-byte read limit, and nobody waits on it; skipped"
            )
            return
        future.set_result(
            {"request_id": request_id, "error": REPLY_OVER_LIMIT, "size": line.size}
        )

    def _close_link(self, link: MpvLink) -> None:
        """End `link` once: release every caller waiting on it, then announce it.

        A waiting caller gets None at once rather than its whole reply deadline.
        """
        if link.closed:
            return
        link.closed = True
        if self._link is link:
            self._link = None
        for future in link.pending.values():
            if not future.done():
                future.set_result(None)
        link.writer.close()
        self._dispatch({"event": LINK_LOST}, link)

    def _dispatch(self, event: Dict[str, Any], link: MpvLink) -> None:
        """Hand one event to every subscriber, on the reader task.

        A subscriber that raises costs itself, not the link: this loop is the
        only thing routing replies, so letting the exception through would stop
        every command. Logged at error, because it is a bug in that consumer.
        """
        for callback in list(self._subscribers):
            try:
                callback(event, link)
            except Exception as e:
                self.logger.error(f"mpv event subscriber failed on '{event.get('event')}': {e}")

    def subscribe(self, callback: EventCallback) -> Callable[[], None]:
        """Receive every event mpv sends, and LINK_LOST when a link ends.

        `callback(event, link)` runs on the reader task, synchronously, so it must
        not block: a consumer with work to do queues it. `link` is the link the
        event arrived on — compare it with `is` against `self.link` to tell a
        current event from one of a link since replaced. A subscription outlives
        links. Returns the function that ends it.
        """
        self._subscribers.append(callback)

        def unsubscribe() -> None:
            with contextlib.suppress(ValueError):
                self._subscribers.remove(callback)

        return unsubscribe

    async def disconnect(self) -> None:
        """Close the current link, if any; subscribers get LINK_LOST."""
        link = self._link
        if link is None:
            return
        self._close_link(link)
        if link.reader_task is not None:
            link.reader_task.cancel()
            await asyncio.gather(link.reader_task, return_exceptions=True)
        try:
            await link.writer.wait_closed()
        except Exception as e:
            self.logger.debug(f"Error closing writer: {e}")
        self.logger.info("Disconnected from mpv IPC")

    @property
    def link(self) -> Optional[MpvLink]:
        """The live link, or None. Every connect makes a new one."""
        return self._link if self.is_connected else None

    @property
    def is_connected(self) -> bool:
        """Checks if connected to IPC socket.

        The reader task closes the link the moment it reads mpv's EOF, and
        at_eof() covers the instant before it has run: asyncio's eof_received()
        leaves the transport half-closed, so is_closing() alone stays False after
        mpv dies. That matters because three of the four monitor ticks issue no
        mpv I/O on an idle source, so nothing else would notice — leaving
        ensure_connected() blind on exactly the link it exists to repair.
        """
        link = self._link
        return (
            link is not None
            and not link.writer.is_closing()
            and not link.reader.at_eof()
        )

    async def ensure_connected(self) -> bool:
        """Re-open the IPC link before starting a playback session.

        The counterpart to is_connected: reads and transport commands go silent
        when the link is down (see _send_command), so starting playback is the
        one act that picks a fresh mpv back up — systemd puts one on the same
        socket path a few seconds after a crash. The short-circuit keeps a play
        command from replacing a link that works.
        """
        return self.is_connected or await self.connect(
            timeout=RECONNECT_TIMEOUT, retry_delay=RECONNECT_TIMEOUT
        )

    async def _send_command(
        self, command: str, *args, timeout: Optional[float] = None
    ) -> Optional[Dict[str, Any]]:
        """
        Sends a JSON IPC command to mpv and waits for its own reply.

        mpv IPC format: {"command": ["command_name", "arg1", "arg2"], "request_id": 1}
        The frame is written with no await before it, so frames leave in call
        order; the reply comes back through the reader task, matched by id, so
        commands in flight never wait on each other.

        Args:
            command: mpv command name
            *args: Command arguments
            timeout: Reply deadline (seconds), COMMAND_TIMEOUT when omitted;
                connect() passes a shorter one for its liveness probe so a
                wedged mpv can't eat its budget.

        Returns:
            JSON response from mpv, or None if error — including immediately
            when the link is down. See ensure_connected() for the re-attach.
        """
        link = self._link
        if link is None or not self.is_connected:
            # Deliberately does NOT re-open the link. A read that reconnects can
            # succeed against the *fresh idle* mpv systemd restarts seconds
            # later: is_connected then reads True, MpvAudioSource's disconnect
            # fallback never fires, and the rest of the tick answers from that
            # idle mpv. That is how podcast's `idle_active is True` branch
            # persisted a two-minutes-in episode as completed, with no banner and
            # no trace. Re-attaching belongs to a play command, which has a user
            # waiting and a way to report failure.
            self.logger.debug(f"mpv link down, dropping: {command}")
            return None

        self._request_id += 1
        request_id = self._request_id
        future = asyncio.get_running_loop().create_future()
        link.pending[request_id] = future
        try:
            try:
                frame = json.dumps({"command": [command, *args], "request_id": request_id})
                link.writer.write((frame + "\n").encode("utf-8"))
                await link.writer.drain()
            except Exception as e:
                self.logger.error(f"Error sending command to mpv: {e}")
                self._close_link(link)
                return None

            try:
                async with asyncio.timeout(COMMAND_TIMEOUT if timeout is None else timeout):
                    response = await future
            except TimeoutError:
                self.logger.debug(f"Timeout waiting for mpv response to: {command}")
                return None
        finally:
            link.pending.pop(request_id, None)

        if response is None:
            self.logger.debug(f"mpv socket closed while awaiting request {request_id}")
            return None
        error = response.get("error")
        if error == REPLY_OVER_LIMIT:
            asked = " ".join(str(arg) for arg in (command, *args))[:80]
            self.logger.warning(
                f"mpv's reply to '{asked}' was {response.get('size')} bytes, "
                f"over the {READ_LIMIT}-byte read limit"
            )
        # Only log real errors, not transient errors
        elif error not in ("success", None, "null", "property unavailable"):
            self.logger.warning(f"mpv command error: {error}")
        return response

    @staticmethod
    def _is_hls(url: str) -> bool:
        """True if the URL is an HLS playlist (.m3u8), ignoring query/fragment."""
        path = url.split("?", 1)[0].split("#", 1)[0]
        return path.lower().endswith(".m3u8")

    async def _apply_stream_options(self, url: str) -> None:
        """
        Scope mpv's --stream-lavf-o reconnect options per stream.

        The reconnect options are HTTP-stream options that keep an Icecast
        stream alive, but they stall HLS: ffmpeg reconnects at every segment
        EOF instead of advancing, so mpv never produces a first frame and the
        stream hangs in "loading" forever. Suppress them for .m3u8 (the HLS
        demuxer handles its own segment retries) and keep the launch defaults
        (captured in connect) otherwise. The systemd unit stays the single
        source of truth.
        """
        if not url:
            return
        hls = self._is_hls(url)
        if hls == self._stream_options_hls:
            return
        if hls:
            applied = await self.set_property("stream-lavf-o", "")
        elif self._default_stream_lavf_o is not None:
            applied = await self.set_property("stream-lavf-o", self._default_stream_lavf_o)
        else:
            return
        self._stream_options_hls = hls if applied else None

    async def _prepare_load(self, url: str, quiet: bool = False) -> bool:
        """Re-attach, scope the stream options, log the load. False: no mpv.

        `quiet` logs at debug: a queue appends one entry per track, and the
        caller says once what it is loading.
        """
        # Before _apply_stream_options, which always issues a round-trip: on a
        # link that dropped since the last command, that round-trip would be the
        # one to discover the death and every command after it would be dropped.
        if not await self.ensure_connected():
            return False
        await self._apply_stream_options(url)
        # Query string dropped, not truncated: the Music Library streams from
        # Navidrome over Subsonic token auth, so its URL carries
        # `u=<user>&t=<md5(password+salt)>&s=<salt>` — the token and the salt
        # that cracks it, on one INFO line, once per track. The path alone is
        # what a stream failure is diagnosed from.
        (self.logger.debug if quiet else self.logger.info)(
            "Loading stream: %s", url.split("?")[0][:100]
        )
        return True

    async def loadfile(
        self,
        url: str,
        *,
        start_s: Optional[float] = None,
        user_agent: Optional[str] = None,
        cookie: Optional[str] = None,
        mode: str,
    ) -> Optional[int]:
        """Load `url` and return the playlist entry id mpv gave it.

        The id is what `start-file` and `end-file` name, so it is how an event
        is matched to the load that caused it. `start_s` rides on the load as a
        per-file option: one command lands at the right second (measured on mpv
        0.40), no wait-then-seek. `user_agent` rides the same way, so it holds
        for this entry only and the next load is back on mpv's default (also
        measured on 0.40). `cookie` (`name=value`) rides the same way, as the
        entry's `http-header-fields` (measured 2026-12-02: sent on that load,
        gone from the next). mpv wants the index slot once options follow, and
        reads it for `insert-at` alone.

        Returns:
            The entry id, or None when there is no mpv, no answer or a refusal.
        """
        # The options string is comma-separated, unquoted: a comma in the agent
        # would cut it in two and hand mpv a stray option.
        if user_agent is not None and "," in user_agent:
            raise ValueError(f"user_agent cannot carry a comma: {user_agent!r}")
        # A line break would end the header and start another.
        if cookie is not None and ("\r" in cookie or "\n" in cookie):
            raise ValueError(f"cookie cannot carry a line break: {cookie!r}")
        if not await self._prepare_load(url, quiet=mode in ("append", "insert-next")):
            return None
        options = []
        if start_s is not None:
            options.append(f"start={start_s}")
        if user_agent is not None:
            options.append(f"user-agent={user_agent}")
        if cookie is not None:
            # `%n%` quotes the n bytes after it, so the header's colon, space
            # and `=` reach mpv as one value.
            header = f"Cookie: {cookie}"
            options.append(f"http-header-fields=%{len(header.encode())}%{header}")
        args = [url, mode, -1, ",".join(options)] if options else [url, mode]
        response = await self._send_command("loadfile", *args)

        if response is None:
            self.logger.info("loadfile returned None")
            return None
        error = response.get("error")
        if error != "success":
            if error in (None, "null", "property unavailable"):
                self.logger.info(f"loadfile answered without an entry: {error}")
            else:
                self.logger.error(f"loadfile failed with error: {error}")
            return None
        data = response.get("data")
        return data.get("playlist_entry_id") if isinstance(data, dict) else None

    async def observe(self, property_name: str) -> Optional[int]:
        """Have mpv push `property_name` as `property-change` events.

        mpv sends the current value at once, then every change, each carrying
        the returned id. The observation outlives the link — connect() re-issues
        it on every new one, since mpv forgets it with the connection — and
        observing a name twice is the same observation.

        Returns:
            The observation id, or None if mpv did not take it.
        """
        for observe_id, name in self._observed.items():
            if name == property_name:
                return observe_id
        self._observe_id += 1
        observe_id = self._observe_id
        response = await self._send_command("observe_property", observe_id, property_name)
        if response is None or response.get("error") != "success":
            return None
        self._observed[observe_id] = property_name
        return observe_id

    async def stop(self) -> bool:
        """
        Stops current playback

        Returns:
            True if command sent successfully
        """
        self.logger.info("Stopping playback")
        response = await self._send_command("stop")
        return response is not None and response.get('error') == 'success'

    async def get_property(
        self, property_name: str, timeout: Optional[float] = None
    ) -> Optional[Any]:
        """
        Gets an mpv property

        Args:
            property_name: Property name (e.g.: "pause", "volume", "metadata")
            timeout: Reply deadline (seconds), COMMAND_TIMEOUT when omitted

        Returns:
            Property value or None
        """
        response = await self._send_command("get_property", property_name, timeout=timeout)
        if response and response.get('error') == 'success':
            return response.get('data')
        return None

    async def get_playlist(self) -> Optional[List[Dict[str, Any]]]:
        """mpv's playlist, in order: each entry's `id` and `filename` at least.

        One read of `playlist` — a reply of ~174 bytes an entry, so a long
        queue is a long line (READ_LIMIT). Past the limit, the same answer is
        read entry by entry (`playlist-count`, then each `playlist/N/id` and
        `playlist/N/filename`, per mpv's manual), `_ENTRY_BATCH` entries in
        flight at a time so neither the requests waiting nor any read's
        deadline grows with the queue: the playlist of a live mpv is never
        unreadable for its length alone. The fallback starts past ~96,000
        entries and its speed there has not been measured on the unit.

        Returns:
            The entries, or None when mpv did not answer every read.
        """
        response = await self._send_command("get_property", "playlist")
        if response is None:
            return None
        if response.get("error") == "success":
            data = response.get("data")
            return data if isinstance(data, list) else None
        if response.get("error") != REPLY_OVER_LIMIT:
            return None
        count = await self.get_property("playlist-count")
        if not isinstance(count, int) or isinstance(count, bool):
            return None
        entries: List[Dict[str, Any]] = []
        for first in range(0, count, _ENTRY_BATCH):
            indexes = range(first, min(first + _ENTRY_BATCH, count))
            values = await asyncio.gather(*(
                self.get_property(f"playlist/{index}/{key}")
                for index in indexes for key in ("id", "filename")
            ))
            if any(value is None for value in values):
                return None
            entries.extend(
                {"id": values[2 * n], "filename": values[2 * n + 1]}
                for n in range(len(indexes))
            )
        return entries

    async def get_metadata(self) -> Dict[str, str]:
        """
        Get current in-band stream metadata (ICY / HLS tags).

        Polled from the monitor tick (cheap local IPC); `observe("metadata")`
        could push it instead.
        mpv exposes the ICY StreamTitle as `icy-title` and the station name as
        `icy-name`; HLS ID3 tags surface under their own keys.

        Returns:
            Lowercased-key dict of string metadata values (non-string values
            dropped), or an empty dict when mpv reports no metadata.
        """
        raw = await self.get_property("metadata")
        if not isinstance(raw, dict):
            return {}
        return {
            str(key).lower(): value
            for key, value in raw.items()
            if isinstance(value, str)
        }

    async def set_property(self, property_name: str, value: Any) -> bool:
        """
        Sets an mpv property

        Args:
            property_name: Property name
            value: New value

        Returns:
            True if successful
        """
        response = await self._send_command("set_property", property_name, value)
        return response is not None and response.get('error') == 'success'

    async def pause(self) -> bool:
        """
        Pauses playback

        Returns:
            True if successful
        """
        return await self.set_property("pause", True)

    async def resume(self) -> bool:
        """
        Resumes playback

        Returns:
            True if successful
        """
        return await self.set_property("pause", False)

    async def seek(self, position: float) -> bool:
        """
        Seeks to a specific position

        Args:
            position: Position in seconds

        Returns:
            True if successful
        """
        response = await self._send_command("seek", position, "absolute")
        return response is not None and response.get('error') == 'success'

    async def seek_by(self, seconds: float) -> bool:
        """Move the playhead by `seconds` from wherever mpv has it.

        Measured on mpv 0.40: relative seeks add up, even several sent before
        the first is answered; time-pos reads the target as soon as the reply
        arrives; below 0 lands on 0, and past the end ends the file (`end-file
        eof`), as a seek to the duration does. Refused, like any seek, before
        the file is open.
        """
        response = await self._send_command("seek", seconds, "relative")
        return response is not None and response.get('error') == 'success'

    # === Playlist (gapless queue) ===

    async def play_index(self, index: int) -> bool:
        """Start playlist entry `index` (0-based). mpv ends the current entry
        with `end-file reason=stop` and sends `start-file` for this one."""
        response = await self._send_command("playlist-play-index", index)
        return response is not None and response.get('error') == 'success'

    async def remove_entry(self, index: int) -> bool:
        """Remove playlist entry `index` (0-based) without touching the others."""
        response = await self._send_command("playlist-remove", index)
        return response is not None and response.get('error') == 'success'

    async def move_entry(self, index: int, to: int) -> bool:
        """Move playlist entry `index` so that it ends at position `to` (0-based).

        `playlist-move i1 i2` puts the entry in i2's place, before the entry
        there, so moved down it lands at i2 - 1 (measured on mpv 0.40: 1 -> 4
        leaves it at 3): a final position past `index` is sent as `to + 1`.
        Every entry keeps its id, and moving the entry playing does not
        interrupt it."""
        response = await self._send_command("playlist-move", index, to + 1 if index < to else to)
        return response is not None and response.get('error') == 'success'
