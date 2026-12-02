# backend/shared/cache_file.py
"""
The file behind a small disposable JSON cache.

Read once at start, written whole and atomically whenever its owner changes
what it holds. The write runs off the caller's path, one at a time: a file
write goes through a thread, and a caller such as a source's actor is between
a read and its publish. Used by the radio's `inband_memory.py` and
`stream_access.py`. A change made while a write is under way
is written after it, so the file always ends on the last state.

A disposable cache: a file that is absent or cannot be read starts empty, with
a warning when it was there; a write that fails is a warning, and the owner
keeps what it holds in memory.
"""
import asyncio
import json
import logging
import os
from pathlib import Path
from typing import Any, Callable, Dict, Optional

import aiofiles

from backend.shared.background import BackgroundTaskSet


class CacheFile:
    def __init__(self, path: Callable[[], Path], payload: Callable[[], Dict[str, Any]],
                 logger: logging.Logger, label: str):
        """`path` is asked at every read and write (tests repoint the owner's
        class attribute); `payload` is the whole content to write now."""
        self._path = path
        self._payload = payload
        self._logger = logger
        self._bg = BackgroundTaskSet(logger, label)
        self._writer: Optional[asyncio.Task] = None
        self._dirty = False

    async def read(self) -> Optional[Dict[str, Any]]:
        """The file's object, or None when it is absent or unreadable."""
        path = self._path()
        try:
            async with aiofiles.open(path, "r", encoding="utf-8") as f:
                data = json.loads(await f.read())
        except FileNotFoundError:
            return None
        except (OSError, ValueError) as e:
            self._logger.warning(f"{path.name} could not be read ({e}): started over")
            return None
        if not isinstance(data, dict):
            self._logger.warning(f"{path.name} holds no object: started over")
            return None
        return data

    def schedule_write(self) -> None:
        self._dirty = True
        if self._writer is None or self._writer.done():
            self._writer = self._bg.spawn(self._write_while_dirty(), label="save")

    async def flush(self) -> None:
        """Wait for the file to hold what the owner holds now."""
        while self._writer is not None and not self._writer.done():
            await asyncio.wait({self._writer})

    async def cleanup(self) -> None:
        """At teardown: the last change is written, not dropped."""
        await self.flush()
        await self._bg.cancel_all()

    async def _write_while_dirty(self) -> None:
        while self._dirty:
            self._dirty = False
            await self._write()

    async def _write(self) -> None:
        path = self._path()
        text = json.dumps(self._payload(), ensure_ascii=False, indent=1) + "\n"
        temp = path.with_name(path.name + ".tmp")
        try:
            async with aiofiles.open(temp, "w", encoding="utf-8") as f:
                await f.write(text)
            os.replace(temp, path)
        except OSError as e:
            self._logger.warning(f"{path.name} could not be written ({e}): kept in memory only")
