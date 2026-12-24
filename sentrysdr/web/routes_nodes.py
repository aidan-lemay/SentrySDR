"""Slave nodes: admin enrollment, plus the agent endpoints that slaves dial into.

Agent routes authenticate with a per-node bearer key, never a browser cookie.
"""
from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import re
import math
import shutil
import tempfile
import time
import uuid
from pathlib import Path

from fastapi import APIRouter, Depends, File, Form, Header, HTTPException, Request, UploadFile, WebSocket, WebSocketDisconnect
from pydantic import BaseModel, Field
from sqlalchemy import select

from .. import BUILD_ID, __version__, aio, feeds, security, toneouts
from ..config import SERIAL_RE
from ..context import Context
from ..engine import MeasureError, clean_unit_ids
from ..models import Node, PeerLink, Recorder, Source, Target, User
from .deps import admin_user, ctx_of, get_db, ip_of

log = logging.getLogger("sentrysdr.nodes")
router = APIRouter(prefix="/api/nodes")

ENROLL_TOKEN_SECONDS = 86400
ENROLL_LIMIT = 10
ENROLL_WINDOW = 3600
MAX_CALL_BYTES = 256 * 1024 * 1024
CALL_UPLOAD_LIMIT = 20  # calls per node per minute
CALL_UPLOAD_WINDOW = 60
CALL_UPLOAD_RESERVE_BYTES = 1024 ** 3  # leave at least this much disk free
MAX_FRAME_SERIAL = 64


def _short_text(value, limit: int, pattern: str) -> str | None:
    text = str(value or "")[:limit]
    return text if text and re.fullmatch(pattern, text) else None


def _view(ctx: Context, node: Node) -> dict:
    version, build = (__version__, BUILD_ID) if node.is_local else (node.version, node.build)
    return {
        "version": version, "build": build,
        "matches_master": node.is_local or (build is not None and build == BUILD_ID),
        "id": node.id, "name": node.name, "is_local": node.is_local, "status": node.status,
        "online": ctx.node_online(node) and node.status == "active",
        "serials": node.serials or [], "last_seen_at": node.last_seen_at, "last_ip": node.last_ip,
        "enroll_expires_at": node.enroll_expires_at, "quiet_offline": bool(node.quiet_offline),
    }


@router.get("")
def list_nodes(request: Request, _admin: User = Depends(admin_user), db=Depends(get_db)):
    ctx = ctx_of(request)
    return [_view(ctx, n) for n in db.scalars(select(Node).where(Node.hidden.is_not(True)).order_by(Node.id))]


class NodeBody(BaseModel):
    name: str = Field(min_length=1, max_length=120)


@router.post("", status_code=201)
def create_enrollment(body: NodeBody, request: Request, admin: User = Depends(admin_user), db=Depends(get_db)):
    """Create a slave entry and a one-time enrollment token, shown only here."""
    ctx = ctx_of(request)
    token = security.new_token()
    node = Node(
        name=body.name, status="pending", enroll_token_hash=security.hash_token(token),
        enroll_expires_at=time.time() + ENROLL_TOKEN_SECONDS,
    )
    db.add(node)
    db.commit()
    ctx.audit("node.enrollment_created", user=admin, ip=ip_of(request), target=node.name)
    return {**_view(ctx, node), "enrollment_token": token}


@router.delete("/{node_id}")
def revoke_node(node_id: int, request: Request, admin: User = Depends(admin_user), db=Depends(get_db)):
    ctx = ctx_of(request)
    node = db.get(Node, node_id)
    if node is None or node.is_local:
        raise HTTPException(404, "Node not found")
    node.status, node.key_hash, node.enroll_token_hash = "revoked", None, None
    db.commit()
    link = ctx.node_links.get(node.id)
    if link is not None and ctx.loop:
        ctx.loop.call_soon_threadsafe(link.disconnect)
    ctx.audit("node.revoked", user=admin, ip=ip_of(request), target=node.name)
    return {"detail": "Revoked"}


@router.post("/{node_id}/hide")
def hide_node(node_id: int, request: Request, admin: User = Depends(admin_user), db=Depends(get_db)):
    """Take a revoked node off the list. Its row stays, since its SDR entries still refer to it."""
    node = db.get(Node, node_id)
    if node is None or node.is_local or node.hidden:
        raise HTTPException(404, "Node not found")
    if node.status != "revoked":
        raise HTTPException(409, "Revoke the node before removing it.")
    node.hidden = True
    db.commit()
    ctx_of(request).audit("node.removed", user=admin, ip=ip_of(request), target=node.name)
    return {"detail": "Removed"}


class QuietBody(BaseModel):
    quiet: bool


@router.post("/{node_id}/quiet")
def set_quiet(node_id: int, body: QuietBody, request: Request, admin: User = Depends(admin_user), db=Depends(get_db)):
    """For a slave that's offline on purpose at times: no warning about it being offline, for anyone."""
    node = db.get(Node, node_id)
    if node is None or node.is_local:
        raise HTTPException(404, "Node not found")
    node.quiet_offline = body.quiet or None
    db.commit()
    ctx_of(request).audit("node.quiet_offline", user=admin, ip=ip_of(request), target=node.name, details={"quiet": body.quiet})
    return {"quiet_offline": bool(node.quiet_offline)}


SERVICE_RESTART_LIMIT = 10
SERVICE_RESTART_WINDOW = 3600


@router.post("/{node_id}/restart")
def restart_node_service(node_id: int, request: Request, admin: User = Depends(admin_user), db=Depends(get_db)):
    """Restart SentrySDR on a node. It saves calls in progress first; systemd starts it again."""
    ctx = ctx_of(request)
    node = db.get(Node, node_id)
    if node is None or node.status != "active":
        raise HTTPException(404, "Node not found")
    key = f"service-restart:{admin.id}"
    if ctx.limiter.blocked(key, SERVICE_RESTART_LIMIT, SERVICE_RESTART_WINDOW):
        raise HTTPException(429, "Too many restarts. Try again later.")
    ctx.limiter.hit(key, SERVICE_RESTART_WINDOW)
    ctx.audit("node.service_restarted", user=admin, ip=ip_of(request), target=node.name)
    try:
        ctx.restart_service(node)
    except MeasureError as exc:
        raise HTTPException(409, str(exc)) from None
    return {"detail": f"{node.name} is restarting"}


# --- agent endpoints -------------------------------------------------------
class EnrollBody(BaseModel):
    token: str = Field(max_length=128)
    name: str | None = Field(default=None, max_length=120)


@router.post("/agent/enroll")
def enroll(body: EnrollBody, request: Request, db=Depends(get_db)):
    ctx = ctx_of(request)
    ip = ip_of(request)
    key = f"enroll:{ip}"
    if ctx.limiter.blocked(key, ENROLL_LIMIT, ENROLL_WINDOW):
        raise HTTPException(429, "Too many attempts")
    node = db.scalar(select(Node).where(Node.enroll_token_hash == security.hash_token(body.token)))
    if node is None or node.status != "pending" or (node.enroll_expires_at or 0) < time.time():
        ctx.limiter.hit(key, ENROLL_WINDOW)
        ctx.audit("node.enroll_failed", ip=ip)
        raise HTTPException(403, "Invalid or expired enrollment token")
    device_key = security.new_token()
    node.key_hash = security.hash_token(device_key)
    node.enroll_token_hash, node.enroll_expires_at = None, None  # single use
    node.status, node.last_ip = "active", ip
    db.commit()
    ctx.audit("node.enrolled", ip=ip, target=node.name)
    return {"node_id": node.id, "name": node.name, "key": device_key}


def _authenticate(ctx: Context, db, authorization: str | None) -> Node:
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(401, "Missing device key")
    node = db.scalar(select(Node).where(Node.key_hash == security.hash_token(authorization[7:].strip())))
    if node is None or node.status != "active":
        raise HTTPException(401, "Invalid device key")
    return node


TONE_LABEL_RE = re.compile(r"\d{2,3}\.\d Hz|DCS \d{3}[NI]")  # as subaudible.label


def clean_meta(raw: dict, node: Node, db) -> dict:
    """Validate a slave's call metadata and tie it to that node's own source."""
    try:
        call_id = str(uuid.UUID(str(raw["id"])))
        serial = str(raw["serial"])
        unit_ids = clean_unit_ids(raw.get("unit_ids"), raw.get("unit_id"))
        meta = {
            "id": call_id, "serial": serial,
            "target_id": int(raw["target_id"]) if raw.get("target_id") is not None else None,
            "source_name": str(raw.get("source_name", ""))[:120],
            "target_name": str(raw.get("target_name", ""))[:120],
            "recorder_name": str(raw.get("recorder_name", ""))[:120],
            "frequency_hz": int(raw.get("frequency_hz", 0)),
            "modulation": str(raw.get("modulation", ""))[:12],
            "unit_id": unit_ids[0] if unit_ids else None,
            "unit_ids": unit_ids or None,
            "started_at": float(raw["started_at"]),
            "ended_at": float(raw["ended_at"]),
            "duration": float(raw["duration"]),
        }
        tone = raw.get("tone")
        meta["tone"] = tone if isinstance(tone, str) and TONE_LABEL_RE.fullmatch(tone) else None
        meta["pages"] = toneouts.clean_pages(raw.get("pages"))
    except (KeyError, TypeError, ValueError) as exc:
        raise HTTPException(422, "Invalid call metadata") from exc
    times = (meta["started_at"], meta["ended_at"])
    if not all(_epoch(t) for t in times) or not 0 <= meta["duration"] <= 86400 or not math.isfinite(meta["duration"]):
        raise HTTPException(422, "Invalid call times")
    if serial not in (node.serials or []):
        raise HTTPException(403, "That serial doesn't belong to this node")
    source = db.scalar(select(Source).where(Source.node_id == node.id, Source.serial == serial))
    meta["source_id"] = source.id if source else None
    if meta["target_id"] is not None:
        # A node may only attribute a call to a target assigned to its own source.
        # Without this, a compromised slave could borrow another target's upload
        # credentials and feed identity by naming its id.
        if source is None or db.scalar(select(Recorder.id).where(
                Recorder.source_id == source.id, Recorder.target_id == meta["target_id"])) is None:
            raise HTTPException(403, "That target isn't assigned to this source")
    if node.is_peer:
        # A peer's target ids mean something only on the peer, and must never name one of
        # ours by accident. Identity is rewritten in store_call from our adoption, or
        # nothing of ours runs on the call.
        meta["target_id"] = None
    return meta


def _looks_like_mp3(path: Path) -> bool:
    with path.open("rb") as handle:
        head = handle.read(3)
    return head == b"ID3" or (len(head) >= 2 and head[0] == 0xFF and (head[1] & 0xE0) == 0xE0)


@router.post("/agent/calls")
async def receive_call(
    request: Request, meta: str = Form(max_length=8192), audio: UploadFile = File(),
    authorization: str | None = Header(default=None), db=Depends(get_db),
):
    ctx = ctx_of(request)
    node = _authenticate(ctx, db, authorization)
    if node.is_peer and not (node.grants or {}).get("calls"):
        raise HTTPException(403, "Calls aren't granted to this peer")
    key = f"node-call:{node.id}"
    if ctx.limiter.blocked(key, CALL_UPLOAD_LIMIT, CALL_UPLOAD_WINDOW):
        raise HTTPException(429, "Too many calls from this node. Try again shortly.")
    ctx.limiter.hit(key, CALL_UPLOAD_WINDOW)
    if shutil.disk_usage(ctx.cfg.recordings_dir).free <= CALL_UPLOAD_RESERVE_BYTES:
        raise HTTPException(507, "Not enough free disk space for another call")
    try:
        clean = clean_meta(json.loads(meta), node, db)
    except ValueError as exc:
        raise HTTPException(422, "Invalid call metadata") from exc
    node_name = node.name
    db.close()  # the audio upload can be large; don't hold a pool connection for it
    with tempfile.TemporaryDirectory(dir=ctx.cfg.recordings_dir) as tmp:
        path = Path(tmp) / "call.mp3"
        size = 0
        with path.open("wb") as handle:
            while chunk := await audio.read(1 << 20):
                size += len(chunk)
                if size > MAX_CALL_BYTES:
                    raise HTTPException(413, "Call is too large")
                await asyncio.to_thread(handle.write, chunk)  # 256 MB of writes mustn't stall the loop
        if not _looks_like_mp3(path):
            raise HTTPException(422, "Audio is not MP3")
        if shutil.disk_usage(ctx.cfg.recordings_dir).free <= CALL_UPLOAD_RESERVE_BYTES:
            raise HTTPException(507, "Not enough free disk space for another call")
        created = await asyncio.to_thread(ctx.store_call, clean, path, node_name)
    return {"stored": created, "id": clean["id"]}


class NodeLink:
    """The master's end of one slave's websocket."""

    def __init__(self, ctx: Context, node_id: int, websocket: WebSocket):
        self.ctx, self.node_id, self.ws = ctx, node_id, websocket
        # Peers share their sockets through the same outbox (live demands, revoke), but
        # nothing desired is ever queued at them; context.apply_assignments skips is_peer.
        self.is_peer = False
        self._last_desired: str | None = None
        self.outbox: asyncio.Queue = asyncio.Queue(256)

    def request_live(self, serial: str, on: bool, frequency_hz: int | None = None) -> bool:
        message = {"t": "live", "serial": serial, "on": on}
        if frequency_hz is not None:
            message["frequency_hz"] = frequency_hz
        return self._queue(message)

    def request_measure(self, request_id: str, serial: str, request: dict) -> bool:
        return self._queue({"t": "measure", "id": request_id, "serial": serial, **request})

    def send(self, message: dict) -> bool:
        """Queue a message for the slave. False means it was dropped and never sent."""
        return self._queue(message)

    def _queue(self, message: dict) -> bool:
        try:
            self.outbox.put_nowait(json.dumps(message))
        except asyncio.QueueFull:
            log.warning("node %s outbox full; dropping a message", self.node_id)
            return False
        return True

    async def send_desired(self, assignments: dict) -> None:
        payload = json.dumps(assignments, sort_keys=True)
        if payload != self._last_desired:
            self._last_desired = payload
            self._queue({"t": "desired", "assignments": assignments})

    def disconnect(self) -> None:
        self._queue({"t": "revoked"})
        asyncio.ensure_future(self.ws.close(code=4403))

    async def writer(self) -> None:
        while True:
            await self.ws.send_text(await self.outbox.get())


MAX_TUNER_FRAME = 512 * 1024


def decode_tuner_frame(frame: bytes) -> tuple[str, bytes] | None:
    """A web tuner frame from a slave: a 0 byte, the serial's length, the serial, then the frame."""
    if len(frame) < 4 or frame[0] != 0 or not 0 < frame[1] <= MAX_FRAME_SERIAL or len(frame) > MAX_TUNER_FRAME:
        return None
    if len(frame) < 3 + frame[1]:  # the serial and at least one byte of frame
        return None
    try:
        serial = frame[2:2 + frame[1]].decode()
    except UnicodeDecodeError:
        return None
    if not SERIAL_RE.match(serial):
        return None
    return serial, frame[2 + frame[1]:]


LIVE_CHANNEL_RE = re.compile(r"^#[0-9]{1,9}$")


def live_serial(key: str) -> str | None:
    """A live stream's SDR: the key is its serial, or serial#target for one channel of a multi-channel SDR."""
    serial, mark, channel = key.partition("#")
    if not SERIAL_RE.match(serial) or (mark and not LIVE_CHANNEL_RE.match(mark + channel)):
        return None
    return serial


def clean_channel_status(raw) -> dict:
    """A multi-channel SDR's per-channel state, as a slave reports it."""
    clean = {}
    for key, value in list((raw or {}).items())[:16] if isinstance(raw, dict) else []:
        if not str(key).isdigit() or not isinstance(value, dict):
            continue
        level = value.get("level_db")
        clean[str(key)] = {
            "in_call": bool(value.get("in_call")), "call_started": _epoch(value.get("call_started")),
            "last_call_at": _epoch(value.get("last_call_at")),
            "level_db": round(float(level), 1) if isinstance(level, (int, float)) and math.isfinite(level) else None,
        }
    return clean


def _load(value) -> float | None:
    return round(float(value), 3) if isinstance(value, (int, float)) and math.isfinite(value) and 0 <= value <= 100 else None


def decode_live_frame(frame: bytes) -> tuple[str, int, bytes] | None:
    """Frame layout: 1 byte key length, key (a serial, or serial#target), 4 byte big-endian rate, PCM."""
    if len(frame) < 6 or frame[0] == 0 or frame[0] > MAX_FRAME_SERIAL or len(frame) < 5 + frame[0]:
        return None
    length = frame[0]
    try:
        serial = frame[1:1 + length].decode()
    except UnicodeDecodeError:
        return None
    if live_serial(serial) is None:
        return None
    rate = int.from_bytes(frame[1 + length:5 + length], "big")
    if rate not in (8000, 16000):
        return None
    return serial, rate, frame[5 + length:]


def _epoch(value) -> float | None:
    """A time from a slave, or None if it isn't a plausible one."""
    try:
        value = float(value)
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) and 0 < value < 32503680000 else None


def clean_health(raw: dict) -> dict:
    """A slave's clock and disk report. Its clock is compared with this one as it arrives."""
    clean = {"at": time.time(), "clock_synced": raw.get("clock_synced") if isinstance(raw.get("clock_synced"), bool) else None}
    sent = _epoch(raw.get("time"))
    clean["skew"] = round(clean["at"] - sent, 1) if sent else None
    disk = raw.get("disk")
    if isinstance(disk, dict) and all(isinstance(disk.get(k), int) and disk[k] >= 0 for k in ("free", "total")) and disk["total"]:
        clean["disk"] = {"free": disk["free"], "total": disk["total"]}
    return clean


def clean_rtl_tcp_status(raw) -> dict:
    """The address a slave's rtl_tcp listens on, and whether a client is connected."""
    if not isinstance(raw, dict):
        return {}
    address = str(raw.get("address") or "")
    host, _, port = address.rpartition(":")
    try:
        ipaddress.ip_address(host)
        valid = port.isdigit() and 0 < int(port) < 65536
    except ValueError:
        valid = False
    return {"address": address, "client": bool(raw.get("client"))} if valid else {}


def clean_feed_status(raw) -> dict:
    """A slave's report of its feeds, keeping only what the page shows."""
    if not isinstance(raw, dict):
        return {}
    clean = {}
    if isinstance(raw.get("aggregators"), dict):
        clean["aggregators"] = {k: bool(v) for k, v in raw["aggregators"].items() if k in feeds.ADSB_AGGREGATORS}
    if isinstance(raw.get("local_clients"), int) and 0 <= raw["local_clients"] < 1000:
        clean["local_clients"] = raw["local_clients"]
    if isinstance(raw.get("sending"), list):
        clean["sending"] = [s for s in raw["sending"] if s in feeds.AIS_SERVICES or s == "community"][:10]
    return clean


def store_agent_data(ctx: Context, node_id: int, allowed: list[str], message: dict) -> None:
    """A decoded data message from a slave, tied to that node's own source and target."""
    serial = str(message.get("serial") or "")
    data = message.get("data")
    if serial not in allowed or not isinstance(data, dict):
        return
    at = _epoch(data.get("at"))
    note = str(data.get("note") or "").strip()[:500]
    try:
        target_id = int(data["target_id"])
    except (KeyError, TypeError, ValueError):
        return
    if at is None or not note:
        return
    with ctx.db() as session:
        source = session.scalar(select(Source).where(Source.node_id == node_id, Source.serial == serial))
        if source is None or session.scalar(select(Recorder.id).where(
                Recorder.source_id == source.id, Recorder.target_id == target_id)) is None:
            return
        node, target = session.get(Node, node_id), session.get(Target, target_id)
        if node is None or target is None:
            return
        meta = {
            "serial": serial, "source_id": source.id, "source_name": source.name,
            "target_id": target.id, "target_name": target.name, "recorder_name": "",
            "frequency_hz": target.frequency_hz, "modulation": target.modulation, "at": at, "note": note,
        }
        node_name = node.name
    ctx.store_data_event(meta, node_name)


def store_peer_data(ctx: Context, node_id: int, allowed: list[str], message: dict) -> None:
    """A peer's decoded data message, named by our adopted target when there is one."""
    serial = str(message.get("serial") or "")
    data = message.get("data")
    if serial not in allowed or not isinstance(data, dict):
        return
    at = _epoch(data.get("at"))
    note = str(data.get("note") or "").strip()[:500]
    if at is None or not note:
        return
    with ctx.db() as session:
        source = session.scalar(select(Source).where(Source.node_id == node_id, Source.serial == serial))
        node = session.get(Node, node_id)
        if source is None or node is None:
            return
        adopted = ctx._adopted_peer_target(session, {"source_id": source.id})
        target_id = adopted.id if adopted is not None else None
        target_name = adopted.name if adopted is not None else str(data.get("target_name") or source.name)[:120]
        meta = {
            "serial": serial, "source_id": source.id, "source_name": source.name,
            "target_id": target_id, "target_name": target_name, "recorder_name": "",
            "frequency_hz": int(data.get("frequency_hz") or 0),
            "modulation": str(data.get("modulation") or "")[:12], "at": at, "note": note,
        }
        node_name = node.name
    ctx.store_data_event(meta, node_name)


def handle_agent_message(ctx: Context, node_id: int, allowed: list[str], message: dict) -> None:
    kind = message.get("t")
    if kind == "status":
        for serial, status in (message.get("sources") or {}).items():
            if serial in allowed and isinstance(status, dict):
                ctx.set_status(node_id, serial, {
                    "state": str(status.get("state", ""))[:16], "error": str(status.get("error", ""))[:300],
                    "in_call": bool(status.get("in_call")), "call_started": _epoch(status.get("call_started")),
                    "last_call_at": _epoch(status.get("last_call_at")),
                    "last_heard_at": _epoch(status.get("last_heard_at")),
                    "heard": str(status.get("heard") or "")[:300],
                    "note": str(status.get("note") or "")[:300], "feeds": clean_feed_status(status.get("feeds")),
                    "rtl_tcp": clean_rtl_tcp_status(status.get("rtl_tcp")),
                    "channels": clean_channel_status(status.get("channels")),
                    "load": _load(status.get("load")),
                })
    elif kind == "measure_result":
        ctx.finish_measure(node_id, message)
    elif kind == "health":
        ctx.node_health[node_id] = clean_health(message)
    elif kind == "tuner_out":
        if message.get("serial") in allowed and isinstance(message.get("data"), dict):
            ctx.tuners.from_node(node_id, message["serial"], "json", message["data"])
    elif kind == "tracks":
        serial, track_kind = message.get("serial"), message.get("kind")
        if serial in allowed and track_kind in ("adsb", "ais", "acars") and isinstance(message.get("data"), dict):
            ctx.update_tracks(track_kind, node_id, serial, message["data"])
    elif kind == "data":
        store_agent_data(ctx, node_id, allowed, message)


PEER_GRANTS = ("tracks", "listen", "calls")


def clean_peer_grants(raw) -> dict:
    """A peer's link-level grants: which of its feeds this server may take."""
    raw = raw if isinstance(raw, dict) else {}
    return {grant: bool(raw.get(grant)) for grant in PEER_GRANTS}


def clean_peer_manifest(raw) -> list[dict]:
    """The sources a peer shares, as its hello carried them."""
    if not isinstance(raw, list):
        return []
    clean = []
    for item in raw[:64]:
        if not isinstance(item, dict):
            continue
        serial = str(item.get("serial") or "")
        if not SERIAL_RE.match(serial):
            continue
        try:
            frequency_hz = int(item.get("frequency_hz") or 0)
        except (TypeError, ValueError):
            frequency_hz = 0
        clean.append({
            "serial": serial, "name": str(item.get("name") or serial)[:120],
            "kind": str(item.get("kind") or "audio")[:12],
            "modulation": str(item.get("modulation") or "")[:12],
            "frequency_hz": frequency_hz, "multichannel": bool(item.get("multichannel")),
        })
    return clean


async def _close_socket(websocket: WebSocket, code: int) -> None:
    try:
        await websocket.close(code=code)
    except (RuntimeError, WebSocketDisconnect):
        pass


def _authenticate_socket(ctx: Context, authorization: str | None):
    """Check a node or peer websocket's key without blocking the event loop.

    Returns (is_peer, node id, node name), or the websocket close code to send."""
    with ctx.db() as db:
        try:
            node = _authenticate(ctx, db, authorization)
        except HTTPException:
            return 4401
        is_peer, node_id, node_name = node.is_peer, node.id, node.name
        if is_peer:
            link = db.scalar(select(PeerLink).where(PeerLink.node_id == node.id))
            if link is None or not link.enabled:
                return 4403
    return is_peer, node_id, node_name


def _record_node_hello(ctx: Context, node_id: int, allowed: list[str], hello: dict, ip: str) -> None:
    with ctx.db() as db:
        node = db.get(Node, node_id)
        if node is None:
            return
        node.serials, node.last_seen_at, node.last_ip = allowed, time.time(), ip
        # Older slaves don't report these; the page then says the version is unknown.
        node.version = _short_text(hello.get("version"), 32, r"[0-9A-Za-z.+-]+")
        node.build = _short_text(hello.get("build"), 16, r"[0-9a-f]+")
        db.commit()


def _touch_node(ctx: Context, node_id: int) -> None:
    with ctx.db() as db:
        node = db.get(Node, node_id)
        if node is not None:
            node.last_seen_at = time.time()
            db.commit()


@router.websocket("/agent/ws")
async def agent_socket(websocket: WebSocket):
    ctx: Context = websocket.app.state.ctx
    authorized = await asyncio.to_thread(_authenticate_socket, ctx, websocket.headers.get("authorization"))
    if isinstance(authorized, int):
        await _close_socket(websocket, authorized)
        return
    is_peer, node_id, node_name = authorized
    if is_peer:
        await _peer_socket(ctx, node_id, websocket)
        return

    await websocket.accept()
    ip = security.client_ip(ctx.cfg, websocket.client.host if websocket.client else None, websocket.headers)
    link = NodeLink(ctx, node_id, websocket)
    allowed: list[str] = []
    writer = None
    try:
        hello = json.loads(await aio.wait_for(websocket.receive_text(), 15))
        allowed = [s for s in hello.get("serials", []) if isinstance(s, str) and SERIAL_RE.match(s)][:64]
        await asyncio.to_thread(_record_node_hello, ctx, node_id, allowed, hello, ip)
        previous = ctx.node_links.get(node_id)
        if previous is not None:
            await previous.ws.close(code=4409)
        ctx.node_links[node_id] = link
        writer = asyncio.create_task(link.writer())
        await asyncio.to_thread(ctx.audit, "node.connected", ip=ip, target=node_name)
        ctx.kick()
        # A listener may already be waiting (for example, after a reconnect).
        for key in ctx.live.active_keys():
            owner, _, _serial = key.partition(":")
            if owner == str(node_id):
                ctx._live_demand(key, True)
        last_seen_written = time.monotonic()
        while True:
            packet = await websocket.receive()
            if packet["type"] == "websocket.disconnect":
                break
            if packet.get("bytes") is not None and packet["bytes"][:1] == b"\x00":
                tuned = decode_tuner_frame(packet["bytes"])
                if tuned and tuned[0] in allowed:
                    ctx.tuners.from_node(node_id, tuned[0], "frame", tuned[1])
            elif packet.get("bytes") is not None:
                decoded = decode_live_frame(packet["bytes"])
                if decoded and live_serial(decoded[0]) in allowed:
                    ctx.live.feed(ctx.live_key(node_id, decoded[0]), decoded[2], decoded[1])
            elif packet.get("text"):
                try:
                    message = json.loads(packet["text"])
                    if not isinstance(message, dict):
                        raise ValueError
                    if message.get("t") == "data":
                        await asyncio.to_thread(store_agent_data, ctx, node_id, allowed, message)
                    else:
                        handle_agent_message(ctx, node_id, allowed, message)
                except ValueError:
                    pass
            if time.monotonic() - last_seen_written > 15:
                last_seen_written = time.monotonic()
                try:
                    await asyncio.to_thread(_touch_node, ctx, node_id)
                except Exception:
                    log.exception("couldn't update last seen for node %s", node_name)
    except (WebSocketDisconnect, asyncio.TimeoutError, ValueError, AttributeError):
        pass
    finally:
        if writer:
            writer.cancel()
        if ctx.node_links.get(node_id) is link:
            del ctx.node_links[node_id]
            ctx.tuners.node_gone(node_id)
            for serial in allowed:
                ctx.status.pop((node_id, serial), None)
            await asyncio.to_thread(ctx.audit, "node.disconnected", ip=ip, target=node_name)


async def _peer_socket(ctx: Context, node_id: int, websocket: WebSocket):
    """The receiver's end of a peer's link, over the same socket slaves dial into.

    A peer sends a manifest instead of serials, and its status, tracks, live PCM and
    calls are honored only where the hello's grants allow. Nothing is ever pushed back
    at it; B ignores anything like that if one arrives anyway.
    """
    await websocket.accept()
    ip = security.client_ip(ctx.cfg, websocket.client.host if websocket.client else None, websocket.headers)
    link = NodeLink(ctx, node_id, websocket)
    link.is_peer = True
    allowed: list[str] = []
    grants: dict = {}
    writer = None
    node_name = ""
    try:
        hello = json.loads(await aio.wait_for(websocket.receive_text(), 15))
        manifest = clean_peer_manifest(hello.get("sources"))
        if not manifest:
            raise ValueError("empty manifest")
        allowed = [item["serial"] for item in manifest]
        grants = clean_peer_grants(hello.get("grants"))
        node_name = str(hello.get("name") or "")[:120]
        version = _short_text(hello.get("version"), 32, r"[0-9A-Za-z.+-]+")
        build = _short_text(hello.get("build"), 16, r"[0-9a-f]+")
        await asyncio.to_thread(ctx.accept_peer, node_id, node_name, version, build, manifest, grants)
        previous = ctx.node_links.get(node_id)
        if previous is not None:
            await previous.ws.close(code=4409)
        ctx.node_links[node_id] = link
        writer = asyncio.create_task(link.writer())
        link.send({"t": "hello", "accepted": True})
        if version != __version__ or build != BUILD_ID:
            # A warning, never a refusal: feeds still work.
            link.send({"t": "warning", "text": f"{node_name or 'peer'} runs version {version or 'unknown'} "
                                               f"({build or 'unknown build'}) while this server runs {__version__} ({BUILD_ID}). "
                                               "Upgrade it so feeds keep working."})
        await asyncio.to_thread(ctx.audit, "node.connected", ip=ip, target=node_name)
        ctx.kick()
        # A listener may already be waiting (for example, after a reconnect).
        for key in ctx.live.active_keys():
            owner, _, _serial = key.partition(":")
            if owner == str(node_id):
                ctx._live_demand(key, True)
        last_seen_written = time.monotonic()
        refused = {"tracks": False, "live": False}
        while True:
            packet = await websocket.receive()
            if packet["type"] == "websocket.disconnect":
                break
            if packet.get("bytes") is not None:
                decoded = decode_live_frame(packet["bytes"])
                if decoded and live_serial(decoded[0]) in allowed:
                    if grants["listen"]:
                        ctx.live.feed(ctx.live_key(node_id, decoded[0]), decoded[2], decoded[1])
                    elif not refused["live"]:
                        refused["live"] = True
                        link.send({"t": "error", "text": "live audio isn't granted to this peer link"})
            elif packet.get("text"):
                try:
                    message = json.loads(packet["text"])
                    kind = message.get("t")
                    if kind == "status" or (kind == "tracks" and grants["tracks"]):
                        handle_agent_message(ctx, node_id, allowed, message)
                    elif kind == "data" and grants["calls"]:
                        await asyncio.to_thread(store_peer_data, ctx, node_id, allowed, message)
                    elif kind == "tracks" and not refused["tracks"]:
                        refused["tracks"] = True
                        link.send({"t": "error", "text": "tracks aren't granted to this peer link"})
                except ValueError:
                    pass
            if time.monotonic() - last_seen_written > 15:
                last_seen_written = time.monotonic()
                try:
                    await asyncio.to_thread(_touch_node, ctx, node_id)
                except Exception:
                    log.exception("couldn't update last seen for peer %s", node_name)
    except (WebSocketDisconnect, asyncio.TimeoutError, ValueError, AttributeError):
        pass
    finally:
        if writer:
            writer.cancel()
        if ctx.node_links.get(node_id) is link:
            del ctx.node_links[node_id]
            for serial in allowed:
                ctx.status.pop((node_id, serial), None)
            await asyncio.to_thread(ctx.audit, "node.disconnected", ip=ip, target=node_name)
