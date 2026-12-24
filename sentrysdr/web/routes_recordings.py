"""Browse, play, download and protect recordings.

Recordings are independent of the current source/target/recorder setup: each one
stores copies of those names, so past pairings stay searchable after deletion.
"""
from __future__ import annotations

import time

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel
from sqlalchemy import String, cast, func, or_, select

from .. import keywords, toneouts, uploaders
from ..models import Recording, UploadJob, User
from .deps import ctx_of, current_user, get_db, ip_of, require
from .routes_alerts import important_condition, user_words

router = APIRouter(prefix="/api/recordings")

# Each request can cost ClearCut's owner real transcription time.
TRANSCRIBE_LIMIT = 30
TRANSCRIBE_WINDOW = 3600


def _view(recording: Recording, uploads: list[UploadJob] | None = None, words: list[str] | None = None) -> dict:
    matches = keywords.matches(words or [], recording.transcript)
    return {
        "important": bool(recording.important), "important_by": recording.important_by, "matches": matches,
        "id": recording.id, "node_name": recording.node_name, "serial": recording.serial,
        "source_id": recording.source_id, "source_name": recording.source_name,
        "target_id": recording.target_id, "target_name": recording.target_name,
        "recorder_name": recording.recorder_name, "frequency_hz": recording.frequency_hz,
        "modulation": recording.modulation, "started_at": recording.started_at,
        "ended_at": recording.ended_at, "duration": recording.duration,
        "size_bytes": recording.size_bytes, "protected": recording.protected,
        "transcript": recording.transcript, "tone": recording.tone, "unit_id": recording.unit_id,
        "unit_ids": recording.unit_ids or ([recording.unit_id] if recording.unit_id else []),
        "tone_outs": [{**page, "label": toneouts.describe(page)} for page in recording.tone_outs or []],
        "data_only": bool(recording.data_only), "data_note": recording.data_note,
        "clearcut_system": recording.clearcut_system,
        "uploads": [{"destination": u.destination, "status": u.status, "detail": u.last_error} for u in uploads or []],
    }


@router.get("")
def list_recordings(
    search: str | None = Query(default=None, max_length=120),
    source_id: int | None = None, target_id: int | None = None,
    start: float | None = None, end: float | None = None, protected: bool | None = None,
    targets: str | None = Query(default=None, max_length=600, pattern=r"^\d+(,\d+){0,49}$"),
    tone: str | None = Query(default=None, max_length=16),
    tone_out: int | None = None,  # a page from the Tone-outs table, matched inside the stored JSON
    data_only: bool | None = None,  # None: both; False: voice calls only, as Scanner asks
    ended_after: float | None = None,  # for players: calls finished since then, oldest first
    important: bool = False,  # marked important, or matching this user's keywords
    call: str | None = Query(default=None, max_length=36, pattern=r"^[0-9a-f-]{36}$"),  # one call, as linked from an alert email
    order: str = Query(default="desc", pattern="^(asc|desc)$"),
    limit: int = Query(default=50, ge=1, le=200), offset: int = Query(default=0, ge=0),
    user: User = Depends(require("listen_recordings")), db=Depends(get_db),
):
    words = user_words(db, user, "calls")
    conditions = []
    if important:
        conditions.append(important_condition(Recording.transcript, Recording.important, words))
    if search:
        pattern = "%" + search.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        conditions.append(or_(
            Recording.target_name.like(pattern, escape="\\"), Recording.source_name.like(pattern, escape="\\"),
            Recording.recorder_name.like(pattern, escape="\\"), Recording.transcript.like(pattern, escape="\\"),
            Recording.data_note.like(pattern, escape="\\"), Recording.unit_id.like(pattern, escape="\\"),
            cast(Recording.unit_ids, String).like(pattern, escape="\\"),
        ))
    if call:
        conditions.append(Recording.id == call)
    if source_id is not None:
        conditions.append(Recording.source_id == source_id)
    if target_id is not None:
        conditions.append(Recording.target_id == target_id)
    if start is not None:
        conditions.append(Recording.started_at >= start)
    if end is not None:
        conditions.append(Recording.started_at <= end)
    if protected is not None:
        conditions.append(Recording.protected.is_(protected))
    if targets:
        conditions.append(Recording.target_id.in_([int(t) for t in targets.split(",")]))
    if tone:
        conditions.append(Recording.tone == tone)
    if tone_out is not None:
        # tone_outs is JSON stored as text, so match the page's id. The comma or brace
        # after it keeps 3 from matching inside 13.
        conditions.append(or_(
            cast(Recording.tone_outs, String).like(f'%"id": {tone_out},%'),
            cast(Recording.tone_outs, String).like(f'%"id": {tone_out}}}%'),
        ))
    if data_only is not None:
        conditions.append(Recording.data_only.is_(True) if data_only else or_(
            Recording.data_only.is_(False), Recording.data_only.is_(None)))
    if ended_after is not None:
        conditions.append(Recording.ended_at > ended_after)
    if ended_after is not None:
        ordering = (Recording.ended_at.asc(),)  # players take calls in the order they finished
    elif order == "asc":
        ordering = (Recording.started_at.asc(), Recording.id.asc())
    else:
        ordering = (Recording.started_at.desc(), Recording.id.desc())
    total = db.scalar(select(func.count()).select_from(Recording).where(*conditions))
    rows = list(db.scalars(select(Recording).where(*conditions).order_by(*ordering).limit(limit).offset(offset)))
    jobs: dict[str, list[UploadJob]] = {}
    if rows:
        for job in db.scalars(select(UploadJob).where(UploadJob.recording_id.in_([r.id for r in rows]))):
            jobs.setdefault(job.recording_id, []).append(job)
    return {"total": total, "items": [_view(r, jobs.get(r.id), words) for r in rows]}


def _get(db, recording_id: str) -> Recording:
    recording = db.get(Recording, recording_id)
    if recording is None:
        raise HTTPException(404, "Recording not found")
    return recording


def _file(request: Request, recording: Recording):
    path = ctx_of(request).recording_path(recording)
    if path is None:
        raise HTTPException(404, "Audio file is missing")
    return path


@router.get("/{recording_id}/audio")
def play(recording_id: str, request: Request, _user: User = Depends(require("listen_recordings")), db=Depends(get_db)):
    recording = _get(db, recording_id)
    path = _file(request, recording)
    db.close()  # don't hold a pool connection while a browser streams the file
    return FileResponse(path, media_type="audio/mpeg",
                        headers={"Cache-Control": "private, max-age=3600"})


@router.get("/{recording_id}/download")
def download(recording_id: str, request: Request, user: User = Depends(require("download")), db=Depends(get_db)):
    recording = _get(db, recording_id)
    path = _file(request, recording)
    filename = f"sentrysdr-{recording.id}.mp3"
    ctx_of(request).audit("recording.downloaded", user=user, ip=ip_of(request), target=recording.id)
    db.close()  # the file send can take a while; free the connection first
    return FileResponse(path, media_type="audio/mpeg", filename=filename)


class ProtectBody(BaseModel):
    protected: bool


@router.post("/{recording_id}/protect")
def protect(recording_id: str, body: ProtectBody, request: Request, user: User = Depends(require("protect")), db=Depends(get_db)):
    recording = _get(db, recording_id)
    recording.protected = body.protected
    db.commit()
    ctx_of(request).audit("recording.protect", user=user, ip=ip_of(request), target=recording.id, details={"protected": body.protected})
    return _view(recording)


@router.post("/{recording_id}/transcribe")
async def transcribe(recording_id: str, request: Request, user: User = Depends(require("transcribe")), db=Depends(get_db)):
    """Ask ClearCut to transcribe a call that was uploaded to it."""
    ctx = ctx_of(request)
    recording = _get(db, recording_id)
    if recording.transcript:
        return _view(recording)
    uploaded = db.scalar(select(UploadJob).where(
        UploadJob.recording_id == recording.id, UploadJob.destination == "clearcut", UploadJob.status == "done",
    ))
    server = ctx.get_setting("clearcut_server")
    if not uploaded or not server or not recording.clearcut_system:
        raise HTTPException(409, "This call hasn't been uploaded to ClearCut")
    key = f"transcribe:{user.id}"
    if ctx.limiter.blocked(key, TRANSCRIBE_LIMIT, TRANSCRIBE_WINDOW):
        raise HTTPException(429, "Too many transcript requests. Try again later.")
    ctx.limiter.hit(key, TRANSCRIBE_WINDOW)
    db.commit()  # don't hold a pool connection through ClearCut's replies
    try:
        async with httpx.AsyncClient(transport=ctx.http_transport, follow_redirects=False) as client:
            call_id = recording.clearcut_call_id
            if not call_id:
                calls = await uploaders.clearcut_calls(client, server, recording.clearcut_system, recording.clearcut_talkgroup)
                match = uploaders.match_call(calls, recording.started_at)
                if match is None or not match.get("id"):
                    raise HTTPException(409, "ClearCut isn't listing this call yet. Try again shortly.")
                call_id = str(match["id"])[:64]
                recording.clearcut_call_id = call_id
                db.commit()
            call = await uploaders.clearcut_transcribe(client, server, call_id)
    except (uploaders.UploadError, httpx.HTTPError) as exc:
        raise HTTPException(502, "ClearCut couldn't transcribe this call right now") from exc
    recording.transcript = uploaders.transcript_text(call)
    recording.transcript_at = time.time()
    db.commit()
    ctx.audit("recording.transcribe_requested", user=user, ip=ip_of(request), target=recording.id)
    return _view(recording)


@router.delete("/{recording_id}")
def delete_recording(recording_id: str, request: Request, user: User = Depends(current_user), db=Depends(get_db)):
    if user.role != "admin":
        raise HTTPException(403, "Administrator access required")
    recording = _get(db, recording_id)
    if recording.protected:
        raise HTTPException(409, "Remove protection before deleting this recording")
    path = ctx_of(request).recording_path(recording)
    if path:
        path.unlink(missing_ok=True)
    db.delete(recording)
    db.commit()
    ctx_of(request).audit("recording.deleted", user=user, ip=ip_of(request), target=recording_id)
    return {"detail": "Deleted"}
