"""Zenoh put/subscribe bridge for kioku-mesh messaging (Phase 2 — ADR-0022).

Connects the in-process :class:`MessageSpool` to the Zenoh transport layer:
  - ``put_message``: serialize :class:`Message` and publish to the inbox key
  - ``put_ack``:     publish an ack record to the Zenoh ack key
  - ``setup_subscriber``: declare Zenoh subscribers that feed incoming
    messages into the spool (push-delivery path, Phase 3 activation)

Body size limit: 64 KiB of body (plus a 192 KiB cap on the serialized
envelope).  ``put_message`` raises :class:`~.limits.MessageBodyTooLarge`
(a ``ValueError``) instead of truncating or splitting — see
:mod:`kioku_mesh.messaging.limits` for the rationale and the measurements
behind the numbers.

messaging モジュールは memory モジュールを直接 import しない (ADR-0023).
"""

from __future__ import annotations

import json
import logging
from typing import Any, TYPE_CHECKING

from ..core.identity import get_client_id
from ..core.identity import get_session_id
from .keyspace import ack_key
from .keyspace import agent_inbox_key
from .keyspace import session_inbox_key
from .limits import check_body_size
from .limits import check_envelope_size
from .limits import MAX_BODY_BYTES
from .limits import MAX_ENVELOPE_BYTES
from .limits import MessageBodyTooLarge
from .models import Message
from .spool import MessageSpool

if TYPE_CHECKING:
    import zenoh

log = logging.getLogger(__name__)

# Backwards-compatible alias — the canonical constants live in .limits.
BODY_SIZE_LIMIT = MAX_BODY_BYTES  # 64 KiB body cap
ENVELOPE_SIZE_LIMIT = MAX_ENVELOPE_BYTES  # 192 KiB serialized-message cap


class ZenohBridge:
    """Bridge between in-process :class:`MessageSpool` and Zenoh transport.

    Parameters
    ----------
    session:
        An open :class:`zenoh.Session` (from :func:`~kioku_mesh.core.transport.get_session`).
    spool:
        The in-process :class:`MessageSpool` to feed on incoming messages.
    """

    def __init__(self, session: zenoh.Session, spool: MessageSpool) -> None:
        self._session = session
        self._spool = spool
        self._subscribers: list[Any] = []  # zenoh.Subscriber instances

    def put_message(self, msg: Message, scope: str) -> None:
        """Serialize ``msg`` and publish it to the appropriate Zenoh inbox key.

        The recipient kind is read from ``msg.recipient['kind']``:
          - ``'agent'``   → :func:`~.keyspace.agent_inbox_key`
          - ``'session'`` (default) → :func:`~.keyspace.session_inbox_key`

        Raises:
        ------
        MessageBodyTooLarge
            When ``msg.body`` exceeds ``BODY_SIZE_LIMIT`` bytes, or the whole
            serialized message exceeds ``ENVELOPE_SIZE_LIMIT`` bytes. Both are
            ``ValueError`` subclasses and carry an actionable message.
        """
        if scope != msg.scope:
            raise ValueError(f'scope argument {scope!r} does not match msg.scope {msg.scope!r}')
        check_body_size(msg.body, limit=BODY_SIZE_LIMIT, channel='mcp', msg_id=msg.msg_id)
        payload_bytes = msg.to_json().encode('utf-8')
        check_envelope_size(payload_bytes, limit=ENVELOPE_SIZE_LIMIT, msg_id=msg.msg_id)

        recipient: dict[str, Any] = msg.recipient if isinstance(msg.recipient, dict) else {}
        kind = recipient.get('kind', 'session')
        if kind not in ('session', 'agent'):
            raise ValueError(f"Invalid recipient kind: {kind!r}. Must be 'session' or 'agent'.")
        if kind == 'agent':
            recipient_id = str(recipient.get('agent_id', '') or '')
            if not recipient_id:
                raise ValueError("recipient kind='agent' requires a non-empty agent_id.")
            key = agent_inbox_key(scope, recipient_id, msg.msg_id)
        else:
            recipient_id = str(recipient.get('session_id', '') or recipient.get('id', '') or '')
            if not recipient_id:
                raise ValueError("recipient kind='session' requires a non-empty session_id.")
            key = session_inbox_key(scope, recipient_id, msg.msg_id)

        self._session.put(key, payload_bytes)
        log.debug('put_message: key=%r size=%d', key, len(payload_bytes))

    def put_ack(self, msg_id: str, scope: str, recipient_session_id: str) -> None:
        """Publish an ack record to the Zenoh ack key.

        The payload is a minimal JSON blob; the primary record is maintained
        in the local :class:`~.local_index.LocalMessageIndex`.
        """
        key = ack_key(scope, msg_id, recipient_session_id)
        payload = json.dumps(
            {
                'msg_id': msg_id,
                'recipient_session_id': recipient_session_id,
                'status': 'acknowledged',
            }
        ).encode('utf-8')
        self._session.put(key, payload)
        log.debug('put_ack: key=%r', key)

    def setup_subscriber(self, scope: str) -> None:
        """Declare Zenoh subscribers that feed incoming inbox messages into the spool.

        Subscribes to:
          - ``msg/{scope}/inbox/session/{session_id}/**``
          - ``msg/{scope}/inbox/agent/{agent_id}/**``

        Messages received via these subscribers are inserted into the
        in-process spool for later retrieval by ``check_messages``.
        This is the push-delivery path; Phase 2 check_messages uses
        poll-based Zenoh get instead.

        # TODO(Phase 3): activate push delivery and wire into tmux adapter
        """
        session_id = get_session_id()
        agent_id = get_client_id()
        spool = self._spool

        def _on_sample(sample: Any) -> None:
            try:
                raw_bytes = sample.payload.to_bytes()
                json_str = raw_bytes.decode('utf-8')
                msg = Message.from_json(json_str)
            except Exception as e:  # noqa: BLE001
                log.warning('subscriber failed to parse incoming message: %s', e)
                return
            # Re-validate after deserialization: put_message only binds senders
            # running this version, so an older peer or an external publisher
            # can place an over-limit message on the inbox key directly.
            # Dropping (rather than withholding, as check_messages does) is the
            # right call here because this is the best-effort push path — the
            # message stays in Zenoh storage and check_messages will surface it
            # with an explicit "withheld" notice, so nothing goes unreported.
            try:
                check_body_size(
                    msg.body if msg.body else msg.payload,
                    limit=BODY_SIZE_LIMIT,
                    channel='mcp',
                    msg_id=msg.msg_id,
                )
                check_envelope_size(raw_bytes, limit=ENVELOPE_SIZE_LIMIT, msg_id=msg.msg_id)
            except MessageBodyTooLarge as e:
                log.warning('subscriber dropped over-limit incoming message: %s', e)
                return
            try:
                spool.put(msg)
                log.debug('subscriber received msg_id=%r', msg.msg_id)
            except Exception as e:  # noqa: BLE001
                log.warning('subscriber failed to spool incoming message: %s', e)

        selectors = [
            f'msg/{scope}/inbox/session/{session_id}/**',
            f'msg/{scope}/inbox/agent/{agent_id}/**',
        ]
        for selector in selectors:
            try:
                sub = self._session.declare_subscriber(selector, _on_sample)
                self._subscribers.append(sub)
                log.debug('setup_subscriber: declared %r', selector)
            except Exception as e:  # noqa: BLE001
                log.warning('setup_subscriber failed for %r: %s', selector, e)

    def close(self) -> None:
        """Undeclare all active subscribers."""
        for sub in self._subscribers:
            try:
                sub.undeclare()
            except Exception:  # noqa: BLE001
                pass
        self._subscribers.clear()
