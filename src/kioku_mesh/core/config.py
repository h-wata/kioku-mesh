"""Read and write ~/.config/kioku-mesh/config.yaml.

This config is separate from the zenohd JSON5 config and stores
kioku-mesh-specific runtime settings such as which backend to use.
"""

from __future__ import annotations

from dataclasses import dataclass
from dataclasses import field
import logging
import os
from pathlib import Path

from .paths import resolve_app_dir

_log = logging.getLogger(__name__)

try:
    import yaml
except ImportError:
    yaml = None  # type: ignore[assignment]


def _config_dir() -> Path:
    base = os.environ.get('XDG_CONFIG_HOME') or str(Path.home() / '.config')
    return resolve_app_dir(Path(base))


def _config_path() -> Path:
    return _config_dir() / 'config.yaml'


PROJECT_CONFIG_NAME = '.kioku-mesh.yaml'


def find_project_config(start: Path | None = None) -> Path | None:
    """Walk upward from ``start`` (default: cwd) looking for ``.kioku-mesh.yaml``.

    Returns the first match, searching ``start`` itself, then each parent
    up to the filesystem root (``.editorconfig`` style). ``None`` when no
    project config exists anywhere on the path.
    """
    cur = (start or Path.cwd()).resolve()
    for directory in (cur, *cur.parents):
        candidate = directory / PROJECT_CONFIG_NAME
        try:
            if candidate.is_file():
                return candidate
        except OSError:
            continue
    return None


def _read_project_config() -> dict:
    path = find_project_config()
    if path is None:
        return {}
    return _read_yaml(path)


def _read_yaml(path: Path) -> dict:
    if yaml is None:
        # Fallback: simple key: value line parser for the single-field case.
        out: dict = {}
        try:
            for line in path.read_text(encoding='utf-8').splitlines():
                line = line.strip()
                if not line or line.startswith('#'):
                    continue
                if ':' in line:
                    k, _, v = line.partition(':')
                    out[k.strip()] = v.strip()
        except OSError:
            pass
        return out
    try:
        data = yaml.safe_load(path.read_text(encoding='utf-8'))
    except (OSError, yaml.YAMLError):
        return {}
    return data if isinstance(data, dict) else {}


def get_user_id() -> str:
    """Return the configured user scope id for visibility-tiered writes.

    Priority (highest to lowest):
      1. ``KIOKU_MESH_USER_ID`` env var
      2. ``user_id:`` field in ``~/.config/kioku-mesh/config.yaml``
      3. ``''`` (unset)

    Deliberately NOT exposed as an MCP tool argument (ADR-0019, same
    philosophy as ADR-0004 identity): an LLM-supplied value could pollute
    the ``mem/user/{user_id}/**`` namespace. Note the value must match
    across all of one user's machines for their memories to converge.

    Also deliberately NOT read from the project-local ``.kioku-mesh.yaml``
    (unlike :func:`get_team_id` / :func:`get_default_visibility`): user_id
    identifies a person, and a file that may be committed to a repository
    must never be able to set it — otherwise anyone cloning a repo could
    have their writes land in (and pollute) someone else's user namespace.
    """
    env = os.environ.get('KIOKU_MESH_USER_ID', '').strip()
    if env:
        return env
    cfg = _read_yaml(_config_path())
    return str(cfg.get('user_id', '') or '').strip()


def get_team_id() -> str:
    """Return the configured team scope id.

    Priority (highest to lowest):
      1. ``KIOKU_MESH_TEAM_ID`` env var
      2. ``team_id:`` in the nearest project ``.kioku-mesh.yaml`` (cwd upward)
      3. ``team_id:`` in ``~/.config/kioku-mesh/config.yaml``
      4. ``''`` (unset)
    """
    env = os.environ.get('KIOKU_MESH_TEAM_ID', '').strip()
    if env:
        return env
    project = _read_project_config()
    val = str(project.get('team_id', '') or '').strip()
    if val:
        return val
    cfg = _read_yaml(_config_path())
    return str(cfg.get('team_id', '') or '').strip()


def get_default_visibility() -> str:
    """Return the default visibility for new writes.

    Priority (highest to lowest):
      1. ``KIOKU_MESH_DEFAULT_VISIBILITY`` env var
      2. ``default_visibility:`` in the nearest project ``.kioku-mesh.yaml``
         (searched from cwd upward — per-directory default, ADR-0019)
      3. ``default_visibility:`` in ``~/.config/kioku-mesh/config.yaml``
      4. ``'mesh'`` (Phase D default; was ``''`` legacy before v0.8)

    ADR-0029: the v0.8.x legacy write emergency escape hatch that used to
    fall back to legacy (empty) visibility here was removed in v1.0.
    """
    env = os.environ.get('KIOKU_MESH_DEFAULT_VISIBILITY', '').strip()
    if env:
        return env
    project = _read_project_config()
    val = str(project.get('default_visibility', '') or '').strip()
    if val:
        return val
    cfg = _read_yaml(_config_path())
    val = str(cfg.get('default_visibility', '') or '').strip()
    if val:
        return val
    return 'mesh'


def resolve_write_visibility(explicit: str = '') -> tuple[str, str]:
    """Resolve ``(visibility, scope_id)`` for a new write.

    ``explicit`` (a tool/CLI argument) wins over the configured default.
    Scoped tiers resolve their scope id from config only:

      - ``user`` -> :func:`get_user_id` (must be configured)
      - ``team`` -> :func:`get_team_id` (must be configured)

    Raises ``ValueError`` with an actionable message when a scoped tier is
    requested without its id configured, or on an unknown visibility.
    """
    from .keyspace import VALID_VISIBILITIES
    from .keyspace import validate_scope_slug

    visibility = (explicit or get_default_visibility()).strip()
    if visibility not in VALID_VISIBILITIES:
        valid = sorted(v for v in VALID_VISIBILITIES if v)
        raise ValueError(f'visibility must be one of {valid} (or empty for legacy); got {visibility!r}')
    if visibility == 'user':
        user_id = get_user_id()
        if not user_id:
            raise ValueError(
                "visibility 'user' requires a user_id: set KIOKU_MESH_USER_ID or add "
                "'user_id: <slug>' to ~/.config/kioku-mesh/config.yaml (use the same value on all your machines)"
            )
        validate_scope_slug(visibility, user_id)
        return visibility, user_id
    if visibility == 'team':
        team_id = get_team_id()
        if not team_id:
            raise ValueError(
                "visibility 'team' requires a team_id: set KIOKU_MESH_TEAM_ID or add "
                "'team_id: <slug>' to .kioku-mesh.yaml (project) or ~/.config/kioku-mesh/config.yaml"
            )
        validate_scope_slug(visibility, team_id)
        return visibility, team_id
    return visibility, ''


def format_visibility(visibility: str, scope_id: str) -> str:
    """Human-readable effective visibility for save responses.

    ADR-0019 trust mitigation: every save response must surface the
    effective scope (the project ``.kioku-mesh.yaml`` can change where a
    write lands, so agent and human alike see it on each save).

      - ``('', '')``          -> ``'legacy'``
      - ``('mesh', '')``      -> ``'mesh'``
      - ``('user', 'hwata')`` -> ``'user/hwata'``
    """
    if not visibility:
        return 'legacy'
    if scope_id:
        return f'{visibility}/{scope_id}'
    return visibility


def get_storage_scopes() -> list | None:
    """Return the raw ``storage_scopes`` list from the host-global config.

    Host-global only, on purpose: which scopes a *host* stores is an
    operator decision tied to that machine's zenohd storages, so a
    project-local (possibly committed) ``.kioku-mesh.yaml`` must not be able
    to change it. Returns ``None`` when the key is absent, which
    :func:`kioku_mesh.core.scope.resolve_storage_scopes` reads as the
    pre-Phase-E default of mesh only. Validation lives there, so a
    malformed value still reaches the caller as an actionable error.

    Read fresh on every call (no caching) so a long-lived MCP process picks
    up a config edit without a restart.
    """
    cfg = _read_yaml(_config_path())
    if 'storage_scopes' not in cfg:
        return None
    return cfg.get('storage_scopes')


def get_backend_mode() -> str:
    """Return the configured backend mode.

    Priority (highest to lowest):
      1. ``KIOKU_MESH_BACKEND`` env var
      2. ``backend:`` field in ``~/.config/kioku-mesh/config.yaml``
      3. Default: ``'zenoh'``
    """
    env = os.environ.get('KIOKU_MESH_BACKEND', '').strip()
    if env:
        return env
    cfg = _read_yaml(_config_path())
    value = cfg.get('backend')
    if value is None:
        return 'zenoh'
    if not isinstance(value, str):
        _log.warning("config.yaml: backend must be a string, got %s; using 'zenoh'", type(value).__name__)
        return 'zenoh'
    return value.strip() or 'zenoh'


def write_local_config() -> Path:
    """Write config.yaml with ``backend: local`` and return the path."""
    path = _config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('backend: local\n', encoding='utf-8')
    return path


@dataclass
class MessagingTmuxAdapterConfig:
    """Config for the opt-in tmux send-keys delivery adapter (ADR-0022 Phase 3).

    Default off — ``enabled`` must be explicitly set to ``True`` in config;
    no pane injection occurs otherwise.

    ``max_body_bytes`` is the UTF-8 byte cap for tmux injection (Issue #202);
    over-limit bodies are dropped, never truncated. It must stay equal to
    ``kioku_mesh.messaging.limits.MAX_TMUX_BODY_BYTES`` — core must not import
    messaging (ADR-0023), so the value is duplicated here and
    ``tests/test_messaging_limits.py`` asserts the two stay in sync.
    """

    enabled: bool = False
    pane_allowlist: list[str] = field(default_factory=list)
    sender_allowlist: list[str] = field(default_factory=list)
    scope_allowlist: list[str] = field(default_factory=lambda: ['user'])
    max_body_bytes: int = 8192  # 8 KiB — keep in sync with messaging.limits.MAX_TMUX_BODY_BYTES


def _section(parent: dict, key: str, where: str) -> dict:
    """Return ``parent[key]`` when it is a mapping; ``{}`` (with a warning) otherwise."""
    value = parent.get(key)
    if value is None:
        return {}
    if not isinstance(value, dict):
        _log.warning('config.yaml: %s must be a mapping, got %s; ignoring it', where, type(value).__name__)
        return {}
    return value


def _typed_bool(section: dict, key: str, default: bool, where: str) -> bool:
    """Return ``section[key]`` if it is a real bool; ``default`` (with a warning) otherwise.

    ``bool('false')`` is True, so a quoted YAML value must not be coerced.
    """
    value = section.get(key)
    if value is None:
        return default
    if not isinstance(value, bool):
        _log.warning('config.yaml: %s must be true or false, got %r; using %r', where, value, default)
        return default
    return value


def _typed_int(section: dict, key: str, default: int, where: str) -> int:
    """Return ``section[key]`` if it is an int (not a bool); ``default`` (with a warning) otherwise."""
    value = section.get(key)
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int):
        _log.warning('config.yaml: %s must be an integer, got %r; using %r', where, value, default)
        return default
    return value


def _typed_str_list(section: dict, key: str, default: list[str], where: str) -> list[str]:
    """Return ``section[key]`` if it is a list of strings; a copy of ``default`` (with a warning) otherwise.

    ``list('%1')`` would split a string into characters, so a bare string is
    rejected rather than converted.
    """
    value = section.get(key)
    if value is None:
        return list(default)
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        _log.warning('config.yaml: %s must be a list of strings, got %r; using %r', where, value, default)
        return list(default)
    return list(value)


def get_messaging_tmux_adapter_config() -> MessagingTmuxAdapterConfig:
    """Read tmux adapter config from global config YAML; defaults to all-off.

    A value of the wrong type is logged and replaced by its default, so a
    malformed entry can only make the adapter more restrictive, never enable it.
    """
    cfg = _read_yaml(_config_path())
    messaging = _section(cfg, 'messaging', 'messaging')
    tmux = _section(messaging, 'tmux', 'messaging.tmux')
    return MessagingTmuxAdapterConfig(
        enabled=_typed_bool(tmux, 'enabled', False, 'messaging.tmux.enabled'),
        pane_allowlist=_typed_str_list(tmux, 'pane_allowlist', [], 'messaging.tmux.pane_allowlist'),
        sender_allowlist=_typed_str_list(tmux, 'sender_allowlist', [], 'messaging.tmux.sender_allowlist'),
        scope_allowlist=_typed_str_list(tmux, 'scope_allowlist', ['user'], 'messaging.tmux.scope_allowlist'),
        max_body_bytes=_typed_int(tmux, 'max_body_bytes', 8192, 'messaging.tmux.max_body_bytes'),
    )
