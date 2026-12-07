"""Regression tests for #349 A-B10 (silent trim) and A-B11 (state dir / DB permissions)."""

from __future__ import annotations

import logging
import os
from pathlib import Path
import sqlite3
import stat

import pytest

from kioku_mesh.core.identity import state_dir
from kioku_mesh.memory import pending_queue
from kioku_mesh.memory.local_raw_store import LocalRawStore


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


@pytest.fixture
def state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv('KIOKU_MESH_STATE_DIR', str(tmp_path / 'state'))
    old = os.umask(0o022)
    yield tmp_path / 'state'
    os.umask(old)


def _enqueue(kind: str, i: int) -> None:
    key = f'k/{kind}/{i:05d}'
    pending_queue._enqueue_pending_put(kind, key, f'obs-{i}', '{}')  # noqa: SLF001


def _kinds() -> dict[str, int]:
    conn = sqlite3.connect(pending_queue._pending_puts_db_path())  # noqa: SLF001
    try:
        return dict(conn.execute('SELECT kind, COUNT(*) FROM pending_puts GROUP BY kind').fetchall())
    finally:
        conn.close()


def test_trim_logs_dropped_counts_by_kind(state: Path, caplog: pytest.LogCaptureFixture) -> None:
    for i in range(1000):
        _enqueue('observation', i)
    with caplog.at_level(logging.WARNING, logger=pending_queue.log.name):
        for i in range(5):
            _enqueue('observation', 2000 + i)
    msgs = [r.getMessage() for r in caplog.records if 'trim' in r.getMessage() or 'dropped' in r.getMessage()]
    assert msgs, caplog.text
    assert len(msgs) == 5
    assert all('dropped 1 ' in m and 'observation=1' in m for m in msgs)


def test_trim_keeps_tombstones_over_observations(state: Path) -> None:
    # Oldest rows are tombstones; they must survive while observations are dropped.
    for i in range(3):
        _enqueue('tombstone', i)
    for i in range(1000):
        _enqueue('observation', i)
    kinds = _kinds()
    assert kinds['tombstone'] == 3
    assert kinds['observation'] == 997


def test_state_dir_is_owner_only(state: Path) -> None:
    d = state_dir()
    assert _mode(d) & 0o077 == 0


def test_existing_loose_state_dir_is_tightened(state: Path) -> None:
    state.mkdir(parents=True)
    os.chmod(state, 0o755)
    state_dir()
    assert _mode(state) == 0o700


def test_pending_db_is_owner_only(state: Path) -> None:
    _enqueue('observation', 1)
    assert _mode(Path(pending_queue._pending_puts_db_path())) == 0o600  # noqa: SLF001


def test_existing_loose_pending_db_is_tightened(state: Path) -> None:
    state.mkdir(parents=True)
    db = Path(pending_queue._pending_puts_db_path())  # noqa: SLF001
    sqlite3.connect(str(db)).close()
    os.chmod(db, 0o644)
    _enqueue('observation', 1)
    assert _mode(db) == 0o600


def test_raw_db_is_owner_only(state: Path) -> None:
    db = state / 'local' / 'raw.db'
    LocalRawStore(db)
    assert _mode(db) == 0o600
    assert _mode(db.parent) & 0o077 == 0


def test_existing_loose_raw_db_is_tightened(state: Path) -> None:
    db = state / 'raw.db'
    state.mkdir(parents=True)
    sqlite3.connect(str(db)).close()
    os.chmod(db, 0o644)
    LocalRawStore(db)
    assert _mode(db) == 0o600
