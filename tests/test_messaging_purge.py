"""Regression tests for storage-level TTL purge (Issue #215).

Verifies that:
- Expired messages are DELETED from Zenoh storage (not merely filtered).
- Non-expired messages are NOT deleted from Zenoh storage.
- purge_expired_msgs also cleans the local SQLite inbox index.
- check_messages performs inline lazy-delete for expired messages it encounters.
"""

from __future__ import annotations

import asyncio
from datetime import datetime
from datetime import timedelta
from datetime import timezone
import json
from pathlib import Path
from unittest.mock import MagicMock
from unittest.mock import patch

import pytest

pytest.importorskip('fastmcp')

from fastmcp import Client  # noqa: E402

from kioku_mesh.mcp_server import mcp  # noqa: E402
import kioku_mesh.mcp_server as mcp_module  # noqa: E402
from kioku_mesh.messaging.local_index import LocalMessageIndex  # noqa: E402
from kioku_mesh.messaging.models import Message  # noqa: E402
from kioku_mesh.messaging.purge import purge_expired_msgs  # noqa: E402

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _past(seconds: int = 1) -> datetime:
    return _utc_now() - timedelta(seconds=seconds)


def _future(seconds: int = 900) -> datetime:
    return _utc_now() + timedelta(seconds=seconds)


def _make_msg(
    scope: str = 'mesh',
    session_id: str = 'test-sess',
    expires_at: datetime | None = None,
    ttl_sec: int | None = 900,
    body: str = 'hello',
) -> Message:
    return Message(
        sender_id='sender-x',
        scope=scope,
        payload={'text': body},
        body=body,
        recipient={'kind': 'session', 'session_id': session_id},
        expires_at=expires_at or _future(ttl_sec or 900),
        ttl_sec=ttl_sec,
    )


def _make_zenoh_reply(msg: Message, key: str = 'msg/mesh/inbox/session/test-sess/abc123') -> MagicMock:
    """Build a mock Zenoh reply carrying ``msg`` at ``key``."""
    reply = MagicMock()
    reply.ok = MagicMock()
    reply.ok.key_expr = key
    reply.ok.payload.to_bytes.return_value = msg.to_json().encode('utf-8')
    return reply


def _reset_index(tmp_path: Path) -> None:
    mcp_module._messaging_index = None


def _run(coro: object) -> object:
    return asyncio.run(coro)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# purge_expired_msgs — standalone function
# ---------------------------------------------------------------------------


class TestPurgeExpiredMsgs:
    def _make_index(self, tmp_path: Path) -> LocalMessageIndex:
        return LocalMessageIndex(tmp_path / 'messaging' / 'inbox.db')

    def test_deletes_expired_key_from_zenoh(self, tmp_path: Path) -> None:
        """Expired message is deleted from Zenoh storage (session.delete called)."""
        expired_key = 'msg/mesh/inbox/session/s/aaa'
        expired_msg = _make_msg(expires_at=_past(1))
        reply = _make_zenoh_reply(expired_msg, key=expired_key)

        session = MagicMock()
        session.get.return_value = [reply]
        index = self._make_index(tmp_path)

        count, scan_ok = purge_expired_msgs(session, index)

        assert scan_ok is True
        assert count == 1
        session.delete.assert_called_once_with(expired_key)

    def test_does_not_delete_live_message(self, tmp_path: Path) -> None:
        """Non-expired message is NOT deleted from Zenoh storage."""
        live_key = 'msg/mesh/inbox/session/s/bbb'
        live_msg = _make_msg(expires_at=_future(900))
        reply = _make_zenoh_reply(live_msg, key=live_key)

        session = MagicMock()
        session.get.return_value = [reply]
        index = self._make_index(tmp_path)

        count, scan_ok = purge_expired_msgs(session, index)

        assert scan_ok is True
        assert count == 0
        session.delete.assert_not_called()

    def test_mixed_expired_and_live(self, tmp_path: Path) -> None:
        """Only expired messages are deleted; live messages are untouched."""
        expired_key = 'msg/mesh/inbox/session/s/exp'
        live_key = 'msg/mesh/inbox/session/s/live'

        expired_msg = _make_msg(expires_at=_past(5))
        live_msg = _make_msg(expires_at=_future(300))

        session = MagicMock()
        session.get.return_value = [
            _make_zenoh_reply(expired_msg, key=expired_key),
            _make_zenoh_reply(live_msg, key=live_key),
        ]
        index = self._make_index(tmp_path)

        count, scan_ok = purge_expired_msgs(session, index)

        assert scan_ok is True
        assert count == 1
        session.delete.assert_called_once_with(expired_key)

    def test_purge_returns_zero_on_scan_failure(self, tmp_path: Path) -> None:
        """Transport failure during scan returns (0, False) — conservative, no deletes."""
        session = MagicMock()
        session.get.side_effect = RuntimeError('no zenoh')
        index = self._make_index(tmp_path)

        count, scan_ok = purge_expired_msgs(session, index)

        assert scan_ok is False
        assert count == 0
        session.delete.assert_not_called()

    def test_purge_cleans_local_sqlite_index(self, tmp_path: Path) -> None:
        """Local SQLite index entries for expired messages are removed."""
        expired_msg = _make_msg(expires_at=_past(1), session_id='idx-sess')
        expired_key = 'msg/mesh/inbox/session/idx-sess/ccc'

        index = self._make_index(tmp_path)
        index.register(expired_msg, 'idx-sess')

        session = MagicMock()
        session.get.return_value = [_make_zenoh_reply(expired_msg, key=expired_key)]

        purge_expired_msgs(session, index, now=_utc_now())

        # After purge, the SQLite row should be gone
        remaining = index.list_unacked('idx-sess')
        assert expired_msg.msg_id not in remaining

    def test_skips_malformed_payload(self, tmp_path: Path) -> None:
        """Malformed JSON payloads are skipped without crashing."""
        session = MagicMock()
        bad_reply = MagicMock()
        bad_reply.ok = MagicMock()
        bad_reply.ok.key_expr = 'msg/mesh/inbox/session/s/bad'
        bad_reply.ok.payload.to_bytes.return_value = b'not-json-{{'
        session.get.return_value = [bad_reply]
        index = self._make_index(tmp_path)

        count, scan_ok = purge_expired_msgs(session, index)

        assert scan_ok is True
        assert count == 0
        session.delete.assert_not_called()

    @pytest.mark.parametrize('bad_ttl', ['900', 10**30, True, 1.5])
    def test_bad_ttl_entry_does_not_block_other_purges(self, tmp_path: Path, bad_ttl: object) -> None:
        """One entry with an unusable ttl_sec is skipped; valid expired entries are still deleted."""
        bad = json.loads(_make_msg(ttl_sec=900).to_json())
        bad['expires_at'] = None
        bad['created_at'] = '2000-01-01T00:00:00.000000Z'
        bad['ttl_sec'] = bad_ttl
        bad_reply = MagicMock()
        bad_reply.ok = MagicMock()
        bad_reply.ok.key_expr = 'msg/mesh/inbox/session/s/bad'
        bad_reply.ok.payload.to_bytes.return_value = json.dumps(bad).encode('utf-8')

        expired_key = 'msg/mesh/inbox/session/s/old'
        good_reply = _make_zenoh_reply(_make_msg(expires_at=_past(1)), key=expired_key)

        session = MagicMock()
        session.get.return_value = [bad_reply, good_reply]
        index = self._make_index(tmp_path)

        count, scan_ok = purge_expired_msgs(session, index)

        assert scan_ok is True
        assert count == 1
        session.delete.assert_called_once_with(expired_key)

    def test_delete_failure_does_not_crash(self, tmp_path: Path) -> None:
        """A delete failure for one key does not abort the purge."""
        expired_key = 'msg/mesh/inbox/session/s/ddd'
        expired_msg = _make_msg(expires_at=_past(1))
        reply = _make_zenoh_reply(expired_msg, key=expired_key)

        session = MagicMock()
        session.get.return_value = [reply]
        session.delete.side_effect = RuntimeError('delete failed')
        index = self._make_index(tmp_path)

        # Must not raise
        count, scan_ok = purge_expired_msgs(session, index)
        assert scan_ok is True
        assert count == 0  # delete failed, so count stays 0


# ---------------------------------------------------------------------------
# check_messages — inline lazy-delete integration
# ---------------------------------------------------------------------------


class TestCheckMessagesLazyDelete:
    def _call(self, **kwargs) -> dict:
        async def _go() -> dict:
            async with Client(mcp) as client:
                result = await client.call_tool('check_messages', kwargs)
                return json.loads(result.data)

        return _run(_go())

    def test_check_messages_deletes_expired_from_zenoh(self, tmp_path: Path) -> None:
        """check_messages deletes expired messages from Zenoh storage (not just filters them)."""
        _reset_index(tmp_path)
        expired_key = 'msg/mesh/inbox/session/lazy-sess/expired123'
        expired_msg = _make_msg(
            session_id='lazy-sess',
            expires_at=_past(1),
        )
        reply = _make_zenoh_reply(expired_msg, key=expired_key)

        mock_session = MagicMock()
        mock_session.get.return_value = [reply]

        with (
            patch('kioku_mesh.mcp_server._get_zenoh_session', return_value=mock_session),
            patch('kioku_mesh.mcp_server.get_session_id', return_value='lazy-sess'),
            patch('kioku_mesh.mcp_server.state_dir', return_value=tmp_path),
        ):
            result = self._call()

        # Expired message must NOT appear in results
        assert result['count'] == 0
        # AND must be deleted from Zenoh storage
        mock_session.delete.assert_called_once_with(expired_key)

    def test_check_messages_does_not_delete_live_messages(self, tmp_path: Path) -> None:
        """check_messages does not delete non-expired messages from Zenoh."""
        _reset_index(tmp_path)
        live_key = 'msg/mesh/inbox/session/live-sess/live456'
        live_msg = _make_msg(
            session_id='live-sess',
            expires_at=_future(900),
        )
        reply = _make_zenoh_reply(live_msg, key=live_key)

        mock_session = MagicMock()
        mock_session.get.return_value = [reply]

        with (
            patch('kioku_mesh.mcp_server._get_zenoh_session', return_value=mock_session),
            patch('kioku_mesh.mcp_server.get_session_id', return_value='live-sess'),
            patch('kioku_mesh.mcp_server.state_dir', return_value=tmp_path),
        ):
            result = self._call()

        assert result['count'] == 1
        mock_session.delete.assert_not_called()

    def test_check_messages_include_expired_is_readonly(self, tmp_path: Path) -> None:
        """With include_expired=True, expired messages are returned but NOT deleted (read-only)."""
        _reset_index(tmp_path)
        expired_key = 'msg/mesh/inbox/session/dbg-sess/expdbg'
        expired_msg = _make_msg(
            session_id='dbg-sess',
            expires_at=_past(1),
        )
        reply = _make_zenoh_reply(expired_msg, key=expired_key)

        mock_session = MagicMock()
        mock_session.get.return_value = [reply]

        with (
            patch('kioku_mesh.mcp_server._get_zenoh_session', return_value=mock_session),
            patch('kioku_mesh.mcp_server.get_session_id', return_value='dbg-sess'),
            patch('kioku_mesh.mcp_server.state_dir', return_value=tmp_path),
        ):
            result = self._call(include_expired=True)

        # Expired message is returned for debugging
        assert result['count'] == 1
        # But NOT deleted — include_expired=True is read-only (C1 fix)
        mock_session.delete.assert_not_called()


# ---------------------------------------------------------------------------
# purge_expired_messages MCP tool
# ---------------------------------------------------------------------------


class TestPurgeExpiredMessagesTool:
    def _call(self) -> str:
        async def _go() -> str:
            async with Client(mcp) as client:
                result = await client.call_tool('purge_expired_messages', {})
                return result.data

        return _run(_go())

    def test_tool_registered_in_mcp(self) -> None:
        async def _go() -> list[str]:
            async with Client(mcp) as client:
                tools = await client.list_tools()
                return [t.name for t in tools]

        names = _run(_go())
        assert 'purge_expired_messages' in names

    def test_purge_tool_returns_count(self, tmp_path: Path) -> None:
        _reset_index(tmp_path)
        expired_key = 'msg/mesh/inbox/session/tool-sess/zzz'
        expired_msg = _make_msg(expires_at=_past(1))
        reply = _make_zenoh_reply(expired_msg, key=expired_key)

        mock_session = MagicMock()
        mock_session.get.return_value = [reply]

        with (
            patch('kioku_mesh.mcp_server._get_zenoh_session', return_value=mock_session),
            patch('kioku_mesh.mcp_server.state_dir', return_value=tmp_path),
        ):
            result = self._call()

        assert 'purged' in result
        assert '1' in result
        mock_session.delete.assert_called_once_with(expired_key)

    def test_purge_tool_zenoh_unavailable(self, tmp_path: Path) -> None:
        _reset_index(tmp_path)
        with (
            patch('kioku_mesh.mcp_server._get_zenoh_session', side_effect=RuntimeError('no zenoh')),
            patch('kioku_mesh.mcp_server.state_dir', return_value=tmp_path),
        ):
            result = self._call()

        assert 'purge failed' in result


# ---------------------------------------------------------------------------
# B-B24 / B-B25 (Refs #361)
# ---------------------------------------------------------------------------


class TestTtlOnlyPurge:
    def _ttl_msg(self, ttl_sec: int, created_at: datetime) -> Message:
        return Message(
            sender_id='s',
            scope='mesh',
            payload={},
            body='x',
            created_at=created_at,
            expires_at=None,
            ttl_sec=ttl_sec,
        )

    def test_ttl_only_message_is_purged_after_deadline(self, tmp_path: Path) -> None:
        index = LocalMessageIndex(tmp_path / 'inbox.db')
        msg = self._ttl_msg(10, _utc_now())
        index.register_or_classify(msg, 'sess')
        assert index.purge_expired(now=_future(60)) == 1
        assert index.find_scope(msg.msg_id, 'sess') is None

    def test_ttl_only_message_kept_before_deadline(self, tmp_path: Path) -> None:
        index = LocalMessageIndex(tmp_path / 'inbox.db')
        msg = self._ttl_msg(900, _utc_now())
        index.register_or_classify(msg, 'sess')
        assert index.purge_expired(now=_future(60)) == 0
        assert index.find_scope(msg.msg_id, 'sess') == 'mesh'

    def test_expires_at_takes_precedence_over_ttl(self, tmp_path: Path) -> None:
        index = LocalMessageIndex(tmp_path / 'inbox.db')
        msg = self._ttl_msg(10, _utc_now())
        msg.expires_at = _future(900)
        index.register_or_classify(msg, 'sess')
        assert index.purge_expired(now=_future(60)) == 0

    def test_legacy_db_without_ttl_column_is_migrated(self, tmp_path: Path) -> None:
        import sqlite3

        db = tmp_path / 'inbox.db'
        LocalMessageIndex(db)
        conn = sqlite3.connect(db)
        conn.execute('ALTER TABLE messages DROP COLUMN ttl_sec')
        conn.execute('DELETE FROM messaging_schema_version')
        conn.execute('INSERT INTO messaging_schema_version (version) VALUES (4)')
        conn.commit()
        conn.close()
        index = LocalMessageIndex(db)
        msg = self._ttl_msg(10, _utc_now())
        index.register_or_classify(msg, 'sess')
        assert index.purge_expired(now=_future(60)) == 1


class TestMissingCreatedAt:
    def test_from_json_rejects_missing_created_at(self) -> None:
        raw = json.loads(Message(sender_id='s', scope='mesh', payload={}, body='x', ttl_sec=1).to_json())
        del raw['created_at']
        with pytest.raises(ValueError, match='created_at'):
            Message.from_json(json.dumps(raw))

    @pytest.mark.parametrize('ttl_sec', [None, 3600])
    def test_from_json_rejects_missing_created_at_without_expiry(self, ttl_sec: int | None) -> None:
        """No expires_at: rejected whether or not ttl_sec is set (ttl needs created_at)."""
        raw = json.loads(Message(sender_id='s', scope='mesh', payload={}, body='x').to_json())
        del raw['created_at']
        raw['expires_at'] = None
        raw['ttl_sec'] = ttl_sec
        with pytest.raises(ValueError, match='created_at'):
            Message.from_json(json.dumps(raw))

    def test_from_json_accepts_missing_created_at_with_expires_at(self) -> None:
        raw = json.loads(Message(sender_id='s', scope='mesh', payload={}, body='x').to_json())
        del raw['created_at']
        raw['expires_at'] = _past(3600).strftime('%Y-%m-%dT%H:%M:%S.%fZ')
        raw['ttl_sec'] = None
        msg = Message.from_json(json.dumps(raw))
        from kioku_mesh.messaging.models import is_expired

        assert is_expired(msg) is True

    def test_purge_deletes_expired_message_without_created_at(self, tmp_path: Path) -> None:
        raw = json.loads(_make_msg(expires_at=_past(3600)).to_json())
        del raw['created_at']
        reply = MagicMock()
        reply.ok = MagicMock()
        reply.ok.key_expr = 'msg/mesh/inbox/session/s/nocreated'
        reply.ok.payload.to_bytes.return_value = json.dumps(raw).encode('utf-8')
        session = MagicMock()
        session.get.return_value = [reply]
        index = LocalMessageIndex(tmp_path / 'messaging' / 'inbox.db')

        count, scan_ok = purge_expired_msgs(session, index)

        assert scan_ok is True
        assert count == 1
        session.delete.assert_called_once_with('msg/mesh/inbox/session/s/nocreated')

    def test_expiry_boundary_is_inclusive(self) -> None:
        from unittest.mock import patch as _patch

        from kioku_mesh.messaging import models as models_mod

        deadline = datetime(2030, 1, 1, tzinfo=timezone.utc)
        msg = Message(sender_id='s', scope='mesh', payload={}, body='x', expires_at=deadline)

        class _FrozenDT(datetime):
            @classmethod
            def now(cls, tz=None):  # noqa: ANN001, ANN206
                return deadline

        with _patch.object(models_mod, 'datetime', _FrozenDT):
            assert models_mod.is_expired(msg) is True
