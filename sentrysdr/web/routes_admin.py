"""Administrator routes: users, bans, audit log, settings."""
from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import re
import os
import secrets as pysecrets
import shutil
import sqlite3
import tarfile
import tempfile
import time
import uuid
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from fastapi import APIRouter, BackgroundTasks, Depends, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel, Field
from sqlalchemy import delete, func, or_, select, update

from .. import acars, health, keepalive, notify, security, toneouts, uploaders
from ..context import SECRET_SETTINGS, SETTING_DEFAULTS
from ..config import SERIAL_RE
from ..models import AuditLog, Ban, KeepAliveFire, KeepAliveSchedule, Node, PeerLink, ToneOut, ToneTable, UploadSystem, Target, User, UserSession, UserWatch
from .deps import ALL_PERMISSIONS, admin_user, ctx_of, effective_permissions, get_db, ip_of
from .routes_account import check_new_password, confirm_password, normalize_email, revoke_sessions

router = APIRouter(prefix="/api/admin", dependencies=[Depends(admin_user)])


def admin_view(user: User) -> dict:
    return {
        "id": user.id, "email": user.email, "name": user.name, "status": user.status, "role": user.role,
        "perm_overrides": user.perm_overrides or {}, "permissions": sorted(effective_permissions(user)),
        "totp_enabled": user.totp_enabled, "must_change_password": user.must_change_password,
        "created_at": user.created_at, "last_login_at": user.last_login_at,
        "last_ip": user.last_ip, "signup_ip": user.signup_ip,
    }


def _get_user(db, user_id: int) -> User:
    user = db.get(User, user_id)
    if user is None:
        raise HTTPException(404, "User not found")
    return user


def _active_admins(db) -> int:
    return len(list(db.scalars(select(User.id).where(User.role == "admin", User.status == "active"))))


@router.get("/users")
def list_users(status: str | None = None, db=Depends(get_db)):
    query = select(User).order_by(User.created_at.desc())
    if status:
        query = query.where(User.status == status)
    return [admin_view(u) for u in db.scalars(query)]


class UserPatch(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=120)
    email: str | None = Field(default=None, max_length=254)
    role: str | None = None
    status: str | None = None
    perm_overrides: dict[str, bool] | None = None


@router.patch("/users/{user_id}")
def update_user(user_id: int, body: UserPatch, request: Request, admin: User = Depends(admin_user), db=Depends(get_db)):
    ctx = ctx_of(request)
    user = _get_user(db, user_id)
    changes = body.model_dump(exclude_none=True)
    if body.role is not None and body.role not in ("admin", "operator", "listener"):
        raise HTTPException(422, "Unknown role")
    if body.status is not None and body.status not in ("active", "denied", "disabled"):
        raise HTTPException(422, "Unknown status")
    if body.perm_overrides is not None and set(body.perm_overrides) - set(ALL_PERMISSIONS):
        raise HTTPException(422, "Unknown permission")
    removes_admin = user.role == "admin" and user.status == "active" and (
        (body.role not in (None, "admin")) or (body.status not in (None, "active"))
    )
    if removes_admin and _active_admins(db) <= 1:
        raise HTTPException(409, "This is the last active administrator")
    if body.name is not None:
        user.name = body.name.strip()
    if body.email is not None:
        email = normalize_email(body.email)
        if email != user.email and db.scalar(select(User).where(User.email == email)):
            raise HTTPException(409, "Another account already uses that email")
        user.email = email
    if body.role is not None:
        user.role = body.role
    if body.perm_overrides is not None:
        user.perm_overrides = body.perm_overrides
    if body.status is not None:
        user.status = body.status
        if body.status != "active":
            revoke_sessions(db, user.id)
    db.commit()
    ctx.audit("admin.user_updated", user=admin, ip=ip_of(request), target=user.email, details=changes)
    return admin_view(user)


@router.post("/users/{user_id}/reset-password")
def reset_password(user_id: int, request: Request, admin: User = Depends(admin_user), db=Depends(get_db)):
    """Issue a one-time temporary password, shown once, that must then be changed."""
    ctx = ctx_of(request)
    user = _get_user(db, user_id)
    temporary = pysecrets.token_urlsafe(15)
    check_new_password(temporary)
    user.password_hash = security.hash_password(temporary)
    user.must_change_password = True
    revoke_sessions(db, user.id)
    db.commit()
    ctx.audit("admin.password_reset", user=admin, ip=ip_of(request), target=user.email)
    return {"temporary_password": temporary}


@router.post("/users/{user_id}/reset-totp")
def reset_totp(user_id: int, request: Request, admin: User = Depends(admin_user), db=Depends(get_db)):
    ctx = ctx_of(request)
    user = _get_user(db, user_id)
    user.totp_enabled, user.totp_secret_enc, user.totp_last_step = False, None, 0
    revoke_sessions(db, user.id)
    db.commit()
    ctx.audit("admin.totp_reset", user=admin, ip=ip_of(request), target=user.email)
    return admin_view(user)


@router.get("/users/{user_id}/sessions")
def user_sessions(user_id: int, db=Depends(get_db)):
    rows = db.scalars(select(UserSession).where(UserSession.user_id == user_id).order_by(UserSession.created_at.desc()))
    return [{"created_at": s.created_at, "expires_at": s.expires_at, "ip": s.ip, "user_agent": s.user_agent} for s in rows]


@router.get("/audit")
def audit_log(
    user_id: int | None = None, search: str | None = Query(default=None, max_length=120),
    limit: int = Query(default=200, le=1000), before: float | None = None, db=Depends(get_db),
):
    query = select(AuditLog).order_by(AuditLog.ts.desc()).limit(limit)
    if user_id is not None:
        query = query.where(AuditLog.user_id == user_id)
    if before is not None:
        query = query.where(AuditLog.ts < before)
    if search:
        pattern = "%" + search.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        query = query.where(or_(
            AuditLog.action.like(pattern, escape="\\"), AuditLog.email.like(pattern, escape="\\"),
            AuditLog.ip.like(pattern, escape="\\"), AuditLog.target.like(pattern, escape="\\"),
        ))
    return [
        {"id": r.id, "ts": r.ts, "user_id": r.user_id, "email": r.email, "ip": r.ip,
         "action": r.action, "target": r.target, "details": r.details}
        for r in db.scalars(query)
    ]


class BanBody(BaseModel):
    kind: str
    value: str = Field(min_length=1, max_length=254)
    reason: str = Field(default="", max_length=255)


@router.get("/bans")
def list_bans(db=Depends(get_db)):
    return [
        {"id": b.id, "kind": b.kind, "value": b.value, "reason": b.reason, "created_by": b.created_by, "created_at": b.created_at}
        for b in db.scalars(select(Ban).order_by(Ban.created_at.desc()))
    ]


@router.post("/bans", status_code=201)
def add_ban(body: BanBody, request: Request, admin: User = Depends(admin_user), db=Depends(get_db)):
    ctx = ctx_of(request)
    my_ip = ip_of(request)
    if body.kind == "email":
        value = normalize_email(body.value)
        if value == admin.email:
            raise HTTPException(409, "You can't ban your own account")
    elif body.kind == "ip":
        try:
            network = ipaddress.ip_network(body.value.strip(), strict=False)
        except ValueError as exc:
            raise HTTPException(422, "Enter a valid IP address or CIDR range") from exc
        value = str(network)
        try:
            if ipaddress.ip_address(my_ip) in network:
                raise HTTPException(409, "That would ban your own address")
        except ValueError:
            pass
    else:
        raise HTTPException(422, "Ban kind must be email or ip")
    db.add(Ban(kind=body.kind, value=value, reason=body.reason, created_by=admin.email))
    if body.kind == "email":
        banned = db.scalar(select(User).where(User.email == value))
        if banned:
            revoke_sessions(db, banned.id)
    db.commit()
    ctx.bans_cache = (0.0, [])
    ctx.audit("admin.ban_added", user=admin, ip=my_ip, target=value, details={"kind": body.kind, "reason": body.reason})
    return {"detail": "Banned"}


@router.delete("/bans/{ban_id}")
def remove_ban(ban_id: int, request: Request, admin: User = Depends(admin_user), db=Depends(get_db)):
    ctx = ctx_of(request)
    ban = db.get(Ban, ban_id)
    if ban is None:
        raise HTTPException(404, "Ban not found")
    value = ban.value
    db.delete(ban)
    db.commit()
    ctx.bans_cache = (0.0, [])
    ctx.audit("admin.ban_removed", user=admin, ip=ip_of(request), target=value)
    return {"detail": "Removed"}


# --- tone tables: named groups of tone-out rows, one per site's QC2 plan -----------------
def tone_table_view(table: ToneTable) -> dict:
    return {"id": table.id, "name": table.name, "is_default": table.is_default}


def _default_tone_table_id(db) -> int:
    table_id = db.scalar(select(ToneTable.id).where(ToneTable.is_default))
    if table_id is None:
        raise HTTPException(500, "No default tone table; restart the server to create one")
    return table_id


class ToneTableBody(BaseModel):
    name: str = Field(min_length=1, max_length=80)


def _check_tone_table(db, body: ToneTableBody, table_id: int | None = None) -> None:
    other = db.scalar(select(ToneTable).where(ToneTable.name == body.name, ToneTable.id != (table_id or 0)))
    if other:
        raise HTTPException(409, f"A tone table named {body.name} already exists")


@router.get("/tone-tables")
def list_tone_tables(db=Depends(get_db)):
    return [tone_table_view(t) for t in db.scalars(select(ToneTable).order_by(ToneTable.is_default.desc(), ToneTable.name))]


@router.post("/tone-tables", status_code=201)
def create_tone_table(body: ToneTableBody, request: Request, admin: User = Depends(admin_user), db=Depends(get_db)):
    _check_tone_table(db, body)
    table = ToneTable(name=body.name, is_default=False)
    db.add(table)
    db.commit()
    ctx_of(request).audit("tone_table.created", user=admin, ip=ip_of(request), target=table.name)
    return tone_table_view(table)


@router.put("/tone-tables/{table_id}")
def rename_tone_table(table_id: int, body: ToneTableBody, request: Request, admin: User = Depends(admin_user), db=Depends(get_db)):
    table = db.get(ToneTable, table_id)
    if table is None:
        raise HTTPException(404, "Tone table not found")
    _check_tone_table(db, body, table_id)
    table.name = body.name
    db.commit()
    ctx_of(request).audit("tone_table.renamed", user=admin, ip=ip_of(request), target=table.name)
    return tone_table_view(table)


@router.delete("/tone-tables/{table_id}")
def delete_tone_table(table_id: int, request: Request, admin: User = Depends(admin_user), db=Depends(get_db)):
    table = db.get(ToneTable, table_id)
    if table is None:
        raise HTTPException(404, "Tone table not found")
    if table.is_default:
        raise HTTPException(409, "The default tone table can't be deleted")
    name = table.name
    default_id = _default_tone_table_id(db)
    db.execute(update(ToneOut).where(ToneOut.table_id == table_id).values(table_id=default_id))
    db.execute(update(Target).where(Target.tone_table_id == table_id).values(tone_table_id=None))
    db.delete(table)
    db.commit()
    ctx_of(request).audit("tone_table.deleted", user=admin, ip=ip_of(request), target=name)
    return {"detail": "Deleted"}


# --- tone-outs: the pages the master names ----------------------------------------------
MAX_TONE_OUTS = 500


def tone_out_view(row: ToneOut) -> dict:
    return {"id": row.id, "table_id": row.table_id, "name": row.name, "a_hz": row.a_hz, "b_hz": row.b_hz, "notes": row.notes}


class ToneOutBody(BaseModel):
    table_id: int | None = None  # which named table the row is in; None is the default table
    name: str = Field(min_length=1, max_length=120)
    a_hz: float = Field(ge=toneouts.LOW_HZ, le=toneouts.HIGH_HZ)
    b_hz: float | None = Field(default=None, ge=toneouts.LOW_HZ, le=toneouts.HIGH_HZ)  # None: one long tone
    notes: str = Field(default="", max_length=300)


def _resolve_tone_table(db, body: ToneOutBody) -> int:
    table_id = body.table_id if body.table_id is not None else _default_tone_table_id(db)
    if db.get(ToneTable, table_id) is None:
        raise HTTPException(422, f"Tone table {table_id} doesn't exist")
    return table_id


def _check_tone_out(db, body: ToneOutBody, table_id: int, row_id: int | None = None) -> None:
    if body.b_hz is not None and toneouts.close(body.b_hz, body.a_hz):
        raise HTTPException(422, "The A and B tones must differ by more than 1.5%, or a decoder can't tell them apart")
    for other in db.scalars(select(ToneOut).where(ToneOut.table_id == table_id, ToneOut.id != (row_id or 0))):
        if (other.b_hz is None) == (body.b_hz is None) and toneouts.close(body.a_hz, other.a_hz) \
                and (body.b_hz is None or toneouts.close(body.b_hz, other.b_hz)):
            raise HTTPException(409, f"{other.name} has the same tones, within 1.5%")


@router.get("/tone-outs")
def list_tone_outs(db=Depends(get_db)):
    return [tone_out_view(r) for r in db.scalars(select(ToneOut).order_by(ToneOut.name))]


@router.post("/tone-outs", status_code=201)
def create_tone_out(body: ToneOutBody, request: Request, admin: User = Depends(admin_user), db=Depends(get_db)):
    if db.scalar(select(func.count()).select_from(ToneOut)) >= MAX_TONE_OUTS:
        raise HTTPException(409, f"At most {MAX_TONE_OUTS} tone-outs")
    table_id = _resolve_tone_table(db, body)
    _check_tone_out(db, body, table_id)
    row = ToneOut(**{**body.model_dump(), "table_id": table_id})
    db.add(row)
    db.commit()
    ctx_of(request).audit("tone_out.created", user=admin, ip=ip_of(request), target=row.name)
    return tone_out_view(row)


@router.put("/tone-outs/{row_id}")
def update_tone_out(row_id: int, body: ToneOutBody, request: Request, admin: User = Depends(admin_user), db=Depends(get_db)):
    row = db.get(ToneOut, row_id)
    if row is None:
        raise HTTPException(404, "Tone-out not found")
    table_id = _resolve_tone_table(db, body)
    _check_tone_out(db, body, table_id, row_id)
    for key, value in {**body.model_dump(), "table_id": table_id}.items():
        setattr(row, key, value)
    db.commit()
    ctx_of(request).audit("tone_out.updated", user=admin, ip=ip_of(request), target=row.name)
    return tone_out_view(row)


@router.delete("/tone-outs/{row_id}")
def delete_tone_out(row_id: int, request: Request, admin: User = Depends(admin_user), db=Depends(get_db)):
    row = db.get(ToneOut, row_id)
    if row is None:
        raise HTTPException(404, "Tone-out not found")
    name = row.name
    db.delete(row)
    db.execute(delete(UserWatch).where(UserWatch.kind == "toneout", UserWatch.value == str(row_id)))
    db.commit()
    ctx_of(request).audit("tone_out.deleted", user=admin, ip=ip_of(request), target=name)
    return {"detail": "Deleted"}


class ToneOutImport(BaseModel):
    table_id: int | None = None  # which named table the rows land in; None is the default table
    text: str = Field(max_length=100_000)  # CSV: name, A Hz, B Hz (empty for a long tone), notes


@router.post("/tone-outs/import")
def import_tone_outs(body: ToneOutImport, request: Request, admin: User = Depends(admin_user), db=Depends(get_db)):
    """Add rows from CSV. A header row, and rows already in the table, are skipped; bad rows are listed."""
    import csv
    import io
    added, skipped, problems = 0, 0, []
    for number, cells in enumerate(csv.reader(io.StringIO(body.text)), start=1):
        cells = [c.strip() for c in cells]
        if not any(cells):
            continue
        try:
            row = ToneOutBody(name=cells[0], a_hz=float(cells[1]), b_hz=float(cells[2]) if len(cells) > 2 and cells[2] else None,
                              notes=cells[3] if len(cells) > 3 else "", table_id=body.table_id)
        except (IndexError, ValueError):
            if number == 1:
                continue  # a header
            problems.append(f"Line {number}: needs a name, an A tone and maybe a B tone, in Hz")
            continue
        try:
            table_id = _resolve_tone_table(db, row)
            _check_tone_out(db, row, table_id)
        except HTTPException as exc:
            if exc.status_code == 409:
                skipped += 1
                continue
            problems.append(f"Line {number}: {exc.detail}")
            continue
        if db.scalar(select(func.count()).select_from(ToneOut)) >= MAX_TONE_OUTS:
            problems.append(f"Stopped at line {number}: at most {MAX_TONE_OUTS} tone-outs")
            break
        db.add(ToneOut(**{**row.model_dump(), "table_id": table_id}))
        db.flush()
        added += 1
    db.commit()
    ctx_of(request).audit("tone_out.imported", user=admin, ip=ip_of(request), details={"added": added})
    return {"added": added, "skipped": skipped, "problems": problems[:50]}

@router.get("/tone-outs/export")
def export_tone_outs(table_id: int | None = None, admin: User = Depends(admin_user), db=Depends(get_db)):
    """One table's rows as CSV, in the shape the import reads back: name, A, B, notes."""
    table = db.get(ToneTable, table_id) if table_id is not None else db.scalar(select(ToneTable).where(ToneTable.is_default))
    if table is None:
        raise HTTPException(404, "Tone table not found")
    import csv
    import io
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(["Name", "A", "B", "Notes"])
    for row in db.scalars(select(ToneOut).where(ToneOut.table_id == table.id).order_by(ToneOut.name)):
        writer.writerow([row.name, row.a_hz, row.b_hz if row.b_hz is not None else "", row.notes])
    filename = re.sub(r"[^-\w]+", "-", table.name).strip("-").lower() or "tone-outs"
    return Response(out.getvalue(), media_type="text/csv",
                    headers={"Content-Disposition": f'attachment; filename="{filename}-tones.csv"'})

# --- upload systems: Broadcastify Calls nodes, ClearCut and RDIO Scanner systems ------
SERVICE_NAMES = {"broadcastify": "Broadcastify", "clearcut": "ClearCut", "rdio": "RDIO"}
CLEARCUT_SYSTEM_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
# Which target fields point at a system, for each service.
SYSTEM_REF_FIELDS = {"broadcastify": ("broadcastify_enabled", "broadcastify_system_ref"),
                     "clearcut": ("clearcut_enabled", "clearcut_system_ref"),
                     "rdio": ("rdio_enabled", "rdio_system_ref")}


def system_view(system: UploadSystem) -> dict:
    return {"id": system.id, "service": system.kind, "name": system.name, "system_id": system.label,
            "key_set": bool(system.api_key_sealed)}


class UploadSystemBody(BaseModel):
    service: str = Field(default="broadcastify", pattern=r"^(broadcastify|clearcut|rdio)$")
    name: str = Field(min_length=1, max_length=120)
    system_id: str | int  # a number, or ClearCut's text ID; checked by _system_number
    api_key: str | None = Field(default=None, max_length=500)  # leave out to keep the saved key


def _system_number(service: str, value) -> tuple[int, str | None]:
    """The system ID as stored: (system_id, code). ClearCut's is text, the others' numbers."""
    text_value = str(value).strip()[:65]  # longer than any ID, so too long is still refused
    if service == "clearcut":
        if not CLEARCUT_SYSTEM_RE.match(text_value):
            raise HTTPException(422, "A ClearCut system ID is letters, numbers, dots, dashes and underscores, like us-ny-monroe")
        return 0, text_value
    if not text_value.isascii() or not text_value.isdigit() or int(text_value) < 1 or int(text_value) > 2**31 - 1:
        raise HTTPException(422, f"A {SERVICE_NAMES[service]} system ID is a whole number")
    return int(text_value), None


def _refuse_duplicate(db, service: str, number: int, code: str | None, system_ref: int | None = None) -> None:
    same = db.scalar(select(UploadSystem).where(
        UploadSystem.service == service, UploadSystem.system_id == number,
        UploadSystem.code.is_(None) if code is None else UploadSystem.code == code,
        UploadSystem.id != (system_ref or 0)))
    if same:
        raise HTTPException(409, f"{same.name} is already that {SERVICE_NAMES[service]} system")


@router.get("/upload-systems")
def list_upload_systems(db=Depends(get_db)):
    return [system_view(s) for s in db.scalars(select(UploadSystem).order_by(UploadSystem.service, UploadSystem.name))]


@router.post("/upload-systems", status_code=201)
def create_upload_system(body: UploadSystemBody, request: Request, admin: User = Depends(admin_user), db=Depends(get_db)):
    ctx = ctx_of(request)
    number, code = _system_number(body.service, body.system_id)
    if not body.api_key:
        raise HTTPException(422, "An API key is required")
    _refuse_duplicate(db, body.service, number, code)
    system = UploadSystem(service=body.service, name=body.name, system_id=number, code=code,
                          api_key_sealed=ctx.secrets.seal(body.api_key))
    db.add(system)
    db.commit()
    ctx.audit("upload_system.created", user=admin, ip=ip_of(request), target=system.name, details={"service": body.service})
    return system_view(system)


@router.put("/upload-systems/{system_ref}")
def update_upload_system(system_ref: int, body: UploadSystemBody, request: Request, admin: User = Depends(admin_user), db=Depends(get_db)):
    ctx = ctx_of(request)
    system = db.get(UploadSystem, system_ref)
    if system is None:
        raise HTTPException(404, "System not found")
    if body.service != system.kind:
        raise HTTPException(422, "A system can't move to another service. Add a new one instead.")
    number, code = _system_number(system.kind, body.system_id)
    _refuse_duplicate(db, system.kind, number, code, system_ref)
    system.name, system.system_id, system.code = body.name, number, code
    if body.api_key:
        system.api_key_sealed = ctx.secrets.seal(body.api_key)
    db.commit()
    ctx.audit("upload_system.updated", user=admin, ip=ip_of(request), target=system.name,
              details={"service": system.kind, "key_changed": bool(body.api_key)})
    return system_view(system)


@router.delete("/upload-systems/{system_ref}")
def delete_upload_system(system_ref: int, request: Request, admin: User = Depends(admin_user), db=Depends(get_db)):
    ctx = ctx_of(request)
    system = db.get(UploadSystem, system_ref)
    if system is None:
        raise HTTPException(404, "System not found")
    enabled, ref = SYSTEM_REF_FIELDS[system.kind]
    user = db.scalar(select(Target.name).where(getattr(Target, ref) == system_ref, getattr(Target, enabled).is_(True)))
    if user:
        raise HTTPException(409, f"{user} still uploads to this system. Change that target first.")
    name, service = system.name, system.kind
    db.delete(system)
    db.commit()
    ctx.audit("upload_system.deleted", user=admin, ip=ip_of(request), target=name, details={"service": service})
    return {"detail": "Deleted"}


@router.post("/upload-systems/{system_ref}/test")
async def test_upload_system(system_ref: int, request: Request, admin: User = Depends(admin_user), db=Depends(get_db)):
    """Check saved credentials with Broadcastify. Sends no call. The others have no such check."""
    ctx = ctx_of(request)
    system = db.get(UploadSystem, system_ref)
    if system is None:
        raise HTTPException(404, "System not found")
    if system.kind != "broadcastify":
        raise HTTPException(409, f"{SERVICE_NAMES[system.kind]} has no way to check credentials without sending a call")
    server, number, name = ctx.get_setting("broadcastify_server"), system.system_id, system.name
    key = ctx.secrets.open(system.api_key_sealed) if system.api_key_sealed else ""
    db.commit()
    if not server or not key:
        raise HTTPException(409, "The Broadcastify server or this system's key isn't set")
    ctx.audit("upload_system.tested", user=admin, ip=ip_of(request), target=name, details={"service": "broadcastify"})
    try:
        async with httpx.AsyncClient(transport=ctx.http_transport, timeout=uploaders.UPLOAD_TIMEOUT, follow_redirects=False) as client:
            return {"reply": await uploaders.broadcastify_test(client, server, number, key)}
    except (uploaders.UploadError, httpx.HTTPError) as exc:
        raise HTTPException(502, str(exc)[:200] or "Couldn't reach Broadcastify") from None


@router.get("/settings")
def get_settings(request: Request):
    ctx = ctx_of(request)
    values = {key: ctx.get_setting(key) for key in SETTING_DEFAULTS}
    # Stored API keys are write-only: the interface learns only whether one is set.
    values.update({f"{key}_set": bool(ctx.get_setting(key)) for key in SECRET_SETTINGS})
    values["recordings_dir"] = str(ctx.cfg.recordings_dir)
    values["log_dir"] = str(ctx.cfg.log_dir)
    values["recordings_bytes"] = ctx.recordings_size()
    values["disk"] = health.disk(ctx.cfg.recordings_dir)
    return values


class SettingsBody(BaseModel):
    audit_retention_days: int | None = Field(default=None, ge=0, le=36500)
    recording_retention_days: int | None = Field(default=None, ge=0, le=36500)
    recording_retention_gb: float | None = Field(default=None, ge=0, le=1_000_000)
    registration_open: bool | None = None
    rdio_server: str | None = Field(default=None, max_length=500)
    clearcut_server: str | None = Field(default=None, max_length=500)
    clearcut_page_url: str | None = Field(default=None, max_length=500)
    broadcastify_server: str | None = Field(default=None, max_length=500)
    map_tile_url: str | None = Field(default=None, max_length=500)
    message_retention_days: int | None = Field(default=None, ge=0, le=36500)
    airframes_station_id: str | None = Field(default=None, max_length=40)
    airframes_feed: str | None = Field(default=None, max_length=260)
    email_alerts_enabled: bool | None = None
    email_daily_cap: int | None = Field(default=None, ge=1, le=1000)
    smtp_host: str | None = Field(default=None, max_length=253, pattern=r"^[A-Za-z0-9.\-:\[\]]*$")
    smtp_port: int | None = Field(default=None, ge=1, le=65535)
    smtp_security: str | None = Field(default=None, pattern=r"^(starttls|tls|none)$")
    smtp_username: str | None = Field(default=None, max_length=254)
    smtp_password: str | None = Field(default=None, max_length=500)
    smtp_from: str | None = Field(default=None, max_length=254)


def _check_url(value: str) -> None:
    if value and (urlsplit(value).scheme not in ("http", "https") or not urlsplit(value).hostname):
        raise HTTPException(422, f"Not a valid http(s) URL: {value}")


@router.patch("/settings")
def update_settings(body: SettingsBody, request: Request, admin: User = Depends(admin_user)):
    ctx = ctx_of(request)
    changed = []
    if body.airframes_station_id and not acars.STATION_RE.match(body.airframes_station_id):
        raise HTTPException(422, "A station ID is letters, numbers and dashes, like KE-KSEA-ACARS")
    if body.airframes_feed is not None and not acars.FEED_RE.match(body.airframes_feed):
        raise HTTPException(422, "The airframes.io address is host:port, like feed.acars.io:5550")
    if body.smtp_from and not re.fullmatch(r"[^\r\n<>@]*<?[^\s<>@]+@[^\s<>@]+\.[^\s<>@]+>?", body.smtp_from.strip()):
        raise HTTPException(422, "The From address should look like alerts@example.com, or SentrySDR <alerts@example.com>")
    security_choice = body.smtp_security or ctx.get_setting("smtp_security")
    host = body.smtp_host if body.smtp_host is not None else ctx.get_setting("smtp_host")
    if security_choice == "none" and host and not notify.is_loopback(host.strip()):
        raise HTTPException(422, "Without TLS, the mail server must be on this machine (localhost), or the password would cross the network unencrypted")
    for key, value in body.model_dump(exclude_none=True).items():
        if key in SECRET_SETTINGS:
            ctx.set_setting(key, ctx.secrets.seal(value) if value else "")
        elif isinstance(value, bool):
            ctx.set_setting(key, "true" if value else "false")
        else:
            if key.endswith(("_server", "_url")):
                _check_url(str(value).replace("{s}", "a"))
            ctx.set_setting(key, str(value))
        changed.append(key)
    ctx.audit("admin.settings_updated", user=admin, ip=ip_of(request), details={"keys": changed})
    return get_settings(request)


# --- peer links: master-to-master feeds (phase 1, feed-only) ---------------------------
# A peer link fronts its own Node row: the key lives in the same Node.key_hash store the
# device middleware already checks, and the peer's shared sources arrive as ordinary ones.
class PeerLinkBody(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    # The sharer's end: where to dial and what to share. Absent on a link this server issued.
    url: str | None = Field(default=None, max_length=500)
    key: str | None = Field(default=None, max_length=128)
    shares: list[str] | None = None
    grants: dict | None = None
    enabled: bool | None = None


def clean_peer_shares(shares: list[str] | None) -> list[str] | None:
    if shares is None:
        return None
    return sorted({s for s in shares if isinstance(s, str) and SERIAL_RE.match(s)})[:64]


def clean_peer_grant_body(grants: dict | None) -> dict | None:
    if grants is None:
        return None
    clean = {}
    for grant in ("tracks", "listen", "calls"):
        if grants.get(grant) is not None:
            clean[grant] = bool(grants[grant])
    return clean


def peer_link_view(link: PeerLink) -> dict:
    """One shape for both ends: a receiver cares about status and grants, a sharer about
    url, shares and enabled. The raw key is never returned."""
    return {"id": link.id, "name": link.name, "status": "active" if link.enabled else "inactive",
            "url": link.url or "", "shares": link.shares or [], "enabled": link.enabled,
            "grants": link.grants or {}, "last_error": link.last_error, "last_seen": link.last_seen,
            "created_at": link.created_at}

@router.get("/peer-links")
def list_peer_links(db=Depends(get_db)):
    return [peer_link_view(link) for link in db.scalars(select(PeerLink).order_by(PeerLink.id))]


@router.post("/peer-links", status_code=201)
def create_peer_link(body: PeerLinkBody, request: Request, admin: User = Depends(admin_user), db=Depends(get_db)):
    """Create a peer link. With the other master's address and key it's the sharer's end,
    and this server dials out; without them it's the receiver's end, and a key is issued."""
    ctx = ctx_of(request)
    if body.url:  # the sharer's end: a link this server dials out with
        if not body.key:
            raise HTTPException(422, "The other master's key is needed with its address")
        link = PeerLink(name=body.name, url=body.url.strip(), key=body.key.strip(),
                        shares=clean_peer_shares(body.shares) or [],
                        grants=clean_peer_grant_body(body.grants) or {}, enabled=True)
        db.add(link)
        db.commit()
        ctx.restart_peer_links_soon()
        ctx.audit("peer_link.created", user=admin, ip=ip_of(request), target=link.name)
        return peer_link_view(link)
    key = pysecrets.token_urlsafe(32)
    node = Node(name=body.name, is_peer=True, status="active", key_hash=security.hash_token(key))
    db.add(node)
    db.flush()
    link = PeerLink(name=body.name, node_id=node.id, key_hash=security.hash_token(key))
    db.add(link)
    db.commit()
    ctx.audit("peer_link.created", user=admin, ip=ip_of(request), target=link.name)
    return {**peer_link_view(link), "key": key}


@router.delete("/peer-links/{link_id}")
def revoke_peer_link(link_id: int, request: Request, admin: User = Depends(admin_user), db=Depends(get_db)):
    """Revoke: the link goes inactive, its live socket is closed and the key is dead."""
    ctx = ctx_of(request)
    link = db.get(PeerLink, link_id)
    if link is None:
        raise HTTPException(404, "Peer link not found")
    link.enabled = False
    node = db.get(Node, link.node_id) if link.node_id else None
    if node is not None:
        node.status, node.key_hash = "revoked", None
        socket_link = ctx.node_links.get(node.id)
        if socket_link is not None and ctx.loop:
            ctx.loop.call_soon_threadsafe(socket_link.disconnect)
    db.commit()
    if link.node_id is None:  # the sharer's end: deleting it stops the dialer outright
        db.delete(link)
        db.commit()
        ctx.restart_peer_links_soon()
    ctx.audit("peer_link.revoked", user=admin, ip=ip_of(request), target=link.name)
    return {"detail": "Revoked"}


@router.put("/peer-links/{link_id}")
def update_peer_link(link_id: int, body: PeerLinkBody, request: Request,
                     admin: User = Depends(admin_user), db=Depends(get_db)):
    """Edit a link: what it shares and grants on this end, or its name. A link takes
    effect the moment it's saved, without a restart."""
    ctx = ctx_of(request)
    link = db.get(PeerLink, link_id)
    if link is None:
        raise HTTPException(404, "Peer link not found")
    link.name = body.name.strip() or link.name
    if body.url is not None:
        link.url = body.url.strip() or None
    if body.shares is not None:
        link.shares = clean_peer_shares(body.shares)
    if body.grants is not None:
        link.grants = clean_peer_grant_body(body.grants)
    if body.enabled is not None:
        link.enabled = body.enabled
    db.commit()
    if link.node_id is not None and body.enabled is False:
        # An inbound link is a live socket, not a dialer this server can stop restarting.
        active = ctx.node_links.get(link.node_id)
        if active is not None:
            active.disconnect()
    ctx.restart_peer_links_soon()
    ctx.audit("peer_link.updated", user=admin, ip=ip_of(request), target=link.name)
    return peer_link_view(link)


# --- Broadcastify keep-alive -------------------------------------------------
def _keepalive_target(db, target_id: int) -> Target:
    target = db.get(Target, target_id)
    if target is None:
        raise HTTPException(404, "Target not found")
    if target.kind != "audio":
        raise HTTPException(422, "Keep-alive needs an audio target")
    if not target.broadcastify_enabled or target.broadcastify_system_ref is None or target.broadcastify_slot is None:
        raise HTTPException(422, "Choose a target that uploads to Broadcastify")
    system = db.get(UploadSystem, target.broadcastify_system_ref)
    if system is None or system.kind != "broadcastify":
        raise HTTPException(422, "The target's Broadcastify system no longer exists")
    return target


def _keepalive_interval(value: int) -> int:
    if not keepalive.MIN_INTERVAL_SECONDS <= value <= keepalive.MAX_INTERVAL_SECONDS:
        raise HTTPException(
            422, f"The interval must be between {keepalive.MIN_INTERVAL_SECONDS // 60} minutes and "
                 f"{keepalive.MAX_INTERVAL_SECONDS // 86400} days")
    return value


def _keepalive_view(db, schedule: KeepAliveSchedule) -> dict:
    target = db.get(Target, schedule.target_id)
    last = keepalive.last_upload(db, schedule)
    return {
        "id": schedule.id, "target_id": schedule.target_id,
        "target_name": target.name if target else "",
        "target_frequency_hz": target.frequency_hz if target else None,
        "target_slot": target.broadcastify_slot if target else None,
        "target_eligible": bool(
            target and target.kind == "audio" and target.broadcastify_enabled
            and target.broadcastify_system_ref is not None and target.broadcastify_slot is not None),
        "enabled": bool(schedule.enabled), "interval_seconds": schedule.interval_seconds,
        "audio_name": schedule.audio_name, "audio_size": schedule.audio_size,
        "audio_duration": schedule.audio_duration,
        "last_sent_at": schedule.last_sent_at, "last_error": schedule.last_error,
        "next_attempt_at": schedule.next_attempt_at, "last_upload": last,
        "next_due_at": keepalive.next_due_at(db, schedule) if schedule.enabled else None,
    }


def _keepalive_payload(db) -> dict:
    targets = db.scalars(select(Target).where(
        Target.kind == "audio", Target.broadcastify_enabled.is_(True),
        Target.broadcastify_system_ref.is_not(None), Target.broadcastify_slot.is_not(None),
    ).order_by(Target.name)).all()
    schedules = db.scalars(select(KeepAliveSchedule).order_by(KeepAliveSchedule.id)).all()
    rows = db.execute(
        select(KeepAliveFire, KeepAliveSchedule.target_id, Target.name)
        .join(KeepAliveSchedule, KeepAliveSchedule.id == KeepAliveFire.schedule_id)
        .join(Target, Target.id == KeepAliveSchedule.target_id)
        .order_by(KeepAliveFire.at.desc(), KeepAliveFire.id.desc()).limit(keepalive.LOG_LIMIT)
    ).all()
    return {
        "schedules": [_keepalive_view(db, schedule) for schedule in schedules],
        "targets": [
            {"id": target.id, "name": target.name, "frequency_hz": target.frequency_hz,
             "broadcastify_slot": target.broadcastify_slot}
            for target in targets
        ],
        "log": [
            {"id": fire.id, "schedule_id": fire.schedule_id, "target_id": target_id, "target_name": name,
             "at": fire.at, "trigger": fire.trigger, "status": fire.status, "detail": fire.detail}
            for fire, target_id, name in rows
        ],
    }


async def _save_keepalive_audio(ctx, upload: UploadFile) -> tuple[str, str, float, int]:
    directory = keepalive.audio_dir(ctx.cfg)
    directory.mkdir(parents=True, exist_ok=True)
    incoming = directory / f".incoming-{uuid.uuid4().hex}"
    size = 0
    try:
        with incoming.open("wb") as handle:
            while chunk := await upload.read(1 << 20):
                size += len(chunk)
                if size > keepalive.MAX_AUDIO_BYTES:
                    raise HTTPException(413, f"Keep-alive audio must be at most {keepalive.MAX_AUDIO_BYTES // 1000} KB")
                await asyncio.to_thread(handle.write, chunk)
        if size == 0:
            raise HTTPException(422, "The MP3 file is empty")
        try:
            duration = await asyncio.to_thread(keepalive.probe_mp3, ctx.cfg, incoming)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
        final = directory / f"{uuid.uuid4().hex}.mp3"
        await asyncio.to_thread(incoming.replace, final)
        original = Path((upload.filename or "audio.mp3").replace("\\", "/")).name[:255] or "audio.mp3"
        return final.name, original, duration, size
    except BaseException:
        with contextlib.suppress(OSError):
            incoming.unlink()
        raise


@router.get("/keepalives")
def list_keepalives(request: Request):
    ctx = ctx_of(request)
    with ctx.db() as session:
        return _keepalive_payload(session)


@router.post("/keepalives", status_code=201)
async def create_keepalive(
    request: Request, target_id: int = Form(...), interval_seconds: int = Form(...),
    enabled: bool = Form(True), audio: UploadFile | None = File(default=None),
    admin: User = Depends(admin_user),
):
    ctx = ctx_of(request)
    _keepalive_interval(interval_seconds)
    if audio is None or not audio.filename:
        raise HTTPException(422, "Choose an MP3 file")
    with ctx.db() as session:
        target = _keepalive_target(session, target_id)
        if session.scalar(select(KeepAliveSchedule.id).where(KeepAliveSchedule.target_id == target_id)) is not None:
            raise HTTPException(409, "This target already has a keep-alive schedule")
        target_name = target.name
    rel_path, audio_name, duration, size = await _save_keepalive_audio(ctx, audio)
    try:
        with ctx.db() as session:
            _keepalive_target(session, target_id)
            if session.scalar(select(KeepAliveSchedule.id).where(KeepAliveSchedule.target_id == target_id)) is not None:
                raise HTTPException(409, "This target already has a keep-alive schedule")
            now = time.time()
            schedule = KeepAliveSchedule(
                target_id=target_id, enabled=enabled, interval_seconds=interval_seconds,
                audio_rel_path=rel_path, audio_name=audio_name, audio_duration=duration, audio_size=size,
                created_at=now, updated_at=now, last_sent_at=None, next_attempt_at=0.0, last_error="",
            )
            session.add(schedule)
            session.commit()
            schedule_id = schedule.id
            target_name = session.get(Target, target_id).name
    except BaseException:
        keepalive.remove_audio(ctx.cfg, rel_path)
        raise
    ctx.audit("keepalive.created", user=admin, ip=ip_of(request), target=target_name,
              details={"interval_seconds": interval_seconds, "enabled": enabled})
    with ctx.db() as session:
        return _keepalive_view(session, session.get(KeepAliveSchedule, schedule_id))


@router.put("/keepalives/{schedule_id}")
async def update_keepalive(
    schedule_id: int, request: Request, target_id: int = Form(...), interval_seconds: int = Form(...),
    enabled: bool = Form(True), audio: UploadFile | None = File(default=None),
    admin: User = Depends(admin_user),
):
    ctx = ctx_of(request)
    _keepalive_interval(interval_seconds)
    with ctx.db() as session:
        schedule = session.get(KeepAliveSchedule, schedule_id)
        if schedule is None:
            raise HTTPException(404, "Keep-alive schedule not found")
        target = _keepalive_target(session, target_id)
        if session.scalar(select(KeepAliveSchedule.id).where(
            KeepAliveSchedule.target_id == target_id, KeepAliveSchedule.id != schedule_id)) is not None:
            raise HTTPException(409, "This target already has a keep-alive schedule")
        old_rel, old_target, old_interval, old_enabled = (
            schedule.audio_rel_path, schedule.target_id, schedule.interval_seconds, bool(schedule.enabled))
        target_name = target.name
    new_audio = await _save_keepalive_audio(ctx, audio) if audio is not None and audio.filename else None
    try:
        with ctx.db() as session:
            schedule = session.get(KeepAliveSchedule, schedule_id)
            if schedule is None:
                raise HTTPException(404, "Keep-alive schedule not found")
            _keepalive_target(session, target_id)
            if session.scalar(select(KeepAliveSchedule.id).where(
                KeepAliveSchedule.target_id == target_id, KeepAliveSchedule.id != schedule_id)) is not None:
                raise HTTPException(409, "This target already has a keep-alive schedule")
            schedule.target_id = target_id
            schedule.interval_seconds = interval_seconds
            schedule.enabled = enabled
            schedule.updated_at = time.time()
            if target_id != old_target:
                schedule.last_sent_at, schedule.last_error = None, ""
                session.execute(delete(KeepAliveFire).where(KeepAliveFire.schedule_id == schedule_id))
            if target_id != old_target or interval_seconds != old_interval or (enabled and not old_enabled):
                schedule.next_attempt_at = 0.0
            if new_audio:
                schedule.audio_rel_path, schedule.audio_name, schedule.audio_duration, schedule.audio_size = new_audio
            session.commit()
            target_name = session.get(Target, target_id).name
        if new_audio and old_rel:
            keepalive.remove_audio(ctx.cfg, old_rel)
    except BaseException:
        if new_audio:
            keepalive.remove_audio(ctx.cfg, new_audio[0])
        raise
    ctx.audit("keepalive.updated", user=admin, ip=ip_of(request), target=target_name,
              details={"interval_seconds": interval_seconds, "enabled": enabled, "audio_changed": bool(new_audio)})
    with ctx.db() as session:
        return _keepalive_view(session, session.get(KeepAliveSchedule, schedule_id))


@router.delete("/keepalives/{schedule_id}")
def delete_keepalive(schedule_id: int, request: Request, admin: User = Depends(admin_user)):
    ctx = ctx_of(request)
    with ctx.db() as session:
        schedule = session.get(KeepAliveSchedule, schedule_id)
        if schedule is None:
            raise HTTPException(404, "Keep-alive schedule not found")
        target = session.get(Target, schedule.target_id)
        target_name, rel_path = (target.name if target else ""), schedule.audio_rel_path
        session.delete(schedule)
        session.commit()
    keepalive.remove_audio(ctx.cfg, rel_path)
    ctx.audit("keepalive.deleted", user=admin, ip=ip_of(request), target=target_name)
    return {"detail": "Deleted"}


@router.post("/keepalives/{schedule_id}/send")
async def send_keepalive_now(schedule_id: int, request: Request, admin: User = Depends(admin_user)):
    ctx = ctx_of(request)
    with ctx.db() as session:
        schedule = session.get(KeepAliveSchedule, schedule_id)
        if schedule is None:
            raise HTTPException(404, "Keep-alive schedule not found")
        target = session.get(Target, schedule.target_id)
        target_name = target.name if target else ""
    ok, detail = await ctx.send_keepalive(schedule_id, "manual")
    ctx.audit("keepalive.triggered", user=admin, ip=ip_of(request), target=target_name,
              details={"ok": ok, "detail": detail[:200]})
    if not ok:
        raise HTTPException(502, detail[:400] or "Couldn't send the keep-alive call")
    return {"detail": detail}


# --- backup ----------------------------------------------------------------
class BackupBody(BaseModel):
    password: str = Field(max_length=security.MAX_PASSWORD_LENGTH)


@router.post("/backup")
def backup(body: BackupBody, request: Request, background: BackgroundTasks, admin: User = Depends(admin_user),
           db=Depends(get_db)):
    """The database and the key that decrypts its secrets, as one file. Recordings aren't included.

    It holds every account, setting and API key, so it needs the admin's password again.
    """
    ctx = ctx_of(request)
    confirm_password(ctx, admin, body.password, "Password is incorrect")
    folder = Path(tempfile.mkdtemp(prefix="backup-", dir=ctx.cfg.data_dir))
    background.add_task(shutil.rmtree, folder, True)
    copy = folder / "sentrysdr.db"
    source = sqlite3.connect(ctx.cfg.data_dir / "sentrysdr.db")
    try:
        target = sqlite3.connect(copy)
        with target:
            source.backup(target)  # consistent while the service keeps writing
        target.close()
    finally:
        source.close()
    stamp = time.strftime("%Y%m%d-%H%M%S")
    archive = folder / f"sentrysdr-backup-{stamp}.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        tar.add(copy, arcname="sentrysdr.db")
        key = ctx.cfg.data_dir / "secret.key"
        if key.is_file():
            tar.add(key, arcname="secret.key")
    os.chmod(archive, 0o600)
    ctx.audit("admin.backup_downloaded", user=admin, ip=ip_of(request))
    db.close()  # don't hold a pool connection while the archive downloads
    return FileResponse(archive, media_type="application/gzip", filename=archive.name,
                        headers={"Cache-Control": "no-store"})
