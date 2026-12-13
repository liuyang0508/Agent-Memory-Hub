"""Compact inline image values before building either transcript or search text.

The local transcript stays untouched. Keep one digest per occurrence, even
when a child rollout embeds an image copied from its parent. The digest is
of the encoded value with JSON escape slashes normalized, not decoded pixels.
"""

from __future__ import annotations

import hashlib
import io
import json
import re
import os
import sqlite3
from pathlib import Path
from typing import Any, BinaryIO, Protocol


MAX_TEXT_BYTES = 64 * 1024 * 1024


class ProjectionTooLarge(ValueError):
    """A complete projection cannot fit. Never publish a partial document."""


def check_size(size: int) -> None:
    if size > MAX_TEXT_BYTES:
        raise ProjectionTooLarge("transcript text exceeds 64MiB limit")


class _Digest(Protocol):
    def update(self, data: bytes, /) -> None: ...
    def hexdigest(self) -> str: ...


# The prefix and lookahead are bounded; nothing in a media body is buffered.
# Common Codex data URLs, Claude source.data and image generation results.
_PREFIX = re.compile(
    rb"(?i:data:image\\?/[a-z0-9.+-]{1,64}(?:;[a-z0-9._=+-]{1,64})?;base64,)(?=[a-zA-Z0-9+/\\])"
    rb"|(?<=[\"'])(?=(?:iVBORw0KGgo|\\?/9j\\?/|R0lGOD[ld]h|UklGR(?:[A-Za-z0-9+]|\\?/){6}XRUJQ|Qk(?:[A-Za-z0-9+]|\\?/){6}AAAA)[a-zA-Z0-9+/=\\]{48})",
)
_TAIL = re.compile(rb"[^a-zA-Z0-9+/=_\\-]|\\(?!/)")
_OVERLAP = 256
# Some tools shorten a serialized image in the middle. Once the leading
# bytes have proved it is an image, recognize the matching orphaned suffix.
# A long string with the same truncation marker but no image is ordinary text.
_ELLIPSIS = rb"(?:\xe2\x80\xa6|\\+u2026)"
_CUT = re.compile(
    rb"(\[image:sha256:[0-9a-f]{64}\]"
    + _ELLIPSIS
    + rb"[0-9]{1,20} chars truncated"
    + _ELLIPSIS
    + rb")([a-zA-Z0-9+/=\\]{64,})"
)


def _mask_tail(match: re.Match[bytes]) -> bytes:
    raw = match[2]
    tail = raw.rstrip(b"\\")  # preserve escaped JSON quotes
    proof = hashlib.sha256(tail.replace(b"\\/", b"/")).hexdigest().encode("ascii")
    return match[1] + b"[image:sha256:" + proof + b"]" + raw[len(tail) :]


def compact(stream: BinaryIO, rawhash: _Digest | None = None, *, prior_bytes: int = 0) -> bytes:
    """Stream large input in bounded blocks, keeping only the text projection."""
    result = io.BytesIO()

    def emit(chunk: bytes) -> None:
        check_size(prior_bytes + result.tell() + len(chunk))
        result.write(chunk)

    prefix = b""
    image = None
    while True:
        block = stream.read(128 * 1024)
        if rawhash is not None:
            rawhash.update(block)
        data = prefix + block
        start = 0
        while True:
            if image is not None:
                # Keep a trailing backslash for a possible split escaped slash.
                end = len(data) - int(bool(block) and data.endswith(b"\\"))
                boundary = _TAIL.search(data, start, end)
                pos = boundary.start() if boundary else end
                image.update(data[start:pos].replace(b"\\/", b"/"))
                start = pos
                if block and not boundary:
                    break
                emit(b"[image:sha256:" + image.hexdigest().encode("ascii") + b"]")
                image = None
            found = _PREFIX.search(data, start)
            if not found:
                end = max(start, len(data) - _OVERLAP) if block else len(data)
                # Retain the quote too if a raw signature straddles the boundary.
                if end > start and end < len(data) and data[end - 1] in (34, 39):
                    end -= 1
                emit(data[start:end])
                start = end
                break
            emit(data[start : found.start()])
            start = found.end()
            image = hashlib.sha256()
        if not block:
            text = result.getvalue()
            if b" chars truncated" in text:
                text = _CUT.sub(_mask_tail, text)
                check_size(prior_bytes + len(text))
            return text
        prefix = data[start:]


def stamp(stat: os.stat_result) -> str:
    """Skip a scan only when the file identity, projection policy and version agree."""
    return (
        f"image-v2:{stat.st_dev}:{stat.st_ino}:{stat.st_size}:{stat.st_mtime_ns}:{stat.st_ctime_ns}"
    )


def reference(item: dict[str, Any]) -> dict[str, Any]:
    """Bind existing content to a new whole-document version without resending it.

    Only the two text fields are omitted. Re-sending the document hash and
    count for every part is required by the receiver's integrity contract.
    """

    ref = dict(item)
    body = ref.pop("body")
    index = ref.pop("index_text")
    ref["_reuse"] = hashlib.sha256(
        json.dumps([body, index], ensure_ascii=False).encode()
    ).hexdigest()
    return ref


class JsonlPrefix:
    """Cache no conversation text. Authenticate the old bytes before using the
    already redacted projection in source_parts. Appends project only new records.
    In-place edits, truncation, partial lines, different scanners and incomplete
    local state all fall back to a fresh projection.
    """

    def __init__(self, db_path: Path, base: str, prior_hash: str, size: int) -> None:
        self.path = db_path
        self.base = base
        self.prior_hash = prior_hash
        self.size = size
        self.proof: str | None = None
        self.reused = False
        self.prior_bytes = 0

    def _projection(self, db: sqlite3.Connection) -> str | None:
        data = io.StringIO()
        hasher = hashlib.sha256()
        size = 0
        parts = 0
        total = 0
        for row in db.execute(
            "SELECT payload FROM source_parts WHERE base=? ORDER BY asset", (self.base,)
        ):
            part = json.loads(row[0])
            if (
                part.get("deleted")
                or part.get("part_index") != parts
                or part.get("document_hash") != self.prior_hash
            ):
                return None
            encoded = part["body"].encode()
            size += len(encoded)
            if size > MAX_TEXT_BYTES:
                return None  # Retry from source instead of trusting oversized cache data.
            hasher.update(encoded)
            data.write(part["body"])
            parts += 1
            total = part["part_count"]
            if parts == total:
                break
        text = data.getvalue()
        if not parts or parts != total or "[已隐去:私钥]" in text or not text.endswith("}\n"):
            return None
        if hasher.hexdigest() != self.prior_hash:
            return None
        self.prior_bytes = size
        return text

    def _prior(self, stream: io.BufferedReader, rawhash: _Digest) -> str | None:
        from .storage import database

        with database(self.path) as db:
            row = db.execute(
                "SELECT size,digest FROM transcript_prefix WHERE base=? AND hash=?",
                (self.base, self.prior_hash),
            ).fetchone()
        if not row or row[0] <= 0 or row[0] >= self.size:
            return None
        remaining = row[0]
        while remaining:
            block = stream.read(min(1024 * 1024, remaining))
            if not block:
                return None
            remaining -= len(block)
            rawhash.update(block)
        if rawhash.hexdigest() != row[1] or stream.peek(1)[:1] != b"{":
            return None
        with database(self.path) as db:
            return self._projection(db)

    def read(self, stream: io.BufferedReader) -> tuple[str | None, bytes]:
        # A hash protects against same-inode rewrites; file size is never proof.
        rawhash = hashlib.sha256()
        self.prior_bytes = 0
        prefix = self._prior(stream, rawhash)
        if prefix is None:
            stream.seek(0)
            rawhash = hashlib.sha256()
        else:
            self.reused = True
        suffix = compact(stream, rawhash, prior_bytes=self.prior_bytes)
        if suffix.endswith(b"}\n"):
            self.proof = rawhash.hexdigest()
        return prefix, suffix

    def save(self, db: sqlite3.Connection, content_hash: str) -> None:
        if self.proof:
            db.execute(
                "INSERT OR REPLACE INTO transcript_prefix VALUES(?,?,?,?)",
                (self.base, content_hash, self.size, self.proof),
            )
