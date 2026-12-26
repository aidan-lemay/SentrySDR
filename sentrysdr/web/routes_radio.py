"""Sources, targets, recorders, assignment, locks, live audio and maps."""
from __future__ import annotations

import asyncio
import json
import uuid
import time
from datetime import datetime
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse, Response, StreamingResponse
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import select

from .. import emergencies, aio, capabilities, coverage, feeds, keepalive, pipelines, schedule, subaudible
from ..config import SERIAL_RE
from ..context import Context
from ..engine import MeasureError
from ..models import ANTENNA_UNITS, Antenna, KeepAliveSchedule, ToneTable, UploadSystem, Node, Recorder, SdrProfile, Source, Target, User, free_rtl_tcp_port, now
from .deps import _current_session, admin_user, ctx_of, current_user, effective_permissions, get_db, ip_of, require
from .routes_messages import annotate_aircraft

router = APIRouter(prefix="/api")

MEASURE_LIMIT = 30
MEASURE_WINDOW = 3600
LIVE_MAX_TOTAL = 50
LIVE_MAX_PER_USER = 3
MAX_ANTENNA_RANGES = 20
_live_counts: dict[int, int] = {}


# --- antennas --------------------------------------------------------------
# How well an antenna works over a range, best first. Where ranges overlap, the best rating wins.
RATINGS = ("ideal", "usable", "deaf")


class RangeBody(BaseModel):
    low_hz: int = Field(ge=0, le=10_000_000_000)
    high_hz: int = Field(ge=0, le=10_000_000_000)
    rating: str = Field(default="ideal", pattern="^(ideal|usable|deaf)$")


class AntennaBody(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    kind: str = Field(default="", max_length=60)
    length: float | None = Field(default=None, gt=0, le=100_000)
    length_unit: str = "in"
    notes: str = Field(default="", max_length=500)
    ranges: list[RangeBody] = Field(default_factory=list, max_length=MAX_ANTENNA_RANGES)

    @field_validator("length_unit")
    @classmethod
    def _unit(cls, value: str) -> str:
        if value not in ANTENNA_UNITS:
            raise ValueError(f"unit must be one of {', '.join(ANTENNA_UNITS)}")
        return value

    def clean_ranges(self) -> list[list]:
        for item in self.ranges:
            if item.low_hz > item.high_hz:
                raise HTTPException(422, "A range starts above where it ends")
        best: dict[tuple[int, int], str] = {}
        for r in self.ranges:  # the same range twice keeps its better rating
            key = (r.low_hz, r.high_hz)
            if key not in best or RATINGS.index(r.rating) < RATINGS.index(best[key]):
                best[key] = r.rating
        return [[low, high, best[(low, high)]] for low, high in sorted(best)]


def rated_ranges(ranges) -> list[list]:
    """Ranges as [low_hz, high_hz, rating]. Ranges saved before ratings existed count as ideal."""
    return [[r[0], r[1], r[2] if len(r) > 2 and r[2] in RATINGS else "ideal"] for r in ranges or []]


def antenna_rating(antenna: Antenna | None, frequency_hz: int) -> str | None:
    """ideal, usable or deaf; outside when no range covers it; None when the antenna has no ranges to judge by."""
    if antenna is None or not antenna.ranges:
        return None
    found = [rating for low, high, rating in rated_ranges(antenna.ranges) if low <= frequency_hz <= high]
    return min(found, key=RATINGS.index) if found else "outside"


def _antenna_view(db, antenna: Antenna) -> dict:
    users = db.scalars(select(Source.name).where(Source.antenna_id == antenna.id).order_by(Source.name)).all()
    return {
        "id": antenna.id, "name": antenna.name, "kind": antenna.kind, "length": antenna.length,
        "length_unit": antenna.length_unit, "notes": antenna.notes, "ranges": rated_ranges(antenna.ranges),
        "sources": list(users),
    }


@router.get("/antennas")
def list_antennas(_user: User = Depends(current_user), db=Depends(get_db)):
    return [_antenna_view(db, a) for a in db.scalars(select(Antenna).order_by(Antenna.name))]


def _apply_antenna(antenna: Antenna, body: AntennaBody) -> None:
    antenna.ranges = body.clean_ranges()
    antenna.name, antenna.kind, antenna.notes = body.name.strip(), body.kind.strip(), body.notes
    antenna.length, antenna.length_unit = body.length, body.length_unit


@router.post("/antennas", status_code=201)
def create_antenna(body: AntennaBody, request: Request, admin: User = Depends(admin_user), db=Depends(get_db)):
    antenna = Antenna()
    _apply_antenna(antenna, body)
    db.add(antenna)
    db.commit()
    ctx_of(request).audit("antenna.created", user=admin, ip=ip_of(request), target=antenna.name)
    return _antenna_view(db, antenna)


@router.put("/antennas/{antenna_id}")
def update_antenna(antenna_id: int, body: AntennaBody, request: Request, admin: User = Depends(admin_user), db=Depends(get_db)):
    antenna = db.get(Antenna, antenna_id)
    if antenna is None:
        raise HTTPException(404, "Antenna not found")
    _apply_antenna(antenna, body)
    db.commit()
    ctx_of(request).audit("antenna.updated", user=admin, ip=ip_of(request), target=antenna.name)
    return _antenna_view(db, antenna)


@router.delete("/antennas/{antenna_id}")
def delete_antenna(antenna_id: int, request: Request, admin: User = Depends(admin_user), db=Depends(get_db)):
    antenna = db.get(Antenna, antenna_id)
    if antenna is None:
        raise HTTPException(404, "Antenna not found")
    name = antenna.name
    for source in db.scalars(select(Source).where(Source.antenna_id == antenna_id)):
        source.antenna_id = None
    db.delete(antenna)
    db.commit()
    ctx_of(request).audit("antenna.deleted", user=admin, ip=ip_of(request), target=name)
    return {"detail": "Deleted"}


# --- sources ---------------------------------------------------------------
class SourceBody(BaseModel):
    node_id: int | None = None
    serial: str = Field(min_length=1, max_length=64)
    name: str = Field(min_length=1, max_length=120)
    description: str = Field(default="", max_length=500)
    antenna_id: int | None = None
    gain_db: float | None = Field(default=None, ge=0, le=60)
    ppm: int = Field(default=0, ge=-500, le=500)
    tuner: str | None = Field(default=None, max_length=40)
    gain_steps: list[float] = Field(default_factory=list, max_length=capabilities.MAX_GAIN_STEPS)
    cap_min_hz: int | None = Field(default=None, ge=0, le=10_000_000_000)
    cap_max_hz: int | None = Field(default=None, ge=0, le=10_000_000_000)
    uses: list[str] = Field(default_factory=list, max_length=len(capabilities.USES) + len(capabilities.RETIRED_USES))
    rtl_tcp_port: int | None = Field(default=None, ge=pipelines.RTL_TCP_MIN_PORT, le=65535)  # None keeps or picks one
    lat: float | None = Field(default=None, ge=-90, le=90)
    lon: float | None = Field(default=None, ge=-180, le=180)
    alt_m: float | None = Field(default=None, ge=-500, le=10000)
    quiet_offline: bool = False  # no warning while its stick is unplugged
    # Multi-channel's limit for this SDR. None is the default; Check this machine suggests a number.
    max_channels: int | None = Field(default=None, ge=1, le=pipelines.MULTI_MAX_CHANNELS)

    @field_validator("gain_steps")
    @classmethod
    def _steps(cls, value: list[float]) -> list[float]:
        if any(not -20 <= step <= 70 for step in value):
            raise ValueError("gain steps must be between -20 and 70 dB")
        return sorted({round(step, 1) for step in value})

    @field_validator("uses")
    @classmethod
    def _uses(cls, value: list[str]) -> list[str]:
        value = [use for use in value if use not in capabilities.RETIRED_USES]  # from a page opened before they went
        unknown = set(value) - set(capabilities.USES)
        if unknown:
            raise ValueError(f"unknown uses: {', '.join(sorted(unknown))}")
        return sorted(set(value))

    @field_validator("serial")
    @classmethod
    def _serial(cls, value: str) -> str:
        if not SERIAL_RE.match(value):
            raise ValueError("invalid serial")
        return value


def _source_view(ctx: Context, db, source: Source, winners: dict, recorders: list[Recorder]) -> dict:
    node = db.get(Node, source.node_id)
    base = next((r for r in recorders if r.source_id == source.id and r.schedule_days is None), None)
    active = winners.get(source.id)
    target = db.get(Target, active.target_id) if active else None
    profiles = list(db.scalars(select(SdrProfile).where(SdrProfile.source_id == source.id)))
    profile = next((p for p in profiles if target and p.target_id == target.id), None)
    online = ctx.node_online(node) if node else False
    status = ctx.status.get((source.node_id, source.serial), {}) if online else {}
    antenna = db.get(Antenna, source.antenna_id) if source.antenna_id else None
    return {
        "id": source.id, "node_id": source.node_id, "node_name": node.name if node else "",
        "node_online": online, "is_peer": bool(node.is_peer) if node else False,
        "serial": source.serial, "name": source.name,
        "description": source.description, "antenna_id": antenna.id if antenna else None,
        "antenna_name": antenna.name if antenna else "", "antenna_ranges": rated_ranges(antenna.ranges) if antenna else [],
        "gain_db": source.gain_db, "ppm": source.ppm,
        "tuner": source.tuner or "", "gain_steps": source.gain_steps or [],
        "cap_min_hz": source.cap_min_hz, "cap_max_hz": source.cap_max_hz, "uses": source.uses or [],
        "state": status.get("state", "offline" if not online else "idle"),
        "error": status.get("error", ""), "in_call": status.get("in_call", False),
        "note": status.get("note", ""), "feeds": status.get("feeds") or {},
        "call_started": status.get("call_started"), "last_call_at": status.get("last_call_at"),
        "last_heard_at": status.get("last_heard_at"), "heard": status.get("heard", ""),
        "locked": bool(base and base.locked),
        "base_recorder_id": base.id if base else None,
        "base_target_id": base.target_id if base else None,
        "assigned_by": base.assigned_by if base else "",
        "active_recorder_id": active.id if active else None,
        "active_recorder_name": active.name if active else None,
        "active_is_schedule": bool(active and active.schedule_days is not None),
        "active_target": {
            "id": target.id, "name": target.name, "frequency_hz": target.frequency_hz,
            "modulation": target.modulation, "kind": target.kind, "description": target.description or "",
            "squelch": profile.squelch_db if profile else target.squelch_db,
            "gain_db": profile.gain_db if profile else source.gain_db,
            "from_profile": profile is not None,
        } if target else None,
        "profiles": [_profile_view(p) for p in profiles],
        "max_channels": _limit(source),
        **_multi_view(ctx, db, source, active, recorders, status),
    }


def _multi_view(ctx: Context, db, source: Source, active: Recorder | None, recorders: list[Recorder], status: dict) -> dict:
    """A multi-channel SDR's channels, each with its own state, including schedules adding one now.

    A schedule that has taken it over shows as usual, as the one active target.
    """
    if not source.multichannel:
        return {"multichannel": False, "channels": [], "plan": None, "load": status.get("load")}
    mine = [r for r in recorders if r.source_id == source.id]
    actives, bases = schedule.resolve_sets(mine, datetime.now(ctx.cfg.tz)).get(source.id, ([], []))
    running, _, taken_over = ctx.running_recorders(db, source, actives, bases)
    fitting, left_out = ctx.multi_channels(db, source, bases if taken_over else running)
    by_recorder = {r.id: r for r in mine}
    states = status.get("channels") or {}

    def view(target_id, name, hz, mode, squelch, fits, recorder_id=None):
        target = db.get(Target, target_id)
        recorder = by_recorder.get(recorder_id)
        state = states.get(str(target_id), {}) if fits and not taken_over else {}
        return {"target_id": target_id, "name": name, "frequency_hz": hz, "modulation": mode, "squelch": squelch,
                "fits": fits, "description": (target.description or "") if target else "",
                "schedule": recorder.name if recorder is not None and recorder.schedule_days is not None else None,
                "in_call": bool(state.get("in_call")), "last_call_at": state.get("last_call_at"), "level_db": state.get("level_db")}

    channels = [view(c["target_id"], c["target_name"], c["frequency_hz"], c["modulation"], c["squelch"], True, c["recorder_id"])
                for c in fitting]
    for recorder in left_out:
        target = db.get(Target, recorder.target_id)
        if target is not None:
            channels.append(view(target.id, target.name, target.frequency_hz, target.modulation, target.squelch_db, False, recorder.id))
    plan = pipelines.multi_plan([(c["frequency_hz"], c["modulation"]) for c in fitting]) if fitting else None
    result = {"multichannel": True, "channels": channels, "plan": None if taken_over else plan,
              "load": status.get("load"), "taken_over": taken_over}
    if not taken_over:
        # The channels are what's running, not one target.
        result["active_target"] = {"id": None, "name": f"{len(fitting)} channel{'' if len(fitting) == 1 else 's'}",
                                   "frequency_hz": plan["center_hz"] if plan else None, "modulation": "multi", "kind": "multi",
                                   "squelch": None, "gain_db": source.gain_db, "from_profile": False,
                                   "description": ""} if fitting else None
    return result


def _profile_view(profile: SdrProfile) -> dict:
    return {
        "target_id": profile.target_id, "squelch": profile.squelch_db, "gain_db": profile.gain_db,
        "noise_level": profile.noise_db, "measured_at": profile.measured_at,
        "updated_by": profile.updated_by,
    }


def _winners(ctx: Context, db) -> tuple[dict, list[Recorder]]:
    recorders = list(db.scalars(select(Recorder)))
    return schedule.resolve(recorders, datetime.now(ctx.cfg.tz)), recorders


@router.get("/sources")
def list_sources(request: Request, user: User = Depends(current_user), db=Depends(get_db)):
    ctx = ctx_of(request)
    winners, recorders = _winners(ctx, db)
    sources = db.scalars(select(Source).order_by(Source.name))
    views = []
    for source in sources:
        view = _source_view(ctx, db, source, winners, recorders)
        online = view["node_online"]
        status = ctx.status.get((source.node_id, source.serial), {}) if online else {}
        # Admins only: with the ID, someone else could feed aggregators as this receiver.
        if user.role == "admin":
            view["feeder_uuid"] = source.feeder_uuid
            view["rtl_tcp_port"] = source.rtl_tcp_port
            # rtl_tcp has no authentication, so only admins may learn its host:port.
            view["rtl_tcp"] = status.get("rtl_tcp") or {}
            view.update(lat=source.lat, lon=source.lon, alt_m=source.alt_m, quiet_offline=bool(source.quiet_offline))
        if "assign" not in effective_permissions(user):
            view["assigned_by"] = ""  # other people's email addresses
        views.append(view)
    return views


@router.get("/sources/available")
def available_serials(request: Request, _admin: User = Depends(admin_user), db=Depends(get_db)):
    """Configured serials per node, marking those not yet defined as sources."""
    ctx = ctx_of(request)
    connected = ctx.enumerate()
    defined = {(s.node_id, s.serial) for s in db.scalars(select(Source))}
    result = []
    for node in db.scalars(select(Node).where(Node.status == "active")):
        for serial in node.serials or []:
            result.append({
                "node_id": node.id, "node_name": node.name, "serial": serial,
                "defined": (node.id, serial) in defined,
                "connected": serial in connected if node.is_local else ctx.node_online(node),
            })
    return result


def _validate_source(ctx: Context, db, body: SourceBody) -> Node:
    node = db.get(Node, body.node_id or ctx.local_node_id)
    if node is None or node.status != "active":
        raise HTTPException(404, "Node not found")
    if body.serial not in (node.serials or []):
        raise HTTPException(422, "That serial isn't in the node's sdr.serials configuration")
    if body.antenna_id is not None and db.get(Antenna, body.antenna_id) is None:
        raise HTTPException(422, "That antenna doesn't exist")
    if body.cap_min_hz is not None and body.cap_max_hz is not None and body.cap_min_hz > body.cap_max_hz:
        raise HTTPException(422, "The stick's frequency range starts above where it ends")
    if (body.lat is None) != (body.lon is None):
        raise HTTPException(422, "Give both latitude and longitude, or neither")
    return node


def _rtl_tcp_port(db, node: Node, wanted: int | None, source: Source | None) -> int:
    """Each SDR on a machine needs its own rtl_tcp port, or two couldn't serve at once."""
    taken = {port: name for port, name in db.execute(
        select(Source.rtl_tcp_port, Source.name).where(Source.node_id == node.id, Source.id != (source.id if source else 0))
    ).all() if port}
    if wanted is None:
        return source.rtl_tcp_port if source and source.rtl_tcp_port else free_rtl_tcp_port(set(taken))
    if wanted in taken:
        raise HTTPException(409, f"rtl_tcp port {wanted} is already used by {taken[wanted]} on {node.name}")
    return wanted


def _refuse_off_step(steps: list[float] | None, gain: float | None, unchanged: float | None = None) -> None:
    """Once a stick's steps are known, only those can be chosen. A gain saved before then may stay."""
    if gain is None or (unchanged is not None and abs(gain - unchanged) < 1e-9):
        return
    nearest = capabilities.nearest_step(steps, gain)
    if nearest is not None:
        raise HTTPException(422, f"{gain:g} dB isn't one of this stick's gain steps. The nearest is {nearest:g} dB.")


def _gain_warning(source: Source) -> str | None:
    nearest = capabilities.nearest_step(source.gain_steps, source.gain_db)
    if nearest is None:
        return None
    return f"{source.gain_db:g} dB isn't one of this stick's gain steps, so it will use {nearest:g} dB."


@router.post("/sources", status_code=201)
def create_source(body: SourceBody, request: Request, admin: User = Depends(admin_user), db=Depends(get_db)):
    ctx = ctx_of(request)
    node = _validate_source(ctx, db, body)
    _refuse_off_step(body.gain_steps, body.gain_db)
    if db.scalar(select(Source).where(Source.node_id == node.id, Source.serial == body.serial)):
        raise HTTPException(409, "That SDR is already defined")
    values = body.model_dump()
    values["node_id"] = node.id
    values["rtl_tcp_port"] = _rtl_tcp_port(db, node, body.rtl_tcp_port, None)
    source = Source(**values, feeder_uuid=str(uuid.uuid4()))
    db.add(source)
    db.commit()
    ctx.audit("source.created", user=admin, ip=ip_of(request), target=source.name)
    ctx.kick()
    return {"id": source.id, "warning": _gain_warning(source)}


@router.put("/sources/{source_id}")
def update_source(source_id: int, body: SourceBody, request: Request, admin: User = Depends(admin_user), db=Depends(get_db)):
    ctx = ctx_of(request)
    source = db.get(Source, source_id)
    if source is None:
        raise HTTPException(404, "Source not found")
    node = _validate_source(ctx, db, body)
    _refuse_off_step(body.gain_steps, body.gain_db, source.gain_db)
    values = body.model_dump()
    values["node_id"] = node.id
    values["rtl_tcp_port"] = _rtl_tcp_port(db, node, body.rtl_tcp_port, source)
    moved = (source.lat, source.lon) != (body.lat, body.lon)
    for key, value in values.items():
        setattr(source, key, value)
    db.commit()
    ctx.audit("source.updated", user=admin, ip=ip_of(request), target=source.name)
    if moved:
        ctx.forget_receiver(source.id)  # its coverage was measured from somewhere else
    ctx.kick()
    return {"id": source.id, "warning": _gain_warning(source)}


@router.delete("/sources/{source_id}")
def delete_source(source_id: int, request: Request, admin: User = Depends(admin_user), db=Depends(get_db)):
    ctx = ctx_of(request)
    source = db.get(Source, source_id)
    if source is None:
        raise HTTPException(404, "Source not found")
    name = source.name
    db.delete(source)  # recordings stay: they hold their own copies of the names
    db.commit()
    ctx.audit("source.deleted", user=admin, ip=ip_of(request), target=name)
    ctx.kick()
    return {"detail": "Deleted"}


# --- targets ---------------------------------------------------------------
class TargetBody(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    description: str = Field(default="", max_length=500)  # what it's used for, shown under its name
    kind: str = "audio"
    frequency_hz: int = Field(ge=pipelines.FREQ_MIN_HZ, le=pipelines.FREQ_MAX_HZ)
    modulation: str = "nfm"
    squelch: float | None = Field(default=-40.0, ge=pipelines.SQUELCH_DB_MIN, le=pipelines.SQUELCH_DB_MAX)  # dB; None is off
    volume_db: float = Field(default=0, ge=pipelines.VOLUME_MIN_DB, le=pipelines.VOLUME_MAX_DB)
    # Takes a CTCSS tone out of NFM and FM audio. Kept as off for other modes.
    tone_filter: str = Field(default="off", pattern=r"^(off|low|medium|high)$")
    # Keep only calls with this CTCSS tone or DCS code: off, detect (tag only), ctcss:179.9, dcs:023 or dcs:023N.
    tone_squelch: str = Field(default="off", max_length=12)
    level_calls: bool = False  # one gain per recorded call, to a common level
    decode_tone_outs: bool = False  # find QC2 and long-tone pages, named from a Tone table
    decode_mdc: bool = False  # find MDC1200 unit ID bursts
    decode_ge_star: bool = False  # find GE-Star unit ID bursts
    ge_star_format: str = Field(default="B", pattern=r"^[A-P]$")
    tone_table_id: int | None = None  # which tone table names this target's pages; None is the default table
    clearcut_enabled: bool = False
    clearcut_system_ref: int | None = None  # an UploadSystem, as for Broadcastify
    clearcut_id: int | None = Field(default=None, ge=0, le=2**31 - 1)  # talkgroup
    rdio_enabled: bool = False
    rdio_system_ref: int | None = None
    rdio_talkgroup: int | None = Field(default=None, ge=0, le=2**31 - 1)
    broadcastify_enabled: bool = False
    broadcastify_system_ref: int | None = None
    broadcastify_slot: int | None = Field(default=None, ge=1)
    acars_channels: list[int] | None = Field(default_factory=list, max_length=pipelines.ACARS_MAX_CHANNELS)
    airframes_enabled: bool = False
    feeds: dict | None = None


# (service, enabled field, system field, talkgroup field, name), for each upload service.
UPLOAD_FIELDS = (
    ("broadcastify", "broadcastify_enabled", "broadcastify_system_ref", "broadcastify_slot", "Broadcastify"),
    ("clearcut", "clearcut_enabled", "clearcut_system_ref", "clearcut_id", "ClearCut"),
    ("rdio", "rdio_enabled", "rdio_system_ref", "rdio_talkgroup", "RDIO"),
)


def _validate_target(body: TargetBody, db, target_id: int | None = None) -> None:
    allowed = {"audio": pipelines.ANALOG | set(pipelines.DIGITAL), "adsb": {"adsb", "uat"}, "ais": {"ais"}, "acars": {"acars"},
               "rtltcp": {"rtltcp"}, "tuner": {"tuner"}}
    if body.modulation not in allowed.get(body.kind, set()):
        raise HTTPException(422, f"Modulation {body.modulation} doesn't fit a {body.kind} target")
    if body.kind == "acars":
        body.acars_channels = sorted(set(body.acars_channels or []))
        problem = pipelines.acars_channel_problem(body.acars_channels)
        if problem:
            raise HTTPException(422, problem)
        body.frequency_hz = body.acars_channels[0]  # the lowest, for range checks and lists
    else:
        if body.acars_channels or body.airframes_enabled:  # None is fine too
            raise HTTPException(422, "Only ACARS targets have channels or feed airframes.io")
        body.acars_channels = None
    try:
        body.feeds = feeds.clean(body.kind, body.feeds) or None
    except feeds.FeedError as exc:
        raise HTTPException(422, str(exc)) from None
    try:
        subaudible.clean_rule(body.tone_squelch)
    except ValueError as exc:
        raise HTTPException(422, f"Tone squelch: {exc}") from None
    for service, enabled, ref, talkgroup, name in UPLOAD_FIELDS:
        if not getattr(body, enabled):
            continue
        if body.kind != "audio":
            raise HTTPException(422, f"Only audio targets can upload to {name}")
        if getattr(body, ref) is None or getattr(body, talkgroup) is None:
            raise HTTPException(422, f"{name} upload needs a system and a {'slot' if service == 'broadcastify' else 'talkgroup'}")
        system = db.get(UploadSystem, getattr(body, ref))
        if system is None or system.kind != service:
            raise HTTPException(422, f"That {name} system doesn't exist")
    if body.tone_table_id is not None:
        if not body.decode_tone_outs:
            raise HTTPException(422, "Only a target that decodes tone-outs can pick a tone table")
        table = db.get(ToneTable, body.tone_table_id)
        if table is None:
            raise HTTPException(422, f"Tone table {body.tone_table_id} doesn't exist")
    if body.broadcastify_enabled:
        taken = db.scalar(select(Target).where(
            Target.broadcastify_enabled.is_(True), Target.broadcastify_system_ref == body.broadcastify_system_ref,
            Target.broadcastify_slot == body.broadcastify_slot, Target.id != (target_id or 0),
        ))
        if taken:
            raise HTTPException(409, f"Slot {body.broadcastify_slot} on that system is already used by {taken.name}")


def _same_channel_warning(db, body: TargetBody, target_id: int | None = None) -> str | None:
    others = db.scalars(select(Target.name).where(
        Target.frequency_hz == body.frequency_hz, Target.modulation == body.modulation, Target.id != (target_id or 0),
    )).all()
    if others and body.kind == "audio":
        return f"Same frequency and mode as {', '.join(others)}. If both run, this channel is recorded twice."
    return None


SQUELCH_COLUMNS = {"squelch", "squelch_db"}
RETIRED_COLUMNS = SQUELCH_COLUMNS | {"clearcut_system", "rdio_system"}


def _target_view(target: Target) -> dict:
    view = {c.name: getattr(target, c.name) for c in Target.__table__.columns if c.name not in RETIRED_COLUMNS}
    view["squelch"] = target.squelch_db  # dB, or None for off
    view["tone_filter"] = target.tone_filter or "off"
    view["tone_squelch"] = target.tone_squelch or "off"
    view["level_calls"] = bool(target.level_calls)
    view["decode_tone_outs"] = bool(target.decode_tone_outs)
    view["decode_mdc"] = bool(target.decode_mdc)
    view["decode_ge_star"] = bool(target.decode_ge_star)
    view["ge_star_format"] = target.ge_star_format or "B"
    view["tone_table_id"] = target.tone_table_id
    view["tone_table_name"] = target.tone_table.name if target.tone_table_id else None
    return view


def _target_values(body: TargetBody) -> dict:
    values = body.model_dump()
    values["squelch_db"] = values.pop("squelch")
    values["tone_filter"] = pipelines.clean_tone_filter(values["tone_filter"], body.modulation) if body.kind == "audio" else None
    values["tone_squelch"] = pipelines.clean_tone_squelch(values["tone_squelch"], body.modulation) if body.kind == "audio" else None
    values["level_calls"] = body.level_calls and body.kind == "audio"
    values["decode_tone_outs"] = body.decode_tone_outs and body.kind == "audio" and body.modulation in pipelines.ANALOG
    values["decode_mdc"] = body.decode_mdc and body.kind == "audio" and body.modulation in ("nfm", "fm")
    values["decode_ge_star"] = body.decode_ge_star and body.kind == "audio" and body.modulation in ("nfm", "fm")
    values["ge_star_format"] = body.ge_star_format if body.kind == "audio" and body.modulation in ("nfm", "fm") else "B"
    # A target that no longer decodes tone-outs goes back to the default table.
    values["tone_table_id"] = body.tone_table_id if values["decode_tone_outs"] else None
    return values


@router.get("/tone-tables")
def list_tone_tables(user: User = Depends(current_user), db=Depends(get_db)):
    """The named tone tables a target that decodes tone-outs can pick. Operators read this list."""
    return [{"id": t.id, "name": t.name, "is_default": t.is_default}
            for t in db.scalars(select(ToneTable).order_by(ToneTable.is_default.desc(), ToneTable.name))]


@router.get("/upload-systems")
def upload_system_choices(_user: User = Depends(require("manage_targets")), db=Depends(get_db)):
    """What a target can upload to. Keys stay with administrators, and on the server."""
    return [{"id": s.id, "service": s.kind, "name": s.name, "system_id": s.label}
            for s in db.scalars(select(UploadSystem).order_by(UploadSystem.service, UploadSystem.name))]


# Upload IDs and feed addresses (some services' ports identify your station) are only for
# people who manage targets. Everyone else gets what the pages they can see actually use.
TARGET_PRIVATE_FIELDS = (
    "clearcut_system_ref", "clearcut_id", "rdio_system_ref", "rdio_talkgroup", "broadcastify_system_ref", "broadcastify_slot", "feeds",
)


@router.get("/targets")
def list_targets(user: User = Depends(current_user), db=Depends(get_db)):
    views = [_target_view(t) for t in db.scalars(select(Target).order_by(Target.name))]
    if "manage_targets" not in effective_permissions(user):
        for view in views:
            for field in TARGET_PRIVATE_FIELDS:
                view[field] = None
    return views


@router.post("/targets", status_code=201)
def create_target(body: TargetBody, request: Request, user: User = Depends(require("manage_targets")), db=Depends(get_db)):
    ctx = ctx_of(request)
    _refuse_rtl_tcp(user, body)
    _validate_target(body, db)
    warning = _same_channel_warning(db, body)
    target = Target(**_target_values(body))
    db.add(target)
    db.commit()
    ctx.audit("target.created", user=user, ip=ip_of(request), target=target.name)
    return {**_target_view(target), "warning": warning}


RTL_TCP_ADMIN_ONLY = "Only an administrator can use rtl_tcp: whoever connects to it controls the stick."


def _refuse_rtl_tcp(user: User, *targets: Target | TargetBody | None) -> None:
    """rtl_tcp hands raw control of a stick to whoever connects, so only admins can create, assign or schedule it."""
    if user.role != "admin" and any(t is not None and t.kind == "rtltcp" for t in targets):
        raise HTTPException(403, RTL_TCP_ADMIN_ONLY)


def _active_uses_locked(db, target_id: int) -> bool:
    return bool(db.scalar(select(Recorder.id).where(Recorder.target_id == target_id, Recorder.locked.is_(True))))


@router.put("/targets/{target_id}")
def update_target(target_id: int, body: TargetBody, request: Request, user: User = Depends(require("manage_targets")), db=Depends(get_db)):
    ctx = ctx_of(request)
    target = db.get(Target, target_id)
    if target is None:
        raise HTTPException(404, "Target not found")
    # Otherwise a locked recorder could be retuned by editing its target.
    if user.role != "admin" and _active_uses_locked(db, target_id):
        raise HTTPException(403, "A locked recorder uses this target. Ask an administrator.")
    _refuse_rtl_tcp(user, body, target)
    _validate_target(body, db, target_id)
    warning = _same_channel_warning(db, body, target_id)
    # A measurement only describes the frequency and mode it was taken on.
    retuned = (body.frequency_hz, body.modulation) != (target.frequency_hz, target.modulation)
    cleared = list(db.scalars(select(SdrProfile).where(SdrProfile.target_id == target_id))) if retuned else []
    for profile in cleared:
        db.delete(profile)
    for key, value in _target_values(body).items():
        setattr(target, key, value)
    db.commit()
    ctx.audit("target.updated", user=user, ip=ip_of(request), target=target.name,
              details={"profiles_cleared": len(cleared)} if cleared else None)
    ctx.kick()
    return {**_target_view(target), "profiles_cleared": len(cleared), "warning": warning}


@router.delete("/targets/{target_id}")
def delete_target(target_id: int, request: Request, user: User = Depends(require("manage_targets")), db=Depends(get_db)):
    ctx = ctx_of(request)
    target = db.get(Target, target_id)
    if target is None:
        raise HTTPException(404, "Target not found")
    if user.role != "admin" and _active_uses_locked(db, target_id):
        raise HTTPException(403, "A locked recorder uses this target. Ask an administrator.")
    _refuse_rtl_tcp(user, target)
    name = target.name
    audio = [schedule.audio_rel_path for schedule in db.scalars(
        select(KeepAliveSchedule).where(KeepAliveSchedule.target_id == target_id))]
    db.delete(target)
    db.commit()
    for rel_path in audio:
        keepalive.remove_audio(ctx.cfg, rel_path)
    ctx.audit("target.deleted", user=user, ip=ip_of(request), target=name)
    ctx.kick()
    return {"detail": "Deleted"}


# --- locks -----------------------------------------------------------------
LOCKED_MESSAGE = "This assignment is locked. Only an administrator can change it."


def _check_lock(ctx: Context, request: Request, user: User, recorder: Recorder | None) -> None:
    """Only administrators can change a locked assignment."""
    if recorder is None or not recorder.locked or user.role == "admin":
        return
    ctx.audit("recorder.lock_denied", user=user, ip=ip_of(request), target=recorder.name)
    raise HTTPException(403, LOCKED_MESSAGE)


def _base_for(db, source_id: int) -> Recorder | None:
    """The source's base recorder; on a multi-channel SDR, a locked one first, so a lock covers them all."""
    bases = _bases_for(db, source_id)
    return next((r for r in bases if r.locked), bases[0] if bases else None)


def _bases_for(db, source_id: int) -> list[Recorder]:
    return list(db.scalars(select(Recorder).where(Recorder.source_id == source_id, Recorder.schedule_days.is_(None))
                           .order_by(Recorder.id)))


def _range_warning(db, source: Source, target: Target) -> str | None:
    antenna = db.get(Antenna, source.antenna_id) if source.antenna_id else None
    rating = antenna_rating(antenna, target.frequency_hz)
    if rating == "usable":
        return f"{target.name} is in a usable range of {antenna.name}, the antenna on {source.name}, not an ideal one, so reception may be weaker."
    if rating == "deaf":
        return f"{target.name} is in a range {antenna.name}, the antenna on {source.name}, is deaf to, so it will likely hear little."
    if rating == "outside":
        return f"{target.name} is outside every range of {antenna.name}, the antenna on {source.name}, so reception may be poor."
    return None


def _other_sdr_warning(db, source: Source, target: Target) -> str | None:
    """Two SDRs on one channel can be deliberate, so this warns. Uploads are guarded separately."""
    recorders = db.scalars(select(Recorder).where(Recorder.source_id != source.id, Recorder.enabled.is_(True))).all()
    names = []
    for recorder in recorders:
        other = db.get(Target, recorder.target_id)
        if other and other.kind == "audio" and (other.frequency_hz, other.modulation) == (target.frequency_hz, target.modulation):
            other_source = db.get(Source, recorder.source_id)
            if other_source and other_source.name not in names:
                names.append(other_source.name)
    if not names or target.kind != "audio":
        return None
    return f"{', '.join(names)} can also record this channel. If both run together, only the first copy of each call is uploaded."


def _stick_warning(db, source: Source, target: Target) -> str | None:
    profile = db.scalar(select(SdrProfile).where(SdrProfile.source_id == source.id, SdrProfile.target_id == target.id))
    gain = profile.gain_db if profile else source.gain_db
    found = capabilities.problems(source, target.frequency_hz, target.kind, target.modulation, gain)
    if not found:
        return None
    return f"{target.name} {' and '.join(found)} on {source.name}. It will still be tried."


def _warnings(db, source: Source, target: Target) -> str | None:
    found = [w for w in (_stick_warning(db, source, target), _range_warning(db, source, target),
                         _other_sdr_warning(db, source, target)) if w]
    return " ".join(found) or None


class AssignBody(BaseModel):
    target_id: int | None = None


@router.post("/sources/{source_id}/assign")
def assign(source_id: int, body: AssignBody, request: Request, user: User = Depends(require("assign")), db=Depends(get_db)):
    """Set or clear a source's base target. Only an administrator can change a locked one."""
    ctx = ctx_of(request)
    source = db.get(Source, source_id)
    if source is None:
        raise HTTPException(404, "Source not found")
    base = _base_for(db, source_id)
    _check_lock(ctx, request, user, base)
    warning = None
    if source.multichannel and body.target_id is not None:
        raise HTTPException(409, "This SDR is multi-channel: add or remove its channels instead.")
    if body.target_id is None:
        for recorder in _bases_for(db, source_id):  # every channel, on a multi-channel SDR
            db.delete(recorder)
        target_name = None
    else:
        target = db.get(Target, body.target_id)
        if target is None:
            raise HTTPException(404, "Target not found")
        _refuse_rtl_tcp(user, target)
        warning = _warnings(db, source, target)
        target_name = target.name
        if base is None:
            db.add(Recorder(name=f"{source.name}: {target.name}", source_id=source.id, target_id=target.id,
                            assigned_by=user.email, assigned_at=now()))
        else:
            base.target_id, base.name, base.assigned_by, base.assigned_at = target.id, f"{source.name}: {target.name}", user.email, now()
    db.commit()
    ctx.audit("source.assigned", user=user, ip=ip_of(request), target=source.name, details={"target": target_name})
    ctx.kick()
    return {"detail": "Assigned", "warning": warning}


@router.post("/sources/{source_id}/lock")
def lock_source(source_id: int, request: Request, admin: User = Depends(admin_user), db=Depends(get_db)):
    ctx = ctx_of(request)
    source = db.get(Source, source_id)
    base = _base_for(db, source_id)
    if source is None or base is None:
        raise HTTPException(409, "Assign a target before locking this source")
    for recorder in _bases_for(db, source_id):
        recorder.locked = True
    db.commit()
    ctx.audit("source.locked", user=admin, ip=ip_of(request), target=source.name)
    return {"detail": "Locked"}


@router.delete("/sources/{source_id}/lock")
def unlock_source(source_id: int, request: Request, admin: User = Depends(admin_user), db=Depends(get_db)):
    ctx = ctx_of(request)
    for recorder in _bases_for(db, source_id):
        recorder.locked = False
    db.commit()
    ctx.audit("source.unlocked", user=admin, ip=ip_of(request), target=str(source_id))
    return {"detail": "Unlocked"}


# --- multi-channel: several voice targets on one SDR ---------------------------------------
class ChannelModeBody(BaseModel):
    multichannel: bool


def _limit(source: Source) -> int:
    return source.max_channels or pipelines.MULTI_DEFAULT_CHANNELS


def _multi_capable(target: Target | None) -> bool:
    return target is not None and target.kind == "audio" and target.modulation in pipelines.MULTI_MODES


@router.put("/sources/{source_id}/channel-mode")
def set_channel_mode(source_id: int, body: ChannelModeBody, request: Request, user: User = Depends(require("assign")), db=Depends(get_db)):
    """Single channel (rtl_fm) or multi-channel. Back to single keeps only the first channel."""
    ctx = ctx_of(request)
    source = db.get(Source, source_id)
    if source is None:
        raise HTTPException(404, "Source not found")
    _check_lock(ctx, request, user, _base_for(db, source_id))
    bases = _bases_for(db, source_id)
    removed = []
    if body.multichannel:
        odd = [db.get(Target, r.target_id) for r in bases if not _multi_capable(db.get(Target, r.target_id))]
        if odd:
            raise HTTPException(409, f"Multi-channel records NFM, FM and AM targets only, and this SDR has {odd[0].name if odd[0] else 'another target'}. Clear its assignment first.")
    else:
        for recorder in bases[1:]:
            removed.append(recorder.name)
            db.delete(recorder)
    source.multichannel = body.multichannel or None
    db.commit()
    ctx.audit("source.channel_mode", user=user, ip=ip_of(request), target=source.name,
              details={"multichannel": body.multichannel, "removed": removed or None})
    ctx.kick()
    return {"detail": "Multi-channel" if body.multichannel else "Single channel", "removed": removed}


class ChannelBody(BaseModel):
    target_id: int


@router.post("/sources/{source_id}/channels")
def add_channel(source_id: int, body: ChannelBody, request: Request, user: User = Depends(require("assign")), db=Depends(get_db)):
    ctx = ctx_of(request)
    source, target = db.get(Source, source_id), db.get(Target, body.target_id)
    if source is None or target is None:
        raise HTTPException(404, "Source or target not found")
    if not source.multichannel:
        raise HTTPException(409, "Switch this SDR to multi-channel first.")
    _check_lock(ctx, request, user, _base_for(db, source_id))
    if not _multi_capable(target):
        raise HTTPException(422, "Multi-channel records NFM, FM and AM targets only.")
    bases = _bases_for(db, source_id)
    if any(r.target_id == target.id for r in bases):
        raise HTTPException(409, f"{target.name} is already a channel on {source.name}.")
    targets = [db.get(Target, r.target_id) for r in bases] + [target]
    problem = pipelines.multi_problem([(t.frequency_hz, t.modulation) for t in targets if t is not None], _limit(source))
    if problem:
        raise HTTPException(422, problem)
    db.add(Recorder(name=f"{source.name}: {target.name}", source_id=source.id, target_id=target.id,
                    assigned_by=user.email, assigned_at=now(), locked=any(r.locked for r in bases) or None))
    db.commit()
    ctx.audit("source.channel_added", user=user, ip=ip_of(request), target=source.name, details={"target": target.name})
    ctx.kick()
    return {"detail": "Channel added", "warning": _warnings(db, source, target)}


@router.get("/sources/{source_id}/channel-suggestions")
def channel_suggestions(source_id: int, user: User = Depends(require("assign")), db=Depends(get_db)):
    """Voice targets that would fit alongside this SDR's channels, nearest the middle first."""
    source = db.get(Source, source_id)
    if source is None:
        raise HTTPException(404, "Source not found")
    if not source.multichannel:
        return []
    current = [db.get(Target, r.target_id) for r in _bases_for(db, source_id)]
    current = [t for t in current if t is not None]
    taken = {t.id for t in current}
    pairs = [(t.frequency_hz, t.modulation) for t in current]
    middle = (sum(hz for hz, _ in pairs) / len(pairs)) if pairs else None
    found = []
    for target in db.scalars(select(Target).where(Target.kind == "audio")):
        if target.id in taken or not _multi_capable(target):
            continue
        if pairs and pipelines.multi_problem(pairs + [(target.frequency_hz, target.modulation)], _limit(source)):
            continue
        found.append(target)
    if middle is None:
        return []  # with no channels yet, everything fits: nothing to suggest
    found.sort(key=lambda t: abs(t.frequency_hz - middle))
    return [{"id": t.id, "name": t.name, "frequency_hz": t.frequency_hz, "modulation": t.modulation,
             "warning": _warnings(db, source, t)} for t in found[:20]]


@router.delete("/sources/{source_id}/channels/{target_id}")
def remove_channel(source_id: int, target_id: int, request: Request, user: User = Depends(require("assign")), db=Depends(get_db)):
    ctx = ctx_of(request)
    source = db.get(Source, source_id)
    if source is None:
        raise HTTPException(404, "Source not found")
    _check_lock(ctx, request, user, _base_for(db, source_id))
    found = [r for r in _bases_for(db, source_id) if r.target_id == target_id]
    if not found:
        raise HTTPException(404, "That target isn't a channel on this SDR.")
    for recorder in found:
        db.delete(recorder)
    db.commit()
    ctx.audit("source.channel_removed", user=user, ip=ip_of(request), target=source.name, details={"target": found[0].name})
    ctx.kick()
    return {"detail": "Channel removed"}


# --- noise measurement and saved profiles -----------------------------------
def _source_and_audio_target(db, source_id: int, target_id: int) -> tuple[Source, Target]:
    source, target = db.get(Source, source_id), db.get(Target, target_id)
    if source is None or target is None:
        raise HTTPException(404, "Source or target not found")
    if target.kind != "audio":
        raise HTTPException(422, "Only audio targets use squelch")
    return source, target


def _refuse_if_locked(db, user: User, source_id: int) -> None:
    """Measuring interrupts recording and a profile changes it, so a lock must cover both."""
    locked = db.scalar(select(Recorder.id).where(Recorder.source_id == source_id, Recorder.locked.is_(True)))
    if locked and user.role != "admin":
        raise HTTPException(403, "A locked recorder uses this source. Ask an administrator.")


class MeasureBody(BaseModel):
    target_id: int
    gain_db: float | None = Field(default=None, ge=0, le=60)


@router.post("/sources/{source_id}/measure")
async def measure_source(source_id: int, body: MeasureBody, request: Request, user: User = Depends(require("assign")), db=Depends(get_db)):
    """Read the noise on a target's frequency. Pauses this SDR's recording for a few seconds."""
    ctx = ctx_of(request)
    source, target = _source_and_audio_target(db, source_id, body.target_id)
    _refuse_if_locked(db, user, source_id)
    node = db.get(Node, source.node_id)
    if node is None or not ctx.node_online(node):
        raise HTTPException(409, "That node is offline.")
    key = f"measure:{user.id}"
    if ctx.limiter.blocked(key, MEASURE_LIMIT, MEASURE_WINDOW):
        raise HTTPException(429, "Too many measurements. Try again later.")
    ctx.limiter.hit(key, MEASURE_WINDOW)
    measure_request = {
        "frequency_hz": target.frequency_hz, "modulation": target.modulation,
        "gain_db": body.gain_db, "ppm": source.ppm,
    }
    names = {"target": source.name, "details": {"target": target.name, "gain_db": body.gain_db}}
    db.commit()  # ends the read transaction: the reading takes seconds
    ctx.audit("source.measured", user=user, ip=ip_of(request), **names)
    try:
        result = await ctx.measure(node, source.serial, measure_request)
    except MeasureError as exc:
        raise HTTPException(409, str(exc)) from None
    return {**result, "gain_db": body.gain_db}


RESTART_LIMIT = 30
RESTART_WINDOW = 3600


@router.post("/sources/{source_id}/restart")
async def restart_source(source_id: int, request: Request, admin: User = Depends(admin_user), db=Depends(get_db)):
    """Stop an SDR's tool and start it again: for a stick that was unplugged and plugged back in."""
    ctx = ctx_of(request)
    source = db.get(Source, source_id)
    if source is None:
        raise HTTPException(404, "Source not found")
    node = db.get(Node, source.node_id)
    if node is None or not ctx.node_online(node):
        raise HTTPException(409, "That node is offline.")
    key = f"restart:{admin.id}"
    if ctx.limiter.blocked(key, RESTART_LIMIT, RESTART_WINDOW):
        raise HTTPException(429, "Too many restarts. Try again later.")
    ctx.limiter.hit(key, RESTART_WINDOW)
    serial, name = source.serial, source.name
    db.commit()
    ctx.audit("source.restarted", user=admin, ip=ip_of(request), target=name)
    try:
        await ctx.restart_sdr(node, serial)
    except MeasureError as exc:
        raise HTTPException(409, str(exc)) from None
    return {"detail": f"{name} restarted"}


class DetectBody(BaseModel):
    node_id: int | None = None
    serial: str = Field(min_length=1, max_length=64)


@router.post("/sources/detect")
async def detect_stick(body: DetectBody, request: Request, admin: User = Depends(admin_user), db=Depends(get_db)):
    """Read a stick's tuner and gain steps. Pauses its recording for a few seconds. Saves nothing."""
    ctx = ctx_of(request)
    node = db.get(Node, body.node_id or ctx.local_node_id)
    if node is None or node.status != "active" or body.serial not in (node.serials or []):
        raise HTTPException(404, "That SDR isn't configured on that node")
    if not ctx.node_online(node):
        raise HTTPException(409, "That node is offline.")
    key = f"measure:{admin.id}"
    if ctx.limiter.blocked(key, MEASURE_LIMIT, MEASURE_WINDOW):
        raise HTTPException(429, "Too many measurements. Try again later.")
    ctx.limiter.hit(key, MEASURE_WINDOW)
    db.commit()  # ends the read transaction: detection takes seconds
    ctx.audit("source.detected", user=admin, ip=ip_of(request), target=body.serial)
    try:
        return await ctx.measure(node, body.serial, {"op": "detect"})
    except MeasureError as exc:
        raise HTTPException(409, str(exc)) from None


@router.post("/sources/benchmark")
async def benchmark_machine(body: DetectBody, request: Request, admin: User = Depends(admin_user), db=Depends(get_db)):
    """How many multi-channel channels the machine an SDR is plugged into can handle. Nothing pauses."""
    ctx = ctx_of(request)
    node = db.get(Node, body.node_id or ctx.local_node_id)
    if node is None or node.status != "active" or body.serial not in (node.serials or []):
        raise HTTPException(404, "That SDR isn't configured on that node")
    if not ctx.node_online(node):
        raise HTTPException(409, "That node is offline.")
    key = f"measure:{admin.id}"
    if ctx.limiter.blocked(key, MEASURE_LIMIT, MEASURE_WINDOW):
        raise HTTPException(429, "Too many measurements. Try again later.")
    ctx.limiter.hit(key, MEASURE_WINDOW)
    db.commit()  # ends the read transaction: the check takes a second or two
    ctx.audit("node.benchmarked", user=admin, ip=ip_of(request), target=node.name)
    try:
        return {**await ctx.measure(node, body.serial, {"op": "benchmark"}), "node_name": node.name}
    except MeasureError as exc:
        raise HTTPException(409, str(exc)) from None


class ProfileBody(BaseModel):
    """Squelch and noise in dB. A squelch of None is off."""
    squelch: float | None = Field(ge=pipelines.SQUELCH_DB_MIN, le=pipelines.SQUELCH_DB_MAX)
    gain_db: float | None = Field(default=None, ge=0, le=60)
    noise_level: float | None = Field(default=None, ge=pipelines.SQUELCH_DB_MIN, le=pipelines.SQUELCH_DB_MAX)


@router.put("/sources/{source_id}/profiles/{target_id}")
def save_profile(source_id: int, target_id: int, body: ProfileBody, request: Request, user: User = Depends(require("assign")), db=Depends(get_db)):
    ctx = ctx_of(request)
    source, target = _source_and_audio_target(db, source_id, target_id)
    _refuse_if_locked(db, user, source_id)
    profile = db.scalar(select(SdrProfile).where(SdrProfile.source_id == source_id, SdrProfile.target_id == target_id))
    _refuse_off_step(source.gain_steps, body.gain_db, profile.gain_db if profile else None)
    if profile is None:
        profile = SdrProfile(source_id=source_id, target_id=target_id)
        db.add(profile)
    profile.squelch_db, profile.gain_db, profile.noise_db = body.squelch, body.gain_db, body.noise_level
    profile.measured_at = time.time() if body.noise_level is not None else None
    profile.updated_by = user.email
    db.commit()
    ctx.audit("profile.saved", user=user, ip=ip_of(request), target=source.name,
              details={"target": target.name, "squelch": body.squelch, "gain_db": body.gain_db})
    ctx.kick()
    nearest = capabilities.nearest_step(source.gain_steps, body.gain_db)
    warning = f"{body.gain_db:g} dB isn't one of this stick's gain steps, so it will use {nearest:g} dB." if nearest is not None else None
    return {**_profile_view(profile), "warning": warning}


@router.delete("/sources/{source_id}/profiles/{target_id}")
def delete_profile(source_id: int, target_id: int, request: Request, user: User = Depends(require("assign")), db=Depends(get_db)):
    ctx = ctx_of(request)
    _refuse_if_locked(db, user, source_id)
    profile = db.scalar(select(SdrProfile).where(SdrProfile.source_id == source_id, SdrProfile.target_id == target_id))
    if profile is None:
        raise HTTPException(404, "Profile not found")
    db.delete(profile)
    db.commit()
    ctx.audit("profile.deleted", user=user, ip=ip_of(request), target=str(source_id), details={"target_id": target_id})
    ctx.kick()
    return {"detail": "Deleted"}


# --- scheduled recorders ---------------------------------------------------
ONCE_MAX_SECONDS = 31 * 86400


class RecorderBody(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    source_id: int
    target_id: int
    enabled: bool = True
    repeat: str = "weekly"  # or "once"
    schedule_days: list[int] = Field(default_factory=list, max_length=7)
    schedule_start: str | None = None
    schedule_end: str | None = None
    once_start: str | None = Field(default=None, max_length=16)  # YYYY-MM-DDTHH:MM, in the master's time zone
    once_end: str | None = Field(default=None, max_length=16)
    on_end: str = "return"  # or "keep"
    mode: str = Field(default="takeover", pattern="^(takeover|add)$")  # on a multi-channel SDR: add as a channel


def _local_moment(ctx: Context, text: str | None, label: str) -> float:
    try:
        moment = datetime.strptime(text or "", "%Y-%m-%dT%H:%M")
    except ValueError:
        raise HTTPException(422, f"{label} must be a date and time") from None
    return moment.replace(tzinfo=ctx.cfg.tz).timestamp()


def _validate_schedule(ctx: Context, body: RecorderBody, recorder: Recorder | None) -> tuple[float | None, float | None]:
    """Checks the times. Returns a one-off window in epoch seconds, or (None, None) for a weekly one."""
    if body.on_end not in ("return", "keep"):
        raise HTTPException(422, "When it ends must be return or keep")
    if body.repeat == "once":
        start, end = _local_moment(ctx, body.once_start, "Start"), _local_moment(ctx, body.once_end, "End")
        if end <= start:
            raise HTTPException(422, "The end must be after the start")
        if end - start > ONCE_MAX_SECONDS:
            raise HTTPException(422, "A one-off schedule can last at most 31 days")
        unchanged = recorder is not None and (recorder.once_start, recorder.once_end) == (start, end)
        if end <= time.time() and not unchanged:
            raise HTTPException(422, "That time has already passed")
        return start, end
    if body.repeat != "weekly":
        raise HTTPException(422, "A schedule repeats weekly or runs once")
    if not body.schedule_days or any(day not in range(7) for day in body.schedule_days):
        raise HTTPException(422, "Choose at least one day, 0 (Monday) to 6 (Sunday)")
    if not schedule.valid_time(body.schedule_start or "") or not schedule.valid_time(body.schedule_end or ""):
        raise HTTPException(422, "Times must be HH:MM")
    return None, None


def _recorder_view(db, recorder: Recorder) -> dict:
    source, target = db.get(Source, recorder.source_id), db.get(Target, recorder.target_id)
    return {
        "id": recorder.id, "name": recorder.name, "enabled": recorder.enabled,
        "source_id": recorder.source_id, "source_name": source.name if source else "",
        "target_id": recorder.target_id, "target_name": target.name if target else "",
        "frequency_hz": target.frequency_hz if target else None,
        "schedule_days": recorder.schedule_days, "schedule_start": recorder.schedule_start,
        "schedule_end": recorder.schedule_end, "assigned_by": recorder.assigned_by,
        "repeat": "once" if recorder.once_start is not None else "weekly",
        "once_start": recorder.once_start, "once_end": recorder.once_end, "on_end": recorder.on_end or "return",
        "mode": recorder.schedule_mode or "takeover",
        "finished": recorder.once_end is not None and recorder.once_end <= time.time(),
        "running": recorder.active_since is not None,
    }


@router.get("/recorders")
def list_recorders(user: User = Depends(current_user), db=Depends(get_db)):
    views = [_recorder_view(db, r) for r in db.scalars(select(Recorder).order_by(Recorder.id))]
    if "assign" not in effective_permissions(user):
        for view in views:
            view["assigned_by"] = ""  # other people's email addresses
    return views


def _save_recorder(ctx, request, user, db, body: RecorderBody, recorder: Recorder | None):
    once_start, once_end = _validate_schedule(ctx, body, recorder)
    source, target = db.get(Source, body.source_id), db.get(Target, body.target_id)
    if source is None or target is None:
        raise HTTPException(404, "Source or target not found")
    _refuse_rtl_tcp(user, target, db.get(Target, recorder.target_id) if recorder else None)
    # A schedule overrides the base assignment, so it must honor that lock too.
    _check_lock(ctx, request, user, _base_for(db, body.source_id))
    if recorder is None:
        recorder = Recorder(name=body.name, source_id=source.id, target_id=target.id)
        db.add(recorder)
    recorder.name, recorder.source_id, recorder.target_id = body.name, source.id, target.id
    recorder.enabled = body.enabled
    if once_start is not None:
        # schedule_days stays a list, empty, so the recorder still counts as a schedule rather than a base.
        recorder.schedule_days, recorder.schedule_start, recorder.schedule_end = [], None, None
    else:
        recorder.schedule_days = sorted(set(body.schedule_days))
        recorder.schedule_start, recorder.schedule_end = body.schedule_start, body.schedule_end
    recorder.once_start, recorder.once_end = once_start, once_end
    recorder.on_end = body.on_end
    recorder.schedule_mode = "add" if body.mode == "add" else None
    recorder.assigned_by = user.email
    db.commit()
    ctx.audit("recorder.saved", user=user, ip=ip_of(request), target=recorder.name)
    ctx.kick()
    found = [w for w in (_warnings(db, source, target), _add_warning(db, source, target, body.mode)) if w]
    return {**_recorder_view(db, recorder), "warning": " ".join(found) or None}


def _add_warning(db, source: Source, target: Target, mode: str) -> str | None:
    """Why a schedule set to add a channel will take its SDR over instead, as things stand."""
    if mode != "add":
        return None
    if not source.multichannel:
        return f"{source.name} is single channel, so this schedule takes it over."
    if not _multi_capable(target):
        return f"Multi-channel records NFM, FM and AM targets only, so {target.name} takes {source.name} over."
    current = [db.get(Target, r.target_id) for r in _bases_for(db, source.id)]
    pairs = [(t.frequency_hz, t.modulation) for t in current if t is not None and t.id != target.id]
    problem = pipelines.multi_problem(pairs + [(target.frequency_hz, target.modulation)], _limit(source))
    return f"It doesn't fit alongside {source.name}'s channels now, so while it runs it takes the SDR over. {problem}" if problem else None


@router.post("/recorders", status_code=201)
def create_recorder(body: RecorderBody, request: Request, user: User = Depends(require("assign")), db=Depends(get_db)):
    return _save_recorder(ctx_of(request), request, user, db, body, None)


def _scheduled_recorder(db, recorder_id: int) -> Recorder:
    recorder = db.get(Recorder, recorder_id)
    if recorder is None or recorder.schedule_days is None:
        raise HTTPException(404, "Scheduled recorder not found")
    return recorder


@router.put("/recorders/{recorder_id}")
def update_recorder(recorder_id: int, body: RecorderBody, request: Request, user: User = Depends(require("assign")), db=Depends(get_db)):
    ctx = ctx_of(request)
    recorder = _scheduled_recorder(db, recorder_id)
    _check_lock(ctx, request, user, _base_for(db, recorder.source_id))
    return _save_recorder(ctx, request, user, db, body, recorder)


@router.delete("/recorders/{recorder_id}")
def delete_recorder(recorder_id: int, request: Request,
                    user: User = Depends(require("assign")), db=Depends(get_db)):
    ctx = ctx_of(request)
    recorder = _scheduled_recorder(db, recorder_id)
    _check_lock(ctx, request, user, _base_for(db, recorder.source_id))
    _refuse_rtl_tcp(user, db.get(Target, recorder.target_id))
    name = recorder.name
    db.delete(recorder)
    db.commit()
    ctx.audit("recorder.deleted", user=user, ip=ip_of(request), target=name)
    ctx.kick()
    return {"detail": "Deleted"}


# --- live audio ------------------------------------------------------------
@router.get("/live/{source_id}")
async def live_audio(source_id: int, request: Request, target_id: int | None = None,
                     user: User = Depends(require("listen_live")), db=Depends(get_db)):
    """One SDR's live audio, or with target_id one channel of a multi-channel SDR."""
    ctx = ctx_of(request)
    source = db.get(Source, source_id)
    if source is None:
        raise HTTPException(404, "Source not found")
    if target_id is not None and not any(r.target_id == target_id for r in _bases_for(db, source_id)):
        raise HTTPException(404, "That target isn't a channel on this SDR.")
    key = ctx.live_key(source.node_id, source.serial, target_id)
    db.close()  # don't pin a database connection for the length of the stream
    if sum(_live_counts.values()) >= LIVE_MAX_TOTAL or _live_counts.get(user.id, 0) >= LIVE_MAX_PER_USER:
        raise HTTPException(429, "Too many live streams open")
    queue = await ctx.live.subscribe(key)
    _live_counts[user.id] = _live_counts.get(user.id, 0) + 1
    ctx.audit("live.started", user=user, ip=ip_of(request), target=source.name)

    async def stream():
        recheck_at = time.time() + 15
        try:
            while True:
                try:
                    yield await aio.wait_for(queue.get(), 15)
                except asyncio.TimeoutError:
                    if await request.is_disconnected():
                        return
                if time.time() >= recheck_at:
                    recheck_at = time.time() + 15
                    # A disabled account, a signed-out session or a removed permission
                    # ends a stream that was already open when it changed.
                    with ctx.db() as session:
                        found = _current_session(request, session)
                        allowed = found is not None and "listen_live" in effective_permissions(found[0])
                    if not allowed:
                        return
        finally:
            _live_counts[user.id] -= 1
            if _live_counts[user.id] <= 0:
                _live_counts.pop(user.id, None)
            await asyncio.shield(ctx.live.unsubscribe(key, queue))

    return StreamingResponse(stream(), media_type="audio/mpeg", headers={
        "Cache-Control": "no-store", "X-Accel-Buffering": "no",
    })


# --- maps ------------------------------------------------------------------
# readsb's aircraft.json calls a UAT (978 MHz) target's address type adsr_*: an ADS-R
# rebroadcast of a message originally sent over another link, and UAT is that link.
UAT_ADDRESS_TYPES = frozenset({"adsr_icao", "adsr_other"})


@router.get("/maps/{kind}")
def map_tracks(kind: str, request: Request, _user: User = Depends(require("maps")), db=Depends(get_db)):
    if kind not in ("adsb", "ais"):
        raise HTTPException(404, "Unknown map")
    ctx = ctx_of(request)
    sources = list(db.scalars(select(Source).order_by(Source.name)))
    names = {(source.node_id, source.serial): source.name for source in sources}
    items = ctx.current_tracks(kind, names)
    if kind == "adsb":
        items = [{**item, "band": "978" if str(item.get("type") or "") in UAT_ADDRESS_TYPES else "1090",
                  "trail": ctx.trails.get(item.get("hex"))} for item in annotate_aircraft(request, db, items)]
    # "emergency" on the map means a confirmed one. readsb's own field of that name ("none" for most aircraft) is replaced.
    active = ctx.emergencies.active(kind)
    items = [{**{k: v for k, v in item.items() if k != "emergency"},
              **({"emergency": active[ident]} if (ident := emergencies.ident_for(kind, item)) in active else {})}
             for item in items]
    winners = schedule.resolve(list(db.scalars(select(Recorder))), datetime.now(ctx.cfg.tz))
    receivers = []
    for source in sources:
        if source.lat is None or source.lon is None:
            continue
        active = winners.get(source.id)
        target = db.get(Target, active.target_id) if active else None
        record = ctx.coverage().get(str(source.id))
        reach = coverage.outline((source.lat, source.lon), record["sectors"]) \
            if kind == "adsb" and record and record.get("home") == [source.lat, source.lon] else []
        receivers.append({"name": source.name, "lat": source.lat, "lon": source.lon, "listening": target.kind if target else None,
                          "coverage": reach, "farthest_km": max(record["sectors"]) if reach else None})
    return {"items": items, "receivers": receivers}


def _tar1090_json(ctx: Context, name: str) -> Response:
    """The two JSON files tar1090 polls, built from all receivers' merged data."""
    if name == "aircraft.json":
        body = {"now": time.time(), "messages": 0, "aircraft": ctx.current_tracks("adsb")}
    elif name == "receiver.json":
        body = {"version": "SentrySDR", "refresh": 1000, "history": 0}
    else:
        raise HTTPException(404, "Not found")
    return Response(json.dumps(body), media_type="application/json")


def _tar1090_dir(request: Request) -> Path:
    directory = getattr(request.app.state, "tar1090_dir", None)
    if directory is None:
        raise HTTPException(404, "tar1090 is not installed")
    return Path(directory).resolve()


@router.get("/tar1090/{path:path}", include_in_schema=False)
def tar1090_static(path: str, request: Request, _user: User = Depends(require("maps")), db=Depends(get_db)):
    root = _tar1090_dir(request)
    if path.startswith("data/"):
        body = _tar1090_json(ctx_of(request), path.removeprefix("data/"))
        db.close()
        return body
    candidate = (root / (path or "index.html")).resolve()
    if not candidate.is_relative_to(root) or not candidate.is_file():
        raise HTTPException(404, "Not found")
    db.close()  # don't hold a pool connection while the browser fetches a map asset
    return FileResponse(candidate)
