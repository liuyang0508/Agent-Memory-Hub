"""Read compact queue keys and hydrate at most one dispatch page at a time."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from collections.abc import Iterable, Iterator, Sequence
from typing import Any

from .contracts import SyncTransport
from .storage import database
from .transcript import reference

PAGE = 32


def queue_keys(
    db: sqlite3.Connection, kinds: Iterable[str], blocked: Iterable[str], limit: int | None = None
) -> list[int]:
    """Snapshot cheap keys. No read transaction is held during an upload."""
    # In the common case the rejection table is empty. Avoid a write transaction.
    if db.execute("SELECT 1 FROM outbox_rejections LIMIT 1").fetchone():
        db.execute(
            "DELETE FROM outbox_rejections WHERE NOT EXISTS (SELECT 1 FROM outbox o "
            "WHERE o.asset=outbox_rejections.asset AND o.hash=outbox_rejections.hash)"
        )
    # Restrict and sort on the covering index before fetching large payloads.
    # Fetch one extra key to distinguish a full batch from a drained queue.
    rows = db.execute(
        """SELECT o.rowid
           FROM outbox AS o INDEXED BY outbox_dispatch
           LEFT JOIN outbox_rejections AS r ON r.asset=o.asset
           WHERE json_extract(o.payload,'$.kind') IN (SELECT value FROM json_each(?))
             AND json_extract(o.payload,'$.source_store') NOT IN (SELECT value FROM json_each(?))
           ORDER BY r.asset IS NOT NULL, r.at,
                    json_extract(o.payload,'$.kind')!='memory',o.rowid
           LIMIT ?""",
        (json.dumps(list(kinds)), json.dumps(list(blocked)), -1 if limit is None else limit + 1),
    )
    return [r[0] for r in rows]


def page_rows(path: Path, keys: Sequence[int], limit: int | None) -> Iterator[sqlite3.Row]:
    size = min(PAGE, limit or PAGE)
    for start in range(0, len(keys), size):
        group = keys[start : start + size]
        with database(path) as db:
            records = db.execute(
                "SELECT rowid,* FROM outbox WHERE rowid IN (" + ",".join("?" for _ in group) + ")",
                group,
            )
            page = {r["rowid"]: r for r in records}
        for key in group:
            if key in page:
                yield page[key]


def upload(
    transport: SyncTransport, path: Path, item: dict[str, Any], support_reuse: bool
) -> dict[str, Any]:
    """Old Hub: rehydrate locally. Updated Hub: send only the version envelope."""
    if item.get("kind") == "transcript" and not item.get("deleted"):
        # Pre-upgrade rows can contain the middle of an inline image. Even a
        # block without a visible data: header needs a verified projection.
        with database(path) as db:
            if not db.execute(
                "SELECT 1 FROM transcript_scans WHERE base=? AND hash=?",
                (item.get("document_id"), item.get("document_hash")),
            ).fetchone():
                raise ValueError("transcript projection not yet verified")
    if "_reuse" not in item:
        return transport.put(item)
    reuse = getattr(transport, "reuse", None) if support_reuse else None
    if reuse is not None:
        try:
            saved: dict[str, Any] = reuse(item)
            return saved
        except ValueError as exc:
            # A missing body or old API means the full, verified part is needed.
            if getattr(exc, "http_status", 0) not in (400, 404, 409, 422):
                raise
    with database(path) as db:
        row = db.execute(
            "SELECT payload FROM source_parts WHERE asset=?", (item["asset_id"],)
        ).fetchone()
    if not row:
        raise ValueError("missing local part")
    full = json.loads(row["payload"])
    if reference(full)["_reuse"] != item["_reuse"]:
        raise ValueError("local part changed during upload")
    hydrated = {k: v for k, v in item.items() if k != "_reuse"}
    hydrated.update(body=full["body"], index_text=full["index_text"])
    return transport.put(hydrated)
