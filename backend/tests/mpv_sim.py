"""mpv as the four mpv sources see it, modelled on what mpv 0.40 was measured to do.

One in-memory player behind MpvController's public surface — both the polled
reads the sources used to make and the events they now consume — so a test
drives the outside world once and any source implementation sees one
consistent truth. Every behaviour below was observed on the unit, in the
measurements taken before and during the source refactor:

- `loadfile … append` plays nothing and answers the new entry's id;
  `replace` clears the playlist and starts the file; per-entry `start=` and
  `pause=yes` apply when that entry starts, and the pause is the entry's own
  (the next entry starts unpaused). `insert-next` puts the entry right after
  the current one, or with none, first in a playlist that never played and
  last after one played to its end (measured 2026-11-09, mpv 0.40). Any other
  mode raises: a mode modelled as an append would pass a test with its
  entries in the wrong place.
- `playlist-move` moves an entry under its id, with no event; the entry
  playing goes on playing (measured 2026-11-09). The sim takes the final
  position, as MpvController.move_entry does.
- An entry that starts sends `start-file`; opening it sends `file-loaded`, a
  `seek` when it starts past 0, and `playback-restart` — paused or not.
- A jump (`playlist-play-index`) or a `stop` ends the current entry with
  `end-file reason=stop`; a file that cannot be read ends with
  `reason=error` before any `playback-restart`; the last entry ending sends
  `idle`, then `idle-active` true (0.4 s after its `end-file`, once the sound
  it held has played — modelled only with `drain`, else at once); an entry
  started from idle sends `idle-active` false after its `start-file`.
  mpv moves on to the next entry (`end-file eof`, then `start-file`) about
  0.35 s before the end that is heard (measured 2026-11-09): a command sent in
  that window finds the next entry current. Tests place that moment
  themselves, with `ends()`.
- `loop-playlist` (inf) starts the playlist over after its last entry:
  `end-file eof`, then `start-file` of the first entry, under the same ids.
  An entry that failed is tried again on the next pass; mpv gives up — goes
  idle instead of starting over — once every entry has failed.
  `loop-file` (a count) takes the file back to its start instead of ending it:
  `seek`, `remaining-file-loops` one lower, `playback-restart` — no end-file,
  no start-file. `remaining-file-loops` is the option's value again at every
  file start and on every set (0 for `no`). Both options survive a `stop`.
  (Measured 2026-10-04, mpv 0.40 with a null audio output.)
- `playlist-remove` of the entry playing ends it with `end-file
  reason=stop`, then starts the entry after it — the first one again under
  `loop-playlist` — or, with none, goes idle at once (`idle`, `idle-active`
  true). `playlist` lists each entry's `filename` and `id`, with `current`
  and `playing` true on the one playing; `playlist-playing-pos` is -1 while
  idle. (Measured 2026-11-01, mpv 0.40 with a null audio output.)
- A seek before the file is open is refused (measured 3/3).
- A stream that stops delivering sets `paused-for-cache` and sends nothing
  else (measured: 155 s before an `eof`, never for a stalled socket).
- A link that dies sends LINK_LOST to subscribers; reads answer None.
- A playlist file (`.pls`, `.m3u`) handed to `loadfile`, with the radio unit's
  `reconnect_at_eof=1`, is fetched again at every EOF instead of being
  expanded when its server answers without Range (Icecast, SomaFM): `start-file`,
  then nothing ever opens. Expanded (`loops_on_playlists` False), it ends with
  `end-file reason=redirect` naming the entry mpv inserts in its place
  (`playlist_insert_id`, `playlist_insert_num_entries` 1), which starts next.
  (Measured 2026-10-30, mpv 0.40 with the radio unit's options.)

- On the IPC socket (`MpvSimServer`), every reply is one JSON line, and
  `playlist` lists every entry on that one line (~174 bytes an entry with
  Navidrome's stream URLs: 87 kB for 500 tracks, measured 2026-11-22).

Not measured on the unit, and modeled from mpv's own text until a raw reply
is recorded: the reply's key order, `data` first, then `request_id` and
`error` (read in mpv's input/ipc.c); each entry readable alone, as
`playlist/N/id` and `playlist/N/filename`, and a property with no value
answering `property unavailable` (mpv's manual).

Events reach subscribers synchronously, as the controller's reader task hands
them over. What happens *when* is the test's to say: an entry that starts
waits for `opens()` unless `auto_open` is set, a stall waits for `stalls()`.
"""
import asyncio
import json
import re
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional

from backend.shared.mpv import LINK_LOST


@dataclass(eq=False)
class Entry:
    id: int
    url: str
    options: Dict[str, str] = field(default_factory=dict)
    failed: bool = False


class SimLink:
    """One IPC connection; compared by identity like MpvLink."""


class MpvSim:
    def __init__(self, *, auto_open: bool = True) -> None:
        self.auto_open = auto_open
        # True: the last entry's end leaves mpv playing out the sound it holds,
        # idle only at `drained()` — or at the next command, which finds it so.
        self.drain = False
        self._draining = False
        # Where `insert-next` goes with no current entry (see loadfile).
        self._ever_started = False
        self._played_out = False
        self.accept = True                 # False: every command is refused
        self.broken: Dict[str, str] = {}   # url fragment -> file_error
        self.durations: Dict[str, float] = {}
        self.default_duration: Optional[float] = 1800.0
        self.metadata: Dict[str, str] = {}
        self.playlists: Dict[str, str] = {}  # url fragment -> the stream it lists
        self.loops_on_playlists = True     # reconnect_at_eof on a server without Range
        self.playlist: List[Entry] = []
        self.current: Optional[Entry] = None
        self.opened = False
        self.position: Optional[float] = None
        self.paused = False
        self.stalled = False
        self.remaining_loops = 0           # remaining-file-loops (loop-file)
        self.props: Dict[str, Any] = {}    # anything else a source sets
        self._next_id = 0
        self._link: Optional[SimLink] = None
        self._subscribers: List[Callable] = []
        self._observed: List[str] = []
        self.sent: List[tuple] = []        # every command, for assertions
        self.connected_once = False

    # === Scenario side: what the test says the world does ===

    async def opens(self) -> None:
        """The current entry's file opens and playback restarts."""
        if self.current is None or self.opened:
            return
        self.opened = True
        self.stalled = False
        self._emit({"event": "file-loaded"})
        if float(self.current.options.get("start", 0) or 0) > 0:
            self._emit({"event": "seek"})
        self._emit_prop("paused-for-cache", False)
        self._emit({"event": "playback-restart"})

    async def ends(self, reason: str = "eof", file_error: Optional[str] = None) -> None:
        """The current entry ends; mpv moves to the next one or goes idle —
        or, looping the file, starts it over."""
        if self.current is None:
            return
        if reason == "eof" and self.remaining_loops:
            # -1 is `inf`: it loops and says nothing.
            if self.remaining_loops > 0:
                self.remaining_loops -= 1
            self.position = 0.0
            self._emit({"event": "seek"})
            if self.remaining_loops >= 0:
                self._emit_prop("remaining-file-loops", self.remaining_loops)
            self._emit({"event": "playback-restart"})
            return
        self._end_current(reason, file_error)
        self._advance()

    async def fails(self, file_error: str = "loading failed") -> None:
        await self.ends("error", file_error)

    async def drained(self) -> None:
        """The last of the sound has played: mpv goes idle (with `drain`)."""
        self._finish_drain()

    async def stalls(self) -> None:
        """The stream stops delivering: the cache runs dry."""
        self.stalled = True
        self._emit_prop("paused-for-cache", True)

    async def recovers(self) -> None:
        self.stalled = False
        self._emit_prop("paused-for-cache", False)

    def playhead(self, seconds: float) -> None:
        self.position = seconds

    async def dies(self) -> None:
        """mpv goes away: the link ends, everything after it answers None."""
        link, self._link = self._link, None
        self.playlist, self.current, self.opened = [], None, False
        if link is not None:
            self._dispatch({"event": LINK_LOST}, link)

    # === MpvController's surface ===

    async def connect(self, *a, **k) -> bool:
        self._link = SimLink()
        self.connected_once = True
        return True

    async def ensure_connected(self) -> bool:
        return self.is_connected or await self.connect()

    async def disconnect(self) -> None:
        link, self._link = self._link, None
        if link is not None:
            self._dispatch({"event": LINK_LOST}, link)

    @property
    def is_connected(self) -> bool:
        return self._link is not None

    @property
    def link(self) -> Optional[SimLink]:
        return self._link

    def subscribe(self, callback: Callable) -> Callable[[], None]:
        self._subscribers.append(callback)

        def unsubscribe() -> None:
            if callback in self._subscribers:
                self._subscribers.remove(callback)
        return unsubscribe

    async def observe(self, name: str) -> Optional[int]:
        if not self.is_connected:
            return None
        if name not in self._observed:
            self._observed.append(name)
        self._emit({"event": "property-change", "name": name, "data": self._read(name)})
        return self._observed.index(name) + 1

    async def get_property(self, name: str, timeout: Optional[float] = None) -> Any:
        if not self.is_connected:
            return None
        return self._read(name)

    async def get_playlist(self) -> Optional[List[Dict[str, Any]]]:
        return self._read("playlist") if self.is_connected else None

    async def set_property(self, name: str, value: Any) -> bool:
        self.sent.append(("set_property", name, value))
        if not self._ok():
            return False
        if name == "pause":
            self._set_pause(bool(value))
        elif name == "loop-file":
            self.props[name] = value
            self._arm_file_loops()
        else:
            self.props[name] = value
        return True

    async def get_metadata(self) -> Dict[str, str]:
        return dict(self.metadata) if self.is_connected else {}

    async def pause(self) -> bool:
        return await self.set_property("pause", True)

    async def resume(self) -> bool:
        return await self.set_property("pause", False)

    async def seek(self, position: float) -> bool:
        self.sent.append(("seek", position))
        if not self._ok() or self.current is None or not self.opened:
            return False
        self.position = float(position)
        self._emit({"event": "seek"})
        self._emit({"event": "playback-restart"})
        return True

    async def seek_by(self, seconds: float) -> bool:
        """Relative seek: from mpv's own playhead, 0 at the bottom, the end of
        the file past the top (measured: `end-file eof`, then the next entry)."""
        self.sent.append(("seek_by", seconds))
        if not self._ok() or self.current is None or not self.opened:
            return False
        target = max(0.0, (self.position or 0.0) + seconds)
        duration = self._duration()
        if duration is not None and target >= duration:
            self._emit({"event": "seek"})
            self._end_current("eof")
            self._advance()
            return True
        self.position = target
        self._emit({"event": "seek"})
        self._emit({"event": "playback-restart"})
        return True

    async def stop(self) -> bool:
        self.sent.append(("stop",))
        if not self._ok():
            return False
        self._finish_drain()
        if self.current is not None:
            self._end_current("stop")
        self.playlist = []
        self._ever_started = self._played_out = False
        self._go_idle()
        return True

    async def loadfile(self, url: str, *, start_s: Optional[float] = None,
                       user_agent: Optional[str] = None, cookie: Optional[str] = None,
                       mode: str) -> Optional[int]:
        self.sent.append(("loadfile", url, mode, start_s))
        if not self._ok():
            return None
        options = {}
        if start_s is not None:
            options["start"] = str(start_s)
        if user_agent is not None:
            options["user-agent"] = user_agent
        if cookie is not None:
            options["cookie"] = cookie
        if mode not in ("replace", "append", "insert-next"):
            raise ValueError(f"loadfile mode {mode!r} is not modelled")
        self._finish_drain()
        self._next_id += 1
        entry = Entry(self._next_id, url, options)
        if mode == "replace":
            if self.current is not None:
                self._end_current("stop")
            self.playlist = [entry]
            self._start(entry)
        elif mode == "append":
            self.playlist.append(entry)
        elif self.current in self.playlist:
            self.playlist.insert(self.playlist.index(self.current) + 1, entry)
        elif self._played_out:
            self.playlist.append(entry)
        elif not self._ever_started or not self.playlist:
            self.playlist.insert(0, entry)
        else:
            raise ValueError("insert-next into a playlist that stopped short: not measured")
        return entry.id

    async def play_index(self, index: int) -> bool:
        self.sent.append(("play_index", index))
        if not self._ok():
            return False
        return self._play_index(index)

    async def remove_entry(self, index: int) -> bool:
        self.sent.append(("remove_entry", index))
        if not self._ok() or not 0 <= index < len(self.playlist):
            return False
        self._finish_drain()
        if self.playlist.pop(index) is self.current:
            self._end_current("stop")
            if index < len(self.playlist):
                self._start(self.playlist[index])
            elif self.playlist and self.props.get("loop-playlist") not in (None, "no"):
                self._start(self.playlist[0])
            else:
                self._go_idle()
        return True

    async def move_entry(self, index: int, to: int) -> bool:
        self.sent.append(("move_entry", index, to))
        if not self._ok() or not (0 <= index < len(self.playlist) and 0 <= to < len(self.playlist)):
            return False
        self._finish_drain()
        self.playlist.insert(to, self.playlist.pop(index))
        return True

    # === The model ===

    def _ok(self) -> bool:
        return self.accept and self.is_connected

    def _read(self, name: str) -> Any:
        entry = re.fullmatch(r"playlist/(\d+)/(id|filename)", name)
        if entry is not None:
            index = int(entry.group(1))
            if index >= len(self.playlist):
                return None
            return self.playlist[index].id if entry.group(2) == "id" else self.playlist[index].url
        playing_file = self.current is not None and self.opened
        position = self.playlist.index(self.current) if self.current in self.playlist else -1
        values = {
            "pause": self.paused,
            "idle-active": self.current is None,
            "core-idle": self.paused or not playing_file or self.stalled,
            "paused-for-cache": self.stalled if self.current is not None else None,
            "playback-time": self.position if playing_file else None,
            "time-pos": self.position if playing_file else None,
            "duration": self._duration() if playing_file else None,
            "playlist-pos": position,
            "playlist-playing-pos": position,
            "playlist-count": len(self.playlist),
            "playlist": [
                {"filename": entry.url, "id": entry.id,
                 **({"current": True, "playing": True} if entry is self.current else {})}
                for entry in self.playlist
            ],
            "metadata": dict(self.metadata),
            "remaining-file-loops": self.remaining_loops,
        }
        return values[name] if name in values else self.props.get(name)

    def _duration(self) -> Optional[float]:
        for fragment, seconds in self.durations.items():
            if fragment in self.current.url:
                return seconds
        return self.default_duration

    def _play_index(self, index: int) -> bool:
        if not 0 <= index < len(self.playlist):
            return False
        self._finish_drain()
        if self.current is not None:
            self._end_current("stop")
        self._start(self.playlist[index])
        return True

    def _start(self, entry: Entry) -> None:
        was_idle = self.current is None
        self.current, self.opened, self.stalled = entry, False, False
        self._ever_started, self._played_out = True, False
        self.position = float(entry.options.get("start", 0) or 0)
        self._emit({"event": "start-file", "playlist_entry_id": entry.id})
        if was_idle:
            self._emit_prop("idle-active", False)
        self._arm_file_loops()
        inner = next((url for frag, url in self.playlists.items() if frag in entry.url), None)
        if inner is not None:
            if not self.loops_on_playlists:
                self._redirect(entry, inner)
            return
        broken = next((err for frag, err in self.broken.items() if frag in entry.url), None)
        if broken is not None:
            self._end_current("error", broken)
            self._advance()
            return
        if self.auto_open:
            self.opened = True
            self._emit({"event": "file-loaded"})
            if self.position:
                self._emit({"event": "seek"})
            self._emit_prop("paused-for-cache", False)
            self._emit({"event": "playback-restart"})

    def _redirect(self, entry: Entry, url: str) -> None:
        """mpv expanded the playlist `entry` was: the stream it lists takes its
        place under a new id, and starts."""
        self._next_id += 1
        inserted = Entry(self._next_id, url)
        self._emit({
            "event": "end-file", "reason": "redirect", "playlist_entry_id": entry.id,
            "playlist_insert_id": inserted.id, "playlist_insert_num_entries": 1,
        })
        self.playlist[self.playlist.index(entry)] = inserted
        self._start(inserted)

    def _end_current(self, reason: str, file_error: Optional[str] = None) -> None:
        entry = self.current
        if reason == "error":
            entry.failed = True
        event = {"event": "end-file", "reason": reason, "playlist_entry_id": entry.id}
        if file_error:
            event["file_error"] = file_error
        self._emit(event)

    def _advance(self) -> None:
        index = self.playlist.index(self.current) if self.current in self.playlist else -1
        if 0 <= index < len(self.playlist) - 1:
            self._start(self.playlist[index + 1])
        elif (
            self.playlist and self.props.get("loop-playlist") not in (None, "no")
            and not all(entry.failed for entry in self.playlist)
        ):
            self._start(self.playlist[0])
        elif self.drain:
            self._draining, self.opened, self._played_out = True, False, True
        else:
            self._played_out = True
            self._go_idle()

    def _finish_drain(self) -> None:
        if self._draining:
            self._draining = False
            self._go_idle()

    def _arm_file_loops(self) -> None:
        """`remaining-file-loops` takes the option's value (announced on a change)."""
        loops = self.props.get("loop-file")
        value = 0 if loops in (None, "no") else -1 if loops == "inf" else int(loops)
        if value != self.remaining_loops:
            self.remaining_loops = value
            self._emit_prop("remaining-file-loops", value)

    def _go_idle(self) -> None:
        was_busy = self.current is not None
        self.current, self.opened, self.position = None, False, None
        if was_busy:
            self._emit({"event": "idle"})
            self._emit_prop("idle-active", True)

    def _set_pause(self, value: bool) -> None:
        if value != self.paused:
            self.paused = value
            self._emit_prop("pause", value)

    def _emit_prop(self, name: str, value: Any) -> None:
        if name in self._observed:
            self._emit({"event": "property-change", "name": name, "data": value})

    def _emit(self, event: Dict[str, Any]) -> None:
        if self._link is not None:
            self._dispatch(event, self._link)

    def _dispatch(self, event: Dict[str, Any], link: SimLink) -> None:
        for callback in list(self._subscribers):
            callback(event, link)


class MpvSimServer:
    """An MpvSim behind mpv's JSON IPC, on a real Unix socket.

    For the one thing the sim cannot show from behind the controller's
    surface: what the bytes of the wire do to the real MpvController (a reply
    as long as a queue). Every frame the controller sends is handed to the
    sim's own method, so a test over the socket and a test on the sim meet
    the same mpv; an event the sim emits is written before the reply of the
    command that caused it. The sim dying hangs up.
    """

    def __init__(self, sim: MpvSim, path: str) -> None:
        self.sim = sim
        self.path = path
        self.longest_line = 0       # bytes, the longest line written
        self._server: Optional[asyncio.AbstractServer] = None
        self._writers: List[asyncio.StreamWriter] = []

    async def start(self) -> None:
        self._server = await asyncio.start_unix_server(self._serve, self.path)

    async def stop(self) -> None:
        for writer in self._writers:
            writer.close()
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()

    def _write(self, writer: asyncio.StreamWriter, message: Dict[str, Any]) -> None:
        line = (json.dumps(message, separators=(",", ":")) + "\n").encode()
        self.longest_line = max(self.longest_line, len(line))
        if not writer.is_closing():
            writer.write(line)

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self._writers.append(writer)
        await self.sim.connect()

        def on_event(event: Dict[str, Any], _link: Any) -> None:
            if event.get("event") == LINK_LOST:
                writer.close()
            else:
                self._write(writer, event)

        unsubscribe = self.sim.subscribe(on_event)
        try:
            while line := await reader.readline():
                request = json.loads(line)
                data, error = await self._run(request["command"])
                reply = {} if error != "success" else {"data": data}
                self._write(writer, {**reply, "request_id": request["request_id"], "error": error})
                await writer.drain()
        except ConnectionError:
            return
        finally:
            unsubscribe()
            writer.close()

    async def _run(self, command: List[Any]) -> tuple:
        """(data, error) for one frame, as mpv answers it."""
        name, args = command[0], command[1:]
        sim = self.sim
        if name == "get_property":
            value = await sim.get_property(args[0])
            return (value, "success") if value is not None else (None, "property unavailable")
        if name == "loadfile":
            options = dict(o.split("=", 1) for o in args[3].split(",")) if len(args) > 3 else {}
            start = options.get("start")
            entry = await sim.loadfile(
                args[0], mode=args[1], start_s=float(start) if start is not None else None,
            )
            return ({"playlist_entry_id": entry}, "success") if entry is not None else (None, "error running command")
        if name == "playlist-move":
            # mpv's `playlist-move i1 i2` puts i1 before i2; the sim takes
            # the final position (MpvController.move_entry sends the inverse).
            index, before = args
            done = await sim.move_entry(index, before - 1 if index < before else before)
        else:
            calls = {
                "set_property": lambda: sim.set_property(*args),
                "observe_property": lambda: sim.observe(args[1]),
                "stop": sim.stop,
                "playlist-play-index": lambda: sim.play_index(*args),
                "playlist-remove": lambda: sim.remove_entry(*args),
                "seek": lambda: (sim.seek if args[1] == "absolute" else sim.seek_by)(args[0]),
            }
            if name not in calls:
                raise ValueError(f"mpv command {name!r} is not modeled")
            done = await calls[name]()
        return (None, "success") if done not in (None, False) else (None, "error running command")
