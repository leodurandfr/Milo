# backend/sources/radio/shazam.py
"""
Shazam-based track recognition for radio streams.

Captures a short segment of the stream with ffmpeg, asks Shazam what it is
(shazamio builds the signature, the one HTTP call goes through
`_ShazamTransport`), and decides from the answers what the player names.

Measured on the unit over 399 tries (journal of 2026-11-02..08):
- Shazam refuses (429) from about 3 calls in a rolling minute: 0 % of tries
  refused with 0-1 calls in the minute before, 6 % with 2-3, 60 % with 4-5.
- An immediate retry is wasted: after a no-match it was a no-match again 60
  times out of 75, after a 429 a 429 89 out of 94. First tries matched 142
  times out of 229, retries 9 out of 169.
- While throttled, "no match" alternates with 429s: a no-match heard right
  after a refusal is a soft refusal, not a verdict about the audio.

Hence the four rules below:
- **One HTTP call per try, no retry anywhere.** `_ShazamTransport` replaces
  shazamio's client (and its aiohttp-retry layer), and any answer that is not
  a decodable 200 is a refusal — a 403 or a JSON 5xx used to read as "no
  match" and clear the title.
- **A match is shown at once, a clear takes two no-matches in a row**
  (`DisplayedTitle`). A refusal or a failure is no verdict at all, nor is a
  no-match answered while backing off; a shown title that gets no verdict for
  `STALE_AFTER_S` is cleared, and the station is named again.
- **One steady cadence** (`RECOGNITION_INTERVAL_S` after every answer, as the
  loop always had): a song change on the radio can come at any moment, so a
  title that holds is asked about as often as anything. Asking less while a
  title held (60 → 180 s, tried 2026-11-08) left the screen one or two songs
  behind, minutes after the change. A refusal backs off (`backoff_delay`) —
  never before the Retry-After or the `retryms` Shazam gave.
- **One budget for the whole radio source** (`RecognitionQuota`): at most
  `QUOTA_REQUESTS` per `QUOTA_WINDOW_S`, and the backoff deadline, both kept
  by `RadioSource` for its whole life, so neither a station change nor a
  source switch starts them over. It is what keeps the cadence under the
  rate limit: the retries the loop used to send at once are gone, and the
  window holds back what would still be a third call in a minute.
"""
import asyncio
import contextlib
import enum
import io
import json
import logging
import random
import time
import wave
from collections import deque
from dataclasses import dataclass
from typing import Any, Callable, Coroutine, Deque, Dict, Optional, Tuple

import aiohttp
from shazamio import Shazam
from shazamio.interfaces.client import HTTPClientInterface

from backend.shared.network import describe_network_error, retry_after
from backend.sources.radio.stream_access import Access, default_access

logger = logging.getLogger("source.radio.shazam")

# Shazam is a *fallback* (started only once in-band metadata stayed empty — see
# RadioSource), so the stream has already played for a grace period.
INITIAL_DELAY_SECONDS = 5
SEGMENT_DURATION_SECONDS = 12
RECOGNITION_TIMEOUT_SECONDS = 25

# ffmpeg capture timeout (capture duration + buffer for connection/codec init)
FFMPEG_TIMEOUT_SECONDS = SEGMENT_DURATION_SECONDS + 15

# When to ask next (`next_delay`): RECOGNITION_INTERVAL_S after every answer.
# A try lasts the capture plus the call (~15 s), so this is one request every
# ~35 s, under the quota. A capture that failed sent nothing, so it is tried
# again soon, a few times, then once a minute.
RECOGNITION_INTERVAL_S = 20
CAPTURE_RETRY_S = 10
CAPTURE_RETRIES = 3
CAPTURE_GIVE_UP_S = 60

# A refusal, a timeout or a transport error: 60 s × 2^n, ±20 %, at most 900 s.
BACKOFF_BASE_S = 60
BACKOFF_CAP_S = 900
BACKOFF_JITTER = 0.2

# A shown title that no verdict has confirmed or contradicted for this long
# (only refusals and failures since) is cleared: nothing is known any more, and
# a song is shorter than the backoff gets long.
STALE_AFTER_S = 120

# At most this many requests in any window: under the ~3 per minute at which
# Shazam starts refusing.
QUOTA_REQUESTS = 2
QUOTA_WINDOW_S = 60


class ShazamRefused(Exception):
    """Shazam answered, but not with a usable 200 — a 429, any other status, or
    a body that is not JSON. Never a verdict about the audio."""

    def __init__(self, status: int, retry_after_s: Optional[float] = None, detail: str = ""):
        self.status = status
        self.retry_after_s = retry_after_s
        super().__init__(f"refused ({status}{', ' + detail if detail else ''})")


class _ShazamTransport(HTTPClientInterface):
    """shazamio's HTTP client, with no retry: one try is one call.

    shazamio's own client retries a 429 itself (aiohttp-retry), drops the status
    and the headers with it, and hands back any non-429 JSON body as if it were
    an answer. This one keeps the status and the Retry-After, and raises
    `ShazamRefused` for everything that is not a decodable 200.

    One aiohttp session for the life of the service (`close()` ends it), opened
    on the first call, inside the loop that makes it.
    """

    def __init__(self) -> None:
        self._session: Optional[aiohttp.ClientSession] = None

    def _client(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession()
        return self._session

    async def request(self, method: str, url: str, **kwargs: Any) -> Any:
        async with self._client().request(method, url, **kwargs) as response:
            if response.status != 200:
                raise ShazamRefused(response.status, retry_after(response.headers))
            try:
                return json.loads(await response.text())
            except ValueError:
                raise ShazamRefused(200, detail="not JSON") from None

    async def request_text(self, url: str, *, content_type: str, **kwargs: Any) -> str:
        raise NotImplementedError("recognition never asks for text")

    async def close(self) -> None:
        if self._session is not None and not self._session.closed:
            await self._session.close()
        self._session = None


class Verdict(enum.Enum):
    MATCH = "match"          # a 200 naming a track
    NO_MATCH = "no match"    # a 200 naming nothing usable
    REFUSED = "refused"      # Shazam answered something else (ShazamRefused)
    FAILED = "failed"        # no answer: the capture, a timeout, the transport


@dataclass(frozen=True)
class Attempt:
    """What one try learned. `sent` is False when nothing reached Shazam (the
    capture failed); `wait_s` is the least Shazam asked to be left alone for
    (Retry-After, or `retryms` in a 200)."""

    verdict: Verdict
    track: Optional[Dict[str, Any]] = None
    wait_s: Optional[float] = None
    sent: bool = True
    reason: str = ""


def _norm(text: Optional[str]) -> str:
    return " ".join((text or "").split()).casefold()


def _key(track: Optional[Dict[str, Any]]) -> Optional[Tuple[str, str]]:
    if track is None:
        return None
    return _norm(track.get("title")), _norm(track.get("artist"))


class DisplayedTitle:
    """The title the player shows.

    A match naming something new is shown at once: a song change is the news,
    and a wrong match is rare (it needs a fingerprint, `matches`). A no-match
    clears the title only when the next verdict is a no-match too, so one
    noisy capture — a voice over the intro, a jingle — does not drop a song
    that is still playing. Tracks compare on title and artist, case and
    spacing aside.
    """

    def __init__(self) -> None:
        self.track: Optional[Dict[str, Any]] = None
        self._clearing = False               # one no-match heard under the title
        self._heard_at: Optional[float] = None

    def hear(self, track: Optional[Dict[str, Any]], now: float) -> bool:
        """Take one verdict (None = no match); answer whether the shown title
        changed."""
        self._heard_at = now
        if _key(track) == _key(self.track):
            self._clearing = False
            return False
        if track is not None:
            self.track = track
            self._clearing = False
            return True
        if not self._clearing:
            self._clearing = True
            return False
        self.clear()
        return True

    def stale_at(self) -> Optional[float]:
        """When the shown title expires for want of a verdict, if one is shown."""
        if self.track is None or self._heard_at is None:
            return None
        return self._heard_at + STALE_AFTER_S

    def clear(self) -> None:
        self.track = None
        self._clearing = False


def next_delay(capture_failures: int = 0) -> float:
    """Seconds to the next try, after `capture_failures` failed captures in a
    row (0: the try reached Shazam and was answered)."""
    if capture_failures == 0:
        return float(RECOGNITION_INTERVAL_S)
    if capture_failures <= CAPTURE_RETRIES:
        return float(CAPTURE_RETRY_S)
    return float(CAPTURE_GIVE_UP_S)


def backoff_delay(refusals: int, jitter: float) -> float:
    """Seconds to wait after the (`refusals` + 1)-th refusal or failure in a
    row, `jitter` being the factor drawn in [1 - BACKOFF_JITTER, 1 + BACKOFF_JITTER]."""
    return min(float(BACKOFF_CAP_S), BACKOFF_BASE_S * 2 ** min(refusals, 16) * jitter)


class RecognitionQuota:
    """The requests Shazam may still be sent, shared by every recognition run.

    A sliding window (at most `QUOTA_REQUESTS` in any `QUOTA_WINDOW_S`), a
    deadline nothing is sent before (a backoff, a Retry-After, a `retryms`),
    and the count of refusals in a row the backoff grows on. `RadioSource`
    builds one for its whole life and hands it to every service it creates, so
    zapping or a source switch neither empties the window nor resets the
    backoff.
    """

    def __init__(self, requests: int = QUOTA_REQUESTS, window_s: float = QUOTA_WINDOW_S):
        self._requests = requests
        self._window_s = window_s
        self._sent: Deque[float] = deque()
        self._not_before = float("-inf")
        self._refusals = 0

    def ready_at(self) -> float:
        """The monotonic time from which the next request may go."""
        now = time.monotonic()
        while self._sent and self._sent[0] <= now - self._window_s:
            self._sent.popleft()
        at = self._not_before
        if len(self._sent) >= self._requests:
            at = max(at, self._sent[0] + self._window_s)
        return at

    def spend(self) -> None:
        """A request goes out now."""
        self._sent.append(time.monotonic())

    def defer(self, delay: float) -> None:
        """Send nothing for `delay` seconds from now (a later deadline stands)."""
        self._not_before = max(self._not_before, time.monotonic() + delay)

    @property
    def backing_off(self) -> bool:
        """True since a refusal or a failure, until Shazam answers 200 again."""
        return self._refusals > 0

    def back_off(self, at_least: Optional[float] = None) -> float:
        """A refusal or a failure: the wait it earns (never under `at_least`),
        which is also the new deadline."""
        jitter = random.uniform(1 - BACKOFF_JITTER, 1 + BACKOFF_JITTER)
        delay = backoff_delay(self._refusals, jitter)
        if at_least is not None:
            delay = max(delay, at_least)
        self._refusals += 1
        self.defer(delay)
        return delay

    def answered(self) -> None:
        """Shazam answered 200: the backoff starts over."""
        self._refusals = 0


def _retryms(result: Dict[str, Any]) -> Optional[float]:
    """The wait, in seconds, a 200 asks for in its `retryms`, if any."""
    value = result.get("retryms")
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
        return None
    return value / 1000


def _named(track: Optional[Dict[str, Any]]) -> str:
    if track is None:
        return "nothing"
    return f"{track.get('artist') or '?'} – {track.get('title')}"


class ShazamRecognitionService:
    """
    Track recognition for one radio stream at a time, using ShazamIO.

    `start(url)` runs the loop for a station, `stop()` ends it (a station
    change keeps the service and its HTTP session), `close()` ends the service.
    """

    def __init__(
        self,
        settings_service,
        quota: RecognitionQuota,
        on_track_changed: Optional[Callable[[Optional[Dict[str, Any]]], Coroutine]] = None,
        stream_access: Callable[[str], Access] = default_access,
    ):
        """
        Args:
            settings_service: SettingsService for checking shazam_enabled
            quota: the request budget shared with every other run (RadioSource's)
            on_track_changed: Async callback invoked when the shown track changes,
                              with the track dict or None (cleared).
            stream_access: the agent and listener cookie a capture of a URL
                           connects with (stream_access.StreamAccess.known).
        """
        self._settings_service = settings_service
        self._quota = quota
        self._on_track_changed = on_track_changed
        self._stream_access = stream_access
        self._transport = _ShazamTransport()
        self._shazam = Shazam(
            http_client=self._transport,
            segment_duration_seconds=SEGMENT_DURATION_SECONDS,
        )

        # State of the run in progress (reset by start())
        self._stream_url: Optional[str] = None
        self._display = DisplayedTitle()
        self._loop_task: Optional[asyncio.Task] = None
        self._running = False
        self._capture_failures = 0
        self._error_reported = False

    @property
    def is_running(self) -> bool:
        """True while the recognition loop is alive."""
        return (
            self._running
            and self._loop_task is not None
            and not self._loop_task.done()
        )

    @property
    def current_track(self) -> Optional[Dict[str, Any]]:
        """The track shown — 'title', 'artist', 'artwork' — or None."""
        return self._display.track

    async def start(self, stream_url: str) -> None:
        """
        Start recognition for the given stream URL.

        If already running on the same URL, this is a no-op.
        If running on a different URL, restarts with the new URL.

        Args:
            stream_url: The radio stream URL to capture audio from
        """
        if self.is_running and self._stream_url == stream_url:
            return

        if self._loop_task is not None:
            await self.stop()

        self._stream_url = stream_url
        self._display = DisplayedTitle()
        self._capture_failures = 0
        self._error_reported = False
        self._running = True

        self._loop_task = asyncio.create_task(self._recognition_loop())

        logger.info(f"Shazam recognition started for stream: {stream_url}")

    async def stop(self) -> None:
        """Stop the recognition loop and clear the title."""
        was_running = self._loop_task is not None
        self._running = False

        if self._loop_task:
            self._loop_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._loop_task
            self._loop_task = None

        previous_track = self._display.track
        self._display = DisplayedTitle()
        self._stream_url = None

        if previous_track:
            await self._notify(None)

        if was_running:
            logger.info("Shazam recognition stopped")

    async def close(self) -> None:
        """Stop recognition and release the HTTP session. The service is not reusable after."""
        await self.stop()
        await self._transport.close()

    async def _notify(self, track: Optional[Dict[str, Any]]) -> None:
        if not self._on_track_changed:
            return
        try:
            await self._on_track_changed(track)
        except Exception as e:
            logger.error(f"Error in track changed callback: {e}")

    async def _recognition_loop(self) -> None:
        """Try, then wait as long as the answer says, until stopped.

        The body is guarded: an unexpected error is reported once per run and
        backed off like a failure, so the loop never dies under `is_running`.
        """
        next_at = time.monotonic() + INITIAL_DELAY_SECONDS
        while self._running:
            try:
                await self._wait_until(next_at)
                next_at = await self._take_turn()
            except Exception as e:
                if not self._error_reported:
                    self._error_reported = True
                    logger.error(f"Shazam recognition loop error (it goes on): {e!r}")
                else:
                    logger.debug(f"Shazam recognition loop error again: {e!r}")
                next_at = time.monotonic() + self._quota.back_off()

    async def _wait_until(self, due: float) -> None:
        """Sleep until `due` and until the quota lets a request go, clearing
        the shown title on the way if it goes stale meanwhile."""
        while True:
            now = time.monotonic()
            stale_at = self._display.stale_at()
            if stale_at is not None and stale_at <= now:
                self._display.clear()
                logger.info(f"Shazam: title cleared (no verdict for {STALE_AFTER_S} s)")
                await self._notify(None)
                continue
            ready = max(due, self._quota.ready_at())
            if ready <= now:
                return
            wake = ready if stale_at is None else min(ready, stale_at)
            await asyncio.sleep(wake - now)

    async def _take_turn(self) -> float:
        """One try, and what it did to the title; answers when to try next."""
        if not await self.is_enabled():
            # Recognition was switched off under a running loop.
            if self._display.track is not None:
                self._display.clear()
                logger.info("Shazam: title cleared (recognition turned off)")
                await self._notify(None)
            return time.monotonic() + RECOGNITION_INTERVAL_S

        attempt = await self._attempt()
        now = time.monotonic()

        if not attempt.sent:
            self._capture_failures += 1
            logger.debug(f"Shazam: no audio captured ({self._capture_failures} in a row)")
            return now + next_delay(self._capture_failures)
        self._capture_failures = 0

        if attempt.verdict in (Verdict.REFUSED, Verdict.FAILED):
            first = not self._quota.backing_off
            delay = self._quota.back_off(attempt.wait_s)
            say = logger.info if first else logger.debug
            say(f"Shazam {attempt.reason}, next try in {delay:.0f} s")
            return now + delay

        # A no-match answered while Shazam was refusing is how its throttling
        # ends (measured: the two alternate), not a verdict about the audio.
        soft_refusal = attempt.verdict is Verdict.NO_MATCH and self._quota.backing_off
        self._quota.answered()
        if attempt.wait_s is not None:
            self._quota.defer(attempt.wait_s)

        changed = False if soft_refusal else self._display.hear(attempt.track, now)
        delay = next_delay()
        if attempt.wait_s is not None:
            delay = max(delay, attempt.wait_s)
        logger.debug(
            f"Shazam heard {_named(attempt.track)}"
            f"{' (right after a refusal: no verdict)' if soft_refusal else ''}, next try in {delay:.0f} s"
        )

        if changed:
            shown = self._display.track
            if shown is None:
                logger.info("Shazam: title cleared")
            else:
                logger.info(f"Shazam: {_named(shown)}")
            await self._notify(shown)
        return now + delay

    async def _attempt(self) -> Attempt:
        """Capture, ask Shazam once, and classify what came back."""
        audio_bytes = await self._capture_audio(self._stream_url) if self._stream_url else None
        if not audio_bytes:
            return Attempt(Verdict.FAILED, sent=False, reason="no audio captured")

        self._quota.spend()
        try:
            result = await asyncio.wait_for(
                self._shazam.recognize(audio_bytes),
                timeout=RECOGNITION_TIMEOUT_SECONDS,
            )
        except ShazamRefused as e:
            return Attempt(Verdict.REFUSED, wait_s=e.retry_after_s, reason=str(e))
        except asyncio.TimeoutError:
            return Attempt(Verdict.FAILED, reason="timed out")
        except aiohttp.ClientError as e:
            return Attempt(Verdict.FAILED, reason=f"unreachable ({describe_network_error(e)})")

        if not isinstance(result, dict):
            return Attempt(Verdict.REFUSED, reason="refused (200, not a JSON object)")
        track = self._parse_result(result)
        return Attempt(
            Verdict.MATCH if track else Verdict.NO_MATCH,
            track=track,
            wait_s=_retryms(result),
        )

    async def _capture_audio(self, url: str) -> Optional[bytes]:
        """
        Capture audio from stream using ffmpeg and produce a valid WAV buffer.

        Outputs raw PCM from ffmpeg (avoiding the piped WAV header size issue
        where ffmpeg writes 0xFFFFFFFF as RIFF size, which rodio/hound rejects)
        and wraps it with Python's wave module to produce correct RIFF headers.

        Each capture is a new connection: on a host that plays an ad or an
        intro to a listener it does not know, it carries the agent and the
        listener cookie the tune carried (`stream_access`) - input options,
        before `-i`, or ffmpeg drops them - so the capture hears the live
        stream rather than the ad.
        """
        process = None
        try:
            cmd = ["ffmpeg"]
            access = self._stream_access(url)
            if access.agent is not None:
                cmd += ["-user_agent", access.agent]
            if access.cookie is not None:
                cmd += ["-headers", f"Cookie: {access.cookie}\r\n"]
            cmd += [
                "-i", url,
                "-t", str(SEGMENT_DURATION_SECONDS),
                "-f", "s16le",
                "-acodec", "pcm_s16le",
                "-ac", "1", "-ar", "16000",
                "-v", "quiet", "pipe:1",
            ]

            process = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )

            stdout, stderr = await asyncio.wait_for(
                process.communicate(),
                timeout=FFMPEG_TIMEOUT_SECONDS,
            )

            if process.returncode != 0 or not stdout:
                logger.debug(f"ffmpeg capture failed (exit {process.returncode})")
                return None

            # Wrap raw PCM in a proper WAV container with correct headers
            wav_buffer = io.BytesIO()
            with wave.open(wav_buffer, "wb") as wf:
                wf.setnchannels(1)
                wf.setsampwidth(2)
                wf.setframerate(16000)
                wf.writeframes(stdout)

            return wav_buffer.getvalue()

        except asyncio.TimeoutError:
            logger.debug("Audio capture timed out")
            return None
        except Exception as e:
            logger.debug(f"Audio capture failed: {e}")
            return None
        finally:
            # Also on cancellation (stop() at every station change), which no
            # `except` above sees: a live ffmpeg keeps pulling the old stream.
            if process is not None and process.returncode is None:
                process.kill()
                await process.wait()

    def _parse_result(self, result: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """
        Parse ShazamIO recognition result into a simple track dict.

        Returns:
            Dict with 'title', 'artist', 'artwork' keys, or None if not recognized.
        """
        if not result or "track" not in result:
            return None

        # Confidence gate: a genuine recognition carries at least one match.
        # A `track` block with zero matches is a low-confidence guess — drop it
        # rather than pin a wrong title. (Real FIP matches were all `1 matches`,
        # so requiring ≥1 does not over-gate.)
        if not result.get("matches"):
            return None

        track = result["track"]
        title = track.get("title")
        artist = track.get("subtitle")

        if not title:
            return None

        # Extract artwork URL from sections or top-level
        artwork = None
        # Try share.image first (highest quality)
        share = track.get("share", {})
        if share.get("image"):
            artwork = share["image"]
        # Fallback to images.coverart
        if not artwork:
            images = track.get("images", {})
            artwork = images.get("coverart") or images.get("coverarthq")

        # Upgrade artwork resolution from default 400x400 to 1280x1280
        if artwork:
            artwork = artwork.replace("/400x400cc.jpg", "/1280x1280cc.jpg")

        return {
            "title": title,
            "artist": artist or "",
            "artwork": artwork
        }

    async def is_enabled(self) -> bool:
        """Check if Shazam recognition is enabled in settings."""
        try:
            radio_settings = await self._settings_service.get_setting("radio")
            return radio_settings["shazam_enabled"]
        except Exception as e:
            logger.debug(f"Shazam is_enabled check failed, defaulting to True: {e}")
            return True
