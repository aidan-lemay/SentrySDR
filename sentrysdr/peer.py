"""The sharer's (B's) end of a master-to-master peer link.

B stays a full master and keeps every feed it already runs. Each enabled peer link
gets one PeerConnector: a task that dials A's agent websocket, sends a manifest of
which of B's own sources it shares, and then feeds A the same messages a slave would
(status, tracks, live PCM, spooled calls) — only for the shared serials, and only
what the link's grants allow. B obeys A's live on/off asks; it ignores anything A
pushes at it, because in phase 1 nothing but feeds flows toward B.
"""
from __future__ import annotations

import asyncio
import contextlib
import httpx
import json
import logging
import shutil
import time
from collections import deque
from pathlib import Path
from urllib.parse import urlsplit

import websockets
from sqlalchemy import select

from . import BUILD_ID, __version__
from .config import SERIAL_RE
from .context import Context
from .models import PeerLink, Source
from .slave import (MAX_WS_MESSAGE, RECONNECT_MAX, RECONNECT_MIN, STATUS_SECONDS, TRACKS_BUFFER_MAX,
                    api_url, encode_live_frame, ws_url)

log = logging.getLogger("sentrysdr.peer")

GRANT_DEFAULTS = {"tracks": False, "listen": False, "calls": False}


class PeerRevoked(Exception):
    """The peer revoked this link's key; run() stops, like a slave does when its key is revoked."""


class PeerConnector:
    """One peer link. Reads its row once; a changed row takes effect at the next start."""

    def __init__(self, ctx: Context, link: PeerLink):
        self.ctx = ctx
        self.cfg = ctx.cfg
        self.link_id = link.id
        self.url = link.url or ""
        self.key = link.key or ""
        self.shares = {s for s in (link.shares or []) if isinstance(s, str) and SERIAL_RE.match(s)}
        self.grants = {**GRANT_DEFAULTS, **(link.grants or {})}
        # The slave's disk spool, per link: calls waiting to reach A survive outages.
        self.spool = self.cfg.data_dir / "peer_spool" / str(link.id)
        self.spool.mkdir(parents=True, exist_ok=True)
        self.status: dict[str, dict] = {}
        self.live_on: set[str] = set()  # PCM keys: serial, or serial#our_channel
        self.live_names: dict[str, str] = {}  # our channel PCM key -> the receiver's key
        self.outgoing: asyncio.Queue | None = None
        self.tracks_buffer: deque[str] = deque()
        self.spool_event: asyncio.Event | None = None
        self.attempts = 0  # reconnects tried since the connector started, for tests
        self.connected = False

    # --- B's engine taps ---------------------------------------------------
    def on_status(self, serial: str, status: dict) -> None:
        if serial in self.shares:
            self.status[serial] = status

    def on_tracks(self, kind: str, serial: str, data: dict) -> None:
        if serial not in self.shares or not self.grants["tracks"]:
            return
        message = json.dumps({"t": "tracks", "kind": kind, "serial": serial, "data": data})
        if self.outgoing is None:
            # The link is down; stored products must survive a restart of either side, so
            # keep them for delivery on reconnect. Bounded like the slave's, oldest dropped.
            if len(self.tracks_buffer) >= TRACKS_BUFFER_MAX:
                log.warning("peer %s tracks buffer full, dropping the oldest", self.link_id)
                self.tracks_buffer.popleft()
            self.tracks_buffer.append(message)
            return
        self._send(message)

    def on_pcm(self, serial: str, pcm: bytes, rate: int) -> None:
        if serial in self.live_on:
            self._send(encode_live_frame(self.live_names.get(serial, serial), rate, pcm))

    def on_data(self, serial: str, spec: dict, event: dict) -> None:
        """A decoded data message, for the receiver's recordings list."""
        if serial not in self.shares or not self.grants["calls"]:
            return
        self._send(json.dumps({"t": "data", "serial": serial, "data": {
            **event, "target_id": spec.get("target_id"), "target_name": spec.get("target_name"),
            "frequency_hz": spec.get("frequency_hz"), "modulation": spec.get("modulation"),
        }}))

    async def spool_call(self, meta: dict, path: Path) -> None:
        """A finished call, copied into the spool for A while the link is down or busy."""
        if not self.grants["calls"] or meta.get("serial") not in self.shares:
            return
        await asyncio.to_thread(self._spool_copy, meta, path)
        if self.spool_event:
            self.spool_event.set()

    def _spool_copy(self, meta: dict, path: Path) -> None:
        # A copy, not a move: the recording belongs to B's own library first.
        shutil.copy(str(path), self.spool / f"{meta['id']}.mp3")
        temporary = self.spool / f"{meta['id']}.json.tmp"
        temporary.write_text(json.dumps(meta))
        temporary.rename(self.spool / f"{meta['id']}.json")  # .json appears only once the call is complete
        self._enforce_spool_limit()

    def _enforce_spool_limit(self) -> None:
        """Bound disk use on a long outage by dropping the oldest calls."""
        limit = self.cfg.spool_max_mb * 1024 * 1024
        calls = sorted(self.spool.glob("*.mp3"), key=lambda p: p.stat().st_mtime)
        total = sum(p.stat().st_size for p in calls)
        for path in calls:
            if total <= limit:
                break
            total -= path.stat().st_size
            log.warning("peer %s spool over %s MB, dropping oldest call %s",
                        self.link_id, self.cfg.spool_max_mb, path.stem)
            path.unlink(missing_ok=True)
            path.with_suffix(".json").unlink(missing_ok=True)

    def _send(self, message) -> None:
        if self.outgoing is not None and not self.outgoing.full():
            self.outgoing.put_nowait(message)

    # --- the link ----------------------------------------------------------
    def manifest(self) -> list[dict]:
        """What we share with A, built from our own sources."""
        with self.ctx.db() as session:
            rows = {s.serial: s for s in session.scalars(
                select(Source).where(Source.node_id == self.ctx.local_node_id))}
        clean = []
        for serial in sorted(self.shares):
            source = rows.get(serial)
            meta = (source.peer_meta or {}) if source else {}
            clean.append({
                "serial": serial,
                "name": (source.name if source else "")[:120] or serial,
                "kind": str(meta.get("kind") or "audio")[:12],
                "modulation": str(meta.get("modulation") or "")[:12],
                "frequency_hz": int(meta.get("frequency_hz") or 0),
                "multichannel": bool(source.multichannel) if source else False,
            })
        return clean

    async def _note(self, error: str) -> None:
        """last_error and last_seen land on the row, for whoever looks at the link."""
        def write() -> None:
            with self.ctx.db() as session:
                link = session.get(PeerLink, self.link_id)
                if link is not None:
                    link.last_error = error[:500]
                    if not error:
                        link.last_seen = time.time()
                    session.commit()
        await asyncio.to_thread(write)

    async def _spool_loop(self) -> None:
        async with httpx.AsyncClient(timeout=httpx.Timeout(120.0, connect=15.0)) as client:
            while True:
                if self.connected:
                    try:
                        await self.upload_spool(client)
                    except Exception as exc:
                        log.warning("peer %s spool upload deferred: %s", self.link_id, exc)
                # Uploads wait for the link, since a call sent before A has read our
                # hello would be refused as an unknown serial and lost.
                with contextlib.suppress(asyncio.TimeoutError):
                    await self.spool_event.wait()
                self.spool_event.clear()

    async def upload_spool(self, client: httpx.AsyncClient) -> None:
        for meta_path in sorted(self.spool.glob("*.json")):
            audio = meta_path.with_suffix(".mp3")
            if not audio.exists():
                meta_path.unlink(missing_ok=True)
                continue
            with audio.open("rb") as handle:
                response = await client.post(
                    api_url(self.url, "/api/nodes/agent/calls"),
                    headers={"Authorization": f"Bearer {self.key}"},
                    data={"meta": meta_path.read_text()},
                    files={"audio": (audio.name, handle, "audio/mpeg")},
                )
            if response.status_code == 200:
                audio.unlink(missing_ok=True)
                meta_path.unlink(missing_ok=True)
            elif response.status_code in (403, 422) or (response.status_code == 413 and
                                                        response.headers.get("content-type", "").startswith("application/json")):
                log.error("peer %s refused call %s: HTTP %s; discarding", self.link_id, meta_path.stem, response.status_code)
                audio.unlink(missing_ok=True)
                meta_path.unlink(missing_ok=True)
            else:
                raise RuntimeError(f"upload returned HTTP {response.status_code}")

    async def _link_once(self) -> None:
        async with websockets.connect(
            ws_url(self.url),
            additional_headers={"Authorization": f"Bearer {self.key}"},
            max_size=MAX_WS_MESSAGE, ping_interval=20, ping_timeout=20,
        ) as socket:
            await socket.send(json.dumps({
                "t": "peer_hello", "name": self.cfg.node_name,
                "version": __version__, "build": BUILD_ID,
                "sources": await asyncio.to_thread(self.manifest),
                "grants": self.grants,
            }))
            log.info("peer link %s: dialing %s", self.link_id, urlsplit(self.url).netloc)
            self.outgoing = asyncio.Queue(512)

            async def sender():
                while True:
                    if self.tracks_buffer:
                        await self._flush_tracks(socket.send)
                    else:
                        await socket.send(await self.outgoing.get())

            async def status_loop():
                while True:
                    await socket.send(json.dumps({"t": "status", "sources": self.status}))
                    await asyncio.sleep(STATUS_SECONDS)

            async def receiver():
                async for raw in socket:
                    if isinstance(raw, bytes):
                        continue  # we never ask for binary; anything binary isn't ours
                    await self.handle_message(json.loads(raw))

            tasks = [asyncio.create_task(c()) for c in (sender, status_loop, receiver)]
            try:
                done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    task.result()
            finally:
                for task in tasks:
                    task.cancel()
                self.outgoing = None
                self.live_on.clear()
                self.live_names.clear()
                self.connected = False

    def _live_channel(self, serial: str, frequency_hz) -> str | None:
        """The PCM key of our channel at the receiver's frequency, if it is running."""
        try:
            wanted = int(frequency_hz)
        except (TypeError, ValueError):
            return None
        supervisor = getattr(self.ctx, "supervisor", None)
        worker = getattr(supervisor, "workers", {}).get(serial) if supervisor is not None else None
        for channel in ((getattr(worker, "spec", None) or {}).get("multi") or []):
            if channel.get("frequency_hz") == wanted:
                return f"{serial}#{channel['target_id']}"
        return None

    async def _flush_tracks(self, send) -> None:
        """Messages buffered while the link was down go out first, in order."""
        while self.tracks_buffer:
            await send(self.tracks_buffer.popleft())

    async def handle_message(self, message: dict) -> None:
        kind = message.get("t")
        if kind == "hello":
            if not message.get("accepted"):
                raise RuntimeError(str(message.get("text") or "the peer refused this link"))
            self.connected = True
            await self._note("")
            if self.spool_event:  # anything spooled while the link was down can go now
                self.spool_event.set()
        elif kind == "live":
            serial = str(message.get("serial") or "")
            base, mark, channel = serial.partition("#")
            if base in self.shares and self.grants["listen"]:
                if message.get("on"):
                    if mark:
                        # The receiver's channel id is not ours. Match its frequency to
                        # our running channel and remember where to send that PCM.
                        ours = self._live_channel(base, message.get("frequency_hz"))
                        if ours is not None:
                            self.live_on.add(ours)
                            self.live_names[ours] = serial
                    else:
                        self.live_on.add(serial)
                elif mark:
                    for ours, theirs in list(self.live_names.items()):
                        if theirs == serial:
                            self.live_on.discard(ours)
                            self.live_names.pop(ours, None)
                else:
                    self.live_on.discard(serial)
        elif kind in ("warning", "error"):
            log.warning("peer link %s: %s", self.link_id, message.get("text") or kind)
        elif kind == "revoked":
            raise PeerRevoked()
        # Anything else (desired, tuner, measure, restart...) is phase 2's problem at best:
        # B keeps total control, so these are ignored.

    async def run(self) -> None:
        self.spool_event = asyncio.Event()
        try:
            spool_task = asyncio.create_task(self._spool_loop())
            delay = RECONNECT_MIN
            try:
                while True:
                    started = time.monotonic()
                    self.attempts += 1
                    try:
                        await self._link_once()
                    except asyncio.CancelledError:
                        raise
                    except PeerRevoked:
                        # Retrying with the dead key is pointless; stop until the row changes.
                        log.error("peer link %s was revoked; stopping", self.link_id)
                        await self._note("revoked by the peer")
                        return
                    except Exception as exc:
                        log.warning("peer link %s lost: %s", self.link_id, exc)
                        await self._note(str(exc) or type(exc).__name__)
                    if time.monotonic() - started > RECONNECT_MAX:
                        delay = RECONNECT_MIN
                    await asyncio.sleep(delay)
                    delay = min(delay * 2, RECONNECT_MAX)
            finally:
                spool_task.cancel()
        finally:
            self.outgoing = None
            self.live_on.clear()
            self.live_names.clear()
