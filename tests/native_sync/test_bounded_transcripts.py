import base64
import hashlib
import json
import sqlite3
from pathlib import Path

import pytest

from agent_brain.native_sync.source import read_document, enqueue_document
from agent_brain.native_sync.storage import database, CLIENT_SCHEMA


def test_media_before_limit_and_redaction(tmp_path):
    p = tmp_path / "rollout.jsonl"
    with p.open("wb") as f:
        f.write(b'{"url":"data:image/png;base64,')
        for _ in range(65):
            f.write(b"A" * 1048576)
        f.write(b'","note":"after","token":"secret-value-12345"}\n')
    text, _, h = read_document(p, "transcript")
    assert len(text) < 500 and "after" in text
    assert "secret-value-12345" not in text and "data:image" not in text
    assert json.loads(text)["url"].startswith("[image:")
    assert hashlib.sha256(text.encode()).hexdigest() == h
    with pytest.raises(ValueError, match="64MiB"):
        read_document(p, "skill")


def test_base64_split_boundaries_and_unrelated_text(tmp_path):
    p = tmp_path / "a.jsonl"
    value = "iVBORw0KGgo" + "AAA/" * 700
    original = "x" * 16384 + "测试"
    for n in (0, 1, 7, 20, 64, 300):
        doc = {
            "pad": "x" * (131072 - n),
            "image_url": "data:image/png;base64," + value,
            "data": value,
            "text": original,
            "after": "finish",
        }
        p.write_text(json.dumps(doc, ensure_ascii=False).replace("/", "\\/"))
        result = json.loads(read_document(p, "transcript")[0])
        assert result["image_url"] == result["data"]
        assert (
            len(result["data"]) < 90 and result["after"] == "finish" and result["text"] == original
        )


def test_change_only_uploads_one_body_and_verifies_document(tmp_path):
    from agent_brain.native_sync.hub import Hub
    from agent_brain.native_sync.materialize import assembled
    from test_client import client

    hub = Hub(tmp_path / "hub.sqlite")
    c = client(tmp_path, hub, "writer")
    root = tmp_path / "sessions"
    root.mkdir()
    c.register(root, "codex-cli", "", "transcript")
    p = root / "a.jsonl"
    initial = "天" * 128001
    p.write_text(initial)
    c.sync()
    sends = []
    refs = []
    original = c.transport.put

    def put(item):
        sends.append(item["part_index"])
        return original(item)

    def reuse(item):
        assert "body" not in item and "index_text" not in item
        refs.append(item)
        return hub.reuse_transcript(c.identity["token"], item)

    c.transport.put = put
    c.transport.reuse = reuse
    c.transport.capabilities = lambda: ["transcript-reuse-v1", "recall-parity-v1"]
    p.write_text(initial + "b")
    result = c.sync()
    assert not result["errors"]
    assert sends == [2] and len(refs) == 2
    assert assembled(c.cached())[0]["body"] == initial + "b"
    assert reuse(refs[0])["revision"] == 2
    with pytest.raises(ValueError):
        reuse(dict(refs[0], _reuse="0" * 64))
    other = client(tmp_path, hub, "other")
    with pytest.raises((ValueError, PermissionError)):
        hub.reuse_transcript(other.identity["token"], refs[0])
    # A legacy Hub needs the full content of each part to assemble the new version.
    c.transport.capabilities = lambda: []
    p.write_text(initial + "bc")
    c.sync()
    assert assembled(c.cached())[0]["body"] == initial + "bc"
    assert c.pending_count() == 0


def test_superseded_unconfirmed_parts_and_lost_ack(tmp_path):
    from agent_brain.native_sync.hub import Hub
    from agent_brain.native_sync.materialize import assembled
    from test_client import client

    hub = Hub(tmp_path / "hub.sqlite")
    c = client(tmp_path, hub, "writer")
    root = tmp_path / "sessions"
    root.mkdir()
    c.register(root, "codex-cli", "", "transcript")
    p = root / "a.jsonl"
    p.write_text("x" * 192001)
    assert c.scan() == []
    with database(c.path) as db:
        parts = [json.loads(r[0]) for r in db.execute("SELECT payload FROM outbox ORDER BY rowid")]
    assert len(parts) == 4
    c.transport.put(parts[-1])  # committed, but no local ACK
    p.write_text("short")
    assert c.scan() == [] and c.pending_count() == 1
    c.sync()
    assert c.pending_count() == 1
    c.sync()
    assert c.pending_count() == 0
    assert [x["body"] for x in assembled(c.cached())] == ["short"]
    p.write_text("shorter")
    c.sync()
    assert c.pending_count() == 0


def test_unchanged_transcript_not_read_twice(tmp_path, monkeypatch):
    from agent_brain.native_sync import client as client_module
    from agent_brain.native_sync.hub import Hub
    from test_client import client

    c = client(tmp_path, Hub(tmp_path / "hub.sqlite"), "writer")
    root = tmp_path / "sessions"
    root.mkdir()
    c.register(root, "codex-cli", "", "transcript")
    p = root / "a.jsonl"
    p.write_text("123")
    c.scan()
    read = client_module.read_document
    seen = []

    def counted(path, kind):
        seen.append(kind)
        return read(path, kind)

    monkeypatch.setattr(client_module, "read_document", counted)
    c.scan()
    assert seen == []
    p.write_text("321")
    c.scan()
    assert seen == ["transcript"]


def test_verified_jsonl_reuses_only_matching_prefix(tmp_path, monkeypatch):
    from agent_brain.native_sync import transcript
    from agent_brain.native_sync.hub import Hub
    from test_client import client

    c = client(tmp_path, Hub(tmp_path / "hub.sqlite"), "writer")
    root = tmp_path / "session"
    root.mkdir()
    c.register(root, "codex-cli", "", "transcript")
    p = root / "log.jsonl"
    before = '{"message":"original","data":"data:image/png;base64,' + "x" * 1_500_000 + '"}\n'
    p.write_text(before)
    c.scan()
    seen = []
    old = transcript.JsonlPrefix.read

    def observe(self, stream):
        result = old(self, stream)
        seen.append(self.reused)
        return result

    monkeypatch.setattr(transcript.JsonlPrefix, "read", observe)
    for i, body in enumerate(
        [
            before + '{"item":1}\n',
            before + '{"item":1}\n{"item":2}\n',
            before.replace("original", "overrode") + '{"x":"longer than previously"}\n',
        ]
    ):
        p.write_text(body)
        c.scan()
        with database(c.path) as db:
            value = json.loads(db.execute("select payload from source_parts").fetchone()[0])
            assert value["body"] == read_document(p, "transcript")[0]
    assert seen == [False, True, False]


def test_hot_transcript_coalesces_but_manual_sync_flushes(tmp_path):
    from agent_brain.native_sync.hub import Hub
    from test_client import client

    c = client(tmp_path, Hub(tmp_path / "hub.sqlite"), "writer")
    root = tmp_path / "session"
    root.mkdir()
    c.register(root, "codex-cli", "", "transcript")
    p = root / "active.jsonl"
    p.write_text('{"x":"data:image/png;base64,' + "x" * 1200000 + '"}\n')
    c.sync()
    with p.open("a") as f:
        f.write('{"item":1}\n')
    c.sync(max_uploads=32, pass_budget_seconds=45)
    assert c.settling == 1
    assert c.sync()["pushed"] == 1
    assert c.settling == 0


def test_reference_http_route(tmp_path):
    from fastapi.testclient import TestClient
    from agent_brain.native_sync.api import create_app
    from agent_brain.native_sync.hub import Hub
    from agent_brain.native_sync.transcript import reference
    from agent_brain.native_sync.common import digest

    hub = Hub(tmp_path / "hub.sqlite")
    user = hub.provision("owner", "device")
    api = TestClient(create_app(hub))
    auth = {"Authorization": "Bearer " + user["token"]}
    assert "transcript-reuse-v1" in api.get("/native/v1/health").json()["capabilities"]
    obj = dict(
        asset_id="one",
        base_revision=0,
        product="claude-code",
        kind="transcript",
        path="doc.jsonl",
        source_store="s",
        body="first",
        index_text="first",
        document_id="doc",
        document_hash=digest("first"),
    )
    assert api.post("/native/v1/assets", json=obj, headers=auth).status_code == 200
    ref = reference(dict(obj, base_revision=1, document_hash=digest("firstsecond"), part_count=2))

    def call(data):
        return api.post("/native/v1/assets/reuse-transcript", json=data, headers=auth)

    assert call(ref).json() == {"revision": 2}
    assert call(ref).json() == {"revision": 2}
    assert call(dict(ref, kind="memory")).status_code == 422
    assert call(dict(ref, body="changed")).status_code == 422
    assert call(dict(ref, document_id="other")).status_code >= 400


def test_power_limit_when_unplugged_or_power_starved(monkeypatch):
    import plistlib, subprocess, sys
    from agent_brain.native_sync.worker import power_limited

    monkeypatch.setattr(sys, "platform", "darwin")
    for ac, watts, expected in [
        (False, 0, True),
        (True, 15, True),
        (True, 96, False),
        (True, 0, False),
    ]:
        sample = plistlib.dumps([dict(ExternalConnected=ac, AdapterDetails={"Watts": watts})])
        monkeypatch.setattr(subprocess, "check_output", lambda *a, **kw: sample)
        assert power_limited() is expected


def test_offline_legacy_queue_requires_fresh_projection(tmp_path):
    from agent_brain.native_sync.hub import Hub
    from test_client import client

    c = client(tmp_path, Hub(tmp_path / "hub.sqlite"), "writer")
    root = tmp_path / "logs"
    root.mkdir()
    c.register(root, "codex-cli", "", "transcript")
    p = root / "s.jsonl"
    p.write_text('{"msg":"old"}\n')
    c.scan()
    with database(c.path) as db:
        db.execute("DELETE FROM transcript_scans")
    offline = tmp_path / "unmounted"
    root.rename(offline)
    assert c.sync()["pushed"] == 0
    assert c.pending_count() == 1
    offline.rename(root)
    assert c.sync()["pushed"] == 1


def test_queue_limit_and_priority(tmp_path):
    from agent_brain.native_sync.delivery import queue_keys, page_rows

    path = tmp_path / "local.sqlite"
    with database(path) as db:
        db.executescript(CLIENT_SCHEMA)
        for i in range(120):
            item = {
                "asset_id": str(i),
                "kind": "memory" if i >= 115 else "transcript",
                "source_store": "blocked" if i == 117 else "ok",
            }
            db.execute("insert into outbox values (?,?,?)", (str(i), json.dumps(item), "v"))
        db.execute("INSERT INTO outbox_rejections VALUES('115','v',1)")
        keys = queue_keys(db, ["transcript", "memory"], {"blocked"}, 2)
        assert len(keys) == 3
        partial = queue_keys(db, ["memory"], {"blocked"})
    assert [r["asset"] for r in page_rows(path, keys[:2], 2)] == ["116", "118"]
    assert [r["asset"] for r in page_rows(path, partial, None)] == ["116", "118", "119", "115"]


def test_incremental_reference_fallback_and_fail_closed(tmp_path):
    from agent_brain.native_sync.delivery import upload
    from agent_brain.native_sync.transport import HubHTTPError
    from agent_brain.native_sync.transcript import reference

    path = tmp_path / "db.sqlite"
    body = {"asset_id": "asset", "body": "keep", "index_text": "keep", "base_revision": 1}
    with database(path) as db:
        db.executescript(CLIENT_SCHEMA)
        db.execute(
            "insert into source_parts values(?,?,?,?)", ("base", "asset", json.dumps(body), 1)
        )
    from unittest.mock import Mock

    sender = Mock()
    sender.reuse.side_effect = HubHTTPError(404)
    upload(sender, path, reference(body), True)
    sender.put.assert_called_once_with(body)
    sender.reset_mock()
    sender.reuse.side_effect = PermissionError()
    with pytest.raises(PermissionError):
        upload(sender, path, reference(body), True)
    sender.put.assert_not_called()
    with pytest.raises(ValueError):
        upload(sender, path, dict(reference(body), _reuse="0" * 64), False)


def test_idle_scan_reuses_lookups_and_skips_resolved_tombstones(tmp_path, monkeypatch):
    from agent_brain.native_sync.hub import Hub
    from test_client import client

    c = client(tmp_path, Hub(tmp_path / "hub.sqlite"), "writer")
    root = tmp_path / "sessions"
    root.mkdir()
    c.register(root, "codex-cli", "", "transcript")
    for n in range(40):
        (root / f"{n}.jsonl").write_text(f"line {n}")
    gone = root / "gone.jsonl"
    gone.write_text("x" * 650000)
    assert not c.scan()
    gone.unlink()
    assert not c.scan()
    original = sqlite3.connect
    connections, statements = [], []

    def observe(*args, **kwargs):
        db = original(*args, **kwargs)
        connections.append(1)
        db.set_trace_callback(lambda sql: statements.append(sql.split()[0].lower()))
        return db

    monkeypatch.setattr(sqlite3, "connect", observe)
    assert not c.scan()
    assert len(connections) < 24
    assert "update" not in statements and "insert" not in statements


@pytest.mark.parametrize(
    "magic",
    [
        b"\x89PNG\r\n\x1a\n\0\0\0\rIHDR",
        b"\xff\xd8\xff\xe0",
        b"GIF87a",
        b"GIF89a",
        b"RIFF\xff\xff\x01\0WEBPVP8 ",
        b"BM\xc6\0\0\0\0\0\0\0",
    ],
)
def test_source_data_without_a_url(magic):
    from io import BytesIO
    from agent_brain.native_sync.transcript import compact

    raw = base64.b64encode(magic + (b"\xff" * 1536))
    expected = "[image:sha256:" + hashlib.sha256(raw).hexdigest() + "]"
    for value in (raw, raw.replace(b"/", b"\\/")):
        record = b'{"source":{"data":"' + value + b'"},"text":"after"}'
        assert json.loads(compact(BytesIO(record))) == {
            "source": {"data": expected},
            "text": "after",
        }


def test_truncated_tool_image_preserves_marker_and_following_text(tmp_path):
    p = tmp_path / "trace.jsonl"
    head = "iVBORw0KGgo" + "x" * 600
    tail = "b5/9" * 8100 + "=="
    cut = "…132543 chars truncated…"
    literal = "prefix" + cut + tail
    text = json.dumps({"data": head + cut + tail, "mimeType": "image/png"}, ensure_ascii=False)
    p.write_text(json.dumps({"output": text, "literal": literal}, ensure_ascii=False))
    body = json.loads(read_document(p, "transcript")[0])
    result = json.loads(body["output"])
    assert result["mimeType"] == "image/png" and body["literal"] == literal
    assert result["data"] == cut.join(
        "[image:sha256:" + hashlib.sha256(piece.encode()).hexdigest() + "]"
        for piece in (head, tail)
    )


def test_lagging_cursor_does_not_repeat_an_acknowledged_withdrawal(tmp_path):
    from agent_brain.native_sync.hub import Hub
    from test_client import client

    c = client(tmp_path, Hub(tmp_path / "hub.sqlite"), "writer")
    c.config["projection"] = False
    c.configure_storage()
    root = tmp_path / "session"
    root.mkdir()
    c.register(root, "codex-cli", "", "transcript")
    p = root / "record.jsonl"
    p.write_text("first")
    assert c.sync()["pushed"] == 1
    p.unlink()
    assert c.sync()["pushed"] == 1
    with database(c.path) as db:
        db.execute("UPDATE meta SET value='0' WHERE key='cursor'")
    assert c.sync()["pending"] == 0


def test_text_cap_stops_reading_before_eof_and_does_not_truncate(tmp_path, monkeypatch):
    from io import BytesIO
    from agent_brain.native_sync import transcript

    monkeypatch.setattr(transcript, "MAX_TEXT_BYTES", 256 * 1024, raising=False)
    assert len(transcript.compact(BytesIO(b"x" * 262144))) == 262144
    stream = BytesIO(b"x" * 1048576)
    with pytest.raises(ValueError, match="64MiB"):
        transcript.compact(stream)
    assert stream.tell() <= 3 * 131072
    f = tmp_path / "text.jsonl"
    f.write_text("汉" * 90000)
    with pytest.raises(ValueError, match="64MiB"):
        read_document(f, "transcript")


def test_append_limit_includes_cached_text_and_recovers_after_edit(tmp_path, monkeypatch):
    from agent_brain.native_sync import transcript
    from agent_brain.native_sync.hub import Hub
    from test_client import client

    c = client(tmp_path, Hub(tmp_path / "hub.sqlite"), "writer")
    root = tmp_path / "sessions"
    root.mkdir()
    c.register(root, "codex-cli", "", "transcript")
    p = root / "active.jsonl"
    p.write_text('{"data":"data:image/png;base64,' + "A" * 1200000 + '"}\n')
    assert not c.sync()["errors"]
    with p.open("a") as f:
        f.write('{"text":"' + "x" * 100 + '"}\n')
    assert not c.sync()["errors"]
    with database(c.path) as db:
        assert db.execute("select 1 from transcript_prefix").fetchone()
    monkeypatch.setattr(transcript, "MAX_TEXT_BYTES", 300, raising=False)
    with p.open("a") as f:
        f.write('{"text":"' + "y" * 110 + '"}\n')
    calls = []
    real = transcript.compact

    def observe(*args, **kwargs):
        calls.append(1)
        return real(*args, **kwargs)

    monkeypatch.setattr(transcript, "compact", observe)
    for _ in range(2):
        result = c.sync()
        assert result["pushed"] == result["pending"] == 0
        assert any("64MiB" in err for err in result["errors"])
    assert len(calls) == 1
    p.write_text('{"text":"small again"}\n')
    result = c.sync()
    assert not result["errors"] and result["pushed"] == 1
