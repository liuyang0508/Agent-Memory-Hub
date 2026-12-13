"""Wire contracts: clients cannot supply authenticated producer fields."""

from __future__ import annotations

from typing import Any, Literal
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from .common import PRODUCTS, PAIRING_DEFAULT_TTL, PAIRING_MAX_TTL
from .facets import validate_source_meta


class AssetInput(BaseModel):
    """Untrusted source revision; authenticated member/tenant fields are deliberately not accepted."""

    model_config = ConfigDict(extra="forbid")
    asset_id: str = Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_.-]+$")
    base_revision: int = Field(default=0, ge=0)
    source_store: str = Field(min_length=1, max_length=128)
    product: str
    project: str = Field(default="", max_length=256)
    kind: Literal["memory", "transcript", "rule", "skill", "config"] = "memory"
    path: str = Field(max_length=2048)
    title: str = Field(default="", max_length=512)
    body: str = Field(default="", max_length=1_000_000)
    encoding: Literal["utf8", "base64"] = "utf8"
    document_id: str = Field(default="", max_length=128)
    document_hash: str = Field(default="", max_length=64)
    part_index: int = Field(default=0, ge=0, le=100000)
    part_count: int = Field(default=1, ge=1, le=100000)
    index_text: str | None = Field(default=None, max_length=1_000_000)
    deleted: bool = False
    producer_unknown: bool = False
    upstream: list[str] = Field(default_factory=list, max_length=100)
    # Client-captured hints (file mtime, declared front matter, links). Bounded
    # here and treated as declarations, never as authenticated facts.
    source_meta: dict[str, Any] | None = None

    @field_validator("source_meta")
    @classmethod
    def bounded_source_meta(cls, value: dict[str, Any] | None) -> dict[str, Any] | None:
        return validate_source_meta(value) or None

    @model_validator(mode="after")
    def valid_parts(self) -> "AssetInput":
        if self.part_index >= self.part_count:
            raise ValueError("part index must be smaller than part count")
        if self.part_count > 1 and (not self.document_id or len(self.document_hash) != 64):
            raise ValueError("multipart assets require document identity and hash")
        return self

    @field_validator("product")
    @classmethod
    def known_product(cls, value: str) -> str:
        if value not in PRODUCTS:
            raise ValueError("unknown product")
        return value


class TranscriptReference(AssetInput):
    """Re-use only a confirmed part owned by the same authenticated device."""

    kind: Literal["transcript"]
    deleted: Literal[False] = False
    body: Literal[""] = ""
    index_text: None = None
    reuse: str = Field(alias="_reuse", pattern=r"^[a-f0-9]{64}$")


class EnrollInput(BaseModel):
    """One-use runtime pairing ticket plus a display-only device name."""

    model_config = ConfigDict(extra="forbid")
    ticket: str = Field(min_length=16, max_length=256)
    device_name: str = Field(min_length=1, max_length=160)


class SearchInput(BaseModel):
    """Bounded organization query; project_hint ranks while project_filter explicitly restricts results."""

    model_config = ConfigDict(extra="forbid")
    query: str = Field(max_length=8000)
    project_hint: str = Field(default="", max_length=256)
    project_filter: str | None = Field(default=None, max_length=256)
    limit: int = Field(default=12, ge=1, le=50)


class AskingContext(BaseModel):
    """Where a recall was asked from, for insight rollups only.

    Hints, never identity or scope: the Hub still takes member and tenant from
    the device credential, and these fields do not filter results. The session
    digest is a hash the client computed; the Hub never sees a session id.
    """

    model_config = ConfigDict(extra="forbid")
    product: str = Field(default="", max_length=64)
    project: str = Field(default="", max_length=256)
    session_digest: str = Field(default="", max_length=16, pattern=r"^[a-f0-9]*$")


class RetrieveInput(BaseModel):
    """Semantic/lexical retrieval without caller-selected identity or tenant."""

    model_config = ConfigDict(extra="forbid")
    query: str = Field(max_length=8000)
    limit: int = Field(default=8, ge=1, le=20)
    # Conversations stay on the member's machine: no client may ask the Hub for them.
    kinds: list[Literal["memory", "rule", "skill", "config"]] | None = Field(
        default=None, max_length=4
    )
    include_evidence: bool = False
    project_filter: str | None = Field(default=None, max_length=256)
    asking: AskingContext | None = None
    # The caller trims rows itself and accepts a larger envelope. Older clients refuse one.
    wide: bool = False


class RecallInput(BaseModel):
    """Prompt-time hook recall over curated memory and rules; bodies return in full."""

    model_config = ConfigDict(extra="forbid")
    query: str = Field(max_length=8000)
    limit: int = Field(default=8, ge=1, le=8)
    asking: AskingContext | None = None


class RecallEvent(BaseModel):
    model_config = ConfigDict(extra="forbid")
    asset_id: str = Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_.-]+$")
    revision: int = Field(ge=1, strict=True)
    event: Literal[
        "packed",
        "emitted",
        "confirmed",
        "budget",
        "covered",
        "cite",
        "support",
        "contradict",
        "confirm",
        "used",
        "unused",
        "consulted",
        "self_asked",
        "self_used",
        "self_used_unverified",
        "self_not_needed",
        "self_misleading",
    ]


class RecallFeedbackInput(BaseModel):
    """Delivery states and knowledge feedback for candidates of one recorded trace."""

    model_config = ConfigDict(extra="forbid")
    trace_id: str = Field(min_length=24, max_length=24, pattern=r"^[a-f0-9]+$")
    events: list[RecallEvent] = Field(min_length=1, max_length=64)


class GoldCase(BaseModel):
    """One gold question: what a right prompt-time recall returns (``expect: []``: nothing)."""

    model_config = ConfigDict(extra="forbid")
    id: str = Field(min_length=1, max_length=128)
    query: str = Field(min_length=1, max_length=4000)
    expect: list[str] = Field(default_factory=list, max_length=16)
    tags: list[str] = Field(default_factory=list, max_length=16)
    split: Literal["dev", "test"] | None = None


class GoldInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    cases: list[GoldCase] = Field(min_length=1, max_length=500)
    replace: bool = False


class ReadInput(BaseModel):
    """An exact current asset revision; cursor is a UTF-8 byte offset, never a path."""

    model_config = ConfigDict(extra="forbid")
    asset_id: str = Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_.-]+$")
    revision: int = Field(ge=1, strict=True)
    cursor: int = Field(default=0, ge=0, le=8 * 1024 * 1024, strict=True)
    max_bytes: int = Field(default=12000, ge=4, le=64000, strict=True)


class RelatedInput(BaseModel):
    """Bounded traversal of recorded relations; no inferred business relationships."""

    model_config = ConfigDict(extra="forbid")
    asset_id: str = Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_.-]+$")
    revision: int = Field(ge=1, strict=True)
    depth: int = Field(default=1, ge=1, le=3, strict=True)
    limit: int = Field(default=10, ge=1, le=50, strict=True)


class AdminRevokeInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    device_id: str = Field(min_length=1, max_length=128)


class AdminSettingInput(BaseModel):
    """Only allowlisted deployment settings reach storage."""

    model_config = ConfigDict(extra="forbid")
    key: str = Field(min_length=1, max_length=64)
    value: str = Field(default="", max_length=2048)


class AdminSecretInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    app_secret: str = Field(min_length=1, max_length=512)


class FeishuStartInput(BaseModel):
    """The browser will return to this loopback port; nothing else is caller-selected."""

    model_config = ConfigDict(extra="forbid")
    port: int = Field(ge=1, le=65535)


class FeishuRedeemInput(BaseModel):
    """One-use loopback ticket plus a display-only device name."""

    model_config = ConfigDict(extra="forbid")
    ticket: str = Field(min_length=16, max_length=256)
    device_name: str = Field(min_length=1, max_length=160)


class RuntimeInviteInput(BaseModel):
    """Authenticated sponsor may request bounded onboarding time, never membership."""

    model_config = ConfigDict(extra="forbid")
    ttl_seconds: int = Field(default=PAIRING_DEFAULT_TTL, ge=60, le=PAIRING_MAX_TTL, strict=True)


class DreamLeaseInput(BaseModel):
    """Hold, check or give back the organization's dreaming lease."""

    model_config = ConfigDict(extra="forbid")
    action: Literal["status", "acquire", "release"] = "status"
    ttl_seconds: int = Field(default=4 * 3600, ge=60, le=6 * 3600)


class DreamRequestInput(BaseModel):
    """Ask after, claim or close the administrator's standing request for a pass."""

    model_config = ConfigDict(extra="forbid")
    action: Literal["poll", "claim", "finish"] = "poll"
    outcome: str = Field(default="", max_length=40)
    message: str = Field(default="", max_length=200)
