"""Opt-in tmux send-keys delivery adapter for messaging (ADR-0022 Phase 3).

Default off — ``config.enabled`` must be ``True`` for any pane injection.
messaging パッケージは memory を直接 import しない (ADR-0023).
"""

from __future__ import annotations

import logging
import subprocess
import time
from typing import TYPE_CHECKING
import unicodedata

from .limits import check_body_size
from .limits import MessageBodyTooLarge

if TYPE_CHECKING:
    from kioku_mesh.core.config import MessagingTmuxAdapterConfig
    from kioku_mesh.messaging.models import Message

_LOG = logging.getLogger(__name__)


def _sanitize_body(body: str) -> str:
    """Replace Unicode Cc control characters with a space.

    Covers C0 (newline, ESC, ...), DEL and C1 (U+0080-U+009F, e.g. 8-bit CSI U+009B).
    Cf (ZWJ, variation selectors, bidi marks) is kept so ordinary text is not broken.
    """
    return ''.join(' ' if unicodedata.category(ch) == 'Cc' else ch for ch in body)


def _inject_to_pane(pane_id: str, body: str) -> bool:
    """Send body text then Enter into the specified tmux pane.

    Two separate send-keys calls are intentional — combining body and Enter
    in one command causes Enter to be dropped in some tmux versions.
    """
    try:
        subprocess.run(
            ['tmux', 'send-keys', '-t', pane_id, '-l', '--', _sanitize_body(body)],
            check=True,
            capture_output=True,
            timeout=5,
        )
        time.sleep(0.3)
        subprocess.run(
            ['tmux', 'send-keys', '-t', pane_id, 'Enter'],
            check=True,
            capture_output=True,
            timeout=5,
        )
        return True
    except Exception as exc:  # noqa: BLE001
        _LOG.warning('tmux inject failed pane=%s: %s', pane_id, exc)
        return False


def _scope_allowed(scope: str, allowlist: list[str]) -> bool:
    """Return True if ``scope`` matches an allowlist entry.

    An entry containing ``/`` (``team/x``) or equal to ``mesh`` must match the
    scope exactly. A bare kind entry (``user``, ``team``) also matches every
    ``<kind>/<id>`` scope whose id is a single non-empty segment (no ``/``,
    not ``.`` / ``..``), because real scopes are written ``user/<id>`` /
    ``team/<id>`` and would otherwise never match.
    """
    for entry in allowlist:
        if scope == entry:
            return True
        if '/' not in entry and scope.startswith(entry + '/'):
            ident = scope[len(entry) + 1 :]
            if ident and '/' not in ident and ident not in ('.', '..'):
                return True
    return False


def try_inject(message: Message, pane_id: str, config: MessagingTmuxAdapterConfig) -> bool:
    """Try to inject a message body into a tmux pane after guard checks.

    Guards (all must pass; any failure silently drops the message and returns False):
      1. ``config.enabled`` is ``True``
      2. ``pane_id`` is in ``config.pane_allowlist``
      3. ``message.sender_id`` is in ``config.sender_allowlist``
      4. ``message.scope`` matches ``config.scope_allowlist`` (exact, or a bare
         kind such as ``user`` matching ``user/<id>``)
      5. body UTF-8 byte length <= ``config.max_body_bytes`` (default 8 KiB —
         see :mod:`kioku_mesh.messaging.limits`); over-limit bodies are dropped,
         never truncated

    On injection failure: retries once after 0.5 s, then drops with
    ``logging.error``.

    # NOTE: tmux 注入成功は semantic ack ではない。
    # ack は recipient agent が MCP poll (check_messages) 後に
    # 自分で ack_message を呼ぶ責務がある。
    """
    if not config.enabled:
        return False

    if pane_id not in config.pane_allowlist:
        _LOG.debug('tmux_adapter: pane %r not in allowlist, drop mid=%s', pane_id, message.msg_id)
        return False

    if message.sender_id not in config.sender_allowlist:
        _LOG.debug(
            'tmux_adapter: sender %r not in allowlist, drop mid=%s',
            message.sender_id,
            message.msg_id,
        )
        return False

    if not _scope_allowed(message.scope, config.scope_allowlist):
        _LOG.debug(
            'tmux_adapter: scope %r not in allowlist, drop mid=%s',
            message.scope,
            message.msg_id,
        )
        return False

    body = message.body if isinstance(message.body, str) else str(message.body)
    try:
        check_body_size(body, limit=config.max_body_bytes, channel='tmux', msg_id=message.msg_id)
    except MessageBodyTooLarge as exc:
        # Delivery adapters are best-effort: drop rather than raise, but log
        # the actionable message so the operator can see what to change.
        _LOG.warning('tmux_adapter: drop message — %s', exc)
        return False

    if _inject_to_pane(pane_id, body):
        return True

    time.sleep(0.5)

    if _inject_to_pane(pane_id, body):
        return True

    _LOG.error(
        'tmux_adapter: drop message mid=%s to pane=%s after retry',
        message.msg_id,
        pane_id,
    )
    return False
