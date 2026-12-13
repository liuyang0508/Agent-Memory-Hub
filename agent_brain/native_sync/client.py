"""Durable native-source selection, upload outbox and organization replica."""

from __future__ import annotations

from typing import Any, Callable

import json
import math
import os
import sqlite3
import time
import uuid
from pathlib import Path
from .common import atomic_json, digest, tokens
from .storage import database, CLIENT_SCHEMA
from .delivery import queue_keys, page_rows, upload as deliver_part
from .transcript import JsonlPrefix, ProjectionTooLarge, stamp as transcript_stamp
from .transport import Transport, validate_url
from .contracts import SyncTransport
from .source_policy import (
    describe as describe_scope,
    enabled as enabled_kinds,
    policy as scope_policy,
)

from .source import (
    enqueue_document,
    files,
    queue_delete,
    read_document,
    screen,
    source_text,
    withheld,
)


# Consecutive unavailable report uploads that end one sync pass.
REPORT_FAILURE_LIMIT = 3

_UPSERT_IDENTITY = (
    "INSERT INTO file_identity VALUES(?,?,?,?) ON CONFLICT(source,path) DO UPDATE "
    "SET device=excluded.device,inode=excluded.inode "
    "WHERE device IS NOT excluded.device OR inode IS NOT excluded.inode"
)


def _history_stamp(stat: os.stat_result, kind: str) -> str:
    if kind == "transcript":
        return transcript_stamp(stat)
    return f"{stat.st_mtime_ns}:{stat.st_ctime_ns}:{stat.st_size}:{stat.st_ino}"


class NativeClient:
    """One enrolled device profile; all local state is scoped to its Hub identity.

    File observation, queueing and replica commits are local transactions. Network
    calls run outside those transactions so a slow Hub cannot hold a Hook's lock.
    Product-specific discovery/projection belongs in the adapter modules, not here.
    """

    def __init__(
        self, root: Path, *, transport: SyncTransport | None = None, identity: Any = None
    ) -> None:
        self.root = Path(root)
        self.path = self.root / "state.sqlite"
        self.blocked: list[dict[str, Any]] = []
        self._background = False
        self.settling = 0
        self._last_capture: dict[str, float] = {}
        self._oversized: dict[Path, str] = {}
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        config_path = self.root / "config.json"
        self.config = json.loads(config_path.read_text()) if config_path.exists() else {}
        self.identity = identity or self.config["identity"]
        self.transport: SyncTransport = transport or Transport(
            self.config["hub"], self.identity["token"]
        )
        with database(self.path) as db:
            db.executescript(CLIENT_SCHEMA)
        self.configure_storage()

    def _refresh_profile(self) -> None:
        """Observe persisted policy under worker.lock; never reuse a changed identity."""
        path = self.root / "config.json"
        if path.exists():
            config = json.loads(path.read_text())
            if config.get("identity") != self.identity:
                raise ValueError("profile identity changed; reload client")
            self.config = config

    def configure_storage(self) -> bool:
        """Serialize cache migration with synchronization; a busy worker performs it.

        Hook construction must not wait for a slow upload. The worker rechecks
        persisted policy after network calls and before writing shared content.
        """
        import fcntl

        with (self.root / "worker.lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return False
            self._refresh_profile()
            self._configure_storage_locked()
            return True

    def _configure_storage_locked(self) -> None:
        """Migrate only AMH caches while holding worker.lock; preserve sources/outbox."""
        from .evidence import metadata

        mode = "projection" if self.projection_enabled() else "cloud"
        with database(self.path) as db:
            old = db.execute("SELECT value FROM meta WHERE key='storage-policy-v1'").fetchone()
            if old and old["value"] == mode:
                return
            db.execute("PRAGMA secure_delete=ON")
            if mode == "cloud":
                for table in ("replica", "recall_sources"):
                    for row in db.execute(f"SELECT payload FROM {table}").fetchall():
                        record = json.loads(row["payload"])
                        previous = db.execute(
                            "SELECT payload FROM lineage_records WHERE asset=?",
                            (record["asset_id"],),
                        ).fetchone()
                        if (
                            not previous
                            or json.loads(previous["payload"])["revision"] <= record["revision"]
                        ):
                            db.execute(
                                "INSERT OR REPLACE INTO lineage_records VALUES(?,?)",
                                (record["asset_id"], json.dumps(metadata(record))),
                            )
                    db.execute(f"DELETE FROM {table}")
            # Refill metadata with Hub-verified proofs on migration, or full
            # content only after explicit projection opt-in.
            db.execute("DELETE FROM meta WHERE key='cursor'")
        if mode == "cloud":
            from .projection import cleanup

            conflicts = []
            for target in self.targets(enabled_only=False):
                conflicts.extend(
                    cleanup(
                        Path(target["root"]),
                        target["product"],
                        owner=str(self.root.resolve()),
                        allow_legacy=True,
                    )["conflicts"]
                )
            if conflicts:
                atomic_json(
                    self.root / "storage-conflicts.json", {"preserved_user_edits": conflicts}
                )
            cache = self.root / "recall-cache"
            if cache.is_dir() and not cache.is_symlink():
                for path in cache.glob("*.md"):
                    if not path.is_symlink() and digest(path.read_text()) == path.stem:
                        path.unlink()
        with database(self.path) as db:
            db.execute("INSERT OR REPLACE INTO meta VALUES('storage-policy-v1',?)", (mode,))

    @classmethod
    def adopt(
        cls,
        root: Path,
        url: str,
        identity: dict[str, Any],
        device_name: str,
        *,
        expected_identity: dict[str, str] | None = None,
    ) -> "NativeClient":
        """Persist an identity the Hub already issued over loopback (enterprise login).

        The credential never travelled through the browser, so nothing here can
        be replayed from a URL; joining again would mint a second device.
        A paired runtime pins the member it was issued for, so a Hub answering
        with someone else's identity is refused rather than silently adopted.
        """
        existing = Path(root) / "config.json"
        if existing.exists():
            partial = json.loads(existing.read_text())
            if (
                not isinstance(partial, dict)
                or set(partial) != {"projection"}
                or not isinstance(partial["projection"], bool)
            ):
                raise ValueError(
                    "profile already joined; choose a new profile for another Hub/device"
                )
        required = ("tenant_id", "member_id", "member_name", "device_id", "token")
        if not isinstance(identity, dict) or any(
            not isinstance(identity.get(k), str) or not identity[k] for k in required
        ):
            raise ValueError("invalid login response; local identity was not written")
        if expected_identity and any(identity.get(k) != v for k, v in expected_identity.items()):
            raise PermissionError("runtime enrollment does not match the pinned member")
        atomic_json(
            Path(root) / "config.json",
            {
                "hub": validate_url(url),
                "identity": identity,
                "targets": [],
                "device_name": device_name,
                "source_policy": scope_policy(),
            },
        )
        return cls(root)

    def sources(self) -> list[dict[str, Any]]:
        """Return registered source metadata without reading or uploading source bodies."""
        with database(self.path) as db:
            return [dict(r) for r in db.execute("SELECT * FROM sources")]

    def source_scope(self) -> dict[str, Any]:
        """Read-only review; old profiles retain their original behavior."""
        result = describe_scope(self.config, self.sources())
        with database(self.path) as db:
            result["paused_pending"] = sum(
                count
                for kind, count in db.execute(
                    "SELECT json_extract(payload,'$.kind'),count(*) FROM outbox "
                    "INDEXED BY outbox_dispatch GROUP BY 1"
                )
                if kind not in result["enabled_kinds"]
            )
        return result

    def set_source_scope(self, kinds: list[str]) -> dict[str, Any]:
        """Persist an already confirmed scope, serialized with any active upload.

        No outbox rows, selection bits, source bindings or remote assets are removed.
        A busy worker must finish before this operation returns successfully.
        """
        import fcntl

        chosen = scope_policy(kinds)
        with (self.root / "worker.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self._refresh_profile()
            self.config["source_policy"] = chosen
            self.config.setdefault("identity", self.identity)
            atomic_json(self.root / "config.json", self.config)
        return self.source_scope()

    def set_session_digests(self, on: bool) -> dict[str, Any]:
        """Enabling records the moment: sessions that began earlier are not read."""
        import fcntl

        with (self.root / "worker.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self._refresh_profile()
            current = dict(self.config.get("session_digests") or {})
            if on and not current.get("enabled"):
                current["since"] = time.time()
            current["enabled"] = on
            self.config["session_digests"] = current
            self.config.setdefault("identity", self.identity)
            atomic_json(self.root / "config.json", self.config)
        return current

    def source_enabled(self, kind: str) -> bool:
        return kind in enabled_kinds(self.config)

    def recall_enabled(self) -> bool:
        from .profiles import recall_allowed

        return recall_allowed(self.root, self.config)

    def require_recall(self) -> None:
        if not self.recall_enabled():
            raise ValueError("organization recall is disabled; no shared content may be written")

    def projection_enabled(self) -> bool:
        """Whether organization memory may be copied into this machine's product stores.

        Off by default. A member's own memory already lives in the product; the
        organization's memory is recalled from the Hub at question time. Copying
        other people's memories onto this disk is a data-placement decision the
        member has to make explicitly, not a side effect of joining.
        """
        return self.recall_enabled() and bool(self.config.get("projection"))

    def targets(self, *, enabled_only: bool = True) -> list[dict[str, Any]]:
        """Merge configured/discovered native destinations by resolved path to avoid duplicate writes.

        enabled_only=False returns the destinations on record regardless of the
        projection setting, so revocation can clear copies written by an earlier
        release that had projection switched on.
        """
        if enabled_only and not self.projection_enabled():
            return []
        with database(self.path) as db:
            dynamic = [dict(row) for row in db.execute("SELECT root,product FROM dynamic_targets")]
            quarantined_roots = {
                row["root"]
                for row in db.execute(
                    "SELECT s.root FROM sources s JOIN meta m ON m.key='quarantined-source:' || s.id"
                )
            }
        return list(
            {
                str(Path(row["root"]).resolve()): row
                for row in self.config.get("targets", []) + dynamic
                if str(Path(row["root"]).resolve()) not in quarantined_roots
            }.values()
        )

    def register(
        self,
        root: Path,
        product: str,
        project: str,
        kind: str,
        *,
        fresh_files: set[str] | None = None,
    ) -> str:
        """Bind a source and baseline existing files as excluded history in one transaction.

        fresh_files is reserved for successful adapter-observed creation events; it is
        not a general bypass of history selection. Re-registering a root is idempotent.
        """
        root = Path(root).expanduser().resolve()
        if not root.exists():
            raise ValueError("source file or directory does not exist")
        from .common import PRODUCTS

        if product not in PRODUCTS or kind not in (
            "memory",
            "transcript",
            "rule",
            "skill",
            "config",
        ):
            raise ValueError("invalid source")
        with database(self.path) as db:
            db.execute("BEGIN IMMEDIATE")
            old = db.execute(
                "SELECT * FROM sources WHERE root=? AND kind=?", (str(root), kind)
            ).fetchone()
            if old:
                return str(old["id"])
            sid = "src_" + uuid.uuid4().hex
            baseline = []
            for p in files(root, kind):
                try:
                    document = read_document(p, kind)
                    body = document[0] if document else None
                    fingerprint = document[2] if document else ""
                except (ValueError, OSError, UnicodeError):
                    body = "<unreadable-existing-file>"
                    fingerprint = digest(body)
                if body is not None:
                    relative = p.name if root.is_file() else str(p.relative_to(root))
                    fresh = relative in (fresh_files or set())
                    if not fresh:
                        db.execute("INSERT OR IGNORE INTO history_hashes VALUES(?)", (fingerprint,))
                    stat = p.stat()
                    db.execute(
                        _UPSERT_IDENTITY,
                        (sid, relative, stat.st_dev, stat.st_ino),
                    )
                    baseline.append(
                        (
                            sid,
                            p.name if root.is_file() else str(p.relative_to(root)),
                            "" if fresh else fingerprint,
                            int(fresh),
                            "asset_" + uuid.uuid4().hex,
                            0,
                            int(not fresh),
                        )
                    )
            db.execute(
                "INSERT INTO sources VALUES(?,?,?,?,?,?)",
                (sid, str(root), product, project, kind, int(root.is_file())),
            )
            db.executemany("INSERT INTO snapshots VALUES(?,?,?,?,?,?,?)", baseline)
        return sid

    def preview(self, sid: str) -> list[dict[str, Any]]:
        """Read current local history only; returned hashes bind explicit selection to this preview."""
        if sid in self.quarantined_sources():
            raise ValueError(
                "source identity changed; rebind it in a separate profile before import"
            )
        with database(self.path) as db:
            source = db.execute("SELECT * FROM sources WHERE id=?", (sid,)).fetchone()
            if source is None:
                raise ValueError("source not found")
            rows = db.execute("SELECT * FROM snapshots WHERE source=?", (sid,)).fetchall()
            result = []
            for row in rows:
                p = (
                    Path(source["root"])
                    if source["file_source"]
                    else Path(source["root"]) / row["path"]
                )
                try:
                    body = source_text(p, source["kind"])
                except (ValueError, OSError, UnicodeError):
                    continue
                if body is not None:
                    result.append(
                        {
                            "path": row["path"],
                            "hash": digest(body),
                            "selected": bool(row["selected"]),
                            "bytes": len(body.encode()),
                            "body": body,
                        }
                    )
            return result

    def select(self, sid: str, selections: dict[str, str]) -> None:
        """Select only previewed matching versions; stale manifests require a fresh preview."""
        preview = {r["path"]: r for r in self.preview(sid)}
        if any(p not in preview or preview[p]["hash"] != h for p, h in selections.items()):
            raise ValueError("history changed; preview again")
        with database(self.path) as db:
            for p in selections:
                row = db.execute(
                    "SELECT asset FROM snapshots WHERE source=? AND path=?", (sid, p)
                ).fetchone()
                if row:
                    db.execute(
                        "INSERT OR REPLACE INTO meta VALUES(?,?)",
                        ("selected-version:" + row["asset"], selections[p]),
                    )
                db.execute(
                    "UPDATE snapshots SET selected=1,hash=? WHERE source=? AND path=?", ("", sid, p)
                )

    def select_targets(self, sid: str, selections: dict[str, str]) -> None:
        """Select explicit paths after re-reading only those files.

        Same guarantee as ``select`` (a changed file is refused), without
        re-reading an entire transcript source of hundreds of megabytes just to
        confirm the handful of files the member actually ticked.
        """
        with database(self.path) as db:
            source = db.execute("SELECT * FROM sources WHERE id=?", (sid,)).fetchone()
        if source is None:
            raise ValueError("source not found")
        root = Path(source["root"])
        for rel, expected in selections.items():
            path = root if source["file_source"] else root / rel
            try:
                body = source_text(path, source["kind"])
            except (ValueError, OSError, UnicodeError):
                raise ValueError("history changed; preview again") from None
            if body is None or digest(body) != expected:
                raise ValueError("history changed; preview again")
        with database(self.path) as db:
            for rel in selections:
                row = db.execute(
                    "SELECT asset FROM snapshots WHERE source=? AND path=?", (sid, rel)
                ).fetchone()
                if row:
                    db.execute(
                        "INSERT OR REPLACE INTO meta VALUES(?,?)",
                        ("selected-version:" + row["asset"], selections[rel]),
                    )
                db.execute(
                    "UPDATE snapshots SET selected=1,hash=? WHERE source=? AND path=?",
                    ("", sid, rel),
                )

    def _read_candidate(
        self, path: Path, kind: str, prefix: JsonlPrefix | None = None
    ) -> tuple[str, str, str] | None:
        if kind != "transcript":
            return read_document(path, kind)
        # Do not re-read the first 64 MiB on every worker tick. Reconsider
        # the file when its identity or version changes, including truncation.
        current = transcript_stamp(path.stat())
        if self._oversized.get(path) == current:
            raise ProjectionTooLarge("transcript text exceeds 64MiB limit: " + path.name)
        self._oversized.pop(path, None)
        try:
            return read_document(path, kind, prefix=prefix) if prefix else read_document(path, kind)
        except ProjectionTooLarge as exc:
            if current == transcript_stamp(path.stat()):
                self._oversized[path] = current
            raise ProjectionTooLarge(f"{exc}: {path.name}") from exc

    def refresh_excluded_history(self) -> None:
        """Remember all observed excluded versions before scanning possible renamed/copied files.

        Refresh all excluded sources first so copy order cannot turn edited history
        into a new upload. Hashes of older excluded versions remain.
        """
        with database(self.path) as lookup:
            self._refresh_excluded_history(lookup)

    def _refresh_excluded_history(self, lookup: sqlite3.Connection) -> None:
        quarantined = self.quarantined_sources()
        for source in self.sources():
            if not self.source_enabled(source["kind"]):
                continue
            if source["id"] in quarantined:
                continue
            root = Path(source["root"])
            if not root.exists():
                continue
            try:
                candidates = list(files(root, source["kind"]))
            except OSError:
                # Unreadable is not empty: record nothing and leave the
                # existing history hashes alone.
                continue
            for p in candidates:
                rel = p.name if source["file_source"] else str(p.relative_to(root))
                stat = p.stat()
                denied = lookup.execute(
                    "SELECT 1 FROM snapshots WHERE source=? AND path=? AND selected=0 UNION SELECT 1 FROM file_identity i JOIN snapshots s ON s.source=i.source AND s.path=i.path WHERE s.selected=0 AND i.device=? AND i.inode=? LIMIT 1",
                    (source["id"], rel, stat.st_dev, stat.st_ino),
                ).fetchone()
                if not denied:
                    continue
                key = "history-stat:" + source["id"] + ":" + rel
                stamp = _history_stamp(stat, source["kind"])
                previous = lookup.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
                if previous and previous["value"] == stamp:
                    continue
                try:
                    document = self._read_candidate(p, source["kind"])
                except (OSError, ValueError, UnicodeError):
                    continue
                if document:
                    with database(self.path) as db:
                        db.execute("INSERT OR IGNORE INTO history_hashes VALUES(?)", (document[2],))
                        db.execute("INSERT OR REPLACE INTO meta VALUES(?,?)", (key, stamp))
                        db.execute(
                            "UPDATE snapshots SET hash=? WHERE source=? AND path=? AND selected=0",
                            (document[2], source["id"], rel),
                        )

    def scan(self) -> list[str]:
        """Persist source changes to the outbox without network I/O; return local diagnostics.

        Unselected history stays excluded. Missing source mounts do not imply deletion;
        within available sources, disappeared owned parts become versioned tombstones.
        """
        # One read connection per sweep. Materialize each lookup before doing
        # file I/O. Writes keep their existing short, independent transactions.
        with database(self.path) as lookup:
            return self._scan_sources(lookup)

    def _scan_sources(self, lookup: sqlite3.Connection) -> list[str]:
        from .runtime_sources import quarantine_changed_roots

        errors = quarantine_changed_roots(self)
        self.blocked = []
        self.settling = 0
        # Files synced before the screen existed get one look, unchanged or not.
        with database(self.path) as db:
            screened_all = bool(
                db.execute("SELECT 1 FROM meta WHERE key='screened_all_v1'").fetchone()
            )
        self.refresh_excluded_history()
        quarantined = self.quarantined_sources()
        for source in self.sources():
            if not self.source_enabled(source["kind"]):
                continue
            if source["id"] in quarantined:
                errors.append("source identity changed: " + source["id"])
                continue
            root = Path(source["root"])
            if not (root.parent.is_dir() if source["file_source"] else root.is_dir()):
                errors.append("source unavailable: " + source["id"])
                continue
            try:
                candidates = list(files(root, source["kind"]))
            except OSError as exc:
                # Unreadable is not empty. Skipping the pass keeps the existing
                # snapshots intact; the next successful scan reconciles them.
                errors.append("source unreadable: " + source["id"] + ": " + str(exc))
                continue
            seen = set()
            for p in candidates:
                rel = p.name if source["file_source"] else str(p.relative_to(root))
                seen.add(rel)
                row = lookup.execute(
                    "SELECT * FROM snapshots WHERE source=? AND path=?", (source["id"], rel)
                ).fetchone()
                if row is not None and not row["selected"]:
                    stat = p.stat()
                    history_stamp = _history_stamp(stat, source["kind"])
                    key = "history-stat:" + source["id"] + ":" + rel
                    previous_stamp = lookup.execute(
                        "SELECT value FROM meta WHERE key=?", (key,)
                    ).fetchone()
                    identity = lookup.execute(
                        "SELECT device,inode FROM file_identity WHERE source=? AND path=?",
                        (source["id"], rel),
                    ).fetchone()
                    if not identity or tuple(identity) != (stat.st_dev, stat.st_ino):
                        with database(self.path) as db:
                            db.execute(
                                _UPSERT_IDENTITY, (source["id"], rel, stat.st_dev, stat.st_ino)
                            )
                    if not previous_stamp or previous_stamp["value"] != history_stamp:
                        try:
                            excluded = self._read_candidate(p, source["kind"])
                        except (OSError, ValueError, UnicodeError):
                            excluded = None
                        if excluded:
                            with database(self.path) as db:
                                db.execute(
                                    "INSERT OR IGNORE INTO history_hashes VALUES(?)", (excluded[2],)
                                )
                                db.execute(
                                    "UPDATE snapshots SET hash=? WHERE source=? AND path=?",
                                    (excluded[2], source["id"], rel),
                                )
                                db.execute(
                                    "INSERT OR REPLACE INTO meta VALUES(?,?)", (key, history_stamp)
                                )
                    continue
                stamp = None
                if source["kind"] == "transcript":
                    try:
                        current_stat = p.stat()
                        stamp = transcript_stamp(current_stat)
                    except OSError:
                        errors.append("transcript changed during enumeration")
                        continue
                    if row and row["hash"] and screened_all:
                        if lookup.execute(
                            "SELECT 1 FROM transcript_scans WHERE base=? AND stamp=? AND hash=?",
                            (row["asset"], stamp, row["hash"]),
                        ).fetchone():
                            continue
                        if self._background and current_stat.st_size >= 1024 * 1024:
                            # Drain the previous, verified projection first. A long
                            # running chat must not rewrite its pending head forever.
                            known = lookup.execute(
                                "SELECT 1 FROM transcript_scans WHERE base=? AND hash=?",
                                (row["asset"], row["hash"]),
                            ).fetchone()
                            if known:
                                busy = lookup.execute(
                                    "SELECT 1 FROM source_parts s JOIN outbox o ON o.asset=s.asset "
                                    "LEFT JOIN outbox_rejections r ON r.asset=o.asset AND r.hash=o.hash "
                                    "WHERE s.base=? AND r.asset IS NULL LIMIT 1",
                                    (row["asset"],),
                                ).fetchone()
                                now = time.time()
                                fresh = 0 <= now - current_stat.st_mtime < 90
                                previous = self._last_capture.setdefault(row["asset"], now)
                                if busy or (fresh and 0 <= now - previous < 600):
                                    self.settling += 1
                                    continue
                prefix = None
                if (
                    stamp
                    and row
                    and current_stat.st_size >= 1024 * 1024
                    and p.suffix.lower() == ".jsonl"
                ):
                    prefix = JsonlPrefix(self.path, row["asset"], row["hash"], current_stat.st_size)
                try:
                    doc = self._read_candidate(p, source["kind"], prefix)
                except (ValueError, OSError, UnicodeError) as exc:
                    errors.append(str(exc))
                    continue
                if doc is None:
                    continue
                if stamp and row:
                    self._last_capture.pop(row["asset"], None)
                body, encoding, h = doc
                if row is not None and row["hash"] == "" and not row["unknown"]:
                    with database(self.path) as db:
                        # An explicit tick answers the history question in
                        # advance. Without this check the guard below would
                        # un-select the file the member just chose, because its
                        # content is by definition in history_hashes.
                        explicit = (
                            db.execute(
                                "SELECT 1 FROM meta WHERE key=?",
                                ("selected-version:" + row["asset"],),
                            ).fetchone()
                            is not None
                        )
                        prior_parts = db.execute(
                            "SELECT 1 FROM source_parts WHERE base=? LIMIT 1", (row["asset"],)
                        ).fetchone()
                        excluded_copy = db.execute(
                            "SELECT 1 FROM history_hashes WHERE hash=?", (h,)
                        ).fetchone()
                        if not prior_parts and excluded_copy and not explicit:
                            db.execute(
                                "UPDATE snapshots SET selected=0,unknown=1,hash=? WHERE source=? AND path=?",
                                (h, source["id"], rel),
                            )
                            db.execute(
                                "INSERT OR REPLACE INTO aliases VALUES(?,?,?,?)",
                                (source["id"], rel, "[]", "needs-history-review"),
                            )
                    if not prior_parts and excluded_copy and not explicit:
                        errors.append("history review required: " + source["id"] + "/" + rel)
                        continue
                unchanged = row is not None and row["hash"] == h
                if unchanged and (screened_all or stamp):
                    if stamp:
                        with database(self.path) as db:
                            db.execute(
                                "INSERT OR REPLACE INTO transcript_scans VALUES(?,?,?)",
                                (row["asset"], stamp, h),
                            )
                            if prefix:
                                prefix.save(db, h)
                    continue
                # A credential in a file must not leave this machine: nothing new
                # goes out, and what is queued or already on the Hub is withdrawn.
                # The file is rechecked next pass, so fixing it resumes its sync.
                # Session records were masked when read; see source.redact.
                verdict = (
                    {"risk": "clean", "reasons": []}
                    if source["kind"] == "transcript"
                    else screen(body)
                )
                if verdict["risk"] == "blocked":
                    self.blocked.append(
                        {"source": source["id"], "path": rel, "reasons": verdict["reasons"]}
                    )
                    if row is not None:
                        with database(self.path) as db:
                            for part in db.execute(
                                "SELECT * FROM source_parts WHERE base=?", (row["asset"],)
                            ).fetchall():
                                if not json.loads(part["payload"]).get("deleted"):
                                    queue_delete(db, part)
                    continue
                if unchanged:
                    continue
                stat = p.stat()
                if row is None:
                    with database(self.path) as db:
                        history = db.execute(
                            "SELECT 1 FROM history_hashes WHERE hash=? UNION SELECT 1 FROM file_identity i JOIN snapshots s ON s.source=i.source AND s.path=i.path WHERE s.selected=0 AND i.device=? AND i.inode=? LIMIT 1",
                            (h, stat.st_dev, stat.st_ino),
                        ).fetchone()
                        if history:
                            db.execute(
                                "INSERT INTO snapshots VALUES(?,?,?,?,?,?,?)",
                                (source["id"], rel, h, 0, "asset_" + uuid.uuid4().hex, 0, 1),
                            )
                            db.execute(
                                _UPSERT_IDENTITY,
                                (source["id"], rel, stat.st_dev, stat.st_ino),
                            )
                    if history:
                        continue
                if source["kind"] == "memory" and body.strip() in ("", "v1"):
                    if row is not None:
                        with database(self.path) as db:
                            for part in db.execute(
                                "SELECT * FROM source_parts WHERE base=?", (row["asset"],)
                            ).fetchall():
                                queue_delete(db, part)
                            db.execute(
                                "UPDATE snapshots SET hash=? WHERE source=? AND path=?",
                                (h, source["id"], rel),
                            )
                    continue
                aid = row["asset"] if row else "asset_" + uuid.uuid4().hex
                unknown = bool(row["unknown"]) if row else False
                if source["kind"] == "memory":
                    from .lineage import classify_copy

                    action, refs = classify_copy(self, h, exclude_document=aid)
                    # An explicitly shared exact historical copy may refer to its
                    # known original. It must never create a new producer identity.
                    if unknown and action:
                        action = "alias"
                    if action:
                        with database(self.path) as db:
                            if row is not None:
                                for old_part in db.execute(
                                    "SELECT * FROM source_parts WHERE base=?", (row["asset"],)
                                ).fetchall():
                                    queue_delete(db, old_part)
                            if action != "alias":
                                aid = "asset_" + uuid.uuid4().hex
                            db.execute(
                                "INSERT OR REPLACE INTO snapshots VALUES(?,?,?,?,?,?,?)",
                                (
                                    source["id"],
                                    rel,
                                    h,
                                    int(action == "alias"),
                                    aid,
                                    0,
                                    int(action != "alias"),
                                ),
                            )
                            db.execute(
                                "INSERT OR REPLACE INTO aliases VALUES(?,?,?,?)",
                                (source["id"], rel, json.dumps(refs), action),
                            )
                        if action != "alias":
                            errors.append("origin review required: " + source["id"] + "/" + rel)
                        continue
                with database(self.path) as db:
                    alias = db.execute(
                        "SELECT refs FROM aliases WHERE source=? AND path=? AND status='alias'",
                        (source["id"], rel),
                    ).fetchone()
                    upstream = json.loads(alias["refs"]) if alias else []
                    if stamp:
                        db.execute(
                            "INSERT OR REPLACE INTO transcript_scans VALUES(?,?,?)", (aid, stamp, h)
                        )
                        if prefix:
                            prefix.save(db, h)
                    enqueue_document(
                        db, source, rel, aid, doc, unknown, upstream, mtime=stat.st_mtime
                    )
                    db.execute(
                        "INSERT OR REPLACE INTO snapshots VALUES(?,?,?,?,?,?,?)",
                        (source["id"], rel, h, 1, aid, 0, int(unknown)),
                    )
            with database(self.path) as db:
                rows = db.execute(
                    "SELECT * FROM snapshots WHERE source=? AND selected=1", (source["id"],)
                ).fetchall()
                for row in rows:
                    if row["path"] in seen:
                        continue
                    if (
                        withheld(root, source["kind"], row["path"])
                        and (root / row["path"]).exists()
                    ):
                        # Withheld is not deleted: tombstoning here would remove
                        # the copy already on the Hub. Only an unsent version stops.
                        for part in db.execute(
                            "SELECT asset FROM source_parts WHERE base=?", (row["asset"],)
                        ).fetchall():
                            queued = db.execute(
                                "SELECT payload FROM outbox WHERE asset=?", (part["asset"],)
                            ).fetchone()
                            if queued and not json.loads(queued["payload"]).get("deleted"):
                                db.execute("DELETE FROM outbox WHERE asset=?", (part["asset"],))
                        continue
                    if row["hash"] == "<deleted>":
                        # A stale queued live version can resurrect a deleted part.
                        # Check both tables, but never materialize settled tombstones.
                        parts = db.execute(
                            "SELECT s.* FROM source_parts AS s LEFT JOIN outbox AS o ON o.asset=s.asset "
                            "WHERE s.base=? AND (json_extract(s.payload,'$.deleted') IS NOT 1 "
                            "OR (o.asset IS NOT NULL AND json_extract(o.payload,'$.deleted') IS NOT 1))",
                            (row["asset"],),
                        ).fetchall()
                    else:
                        parts = db.execute(
                            "SELECT * FROM source_parts WHERE base=?", (row["asset"],)
                        ).fetchall()
                        db.execute(
                            "UPDATE snapshots SET hash=? WHERE source=? AND path=?",
                            ("<deleted>", source["id"], row["path"]),
                        )
                    for part in parts:
                        queue_delete(db, part)
        errors.extend(quarantine_changed_roots(self))
        if not screened_all:
            with database(self.path) as db:
                db.execute("INSERT OR REPLACE INTO meta VALUES('screened_all_v1','1')")
        return errors

    def origin_reviews(self) -> list[dict[str, Any]]:
        """Return copies whose origin/history needs review; they remain excluded from upload."""
        with database(self.path) as db:
            return [
                dict(row)
                for row in db.execute(
                    "SELECT source,path,refs,status FROM aliases WHERE status IN ('needs-origin-review','needs-history-review')"
                )
            ]

    def pending_count(self) -> int:
        """Count queued asset parts, not source files or total historical revisions."""
        with database(self.path) as db:
            return int(db.execute("SELECT count(*) FROM outbox").fetchone()[0])

    def quarantined_sources(self) -> set[str]:
        """Sources whose runtime identity changed cannot scan or upload ambiguous data."""
        prefix = "quarantined-source:"
        with database(self.path) as db:
            return {
                row["key"][len(prefix) :]
                for row in db.execute("SELECT key FROM meta WHERE key LIKE ?", (prefix + "%",))
            }

    def uploads_enabled(self) -> bool:
        """Whether this profile sends anything new to the Hub; recall is a separate switch."""
        return self.config.get("uploads_enabled", True) is not False

    def sync(
        self,
        *,
        progress: Callable[[str, int, int | None], None] | None = None,
        max_uploads: int | None = None,
        pass_budget_seconds: float | None = None,
    ) -> dict[str, Any]:
        """Capture locally, upload, replay changes, then publish native resources.

        A connection/auth failure stops this pass without removing queued data.
        Record conflicts remain pending while unrelated records can progress.
        The caller owns retry scheduling and revoked-device cleanup. Optional
        background limits yield between requests, retaining the outbox. At least
        one changes page is replayed even after the network budget is consumed,
        so a large upload backlog cannot indefinitely starve cursor repair.
        Local scan/projection work is outside this soft network-time budget.
        Omitting limits preserves the manual full-upload behavior.
        """
        import fcntl

        if max_uploads is not None and (type(max_uploads) is not int or max_uploads < 1):
            raise ValueError("max_uploads must be a positive integer")
        if pass_budget_seconds is not None and (
            isinstance(pass_budget_seconds, bool)
            or not math.isfinite(pass_budget_seconds)
            or pass_budget_seconds <= 0
        ):
            raise ValueError("pass_budget_seconds must be finite and positive")

        with (self.root / "worker.lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return {"busy": True}
            self._refresh_profile()
            self._configure_storage_locked()
            if not self.uploads_enabled():
                # Nothing is read from the sources or sent while uploads are off.
                # Delivery reports carry identifiers only, and recall needs no sync.
                self.transport.me()
                budget = (
                    time.monotonic() + pass_budget_seconds
                    if pass_budget_seconds is not None
                    else None
                )
                return {
                    "uploads": "off",
                    "pushed": 0,
                    "errors": self._report_recalls(deadline=budget),
                }
            from .runtime_sources import process_observations, quarantine_changed_roots

            if progress:
                progress("scan", 0, None)
            from .profiles import process_source_observations

            errors = process_source_observations(self)
            errors.extend(process_observations(self))
            self._background = max_uploads is not None
            try:
                errors.extend(self.scan())
            finally:
                self._background = False
            if progress:
                progress("connect", 0, None)
            network_started = time.monotonic()
            deadline = (
                network_started + pass_budget_seconds if pass_budget_seconds is not None else None
            )

            def budget_exhausted() -> bool:
                return deadline is not None and time.monotonic() >= deadline

            self.transport.me()  # revoked devices cannot use this as a successful refresh
            errors.extend(quarantine_changed_roots(self))
            # A Hub that predates source_meta rejects unknown fields outright.
            # Ask once per pass; a transport without the probe is a current one.
            probe = getattr(self.transport, "capabilities", None)
            send_meta = True
            support_reuse = False
            if probe is not None and not budget_exhausted():
                try:
                    caps = probe()
                    send_meta = "recall-parity-v1" in caps
                    support_reuse = "transcript-reuse-v1" in caps and hasattr(
                        self.transport, "reuse"
                    )
                except (OSError, ValueError, TimeoutError):
                    send_meta = False
            pushed = 0
            attempted = 0
            upload_deferred = False
            quarantined = self.quarantined_sources()
            with database(self.path) as db:
                keys = queue_keys(db, enabled_kinds(self.config), quarantined, max_uploads)
            if progress:
                progress("upload", 0, len(keys))
            if max_uploads is not None and len(keys) > max_uploads:
                upload_deferred = True
                keys = keys[:max_uploads]
            for row in page_rows(self.path, keys, max_uploads):
                item = json.loads(row["payload"])
                if not self.source_enabled(item["kind"]) or item["source_store"] in quarantined:
                    continue
                # The pass budget may already be spent on a slow handshake; one
                # attempt per pass still guarantees progress on a degraded link.
                if attempted and budget_exhausted():
                    upload_deferred = True
                    break
                attempted += 1
                if not send_meta:
                    item.pop("source_meta", None)
                try:
                    try:
                        saved = deliver_part(self.transport, self.path, item, support_reuse)
                    except ValueError as exc:
                        # One retry without the optional hints covers a Hub whose
                        # health endpoint is newer than its asset contract.
                        if getattr(exc, "http_status", None) != 422 or "source_meta" not in item:
                            raise
                        if budget_exhausted():
                            raise  # Keep the record and report its failed first attempt.
                        item.pop("source_meta")
                        saved = deliver_part(self.transport, self.path, item, support_reuse)
                        # Only a retry that succeeded proves the field itself was
                        # the problem; an asset rejected for its own reasons must
                        # not strip the hints from everything queued after it.
                        send_meta = False
                except ValueError as exc:
                    errors.append(f"upload {item['asset_id']}: {type(exc).__name__}")
                    # Rejected records move behind the rest of the queue, so a
                    # permanent refusal cannot hold the head of every bounded pass.
                    with database(self.path) as db:
                        db.execute(
                            "INSERT OR REPLACE INTO outbox_rejections VALUES(?,?,?)",
                            (item["asset_id"], row["hash"], time.time()),
                        )
                    continue
                # Connection/auth failures propagate immediately: N queued assets
                # must not turn an outage into N socket timeouts (or hide revocation).
                with database(self.path) as db:
                    db.execute(
                        "UPDATE source_parts SET revision=? WHERE asset=?",
                        (saved["revision"], item["asset_id"]),
                    )
                    db.execute(
                        "DELETE FROM outbox WHERE asset=? AND hash=?",
                        (item["asset_id"], row["hash"]),
                    )
                    db.execute("DELETE FROM outbox_rejections WHERE asset=?", (item["asset_id"],))
                pushed += 1
                if progress:
                    progress("upload", pushed, len(keys))
            errors.extend(self._report_recalls(deadline=deadline))
            # Upload acknowledgement can be lost after the Hub commits. Replaying
            # our changes repairs the base revision before the next idempotent retry.
            pages = 0
            if progress:
                progress("refresh", 0, None)
            while pages < 100:
                if pages and budget_exhausted():
                    break
                with database(self.path) as db:
                    row = db.execute("SELECT value FROM meta WHERE key='cursor'").fetchone()
                cursor = int(row["value"]) if row else 0
                projection = self.projection_enabled()
                response = self.transport.changes(cursor, metadata_only=not projection)
                self._refresh_profile()
                if projection != self.projection_enabled():
                    self._configure_storage_locked()
                    continue  # Re-fetch from the migrated cursor under the new policy.
                with database(self.path) as db:
                    for item in response["items"]:
                        if item["source_device_id"] == self.identity["device_id"]:
                            db.execute(
                                "UPDATE source_parts SET revision=MAX(revision,?) WHERE asset=?",
                                (item["revision"], item["asset_id"]),
                            )
                            local_part = db.execute(
                                "SELECT * FROM source_parts WHERE asset=?", (item["asset_id"],)
                            ).fetchone()
                            if (
                                local_part
                                # Metadata-only feeds include the old version even
                                # after its body has been withdrawn. Never use it to
                                # requeue an already acknowledged later withdrawal.
                                and item["revision"] >= local_part["revision"]
                                and json.loads(local_part["payload"]).get("deleted")
                                and not item["deleted"]
                            ):
                                # An older process may have resurrected a source
                                # we already removed. Preserve the local tombstone
                                # and requeue it at the acknowledged remote revision.
                                queue_delete(db, local_part)
                            queued = db.execute(
                                "SELECT payload FROM outbox WHERE asset=?", (item["asset_id"],)
                            ).fetchone()
                            if queued:
                                desired = json.loads(queued["payload"])
                                if desired["base_revision"] < item["revision"]:
                                    desired["base_revision"] = item["revision"]
                                    encoded = json.dumps(desired, ensure_ascii=False)
                                    db.execute(
                                        "UPDATE outbox SET payload=?,hash=? WHERE asset=?",
                                        (encoded, digest(encoded), item["asset_id"]),
                                    )
                        from .evidence import metadata

                        db.execute(
                            "INSERT OR REPLACE INTO lineage_records VALUES(?,?)",
                            (item["asset_id"], json.dumps(metadata(item), ensure_ascii=False)),
                        )
                        if self.projection_enabled():
                            db.execute(
                                "INSERT OR REPLACE INTO replica VALUES(?,?)",
                                (item["asset_id"], json.dumps(item, ensure_ascii=False)),
                            )
                    # A completed document proves earlier parts too: their delta
                    # events may have been consumed while the upload was partial.
                    for proof in response.get("proofs", []):
                        scope = tuple(proof["scope"])
                        for asset, revision in proof["parts"]:
                            row = db.execute(
                                "SELECT payload FROM lineage_records WHERE asset=?", (asset,)
                            ).fetchone()
                            if row is None:
                                continue
                            record = json.loads(row["payload"])
                            actual = (
                                record["tenant_id"],
                                record["source_device_id"],
                                record["source_store"],
                                record.get("document_id") or record["asset_id"],
                                record.get("document_hash") or record["body_hash"],
                            )
                            if (
                                actual == scope
                                and record["revision"] == revision
                                and not record["deleted"]
                            ):
                                record["verified"] = True
                                db.execute(
                                    "UPDATE lineage_records SET payload=? WHERE asset=?",
                                    (json.dumps(record), asset),
                                )
                    # Replica rows and cursor are one commit: a crash cannot skip
                    # data by advancing the cursor ahead of its applied page.
                    db.execute(
                        "INSERT OR REPLACE INTO meta VALUES('cursor',?)", (str(response["cursor"]),)
                    )
                    db.execute(
                        "INSERT OR REPLACE INTO meta VALUES('last_auth',?)", (str(time.time()),)
                    )
                pages += 1
                if progress:
                    progress("refresh", pages, None)
                if not response["items"]:
                    break
            network_budget_exhausted = budget_exhausted()
            self._refresh_profile()
            self._configure_storage_locked()
            from .projection import publish

            for target in self.targets():
                result = publish(
                    Path(target["root"]),
                    target["product"],
                    self.cached(),
                    owner=str(self.root.resolve()),
                    before_write=self.require_recall,
                )
                errors.extend(result["conflicts"])
            atomic_json(
                self.root / "status.json",
                {
                    "last_sync": time.time(),
                    "pushed": pushed,
                    "upload_attempts": attempted,
                    "upload_deferred": upload_deferred,
                    "budget_exhausted": network_budget_exhausted,
                    "sync_limits": {
                        "max_uploads": max_uploads,
                        "pass_budget_seconds": pass_budget_seconds,
                        "request_timeout_seconds": getattr(self.transport, "timeout", None),
                    },
                    "pending": self.pending_count(),
                    "settling_transcripts": self.settling,
                    "blocked": self.blocked[:50],
                    "paused_pending": self.source_scope()["paused_pending"],
                    "origin_review_count": len(self.origin_reviews()),
                    "errors": errors,
                },
            )
            if progress:
                progress("refresh", pages, pages)
            return {
                "pushed": pushed,
                "errors": errors,
                "blocked": self.blocked[:50],
                "upload_deferred": upload_deferred,
                "budget_exhausted": network_budget_exhausted,
                "pending": self.pending_count(),
            }

    def _report_recalls(self, *, deadline: float | None = None) -> list[str]:
        """Send queued delivery states per trace; drop what the Hub cannot accept, keep outages.

        Nothing here may abort the sync pass: changes replay and projection must
        proceed even while the feedback endpoint keeps failing.
        """
        from .transport import HubHTTPError

        send = getattr(self.transport, "recall_feedback", None)
        if send is None:
            return []
        with database(self.path) as db:
            # The Hub forgets a trace after 30 days; a report older than that
            # can only ever be refused, so stop carrying it.
            db.execute("DELETE FROM recall_reports WHERE created<?", (time.time() - 30 * 86400,))
            rows = db.execute(
                "SELECT * FROM recall_reports ORDER BY trace_id, created LIMIT 640"
            ).fetchall()
        grouped: dict[str, list[dict[str, Any]]] = {}
        for row in rows:
            grouped.setdefault(row["trace_id"], []).append(
                {"asset_id": row["asset"], "revision": row["revision"], "event": row["event"]}
            )
        errors: list[str] = []
        usage = {"used", "unused", "consulted"}
        said = {
            "self_asked",
            "self_used",
            "self_used_unverified",
            "self_not_needed",
            "self_misleading",
        }
        # A lossy link drops some connections and not others: one timeout says
        # little about the next request, so a pass moves on to the next trace
        # and stops only after several failures in a row.
        failures = 0
        for trace_id, events in grouped.items():
            # Usage labels travel apart from delivery states: a Hub that
            # predates them refuses the whole batch, and must not take the
            # delivery report down with it.
            batches = [
                part[start : start + 64]
                for part in (
                    [e for e in events if e["event"] not in usage | said],
                    [e for e in events if e["event"] in usage],
                    [e for e in events if e["event"] in said],
                )
                for start in range(0, len(part), 64)
            ]
            for batch in batches:
                if deadline is not None and time.monotonic() >= deadline:
                    return errors
                try:
                    send(trace_id, batch)
                except HubHTTPError as exc:
                    errors.append(f"recall report {trace_id}: HTTP {exc.http_status}")
                    # 404: a Hub without the ledger; 409/422: a trace it does not
                    # know or will not accept. Either way the report is moot.
                    # Any other status keeps the rows for a later pass.
                    if exc.http_status not in (404, 409, 422):
                        continue
                except OSError:
                    # Outage (5xx, 408/429, socket): keep this trace's rows for
                    # a later pass. A real outage stops the pass after a few
                    # consecutive failures instead of one timeout per trace.
                    errors.append(f"recall report {trace_id}: unavailable")
                    failures += 1
                    if failures >= REPORT_FAILURE_LIMIT:
                        return errors
                    break
                except ValueError as exc:
                    # A malformed answer for this trace; the next trace may be fine.
                    errors.append(f"recall report {trace_id}: {type(exc).__name__}")
                    continue
                failures = 0
                with database(self.path) as db:
                    db.executemany(
                        "DELETE FROM recall_reports WHERE trace_id=? AND asset=? AND revision=? AND event=?",
                        [(trace_id, e["asset_id"], e["revision"], e["event"]) for e in batch],
                    )
        return errors

    def cached(self) -> list[dict[str, Any]]:
        """Return live replica parts; consumers must verify multipart completeness before applying."""
        if not self.projection_enabled():
            return []
        with database(self.path) as db:
            items = [json.loads(r["payload"]) for r in db.execute("SELECT payload FROM replica")]
        result = [i for i in items if not i["deleted"]]
        return result if self.projection_enabled() else []

    def revoke_local(self) -> None:
        """Clear authorized recall state and untouched managed projections; retain local source/outbox data."""
        with database(self.path) as db:
            db.execute("DELETE FROM replica")
            db.execute("DELETE FROM recall_sources")
            db.execute("DELETE FROM lineage_records")
            db.execute("DELETE FROM meta WHERE key='last_auth'")
            # Cleared records must come back when access does.
            db.execute("DELETE FROM meta WHERE key='cursor'")
        from .projection import cleanup

        # Recall no longer copies bodies to disk, but a machine upgraded from an
        # earlier release may still hold them; clear them on revocation.
        cache = self.root / "recall-cache"
        if cache.is_dir() and not cache.is_symlink():
            for path in cache.glob("*.md"):
                if not path.is_symlink() and digest(path.read_text()) == path.stem:
                    path.unlink()
        for target in self.targets(enabled_only=False):
            cleanup(
                Path(target["root"]),
                target["product"],
                owner=str(self.root.resolve()),
                allow_legacy=True,
            )

    def search(self, query: str, **kwargs: Any) -> list[dict[str, Any]]:
        """Query the enrolled organization through the injected transport; do not impose project scope."""
        if not self.recall_enabled():
            return []
        items = list(self.transport.search(query, **kwargs))
        return items if self.recall_enabled() else []

    def local_search(self, query: str, project_filter: str | None = None) -> list[dict[str, Any]]:
        """Rank cached parts deterministically; the caller must enforce the offline authorization window."""
        from .materialize import assembled

        if not self.projection_enabled():
            return []
        records = self.cached()
        # A sync page may stop halfway through a document. Match the Hub's
        # completeness rule while retaining part identities for recall coverage.
        ready = {
            (document["tenant_id"], asset_id, revision)
            for document in assembled(records)
            for asset_id, revision in document["assembled_revisions"]
        }
        wanted = set(tokens(query))
        items = []
        for r in records:
            if (r["tenant_id"], r["asset_id"], r["revision"]) not in ready:
                continue
            if project_filter is not None and r["project"] != project_filter:
                continue
            searchable = r.get("index_text") if r["kind"] == "transcript" else None
            if searchable is None:
                searchable = r["body"]
            if not searchable.strip():
                continue
            score = len(wanted & set(tokens(r["title"] + " " + searchable)))
            if score:
                items.append((score, r))
        result = [r for _, r in sorted(items, key=lambda x: x[0], reverse=True)[:12]]
        return result if self.projection_enabled() else []
