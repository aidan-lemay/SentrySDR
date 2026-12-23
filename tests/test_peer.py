"""Master-to-master peer links, phase 1 (feed-only): the receiver's (A's) socket side
end to end, the sharer's (B's) connector against a real master, and revocation."""
from __future__ import annotations

import asyncio
import json
import time
import uuid

import httpx
import pytest
import websockets
from sqlalchemy import select

from sentrysdr.context import Context
from sentrysdr.models import Node, PeerLink, Recording
from sentrysdr.peer import PeerConnector
from sentrysdr.slave import encode_live_frame
from sentrysdr.web.routes_nodes import decode_live_frame

from .conftest import ADMIN_EMAIL, add_user, client_for, make_config
from .test_engine_nodes import free_port, start_master, wait_for

LISTENER_EMAIL = "listen@example.com"

GRANTS = {"tracks": True, "listen": True, "calls": True}
MANIFEST = [{"serial": "PEER1", "name": "Friend scanner", "kind": "audio", "modulation": "nfm",
             "frequency_hz": 44_700_000, "multichannel": False}]


def peer_hello(name="FieldPeer", sources=None, grants=None, version=None, build=None):
    import sentrysdr
    return {"t": "peer_hello", "name": name,
            "version": version or sentrysdr.__version__, "build": build or sentrysdr.BUILD_ID,
            "sources": MANIFEST if sources is None else sources, "grants": GRANTS if grants is None else grants}


async def connect(url, key):
    port = url.rsplit(":", 1)[1]
    return await websockets.connect(
        f"ws://127.0.0.1:{port}/api/nodes/agent/ws",
        additional_headers={"Authorization": f"Bearer {key}"}, max_size=8 * 1024 * 1024)


def call_meta(**overrides):
    return json.dumps({
        "id": str(uuid.uuid4()), "serial": "PEER1", "source_name": "Friend scanner",
        "target_name": "Their channel", "recorder_name": "theirs",
        "frequency_hz": 44_700_000, "modulation": "nfm",
        "started_at": time.time() - 2.0, "ended_at": time.time(), "duration": 2.0, **overrides,
    })


async def upload_call(url, key, meta, audio=b"ID3audio"):
    async with httpx.AsyncClient(timeout=30) as client:
        return await client.post(f"{url}/api/nodes/agent/calls", headers={"Authorization": f"Bearer {key}"},
                                 data={"meta": meta}, files={"audio": ("c.mp3", audio, "audio/mpeg")})


async def stored_call(ctx, call_id, timeout=10.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with ctx.db() as session:
            recording = session.get(Recording, call_id)
        if recording is not None:
            return recording
        await asyncio.sleep(0.1)
    return None


async def admin_peer_link(admin, name="friend") -> dict:
    response = await asyncio.to_thread(admin.post, "/api/admin/peer-links", json={"name": name})
    assert response.status_code == 201, response.text
    return response.json()


# --- admin CRUD --------------------------------------------------------------
def test_peer_link_crud(ctx, app):
    add_user(ctx, ADMIN_EMAIL, role="admin")
    admin = client_for(app, ADMIN_EMAIL)

    made = admin.post("/api/admin/peer-links", json={"name": "friend"}).json()
    assert made["name"] == "friend" and made["status"] == "active" and len(made["key"]) > 30
    with ctx.db() as session:
        node = session.get(Node, session.get(PeerLink, made["id"]).node_id)
        assert node.is_peer and node.status == "active" and node.key_hash

    rows = admin.get("/api/admin/peer-links").json()
    # One shape serves both ends: a receiver ignores the sharer's fields, and vice versa.
    assert rows == [{"id": made["id"], "name": "friend", "status": "active", "url": "",
                     "shares": [], "enabled": True, "grants": {}, "last_error": "", "last_seen": None,
                     "created_at": rows[0]["created_at"]}]

    assert admin.delete(f"/api/admin/peer-links/{made['id']}").status_code == 200
    assert admin.get("/api/admin/peer-links").json()[0]["status"] == "inactive"
    with ctx.db() as session:
        node = session.get(Node, node.id)
        assert node.status == "revoked" and node.key_hash is None


def test_the_sharers_end_of_a_link_is_edited_and_takes_effect(ctx, app):
    """B's own links: create with the other master's address and key, then edit shares,
    grants and enable. A save dials the new state at once, without a restart."""
    add_user(ctx, ADMIN_EMAIL, role="admin")
    admin = client_for(app, ADMIN_EMAIL)
    made = admin.post("/api/admin/peer-links", json={"name": "Central", "url": "http://them:8649",
                                                   "key": "their-key-for-me"}).json()
    assert made["url"] == "http://them:8649" and made["enabled"] is True and "key" not in made
    # No address means a key is issued, not dialed out with; a key is needed with one.
    assert "key" in admin.post("/api/admin/peer-links", json={"name": "friend"}).json()
    assert admin.post("/api/admin/peer-links", json={"name": "bad", "url": "http://x"}).status_code == 422

    edited = admin.put(f"/api/admin/peer-links/{made['id']}", json={
        "name": "Central", "shares": ["SER1", "SER1", "not a serial"],
        "grants": {"tracks": True, "listen": True, "calls": False, "junk": "ignored"},
        "enabled": True}).json()
    assert edited["shares"] == ["SER1"] and edited["grants"] == {"tracks": True, "listen": True, "calls": False}
    with ctx.db() as session:
        row = session.get(PeerLink, made["id"])
        assert row.url == "http://them:8649" and row.key == "their-key-for-me" and row.enabled
    # Switching it off, then deleting it, both take effect without a restart.
    assert admin.put(f"/api/admin/peer-links/{made['id']}", json={"name": "Central", "enabled": False}).json()["enabled"] is False
    assert admin.delete(f"/api/admin/peer-links/{made['id']}").status_code == 200
    assert [r for r in admin.get("/api/admin/peer-links").json() if r["id"] == made["id"]] == []


def test_peer_link_routes_need_an_admin(ctx, app):
    add_user(ctx, LISTENER_EMAIL, role="listener")
    listener = client_for(app, LISTENER_EMAIL)
    assert listener.get("/api/admin/peer-links").status_code == 403
    assert listener.post("/api/admin/peer-links", json={"name": "x"}).status_code == 403


# --- the receiver's (A's) end, over a real socket ----------------------------
async def test_peer_connects_shares_and_revokes(tmp_path, free_port):
    ctx, app, server, master_task = await start_master(tmp_path, free_port, tmp_path / "bin")
    socket = None
    try:
        add_user(ctx, ADMIN_EMAIL, role="admin")
        add_user(ctx, LISTENER_EMAIL, role="listener")
        admin = client_for(app, ADMIN_EMAIL)
        listener = client_for(app, LISTENER_EMAIL)
        url = f"http://127.0.0.1:{free_port}"
        made = await admin_peer_link(admin)

        socket = await connect(url, made["key"])
        await socket.send(json.dumps(peer_hello()))
        assert json.loads(await asyncio.wait_for(socket.recv(), 10)) == {"t": "hello", "accepted": True}

        # The shared source shows up as an ordinary one, online because the link is up.
        peer = None
        for _ in range(100):
            rows = (await asyncio.to_thread(listener.get, "/api/sources")).json()
            peer = next((row for row in rows if row["serial"] == "PEER1"), None)
            if peer and peer["node_online"]:
                break
            await asyncio.sleep(0.1)
        assert peer is not None and peer["node_online"] and peer["node_name"] == "FieldPeer"

        # Tracks given in the manifest's serials land in the map's dict.
        await socket.send(json.dumps({"t": "tracks", "kind": "adsb", "serial": "PEER1",
                                      "data": {"aircraft": [{"hex": "abc123", "lat": 1.0, "lon": 2.0}]}}))
        assert await wait_for(lambda: any(t.get("hex") == "abc123" for t in ctx.current_tracks("adsb")))

        # Without an adoption, the call is stored with B's own name snapshot and nothing
        # of ours runs on it: no target, so no uploads.
        first_meta = call_meta()
        first = await upload_call(url, made["key"], first_meta)
        assert first.status_code == 200, first.text
        recording = await stored_call(ctx, json.loads(first_meta)["id"])
        assert recording is not None and recording.node_name == "FieldPeer"
        assert recording.target_id is None and recording.target_name == "Their channel"

        # Adopt one of our targets onto the peer source, and our identity runs on new calls.
        target = (await asyncio.to_thread(admin.post, "/api/targets", json={
            "name": "Adopted", "frequency_hz": 44_700_000, "modulation": "nfm"})).json()["id"]
        response = await asyncio.to_thread(admin.post, f"/api/sources/{peer['id']}/assign",
                                           json={"target_id": target})
        assert response.status_code == 200, response.text
        second_meta = call_meta()
        second = await upload_call(url, made["key"], second_meta)
        assert second.status_code == 200, second.text
        adopted = await stored_call(ctx, json.loads(second_meta)["id"])
        assert adopted is not None
        assert adopted.target_id == target and adopted.target_name == "Adopted"
        assert adopted.frequency_hz == 44_700_000 and adopted.modulation == "nfm"  # B's, as received
        assert adopted.node_name == "FieldPeer"

        # Live on/off: asking for the stream brings its PCM, and only then.
        with ctx.db() as session:
            node_id = session.scalar(select(Node.id).where(Node.is_peer))
        queue = await ctx.live.subscribe(f"{node_id}:PEER1")
        await socket.send(encode_live_frame("PEER1", 16000, b"\x10\x00" * 320))
        chunk = await asyncio.wait_for(queue.get(), 10)
        assert chunk
        await ctx.live.unsubscribe(f"{node_id}:PEER1", queue)

        # Revoking closes the socket and kills the key.
        await asyncio.to_thread(admin.delete, f"/api/admin/peer-links/{made['id']}")
        closed = None
        try:
            while True:
                await asyncio.wait_for(socket.recv(), 5)
        except (websockets.exceptions.ConnectionClosed, asyncio.TimeoutError) as exc:
            closed = exc
        assert isinstance(closed, websockets.exceptions.ConnectionClosed)
        assert closed.rcvd is None or closed.rcvd.code == 4403
        with pytest.raises(Exception):
            await asyncio.wait_for(connect(url, made["key"]), 10)
    finally:
        if socket is not None:
            await socket.close()
        server.should_exit = True
        await master_task


async def test_nothing_desired_is_pushed_at_a_peer(tmp_path, free_port):
    ctx, app, server, master_task = await start_master(tmp_path, free_port, tmp_path / "bin")
    socket = None
    try:
        add_user(ctx, ADMIN_EMAIL, role="admin")
        admin = client_for(app, ADMIN_EMAIL)
        url = f"http://127.0.0.1:{free_port}"
        made = await admin_peer_link(admin)
        socket = await connect(url, made["key"])
        await socket.send(json.dumps(peer_hello()))
        assert json.loads(await asyncio.wait_for(socket.recv(), 10)) == {"t": "hello", "accepted": True}

        target = (await asyncio.to_thread(admin.post, "/api/targets", json={
            "name": "Adopted", "frequency_hz": 44_700_000, "modulation": "nfm"})).json()["id"]
        rows = (await asyncio.to_thread(admin.get, "/api/sources")).json()
        source = next(row for row in rows if row["serial"] == "PEER1")
        assert (await asyncio.to_thread(admin.post, f"/api/sources/{source['id']}/assign",
                                        json={"target_id": target})).status_code == 200

        await ctx.apply_assignments()  # the same pass the scheduler loop runs
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(socket.recv(), 2)  # quiet: an adoption never becomes a push
    finally:
        if socket is not None:
            await socket.close()
        server.should_exit = True
        await master_task


async def test_grants_off_refuse_feeds(tmp_path, free_port):
    ctx, app, server, master_task = await start_master(tmp_path, free_port, tmp_path / "bin")
    socket = None
    try:
        add_user(ctx, ADMIN_EMAIL, role="admin")
        admin = client_for(app, ADMIN_EMAIL)
        url = f"http://127.0.0.1:{free_port}"
        made = await admin_peer_link(admin)
        socket = await connect(url, made["key"])
        await socket.send(json.dumps(peer_hello(grants={"tracks": False, "listen": False, "calls": False})))
        assert json.loads(await asyncio.wait_for(socket.recv(), 10)) == {"t": "hello", "accepted": True}

        # Tracks are dropped, with one clear error about why.
        await socket.send(json.dumps({"t": "tracks", "kind": "adsb", "serial": "PEER1",
                                      "data": {"aircraft": [{"hex": "abc123"}]}}))
        reply = json.loads(await asyncio.wait_for(socket.recv(), 10))
        assert reply["t"] == "error" and "tracks" in reply["text"]
        await asyncio.sleep(0.3)
        assert not ctx.current_tracks("adsb")

        # Calls are refused outright.
        response = await upload_call(url, made["key"], call_meta())
        assert response.status_code == 403

        # Live PCM is refused with an error, and nothing reaches a stream.
        await socket.send(encode_live_frame("PEER1", 16000, b"\x10\x00" * 320))
        reply = json.loads(await asyncio.wait_for(socket.recv(), 10))
        assert reply["t"] == "error" and "live" in reply["text"]
        with ctx.db() as session:
            node_id = session.scalar(select(Node.id).where(Node.is_peer))
        assert f"{node_id}:PEER1" not in ctx.live.streams
    finally:
        if socket is not None:
            await socket.close()
        server.should_exit = True
        await master_task


async def test_version_mismatch_warns_but_connects(tmp_path, free_port):
    ctx, app, server, master_task = await start_master(tmp_path, free_port, tmp_path / "bin")
    socket = None
    try:
        add_user(ctx, ADMIN_EMAIL, role="admin")
        admin = client_for(app, ADMIN_EMAIL)
        url = f"http://127.0.0.1:{free_port}"
        made = await admin_peer_link(admin)
        socket = await connect(url, made["key"])
        await socket.send(json.dumps(peer_hello(name="OldPeer", version="9.9.9")))
        hello = json.loads(await asyncio.wait_for(socket.recv(), 10))
        assert hello == {"t": "hello", "accepted": True}
        warning = json.loads(await asyncio.wait_for(socket.recv(), 10))
        assert warning["t"] == "warning" and "9.9.9" in warning["text"]
        # The sources still arrive; a warning is never a refusal.
        await socket.send(json.dumps({"t": "tracks", "kind": "adsb", "serial": "PEER1",
                                      "data": {"aircraft": [{"hex": "fedcba"}]}}))
        assert await wait_for(lambda: any(t.get("hex") == "fedcba" for t in ctx.current_tracks("adsb")))
    finally:
        if socket is not None:
            await socket.close()
        server.should_exit = True
        await master_task


# --- the sharer's (B's) connector against a real master ----------------------
def b_side(tmp_path, master_url, key, serials=("SER1",), shares=("SER1",), grants=None):
    cfg = make_config(tmp_path / "b", serials=list(serials))
    ctx = Context(cfg, enumerate_fn=lambda: [])
    with ctx.db() as session:
        row = PeerLink(name="friend", url=master_url, key=key, shares=list(shares),
                       grants=dict(grants or GRANTS), enabled=True)
        session.add(row)
        session.commit()
    return ctx, PeerConnector(ctx, row)


async def test_connector_feeds_a_master(tmp_path, free_port):
    ctx, app, server, master_task = await start_master(tmp_path, free_port, tmp_path / "bin")
    connector_task = None
    try:
        add_user(ctx, ADMIN_EMAIL, role="admin")
        admin = client_for(app, ADMIN_EMAIL)
        url = f"http://127.0.0.1:{free_port}"
        made = await admin_peer_link(admin)
        b_ctx, connector = b_side(tmp_path, url, made["key"])
        connector.on_status("SER1", {"state": "idle", "in_call": False})

        connector_task = asyncio.create_task(connector.run())
        assert await wait_for(lambda: ctx.node_links, 15)
        node_id = next(iter(ctx.node_links))
        with ctx.db() as session:
            node = session.get(Node, node_id)
            assert node.serials == ["SER1"] and node.grants == GRANTS
            assert node.name == b_ctx.cfg.node_name and node.version and node.build
        # The manifest became sources on A.
        from sentrysdr.models import Source
        with ctx.db() as session:
            row = session.scalar(select(Source).where(Source.node_id == node_id))
            assert row is not None and row.serial == "SER1" and row.name == "SER1"

        # Status flows to A on the periodic send.
        assert await wait_for(lambda: ctx.status.get((node_id, "SER1"), {}).get("state") == "idle", 10)

        # Tracks go through while the link is up.
        connector.on_tracks("adsb", "SER1", {"aircraft": [{"hex": "abc123"}]})
        assert await wait_for(lambda: any(t.get("hex") == "abc123" for t in ctx.current_tracks("adsb")), 10)

        # A asking for live brings B's PCM, and only B's frames for a shared serial do.
        queue = await ctx.live.subscribe(f"{node_id}:SER1")
        assert await wait_for(lambda: "SER1" in connector.live_on, 10)
        connector.on_pcm("SER1", b"\x10\x00" * 320, 16000)
        chunk = await asyncio.wait_for(queue.get(), 10)
        assert chunk
        await ctx.live.unsubscribe(f"{node_id}:SER1", queue)

        # A spooled call arrives at A with B's identity, no adoption on A's side.
        meta = json.loads(call_meta(serial="SER1"))
        call_file = tmp_path / "call.mp3"
        call_file.write_bytes(b"ID3audio")
        await connector.spool_call(meta, call_file)
        recording = await stored_call(ctx, meta["id"], 15)
        assert recording is not None and recording.node_name == b_ctx.cfg.node_name
        assert recording.target_id is None and recording.target_name == "Their channel"
        assert recording.frequency_hz == 44_700_000
    finally:
        if connector_task is not None:
            connector_task.cancel()
            await asyncio.gather(connector_task, return_exceptions=True)
        server.should_exit = True
        await master_task


async def test_connector_spools_while_down_and_uploads_on_reconnect(tmp_path, free_port):
    ctx, app, server, master_task = await start_master(tmp_path, free_port, tmp_path / "bin")
    connector_task = None
    try:
        add_user(ctx, ADMIN_EMAIL, role="admin")
        admin = client_for(app, ADMIN_EMAIL)
        url = f"http://127.0.0.1:{free_port}"
        made = await admin_peer_link(admin)
        b_ctx, connector = b_side(tmp_path, url, made["key"])

        # The link never came up, yet the call is kept on disk for later.
        meta = json.loads(call_meta(serial="SER1"))
        call_file = tmp_path / "call.mp3"
        call_file.write_bytes(b"ID3audio")
        await connector.spool_call(meta, call_file)
        assert list(connector.spool.glob("*.json")) and list(connector.spool.glob("*.mp3"))

        connector_task = asyncio.create_task(connector.run())
        recording = await stored_call(ctx, meta["id"], 15)
        assert recording is not None and recording.node_name == b_ctx.cfg.node_name
        assert not list(connector.spool.glob("*.mp3"))  # uploaded and cleared
    finally:
        if connector_task is not None:
            connector_task.cancel()
            await asyncio.gather(connector_task, return_exceptions=True)
        server.should_exit = True
        await master_task


async def test_connector_respects_its_grants(tmp_path, free_port):
    ctx, app, server, master_task = await start_master(tmp_path, free_port, tmp_path / "bin")
    connector_task = None
    try:
        add_user(ctx, ADMIN_EMAIL, role="admin")
        admin = client_for(app, ADMIN_EMAIL)
        url = f"http://127.0.0.1:{free_port}"
        made = await admin_peer_link(admin)
        b_ctx, connector = b_side(tmp_path, url, made["key"], grants={"tracks": False, "listen": False, "calls": False})

        connector_task = asyncio.create_task(connector.run())
        assert await wait_for(lambda: ctx.node_links, 15)
        node_id = next(iter(ctx.node_links))

        connector.on_tracks("adsb", "SER1", {"aircraft": [{"hex": "abc123"}]})
        await asyncio.sleep(0.3)
        assert not ctx.current_tracks("adsb")

        meta = json.loads(call_meta(serial="SER1"))
        call_file = tmp_path / "call.mp3"
        call_file.write_bytes(b"ID3audio")
        await connector.spool_call(meta, call_file)
        await asyncio.sleep(1.0)
        assert await stored_call(ctx, meta["id"]) is None  # never spooled, never sent

        # A never even asks for live when the grant is off (and B would refuse anyway).
        queue = await ctx.live.subscribe(f"{node_id}:SER1")
        assert not await wait_for(lambda: "SER1" in connector.live_on, 1)
        await ctx.live.unsubscribe(f"{node_id}:SER1", queue)
    finally:
        if connector_task is not None:
            connector_task.cancel()
            await asyncio.gather(connector_task, return_exceptions=True)
        server.should_exit = True
        await master_task


async def test_connector_backs_off_while_the_peer_is_down(tmp_path, monkeypatch):
    monkeypatch.setattr("sentrysdr.peer.RECONNECT_MIN", 0.05)
    monkeypatch.setattr("sentrysdr.peer.RECONNECT_MAX", 0.1)
    cfg = make_config(tmp_path / "b", serials=["SER1"])
    ctx = Context(cfg, enumerate_fn=lambda: [])
    with ctx.db() as session:
        row = PeerLink(name="friend", url="http://127.0.0.1:9", key="k", shares=["SER1"],
                       grants=dict(GRANTS), enabled=True)
        session.add(row)
        session.commit()
    connector = PeerConnector(ctx, row)
    task = asyncio.create_task(connector.run())
    try:
        assert await wait_for(lambda: connector.attempts >= 3, 5)
        with ctx.db() as session:
            assert session.get(PeerLink, row.id).last_error
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_connector_maps_a_receivers_channel_by_frequency(tmp_path):
    cfg = make_config(tmp_path / "peer-channel", serials=["SER1"])
    ctx = Context(cfg, enumerate_fn=lambda: [])
    with ctx.db() as session:
        row = PeerLink(name="friend", url="http://127.0.0.1:9", key="k", shares=["SER1"],
                       grants=dict(GRANTS), enabled=True)
        session.add(row)
        session.commit()
    from types import SimpleNamespace
    ctx.supervisor = SimpleNamespace(workers={"SER1": SimpleNamespace(
        spec={"multi": [{"frequency_hz": 154_430_000, "target_id": 7}]})})
    connector = PeerConnector(ctx, row)
    connector.outgoing = asyncio.Queue(4)
    await connector.handle_message({"t": "live", "serial": "SER1#99", "on": True, "frequency_hz": 154_430_000})
    assert connector.live_on == {"SER1#7"} and connector.live_names == {"SER1#7": "SER1#99"}
    connector.on_pcm("SER1#7", b"\x10\x00" * 320, 16_000)
    decoded = decode_live_frame(connector.outgoing.get_nowait())
    assert decoded[0] == "SER1#99"
    await connector.handle_message({"t": "live", "serial": "SER1#99", "on": False})
    assert connector.live_on == set() and connector.live_names == {}


def test_connector_ignores_commands_a_peer_sends(tmp_path):
    cfg = make_config(tmp_path / "peer-ignore", serials=["SER1"])
    ctx = Context(cfg, enumerate_fn=lambda: [])
    with ctx.db() as session:
        row = PeerLink(name="friend", url="http://127.0.0.1:9", key="k", shares=["SER1"],
                       grants=dict(GRANTS), enabled=True)
        session.add(row)
        session.commit()
    connector = PeerConnector(ctx, row)
    asyncio.run(connector.handle_message({"t": "desired", "assignments": {"SER1": {"x": 1}}}))
    asyncio.run(connector.handle_message({"t": "tuner", "serial": "SER1", "command": {"freq": 1}}))
    asyncio.run(connector.handle_message({"t": "measure", "id": "1", "serial": "SER1"}))
    assert connector.live_on == set()  # nothing of it took effect


def test_an_issued_link_is_never_dialed_out_with(ctx):
    """A link this server issued is the other master's dialer, never ours: the loader
    takes only outbound rows, or the receiver would loop on an empty address."""
    with ctx.db() as session:
        issued = PeerLink(name="friend", node_id=None, key_hash="x")
        outbound = PeerLink(name="central", url="http://them:8649", key="k", enabled=True)
        session.add_all([issued, outbound])
        session.commit()
        loaded = ctx._load_peer_connectors()
        assert [c.link_id for c in loaded] == [outbound.id]
