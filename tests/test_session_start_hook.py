"""The shipped SessionStart hook must call a CLI that the package really installs (B-B34)."""

from __future__ import annotations

from pathlib import Path
import re
import tomllib

ROOT = Path(__file__).resolve().parent.parent
HOOK = ROOT / 'scripts' / 'hooks' / 'session-start.sh'


def _installed_scripts() -> set[str]:
    data = tomllib.loads((ROOT / 'pyproject.toml').read_text(encoding='utf-8'))
    return set(data['project']['scripts'])


def test_hook_calls_a_command_listed_in_project_scripts() -> None:
    text = HOOK.read_text(encoding='utf-8')
    called = re.findall(r'^\s*([a-z][\w-]*)\s+search\b', text, flags=re.MULTILINE)
    assert called, 'hook no longer calls a `<cli> search` command'
    assert set(called) <= _installed_scripts()


def test_hook_has_no_retired_mesh_mem_name() -> None:
    assert 'mesh-mem' not in HOOK.read_text(encoding='utf-8')
