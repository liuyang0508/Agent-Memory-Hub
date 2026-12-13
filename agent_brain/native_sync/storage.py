"""SQLite persistence boundary for two separate databases, never the legacy brain.

Schemas are initialization-only and preserve existing table/column order. A future
incompatible change needs an explicit versioned migration and restore test; CREATE
TABLE IF NOT EXISTS must never be used as an implicit migration mechanism.

Hub: identity, current assets, append-only change log and transactional FTS index.
Client: source selection, coalescing outbox, replica and observed context coverage.
"""

from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Iterator

DB_TIMEOUT: ContextVar[float] = ContextVar("native_db_timeout", default=10.0)


@contextmanager
def database(path: Path, *, create: bool = True) -> Iterator[sqlite3.Connection]:
    """Commit on success, roll back on error, always close (including setup failures).

    Connections belong to one operation/thread. Callers use BEGIN IMMEDIATE for
    read/modify/write invariants; no network or retry sleeps belong inside them.
    Hook/readiness contexts can lower DB_TIMEOUT without affecting other threads.
    """
    if create:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    # Readiness must report a missing database, not create an empty replacement.
    location = str(path) if create else path.resolve().as_uri() + "?mode=rw"
    db = sqlite3.connect(location, timeout=DB_TIMEOUT.get(), uri=not create)
    try:
        os.chmod(path, 0o600)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA foreign_keys=ON")
        # Removed text is zeroed in the file, not just unlinked: these databases
        # hold other members' memories, and sometimes something to be erased.
        db.execute("PRAGMA secure_delete=ON")
        with db:
            yield db
    finally:
        db.close()


HUB_SCHEMA = """
CREATE TABLE IF NOT EXISTS members(
    id TEXT PRIMARY KEY,
    tenant TEXT NOT NULL,
    name TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS devices(
    id TEXT PRIMARY KEY,
    member TEXT NOT NULL,
    token_hash TEXT UNIQUE NOT NULL,
    name TEXT NOT NULL,
    revoked INTEGER DEFAULT 0
);

-- Additive runtime-pairing state; existing invitations/devices retain their schema.
CREATE TABLE IF NOT EXISTS runtime_invites(
    hash TEXT PRIMARY KEY,
    member TEXT NOT NULL,
    sponsor_device TEXT NOT NULL,
    expires REAL NOT NULL,
    used INTEGER DEFAULT 0
);

CREATE TABLE IF NOT EXISTS assets(
    tenant TEXT NOT NULL,
    id TEXT NOT NULL,
    revision INTEGER NOT NULL,
    owner_device TEXT NOT NULL,
    payload TEXT NOT NULL,
    PRIMARY KEY(tenant,id)
);

-- Complete-version lookups must not scan every JSON payload in the tenant.
CREATE INDEX IF NOT EXISTS assets_document_version ON assets(
    tenant, owner_device,
    json_extract(payload,'$.source_store'),
    json_extract(payload,'$.document_id'),
    json_extract(payload,'$.document_hash')
);

CREATE TABLE IF NOT EXISTS changes(
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    tenant TEXT NOT NULL,
    payload TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS changes_tenant ON changes(
    tenant,
    seq
);

-- Additive indexes for bounded explicit-reference and historical-version lookups.
CREATE INDEX IF NOT EXISTS assets_source_path ON assets(
    tenant, owner_device,
    json_extract(payload,'$.source_store'),
    json_extract(payload,'$.path')
);
CREATE INDEX IF NOT EXISTS changes_asset_revision ON changes(
    tenant,
    json_extract(payload,'$.asset_id'),
    json_extract(payload,'$.revision')
);

-- Additive enterprise-login state; disabled instances never populate it.
CREATE TABLE IF NOT EXISTS feishu_members(
    open_id TEXT PRIMARY KEY,
    member TEXT NOT NULL
);

-- New identities carry their provider namespace. Legacy mappings stay intact
-- until a host administrator explicitly scopes them; names are never keys.
CREATE TABLE IF NOT EXISTS feishu_accounts(
    app_id TEXT NOT NULL,
    tenant_key TEXT NOT NULL,
    open_id TEXT NOT NULL,
    member TEXT NOT NULL,
    PRIMARY KEY(app_id,tenant_key,open_id)
);
CREATE TABLE IF NOT EXISTS feishu_states(
    hash TEXT PRIMARY KEY,
    port INTEGER NOT NULL,
    expires REAL NOT NULL,
    used INTEGER DEFAULT 0
);

CREATE TABLE IF NOT EXISTS feishu_tickets(
    hash TEXT PRIMARY KEY,
    member TEXT NOT NULL,
    expires REAL NOT NULL,
    used INTEGER DEFAULT 0
);

-- Additive operator surface; an instance without an admin credential serves no admin page.
CREATE TABLE IF NOT EXISTS admins(
    hash TEXT PRIMARY KEY,
    label TEXT NOT NULL,
    created REAL NOT NULL,
    revoked INTEGER DEFAULT 0
);

-- Browser administrator login is separate from device and recovery credentials.
-- Additive tables: existing clients and prior Hub releases retain their data.
CREATE TABLE IF NOT EXISTS admin_web_roles(
    app_id TEXT NOT NULL,
    tenant_key TEXT NOT NULL,
    open_id TEXT NOT NULL,
    member TEXT NOT NULL,
    granted REAL NOT NULL,
    revoked INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY(app_id,tenant_key,open_id)
);
CREATE TABLE IF NOT EXISTS admin_web_states(
    hash TEXT PRIMARY KEY,
    browser_hash TEXT NOT NULL,
    config_hash TEXT NOT NULL,
    target TEXT NOT NULL,
    expires REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS admin_web_sessions(
    hash TEXT PRIMARY KEY,
    app_id TEXT NOT NULL,
    tenant_key TEXT NOT NULL,
    open_id TEXT NOT NULL,
    config_hash TEXT NOT NULL,
    csrf TEXT NOT NULL,
    expires REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS settings(
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

-- One organization dreams in one place. The lease names the device running the
-- pass right now and expires on its own. Additive: older Hubs never read it.
CREATE TABLE IF NOT EXISTS dream_leases(
    tenant TEXT PRIMARY KEY,
    device TEXT NOT NULL,
    acquired REAL NOT NULL,
    expires REAL NOT NULL
);

-- An administrator's standing request for a dreaming pass ("现在做梦"): one per
-- organization, claimed by a designated device and closed with its outcome.
-- Additive: older Hubs never read it.
CREATE TABLE IF NOT EXISTS dream_requests(
    tenant TEXT PRIMARY KEY,
    requested REAL NOT NULL,
    requested_by TEXT NOT NULL DEFAULT '',
    device TEXT,
    claimed REAL,
    finished REAL,
    outcome TEXT NOT NULL DEFAULT '',
    message TEXT NOT NULL DEFAULT ''
);

CREATE VIRTUAL TABLE IF NOT EXISTS search_index USING fts5(
    tenant UNINDEXED,
    asset_id UNINDEXED,
    terms
);

-- Additive recall ledger: counters per asset and bounded per-query traces (no bodies).
CREATE TABLE IF NOT EXISTS recall_signals(
    tenant TEXT NOT NULL,
    asset_id TEXT NOT NULL,
    delivered INTEGER NOT NULL DEFAULT 0,
    confirmed INTEGER NOT NULL DEFAULT 0,
    cited INTEGER NOT NULL DEFAULT 0,
    support INTEGER NOT NULL DEFAULT 0,
    contradict INTEGER NOT NULL DEFAULT 0,
    gain REAL NOT NULL DEFAULT 0,
    last_delivered REAL,
    last_cited REAL,
    last_feedback REAL,
    confirmed_at REAL,
    PRIMARY KEY(tenant,asset_id)
);

CREATE TABLE IF NOT EXISTS recall_events(
    tenant TEXT NOT NULL,
    trace_id TEXT NOT NULL,
    created REAL NOT NULL,
    device TEXT NOT NULL,
    member TEXT NOT NULL,
    channel TEXT NOT NULL,
    query_digest TEXT NOT NULL,
    query_preview TEXT NOT NULL,
    payload TEXT NOT NULL,
    PRIMARY KEY(tenant,trace_id)
);
CREATE INDEX IF NOT EXISTS recall_events_recent ON recall_events(tenant, created);

-- Additive usage feedback: one label per recalled candidate, with the gate's
-- evidence numbers at recall time, so calibration can learn from use after the
-- trace itself has expired. Identifiers, numbers and labels only, no text.
CREATE TABLE IF NOT EXISTS recall_labels(
    tenant TEXT NOT NULL,
    trace_id TEXT NOT NULL,
    asset_id TEXT NOT NULL,
    revision INTEGER NOT NULL,
    created REAL NOT NULL,
    label TEXT NOT NULL,
    member TEXT NOT NULL,
    gate_version TEXT NOT NULL,
    features TEXT NOT NULL,
    PRIMARY KEY(tenant,trace_id,asset_id)
);
CREATE INDEX IF NOT EXISTS recall_labels_recent ON recall_labels(tenant, created);

-- Additive: what the model said about memories it was given, kept apart from
-- recall_labels so calibration cannot learn from it before it has been checked
-- against independent judgement. Identifiers, numbers and verdicts, no text.
CREATE TABLE IF NOT EXISTS recall_self_feedback(
    tenant TEXT NOT NULL,
    trace_id TEXT NOT NULL,
    asset_id TEXT NOT NULL,
    revision INTEGER NOT NULL,
    created REAL NOT NULL,
    verdict TEXT NOT NULL,
    member TEXT NOT NULL,
    gate_version TEXT NOT NULL,
    features TEXT NOT NULL,
    PRIMARY KEY(tenant,trace_id,asset_id,verdict)
);
CREATE INDEX IF NOT EXISTS recall_self_feedback_recent ON recall_self_feedback(tenant, created);

-- Additive: the organization's own gold questions (what a right recall looks
-- like), contributed by members, and every gate the Hub calibrated from them.
CREATE TABLE IF NOT EXISTS recall_gold(
    tenant TEXT NOT NULL,
    case_id TEXT NOT NULL,
    query TEXT NOT NULL,
    expect TEXT NOT NULL,
    tags TEXT NOT NULL,
    member TEXT NOT NULL,
    created REAL NOT NULL,
    PRIMARY KEY(tenant,case_id)
);
CREATE TABLE IF NOT EXISTS recall_gates(
    tenant TEXT NOT NULL,
    version TEXT NOT NULL,
    created REAL NOT NULL,
    active INTEGER NOT NULL DEFAULT 0,
    model TEXT NOT NULL,
    payload TEXT NOT NULL,
    report TEXT NOT NULL,
    PRIMARY KEY(tenant,version)
);

-- Additive insight rollups: per-day counts derived from the recall ledger so
-- usage history survives the trace TTL. Counts, identifiers and titles only.
CREATE TABLE IF NOT EXISTS recall_daily(
    tenant TEXT NOT NULL,
    day TEXT NOT NULL,
    member TEXT NOT NULL,
    channel TEXT NOT NULL,
    payload TEXT NOT NULL,
    frozen INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY(tenant,day,member,channel)
);
CREATE TABLE IF NOT EXISTS asset_daily(
    tenant TEXT NOT NULL,
    day TEXT NOT NULL,
    asset_id TEXT NOT NULL,
    payload TEXT NOT NULL,
    frozen INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY(tenant,day,asset_id)
);
"""


CLIENT_SCHEMA = """
CREATE TABLE IF NOT EXISTS sources(
    id TEXT PRIMARY KEY,
    root TEXT,
    product TEXT,
    project TEXT,
    kind TEXT,
    file_source INTEGER NOT NULL DEFAULT 0,
    UNIQUE(root,kind)
);

CREATE TABLE IF NOT EXISTS snapshots(
    source TEXT,
    path TEXT,
    hash TEXT,
    selected INTEGER,
    asset TEXT,
    revision INTEGER DEFAULT 0,
    unknown INTEGER DEFAULT 0,
    PRIMARY KEY(source,path)
);

CREATE TABLE IF NOT EXISTS source_parts(
    base TEXT,
    asset TEXT PRIMARY KEY,
    payload TEXT,
    revision INTEGER
);

CREATE TABLE IF NOT EXISTS outbox(
    asset TEXT PRIMARY KEY,
    payload TEXT,
    hash TEXT
);

CREATE INDEX IF NOT EXISTS parts_for_source ON source_parts(base);
CREATE INDEX IF NOT EXISTS outbox_dispatch ON outbox(
    json_extract(payload,'$.kind'),json_extract(payload,'$.source_store'),asset
);
CREATE TABLE IF NOT EXISTS transcript_prefix(
    base TEXT PRIMARY KEY, hash TEXT NOT NULL, size INTEGER NOT NULL, digest TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS transcript_scans(
    base TEXT PRIMARY KEY, stamp TEXT NOT NULL, hash TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS outbox_rejections(
    asset TEXT PRIMARY KEY,
    hash TEXT NOT NULL,
    at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS lineage_records(
    asset TEXT PRIMARY KEY,
    payload TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS replica(
    asset TEXT PRIMARY KEY,
    payload TEXT
);

CREATE TABLE IF NOT EXISTS meta(
    key TEXT PRIMARY KEY,
    value TEXT
);

CREATE TABLE IF NOT EXISTS coverage(
    session TEXT,
    epoch TEXT,
    key TEXT,
    PRIMARY KEY(session,epoch,key)
);

CREATE TABLE IF NOT EXISTS history_hashes(
    hash TEXT PRIMARY KEY
);

CREATE TABLE IF NOT EXISTS dynamic_targets(
    root TEXT PRIMARY KEY,
    product TEXT
);

CREATE TABLE IF NOT EXISTS file_identity(
    source TEXT,
    path TEXT,
    device INTEGER,
    inode INTEGER,
    PRIMARY KEY(source,path)
);
CREATE INDEX IF NOT EXISTS identity_inode ON file_identity(device,inode);

CREATE TABLE IF NOT EXISTS aliases(
    source TEXT,
    path TEXT,
    refs TEXT,
    status TEXT,
    PRIMARY KEY(source,path)
);

CREATE TABLE IF NOT EXISTS native_proofs(
    session TEXT,
    epoch TEXT,
    source TEXT,
    path TEXT,
    hash TEXT,
    PRIMARY KEY(session,epoch,source,path)
);

CREATE TABLE IF NOT EXISTS recall_sources(
    asset TEXT,
    revision INTEGER,
    payload TEXT,
    PRIMARY KEY(asset,revision)
);

CREATE TABLE IF NOT EXISTS emitted(
    session TEXT,
    marker TEXT,
    keys_json TEXT,
    created REAL,
    PRIMARY KEY(session,marker)
);

-- Additive: which Hub recall trace a delivery receipt belongs to, and the
-- delivery states queued for the worker to report back (identifiers only).
CREATE TABLE IF NOT EXISTS emitted_traces(
    session TEXT,
    marker TEXT,
    trace_id TEXT,
    PRIMARY KEY(session,marker)
);

CREATE TABLE IF NOT EXISTS recall_reports(
    trace_id TEXT,
    asset TEXT,
    revision INTEGER,
    event TEXT,
    created REAL,
    PRIMARY KEY(trace_id,asset,revision,event)
);

-- Additive: digests of what this turn injected, kept until the turn ends so
-- the Stop hook can tell whether the answer used it. Never memory text.
CREATE TABLE IF NOT EXISTS usage_pending(
    session TEXT,
    trace_id TEXT,
    asset TEXT,
    revision INTEGER,
    fingerprint TEXT,
    created REAL,
    PRIMARY KEY(session,trace_id,asset)
);
"""
