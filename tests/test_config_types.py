"""Type checks on values read from ``~/.config/kioku-mesh/config.yaml``."""

from __future__ import annotations

from pathlib import Path
from typing import Callable

import pytest

from kioku_mesh.core.config import get_backend_mode
from kioku_mesh.core.config import get_messaging_tmux_adapter_config
from kioku_mesh.core.config import MessagingTmuxAdapterConfig


@pytest.fixture
def write_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Callable[[str], None]:
    monkeypatch.setenv('XDG_CONFIG_HOME', str(tmp_path / 'xdg'))
    monkeypatch.delenv('KIOKU_MESH_BACKEND', raising=False)
    config_dir = tmp_path / 'xdg' / 'kioku-mesh'
    config_dir.mkdir(parents=True)

    def _write(text: str) -> None:
        (config_dir / 'config.yaml').write_text(text, encoding='utf-8')

    return _write


# -- tmux adapter -------------------------------------------------------------


def test_tmux_valid_config_is_read_as_is(write_config: Callable[[str], None]) -> None:
    write_config(
        'messaging:\n'
        '  tmux:\n'
        '    enabled: true\n'
        "    pane_allowlist: ['%1', '%2']\n"
        '    sender_allowlist: [alice]\n'
        '    scope_allowlist: [user, team]\n'
        '    max_body_bytes: 4096\n'
    )
    assert get_messaging_tmux_adapter_config() == MessagingTmuxAdapterConfig(
        enabled=True,
        pane_allowlist=['%1', '%2'],
        sender_allowlist=['alice'],
        scope_allowlist=['user', 'team'],
        max_body_bytes=4096,
    )


def test_tmux_missing_section_is_default(write_config: Callable[[str], None]) -> None:
    write_config('backend: local\n')
    assert get_messaging_tmux_adapter_config() == MessagingTmuxAdapterConfig()


@pytest.mark.parametrize('value', ['"false"', '"true"', '"no"', '1', '0', '[true]'])
def test_tmux_enabled_requires_a_real_bool(write_config: Callable[[str], None], value: str) -> None:
    write_config(f'messaging:\n  tmux:\n    enabled: {value}\n')
    assert get_messaging_tmux_adapter_config().enabled is False


def test_tmux_string_allowlist_is_not_split_into_chars(write_config: Callable[[str], None]) -> None:
    write_config("messaging:\n  tmux:\n    pane_allowlist: '%1'\n    sender_allowlist: alice\n")
    cfg = get_messaging_tmux_adapter_config()
    assert cfg.pane_allowlist == []
    assert cfg.sender_allowlist == []


def test_tmux_allowlist_with_non_string_items_falls_back(write_config: Callable[[str], None]) -> None:
    write_config('messaging:\n  tmux:\n    scope_allowlist: [user, 1, null]\n')
    assert get_messaging_tmux_adapter_config().scope_allowlist == ['user']


@pytest.mark.parametrize('value', ['big', '"4096"', '1.5', 'true', '[1]'])
def test_tmux_non_int_max_body_bytes_falls_back(write_config: Callable[[str], None], value: str) -> None:
    write_config(f'messaging:\n  tmux:\n    max_body_bytes: {value}\n')
    assert get_messaging_tmux_adapter_config().max_body_bytes == 8192


@pytest.mark.parametrize('value', ['true', '1', 'on', '[tmux]'])
def test_tmux_scalar_messaging_section_is_default(write_config: Callable[[str], None], value: str) -> None:
    write_config(f'messaging: {value}\n')
    assert get_messaging_tmux_adapter_config() == MessagingTmuxAdapterConfig()


def test_tmux_scalar_tmux_section_is_default(write_config: Callable[[str], None]) -> None:
    write_config('messaging:\n  tmux: true\n')
    assert get_messaging_tmux_adapter_config() == MessagingTmuxAdapterConfig()


# -- backend ------------------------------------------------------------------


def test_backend_null_is_default(write_config: Callable[[str], None]) -> None:
    write_config('backend:\n')
    assert get_backend_mode() == 'zenoh'


def test_backend_non_string_is_default(write_config: Callable[[str], None]) -> None:
    write_config('backend: [local]\n')
    assert get_backend_mode() == 'zenoh'


def test_backend_string_is_read(write_config: Callable[[str], None]) -> None:
    write_config('backend: local\n')
    assert get_backend_mode() == 'local'
