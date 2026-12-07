"""Owner-only permissions for the messaging inbox DB and its recovery backup."""

from __future__ import annotations

import os
from pathlib import Path
import stat

import pytest

from kioku_mesh.messaging import orphan_acks
from kioku_mesh.messaging.local_index import LocalMessageIndex


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


@pytest.fixture
def loose_umask() -> object:
    old = os.umask(0o002)
    yield
    os.umask(old)


def test_inbox_db_and_dir_are_owner_only(tmp_path: Path, loose_umask: object) -> None:
    db = tmp_path / 'state' / 'inbox.db'
    LocalMessageIndex(db)
    assert _mode(db) == 0o600
    assert _mode(db.parent) & 0o077 == 0


def test_existing_loose_inbox_db_is_tightened(tmp_path: Path, loose_umask: object) -> None:
    db = tmp_path / 'inbox.db'
    db.touch()
    os.chmod(db, 0o644)
    LocalMessageIndex(db)
    assert _mode(db) == 0o600


def test_recovery_backup_is_owner_only(tmp_path: Path, loose_umask: object) -> None:
    db = tmp_path / 'inbox.db'
    LocalMessageIndex(db)
    backup = tmp_path / 'bk' / 'inbox.bak'
    orphan_acks.create_backup(db, backup)
    assert _mode(backup) == 0o600
    assert _mode(backup.parent) & 0o077 == 0


def _symlinked(tmp_path: Path, name: str) -> tuple[Path, Path]:
    target = tmp_path / f'{name}.target'
    target.write_bytes(b'keep me')
    os.chmod(target, 0o644)
    link = tmp_path / name
    link.symlink_to(target)
    return link, target


def test_inbox_db_symlink_is_not_followed(tmp_path: Path) -> None:
    link, target = _symlinked(tmp_path, 'inbox.db')
    with pytest.raises(OSError):
        LocalMessageIndex(link)
    assert _mode(target) == 0o644
    assert target.read_bytes() == b'keep me'


def test_backup_symlink_is_not_followed(tmp_path: Path) -> None:
    db = tmp_path / 'inbox.db'
    LocalMessageIndex(db)
    link, target = _symlinked(tmp_path, 'backup.bak')
    with pytest.raises(OSError):
        orphan_acks.create_backup(db, link)
    assert _mode(target) == 0o644
    assert target.read_bytes() == b'keep me'
