"""Message and Ack domain models for the messaging layer (Phase 1 — ADR-0022, ADR-0023).

Phase 1 provides the data model only; Zenoh transport is added in Phase 2.
messaging モジュールは memory モジュールを直接 import しない (ADR-0023)。
"""

from __future__ import annotations

from dataclasses import dataclass
from dataclasses import field
from dataclasses import fields as _fields
from datetime import datetime
from datetime import timedelta
from datetime import timezone
import json
from typing import Any
import uuid


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    """Normalize to a consistent UTC ISO 8601 string (Z-suffix) for storage."""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.strftime('%Y-%m-%dT%H:%M:%S.%fZ')


# Upper bound for an inbound ttl_sec (10 years). Anything larger is not a
# meaningful message TTL and risks overflowing datetime arithmetic.
MAX_TTL_SEC = 10 * 365 * 24 * 3600


def _validate_ttl_sec(value: Any) -> None:
    """Reject a ttl_sec that is not an int within ``0..MAX_TTL_SEC`` (``None`` is allowed)."""
    if value is None:
        return
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= MAX_TTL_SEC:
        raise ValueError(f'ttl_sec must be an integer in 0..{MAX_TTL_SEC} or null; got {value!r}')


def _parse_dt(value: str | datetime | None) -> datetime | None:
    """Parse an ISO string or passthrough a datetime; return None for falsy input."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value
    # Python 3.10 fromisoformat does not handle trailing 'Z'
    s = value.rstrip('Z')
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


@dataclass
class Message:
    """A scoped agent-to-agent message (direct delivery, Phase 1).

    Required positional fields: sender_id, scope, payload.
    All other fields have defaults so existing call sites continue to work.

    B2 additions follow the design memo (ADR-0022) direct delivery schema:
      schema_version, kind, sender, recipient, body, content_type,
      requires_ack, delivery_adapters, correlation_id, _extras.
    """

    # --- identity / routing (required) ---
    sender_id: str
    scope: str  # "mesh" | "team/{team_id}" | "user/{user_id}"
    payload: dict[str, Any]  # kept for backward compat; prefer body for new code

    # --- envelope (optional with defaults) ---
    msg_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    created_at: datetime = field(default_factory=_utc_now)
    expires_at: datetime | None = None
    ttl_sec: int | None = None
    sender_seq: int | None = None  # best-effort monotonic; no ordering guarantee

    # --- direct delivery schema (B2 — ADR-0022) ---
    schema_version: str = '1.0'
    kind: str = 'direct'  # "direct" | "broadcast" (Phase 2+)
    sender: dict[str, Any] = field(default_factory=dict)  # identity object for sender
    recipient: dict[str, Any] = field(default_factory=dict)  # {"kind": "session"|"agent", "id": "..."}
    # first-class content; use instead of payload.
    # Max 64 KiB UTF-8 (kioku_mesh.messaging.limits.MAX_BODY_BYTES) — enforced on
    # send (spool.send_message / ZenohBridge.put_message), rejected not truncated.
    body: dict[str, Any] | str = field(default_factory=dict)
    content_type: str = 'text/plain'
    requires_ack: bool = False
    delivery_adapters: list[str] = field(default_factory=list)
    correlation_id: str | None = None
    _extras: dict[str, Any] = field(default_factory=dict)  # unknown fields for forward compatibility

    def to_json(self) -> str:
        d: dict[str, Any] = {
            'msg_id': self.msg_id,
            'sender_id': self.sender_id,
            'scope': self.scope,
            'payload': self.payload,
            'created_at': _iso(self.created_at),
            'expires_at': _iso(self.expires_at) if self.expires_at is not None else None,
            'ttl_sec': self.ttl_sec,
            'sender_seq': self.sender_seq,
            'schema_version': self.schema_version,
            'kind': self.kind,
            'sender': self.sender,
            'recipient': self.recipient,
            'body': self.body,
            'content_type': self.content_type,
            'requires_ack': self.requires_ack,
            'delivery_adapters': self.delivery_adapters,
            'correlation_id': self.correlation_id,
        }
        return json.dumps(d, ensure_ascii=False)

    @classmethod
    def from_json(cls, s: str) -> Message:
        """Parse JSON; unknown fields are captured in _extras for forward compatibility."""
        data: dict[str, Any] = json.loads(s)
        # created_at is the sender's clock and the base for ttl_sec, so a message that
        # relies on it (ttl_sec only, or no expiry at all) is rejected when it is missing:
        # substituting the receive time would make the deadline move on every parse and
        # let a message never expire. A message with expires_at has an absolute deadline
        # that does not depend on created_at, so it is accepted (created_at is filled with
        # the receive time) and stays purgeable once expired.
        created_at = _parse_dt(data.get('created_at'))
        expires_at = _parse_dt(data.get('expires_at'))
        if created_at is None:
            if expires_at is None:
                raise ValueError('Message.created_at is required unless expires_at is set')
            created_at = _utc_now()
        data['created_at'] = created_at
        data['expires_at'] = expires_at
        schema_fields = {f.name for f in _fields(cls) if f.name != '_extras'}
        kwargs: dict[str, Any] = {k: v for k, v in data.items() if k in schema_fields}
        kwargs['_extras'] = {k: v for k, v in data.items() if k not in schema_fields}
        _validate_ttl_sec(kwargs.get('ttl_sec'))
        return cls(**kwargs)


@dataclass
class Ack:
    """Acknowledgement of a received Message."""

    msg_id: str
    recipient_session_id: str
    acked_at: datetime = field(default_factory=_utc_now)


def is_expired(msg: Message) -> bool:
    """Return True if msg has passed its expiry deadline.

    Precedence: expires_at > ttl_sec + created_at > never-expires (False).
    """
    now = datetime.now(timezone.utc)
    if msg.expires_at is not None:
        exp = msg.expires_at
        if exp.tzinfo is None:
            exp = exp.replace(tzinfo=timezone.utc)
        return now >= exp
    if msg.ttl_sec is not None:
        created = msg.created_at
        if created.tzinfo is None:
            created = created.replace(tzinfo=timezone.utc)
        try:
            return now >= created + timedelta(seconds=msg.ttl_sec)
        except OverflowError:
            # The deadline lies beyond the representable datetime range.
            return False
    return False
