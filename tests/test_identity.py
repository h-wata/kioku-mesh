"""Unit tests for mesh_mem.identity caching and atomicity."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import pathlib
import shlex

import pytest

from kioku_mesh import identity
from kioku_mesh.identity import _sanitize_key_segment
from kioku_mesh.identity import IdentitySource
from kioku_mesh.identity import resolve_agent_family
from kioku_mesh.identity import resolve_client_id


def test_session_id_is_cached_across_calls() -> None:
    first = identity.get_session_id()
    second = identity.get_session_id()
    assert first == second


def test_pc_id_is_cached_across_calls() -> None:
    first = identity.get_pc_id()
    second = identity.get_pc_id()
    assert first == second


def test_get_pc_id_is_atomic_under_concurrent_first_call() -> None:
    """Concurrent first callers must agree on a single pc_id value."""
    identity.reset_caches()
    # Reset the in-process cache per thread before the race. The on-disk
    # O_CREAT|O_EXCL guard is the contract we are verifying; we emulate the
    # "fresh host" precondition by clearing the cache here.
    with ThreadPoolExecutor(max_workers=10) as pool:
        values = list(pool.map(lambda _: identity.get_pc_id(), range(10)))
    # Every caller should see the same pc_id.
    assert len(set(values)) == 1


def test_env_overrides_auto_generated_session_id(monkeypatch: pytest.MonkeyPatch) -> None:
    identity.reset_caches()
    monkeypatch.setenv('KIOKU_MESH_SESSION_ID', 'explicit-session-001')
    assert identity.get_session_id() == 'explicit-session-001'


def test_get_pc_id_reads_preexisting_valid_value(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Loser of the hard-link race must read the winner's fully-written value."""
    monkeypatch.setenv('KIOKU_MESH_STATE_DIR', str(tmp_path))
    identity.reset_caches()
    existing = 'deadbeefcafe1234abcd5678ef901234'  # pragma: allowlist secret
    (tmp_path / 'pc_id').write_text(existing + '\n')
    assert identity.get_pc_id() == existing


def test_get_pc_id_raises_on_empty_preexisting_file(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An empty pc_id (crashed-mid-write artifact) must not get cached as ''."""
    monkeypatch.setenv('KIOKU_MESH_STATE_DIR', str(tmp_path))
    identity.reset_caches()
    (tmp_path / 'pc_id').write_text('')
    with pytest.raises(RuntimeError) as excinfo:
        identity.get_pc_id()
    message = str(excinfo.value)
    assert str(tmp_path / 'pc_id') in message
    assert f'rm {shlex.quote(str(tmp_path / "pc_id"))}' in message
    assert 'regenerat' in message


def test_state_dir_env_override_wins(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """KIOKU_MESH_STATE_DIR overrides the per-OS platformdirs default."""
    monkeypatch.setenv('KIOKU_MESH_STATE_DIR', str(tmp_path))
    assert identity.state_dir() == tmp_path
    assert tmp_path.exists()


def test_state_dir_empty_env_falls_through_to_default(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Empty KIOKU_MESH_STATE_DIR falls through to the per-OS default.

    v0.2.0 treated an empty string as cwd; v0.2.1+ treats it as unset.
    """
    monkeypatch.setenv('KIOKU_MESH_STATE_DIR', '')
    fake_home = tmp_path / 'home'
    fake_home.mkdir()
    monkeypatch.setattr(pathlib.Path, 'home', classmethod(lambda cls: fake_home))
    monkeypatch.setattr('sys.platform', 'linux')

    result = identity.state_dir()

    expected = fake_home / '.local/share/kioku-mesh'
    assert result == expected
    assert expected.exists()


def test_state_dir_linux_ignores_xdg_data_home(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Linux state_dir() must return ~/.local/share/kioku-mesh even with XDG set.

    This preserves pre-v0.2.1 behavior so users who set XDG_DATA_HOME do
    not silently lose access to their existing pc_id / SQLite index
    after upgrade.
    """
    monkeypatch.delenv('KIOKU_MESH_STATE_DIR', raising=False)
    fake_home = tmp_path / 'home'
    fake_home.mkdir()
    monkeypatch.setattr(pathlib.Path, 'home', classmethod(lambda cls: fake_home))
    monkeypatch.setattr('sys.platform', 'linux')
    monkeypatch.setenv('XDG_DATA_HOME', str(tmp_path / 'xdg'))

    result = identity.state_dir()

    expected = fake_home / '.local/share/kioku-mesh'
    assert result == expected
    assert expected.exists()
    # Confirm XDG_DATA_HOME location was NOT used.
    assert not (tmp_path / 'xdg' / 'kioku-mesh').exists()


def test_state_dir_macos_uses_platformdirs(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """On macOS, state_dir() delegates to platformdirs.user_data_dir."""
    monkeypatch.delenv('KIOKU_MESH_STATE_DIR', raising=False)
    monkeypatch.setattr('sys.platform', 'darwin')
    fake_dir = tmp_path / 'mac-app-support'
    captured: dict[str, object] = {}

    def fake_user_data_dir(appname: str, *, appauthor: bool | None = False) -> str:
        captured['appname'] = appname
        captured['appauthor'] = appauthor
        return str(fake_dir)

    import platformdirs

    monkeypatch.setattr(platformdirs, 'user_data_dir', fake_user_data_dir)

    result = identity.state_dir()

    assert result == fake_dir
    assert fake_dir.exists()
    assert captured == {'appname': 'kioku-mesh', 'appauthor': False}


def test_state_dir_windows_uses_platformdirs(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """On Windows, state_dir() delegates to platformdirs.user_data_dir."""
    monkeypatch.delenv('KIOKU_MESH_STATE_DIR', raising=False)
    monkeypatch.setattr('sys.platform', 'win32')
    fake_dir = tmp_path / 'localappdata'
    captured: dict[str, object] = {}

    def fake_user_data_dir(appname: str, *, appauthor: bool | None = False) -> str:
        captured['appname'] = appname
        captured['appauthor'] = appauthor
        return str(fake_dir)

    import platformdirs

    monkeypatch.setattr(platformdirs, 'user_data_dir', fake_user_data_dir)

    result = identity.state_dir()

    assert result == fake_dir
    assert fake_dir.exists()
    assert captured == {'appname': 'kioku-mesh', 'appauthor': False}


# -- agent_family / client_id defaults & provenance (#82) -----------------------


def test_agent_family_env_set(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv('KIOKU_MESH_AGENT_FAMILY', 'claude')
    value, source = resolve_agent_family()
    assert value == 'claude'
    assert source is IdentitySource.ENV


def _clear_family_fallbacks(monkeypatch: pytest.MonkeyPatch) -> None:
    """Remove every source resolve_agent_family() consults below KIOKU_MESH_AGENT_FAMILY.

    The test process itself usually runs under an agent launcher (CLAUDECODE=1
    and friends), so the 'unknown' default is only observable once those
    markers are cleared.
    """
    for name in (
        'CLAUDECODE',
        'CLAUDE_CODE_ENTRYPOINT',
        'CODEX_SANDBOX',
        'CODEX_HOME',
        'GEMINI_CLI',
        'GEMINI_SANDBOX',
    ):
        monkeypatch.delenv(name, raising=False)


def test_agent_family_default_is_unknown(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv('KIOKU_MESH_AGENT_FAMILY', raising=False)
    _clear_family_fallbacks(monkeypatch)
    value, source = resolve_agent_family()
    assert value == 'unknown'
    assert source is IdentitySource.DEFAULT


def test_agent_family_treats_empty_env_as_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    """Empty KIOKU_MESH_AGENT_FAMILY falls through to the default rather than producing an empty key segment."""
    monkeypatch.setenv('KIOKU_MESH_AGENT_FAMILY', '   ')
    _clear_family_fallbacks(monkeypatch)
    value, source = resolve_agent_family()
    assert value == 'unknown'
    assert source is IdentitySource.DEFAULT


def test_client_id_env_set(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv('KIOKU_MESH_CLIENT_ID', 'claude-code')
    value, source = resolve_client_id()
    assert value == 'claude-code'
    assert source is IdentitySource.ENV


def test_client_id_default_is_user_at_host(monkeypatch: pytest.MonkeyPatch) -> None:
    """Env-unset default is ``<user>@<host_short>`` (searchable, complements pc_id)."""
    monkeypatch.delenv('KIOKU_MESH_CLIENT_ID', raising=False)
    monkeypatch.setenv('USER', 'alice')
    monkeypatch.setattr('kioku_mesh.identity.socket.gethostname', lambda: 'mbp-laptop.local')
    value, source = resolve_client_id()
    assert value == 'alice@mbp-laptop'
    assert source is IdentitySource.DEFAULT


def test_client_id_default_falls_back_when_user_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    """Container without USER / LOGNAME / USERNAME and a stub getpass still yields a usable default."""
    monkeypatch.delenv('KIOKU_MESH_CLIENT_ID', raising=False)
    monkeypatch.delenv('USER', raising=False)
    monkeypatch.delenv('LOGNAME', raising=False)
    monkeypatch.delenv('USERNAME', raising=False)

    def _raise() -> str:
        raise KeyError('no user')

    monkeypatch.setattr('kioku_mesh.identity.getpass.getuser', _raise)
    monkeypatch.setattr('kioku_mesh.identity.socket.gethostname', lambda: '')
    value, source = resolve_client_id()
    assert value == 'user@host'
    assert source is IdentitySource.DEFAULT


def test_client_id_default_sanitizes_zenoh_unsafe_chars(monkeypatch: pytest.MonkeyPatch) -> None:
    """A hostname containing Zenoh-reserved characters must not corrupt the key namespace."""
    monkeypatch.delenv('KIOKU_MESH_CLIENT_ID', raising=False)
    monkeypatch.setenv('USER', 'al/ice')  # pathological path separator
    monkeypatch.setattr('kioku_mesh.identity.socket.gethostname', lambda: 'host*name?.local')
    value, source = resolve_client_id()
    assert '/' not in value
    assert '*' not in value
    assert '?' not in value
    assert source is IdentitySource.DEFAULT


@pytest.mark.parametrize(
    ('raw', 'expected'),
    [
        ('alice', 'alice'),
        ('  alice  ', 'alice'),
        ('al/ice', 'al-ice'),
        ('al*ice', 'al-ice'),
        ('al?ice', 'al-ice'),
        ('al$ice', 'al-ice'),
        ('al#ice', 'al-ice'),
        ('al\nice', 'al-ice'),
        ('/', '-'),  # single-char input sanitizes to '-'; only empty results trigger fallback
        ('', 'fb'),
        ('   ', 'fb'),
    ],
)
def test_sanitize_key_segment(raw: str, expected: str) -> None:
    assert _sanitize_key_segment(raw, 'fb') == expected


# -- env / pc_id file values go through the same key-segment sanitizer ------------


@pytest.mark.parametrize('raw', ['a/b', 'x/**', 's/1?'])
def test_agent_family_env_is_sanitized(monkeypatch: pytest.MonkeyPatch, raw: str) -> None:
    monkeypatch.setenv('KIOKU_MESH_AGENT_FAMILY', raw)
    value, source = resolve_agent_family()
    assert value == _sanitize_key_segment(raw, 'unknown')
    assert not set(value) & {'/', '*', '?'}
    assert source is IdentitySource.ENV


@pytest.mark.parametrize('raw', ['a/b', 'x/**', 's/1?'])
def test_client_id_env_is_sanitized(monkeypatch: pytest.MonkeyPatch, raw: str) -> None:
    monkeypatch.setenv('KIOKU_MESH_CLIENT_ID', raw)
    value, source = resolve_client_id()
    assert value == _sanitize_key_segment(raw, 'user@host')
    assert not set(value) & {'/', '*', '?'}
    assert source is IdentitySource.ENV


@pytest.mark.parametrize('raw', ['a/b', 'x/**', 's/1?'])
def test_session_id_env_is_sanitized(monkeypatch: pytest.MonkeyPatch, raw: str) -> None:
    identity.reset_caches()
    monkeypatch.setenv('KIOKU_MESH_SESSION_ID', raw)
    value = identity.get_session_id()
    assert value == _sanitize_key_segment(raw, '')
    assert not set(value) & {'/', '*', '?'}


def test_session_id_env_blank_falls_back_to_generated(monkeypatch: pytest.MonkeyPatch) -> None:
    identity.reset_caches()
    monkeypatch.setenv('KIOKU_MESH_SESSION_ID', '   ')
    value = identity.get_session_id()
    assert value.strip() == value
    assert value


def test_pc_id_file_content_is_sanitized(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv('KIOKU_MESH_STATE_DIR', str(tmp_path))
    identity.reset_caches()
    (tmp_path / 'pc_id').write_text('a/b*c?\n')
    value = identity.get_pc_id()
    assert value == 'a-b-c-'
