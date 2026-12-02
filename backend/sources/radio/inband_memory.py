# backend/sources/radio/inband_memory.py
"""
What each station's in-band titles were seen to do, kept across sessions and
restarts.

Two facts per station, both learned while it plays:

* **It sends titles.** A station whose stream named a song once is a station
  that names its songs. The radio's Shazam fallback starts when the stream
  stays without a title past a short grace, and a tune can open on an intro
  that carries none: measured 2026-12-02 on Generations Funk
  (gene-wr05.ice.infomaniak.ch), about 20 s of intro under `StreamTitle=''`
  before the live audio and its title, which started Shazam on a station that
  names every song (and fingerprinted the intro). A station remembered as
  sending titles is given a longer grace instead (`RadioSource`).
* **Its order.** Whether its titles read "Title - Artist", as the cover
  lookup proved it (`RadioSource._resolve_inband_artwork`); unknown until then.

A disposable derived cache (`shared/cache_file.py`): no `schema_version`, safe to
delete (each station is learned again the next time it plays). Keyed by the
station's id, or its stream URL for a station that has none. What is learned
changes the table at once; the file follows.
"""
import logging
from pathlib import Path
from typing import Dict, Optional

from backend.config.constants import RADIO_INBAND_FILE
from backend.shared.cache_file import CacheFile

logger = logging.getLogger("source.radio.inband_memory")


class InbandMemory:
    """The stations known to send in-band titles, and the order of each."""

    PATH: Path = RADIO_INBAND_FILE
    # A bound on a file nobody prunes: past it, the station learned first is
    # forgotten first. Every station tuned from a search adds one entry.
    MAX_STATIONS = 2000

    def __init__(self) -> None:
        # Station key -> its order: True "Title - Artist", False "Artist -
        # Title", None not proved yet. Presence alone says it sends titles.
        self._stations: Dict[str, Optional[bool]] = {}
        self._file = CacheFile(lambda: self.PATH, self._payload, logger, "radio_inband")

    async def load(self) -> None:
        """Read the file; an absent or unreadable one starts empty."""
        data = await self._file.read()
        stations = data.get("stations") if data is not None else None
        if not isinstance(stations, dict):
            if data is not None:
                logger.warning(f"{self.PATH.name} holds no station table: every station is learned again")
            self._stations = {}
            return
        self._stations = {
            key: entry.get("title_first")
            for key, entry in stations.items()
            if isinstance(entry, dict) and entry.get("title_first") in (True, False, None)
        }
        logger.info(f"{len(self._stations)} station(s) known to send in-band titles")

    def sends_titles(self, key: str) -> bool:
        return key in self._stations

    def title_first(self, key: str) -> bool:
        """Whether the station's titles read "Title - Artist" (False until proved)."""
        return bool(self._stations.get(key))

    def saw_titles(self, key: str) -> None:
        """The station's stream named a song."""
        if key in self._stations:
            return
        self._stations[key] = None
        while len(self._stations) > self.MAX_STATIONS:
            del self._stations[next(iter(self._stations))]
        self._file.schedule_write()

    def set_title_first(self, key: str, title_first: bool) -> None:
        """The cover lookup proved the station's order."""
        if key in self._stations and self._stations[key] is title_first:
            return
        self._stations[key] = title_first
        self._file.schedule_write()

    def forget(self, key: str) -> None:
        """The station no longer names its songs: learn it again."""
        if self._stations.pop(key, ...) is ...:
            return
        self._file.schedule_write()

    async def flush(self) -> None:
        """Wait for the file to hold what is known now."""
        await self._file.flush()

    async def cleanup(self) -> None:
        await self._file.cleanup()

    def _payload(self):
        return {"stations": {key: {"title_first": order} for key, order in self._stations.items()}}
