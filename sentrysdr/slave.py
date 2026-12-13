"""The slave role. It opens no listening sockets and only dials out to the master.

It keeps recording through a lost link: the last assignments are saved to disk
and finished calls wait in a local spool until they can be uploaded.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import shutil
import signal
import time
from collections import deque
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import httpx
import websockets

from . import BUILD_ID, __version__, aio, health, pipelines
from .config import Config
from .engine import MeasureError, Supervisor
from .sdr import enumerate_serials

log = logging.getLogger("sentrysdr.slave")

RECONNECT_MIN = 2.0
RECONNECT_MAX = 60.0
STATUS_SECONDS = 5
HEALTH_SECONDS = 60
MAX_WS_MESSAGE = 8 * 1024 * 1024
# Tracks messages kept in memory while the link is down, so a master restart
# doesn't lose decoded ACARS. Bounded like the disk spool, oldest dropped.
TRACKS_BUFFER_MAX = 10000


class NodeRevoked(Exception):
    """The master revoked this node's key; run() must stop so the next start re-enrolls."""


def encode_live_frame(serial: str, rate: int, pcm: bytes) -> bytes:
    raw = serial.encode()
    return bytes([len(raw)]) + raw + rate.to_bytes(4, "big") + pcm


def ws_url(master_url: str) -> str:
    parts = urlsplit(master_url)
    scheme = "wss" if parts.scheme == "https" else "ws"
    return urlunsplit((scheme, parts.netloc, parts.path.rstrip("/") + "/api/nodes/agent/ws", "", ""))


def _from_master(response: httpx.Response) -> bool:
    """The master answers in JSON; proxies in front of it send their own HTML error pages."""
    return response.headers.get("content-type", "").startswith("application/json")


def api_url(master_url: str, path: str) -> str:
    return master_url.rstrip("/") + path


class Slave:
    def __init__(self, cfg: Config, enumerate_fn=enumerate_serials):
        self.cfg = cfg
        cfg.data_dir.mkdir(parents=True, exist_ok=True)
        self.key_file = cfg.data_dir / "node.key"
        self.state_file = cfg.data_dir / "assignments.json"
        self.spool = cfg.data_dir / "spool"
        self.spool.mkdir(parents=True, exist_ok=True)
        self.status: dict[str, dict] = {}
        self.live_on: set[str] = set()
        self.outgoing: asyncio.Queue | None = None
        self.tracks_buffer: deque[str] = deque()
        self.spool_event: asyncio.Event | None = None
        self.measure_tasks: set[asyncio.Task] = set()
        self.supervisor = Supervisor(
            cfg, self._spool_call, self._on_pcm, self._on_tracks, self._on_status, enumerate_fn,
            tuner_out=self._on_tuner, data_sink=self._on_data,
        )

    # --- engine callbacks -------------------------------------------------
    async def _spool_call(self, meta: dict, path: Path) -> None:
        await asyncio.to_thread(self._write_spool, meta, path)
        if self.spool_event:
            self.spool_event.set()

    def _write_spool(self, meta: dict, path: Path) -> None:
        shutil.move(str(path), self.spool / f"{meta['id']}.mp3")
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
            log.warning("spool over %s MB, dropping oldest call %s", self.cfg.spool_max_mb, path.stem)
            path.unlink(missing_ok=True)
            path.with_suffix(".json").unlink(missing_ok=True)

    def _on_pcm(self, serial: str, pcm: bytes, rate: int) -> None:
        if serial in self.live_on:
            self._send(encode_live_frame(serial, rate, pcm))

    def _on_tracks(self, kind: str, serial: str, data: dict) -> None:
        message = json.dumps({"t": "tracks", "kind": kind, "serial": serial, "data": data})
        if self.outgoing is None:
            # The link is down; stored products must survive a master restart, so
            # keep them for delivery on reconnect. Live PCM still gets dropped.
            if len(self.tracks_buffer) == TRACKS_BUFFER_MAX:
                log.warning("tracks buffer full, dropping oldest buffered message")
                self.tracks_buffer.popleft()
            self.tracks_buffer.append(message)
            return
        self._send(message)

    async def _flush_tracks(self, send) -> None:
        """Messages buffered while the link was down go out first, in order."""
        while self.tracks_buffer:
            await send(self.tracks_buffer.popleft())

    def _on_tuner(self, serial: str, kind: str, data) -> None:
        """A web tuner's output, for the master to pass on to whoever's watching."""
        if kind == "frame":
            raw = serial.encode()
            self._send(b"\x00" + bytes([len(raw)]) + raw + data)
        else:
            self._send(json.dumps({"t": "tuner_out", "serial": serial, "data": data}))

    def _on_status(self, serial: str, status: dict) -> None:
        self.status[serial] = status

    def _on_data(self, serial: str, spec: dict, event: dict) -> None:
        """A decoded data message, for the master to put in its recordings list."""
        self._send(json.dumps({"t": "data", "serial": serial, "data": {
            **event, "target_id": spec.get("target_id"), "frequency_hz": spec.get("frequency_hz"),
            "modulation": spec.get("modulation"),
        }}))

    def _send(self, message) -> None:
        if self.outgoing is not None and not self.outgoing.full():
            self.outgoing.put_nowait(message)

    # --- credentials ------------------------------------------------------
    def device_key(self) -> str | None:
        with contextlib.suppress(OSError):
            return self.key_file.read_text().strip() or None
        return None

    def _save_key(self, key: str) -> None:
        fd = os.open(self.key_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as handle:
            handle.write(key)

    async def ensure_enrolled(self, client: httpx.AsyncClient) -> str:
        """Swap the one-time token for a device key, retrying until it's possible."""
        delay = RECONNECT_MIN
        while True:
            key = self.device_key()
            if key:
                return key
            if not self.cfg.enrollment_token:
                log.error("no device key and no master.enrollment_token configured; waiting")
            else:
                try:
                    response = await client.post(
                        api_url(self.cfg.master_url, "/api/nodes/agent/enroll"),
                        json={"token": self.cfg.enrollment_token},
                    )
                    if response.status_code == 200:
                        self._save_key(response.json()["key"])
                        log.info("enrolled with master")
                        continue
                    log.error("enrollment refused: HTTP %s", response.status_code)
                except httpx.HTTPError as exc:
                    log.warning("cannot reach master to enroll: %s", exc)
            await asyncio.sleep(delay)
            delay = min(delay * 2, RECONNECT_MAX)

    # --- saved assignments ------------------------------------------------
    def load_assignments(self) -> dict:
        with contextlib.suppress(OSError, ValueError):
            return self.clean_assignments(json.loads(self.state_file.read_text()))
        return {}

    def save_assignments(self, assignments: dict) -> None:
        temporary = self.state_file.with_suffix(".tmp")
        temporary.write_text(json.dumps(assignments))
        temporary.rename(self.state_file)

    def clean_assignments(self, assignments: dict) -> dict:
        """Accept only configured serials and valid specs, whatever the master sends."""
        clean = {}
        for serial, spec in (assignments or {}).items():
            if serial not in self.cfg.serials:
                log.warning("ignoring assignment for unconfigured serial %s", serial)
                continue
            try:
                clean[serial] = pipelines.sanitize_spec(spec)
            except pipelines.SpecError as exc:
                log.error("ignoring invalid assignment for %s: %s", serial, exc)
        return clean

    # --- spool upload -----------------------------------------------------
    async def upload_spool(self, client: httpx.AsyncClient, key: str) -> None:
        for meta_path in sorted(self.spool.glob("*.json")):
            audio = meta_path.with_suffix(".mp3")
            if not audio.exists():
                meta_path.unlink(missing_ok=True)
                continue
            with audio.open("rb") as handle:
                response = await client.post(
                    api_url(self.cfg.master_url, "/api/nodes/agent/calls"),
                    headers={"Authorization": f"Bearer {key}"},
                    data={"meta": meta_path.read_text()},
                    files={"audio": (audio.name, handle, "audio/mpeg")},
                )
            if response.status_code == 200:
                audio.unlink(missing_ok=True)
                meta_path.unlink(missing_ok=True)
            elif response.status_code == 422 or (response.status_code == 413 and _from_master(response)):
                log.error("master rejected call %s: HTTP %s; discarding", meta_path.stem, response.status_code)
                audio.unlink(missing_ok=True)
                meta_path.unlink(missing_ok=True)
            elif response.status_code == 413:
                # A proxy's size limit says nothing about the call, so keep it and let
                # the rest of the queue through. nginx defaults to a 1 MB limit.
                log.error(
                    "a proxy refused call %s as too large; keeping it. "
                    "Raise the limit (nginx: client_max_body_size)", meta_path.stem,
                )
            else:
                raise httpx.HTTPError(f"upload returned HTTP {response.status_code}")

    async def _spool_loop(self, client: httpx.AsyncClient, key: str) -> None:
        while True:
            try:
                await self.upload_spool(client, key)
            except httpx.HTTPError as exc:
                log.warning("spool upload deferred: %s", exc)
            with contextlib.suppress(asyncio.TimeoutError):
                await aio.wait_for(self.spool_event.wait(), 30)
            self.spool_event.clear()

    # --- master link ------------------------------------------------------
    async def _link_once(self, key: str) -> None:
        async with websockets.connect(
            ws_url(self.cfg.master_url),
            additional_headers={"Authorization": f"Bearer {key}"},
            max_size=MAX_WS_MESSAGE, ping_interval=20, ping_timeout=20,
        ) as socket:
            await socket.send(json.dumps({"t": "hello", "name": self.cfg.node_name, "serials": self.cfg.serials,
                                          "version": __version__, "build": BUILD_ID}))
            log.info("connected to master")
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

            async def health_loop():
                # Clock and disk, for the master's health warnings. Broadcastify needs the clock right.
                while True:
                    await socket.send(json.dumps({
                        "t": "health", "time": time.time(), "clock_synced": health.clock_synced(),
                        "disk": health.disk(self.cfg.data_dir),
                    }))
                    await asyncio.sleep(HEALTH_SECONDS)

            async def receiver():
                async for raw in socket:
                    if isinstance(raw, bytes):
                        continue
                    await self.handle_message(json.loads(raw))

            tasks = [asyncio.create_task(c()) for c in (sender, status_loop, health_loop, receiver)]
            try:
                done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    task.result()
            finally:
                for task in tasks:
                    task.cancel()
                self.outgoing = None
                self.live_on.clear()

    async def handle_message(self, message: dict) -> None:
        kind = message.get("t")
        if kind == "desired":
            clean = self.clean_assignments(message.get("assignments"))
            await asyncio.to_thread(self.save_assignments, clean)
            await self.supervisor.apply(clean)
        elif kind == "live":
            serial = message.get("serial")  # a serial, or serial#target for one channel
            base, mark, channel = str(serial or "").partition("#")
            if base in self.cfg.serials and (not mark or channel.isdigit()):
                (self.live_on.add if message.get("on") else self.live_on.discard)(serial)
        elif kind == "tuner":
            serial, command = message.get("serial"), message.get("command")
            if serial in self.cfg.serials and isinstance(command, dict):
                self.supervisor.tuner_command(serial, command)
        elif kind == "measure":
            # In its own task, so the link keeps working during the reading.
            task = asyncio.create_task(self._measure(message))
            self.measure_tasks.add(task)
            task.add_done_callback(self.measure_tasks.discard)
        elif kind == "restart":
            serial = message.get("serial")
            if serial in self.cfg.serials:
                log.warning("master asked to restart SDR %s", serial)
                task = asyncio.create_task(self.supervisor.restart(serial))
                self.measure_tasks.add(task)
                task.add_done_callback(self.measure_tasks.discard)
        elif kind == "restart_service":
            # Stops the way SIGTERM always does, saving the call in progress. systemd starts it again.
            log.warning("master asked this service to restart")
            asyncio.get_running_loop().call_later(1.0, os.kill, os.getpid(), signal.SIGTERM)
        elif kind == "revoked":
            log.error("master revoked this node; removing the device key")
            self.key_file.unlink(missing_ok=True)
            raise NodeRevoked()

    async def _measure(self, message: dict) -> None:
        reply = {"t": "measure_result", "id": str(message.get("id", ""))[:64], "ok": False}
        try:
            op = message.get("op")
            request = {"op": op} if op in ("detect", "benchmark") else pipelines.sanitize_measure(message)
            reply["result"] = await self.supervisor.measure(str(message.get("serial", "")), **request)
            reply["ok"] = True
        except (pipelines.SpecError, MeasureError) as exc:
            reply["error"] = str(exc)
        except Exception:
            log.exception("measurement failed")
            reply["error"] = "The measurement failed on the node."
        if self.outgoing is not None:
            with contextlib.suppress(asyncio.QueueFull):
                self.outgoing.put_nowait(json.dumps(reply))

    async def run(self) -> None:
        self.spool_event = asyncio.Event()
        try:
            await self.supervisor.apply(self.load_assignments())  # keep recording while offline
            async with httpx.AsyncClient(timeout=httpx.Timeout(120.0, connect=15.0)) as client:
                key = await self.ensure_enrolled(client)
                spool_task = asyncio.create_task(self._spool_loop(client, key))
                delay = RECONNECT_MIN
                try:
                    while True:
                        started = time.monotonic()
                        try:
                            await self._link_once(key)
                        except asyncio.CancelledError:
                            raise
                        except NodeRevoked:
                            # Retrying with the dead key is pointless; stop cleanly so the
                            # next start re-enrolls (or reports the missing token).
                            log.error("device key was revoked; stopping")
                            raise
                        except Exception as exc:
                            log.warning("master link lost: %s", exc)
                        if time.monotonic() - started > RECONNECT_MAX:
                            delay = RECONNECT_MIN
                        await asyncio.sleep(delay)
                        delay = min(delay * 2, RECONNECT_MAX)
                finally:
                    spool_task.cancel()
        finally:
            # Spools the call in progress. It uploads after the next start.
            for task in list(self.measure_tasks):
                task.cancel()
            await asyncio.gather(*self.measure_tasks, return_exceptions=True)
            await self.supervisor.shutdown()
