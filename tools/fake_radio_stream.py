#!/usr/bin/env python3
"""A local Icecast-like radio stream that opens on an intro without a title.

This is a DEV tool, not part of the shipped appliance. It reproduces on demand
what Infomaniak's servers do only sometimes: a new connection gets an intro
(an ad, a jingle) before the live programme, and the in-band title
(ICY `StreamTitle`) is empty for as long as the intro plays. Measured
2026-12-02 on Generations Funk (gene-wr05.ice.infomaniak.ch) from mpv: about
20 s of intro under `StreamTitle=''`, then the live audio and its title. The
radio's Shazam fallback reads that empty title as "this station sends none"
and starts, on a station that does send titles.

The real server cannot be relied on to test that: an agent it has not seen got
the intro four times out of five, an agent it has seen got it once and then
not. Radio Mast's public preroll stream plays an intro every time but keeps its
title during it, so it never looks like a metadata-less station. This server
does exactly what it is told:

  * the "live" programme runs on a clock of its own, so every connection joins
    it at the same moment, as on a real station;
  * a connection is sent the intro according to `--intro-policy`:
      always           every connection (Radio Mast);
      first-per-agent  the first connection of a (client address, User-Agent)
                       pair, then none for `--cap-seconds` (what the
                       Infomaniak measurements of 2026-12-02 looked like);
      never            the live programme only;
  * the intro either replaces the live audio (`--intro-mode replace`, what
    Infomaniak does: the listener joins the programme where it is now) or
    delays it (`--intro-mode delay`, Radio Mast);
  * the intro carries `--intro-title` (empty by default, as measured), the live
    programme the titles of `--track`, one every `--track-seconds`, written
    "Title - Artist" like Generations (`--order artist-title` for the other).
    The default tracks are real songs, so the radio's cover lookup finds them.

The two sounds are easy to tell apart by ear: the intro is a 1 kHz beep, twice
a second; the live programme is a stepped melody under a slow swell.

Every connection is logged: address, User-Agent, whether it got the intro, how
long it stayed.

Usage (needs ffmpeg with libmp3lame):

  python3 tools/fake_radio_stream.py                      # 127.0.0.1:8765, 20 s intro, always
  python3 tools/fake_radio_stream.py --intro-policy first-per-agent --cap-seconds 300
  python3 tools/fake_radio_stream.py --intro-seconds 30 --intro-title "Pub - Annonceur"
  python3 tools/fake_radio_stream.py --host 0.0.0.0       # reachable from the LAN

Then tune it in Milō as a custom station with the URL it prints
(http://127.0.0.1:8765/stream.mp3; the unit's mpv is the one that connects, so
the loopback address works from the unit's own radio), or check it by hand:

  mpv http://127.0.0.1:8765/stream.mp3
"""
import argparse
import asyncio
import itertools
import logging
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Tuple

SAMPLE_RATE = 44100
BITRATE_KBPS = 128
# One MPEG-1 Layer III frame holds 1152 samples.
FRAME_S = 1152 / SAMPLE_RATE
# How often a metadata block is inserted, in audio bytes (Icecast's default).
METAINT = 16000
# Sent at once when a listener connects, as Icecast's burst-on-connect does.
BURST_S = 2.0
# Length of the live programme before it loops.
LIVE_LOOP_S = 300

DEFAULT_TRACKS = [
    "Rock With You - Michael Jackson",
    "Le Freak - Chic",
    "September - Earth, Wind & Fire",
    "Let's Groove - Earth, Wind & Fire",
]

# The intro: a 1 kHz beep, 0.2 s on, 0.3 s off.
INTRO_EXPR = "0.5*sin(2*PI*1000*t)*lt(mod(t,0.5),0.2)"
# The live programme: a melody stepping every 1/3 s through a pseudo-random
# walk on a scale, under two slow swells, so its loudness never repeats over a
# few seconds (what an envelope alignment needs).
LIVE_EXPR = (
    "0.35*sin(2*PI*220*pow(2,mod(floor(t*3)*7,12)/12)*t)"
    "*(0.55+0.45*sin(2*PI*0.37*t)*sin(2*PI*0.13*t))"
)

log = logging.getLogger("fake_radio_stream")


def encode(expr: str, seconds: float, path: Path) -> None:
    """Render `expr` to a CBR MP3 with no ID3 or Xing header, so the file is
    nothing but frames and two of them can be spliced at a frame boundary."""
    subprocess.run(
        [
            "ffmpeg", "-nostdin", "-v", "error", "-y",
            "-f", "lavfi", "-i", f"aevalsrc='{expr}|{expr}':s={SAMPLE_RATE}:d={seconds}",
            "-c:a", "libmp3lame", "-b:a", f"{BITRATE_KBPS}k",
            "-write_xing", "0", "-id3v2_version", "0",
            "-f", "mp3", str(path),
        ],
        check=True,
    )


def split_frames(data: bytes) -> List[bytes]:
    """The MPEG-1 Layer III frames of a CBR file, in order."""
    frames = []
    i = 0
    while i + 4 <= len(data):
        if data[i] != 0xFF or (data[i + 1] & 0xFE) != 0xFA:  # MPEG-1, Layer III
            i += 1
            continue
        padding = (data[i + 2] >> 1) & 1
        length = 144 * BITRATE_KBPS * 1000 // SAMPLE_RATE + padding
        frames.append(data[i:i + length])
        i += length
    if not frames:
        raise RuntimeError("no MP3 frame found in the encoder's output")
    return frames


def metadata_block(title: str) -> bytes:
    """An ICY metadata block: a length byte (in 16-byte units), then
    `StreamTitle='...';` padded with zeros. A reader takes the title up to
    `';`, so an apostrophe inside it is kept, as real stations send it."""
    if "';" in title:
        raise ValueError(f"a title cannot hold \"';\": {title!r}")
    text = f"StreamTitle='{title}';".encode()
    units = -(-len(text) // 16)
    if units > 255:
        raise ValueError(f"title too long for one metadata block: {title!r}")
    return bytes([units]) + text.ljust(units * 16, b"\0")


@dataclass
class Programme:
    intro: List[bytes]
    live: List[bytes]
    started: float
    tracks: List[str]
    track_s: float
    intro_title: str

    def live_index(self, now: float) -> int:
        """The live frame on air now."""
        return int((now - self.started) / FRAME_S)

    def live_frame(self, index: int) -> Tuple[bytes, str]:
        frame = self.live[index % len(self.live)]
        seconds = index * FRAME_S
        track = self.tracks[int(seconds // self.track_s) % len(self.tracks)]
        return frame, track


class Server:
    def __init__(self, programme: Programme, args: argparse.Namespace):
        self.programme = programme
        self.args = args
        # (address, agent) -> when that pair last got the intro.
        self.served_intro: Dict[Tuple[str, str], float] = {}
        self.ids = itertools.count(1)

    def wants_intro(self, address: str, agent: str, now: float) -> bool:
        policy = self.args.intro_policy
        if policy == "always":
            return True
        if policy == "never":
            return False
        last = self.served_intro.get((address, agent))
        return last is None or now - last >= self.args.cap_seconds

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        conn = next(self.ids)
        address = writer.get_extra_info("peername")[0]
        try:
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=10)
        except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, asyncio.TimeoutError):
            writer.close()
            return
        lines = head.decode("latin-1").split("\r\n")
        method = lines[0].split(" ", 1)[0]
        headers = {}
        for line in lines[1:]:
            if ":" in line:
                key, value = line.split(":", 1)
                headers[key.strip().lower()] = value.strip()
        agent = headers.get("user-agent", "")
        icy = headers.get("icy-metadata") == "1"

        response = [
            "HTTP/1.0 200 OK",
            "Content-Type: audio/mpeg",
            f"icy-br: {BITRATE_KBPS}",
            "icy-name: Milo fake preroll",
            "icy-description: Intro without a title, then a live programme",
            "icy-pub: 0",
            "Cache-Control: no-cache, no-store",
        ]
        if icy:
            response.append(f"icy-metaint: {METAINT}")
        writer.write(("\r\n".join(response) + "\r\n\r\n").encode())
        if method == "HEAD":
            await writer.drain()
            writer.close()
            return

        now = time.monotonic()
        intro = self.wants_intro(address, agent, now)
        if intro:
            self.served_intro[(address, agent)] = now
        log.info("#%d %s %r: %s", conn, address, agent,
                 f"intro ({len(self.programme.intro) * FRAME_S:.0f} s)" if intro else "live at once")
        try:
            await self.stream(writer, intro, icy, now)
        except (ConnectionError, asyncio.CancelledError):
            pass
        finally:
            log.info("#%d left after %.1f s", conn, time.monotonic() - now)
            writer.close()

    async def stream(self, writer: asyncio.StreamWriter, intro: bool, icy: bool, connected: float) -> None:
        programme = self.programme
        burst = int(BURST_S / FRAME_S)
        # The live frame a listener with no intro would hear first: the burst
        # starts that far behind what is on air.
        index = programme.live_index(connected) - burst
        if intro and self.args.intro_mode == "replace":
            # The intro took the place of the live audio: the programme picks
            # up where it is by the time the intro ends.
            index += len(programme.intro)

        def frames():
            nonlocal index
            if intro:
                for frame in programme.intro:
                    yield frame, programme.intro_title
            while True:
                yield programme.live_frame(index)
                index += 1

        to_meta = METAINT
        sent = 0
        for frame, title in frames():
            payload = frame
            if icy:
                out = bytearray()
                while len(payload) >= to_meta:
                    out += payload[:to_meta] + metadata_block(title)
                    payload = payload[to_meta:]
                    to_meta = METAINT
                out += payload
                to_meta -= len(payload)
                payload = bytes(out)
            writer.write(payload)
            sent += 1
            # Pace at real time once the burst is out.
            due = connected + (sent - burst) * FRAME_S
            delay = due - time.monotonic()
            if delay > 0:
                await writer.drain()
                await asyncio.sleep(delay)


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0],
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8765)
    p.add_argument("--intro-seconds", type=float, default=20)
    p.add_argument("--intro-policy", choices=("always", "first-per-agent", "never"), default="always")
    p.add_argument("--cap-seconds", type=float, default=600,
                   help="first-per-agent: how long a pair that got the intro is spared it")
    p.add_argument("--intro-mode", choices=("replace", "delay"), default="replace")
    p.add_argument("--intro-title", default="", help="the StreamTitle sent during the intro")
    p.add_argument("--track", action="append", dest="tracks",
                   help="a live title as the station writes it (repeatable)")
    p.add_argument("--order", choices=("title-artist", "artist-title"), default="title-artist",
                   help="how the default tracks are written")
    p.add_argument("--track-seconds", type=float, default=60)
    return p.parse_args()


def default_tracks(order: str) -> List[str]:
    if order == "title-artist":
        return DEFAULT_TRACKS
    return [" - ".join(reversed(t.split(" - ", 1))) for t in DEFAULT_TRACKS]


async def main() -> None:
    args = parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", datefmt="%H:%M:%S")
    if shutil.which("ffmpeg") is None:
        raise SystemExit("ffmpeg is required")
    with tempfile.TemporaryDirectory(prefix="fake_radio_") as tmp:
        intro_path, live_path = Path(tmp, "intro.mp3"), Path(tmp, "live.mp3")
        log.info("Encoding the intro (%.0f s) and the live programme (%d s)...", args.intro_seconds, LIVE_LOOP_S)
        encode(INTRO_EXPR, args.intro_seconds, intro_path)
        encode(LIVE_EXPR, LIVE_LOOP_S, live_path)
        programme = Programme(
            intro=split_frames(intro_path.read_bytes()),
            live=split_frames(live_path.read_bytes()),
            started=time.monotonic(),
            tracks=args.tracks or default_tracks(args.order),
            track_s=args.track_seconds,
            intro_title=args.intro_title,
        )
    server = Server(programme, args)
    listener = await asyncio.start_server(server.handle, args.host, args.port)
    shown = "127.0.0.1" if args.host in ("0.0.0.0", "") else args.host
    log.info("Streaming on http://%s:%d/stream.mp3 - intro %s, %s, %.0f s, title %r",
             shown, args.port, args.intro_policy, args.intro_mode, args.intro_seconds, args.intro_title)
    async with listener:
        await listener.serve_forever()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
