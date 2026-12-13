"""Organization-scoped immutable revisions, identity and deterministic full-text recall."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from collections.abc import Callable, Sequence
import sqlite3
import threading

import json
import math
import os
import re
import secrets
import time
import uuid
from pathlib import Path
from .common import digest, source_product, tokens
from .storage import database, HUB_SCHEMA, DB_TIMEOUT
from .models import AssetInput
from .admin_auth import AdminAuth, AdminCredential, WebAdminSession

# The organization's wiki is the product its dreaming pass writes; see dream.py.
DREAM_PRODUCT = "amh"
DREAM_LEASE_SECONDS = 4 * 3600
DREAM_LEASE_MAX = 6 * 3600
DREAM_REQUEST_STALE = DREAM_LEASE_MAX  # a claimed request nobody closed by then is abandoned

if TYPE_CHECKING:
    from .semantic import IndexRefreshResult, SemanticBackend


# Wiki pages name many identifiers and cleared the learned gate on every distractor
# prompt measured on 2026-11-07 (0.75-0.96 against 0.79-0.93 on real questions): their
# bar is this much higher. 0.78 blocked two of the three measured leaks.
WIKI_MARGIN = 0.08


def _retrieval_mode(value: str | None) -> str:
    """ "literal" ranks like grep and injects only what the prompt names; "hybrid" adds
    semantic ranking, BM25 fusion and the learned gate. Literal is the default since
    1.5.4: on the 30 held-out prompts it answered as well (53/8/8 against 50/11/8) at
    lower cost, and it is how Claude Code and Codex search their own memory."""
    mode = (value or "literal").strip().lower()
    if mode not in ("literal", "hybrid"):
        raise ValueError("AMH_NATIVE_RETRIEVAL must be literal or hybrid")
    return mode


def _env_float(name: str) -> float | None:
    value = os.environ.get(name, "").strip()
    if not value:
        return None
    number = float(value)
    if not 0 <= number <= 1:
        raise ValueError(f"{name} must be between 0 and 1")
    return number


# Text of revisions older than the given one; metadata and hashes stay.
SCRUB_REVISIONS = (
    "UPDATE changes SET payload=json_set(json_remove(payload,'$.index_text'),"
    "'$.body','','$.scrubbed',1) "
    "WHERE tenant=? AND json_extract(payload,'$.asset_id')=? "
    "AND json_extract(payload,'$.revision')<? AND json_extract(payload,'$.scrubbed') IS NULL"
)
SCRUB_DONE = "changes_text_scrubbed_v1"
SCRUB_AT = "changes_text_scrub_position"
SCRUB_BATCH = 100
RULE_FIELDS = ("lift", "nav_threshold")
FEISHU_STATE_LIMIT = 1000


def _unit_rate(raw: str | None, default: float) -> float:
    """A share from the environment; anything unusable keeps the default."""
    try:
        value = float(raw) if raw not in (None, "") else default
    except ValueError:
        return default
    return value if 0.0 <= value <= 1.0 else default


CHANGE_KINDS = ("memory", "rule", "skill", "config", "transcript")


class Hub:
    """Single-node authority; each mutation commits assets, changes and FTS together.

    No connection is shared across requests. BEGIN IMMEDIATE serializes identity
    and revision checks with their writes, including simultaneous retries. Multiple
    machines must not independently write copies of this SQLite database.
    """

    def __init__(
        self,
        path: Path,
        *,
        semantic_model: str | None = None,
        semantic_backend: SemanticBackend | None = None,
        semantic_min_score: float | None = None,
        mmr_lambda: float | None = None,
        reranker: Callable[[str, list[dict[str, Any]]], Sequence[float]] | None = None,
        decay: bool | None = None,
        hopfield: bool | None = None,
        hopfield_beta: float = 8.0,
        hopfield_min_score: float = 0.35,
        hook_min_score: float | None = None,
        hook_margin: float | None = None,
        hook_gate: dict[str, Any] | None = None,
        retrieval_mode: str | None = None,
        wiki_margin: float | None = None,
    ) -> None:
        self.path = Path(path)
        # Decay/signals re-rank by default; Hopfield association is opt-in
        # because it scans every indexed vector. Environment pins both.
        self.decay_enabled = (
            os.environ.get("AMH_NATIVE_DECAY", "1") not in ("0", "false", "off")
            if decay is None
            else bool(decay)
        )
        self.hopfield = (
            os.environ.get("AMH_NATIVE_HOPFIELD", "0") in ("1", "true", "on")
            if hopfield is None
            else bool(hopfield)
        )
        if not math.isfinite(hopfield_beta) or hopfield_beta <= 0:
            raise ValueError("hopfield beta must be a positive number")
        self.hopfield_beta = float(hopfield_beta)
        # The attractor already sits inside the retrieved cluster, so association
        # uses a lower floor than direct query similarity. Still an eligibility
        # floor, not a confidence claim.
        if not 0 <= hopfield_min_score <= 1:
            raise ValueError("hopfield floor must be between 0 and 1")
        self.hopfield_min_score = float(hopfield_min_score)
        self.semantic_model = semantic_model or os.environ.get("AMH_NATIVE_SEMANTIC_MODEL")
        self._encoder = semantic_backend
        self._encoder_lock = threading.Lock()
        # An explicit floor wins; otherwise a calibrated model manifest may set
        # it when the model loads, else the historical 0.45.
        self._semantic_floor_explicit = semantic_min_score is not None
        self.semantic_min_score = 0.45 if semantic_min_score is None else semantic_min_score
        if not 0 <= self.semantic_min_score <= 1 or (
            mmr_lambda is not None and not 0 <= mmr_lambda <= 1
        ):
            raise ValueError("semantic threshold and MMR lambda must be between 0 and 1")
        self.mmr_lambda = mmr_lambda
        self.reranker = reranker
        # Prompt-time relevance gate; the model manifest supplies calibrated
        # defaults, explicit settings or the environment override them.
        self.hook_min_score = (
            hook_min_score
            if hook_min_score is not None
            else _env_float("AMH_NATIVE_HOOK_MIN_SCORE")
        )
        self.hook_margin = (
            hook_margin if hook_margin is not None else _env_float("AMH_NATIVE_HOOK_MARGIN")
        )
        # Learned prompt-time relevance (relevance.GateModel): an explicit model,
        # else AMH_NATIVE_HOOK_GATE (a JSON file), else the model manifest.
        self._gate_source = hook_gate
        self._gate: Any = None
        self._gate_error: str | None = None
        # Calibration mode: the gate scores and keeps every candidate it judges.
        self.gate_collect = False
        self._stale_checked: tuple[float, bool] = (-1e9, False)
        # Screening verdicts by content hash: the cockpit reads every memory.
        self._screened: dict[str, list[str]] = {}
        # Without semantic ranking there is no relevance gate: prompt-time
        # recall then injects only a literal identifier match from the prompt
        # (AMH_NATIVE_HOOK_LEXICAL_GUARD=0 restores plain keyword injection).
        self.hook_lexical_guard = os.environ.get("AMH_NATIVE_HOOK_LEXICAL_GUARD", "1") != "0"
        # How recall ranks (see _retrieval_mode). The semantic index keeps being
        # maintained in literal mode so switching back is immediate.
        self.retrieval_mode = _retrieval_mode(
            retrieval_mode or os.environ.get("AMH_NATIVE_RETRIEVAL")
        )
        margin = wiki_margin if wiki_margin is not None else _env_float("AMH_NATIVE_WIKI_MARGIN")
        self.wiki_margin = WIKI_MARGIN if margin is None else margin
        self.self_feedback_rate = _unit_rate(os.environ.get("AMH_NATIVE_SELF_FEEDBACK_RATE"), 0.2)
        # Generic-prompt bank vectors per model version, and each indexed
        # revision's background similarity to them (relevance.doc_bg).
        self._bank: dict[str, Any] = {}
        self._background: dict[str, dict[tuple[str, int, str, str], float]] = {}
        # Gates an organization's own usage feedback promoted (autotune.py),
        # re-read at most every minute so a promotion or rollback made by
        # another process takes effect without a restart.
        self._tenant_gates: dict[str, tuple[float, Any]] = {}
        self.autotune_lock = threading.Lock()
        self.semantic_state: dict[str, Any] = {
            "state": "off" if not self.semantic_model else "loading"
        }
        # Parsed window vectors per (tenant, asset, revision, content hash):
        # a query must not re-read and re-parse the whole index from SQLite.
        self._vectors: dict[str, dict[tuple[str, int, str, str], Any]] = {}
        self._catalogs: dict[tuple[str, str], tuple[int, list[str]]] = {}
        self._insights_refreshed: dict[str, float] = {}
        with database(self.path) as db:
            db.executescript(HUB_SCHEMA)

    @property
    def tenant(self) -> str:
        """Organization scope for enterprise logins.

        Resolved per call so the operator page's setting applies without a
        restart, and so an environment pin still wins. Invitations carry their
        own tenant and are unaffected.
        """
        pinned = os.environ.get("FEISHU_TENANT", "").strip()
        return (pinned or self.setting("feishu_tenant") or "linkcrux")[:128]

    def ready(self) -> None:
        """Probe schema/index access and writer-lock acquisition within 100ms of waits.

        This is a readiness signal, not a full disk-integrity or capacity check.
        Never initialize missing tables here: an empty replacement DB is not ready.
        """
        timeout = DB_TIMEOUT.set(0.1)
        try:
            with database(self.path, create=False) as db:
                db.execute("BEGIN IMMEDIATE")
                for table in (
                    "members",
                    "runtime_invites",
                    "devices",
                    "assets",
                    "changes",
                    "search_index",
                ):
                    db.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone()
                db.rollback()
        finally:
            DB_TIMEOUT.reset(timeout)

    def provision(self, name: str, device_name: str, *, tenant: str = "") -> dict[str, Any]:
        """Create or reuse a member by exact name and issue one device.

        There is no invitation secret: a member is identified by their Feishu
        account in normal use, and this exists for the host operator to recover
        someone. Only one unlinked member with that name is reused, so two
        colleagues who share a display name stay separate people.

        ``tenant`` is for isolation tests and host-side recovery of a member in
        another scope; it never comes from a request.
        """
        if not name.strip() or len(name) > 160 or not device_name.strip():
            raise ValueError("member and device name required")
        with database(self.path) as db:
            db.execute("BEGIN IMMEDIATE")
            tenant = (tenant.strip() or self.tenant)[:128]
            candidates = db.execute(
                "SELECT id FROM members WHERE tenant=? AND name=? AND id NOT IN "
                "(SELECT member FROM feishu_members)",
                (tenant, name),
            ).fetchall()
            if len(candidates) == 1:
                member = candidates[0]["id"]
            else:
                member = "mem_" + uuid.uuid4().hex
                db.execute("INSERT INTO members VALUES(?,?,?)", (member, tenant, name))
            device, token = "dev_" + uuid.uuid4().hex, secrets.token_urlsafe(32)
            db.execute(
                "INSERT INTO devices VALUES(?,?,?,?,0)",
                (device, member, digest(token), device_name),
            )
            return dict(
                tenant_id=tenant,
                member_id=member,
                member_name=name,
                device_id=device,
                token=token,
            )

    # ---- operator surface -------------------------------------------------
    # The admin credential is minted locally on the Hub host (never over HTTP)
    # and stored only as a digest. It is deliberately separate from device
    # tokens: revoking a device must never grant or remove operator access.

    def admin_create(self, label: str) -> str:
        """Create one operator credential and return it once."""
        if not label.strip() or len(label) > 80:
            raise ValueError("admin label required")
        token = secrets.token_urlsafe(32)
        with database(self.path) as db:
            db.execute("INSERT INTO admins VALUES(?,?,?,0)", (digest(token), label, time.time()))
        return token

    def _admin(self, db: sqlite3.Connection, token: AdminCredential) -> None:
        if isinstance(token, WebAdminSession):
            AdminAuth(self).resolve(db, token.token)
            return
        row = db.execute(
            "SELECT 1 FROM admins WHERE hash=? AND revoked=0", (digest(token),)
        ).fetchone()
        if row is None:
            raise PermissionError("operator credential invalid or revoked")

    def admin_overview(self, token: AdminCredential) -> dict[str, Any]:
        """Members, devices and pending invitations; never includes any secret."""
        with database(self.path) as db:
            self._admin(db, token)
            members = [
                dict(row)
                for row in db.execute(
                    "SELECT m.id,m.name,m.tenant,"
                    "(SELECT count(*) FROM devices d WHERE d.member=m.id AND d.revoked=0) devices,"
                    "(SELECT count(*) FROM assets a WHERE a.tenant=m.tenant "
                    "AND json_extract(a.payload,'$.producer_member_id')=m.id) assets "
                    "FROM members m ORDER BY m.name"
                )
            ]
            devices = [
                dict(row)
                for row in db.execute(
                    "SELECT d.id,d.name,d.revoked,d.member,m.name member_name "
                    "FROM devices d LEFT JOIN members m ON m.id=d.member ORDER BY d.name"
                )
            ]
            settings = {
                row["key"]: row["value"]
                for row in db.execute(
                    "SELECT key,value FROM settings WHERE key IN "
                    "('feishu_app_id','amh_hub_public_url','feishu_tenant','feishu_tenant_key',"
                    "'dream_devices')"
                )
            }
        return {"members": members, "devices": devices, "settings": settings}

    def admin_dashboard(self, token: AdminCredential, *, days: int = 30) -> dict[str, Any]:
        """Aggregates for the operator dashboard; counts and metadata only, never memory text.

        Every number here is derived from what devices actually uploaded, so a
        member who joins and shares nothing correctly shows zero rather than
        being counted as active.
        """
        days = max(1, min(int(days), 365))
        now = time.time()
        cutoff = now - days * 86400
        with database(self.path) as db:
            self._admin(db, token)
            # Scope to this Hub's tenant: the dashboard belongs to one
            # organization, and an unfiltered read pulled every row in the
            # database into memory on each page load.
            scope = self.tenant
            members = {
                r["id"]: dict(r)
                for r in db.execute("SELECT * FROM members WHERE tenant=?", (scope,))
            }
            devices = [
                dict(r)
                for r in db.execute(
                    "SELECT d.* FROM devices d JOIN members m ON m.id=d.member WHERE m.tenant=?",
                    (scope,),
                )
            ]
            rows = db.execute("SELECT payload FROM assets WHERE tenant=?", (scope,)).fetchall()
        assets = []
        for row in rows:
            try:
                assets.append(json.loads(row["payload"]))
            except (TypeError, ValueError):
                continue
        live = [a for a in assets if not a.get("deleted")]

        def bucket() -> dict[str, Any]:
            return {
                "assets": 0,
                "bytes": 0,
                "revisions": 0,
                "products": {},
                "kinds": {},
                "last": 0.0,
            }

        by_member: dict[str, dict[str, Any]] = {}
        by_device: dict[str, dict[str, Any]] = {}
        by_product: dict[str, dict[str, Any]] = {}
        by_kind: dict[str, int] = {}
        by_day: dict[str, dict[str, int]] = {}
        by_hour = [0] * 24
        projects: dict[str, int] = {}

        for a in live:
            producer = a.get("producer_member_id") or ""
            device = a.get("source_device_id") or ""
            product = a.get("product") or "unknown"
            kind = a.get("kind") or "memory"
            observed = float(a.get("observed_at") or 0)
            size = len((a.get("body") or "").encode())

            def add(store: dict[str, Any], key: str, label: str) -> None:
                item = store.setdefault(key, bucket())
                item["label"] = label
                item["assets"] += 1
                item["bytes"] += size
                item["revisions"] += max(1, int(a.get("revision") or 1))
                item["products"][product] = item["products"].get(product, 0) + 1
                item["kinds"][kind] = item["kinds"].get(kind, 0) + 1
                item["last"] = max(item["last"], observed)

            add(by_member, producer, (members.get(producer) or {}).get("name") or "未知来源")
            add(by_device, device, next((d["name"] for d in devices if d["id"] == device), device))
            add(by_product, product, product)

            by_kind[kind] = by_kind.get(kind, 0) + 1
            project = (a.get("project") or "").strip()
            if project:
                projects[project] = projects.get(project, 0) + 1
            if observed >= cutoff:
                day = time.strftime("%Y-%m-%d", time.localtime(observed))
                entry = by_day.setdefault(day, {"assets": 0, "bytes": 0})
                entry["assets"] += 1
                entry["bytes"] += size
            if observed:
                by_hour[time.localtime(observed).tm_hour] += 1

        def ranked(store: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
            out = []
            for key, item in store.items():
                out.append(
                    {
                        "key": key,
                        "label": item.get("label") or key or "未知",
                        "assets": item["assets"],
                        "bytes": item["bytes"],
                        "revisions": item["revisions"],
                        "products": item["products"],
                        "kinds": item["kinds"],
                        "last": item["last"],
                    }
                )
            out.sort(key=lambda r: (-r["assets"], -r["bytes"], r["label"]))
            return out

        day_series = []
        for offset in range(days - 1, -1, -1):
            day = time.strftime("%Y-%m-%d", time.localtime(now - offset * 86400))
            entry = by_day.get(day, {"assets": 0, "bytes": 0})
            day_series.append({"day": day, "assets": entry["assets"], "bytes": entry["bytes"]})

        active_devices = [d for d in devices if not d.get("revoked")]
        return {
            "generated_at": now,
            "window_days": days,
            "totals": {
                "members": len(members),
                "devices": len(devices),
                "active_devices": len(active_devices),
                "assets": len(live),
                "revisions": sum(max(1, int(a.get("revision") or 1)) for a in live),
                "bytes": sum(len((a.get("body") or "").encode()) for a in live),
                "projects": len(projects),
                "in_window": sum(e["assets"] for e in day_series),
                "last_upload": max((float(a.get("observed_at") or 0) for a in live), default=0),
            },
            "by_member": ranked(by_member),
            "by_device": ranked(by_device),
            "by_product": ranked(by_product),
            "by_kind": sorted(
                ({"kind": k, "assets": v} for k, v in by_kind.items()),
                key=lambda r: -r["assets"],
            ),
            "by_day": day_series,
            "by_hour": by_hour,
            "top_projects": [
                {"project": k, "assets": v}
                for k, v in sorted(projects.items(), key=lambda item: -item[1])[:10]
            ],
            "devices": [
                {
                    "id": d["id"],
                    "name": d["name"],
                    "member": (members.get(d["member"]) or {}).get("name") or d["member"],
                    "revoked": bool(d["revoked"]),
                }
                for d in devices
            ],
        }

    def admin_device(self, token: str, name: str, device_name: str) -> dict[str, Any]:
        """Issue a device for a named member; the only way in is a Feishu account.

        Exists for the host operator to recover a member whose Feishu login is
        unavailable, not as a general onboarding path.
        """
        with database(self.path) as db:
            self._admin(db, token)
            row = db.execute("SELECT tenant FROM members WHERE name=? LIMIT 2", (name,)).fetchall()
        # Recover in the member's own tenant; defaulting to this Hub's tenant
        # silently created a second, empty identity under the same name.
        tenant = row[0]["tenant"] if len(row) == 1 else ""
        return self.provision(name, device_name, tenant=tenant)

    def admin_revoke(self, token: AdminCredential, device_id: str) -> None:
        with database(self.path) as db:
            db.execute("BEGIN IMMEDIATE")
            self._admin(db, token)
            db.execute("UPDATE devices SET revoked=1 WHERE id=?", (device_id,))

    def admin_setting(self, token: AdminCredential, key: str, value: str) -> None:
        """Store deployment settings; an empty value clears the key."""
        allowed = {
            "feishu_app_id",
            "amh_hub_public_url",
            "feishu_tenant",
            "feishu_tenant_key",
            "recall_query_preview",
            "dream_devices",
        }
        if key not in allowed:
            raise ValueError("unknown setting")
        if key == "recall_query_preview":
            # Retrieval compares this value literally. Accept the two documented
            # states in any case, or empty to clear; a typo such as "Off" must
            # not silently keep recording prompt previews.
            value = value.strip().lower()
            if value not in ("", "on", "off"):
                raise ValueError("recall_query_preview must be on or off")
        with database(self.path) as db:
            db.execute("BEGIN IMMEDIATE")
            self._admin(db, token)
            if key == "dream_devices":
                # The devices allowed to run the organization's dreaming pass and
                # publish its wiki: each must be a known, live device. Empty means
                # nobody, which is where a fresh Hub starts.
                wanted = sorted({part for part in re.split(r"[\s,]+", value) if part})
                for device in wanted:
                    if not db.execute(
                        "SELECT 1 FROM devices WHERE id=? AND revoked=0", (device,)
                    ).fetchone():
                        raise ValueError("unknown device")
                value = ",".join(wanted)
            if value:
                db.execute("INSERT OR REPLACE INTO settings VALUES(?,?)", (key, value))
            else:
                db.execute("DELETE FROM settings WHERE key=?", (key,))

    @staticmethod
    def _dream_devices(db: sqlite3.Connection) -> set[str]:
        row = db.execute("SELECT value FROM settings WHERE key='dream_devices'").fetchone()
        return {part for part in re.split(r"[\s,]+", row["value"]) if part} if row else set()

    def dream_lease(
        self, token: str, *, action: str = "status", ttl_seconds: int = DREAM_LEASE_SECONDS
    ) -> dict[str, Any]:
        """Hold, check or give back the organization's dreaming lease.

        The organization dreams in one place. Only a device an administrator listed
        in ``dream_devices`` may hold the lease, one device at a time; holding it
        again renews it. The lease expires on its own, so a pass that died does not
        block the next night. ``status`` and ``release`` never refuse.
        """
        from .knowledge import KnowledgeConflict

        ttl = max(60, min(int(ttl_seconds), DREAM_LEASE_MAX))
        with database(self.path) as db:
            db.execute("BEGIN IMMEDIATE")
            who = self._identity(db, token)
            designated = who["device_id"] in self._dream_devices(db)
            now = time.time()
            db.execute(
                "DELETE FROM dream_leases WHERE tenant=? AND expires<=?", (who["tenant"], now)
            )
            row = db.execute(
                "SELECT device,acquired,expires FROM dream_leases WHERE tenant=?",
                (who["tenant"],),
            ).fetchone()
            holder = row["device"] if row else None
            expires = row["expires"] if row else None
            if action == "acquire":
                if not designated:
                    raise KnowledgeConflict("dream_not_designated")
                if holder not in (None, who["device_id"]):
                    raise KnowledgeConflict("dream_lease_held")
                expires = now + ttl
                db.execute(
                    "INSERT OR REPLACE INTO dream_leases VALUES(?,?,?,?)",
                    (who["tenant"], who["device_id"], row["acquired"] if row else now, expires),
                )
                holder = who["device_id"]
            elif action == "release":
                if holder == who["device_id"]:
                    db.execute("DELETE FROM dream_leases WHERE tenant=?", (who["tenant"],))
                    holder, expires = None, None
            elif action != "status":
                raise ValueError("unknown lease action")
            name = None
            if holder is not None:
                found = db.execute("SELECT name FROM devices WHERE id=?", (holder,)).fetchone()
                name = found["name"] if found else holder
        return {
            "designated": designated,
            "mine": holder == who["device_id"],
            "holder": name,
            "expires": expires,
        }

    # --- 「现在做梦」: an administrator's standing request for a pass ------------------

    def _operator_name(self, db: sqlite3.Connection, token: AdminCredential) -> str:
        if isinstance(token, WebAdminSession):
            return str(AdminAuth(self).resolve(db, token.token).get("name") or "")
        row = db.execute("SELECT label FROM admins WHERE hash=?", (digest(token),)).fetchone()
        return str(row["label"]) if row else ""

    def _dream_status(self, db: sqlite3.Connection) -> dict[str, Any]:
        now = time.time()
        names = {row["id"]: row["name"] for row in db.execute("SELECT id,name FROM devices")}
        devices = [{"id": d, "name": names.get(d, d)} for d in sorted(self._dream_devices(db))]
        lease = db.execute(
            "SELECT device,acquired,expires FROM dream_leases WHERE tenant=? AND expires>?",
            (self.tenant, now),
        ).fetchone()
        running = (
            {
                "device": names.get(lease["device"], lease["device"]),
                "since": lease["acquired"],
                "expires": lease["expires"],
            }
            if lease
            else None
        )
        row = db.execute("SELECT * FROM dream_requests WHERE tenant=?", (self.tenant,)).fetchone()
        request = None
        if row:
            request = {
                "requested": row["requested"],
                "requested_by": row["requested_by"],
                "device": names.get(row["device"], row["device"]) if row["device"] else None,
                "claimed": row["claimed"],
                "finished": row["finished"],
                "outcome": row["outcome"],
                "message": row["message"],
                "pending": row["finished"] is None,
            }
        return {"devices": devices, "running": running, "request": request}

    def admin_dream_status(self, token: AdminCredential) -> dict[str, Any]:
        """Designated devices, a pass running now and the last request; no memory text."""
        with database(self.path) as db:
            self._admin(db, token)
            return self._dream_status(db)

    @staticmethod
    def _request_open(row: sqlite3.Row | None, now: float) -> bool:
        """An unfinished request whose claim, if any, has not gone stale."""
        return (
            row is not None
            and row["finished"] is None
            and (row["claimed"] is None or row["claimed"] > now - DREAM_REQUEST_STALE)
        )

    def admin_dream_request(self, token: AdminCredential) -> dict[str, Any]:
        """「现在做梦」: ask the designated device for one publishing pass.

        One request stands at a time; asking again while it is open returns it
        unchanged. Nothing is requested while no device is designated, since
        nobody could pick it up.
        """
        with database(self.path) as db:
            db.execute("BEGIN IMMEDIATE")
            self._admin(db, token)
            if not self._dream_devices(db):
                raise ValueError("no dream device")
            now = time.time()
            row = db.execute(
                "SELECT * FROM dream_requests WHERE tenant=?", (self.tenant,)
            ).fetchone()
            if not self._request_open(row, now):
                db.execute(
                    "INSERT OR REPLACE INTO dream_requests VALUES(?,?,?,NULL,NULL,NULL,'','')",
                    (self.tenant, now, self._operator_name(db, token)[:80]),
                )
            return self._dream_status(db)

    def dream_request(
        self, token: str, *, action: str = "poll", outcome: str = "", message: str = ""
    ) -> dict[str, Any]:
        """A device asks after, claims or closes the administrator's request.

        ``poll`` never refuses: it says whether a request waits for this device. Only
        a designated device may ``claim`` one, and only the device that claimed it may
        ``finish`` it. A claim left open for DREAM_REQUEST_STALE seconds is abandoned
        and another designated device may take it.
        """
        from .knowledge import KnowledgeConflict

        with database(self.path) as db:
            db.execute("BEGIN IMMEDIATE")
            who = self._identity(db, token)
            designated = who["device_id"] in self._dream_devices(db)
            now = time.time()
            row = db.execute(
                "SELECT * FROM dream_requests WHERE tenant=?", (who["tenant"],)
            ).fetchone()
            unfinished = row is not None and row["finished"] is None
            mine = unfinished and row["device"] == who["device_id"]
            free = unfinished and (
                row["claimed"] is None or row["claimed"] <= now - DREAM_REQUEST_STALE
            )
            answer: dict[str, Any] = {
                "designated": designated,
                "pending": False,
                "requested": None,
            }
            if action == "poll":
                if designated and (mine or free):
                    answer.update({"pending": True, "requested": row["requested"]})
                return answer
            if action == "claim":
                if not designated:
                    raise KnowledgeConflict("dream_not_designated")
                if not unfinished:
                    raise KnowledgeConflict("dream_no_request")
                if not (mine or free):
                    raise KnowledgeConflict("dream_request_taken")
                db.execute(
                    "UPDATE dream_requests SET device=?,claimed=? WHERE tenant=?",
                    (who["device_id"], row["claimed"] if mine else now, who["tenant"]),
                )
                answer.update({"pending": True, "requested": row["requested"]})
                return answer
            if action == "finish":
                if not mine:
                    raise KnowledgeConflict(
                        "dream_request_taken" if unfinished else "dream_no_request"
                    )
                db.execute(
                    "UPDATE dream_requests SET finished=?,outcome=?,message=? WHERE tenant=?",
                    (now, outcome[:40], message[:200], who["tenant"]),
                )
                answer.update({"requested": row["requested"], "finished": now})
                return answer
            raise ValueError("unknown request action")

    def admin_secret_set(self, token: AdminCredential, app_secret: str) -> None:
        """Store the application secret separately so it is never read back by the page."""
        if not app_secret.strip():
            raise ValueError("app secret required")
        with database(self.path) as db:
            db.execute("BEGIN IMMEDIATE")
            self._admin(db, token)
            db.execute(
                "INSERT OR REPLACE INTO settings VALUES('feishu_app_secret',?)", (app_secret,)
            )

    def setting(self, key: str) -> str:
        """Read one deployment setting; used by login when environment variables are absent."""
        with database(self.path) as db:
            row = db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return str(row["value"]) if row else ""

    def enroll(self, ticket: str, device_name: str) -> dict[str, Any]:
        """Consume a runtime pairing ticket and issue one device identity.

        Only same-member runtime pairing remains: joining the organization goes
        through Feishu login, so no reusable member invitation secret exists to
        forward, leak or brute-force.
        """
        with database(self.path) as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT m.*,i.used,i.expires FROM runtime_invites i "
                "JOIN members m ON m.id=i.member "
                "JOIN devices d ON d.id=i.sponsor_device AND d.member=m.id "
                "WHERE i.hash=? AND d.revoked=0",
                (digest(ticket),),
            ).fetchone()
            if row is None or row["used"] or row["expires"] < time.time():
                raise ValueError("pairing ticket invalid, expired or used")
            db.execute("UPDATE runtime_invites SET used=1 WHERE hash=?", (digest(ticket),))
            device, token = "dev_" + uuid.uuid4().hex, secrets.token_urlsafe(32)
            db.execute(
                "INSERT INTO devices VALUES(?,?,?,?,0)",
                (device, row["id"], digest(token), device_name),
            )
            return dict(
                tenant_id=row["tenant"],
                member_id=row["id"],
                member_name=row["name"],
                device_id=device,
                token=token,
            )

    def feishu_begin(self, port: int) -> str:
        """Issue a one-use state bound to the caller's loopback port.

        The port is what the browser will be sent back to, so it is stored
        server-side; a caller cannot substitute a foreign redirect target.
        """
        if not 1 <= port <= 65535:
            raise ValueError("loopback port required")
        state = secrets.token_urlsafe(32)
        with database(self.path) as db:
            # This endpoint is unauthenticated; drop dead rows on the way in so
            # abandoned logins cannot grow the table for free.
            db.execute("DELETE FROM feishu_states WHERE expires<?", (time.time(),))
            db.execute(
                "INSERT INTO feishu_states VALUES(?,?,?,0)",
                (digest(state), port, time.time() + 300),
            )
            # A bounded public queue: flooding it costs the attacker, not the Hub.
            db.execute(
                "DELETE FROM feishu_states WHERE hash NOT IN "
                "(SELECT hash FROM feishu_states ORDER BY expires DESC LIMIT ?)",
                (FEISHU_STATE_LIMIT,),
            )
        return state

    def feishu_check(self, state: str) -> None:
        """Reject an unknown or expired state before any outbound call is made.

        The callback is public; without this, anyone could drive the Hub to
        spend Feishu's rate limit by posting invented states. Consumption stays
        in ``feishu_complete`` so a failed code exchange does not burn a state
        that a retry could still use.
        """
        with database(self.path) as db:
            row = db.execute(
                "SELECT used,expires FROM feishu_states WHERE hash=?", (digest(state),)
            ).fetchone()
        if row is None or row["used"] or row["expires"] < time.time():
            raise ValueError("login state invalid, expired or used")

    def prepare_legacy_provider(self, app_id: str) -> bool:
        """Pin the trusted deployment's existing provider, never a browser value.

        Upgraded instances already have authenticated open_id mappings but older
        versions omitted their namespace. Pinning the configured application
        allows those same accounts to prove their tenant at their next normal
        login, without requesting extra enterprise-directory permissions.
        """
        if not app_id:
            return False
        with database(self.path) as db:
            db.execute("BEGIN IMMEDIATE")
            if not db.execute("SELECT 1 FROM feishu_members LIMIT 1").fetchone():
                return False
            row = db.execute(
                "SELECT value FROM settings WHERE key='legacy-feishu-app-id'"
            ).fetchone()
            if row is None:
                scoped = db.execute(
                    "SELECT value FROM settings WHERE key='legacy-feishu-scope'"
                ).fetchone()
                expected = json.loads(scoped["value"])[0] if scoped else app_id
                db.execute("INSERT INTO settings VALUES('legacy-feishu-app-id',?)", (expected,))
            else:
                expected = row["value"]
            return expected == app_id

    def feishu_accept_tenant(
        self,
        tenant_key: str,
        allowlist: frozenset[str],
        *,
        app_id: str = "",
        verified_identity: dict[str, str] | None = None,
    ) -> bool:
        """Accept configured tenants, or let an already-known account prove its tenant.

        The identity must come from Feishu's authenticated user_info exchange.
        An unknown first visitor, a display-name match, or another application
        cannot establish the enterprise boundary during a legacy upgrade.
        """
        key = (tenant_key or "").strip()
        if not key:
            return False
        if allowlist and key not in allowlist:
            return False
        tenant = self.tenant
        with database(self.path) as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT value FROM settings WHERE key='feishu_tenant_key'").fetchone()
            if row is not None:
                return bool(allowlist) or row["value"] == key
            provider = db.execute(
                "SELECT value FROM settings WHERE key='legacy-feishu-app-id'"
            ).fetchone()
            if (
                not verified_identity
                or verified_identity.get("tenant_key") != key
                or not provider
                or provider["value"] != app_id
            ):
                return bool(allowlist)
            known = db.execute(
                "SELECT 1 FROM feishu_members f JOIN members m ON m.id=f.member WHERE f.open_id=? AND m.tenant=?",
                (verified_identity.get("open_id", ""), tenant),
            ).fetchone()
            if not known:
                return bool(allowlist)
            db.execute("INSERT INTO settings VALUES('feishu_tenant_key',?)", (key,))
            return True

    def scope_legacy_feishu(self, app_id: str, tenant_key: str) -> int:
        """Explicit host-admin migration of 1.3.1 mappings; preserve member/device IDs.

        The operator must verify the old deployment's App ID and enterprise key.
        This does not guess ownership from a person's name or bind a new account.
        Re-running the same migration is safe; changing its scope is rejected.
        """
        if not app_id.strip() or not tenant_key.strip():
            raise ValueError("verified app ID and tenant key required")
        scope = json.dumps([app_id, tenant_key])
        with database(self.path) as db:
            db.execute("BEGIN IMMEDIATE")
            done = db.execute(
                "SELECT value FROM settings WHERE key='legacy-feishu-scope'"
            ).fetchone()
            if done and done["value"] != scope:
                raise ValueError("legacy identities already scoped to another provider")
            pinned = db.execute(
                "SELECT value FROM settings WHERE key='feishu_tenant_key'"
            ).fetchone()
            if pinned and pinned["value"] != tenant_key:
                raise ValueError("tenant key differs from the existing deployment")
            rows = db.execute("SELECT open_id,member FROM feishu_members").fetchall()
            for row in rows:
                old = db.execute(
                    "SELECT member FROM feishu_accounts WHERE app_id=? AND tenant_key=? AND open_id=?",
                    (app_id, tenant_key, row["open_id"]),
                ).fetchone()
                if old and old["member"] != row["member"]:
                    raise ValueError("identity migration conflict")
                db.execute(
                    "INSERT OR IGNORE INTO feishu_accounts VALUES(?,?,?,?)",
                    (app_id, tenant_key, row["open_id"], row["member"]),
                )
            provider = db.execute(
                "SELECT value FROM settings WHERE key='legacy-feishu-app-id'"
            ).fetchone()
            if provider and provider["value"] != app_id:
                raise ValueError("legacy provider differs from the trusted deployment")
            db.execute(
                "INSERT OR REPLACE INTO settings VALUES('legacy-feishu-app-id',?)", (app_id,)
            )
            db.execute("INSERT OR REPLACE INTO settings VALUES('legacy-feishu-scope',?)", (scope,))
            db.execute(
                "INSERT OR REPLACE INTO settings VALUES('feishu_tenant_key',?)", (tenant_key,)
            )
            return len(rows)

    def feishu_complete(
        self, state: str, identity: dict[str, str], *, app_id: str
    ) -> tuple[int, str]:
        """Consume a login state and bind only a scoped, verified provider identity.

        A display name is presentation data. Even a unique same-name legacy
        member is not evidence of ownership. Legacy provider mappings require an
        explicit host-admin migration before the original account can sign in.
        """
        if not app_id or not identity.get("tenant_key") or not identity.get("open_id"):
            raise ValueError("scoped provider identity required")
        with database(self.path) as db:
            db.execute("BEGIN IMMEDIATE")
            now = time.time()
            # Expired rows are unusable anyway; dropping them keeps the table
            # bounded on a public endpoint that anyone can start a login on.
            db.execute("DELETE FROM feishu_states WHERE expires<?", (now,))
            db.execute("DELETE FROM feishu_tickets WHERE expires<?", (now,))
            row = db.execute(
                "SELECT port,used,expires FROM feishu_states WHERE hash=?", (digest(state),)
            ).fetchone()
            if row is None or row["used"] or row["expires"] < now:
                raise ValueError("login state invalid, expired or used")
            db.execute("UPDATE feishu_states SET used=1 WHERE hash=?", (digest(state),))
            port = int(row["port"])
            open_id = identity["open_id"]
            scope = (app_id, identity["tenant_key"], open_id)
            linked = db.execute(
                "SELECT member FROM feishu_accounts WHERE app_id=? AND tenant_key=? AND open_id=?",
                scope,
            ).fetchone()
            if linked is None:
                legacy = db.execute(
                    "SELECT f.member,m.tenant FROM feishu_members f JOIN members m ON m.id=f.member WHERE f.open_id=?",
                    (open_id,),
                ).fetchone()
                provider = db.execute(
                    "SELECT value FROM settings WHERE key='legacy-feishu-app-id'"
                ).fetchone()
                tenant_pin = db.execute(
                    "SELECT value FROM settings WHERE key='feishu_tenant_key'"
                ).fetchone()
                if legacy and provider is None:
                    raise ValueError("legacy Feishu identity requires administrator migration")
                if (
                    legacy
                    and provider["value"] == app_id
                    and tenant_pin
                    and tenant_pin["value"] == identity["tenant_key"]
                ):
                    if legacy["tenant"] != self.tenant:
                        raise ValueError("legacy identity belongs to another organization")
                    member = legacy["member"]
                    db.execute("UPDATE members SET name=? WHERE id=?", (identity["name"], member))
                else:
                    member = "mem_" + uuid.uuid4().hex
                    db.execute(
                        "INSERT INTO members VALUES(?,?,?)", (member, self.tenant, identity["name"])
                    )
                db.execute("INSERT INTO feishu_accounts VALUES(?,?,?,?)", (*scope, member))
            else:
                member = linked["member"]
                db.execute("UPDATE members SET name=? WHERE id=?", (identity["name"], member))
            ticket = secrets.token_urlsafe(32)
            db.execute(
                "INSERT INTO feishu_tickets VALUES(?,?,?,0)",
                (digest(ticket), member, time.time() + 120),
            )
        return port, ticket

    def feishu_redeem(self, ticket: str, device_name: str) -> dict[str, Any]:
        """Exchange a loopback ticket for a device credential, once."""
        with database(self.path) as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT t.member,t.used,t.expires,m.tenant,m.name FROM feishu_tickets t "
                "JOIN members m ON m.id=t.member WHERE t.hash=?",
                (digest(ticket),),
            ).fetchone()
            if row is None or row["used"] or row["expires"] < time.time():
                raise ValueError("login ticket invalid, expired or used")
            db.execute("UPDATE feishu_tickets SET used=1 WHERE hash=?", (digest(ticket),))
            device, token = "dev_" + uuid.uuid4().hex, secrets.token_urlsafe(32)
            db.execute(
                "INSERT INTO devices VALUES(?,?,?,?,0)",
                (device, row["member"], digest(token), device_name),
            )
            return dict(
                tenant_id=row["tenant"],
                member_id=row["member"],
                member_name=row["name"],
                device_id=device,
                token=token,
            )

    def runtime_invite(self, token: str, *, ttl_seconds: int = 900) -> dict[str, Any]:
        """Pair another runtime for this member only, with a bounded one-use ticket.

        The plugin never receives the host device's reusable credential. Revoking
        the sponsor invalidates outstanding tickets; enrolled runtimes become
        independent devices that administrators can revoke separately.
        """
        from .common import PAIRING_MAX_TTL

        if type(ttl_seconds) is not int or not 60 <= ttl_seconds <= PAIRING_MAX_TTL:
            raise ValueError("pairing lifetime must be 60 seconds to 7 days")
        invite = secrets.token_urlsafe(32)
        expires = time.time() + ttl_seconds
        with database(self.path) as db:
            db.execute("BEGIN IMMEDIATE")
            who = self._identity(db, token)
            # Expired invitations can never be redeemed; drop them here instead
            # of letting the table grow by one row per pairing attempt forever.
            db.execute("DELETE FROM runtime_invites WHERE expires<?", (time.time(),))
            db.execute(
                "INSERT INTO runtime_invites VALUES(?,?,?,?,0)",
                (digest(invite), who["member_id"], who["device_id"], expires),
            )
        return {
            "invite": invite,
            "expires_at": expires,
            "tenant_id": who["tenant"],
            "member_id": who["member_id"],
        }

    @staticmethod
    def _identity(db: sqlite3.Connection, token: str) -> dict[str, Any]:
        row = db.execute(
            "SELECT d.id device_id,m.id member_id,m.name,m.tenant FROM devices d JOIN members m ON m.id=d.member WHERE d.token_hash=? AND d.revoked=0",
            (digest(token),),
        ).fetchone()
        if row is None:
            raise PermissionError("device credential invalid or revoked")
        return dict(row)

    def identity(self, token: str) -> dict[str, Any]:
        """Validate the device token against current revocation/member state on every call."""
        with database(self.path) as db:
            return self._identity(db, token)

    def revoke(self, device_id: str) -> None:
        """Disable future device requests; previously delivered knowledge cannot be remotely erased."""
        with database(self.path) as db:
            db.execute("UPDATE devices SET revoked=1 WHERE id=?", (device_id,))

    def reuse_transcript(self, token: str, value: dict[str, Any]) -> dict[str, Any]:
        """Never accept content from another owner, asset, or version.

        A race with a normal update is checked again by put's compare-and-swap.
        A lost ACK replays idempotently using the normal content hash.
        """
        from .models import TranscriptReference
        from .transcript import reference

        request = TranscriptReference.model_validate(value)
        item = request.model_dump(exclude={"reuse"})
        with database(self.path) as db:
            who = self._identity(db, token)
            row = db.execute(
                "SELECT payload FROM assets WHERE tenant=? AND owner_device=? AND id=?",
                (who["tenant"], who["device_id"], request.asset_id),
            ).fetchone()
        if not row:
            raise ValueError("transcript part unavailable")
        old = json.loads(row["payload"])
        if (
            old.get("deleted")
            or old.get("kind") != "transcript"
            or not request.document_id
            or request.base_revision < 1
            or any(
                old.get(k) != item[k]
                for k in ("source_store", "document_id", "part_index", "path", "encoding")
            )
            or reference(old)["_reuse"] != request.reuse
        ):
            raise ValueError("transcript part unavailable")
        item.update(body=old["body"], index_text=old.get("index_text"))
        return {"revision": self.put(token, item)["revision"]}

    def put(self, token: str, value: dict[str, Any]) -> dict[str, Any]:
        """Commit one source-owned revision or return an already-committed replay.

        Identity is server-derived. The equality check precedes base-revision
        validation so a lost success response can be retried without a new event.
        """
        item = AssetInput.model_validate(value).model_dump()
        from .source import transcript_metadata

        # Old clients must not resurrect metadata sidecars after cleanup. Accept
        # tombstones so their owners can still converge through the normal API.
        if (
            item["kind"] == "transcript"
            and transcript_metadata(item["path"])
            and not item["deleted"]
        ):
            raise ValueError("transcript metadata is not shareable")
        # Hash content and its meaning, not the transport's base revision. An
        # absent source_meta is removed first so records from clients that
        # predate the field keep byte-identical payloads and hashes. The file
        # mtime is a filesystem observation, not content: a re-scan after a
        # reinstall carries a new mtime and must still replay idempotently, so
        # it rides outside the hash while declared/links/sections stay inside.
        if not item.get("source_meta"):
            item.pop("source_meta", None)
        hashed = {k: v for k, v in item.items() if k != "base_revision"}
        if "mtime" in (item.get("source_meta") or {}):
            rest = {k: v for k, v in item["source_meta"].items() if k != "mtime"}
            if rest:
                hashed["source_meta"] = rest
            else:
                del hashed["source_meta"]
        content_hash = digest(json.dumps(hashed, sort_keys=True, ensure_ascii=False))
        with database(self.path) as db:
            db.execute("BEGIN IMMEDIATE")
            who = self._identity(db, token)
            if (
                source_product(item["product"]) == DREAM_PRODUCT
                and not item["deleted"]
                and who["device_id"] not in self._dream_devices(db)
            ):
                from .knowledge import KnowledgeConflict

                # The organization's wiki is written by its dreaming pass alone, from
                # a device an administrator designated. A tombstone from the owning
                # device is still accepted, so a wiki can always be withdrawn.
                raise KnowledgeConflict("dream_not_designated")
            old = db.execute(
                "SELECT * FROM assets WHERE tenant=? AND id=?", (who["tenant"], item["asset_id"])
            ).fetchone()
            previous: dict[str, Any] | None = json.loads(old["payload"]) if old else None
            if old and old["owner_device"] != who["device_id"]:
                raise ValueError("asset belongs to another source device")
            if previous and previous["content_hash"] == content_hash:
                return self._refresh_mtime(db, who["tenant"], item, previous)
            if item["base_revision"] != (old["revision"] if old else 0):
                raise ValueError("revision conflict; fetch current revision before retry")
            # source_store and product identify the origin and stay immutable.
            # producer_unknown may only move from True to False: that is a
            # member confirming authorship of their own file, which is strictly
            # more attribution. Allowing it back to True would be a way to shed
            # authorship, so that direction stays refused.
            if previous and (
                previous["source_store"],
                source_product(previous["product"]),
            ) != (item["source_store"], source_product(item["product"])):
                raise ValueError("source identity is immutable")
            if previous and previous["producer_unknown"] != item["producer_unknown"]:
                if not (previous["producer_unknown"] and not item["producer_unknown"]):
                    raise ValueError("source identity is immutable")
            for ref in item["upstream"]:
                if not db.execute(
                    "SELECT 1 FROM assets WHERE tenant=? AND id=?", (who["tenant"], ref)
                ).fetchone():
                    raise ValueError("upstream asset missing in organization")
            producer = None if item["producer_unknown"] else who["member_id"]
            record = {
                **item,
                "tenant_id": who["tenant"],
                "revision": item["base_revision"] + 1,
                "producer_member_id": producer,
                "producer_name": "未知" if producer is None else who["name"],
                "uploader_member_id": who["member_id"],
                "uploader_name": who["name"],
                "source_device_id": who["device_id"],
                "content_hash": content_hash,
                "body_hash": digest(item["body"]),
                "observed_at": time.time(),
            }
            encoded = json.dumps(record, ensure_ascii=False)
            db.execute(
                "INSERT OR REPLACE INTO assets VALUES(?,?,?,?,?)",
                (who["tenant"], item["asset_id"], record["revision"], who["device_id"], encoded),
            )
            # Editing or deleting a memory must remove its old text: the log keeps
            # the fact and metadata of a past revision, not what it said.
            db.execute(SCRUB_REVISIONS, (who["tenant"], item["asset_id"], record["revision"]))
            db.execute("INSERT INTO changes(tenant,payload) VALUES(?,?)", (who["tenant"], encoded))
            # New text, new chance: contradictions were filed against the old
            # revision and must not keep pressing the corrected one down. The
            # delivery/citation/support history is about the asset and stays.
            # A negative gain came from contradictions, so it floors at zero
            # rather than being replayed exactly. Replays return above this.
            db.execute(
                "UPDATE recall_signals SET contradict=0, gain=max(gain,0) "
                "WHERE tenant=? AND asset_id=? AND (contradict>0 OR gain<0)",
                (who["tenant"], item["asset_id"]),
            )
            db.execute(
                "DELETE FROM search_index WHERE tenant=? AND asset_id=?",
                (who["tenant"], item["asset_id"]),
            )
            if not item["deleted"] and item["encoding"] == "utf8":
                indexed = (
                    item["index_text"]
                    if item["kind"] == "transcript" and item["index_text"] is not None
                    else item["body"]
                )
                words = tokens(item["title"] + "\n" + indexed)
                db.execute(
                    "INSERT INTO search_index VALUES(?,?,?)",
                    (who["tenant"], item["asset_id"], " ".join(words)),
                )
            return record

    @staticmethod
    def _refresh_mtime(
        db: sqlite3.Connection, tenant: str, item: dict[str, Any], previous: dict[str, Any]
    ) -> dict[str, Any]:
        """Carry a replayed payload's newer mtime onto the stored record in place.

        Same content, same revision, no change event and no index rebuild: the
        semantic vectors key on (revision, content_hash) and replicas follow the
        changes log, while mtime is only a hint for the time facets. A payload
        without an mtime (an older client) leaves the stored one alone.
        """
        mtime = (item.get("source_meta") or {}).get("mtime")
        stored = previous.get("source_meta")
        stored = stored if isinstance(stored, dict) else {}
        if mtime is None or stored.get("mtime") == mtime:
            return previous
        refreshed = {**previous, "source_meta": {**stored, "mtime": mtime}}
        db.execute(
            "UPDATE assets SET payload=? WHERE tenant=? AND id=?",
            (json.dumps(refreshed, ensure_ascii=False), tenant, item["asset_id"]),
        )
        return refreshed

    @staticmethod
    def _version_proof(db: sqlite3.Connection, item: dict[str, Any]) -> list[tuple[str, int]]:
        """Validate a current complete version and return its exact part revisions."""
        from .materialize import assembled

        if item.get("deleted"):
            return []
        if not item.get("document_id"):
            row = db.execute(
                "SELECT payload FROM assets WHERE tenant=? AND id=?",
                (item["tenant_id"], item["asset_id"]),
            ).fetchone()
            current = json.loads(row["payload"]) if row else None
            complete = (
                assembled([current])
                if current and Hub._proof_key(current) == Hub._proof_key(item)
                else []
            )
        elif item.get("encoding", "utf8") == "utf8":
            # Fetch only the fields needed for completeness, not duplicated
            # index_text and all provenance JSON for every transcript chunk.
            # Stream bytes into the digest rather than constructing a full copy.
            import hashlib

            from .document_contract import DOCUMENT_FIELDS

            part_rows = db.execute(
                "SELECT tenant,id,revision,owner_device,"
                "json_extract(payload,'$.body') body, "
                "json_remove(payload,'$.body','$.index_text') metadata FROM assets "
                "WHERE tenant=? AND owner_device=? "
                "AND json_extract(payload,'$.source_store')=? "
                "AND json_extract(payload,'$.document_id')=? AND json_extract(payload,'$.document_hash')=? "
                "ORDER BY json_extract(payload,'$.part_index')",
                (
                    item["tenant_id"],
                    item["source_device_id"],
                    item["source_store"],
                    item["document_id"],
                    item["document_hash"],
                ),
            )
            hashed = hashlib.sha256()
            versions = []
            count = item.get("part_count", 1)
            for index, row in enumerate(part_rows):
                part = json.loads(row["metadata"])
                if (
                    part.get("deleted")
                    or part.get("part_index") != index
                    or part.get("part_count") != count
                    or part.get("encoding") != "utf8"
                    or part.get("tenant_id") != row["tenant"]
                    or part.get("asset_id") != row["id"]
                    or part.get("revision") != row["revision"]
                    or part.get("source_device_id") != row["owner_device"]
                    or any(part.get(field) != item.get(field) for field in DOCUMENT_FIELDS)
                    or part.get("body_hash") != digest(row["body"])
                ):
                    return []
                hashed.update(row["body"].encode())
                versions.append((row["id"], row["revision"]))
            return (
                versions
                if (
                    len(versions) == count
                    and (item["asset_id"], item["revision"]) in versions
                    and hashed.hexdigest() == item["document_hash"]
                )
                else []
            )
        else:
            # Binary resources require base64 validation across chunk boundaries.
            rows = db.execute(
                "SELECT payload FROM assets WHERE tenant=? AND owner_device=? "
                "AND json_extract(payload,'$.source_store')=? "
                "AND json_extract(payload,'$.document_id')=? AND json_extract(payload,'$.document_hash')=?",
                (
                    item["tenant_id"],
                    item["source_device_id"],
                    item["source_store"],
                    item["document_id"],
                    item["document_hash"],
                ),
            ).fetchall()
            complete = assembled([json.loads(r["payload"]) for r in rows])
        return complete[0]["assembled_revisions"] if len(complete) == 1 else []

    @staticmethod
    def _proof_key(item: dict[str, Any]) -> tuple[str, ...]:
        return (
            item["tenant_id"],
            item["source_device_id"],
            item["source_store"],
            item.get("document_id") or item["asset_id"],
            item.get("document_hash") or item["body_hash"],
        )

    def changes(
        self,
        token: str,
        cursor: int,
        limit: int = 100,
        *,
        metadata_only: bool = False,
        kinds: Sequence[str] | None = None,
    ) -> dict[str, Any]:
        """Read a stable tenant-scoped sequence page, including deletions; an empty page retains cursor.

        ``kinds`` narrows the page to those asset kinds: a dreaming pass wants the
        200 memory entries of a feed, not its 48,000 transcript parts.
        """
        with database(self.path) as db:
            who = self._identity(db, token)
            page = min(max(1, limit), 100)
            wanted = [kind for kind in (kinds or ()) if kind in CHANGE_KINDS]
            narrow = (
                " AND json_extract(payload,'$.kind') IN (%s)" % ",".join("?" * len(wanted))
                if wanted
                else ""
            )
            rows = db.execute(
                "SELECT seq,payload FROM changes WHERE tenant=? AND seq>?"
                + narrow
                + " ORDER BY seq LIMIT ?",
                (who["tenant"], max(0, cursor), *wanted, page),
            ).fetchall()
            from .evidence import metadata

            items = [json.loads(r["payload"]) for r in rows]
            if not metadata_only:
                # A client that wants bodies skips revisions whose text is gone;
                # the current revision always follows later in the log. An empty
                # page means "caught up" to a client, so keep reading until a
                # page has something or the log ends.
                items = [item for item in items if not item.get("scrubbed")]
                while rows and not items:
                    rows = db.execute(
                        "SELECT seq,payload FROM changes WHERE tenant=? AND seq>?"
                        + narrow
                        + " ORDER BY seq LIMIT ?",
                        (who["tenant"], rows[-1]["seq"], *wanted, page),
                    ).fetchall()
                    items = [
                        item
                        for item in (json.loads(r["payload"]) for r in rows)
                        if not item.get("scrubbed")
                    ]
            if not metadata_only and items:
                # A dreaming pass cites who recorded a fact; the feed otherwise names nobody.
                names = {
                    row["id"]: row["name"]
                    for row in db.execute(
                        "SELECT id,name FROM members WHERE tenant=?", (who["tenant"],)
                    )
                }
                for item in items:
                    item["producer_name"] = names.get(item.get("producer_member_id")) or "未知"
            proofs: dict[tuple[str, ...], list[tuple[str, int]]] = {}
            for item in items:
                key = self._proof_key(item)
                # Only memory provenance needs whole-document deduplication.
                # Do not repeatedly assemble large raw transcripts for a delta.
                if item["kind"] == "memory" and not item["deleted"] and key not in proofs:
                    proofs[key] = self._version_proof(db, item)
                item["verified"] = (item["asset_id"], item["revision"]) in proofs.get(key, [])
            return {
                # Completion can occur after an earlier part's cursor was already
                # consumed. The last part must also carry proof for those earlier
                # revisions, without replaying their content or forging new events.
                "proofs": [
                    {"scope": key, "parts": parts} for key, parts in proofs.items() if parts
                ],
                "items": [metadata(item) for item in items] if metadata_only else items,
                "cursor": rows[-1]["seq"]
                if rows
                else max(cursor, self._last_seq(db, who["tenant"])),
            }

    @staticmethod
    def _last_seq(db: sqlite3.Connection, tenant: str) -> int:
        row = db.execute("SELECT max(seq) FROM changes WHERE tenant=?", (tenant,)).fetchone()
        return int(row[0] or 0)

    def scrub_history(self, *, pause: float = 0.0) -> int:
        """Remove superseded revisions' text already in the log; finishes once per database.

        Runs beside a serving Hub, so it takes the write lock for one small batch
        at a time and can stop anywhere: progress is kept, and revisions written
        meanwhile are scrubbed by the write itself. Secure delete zeroes the old
        text in the file; a vacuum would lock the whole database for minutes.
        """
        with database(self.path) as db:
            if db.execute("SELECT 1 FROM settings WHERE key=?", (SCRUB_DONE,)).fetchone():
                return 0
            progress = db.execute("SELECT value FROM settings WHERE key=?", (SCRUB_AT,)).fetchone()
            position = int(progress["value"]) if progress else 0
            latest = {
                int(row[0])
                for row in db.execute(
                    "SELECT max(seq) FROM changes "
                    "GROUP BY tenant,json_extract(payload,'$.asset_id')"
                )
            }
            top = int(db.execute("SELECT coalesce(max(seq),0) FROM changes").fetchone()[0])
        changed = 0
        while position < top:
            with database(self.path) as db:
                db.execute("BEGIN IMMEDIATE")
                seqs = [
                    int(row[0])
                    for row in db.execute(
                        "SELECT seq FROM changes WHERE seq>? ORDER BY seq LIMIT ?",
                        (position, SCRUB_BATCH),
                    )
                ]
                if not seqs:
                    break
                for seq in seqs:
                    if seq in latest:
                        continue
                    changed += db.execute(
                        "UPDATE changes SET payload=json_set(json_remove(payload,'$.index_text'),"
                        "'$.body','','$.scrubbed',1) "
                        "WHERE seq=? AND json_extract(payload,'$.scrubbed') IS NULL",
                        (seq,),
                    ).rowcount
                position = seqs[-1]
                db.execute("INSERT OR REPLACE INTO settings VALUES(?,?)", (SCRUB_AT, str(position)))
            if pause:
                time.sleep(pause)
        with database(self.path) as db:
            db.execute("INSERT OR REPLACE INTO settings VALUES(?,'1')", (SCRUB_DONE,))
            db.execute("DELETE FROM settings WHERE key=?", (SCRUB_AT,))
        self._flush_file()
        return changed

    def compact(self) -> dict[str, int]:
        """Rewrite the file, for a maintenance window: it blocks writers throughout.

        Pages freed before secure delete was on can still hold old text until they
        are reused; after a leak this is what removes them for certain.
        """
        before = Path(self.path).stat().st_size
        with database(self.path) as db:
            db.execute("VACUUM")
        self._flush_file()
        return {"bytes_before": before, "bytes_after": Path(self.path).stat().st_size}

    def _flush_file(self) -> None:
        """Old text can linger in the write-ahead log; move it out and truncate it."""
        with database(self.path) as db:
            try:
                db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
            except sqlite3.Error:
                pass  # Busy: the regular checkpoint gets there.

    def purge_asset(self, asset_id: str, *, tenant: str = "") -> dict[str, int]:
        """Host-side erasure of a leaked memory, every revision; the device may upload it again
        unless its source file is fixed, which the client's screen now refuses."""
        scope = tenant or self.tenant
        with database(self.path) as db:
            db.execute("BEGIN IMMEDIATE")
            removed = {
                "assets": db.execute(
                    "DELETE FROM assets WHERE tenant=? AND id=?", (scope, asset_id)
                ).rowcount,
                "changes": db.execute(
                    "UPDATE changes SET payload=json_set(json_remove(payload,'$.index_text'),"
                    "'$.body','','$.title','','$.scrubbed',1,'$.deleted',json('true')) "
                    "WHERE tenant=? AND json_extract(payload,'$.asset_id')=?",
                    (scope, asset_id),
                ).rowcount,
            }
            db.execute("DELETE FROM search_index WHERE tenant=? AND asset_id=?", (scope, asset_id))
            from .semantic import exists as semantic_exists

            if semantic_exists(db):
                db.execute(
                    "DELETE FROM native_semantic_vectors WHERE tenant=? AND asset_id=?",
                    (scope, asset_id),
                )
            db.commit()
        self._flush_file()
        return removed

    def search(
        self,
        token: str,
        query: str,
        *,
        project_hint: str = "",
        project_filter: str | None = None,
        limit: int = 12,
    ) -> list[dict[str, Any]]:
        """Retrieve complete authorized content with bounded FTS candidates and optional filtering.

        project_hint boosts ranking only. project_filter is an explicit hard filter.
        Multipart content is suppressed until every part matches the document hash.
        """
        terms = tokens(query)[:64]
        with database(self.path) as db:
            who = self._identity(db, token)
            if not terms:
                return []
            match = " OR ".join('"' + t + '"' for t in terms)
            rows = db.execute(
                "SELECT a.payload,bm25(search_index) score FROM search_index JOIN assets a ON a.tenant=search_index.tenant AND a.id=search_index.asset_id WHERE search_index MATCH ? AND search_index.tenant=? AND (? IS NULL OR json_extract(a.payload, '$.project')=?) ORDER BY score LIMIT 100",
                (match, who["tenant"], project_filter, project_filter),
            ).fetchall()
            # Apply product semantics before the final ranking, never inside
            # SQLite's bm25 expression. Curated memories should not lose solely
            # because a conversation repeated question words many times.
            kind_weight = {
                "memory": 2.5,
                "rule": 2.5,
                "skill": 1.5,
                "config": 1.0,
                "transcript": 1.0,
            }
            candidates = []
            for row in rows:
                item = json.loads(row["payload"])
                # Whole conversations hold whatever passed through them.
                if item["kind"] == "transcript":
                    continue
                weight = kind_weight.get(item["kind"], 1.0)
                # Codex stores supporting session summaries/raw extraction in
                # its memory directory too. They remain searchable evidence,
                # but must not receive the same curated-topic boost merely
                # because their source root was registered as "memory".
                if (
                    item["kind"] == "memory"
                    and item["product"]
                    in ("codex", "codex-shared", "codex-cli", "codex-desktop", "chatgpt-desktop")
                    and (
                        item["path"].startswith("rollout_summaries/")
                        or item["path"] == "raw_memories.md"
                    )
                ):
                    weight = kind_weight["transcript"]
                item["score"] = (
                    -row["score"]
                    * weight
                    * (1.05 if project_hint and item["project"] == project_hint else 1)
                )
                candidates.append(item)
            candidates.sort(key=lambda item: item["score"], reverse=True)
            results = []
            proofs: dict[tuple[str, ...], list[tuple[str, int]]] = {}
            from .materialize import assembled

            for item in candidates:
                if item.get("part_count", 1) == 1:
                    # Already read from the current assets snapshot: hash-check
                    # these bytes directly instead of re-querying the same row.
                    valid = bool(assembled([item]))
                else:
                    key = self._proof_key(item)
                    if key not in proofs:
                        proofs[key] = self._version_proof(db, item)
                    valid = (item["asset_id"], item["revision"]) in proofs[key]
                if not valid:
                    continue
                item["verified"] = True
                results.append(item)
                if len(results) >= limit:
                    break  # Do not assemble candidates we cannot return.
            return results

    def _semantic_backend(self) -> tuple[SemanticBackend | None, str | None]:
        """Explicit local model only; never downloads or hashes as a fallback."""
        from .semantic import descriptor, load_backend

        try:
            if self._encoder is None and self.semantic_model:
                with self._encoder_lock:
                    if self._encoder is None:
                        self._encoder = load_backend(self.semantic_model)
            if self._encoder is not None:
                descriptor(self._encoder)
                floor = getattr(self._encoder, "semantic_min_score", None)
                if floor is not None and not self._semantic_floor_explicit:
                    self.semantic_min_score = float(floor)
            return self._encoder, None
        except Exception as exc:
            return None, "semantic_model_unavailable:" + type(exc).__name__

    def catalog(self, token: str) -> list[str]:
        """Topics of the tenant's curated memory, rebuilt only when something changed."""
        from .asset_roles import PRIMARY_MEMORY_SQL, asset_role
        from .catalog import build

        with database(self.path) as db:
            who = self._identity(db, token)
            tenant = who["tenant"]
            row = db.execute("SELECT max(seq) FROM changes WHERE tenant=?", (tenant,)).fetchone()
            generation = row[0] or 0
            scope = (tenant, who["device_id"])
            cached = self._catalogs.get(scope)
            if cached and cached[0] == generation:
                return list(cached[1])
            db.create_function("native_asset_role", 3, asset_role, deterministic=True)
            documents: dict[tuple[str, str], list[dict[str, Any]]] = {}
            for found in db.execute(
                "SELECT a.payload FROM assets a WHERE a.tenant=?"
                " AND json_extract(a.payload,'$.deleted')=0"
                " AND json_extract(a.payload,'$.encoding')='utf8'"
                " AND json_extract(a.payload,'$.kind')='memory' AND " + PRIMARY_MEMORY_SQL,
                (tenant,),
            ):
                item = json.loads(found["payload"])
                # This machine's own memory is already in front of its own product; the
                # wiki is nobody's own memory, even on the machine that publishes it.
                if (
                    item.get("source_device_id") == who["device_id"]
                    and item.get("product") != "amh"
                ):
                    continue
                if self._retrieval_valid(db, item):
                    name = item.get("document_id") or item["asset_id"]
                    documents.setdefault((item["source_store"], name), []).append(item)
        lines = build(
            [
                {
                    "path": parts[0].get("path"),
                    "observed_at": parts[0].get("observed_at"),
                    "assets": [part["asset_id"] for part in parts],
                    "text": "".join(
                        part["body"]
                        for part in sorted(parts, key=lambda p: p.get("part_index") or 0)
                    ),
                }
                for parts in documents.values()
            ]
        )
        self._catalogs[scope] = (generation, lines)
        return list(lines)

    def _retrieval_valid(self, db: sqlite3.Connection, item: dict[str, Any]) -> bool:
        from .materialize import assembled

        if item.get("deleted"):
            return False
        if not item.get("document_id") and item.get("part_count", 1) == 1:
            return bool(assembled([item]))
        # Even a one-part declared document can have conflicting sibling rows.
        # Use the same whole-version metadata contract as bounded document read.
        return (item["asset_id"], item["revision"]) in self._version_proof(db, item)

    def rebuild_semantic(
        self, token: str, *, kinds: Sequence[str] | None = None, include_evidence: bool = False
    ) -> IndexRefreshResult:
        """Refresh selected native vectors; default to topic/navigation memory only."""
        self.identity(token)
        from .semantic import rebuild

        backend, error = self._semantic_backend()
        if backend is None:
            raise ValueError(error or "semantic_model_not_configured")
        result = rebuild(self, token, backend, kinds=kinds, include_evidence=include_evidence)
        if self._gates_wanted():
            self.warm_gate(backend)
        return result

    def gate_model(self, tenant: str | None = None) -> Any:
        """The learned relevance model for prompt-time recall, or None (floor gate).

        An explicit model or ``AMH_NATIVE_HOOK_GATE`` is an operator pin and
        wins. Otherwise an organization's promoted gate (calibrated with its
        own usage feedback, for the current embedding model) comes before the
        model manifest's.
        """
        pinned = self._gate_source is not None or bool(os.environ.get("AMH_NATIVE_HOOK_GATE"))
        if tenant is not None and not pinned:
            promoted = self._tenant_gate(tenant)
            if promoted is not None:
                return promoted
        return self._base_gate()

    def _with_current_rule(self, raw: dict[str, Any]) -> dict[str, Any]:
        """A gate promoted before a rule field existed takes it from the manifest."""
        base = self._base_gate()
        if base is None:
            return raw
        rule = base.to_dict()
        return {
            **{key: rule[key] for key in RULE_FIELDS if key not in raw},
            **raw,
        }

    def _base_gate(self) -> Any:
        from .relevance import GateModel

        if self._gate is not None or self._gate_error is not None:
            return self._gate
        source = self._gate_source
        try:
            if source is None and os.environ.get("AMH_NATIVE_HOOK_GATE"):
                source = json.loads(Path(os.environ["AMH_NATIVE_HOOK_GATE"]).read_text())
            if source is None:
                source = getattr(self._encoder, "hook_gate", None)
            if source is None:
                return None
            self._gate = GateModel.from_dict(source)
        except Exception as exc:
            self._gate_error = "hook_gate_invalid:" + type(exc).__name__
        return self._gate

    def _gates_wanted(self) -> bool:
        """Whether any learned gate may run, so the generic-prompt bank is worth encoding."""
        if self._base_gate() is not None:
            return True
        try:
            with database(self.path) as db:
                return (
                    db.execute("SELECT 1 FROM recall_gates WHERE active=1 LIMIT 1").fetchone()
                    is not None
                )
        except sqlite3.Error:
            return False

    def _tenant_gate(self, tenant: str) -> Any:
        from .relevance import GateModel

        cached = self._tenant_gates.get(tenant)
        if cached is not None and time.monotonic() - cached[0] < 60:
            return cached[1]
        model = None
        try:
            with database(self.path) as db:
                row = db.execute(
                    "SELECT payload, model FROM recall_gates WHERE tenant=? AND active=1 "
                    "ORDER BY created DESC LIMIT 1",
                    (tenant,),
                ).fetchone()
            current = getattr(self._encoder, "model_id", None)
            # A gate learned on another embedding model's similarities means
            # nothing for this one: fall back until it is recalibrated.
            if row is not None and (current is None or row["model"] == current):
                model = GateModel.from_dict(self._with_current_rule(json.loads(row["payload"])))
        except (sqlite3.Error, ValueError, KeyError, TypeError):
            model = None
        self._tenant_gates[tenant] = (time.monotonic(), model)
        return model

    def activate_gate(
        self, tenant: str, model: Any, *, embedding: str, report: dict[str, Any]
    ) -> None:
        """Make a calibrated gate this organization's live gate; earlier ones stay as history."""
        with database(self.path) as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("UPDATE recall_gates SET active=0 WHERE tenant=?", (tenant,))
            db.execute(
                "INSERT OR REPLACE INTO recall_gates VALUES(?,?,?,?,?,?,?)",
                (
                    tenant,
                    model.version,
                    time.time(),
                    1,
                    embedding,
                    json.dumps(model.to_dict(), ensure_ascii=False),
                    json.dumps(report, ensure_ascii=False),
                ),
            )
        self._tenant_gates.pop(tenant, None)

    def rollback_gate(self, tenant: str) -> str | None:
        """Retire the live promoted gate; the previous one (or the manifest's) takes over."""
        with database(self.path) as db:
            db.execute("BEGIN IMMEDIATE")
            rows = db.execute(
                "SELECT version, active FROM recall_gates WHERE tenant=? ORDER BY created DESC",
                (tenant,),
            ).fetchall()
            live = next((i for i, r in enumerate(rows) if r["active"]), None)
            if live is None:
                return None
            db.execute(
                "UPDATE recall_gates SET active=-1 WHERE tenant=? AND version=?",
                (tenant, rows[live]["version"]),
            )
            previous = next((r for r in rows[live + 1 :] if r["active"] == 0), None)
            if previous is not None:
                db.execute(
                    "UPDATE recall_gates SET active=1 WHERE tenant=? AND version=?",
                    (tenant, previous["version"]),
                )
        self._tenant_gates.pop(tenant, None)
        return previous["version"] if previous is not None else "manifest"

    def gate_state(self, tenant: str | None = None) -> str:
        model = self.gate_model(tenant)
        if model is not None:
            return str(model.version)
        return self._gate_error or ("floor" if self.relevance_gate() else "off")

    def index_stale(self) -> bool:
        """An organization's index built with another model: recall cannot use it.

        "Ready" means the model loaded; this is whether recall actually runs on
        it. A leftover index process from an older install rewrites the index
        with its own model, so the two can stay different indefinitely.
        """
        encoder = self._encoder
        if encoder is None:
            return False
        now = time.monotonic()
        if now - self._stale_checked[0] < 30:
            return self._stale_checked[1]
        from .semantic import descriptor, exists

        stale = False
        try:
            wanted = descriptor(encoder)
            with database(self.path) as db:
                if exists(db):
                    stale = any(
                        json.loads(row["descriptor"]) != wanted
                        for row in db.execute("SELECT descriptor FROM native_semantic_meta")
                    )
        except (sqlite3.Error, ValueError, TypeError):
            stale = False
        self._stale_checked = (now, stale)
        return stale

    def semantic_status(self) -> dict[str, Any]:
        """The semantic state as recall actually experiences it."""
        state = dict(getattr(self, "semantic_state", {}) or {})
        if state.get("state") == "ready" and self.index_stale():
            state.update(state="stale_index", reason="semantic_index_model_mismatch")
        return state

    def warm_gate(self, backend: Any) -> bool:
        """Encode the generic-prompt bank once per model version (index upkeep, not hooks)."""
        from .relevance import BANK
        from .semantic import query_vector

        version = str(getattr(backend, "model_version", ""))
        if version in self._bank:
            return True
        try:
            import numpy as np

            rows = np.asarray([query_vector(backend, text) for text in BANK], dtype=np.float64)
            rows /= np.where(np.linalg.norm(rows, axis=1) == 0, 1.0, np.linalg.norm(rows, axis=1))[
                :, None
            ]
        except Exception:
            return False
        self._bank = {version: rows}
        return True

    def gate_background(
        self, tenant: str, backend: Any, windows: dict[str, tuple[Any, list[Any]]]
    ) -> dict[str, float] | None:
        """Each asset's background similarity to the generic bank; None until warmed."""
        from .relevance import top_mean

        bank = self._bank.get(str(getattr(backend, "model_version", "")))
        if bank is None:
            return None
        import numpy as np

        cache = self._background.setdefault(tenant, {})
        result: dict[str, float] = {}
        for asset_id, (vector_key, stored) in windows.items():
            if vector_key not in cache:
                matrix = np.asarray([w["vector"] for w in stored], dtype=np.float64)
                norms = np.linalg.norm(matrix, axis=1)
                matrix /= np.where(norms == 0, 1.0, norms)[:, None]
                cache[vector_key] = top_mean([float(v) for v in (bank @ matrix.T).max(axis=1)])
            result[asset_id] = cache[vector_key]
        live = {key for key, _ in windows.values()}
        if len(cache) > 2 * max(len(live), 64):
            self._background[tenant] = {k: v for k, v in cache.items() if k in live}
        return result

    def relevance_gate(self) -> tuple[float, float] | None:
        """(floor, margin) for prompt-time recall, or None when no calibration exists."""
        floor = self.hook_min_score
        if floor is None:
            floor = getattr(self._encoder, "hook_min_score", None)
        if floor is None:
            return None
        margin = self.hook_margin
        if margin is None:
            margin = getattr(self._encoder, "hook_margin", None)
        return float(floor), float(margin if margin is not None else 1.0)

    def refresh_semantic_local(self, kinds: Sequence[str] = ("memory", "rule")) -> dict[str, Any]:
        """Server-side index upkeep for every tenant; never called with a member token."""
        from .semantic import rebuild

        backend, error = self._semantic_backend()
        if backend is None:
            # A configured model that cannot load is not "loading": say so, so
            # health and the installer report it instead of waiting forever.
            state = {"state": "unavailable", "reason": error or "semantic_model_not_configured"}
            if self.semantic_model:
                self.semantic_state = state
            return state
        with database(self.path) as db:
            tenants = [row[0] for row in db.execute("SELECT DISTINCT tenant FROM assets")]
        results = {}
        for tenant in tenants:
            result = rebuild(self, "", backend, kinds=list(kinds), tenant=tenant)
            results[tenant] = {k: result[k] for k in ("indexed", "encoded", "reused")}
        if self._gates_wanted():
            self.warm_gate(backend)
        self.semantic_state = {"state": "ready", "model": backend.model_id, "tenants": results}
        return self.semantic_state

    def retrieve(
        self,
        token: str,
        query: str,
        *,
        limit: int = 8,
        kinds: Sequence[str] | None = None,
        include_evidence: bool = False,
        project_filter: str | None = None,
        channel: str = "tool",
        record: bool = True,
        asking: dict[str, Any] | None = None,
        identity: dict[str, Any] | None = None,
        gate_override: Any = None,
        collect_gate: bool = False,
    ) -> dict[str, Any]:
        from .retrieval import retrieve

        return retrieve(
            self,
            token,
            query,
            limit=limit,
            kinds=kinds,
            include_evidence=include_evidence,
            project_filter=project_filter,
            channel=channel,
            record=record,
            asking=asking,
            identity=identity,
            gate_override=gate_override,
            collect_gate=collect_gate,
        )

    def recall(
        self,
        token: str,
        query: str,
        *,
        limit: int = 8,
        asking: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Hook-channel recall: what clears the relevance bar or names something rare, in full.

        Replaces the lexical-only search for the prompt-time hook so transcript
        chunks and supporting material cannot crowd out curated memory.
        """
        result = self.retrieve(
            token, query, limit=limit, kinds=["memory", "rule"], channel="hook", asking=asking
        )
        for item in result["items"]:
            self._focus_on_match(item)
        return {
            "items": result["items"],
            "trace_id": result["retrieval"]["trace_id"],
            "retrieval": result["retrieval"],
        }

    @staticmethod
    def _focus_on_match(item: dict[str, Any]) -> None:
        """Hand the hook the section a prompt matched instead of a long memory's opening.

        ``body_hash`` keeps naming the whole source version, and ``section``
        tells the client this text is a part of it.
        """
        from .relevance import SECTION_CHARS, section_span

        body, match = item.get("body"), item.get("semantic_match")
        if (
            not isinstance(body, str)
            or len(body) <= SECTION_CHARS
            or not isinstance(match, dict)
            or match.get("source_field") != "body"
        ):
            return
        low, high = section_span(body, int(match["char_start"]), int(match["char_end"]))
        item["section"] = {"char_start": low, "char_end": high, "chars": len(body)}
        title = str(item.get("section_title") or item.get("title") or "").strip()
        item["body"] = (f"《{title}》\n" if title else "") + body[low:high]

    def recall_feedback(
        self, token: str, trace_id: str, events: list[dict[str, Any]]
    ) -> dict[str, Any]:
        """Record delivery states and knowledge feedback against a recorded trace."""
        from .recall_ledger import apply_feedback

        with database(self.path) as db:
            db.execute("BEGIN IMMEDIATE")
            who = self._identity(db, token)
            return apply_feedback(db, who, trace_id, events)

    def recall_gold(
        self, token: str, cases: list[dict[str, Any]], *, replace: bool = False
    ) -> dict[str, Any]:
        """Add a member's gold questions to their organization's set (autotune.py)."""
        from .autotune import store_gold

        with database(self.path) as db:
            db.execute("BEGIN IMMEDIATE")
            who = self._identity(db, token)
            return store_gold(db, who, cases, replace=replace)

    def recall_autotune_status(self, token: str) -> dict[str, Any]:
        """Usage-feedback counts, the last recalibration and the gate history."""
        from .autotune import status

        with database(self.path) as db:
            who = self._identity(db, token)
            report = status(db, who["tenant"])
        report["live_gate"] = self.gate_state(who["tenant"])
        return report

    def recall_autotune_start(self, token: str) -> dict[str, Any]:
        """Start a recalibration in the background now; at most one per hour."""
        from .autotune import last_report, run_and_remember

        with database(self.path) as db:
            who = self._identity(db, token)
            last = last_report(db, who["tenant"]) or {}
        if time.time() - float(last.get("at") or 0) < 3600 or self.autotune_lock.locked():
            return {"started": False, "reason": "ran_within_the_hour"}
        if self.retrieval_mode == "literal":
            # The gate is not consulted in literal mode; recalibrating it would read nothing.
            return {"started": False, "reason": "literal_mode"}
        if not self.semantic_model or self.semantic_state.get("state") != "ready":
            return {"started": False, "reason": "semantic_not_ready"}
        threading.Thread(
            target=run_and_remember, args=(self, who["tenant"]), name="amh-autotune", daemon=True
        ).start()
        return {"started": True}

    def recalls(
        self, token: str, *, trace_id: str | None = None, limit: int = 20
    ) -> dict[str, Any]:
        """A member's own device's recent recall traces; identifiers and scores only."""
        from .recall_ledger import list_traces

        with database(self.path) as db:
            who = self._identity(db, token)
            traces = list_traces(
                db, who["tenant"], device=who["device_id"], trace_id=trace_id, limit=limit
            )
            self._mask_query_preview(db, traces)
        return {"traces": traces}

    def admin_recalls(
        self,
        token: AdminCredential,
        *,
        trace_id: str | None = None,
        limit: int = 50,
        member: str | None = None,
        channel: str | None = None,
        day: str | None = None,
    ) -> dict[str, Any]:
        """Organization-wide recall traces for the operator page; no memory text."""
        from . import insights
        from .recall_ledger import list_traces

        since = until = None
        if day:
            since, until = insights.day_bounds(day)
        with database(self.path) as db:
            self._admin(db, token)
            traces = list_traces(
                db,
                self.tenant,
                trace_id=trace_id,
                limit=limit,
                member=member,
                channel=channel,
                since=since,
                until=until,
            )
            self._mask_query_preview(db, traces)
            members = [
                {"id": row["id"], "name": row["name"]}
                for row in db.execute(
                    "SELECT id,name FROM members WHERE tenant=? ORDER BY name", (self.tenant,)
                )
            ]
        return {"traces": traces, "members": members, "generated_at": time.time()}

    def admin_insights(self, token: AdminCredential, *, days: int = 30) -> dict[str, Any]:
        """Recall usage rolled up by day for the insight page; counts and titles, never bodies.

        The rollup is refreshed first when it is older than ``REFRESH_INTERVAL``,
        so the page reflects delivery and feedback states reported since the
        last visit without a scheduler having to run.
        """
        from . import insights

        days = max(1, min(int(days), 365))
        now = time.time()
        scope = self.tenant
        with database(self.path) as db:
            db.execute("BEGIN IMMEDIATE")
            self._admin(db, token)
            self._refresh_insights(db, scope, now)
        with database(self.path) as db:
            members = {
                row["id"]: row["name"]
                for row in db.execute("SELECT id,name FROM members WHERE tenant=?", (scope,))
            }
            preview = db.execute(
                "SELECT value FROM settings WHERE key='recall_query_preview'"
            ).fetchone()
            preview_on = not (preview and str(preview["value"]).strip().lower() == "off")
            data = insights.report(
                db, scope, days=days, now=now, preview_on=preview_on, members=members
            )
        data["generated_at"] = now
        data["window_days"] = days
        return data

    def admin_cockpit(self, token: AdminCredential, *, days: int = 30) -> dict[str, Any]:
        """The management view: scorecard, exceptions, assets and people; never memory text."""
        from agent_brain._version import __version__

        from . import autotune, cockpit, insights

        days = max(1, min(int(days), 365))
        dashboard = self.admin_dashboard(token, days=days)
        current = self.admin_insights(token, days=days)
        now = float(current["generated_at"])
        scope = self.tenant
        state = self.semantic_status()
        with database(self.path) as db:
            names = {
                row["id"]: row["name"]
                for row in db.execute("SELECT id,name FROM members WHERE tenant=?", (scope,))
            }
            previous = insights.report(
                db,
                scope,
                days=days,
                now=now - days * 86400,
                preview_on=False,
                members=names,
            )
            secrets = self._leaked_assets(db, scope)
            health = {
                "version": __version__,
                "suspected_secrets": secrets,
                "semantic_state": state.get("state", "off"),
                "semantic_model": state.get("model"),
                "semantic_reason": state.get("reason"),
                "retrieval_mode": self.retrieval_mode,
                "gate": self.gate_state() if state.get("state") == "ready" else None,
                "autotune": autotune.status(db, scope, now=now),
                "members": dashboard["totals"]["members"],
                "devices": dashboard["totals"]["devices"],
                "active_devices": dashboard["totals"]["active_devices"],
                "last_upload": dashboard["totals"]["last_upload"],
                "bytes": dashboard["totals"]["bytes"],
            }
            return cockpit.build(
                db,
                scope,
                days=days,
                now=now,
                names=names,
                dashboard=dashboard,
                current=current,
                previous=previous,
                health=health,
            )

    def _leaked_assets(self, db: sqlite3.Connection, tenant: str) -> list[dict[str, Any]]:
        """Current memories the client's screen would refuse: uploaded before it, or
        by an old client. Ids, titles and categories only; never the matched text."""
        from .source import screen

        found = []
        for row in db.execute(
            "SELECT id,json_extract(payload,'$.title') title,json_extract(payload,'$.body') body,"
            "json_extract(payload,'$.content_hash') hash FROM assets WHERE tenant=? "
            "AND json_extract(payload,'$.deleted')=0 AND json_extract(payload,'$.encoding')='utf8' "
            "AND json_extract(payload,'$.kind') IN ('memory','rule','skill','config')",
            (tenant,),
        ):
            reasons = self._screened.get(row["hash"])
            if reasons is None:
                verdict = screen(str(row["body"] or ""))
                reasons = verdict["reasons"] if verdict["risk"] == "blocked" else []
                self._screened[row["hash"]] = reasons
            if reasons:
                found.append(
                    {"asset_id": row["id"], "title": row["title"] or "", "reasons": reasons}
                )
        return found[:50]

    def _refresh_insights(
        self, db: sqlite3.Connection, tenant: str, now: float, *, force: bool = False
    ) -> bool:
        from . import insights

        if (
            not force
            and now - self._insights_refreshed.get(tenant, 0.0) < insights.REFRESH_INTERVAL
        ):
            return False
        insights.refresh(db, tenant)
        self._insights_refreshed[tenant] = now
        return True

    def refresh_insights(self) -> list[str]:
        """Roll the ledger up for this Hub's organization; ``serve`` calls it hourly."""
        with database(self.path) as db:
            db.execute("BEGIN IMMEDIATE")
            scope = self.tenant
            self._refresh_insights(db, scope, time.time(), force=True)
        return sorted(self._insights_refreshed)

    @staticmethod
    def _mask_query_preview(db: sqlite3.Connection, traces: list[dict[str, Any]]) -> None:
        """Switching previews off also stops previously recorded prompt text from being read."""
        row = db.execute("SELECT value FROM settings WHERE key='recall_query_preview'").fetchone()
        if row and str(row["value"]).strip().lower() == "off":
            for trace in traces:
                trace["query_preview"] = ""
