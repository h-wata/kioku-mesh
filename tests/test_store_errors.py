"""Reply.err / retry error-path tests using a mock zenoh session.

Covers the three scenarios Codex flagged as required for the
QueryErrorReply / _iter_ok_replies / with_retry path:

1. ok, ok, err      -> QueryErrorReply raised, search_observations fails
                       (does NOT silently return an empty / partial list)
2. err -> retry ok  -> one retryable failure is re-attempted and succeeds
3. err -> retry err -> final RuntimeError with __cause__ == QueryErrorReply

Phase 3 routes ``search_observations`` through the SQLite local index by
default; the zenoh retry path that these tests exercise is only entered
when ``KIOKU_MESH_DISABLE_INDEX=1``. Tests below force that env var so the
retry semantics under test are actually reachable.
"""

from __future__ import annotations

import threading
import time
from types import SimpleNamespace
from typing import Any

import pytest

from kioku_mesh import pending_queue
from kioku_mesh import store
from kioku_mesh import transport
from kioku_mesh.models import Observation
from kioku_mesh.store import QueryErrorReply


def _ok_reply(obs: Observation) -> SimpleNamespace:
    """Build a fake ``ok`` reply with a mesh-namespace key (ADR-0019 tiered format).

    ``key_expr`` is a plain canonical key string because the read paths
    validate ``str(ok.key_expr)`` against the keyspace parser before
    ingesting the payload (PR #177 Codex review). The payload tier must
    match the mesh-tier key, so an un-tiered ``obs`` is moved to ``mesh``.
    """
    if not obs.visibility:
        obs.visibility = 'mesh'
    ok = SimpleNamespace(
        key_expr=f'mem/mesh/obs/fake/k/p/s/{obs.observation_id}',
        payload=SimpleNamespace(to_string=lambda o=obs: o.to_json()),
    )
    return SimpleNamespace(ok=ok, err=None)


def _ok_legacy_reply(obs: Observation) -> SimpleNamespace:
    """Build a fake ``ok`` reply with a legacy ``mem/obs/...`` key.

    Used only by ADR-0019 Phase D gate tests that verify legacy keys are
    skipped when KIOKU_MESH_LEGACY_READ_FALLBACK is off.
    """
    ok = SimpleNamespace(
        key_expr=f'mem/obs/fake/k/p/s/{obs.observation_id}',
        payload=SimpleNamespace(to_string=lambda o=obs: o.to_json()),
    )
    return SimpleNamespace(ok=ok, err=None)


def _err_reply(message: str = 'fake error') -> SimpleNamespace:
    err = SimpleNamespace(payload=SimpleNamespace(to_string=lambda: message))
    return SimpleNamespace(ok=None, err=err)


def _tomb_reply(observation_id: str) -> SimpleNamespace:
    """Build a fake tombstone reply (mesh-namespace key) for ``observation_id``.

    Only ``ok.key_expr`` is inspected by the tombstone-collection loop in
    ``_search_via_zenoh``, so the payload content is irrelevant.
    """
    ok = SimpleNamespace(
        key_expr=f'mem/mesh/tomb/fake/k/p/s/{observation_id}',
        payload=SimpleNamespace(to_string=lambda: ''),
    )
    return SimpleNamespace(ok=ok, err=None)


class _FakeSession:
    """Return a canned sequence of replies per call to ``get``."""

    def __init__(self, reply_batches: list[list[Any]]) -> None:
        self._batches = list(reply_batches)
        self.calls: list[str] = []

    def get(self, key_expr: str, timeout: float = 0.0) -> list[Any]:  # noqa: ARG002
        self.calls.append(key_expr)
        if not self._batches:
            return []
        return self._batches.pop(0)

    def close(self) -> None:
        pass


def _install_fake_session(monkeypatch: pytest.MonkeyPatch, session: _FakeSession) -> None:
    """Redirect ``_open_session`` so ``get_session`` / ``_reset_session`` cycle uses the fake.

    Also forces ``KIOKU_MESH_DISABLE_INDEX=1`` so ``search_observations`` falls
    back to the legacy zenoh path being exercised by these tests, and resets
    the cached LocalIndex so the env var takes effect on the next call.
    """
    monkeypatch.setenv('KIOKU_MESH_DISABLE_INDEX', '1')
    store._reset_index()
    monkeypatch.setattr(transport, '_open_session', lambda: session)
    store._reset_session()


def test_search_does_not_silently_return_partial_on_err(monkeypatch: pytest.MonkeyPatch) -> None:
    """ok, ok, err from attempt 1 must NOT bleed partial data into the retry's clean result."""
    obs1 = Observation(content='a')  # first attempt, before err
    obs2 = Observation(content='b')  # first attempt, before err
    obs3 = Observation(content='c')  # second attempt (after retry)
    fake = _FakeSession(
        [
            [],  # attempt 1: tombstones empty
            [_ok_reply(obs1), _ok_reply(obs2), _err_reply('boom')],  # attempt 1: obs with trailing err
            [],  # attempt 2: tombstones empty
            [_ok_reply(obs3)],  # attempt 2: single clean ok
        ]
    )
    _install_fake_session(monkeypatch, fake)

    results = store.search_observations()
    ids = {o.observation_id for o in results}
    # attempts 1 and 2 roll back on err; only the retry result should be observed.
    assert obs1.observation_id not in ids
    assert obs2.observation_id not in ids
    assert obs3.observation_id in ids


def test_search_recovers_when_err_then_success(monkeypatch: pytest.MonkeyPatch) -> None:
    """First attempt errors on tombstone query; retry succeeds with clean replies."""
    obs = Observation(content='hi')
    # Attempt 1: tombstone fetch errors out.
    # Attempt 2 (after retry): tombstone empty, observations has one ok.
    fake = _FakeSession(
        [
            [_err_reply('transient')],
            [],
            [_ok_reply(obs)],
        ]
    )
    _install_fake_session(monkeypatch, fake)

    results = store.search_observations()
    assert len(results) == 1
    assert results[0].observation_id == obs.observation_id


def test_search_final_failure_preserves_cause(monkeypatch: pytest.MonkeyPatch) -> None:
    """Repeated err replies must end as RuntimeError with QueryErrorReply as __cause__."""
    # Both attempts: tombstone query errors.
    fake = _FakeSession([[_err_reply('always broken')], [_err_reply('still broken')]])
    _install_fake_session(monkeypatch, fake)

    with pytest.raises(RuntimeError) as ei:
        store.search_observations()
    message = str(ei.value)
    assert 'failed after retry' in message
    assert 'QueryErrorReply' in message
    assert 'still broken' in message
    assert ei.value.__cause__ is not None
    assert isinstance(ei.value.__cause__, QueryErrorReply)


def test_find_by_id_via_zenoh_uses_leaf_selector(monkeypatch: pytest.MonkeyPatch) -> None:
    """Issue #40 stage 1: fallback lookup must query by leaf observation_id."""
    obs = Observation(content='needle')
    fake = _FakeSession([[_ok_reply(obs)]])
    _install_fake_session(monkeypatch, fake)

    hit = store.find_observation_by_id(obs.observation_id)

    assert hit is not None
    assert hit.observation_id == obs.observation_id
    # ADR-0019 Phase A: the leaf selector covers legacy + tiered namespaces.
    assert fake.calls == [f'mem/**/obs/**/{obs.observation_id}']


def test_find_by_id_via_zenoh_rejects_invalid_observation_id(monkeypatch: pytest.MonkeyPatch) -> None:
    """Invalid ids must not be interpolated into a Zenoh key expression."""
    fake = _FakeSession([])
    _install_fake_session(monkeypatch, fake)

    hit = store.find_observation_by_id('../not-a-hex-id')

    assert hit is None
    assert fake.calls == []


def test_put_failure_updates_transport_status(monkeypatch: pytest.MonkeyPatch) -> None:
    """A failed put must surface as disconnected transport health (#48)."""

    class _BrokenSession:
        def put(self, key_expr: str, payload: str) -> None:  # noqa: ARG002
            raise ConnectionError('router down')

        def close(self) -> None:
            pass

    dummy_index = SimpleNamespace(
        upsert=lambda obs: None,
        mark_deleted=lambda observation_id, deleted_at: None,
    )
    monkeypatch.setattr(transport, '_open_session', lambda: _BrokenSession())
    monkeypatch.setattr(store, 'get_index', lambda: dummy_index)
    store._reset_session()
    store._reset_index()

    with pytest.raises(RuntimeError) as ei:
        store.put_observation(Observation(content='fails'))

    assert 'ConnectionError' in str(ei.value)
    status = store.get_transport_status()
    assert status.zenoh_session == 'disconnected'
    assert status.last_put_status == 'error: ConnectionError'
    assert status.last_put_at_iso.endswith('Z')
    assert status.recent_put_ok == 0
    assert status.recent_put_error == 1
    assert status.recent_put_window == 1
    assert status.pending_puts == 1


def test_failed_put_is_queued_and_replayed_on_next_success(monkeypatch: pytest.MonkeyPatch) -> None:
    """Issue #50: failed puts survive transport loss and drain on later success."""

    class _BrokenSession:
        def put(self, key_expr: str, payload: str) -> None:  # noqa: ARG002
            raise ConnectionError('router down')

        def close(self) -> None:
            pass

    class _WorkingSession:
        def __init__(self) -> None:
            self.put_calls: list[str] = []

        def put(self, key_expr: str, payload: str) -> None:  # noqa: ARG002
            self.put_calls.append(key_expr)

        def close(self) -> None:
            pass

    dummy_index = SimpleNamespace(
        upsert=lambda obs: None,
        mark_deleted=lambda observation_id, deleted_at: None,
    )
    monkeypatch.setattr(store, 'get_index', lambda: dummy_index)
    monkeypatch.setattr(transport, '_open_session', lambda: _BrokenSession())
    store._reset_session()
    store._reset_index()

    queued = Observation(content='queued')
    with pytest.raises(RuntimeError):
        store.put_observation(queued)
    assert store.get_transport_status().pending_puts == 1

    working = _WorkingSession()
    monkeypatch.setattr(transport, '_open_session', lambda: working)
    store._reset_session()

    fresh = Observation(content='fresh')
    store.put_observation(fresh)

    assert working.put_calls == [fresh.key_expr, queued.key_expr]
    status = store.get_transport_status()
    assert status.pending_puts == 0
    assert status.recent_put_ok == 2
    assert status.recent_put_error == 1


def test_pending_drain_is_capped_per_success(monkeypatch: pytest.MonkeyPatch) -> None:
    """Drain replays only a bounded number of queued rows per successful put."""

    class _WorkingSession:
        def __init__(self) -> None:
            self.put_calls: list[str] = []

        def put(self, key_expr: str, payload: str) -> None:  # noqa: ARG002
            self.put_calls.append(key_expr)

        def close(self) -> None:
            pass

    ticks = {'n': 0}

    def _fake_now() -> str:
        ticks['n'] += 1
        return f'2026-05-17T00:00:{ticks["n"]:02d}.000000Z'

    monkeypatch.setattr(pending_queue, '_PENDING_DRAIN_BATCH', 2)
    monkeypatch.setattr(store, '_now_iso_utc', _fake_now)
    dummy_index = SimpleNamespace(
        upsert=lambda obs: None,
        mark_deleted=lambda observation_id, deleted_at: None,
    )
    monkeypatch.setattr(store, 'get_index', lambda: dummy_index)
    working = _WorkingSession()
    monkeypatch.setattr(transport, '_open_session', lambda: working)
    store._reset_session()
    store._reset_index()

    queued = [Observation(content=f'queued-{i}') for i in range(3)]
    for obs in queued:
        store._enqueue_pending_put('observation', obs.key_expr, obs.observation_id, obs.to_json())

    fresh = Observation(content='fresh-cap')
    store.put_observation(fresh)

    assert working.put_calls == [fresh.key_expr, queued[0].key_expr, queued[1].key_expr]
    assert store.get_transport_status().pending_puts == 1


def test_pending_drain_retryable_failure_keeps_remaining_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    """A drain transport failure stops replay and leaves queued rows intact."""

    class _FlakyDrainSession:
        def __init__(self, fail_key: str) -> None:
            self.fail_key = fail_key
            self.put_calls: list[str] = []

        def put(self, key_expr: str, payload: str) -> None:  # noqa: ARG002
            self.put_calls.append(key_expr)
            if key_expr == self.fail_key:
                raise ConnectionError('drain flap')

        def close(self) -> None:
            pass

    ticks = {'n': 0}

    def _fake_now() -> str:
        ticks['n'] += 1
        return f'2026-05-17T00:10:{ticks["n"]:02d}.000000Z'

    monkeypatch.setattr(store, '_now_iso_utc', _fake_now)
    dummy_index = SimpleNamespace(
        upsert=lambda obs: None,
        mark_deleted=lambda observation_id, deleted_at: None,
    )
    monkeypatch.setattr(store, 'get_index', lambda: dummy_index)
    queued = [Observation(content=f'queued-{i}') for i in range(2)]
    for obs in queued:
        store._enqueue_pending_put('observation', obs.key_expr, obs.observation_id, obs.to_json())

    flaky = _FlakyDrainSession(queued[0].key_expr)
    monkeypatch.setattr(transport, '_open_session', lambda: flaky)
    store._reset_session()
    store._reset_index()

    fresh = Observation(content='fresh-retryable')
    store.put_observation(fresh)

    assert flaky.put_calls == [fresh.key_expr, queued[0].key_expr]
    status = store.get_transport_status()
    assert status.pending_puts == 2
    assert status.recent_put_ok == 1
    assert status.recent_put_error == 1


def test_malformed_pending_row_is_dropped_before_publish(monkeypatch: pytest.MonkeyPatch) -> None:
    """Malformed queued payloads must be discarded without publishing garbage."""

    class _WorkingSession:
        def __init__(self) -> None:
            self.put_calls: list[str] = []

        def put(self, key_expr: str, payload: str) -> None:  # noqa: ARG002
            self.put_calls.append(key_expr)

        def close(self) -> None:
            pass

    dummy_index = SimpleNamespace(
        upsert=lambda obs: None,
        mark_deleted=lambda observation_id, deleted_at: None,
    )
    monkeypatch.setattr(store, 'get_index', lambda: dummy_index)
    bad_id = 'a' * 32
    store._enqueue_pending_put('observation', f'mem/obs/x/y/z/s/{bad_id}', bad_id, '{not-json')

    working = _WorkingSession()
    monkeypatch.setattr(transport, '_open_session', lambda: working)
    store._reset_session()
    store._reset_index()

    fresh = Observation(content='fresh-malformed')
    store.put_observation(fresh)

    assert working.put_calls == [fresh.key_expr]
    assert store.get_transport_status().pending_puts == 0


def test_pending_drain_keeps_row_on_non_retryable_put_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """A put-side exception is not a malformed row: keep it and retry on the next drain (A-B09)."""

    class _BrokenThenWorkingSession:
        def __init__(self) -> None:
            self.broken = False
            self.put_calls: list[str] = []

        def put(self, key_expr: str, payload: str) -> None:  # noqa: ARG002
            self.put_calls.append(key_expr)
            if self.broken:
                raise AttributeError('boom')

        def close(self) -> None:
            pass

    dummy_index = SimpleNamespace(
        upsert=lambda obs: None,
        mark_deleted=lambda observation_id, deleted_at: None,
    )
    monkeypatch.setattr(store, 'get_index', lambda: dummy_index)
    queued = Observation(content='queued-transient')
    store._enqueue_pending_put('observation', queued.key_expr, queued.observation_id, queued.to_json())

    session = _BrokenThenWorkingSession()
    monkeypatch.setattr(transport, '_open_session', lambda: session)
    store._reset_session()
    store._reset_index()

    session.broken = True
    assert store.drain_pending_puts() == 0
    assert pending_queue._count_pending_puts() == 1  # the only record must survive

    session.broken = False
    assert store.drain_pending_puts() == 1
    assert session.put_calls == [queued.key_expr, queued.key_expr]
    assert pending_queue._count_pending_puts() == 0


def test_pending_drain_put_failed_rows_do_not_starve_later_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    """N1: >= limit permanently failing rows at the head must not block a good row behind them."""
    bad_keys: set[str] = set()
    put_calls: list[str] = []

    class _Session:
        def put(self, key_expr: str, payload: str) -> None:  # noqa: ARG002
            put_calls.append(key_expr)
            if key_expr in bad_keys:
                raise AttributeError('boom')

        def close(self) -> None:
            pass

    monkeypatch.setattr(store, 'get_index', lambda: SimpleNamespace(upsert=lambda obs: None))
    ticks = {'n': 0}

    def _fake_now() -> str:
        ticks['n'] += 1
        return f'2026-05-17T00:00:{ticks["n"]:02d}.000000Z'

    monkeypatch.setattr(store, '_now_iso_utc', _fake_now)
    bad = [Observation(content=f'bad-{i}') for i in range(pending_queue._PENDING_DRAIN_BATCH + 1)]
    good = Observation(content='good')
    for o in [*bad, good]:
        store._enqueue_pending_put('observation', o.key_expr, o.observation_id, o.to_json())
    bad_keys.update(o.key_expr for o in bad)
    monkeypatch.setattr(transport, '_open_session', lambda: _Session())
    store._reset_session()

    sent = [store.drain_pending_puts() for _ in range(3)]
    assert sum(sent) == 1
    assert good.key_expr in put_calls
    assert pending_queue._count_pending_puts() == len(bad)


def test_pending_drain_put_failed_row_does_not_block_following_rows_same_drain(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """N3 (d1): a put-side failure is skipped, later rows in the same drain still go out."""
    puts: list[str] = []
    first = Observation(content='first-bad')
    second = Observation(content='second-good')

    class _Session:
        def put(self, key_expr: str, payload: str) -> None:  # noqa: ARG002
            puts.append(key_expr)
            if key_expr == first.key_expr:
                raise AttributeError('boom')

        def close(self) -> None:
            pass

    monkeypatch.setattr(store, 'get_index', lambda: SimpleNamespace(upsert=lambda obs: None))
    clock = iter(f'2026-05-17T00:00:{n:02d}.000000Z' for n in range(1, 60))
    monkeypatch.setattr(store, '_now_iso_utc', lambda: next(clock))
    store._enqueue_pending_put('observation', first.key_expr, first.observation_id, first.to_json())
    store._enqueue_pending_put('observation', second.key_expr, second.observation_id, second.to_json())
    monkeypatch.setattr(transport, '_open_session', lambda: _Session())
    store._reset_session()

    assert store.drain_pending_puts() == 1
    assert puts == [first.key_expr, second.key_expr]
    assert pending_queue._count_pending_puts() == 1


def test_pending_drain_drops_row_when_only_index_update_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    """N2: once the mesh put succeeded, an index failure must not leave the row to be re-put forever."""
    obs = Observation(content='indexed-badly')
    puts: list[str] = []

    class _Session:
        def put(self, key_expr: str, payload: str) -> None:  # noqa: ARG002
            puts.append(key_expr)

        def close(self) -> None:
            pass

    def _boom(_o: Any) -> None:
        raise TypeError('bad index row')

    monkeypatch.setattr(store, 'get_index', lambda: SimpleNamespace(upsert=_boom))
    store._enqueue_pending_put('observation', obs.key_expr, obs.observation_id, obs.to_json())
    monkeypatch.setattr(transport, '_open_session', lambda: _Session())
    store._reset_session()

    for _ in range(3):
        store.drain_pending_puts()
    assert puts == [obs.key_expr]
    assert pending_queue._count_pending_puts() == 0


def test_pending_puts_limit_trims_oldest(monkeypatch: pytest.MonkeyPatch) -> None:
    """Queue size is capped by dropping the oldest queued rows."""
    ticks = {'n': 0}

    def _fake_now() -> str:
        ticks['n'] += 1
        return f'2026-05-17T00:20:{ticks["n"]:02d}.000000Z'

    monkeypatch.setattr(pending_queue, '_PENDING_PUTS_LIMIT', 3)
    monkeypatch.setattr(store, '_now_iso_utc', _fake_now)
    store._reset_session()
    store._reset_index()

    queued = [Observation(content=f'queued-{i}') for i in range(5)]
    for obs in queued:
        store._enqueue_pending_put('observation', obs.key_expr, obs.observation_id, obs.to_json())

    assert store.get_transport_status().pending_puts == 3
    conn = store._open_pending_puts_db()
    try:
        keys = [
            row[0] for row in conn.execute('SELECT key_expr FROM pending_puts ORDER BY queued_at ASC, key_expr ASC')
        ]
    finally:
        conn.close()
    assert keys == [queued[2].key_expr, queued[3].key_expr, queued[4].key_expr]


def test_start_pending_drain_background_drains_queued_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    """Startup-style background drain replays queued rows until the backlog is empty."""

    class _WorkingSession:
        def __init__(self) -> None:
            self.put_calls: list[str] = []

        def put(self, key_expr: str, payload: str) -> None:  # noqa: ARG002
            self.put_calls.append(key_expr)

        def close(self) -> None:
            pass

    dummy_index = SimpleNamespace(
        upsert=lambda obs: None,
        mark_deleted=lambda observation_id, deleted_at: None,
    )
    monkeypatch.setattr(store, 'get_index', lambda: dummy_index)
    monkeypatch.setattr(pending_queue, '_PENDING_DRAIN_BATCH', 1)
    working = _WorkingSession()
    monkeypatch.setattr(transport, '_open_session', lambda: working)
    store._reset_session()
    store._reset_index()

    queued = [Observation(content=f'queued-bg-{i}') for i in range(3)]
    for obs in queued:
        store._enqueue_pending_put('observation', obs.key_expr, obs.observation_id, obs.to_json())

    assert store.start_pending_drain_background(limit=1) is True

    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        status = store.get_transport_status()
        if status.pending_puts == 0 and not status.drain_in_progress:
            break
        time.sleep(0.01)

    status = store.get_transport_status()
    assert working.put_calls == [obs.key_expr for obs in queued]
    assert status.pending_puts == 0
    assert status.drain_in_progress is False
    assert status.drain_total_succeeded == 3
    assert status.drain_last_run_iso.endswith('Z')


def test_stop_pending_drain_background_uses_short_join_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    """Exit cleanup must not wait indefinitely for a stuck daemon drain thread."""

    class _BusyThread:
        def __init__(self) -> None:
            self.join_calls: list[float] = []

        def join(self, timeout: float | None = None) -> None:
            self.join_calls.append(0.0 if timeout is None else timeout)

        def is_alive(self) -> bool:
            return True

    stop_event = threading.Event()
    busy = _BusyThread()
    monkeypatch.setattr(pending_queue, '_pending_drain_thread', busy)
    monkeypatch.setattr(pending_queue, '_pending_drain_stop_event', stop_event)

    assert store.stop_pending_drain_background(join_timeout=0.01) is False
    assert stop_event.is_set()
    assert busy.join_calls == [0.01]


def test_search_via_zenoh_deduplicates_by_observation_id(monkeypatch: pytest.MonkeyPatch) -> None:
    """Duplicate obs replies (multi-router replication overlap) collapse to one result (#12)."""
    obs = Observation(content='deduplicated', project='dedup-test')
    # Simulate two Zenoh storages both replying with the same observation.
    fake = _FakeSession(
        [
            [],  # tombstones empty
            [_ok_reply(obs), _ok_reply(obs)],  # same obs from two storages
        ]
    )
    _install_fake_session(monkeypatch, fake)

    results = store.search_observations(project='dedup-test')
    assert len(results) == 1
    assert results[0].observation_id == obs.observation_id


def test_search_via_zenoh_filter_order(monkeypatch: pytest.MonkeyPatch) -> None:
    """Both project and keyword filters drop non-matching items in the FINAL result set (#8).

    Final-state contract only: an obs matching project but failing keyword
    must be absent, and an obs matching keyword but failing project must
    also be absent. Evaluation order is NOT pinned here — the final result
    set is identical whether project or keyword is checked first.
    Order is locked at the internal-state level by
    ``test_search_via_zenoh_project_filter_short_circuits_before_keyword``.
    """
    obs_match_project = Observation(content='no-keyword-here', project='keep')
    obs_wrong_project = Observation(content='the-keyword', project='drop')
    fake = _FakeSession(
        [
            [],  # tombstones empty
            [_ok_reply(obs_match_project), _ok_reply(obs_wrong_project)],
        ]
    )
    _install_fake_session(monkeypatch, fake)

    results = store.search_observations(query='the-keyword', project='keep')
    ids = {o.observation_id for o in results}
    # Correct project, wrong keyword — dropped by keyword filter.
    assert obs_match_project.observation_id not in ids
    # Correct keyword, wrong project — dropped by project filter.
    assert obs_wrong_project.observation_id not in ids


def test_search_via_zenoh_project_filter_short_circuits_before_keyword(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Project filter MUST short-circuit before the keyword filter runs (#13).

    The pre-existing ``test_search_via_zenoh_filter_order`` test only checks
    the FINAL result set, which is identical regardless of evaluation order
    (both filters reject the same items either way). To pin the actual
    order at the internal-state level we spy on ``obs.content.lower()``
    — the heavy call invoked by the keyword filter — and assert:

      * the project-mismatch obs is NEVER subjected to that call,
        proving project is checked first and the obs never reaches the
        ``results_by_id`` registration step.
      * the project-match obs DOES reach the keyword filter (sanity that
        the spy is wired correctly).

    Equivalently: an item that matches keyword but fails project never
    incurs keyword-evaluation cost.
    """
    real_from_json = Observation.from_json
    lower_calls: dict[str, int] = {}

    class _TrackedStr(str):
        """``str`` subclass logging ``.lower()`` invocations keyed by observation_id.

        Attached only to ``Observation.content`` after JSON parsing so we
        can detect whether the keyword filter (``obs.content.lower()``)
        ran on a given obs without having to refactor production code.
        """

        def __new__(cls, value: str, key: str) -> '_TrackedStr':
            inst = super().__new__(cls, value)
            inst._key = key  # noqa: SLF001 — test-local marker on a str subclass
            return inst

        def lower(self) -> str:
            lower_calls[self._key] = lower_calls.get(self._key, 0) + 1  # noqa: SLF001
            return super().lower()

    def spy_from_json(data: str) -> Observation:
        obs = real_from_json(data)
        obs.content = _TrackedStr(obs.content, obs.observation_id)
        return obs

    monkeypatch.setattr(Observation, 'from_json', spy_from_json)

    obs_match = Observation(content='the-keyword stays', project='keep')
    obs_mismatch = Observation(content='the-keyword leaves', project='drop')
    fake = _FakeSession(
        [
            [],  # tombstones empty
            [_ok_reply(obs_match), _ok_reply(obs_mismatch)],
        ]
    )
    _install_fake_session(monkeypatch, fake)

    store.search_observations(query='the-keyword', project='keep')

    # If filter order is flipped (keyword before project), content.lower()
    # is invoked on every parsed obs — including project-mismatches — and
    # this assertion fails. With the documented order
    # (tombstone -> project -> since -> keyword) the project-mismatch obs
    # short-circuits before content.lower() is ever called.
    assert lower_calls.get(obs_mismatch.observation_id, 0) == 0, (
        f'project-mismatch obs reached the keyword filter — order regressed '
        f'(content.lower() called {lower_calls.get(obs_mismatch.observation_id, 0)} times '
        f'on a project-mismatch row that should have been skipped earlier)'
    )
    # Sanity check that the spy itself is wired correctly: the project-match
    # obs DOES go through the keyword filter at least once.
    assert lower_calls.get(obs_match.observation_id, 0) >= 1, (
        'project-match obs never reached the keyword filter — spy is not wired correctly'
    )


def test_search_via_zenoh_filters_skip_non_matching_early(monkeypatch: pytest.MonkeyPatch) -> None:
    """Observations not matching project are excluded from results_by_id, not just from output.

    Verify that a non-matching project obs is completely absent from results
    even when no keyword filter is applied — i.e. project filter acts as an
    early-exit guard before dict registration.
    """
    obs_keep = Observation(content='stays', project='target')
    obs_skip = Observation(content='filtered-out', project='other')
    fake = _FakeSession(
        [
            [],  # tombstones empty
            [_ok_reply(obs_keep), _ok_reply(obs_skip)],
        ]
    )
    _install_fake_session(monkeypatch, fake)

    results = store.search_observations(project='target')
    ids = {o.observation_id for o in results}
    assert obs_keep.observation_id in ids
    assert obs_skip.observation_id not in ids


def test_search_via_zenoh_cursor_strict_tuple_walks_same_timestamp(monkeypatch: pytest.MonkeyPatch) -> None:
    """Zenoh fallback honors ``(until_iso, cursor_observation_id)`` strict-tuple (#66).

    The bulk-delete cursor contract (#66) requires the fallback to apply
    the same strict ``(created_at, observation_id) < cursor`` filter and
    return results in ``(created_at, observation_id)`` DESC order. Without
    this, ``KIOKU_MESH_DISABLE_INDEX=1`` would stall the iterator on rows
    that share a single ``created_at``.
    """
    ts = '2025-06-01T00:00:00.000000Z'
    rows = []
    for _ in range(5):
        obs = Observation(content=f'tie-{_}', project='cursor-zenoh')
        obs.created_at = ts
        rows.append(obs)
    rows.sort(key=lambda o: o.observation_id, reverse=True)
    cursor_row = rows[2]

    fake = _FakeSession(
        [
            [],  # tombstones empty for first call
            [_ok_reply(o) for o in rows],
            [],  # tombstones empty for second call
            [_ok_reply(o) for o in rows],
        ]
    )
    _install_fake_session(monkeypatch, fake)

    # 1) Without cursor: inclusive ``until_iso`` keeps every tie row.
    inclusive = store.search_observations(project='cursor-zenoh', until_iso=ts)
    inclusive_ids = [o.observation_id for o in inclusive]
    assert inclusive_ids == [r.observation_id for r in rows], 'fallback must sort by (created_at, observation_id) DESC'

    # 2) With strict-tuple cursor: boundary row and everything ordered >= cursor must be excluded.
    strict = store.search_observations(
        project='cursor-zenoh',
        until_iso=ts,
        cursor_observation_id=cursor_row.observation_id,
    )
    strict_ids = [o.observation_id for o in strict]
    assert strict_ids == [r.observation_id for r in rows[3:]], (
        'cursor_observation_id must drop the boundary row and anything sorted before it'
    )


def test_search_via_zenoh_and_or_and_first_ordering(monkeypatch: pytest.MonkeyPatch) -> None:
    """Zenoh fallback and_or places AND-matching observations before OR-only ones (#227).

    Two observations are constructed: one matching all query terms (AND hit)
    and one matching only a single term (OR-only hit). Even though the OR-only
    observation has a newer created_at, it must appear after the AND hit in
    the result.
    """
    older_ts = '2025-01-01T00:00:00.000000Z'
    newer_ts = '2025-06-01T00:00:00.000000Z'

    and_obs = Observation(content='alpha beta match', project='andor-order')
    and_obs.created_at = older_ts

    or_only_obs = Observation(content='alpha only', project='andor-order')
    or_only_obs.created_at = newer_ts

    fake = _FakeSession(
        [
            [],  # tombstones empty
            [_ok_reply(and_obs), _ok_reply(or_only_obs)],
        ]
    )
    _install_fake_session(monkeypatch, fake)

    results = store.search_observations(query='alpha beta', project='andor-order', search_mode='and_or')

    ids = [o.observation_id for o in results]
    assert and_obs.observation_id in ids, 'AND-matching obs must be in results'
    assert or_only_obs.observation_id in ids, 'OR-only obs must also be in results'
    assert ids.index(and_obs.observation_id) < ids.index(or_only_obs.observation_id), (
        'AND hit must appear before OR-only hit regardless of created_at order'
    )


def test_search_via_zenoh_and_or_fills_from_or_when_and_short(monkeypatch: pytest.MonkeyPatch) -> None:
    """Zenoh fallback and_or fills remaining slots with OR-only hits when AND phase is short.

    With limit=2: one AND hit and two OR-only hits. The AND hit fills slot 0;
    the two OR-only hits (sorted by recency) fill slots 1 and 2 up to limit.
    """
    and_obs = Observation(content='alpha beta', project='fill-fallback')
    or_obs1 = Observation(content='alpha only', project='fill-fallback')
    or_obs2 = Observation(content='beta only', project='fill-fallback')

    fake = _FakeSession(
        [
            [],  # tombstones empty
            [_ok_reply(and_obs), _ok_reply(or_obs1), _ok_reply(or_obs2)],
        ]
    )
    _install_fake_session(monkeypatch, fake)

    results = store.search_observations(query='alpha beta', project='fill-fallback', search_mode='and_or', limit=2)

    assert len(results) == 2
    assert results[0].observation_id == and_obs.observation_id, 'AND hit must be first'
    or_ids = {or_obs1.observation_id, or_obs2.observation_id}
    assert results[1].observation_id in or_ids, 'second slot must be an OR-only hit'


def test_search_via_zenoh_and_or_no_duplicate_observation_ids(monkeypatch: pytest.MonkeyPatch) -> None:
    """and_or result contains no duplicate observation_ids (#227)."""
    obs = Observation(content='alpha beta', project='andor-dedup')

    fake = _FakeSession(
        [
            [],  # tombstones empty
            [_ok_reply(obs)],
        ]
    )
    _install_fake_session(monkeypatch, fake)

    results = store.search_observations(query='alpha beta', project='andor-dedup', search_mode='and_or')

    ids = [o.observation_id for o in results]
    assert ids == list(dict.fromkeys(ids)), 'and_or result must not contain duplicate observation_ids'
    assert obs.observation_id in ids


def test_search_via_zenoh_and_or_base_filter_project_maintained(monkeypatch: pytest.MonkeyPatch) -> None:
    """and_or keeps base filter: project-mismatch obs must not appear in results (#227)."""
    keep = Observation(content='alpha beta', project='target')
    drop = Observation(content='alpha beta', project='other')

    fake = _FakeSession(
        [
            [],  # tombstones empty
            [_ok_reply(keep), _ok_reply(drop)],
        ]
    )
    _install_fake_session(monkeypatch, fake)

    results = store.search_observations(query='alpha beta', project='target', search_mode='and_or')

    ids = {o.observation_id for o in results}
    assert keep.observation_id in ids
    assert drop.observation_id not in ids


def test_search_via_zenoh_or_unchanged_by_refactor(monkeypatch: pytest.MonkeyPatch) -> None:
    """Refactor must not change or-mode behaviour: any-term match included, no-match excluded."""
    match_obs = Observation(content='alpha only', project='or-regression')
    no_match_obs = Observation(content='gamma only', project='or-regression')

    fake = _FakeSession(
        [
            [],  # tombstones empty
            [_ok_reply(match_obs), _ok_reply(no_match_obs)],
        ]
    )
    _install_fake_session(monkeypatch, fake)

    results = store.search_observations(query='alpha beta', project='or-regression', search_mode='or')

    ids = {o.observation_id for o in results}
    assert match_obs.observation_id in ids, 'or-mode: single-term match must be included'
    assert no_match_obs.observation_id not in ids, 'or-mode: no-term match must be excluded'


def test_search_via_zenoh_and_unchanged_by_refactor(monkeypatch: pytest.MonkeyPatch) -> None:
    """Refactor must not change and-mode behaviour: full-string substring match."""
    match_obs = Observation(content='alpha beta here', project='and-regression')
    no_match_obs = Observation(content='alpha only here', project='and-regression')

    fake = _FakeSession(
        [
            [],  # tombstones empty
            [_ok_reply(match_obs), _ok_reply(no_match_obs)],
        ]
    )
    _install_fake_session(monkeypatch, fake)

    results = store.search_observations(query='alpha beta', project='and-regression', search_mode='and')

    ids = {o.observation_id for o in results}
    assert match_obs.observation_id in ids, 'and-mode: full substring match must be included'
    assert no_match_obs.observation_id not in ids, 'and-mode: non-substring obs must be excluded'


# ---------------------------------------------------------------------------
# Issue #230: base filters (tombstone / since-until / cursor) are applied in
# the base-filter scan pass, before query-term matching. These parametrized
# tests pin that a base-filter-excluded observation is never resurrected by
# the ``or`` / ``and_or`` query-term matching paths, even when it would
# otherwise match every query term.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize('search_mode', ['or', 'and_or'])
class TestSearchViaZenohBaseFilterSurvivesFallbackQueryMatch:
    """Base filters must win over query-term matching in the or/and_or fallback (#230)."""

    def test_tombstone_excludes_query_matching_obs(self, monkeypatch: pytest.MonkeyPatch, search_mode: str) -> None:
        kept = Observation(content='alpha beta', project='base-filter-tomb')
        tombstoned = Observation(content='alpha beta', project='base-filter-tomb')
        fake = _FakeSession(
            [
                [_tomb_reply(tombstoned.observation_id)],  # tombstones: only the excluded obs
                [_ok_reply(kept), _ok_reply(tombstoned)],
            ]
        )
        _install_fake_session(monkeypatch, fake)

        results = store.search_observations(query='alpha beta', project='base-filter-tomb', search_mode=search_mode)

        ids = {o.observation_id for o in results}
        assert kept.observation_id in ids, 'non-tombstoned query match must survive the base filter'
        assert tombstoned.observation_id not in ids, (
            f'tombstoned obs must not resurface even though it matches the query in {search_mode!r} mode'
        )

    def test_since_until_excludes_out_of_range_query_matching_obs(
        self, monkeypatch: pytest.MonkeyPatch, search_mode: str
    ) -> None:
        in_range = Observation(content='alpha beta', project='base-filter-date')
        in_range.created_at = '2025-06-15T00:00:00.000000Z'
        out_of_range = Observation(content='alpha beta', project='base-filter-date')
        out_of_range.created_at = '2024-01-01T00:00:00.000000Z'  # before since_iso
        fake = _FakeSession(
            [
                [],  # tombstones empty
                [_ok_reply(in_range), _ok_reply(out_of_range)],
            ]
        )
        _install_fake_session(monkeypatch, fake)

        results = store.search_observations(
            query='alpha beta',
            project='base-filter-date',
            search_mode=search_mode,
            since_iso='2025-01-01T00:00:00.000000Z',
        )

        ids = {o.observation_id for o in results}
        assert in_range.observation_id in ids, 'in-range query match must survive the base filter'
        assert out_of_range.observation_id not in ids, (
            f'out-of-range obs must not resurface even though it matches the query in {search_mode!r} mode'
        )

    def test_until_excludes_after_range_query_matching_obs_non_cursor(
        self, monkeypatch: pytest.MonkeyPatch, search_mode: str
    ) -> None:
        """Non-cursor ``until_iso`` upper bound must exclude obs created after it (#230/#292 review)."""
        in_range = Observation(content='alpha beta', project='base-filter-until')
        in_range.created_at = '2025-06-15T00:00:00.000000Z'
        after_until = Observation(content='alpha beta', project='base-filter-until')
        after_until.created_at = '2025-08-01T00:00:00.000000Z'  # after until_iso
        fake = _FakeSession(
            [
                [],  # tombstones empty
                [_ok_reply(in_range), _ok_reply(after_until)],
            ]
        )
        _install_fake_session(monkeypatch, fake)

        results = store.search_observations(
            query='alpha beta',
            project='base-filter-until',
            search_mode=search_mode,
            until_iso='2025-07-01T00:00:00.000000Z',
        )

        ids = {o.observation_id for o in results}
        assert in_range.observation_id in ids, 'in-range query match must survive the base filter'
        assert after_until.observation_id not in ids, (
            f'after-until obs must not resurface even though it matches the query in {search_mode!r} mode'
        )

    def test_cursor_excludes_boundary_query_matching_obs(
        self, monkeypatch: pytest.MonkeyPatch, search_mode: str
    ) -> None:
        ts = '2025-06-01T00:00:00.000000Z'
        rows = []
        for _ in range(3):
            obs = Observation(content='alpha beta', project='base-filter-cursor')
            obs.created_at = ts
            rows.append(obs)
        rows.sort(key=lambda o: o.observation_id, reverse=True)
        cursor_row = rows[0]  # boundary row: observation_id >= cursor must be excluded
        surviving = rows[1]

        fake = _FakeSession(
            [
                [],  # tombstones empty
                [_ok_reply(o) for o in rows],
            ]
        )
        _install_fake_session(monkeypatch, fake)

        results = store.search_observations(
            query='alpha beta',
            project='base-filter-cursor',
            search_mode=search_mode,
            until_iso=ts,
            cursor_observation_id=cursor_row.observation_id,
        )

        ids = {o.observation_id for o in results}
        assert surviving.observation_id in ids, 'row past the cursor boundary must survive the base filter'
        assert cursor_row.observation_id not in ids, (
            f'cursor-boundary obs must not resurface even though it matches the query in {search_mode!r} mode'
        )


# ---------------------------------------------------------------------------
# ADR-0029 PR 3: legacy read is always skipped (KIOKU_MESH_LEGACY_READ_FALLBACK
# escape hatch removed in v1.0; the env var is now inert under any value).
# ---------------------------------------------------------------------------


@pytest.mark.parametrize('legacy_read_fallback_env', [None, 'on'])
def test_search_via_zenoh_always_skips_legacy_obs(
    monkeypatch: pytest.MonkeyPatch,
    legacy_read_fallback_env: str | None,
) -> None:
    """_search_via_zenoh must never surface legacy-key obs, regardless of the (now-inert) env var."""
    if legacy_read_fallback_env is None:
        monkeypatch.delenv('KIOKU_MESH_LEGACY_READ_FALLBACK', raising=False)
    else:
        monkeypatch.setenv('KIOKU_MESH_LEGACY_READ_FALLBACK', legacy_read_fallback_env)
    obs = Observation(content='legacy-content', project='gate-off')
    # _ok_legacy_reply generates legacy key mem/obs/fake/k/p/s/{id}
    fake = _FakeSession([[_ok_legacy_reply(obs)], []])  # tomb batch empty, obs batch with legacy key
    _install_fake_session(monkeypatch, fake)
    results = store.search_observations(query='legacy-content', project='gate-off')
    assert not results, 'legacy obs must never be surfaced (v1.0 removed the read fallback escape hatch)'


@pytest.mark.parametrize('legacy_read_fallback_env', [None, 'on'])
def test_find_by_id_via_zenoh_always_skips_legacy_obs(
    monkeypatch: pytest.MonkeyPatch,
    legacy_read_fallback_env: str | None,
) -> None:
    """_find_by_id_via_zenoh must never resolve a legacy-key obs, regardless of the (now-inert) env var."""
    if legacy_read_fallback_env is None:
        monkeypatch.delenv('KIOKU_MESH_LEGACY_READ_FALLBACK', raising=False)
    else:
        monkeypatch.setenv('KIOKU_MESH_LEGACY_READ_FALLBACK', legacy_read_fallback_env)
    obs = Observation(content='by-id-legacy')
    fake = _FakeSession([[_ok_legacy_reply(obs)]])
    monkeypatch.setattr(transport, '_open_session', lambda: fake)
    store._reset_session()
    result = store._find_by_id_via_zenoh(obs.observation_id)
    assert result is None, 'legacy obs must never be resolved (v1.0 removed the read fallback escape hatch)'


def test_facade_reexports_are_plain_aliases() -> None:
    """#172: store's re-exports are aliases of the owning module's functions.

    This freezes the patching contract documented in store.py: calling
    through ``store.<name>`` is supported, but stubbing internals must
    target the owning module (``transport`` / ``pending_queue``), because
    assigning ``store.<name>`` only shadows the alias.
    """
    # Same objects — calling via store is identical to calling the owner.
    assert store.get_session is transport.get_session
    assert store._open_session is transport._open_session
    assert store.get_transport_status is transport.get_transport_status
    assert store.drain_pending_puts is pending_queue.drain_pending_puts

    # Shadowing demo: assignment on store must NOT rebind the owner.
    original = store._open_session
    try:
        store._open_session = lambda: None  # type: ignore[assignment]
        assert transport._open_session is original, 'store assignment must not reach transport'
    finally:
        store._open_session = original


def _keyed_reply(key: str, payload: str) -> SimpleNamespace:
    ok = SimpleNamespace(key_expr=key, payload=SimpleNamespace(to_string=lambda p=payload: p))
    return SimpleNamespace(ok=ok, err=None)


def _tier_obs(content: str, *, visibility: str = 'mesh', scope_id: str = '') -> Observation:
    return Observation(
        content=content,
        project='tier-fallback',
        agent_family='fam',
        client_id='cli',
        pc_id='pc',
        session_id='sess',
        visibility=visibility,
        scope_id=scope_id,
    )


def _mesh_key(obs: Observation, marker: str = 'obs') -> str:
    return f'mem/mesh/{marker}/fam/cli/pc/sess/{obs.observation_id}'


def test_search_via_zenoh_skips_entries_whose_key_tier_disagrees(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fallback search returns only entries whose key tier/marker match the payload."""
    legit = _tier_obs('legit')
    mismatched = _tier_obs('payload tier differs from key', visibility='user', scope_id='alice')
    marker = _tier_obs('obs payload under tomb marker')
    private = _tier_obs('private, foreign tomb', visibility='user', scope_id='alice')
    fake = _FakeSession(
        [
            # A tomb under the mesh tier must not hide the user-tier row.
            [_keyed_reply(_mesh_key(private, 'tomb'), '{}')],
            [
                _keyed_reply(_mesh_key(legit), legit.to_json()),
                _keyed_reply(_mesh_key(mismatched), mismatched.to_json()),
                _keyed_reply(f'mem/mesh/tomb/obs/cli/pc/sess/{marker.observation_id}', marker.to_json()),
                _keyed_reply(private.key_expr, private.to_json()),
            ],
        ]
    )
    _install_fake_session(monkeypatch, fake)

    ids = {o.observation_id for o in store.search_observations(project='tier-fallback')}

    assert ids == {legit.observation_id, private.observation_id}


@pytest.mark.parametrize('case', ['payload_tier', 'marker'])
def test_find_by_id_via_zenoh_skips_entries_whose_key_tier_disagrees(
    monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    """Fallback find returns nothing for an entry whose key tier/marker disagree with the payload."""
    if case == 'payload_tier':
        obs = _tier_obs('payload tier differs from key', visibility='user', scope_id='alice')
        key = _mesh_key(obs)
    else:
        obs = _tier_obs('obs payload under tomb marker')
        key = f'mem/mesh/tomb/obs/cli/pc/sess/{obs.observation_id}'
    _install_fake_session(monkeypatch, _FakeSession([[_keyed_reply(key, obs.to_json())]]))

    assert store.find_observation_by_id(obs.observation_id) is None


def test_find_by_id_via_zenoh_returns_consistent_entry(monkeypatch: pytest.MonkeyPatch) -> None:
    obs = _tier_obs('private', visibility='user', scope_id='alice')
    _install_fake_session(monkeypatch, _FakeSession([[_keyed_reply(obs.key_expr, obs.to_json())]]))

    hit = store.find_observation_by_id(obs.observation_id)

    assert hit is not None and hit.content == 'private'
