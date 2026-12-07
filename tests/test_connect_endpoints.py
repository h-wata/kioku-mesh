"""ZENOH_CONNECT -> JSON5 ``connect/endpoints`` assembly and the PyYAML dependency (#362)."""

from __future__ import annotations

import json
from pathlib import Path
import tomllib
from typing import Any

import pytest
import zenoh

from kioku_mesh import doctor
from kioku_mesh.core import transport
from kioku_mesh.core.transport import build_connect_endpoints_json


class _RecordingConfig:
    """Stand-in for ``zenoh.Config`` that records every ``insert_json5`` call."""

    instances: list[_RecordingConfig] = []

    def __init__(self) -> None:
        self.inserted: dict[str, str] = {}
        _RecordingConfig.instances.append(self)

    def insert_json5(self, key: str, value: str) -> None:
        self.inserted[key] = value


@pytest.fixture
def recording_config(monkeypatch: pytest.MonkeyPatch) -> type[_RecordingConfig]:
    _RecordingConfig.instances = []
    monkeypatch.setattr(zenoh, 'Config', _RecordingConfig)
    monkeypatch.setattr(zenoh, 'open', lambda cfg: cfg)
    return _RecordingConfig


@pytest.mark.parametrize(
    ('raw', 'expected'),
    [
        ('tcp/a:1', ['tcp/a:1']),
        ('tcp/a:1"] evil ["x', ['tcp/a:1"] evil ["x']),
        ('tcp/a\\b:1', ['tcp/a\\b:1']),
        ('tcp/a:1,tcp/b:2', ['tcp/a:1', 'tcp/b:2']),
        (' tcp/a:1 , tcp/b:2 ,', ['tcp/a:1', 'tcp/b:2']),
    ],
)
def test_build_connect_endpoints_json_round_trips(raw: str, expected: list[str]) -> None:
    assert json.loads(build_connect_endpoints_json(raw)) == expected


@pytest.mark.parametrize('raw', ['', '   ', None])
def test_build_connect_endpoints_json_empty_uses_default(raw: str | None) -> None:
    assert json.loads(build_connect_endpoints_json(raw)) == ['tcp/localhost:7447']


def test_open_session_does_not_let_quotes_add_endpoints(
    monkeypatch: pytest.MonkeyPatch, recording_config: type[_RecordingConfig]
) -> None:
    monkeypatch.setenv('ZENOH_CONNECT', 'tcp/a:1"] evil ["x')
    transport._open_session()
    value = recording_config.instances[-1].inserted['connect/endpoints']
    assert json.loads(value) == ['tcp/a:1"] evil ["x']


def test_open_session_empty_env_falls_back_to_default(
    monkeypatch: pytest.MonkeyPatch, recording_config: type[_RecordingConfig]
) -> None:
    monkeypatch.setenv('ZENOH_CONNECT', '')
    transport._open_session()
    value = recording_config.instances[-1].inserted['connect/endpoints']
    assert json.loads(value) == ['tcp/localhost:7447']


def test_doctor_embedded_router_uses_shared_builder(
    monkeypatch: pytest.MonkeyPatch, recording_config: type[_RecordingConfig]
) -> None:
    class _Session:
        class info:  # noqa: N801
            @staticmethod
            def routers_zid() -> list[Any]:
                return []

        def close(self) -> None:
            pass

    monkeypatch.setattr(zenoh, 'open', lambda cfg: _Session())
    sentinel = '["via-shared-builder"]'
    monkeypatch.setattr('kioku_mesh.core.transport.build_connect_endpoints_json', lambda raw: sentinel)
    doctor.check_embedded_router('tcp/127.0.0.1:17447', connect=lambda *_a: None)
    assert recording_config.instances[-1].inserted['connect/endpoints'] == sentinel


def test_pyyaml_is_a_required_dependency() -> None:
    pyproject = tomllib.loads((Path(__file__).resolve().parent.parent / 'pyproject.toml').read_text(encoding='utf-8'))
    names = {
        dep.split('>')[0].split('=')[0].split('<')[0].split('[')[0].strip().lower()
        for dep in pyproject['project']['dependencies']
    }
    assert 'pyyaml' in names
