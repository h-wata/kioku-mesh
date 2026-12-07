"""Regression tests for the shipped docker-compose / zenohd.docker defaults."""

from __future__ import annotations

from pathlib import Path
import re

import yaml

ROOT = Path(__file__).parent.parent
COMPOSE = ROOT / 'docker-compose.yaml'
ZENOHD_DOCKER = ROOT / 'config' / 'zenohd.docker.json5'


def _active_lines(path: Path) -> list[str]:
    """Return config lines with // comments removed."""
    return [re.sub(r'//.*$', '', line) for line in path.read_text(encoding='utf-8').splitlines()]


def test_compose_ports_bind_loopback_only() -> None:
    data = yaml.safe_load(COMPOSE.read_text(encoding='utf-8'))
    ports = data['services']['zenohd']['ports']
    assert ports, 'expected at least the zenoh port to be published'
    for port in ports:
        assert str(port).startswith('127.0.0.1:'), f'port {port!r} must bind 127.0.0.1'


def test_compose_does_not_publish_rest_port() -> None:
    data = yaml.safe_load(COMPOSE.read_text(encoding='utf-8'))
    ports = [str(p) for p in data['services']['zenohd']['ports']]
    assert not any('8000' in p for p in ports)


def test_zenohd_docker_rest_plugin_disabled_by_default() -> None:
    active = '\n'.join(_active_lines(ZENOHD_DOCKER))
    assert not re.search(r'\brest\s*:', active)
    assert 'http_port' not in active


def test_zenohd_docker_optin_rest_guidance_is_reachable() -> None:
    text = ZENOHD_DOCKER.read_text(encoding='utf-8')
    http_port = re.search(r'rest:\s*\{\s*http_port:\s*"([^"]+)"', text)
    assert http_port, 'opt-in guidance must show the rest http_port'
    host, _, container_port = http_port.group(1).rpartition(':')
    assert host not in ('127.0.0.1', 'localhost', '::1'), 'container loopback is unreachable from published ports'
    ports = re.search(r'"(127\.0\.0\.1):(\d+):(\d+)"', text)
    assert ports, 'opt-in guidance must show a loopback-only compose ports example'
    assert ports.group(3) == container_port
