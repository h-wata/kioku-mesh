"""Integration tests for the gc path (physical delete + retention sweep)."""

from __future__ import annotations

from datetime import datetime
from datetime import timedelta
from datetime import timezone
import time
from typing import Any
import uuid

import pytest

from kioku_mesh import purge
from kioku_mesh import store
from kioku_mesh import transport
from kioku_mesh.models import Observation
from kioku_mesh.models import Tombstone

from .wait_helpers import storage_has
from .wait_helpers import wait_until

# Zenoh ``put`` is asynchronous — the storage plugin ingests on its own thread,
# so a query issued right after a put can miss it. Rather than sleeping for a
# duration picked to be "usually enough", every site below waits for the
# condition it actually depends on (see tests/wait_helpers.py).


def _mk_obs(content: str, project: str = 'gc-demo') -> Observation:
    return Observation(
        content=content,
        agent_family='claude',
        client_id='claude-code',
        pc_id='gc-pc',
        session_id='gc-sess',
        project=project,
        visibility='mesh',
    )


def _obs_present(observation_id: str) -> bool:
    return store.find_observation_by_id(observation_id) is not None


def _tomb_keys_for(observation_id: str) -> list[str]:
    return [k for k, t in store._list_tombstones() if t.observation_id == observation_id]


def _wait_obs_present(observation_id: str) -> None:
    """Wait until the obs is readable back from the router."""
    wait_until(lambda: _obs_present(observation_id), f'obs {observation_id} to be readable from the router')


def _wait_obs_absent(observation_id: str) -> None:
    """Wait until the obs no longer answers a live lookup."""
    wait_until(lambda: not _obs_present(observation_id), f'obs {observation_id} to disappear from the router')


def _wait_tomb_key_present(obs: Observation) -> None:
    """Wait until the tombstone *key* for ``obs`` is stored.

    Key-level rather than body-level so the mismatched-body cases can use it
    too: ``_tomb_keys_for`` filters on the parsed body id, which those tests
    deliberately make disagree with the key.
    """
    wait_until(
        lambda: storage_has(store.get_session(), obs.tombstone_key_expr()),
        f'tomb key for {obs.observation_id} to be stored',
    )


def _wait_tomb_absent(observation_id: str) -> None:
    """Wait until no tombstone for ``observation_id`` is left on the router."""
    wait_until(lambda: _tomb_keys_for(observation_id) == [], f'tomb for {observation_id} to be swept')


def _barrier(label: str) -> None:
    """Publish a sentinel obs and wait for it, pinning a point in time.

    The "must survive" assertions state that a purge did *not* happen, which
    waiting alone can never establish. A sentinel published after the sweep
    travels the same session -> router -> storage path, in order, behind any
    delete the sweep would have issued; once the sentinel is readable, an
    erroneous delete would already have landed. That is strictly stronger
    than the fixed sleep it replaces.
    """
    sentinel = _mk_obs(f'barrier {label}', project=f'_barrier-{label}')
    store.put_observation(sentinel)
    wait_until(lambda: _obs_present(sentinel.observation_id), f'barrier sample for {label}')


def test_force_id_purges_obs_and_tomb(single_zenohd: Any) -> None:  # noqa: ARG001
    obs = _mk_obs('to be force-purged')
    store.put_observation(obs)
    store.put_tombstone(obs, reason='force-test')
    _wait_obs_present(obs.observation_id)
    _wait_tomb_key_present(obs)

    # Sanity: both keys present.
    assert _obs_present(obs.observation_id)
    assert _tomb_keys_for(obs.observation_id) != []

    obs_removed, tomb_removed = store.physical_delete_observation(obs.observation_id)
    assert obs_removed is True
    assert tomb_removed is True

    _wait_obs_absent(obs.observation_id)
    _wait_tomb_absent(obs.observation_id)
    assert not _obs_present(obs.observation_id)
    assert _tomb_keys_for(obs.observation_id) == []


def test_force_id_on_missing_id_reports_nothing_to_purge(single_zenohd: Any) -> None:  # noqa: ARG001
    # 32-char id that was never put anywhere.
    phantom_id = 'f' * 32
    obs_removed, tomb_removed = store.physical_delete_observation(phantom_id)
    assert obs_removed is False
    assert tomb_removed is False


def test_force_id_sweeps_orphan_tombstone(single_zenohd: Any) -> None:  # noqa: ARG001
    """Tomb without a matching obs (e.g. replicated tomb arrived but obs did not) still gets purged."""
    obs = _mk_obs('orphan tomb target')
    # Emit only the tombstone; never put the observation.
    sess = store.get_session()
    tomb = Tombstone(observation_id=obs.observation_id, reason='orphan')
    sess.put(obs.tombstone_key_expr(), tomb.to_json())
    _wait_tomb_key_present(obs)

    assert _tomb_keys_for(obs.observation_id) != []
    assert not _obs_present(obs.observation_id)

    obs_removed, tomb_removed = store.physical_delete_observation(obs.observation_id)
    assert obs_removed is False
    assert tomb_removed is True
    _wait_tomb_absent(obs.observation_id)
    assert _tomb_keys_for(obs.observation_id) == []


def test_retention_purges_aged_tombstone(single_zenohd: Any) -> None:  # noqa: ARG001
    obs = _mk_obs('aged — should be purged by retention')
    store.put_observation(obs)

    # Manually emit a back-dated tombstone so we do not have to sleep through retention.
    aged = datetime.now(timezone.utc) - timedelta(days=60)
    aged_tomb = Tombstone(
        observation_id=obs.observation_id,
        reason='aged',
        deleted_at=aged.strftime('%Y-%m-%dT%H:%M:%S.%fZ'),
    )
    store.get_session().put(obs.tombstone_key_expr(), aged_tomb.to_json())
    _wait_tomb_key_present(obs)

    purged = store.gc_expired_tombstones(retention_days=30)
    assert purged >= 1
    _wait_obs_absent(obs.observation_id)
    _wait_tomb_absent(obs.observation_id)
    assert not _obs_present(obs.observation_id)
    assert _tomb_keys_for(obs.observation_id) == []


def test_retention_keeps_fresh_tombstone(single_zenohd: Any) -> None:  # noqa: ARG001
    obs = _mk_obs('fresh — retention should NOT sweep')
    store.put_observation(obs)
    store.put_tombstone(obs, reason='fresh')
    _wait_obs_present(obs.observation_id)
    _wait_tomb_key_present(obs)

    before = len(_tomb_keys_for(obs.observation_id))
    assert before >= 1

    purged = store.gc_expired_tombstones(retention_days=30)
    assert purged == 0
    # Tomb and obs must both still be on the router.
    assert _obs_present(obs.observation_id)
    assert len(_tomb_keys_for(obs.observation_id)) == before


def test_retention_with_injected_now_is_deterministic(single_zenohd: Any) -> None:  # noqa: ARG001
    """``now`` override lets us express retention cutoffs without real sleep."""
    obs = _mk_obs('injected-now test')
    store.put_observation(obs)
    # Tomb dated 10 days ago.
    ten_days_ago = datetime.now(timezone.utc) - timedelta(days=10)
    tomb = Tombstone(
        observation_id=obs.observation_id,
        deleted_at=ten_days_ago.strftime('%Y-%m-%dT%H:%M:%S.%fZ'),
    )
    store.get_session().put(obs.tombstone_key_expr(), tomb.to_json())
    _wait_tomb_key_present(obs)

    # retention=30 with now=today → tomb is 10d old, within retention → kept.
    purged_kept = store.gc_expired_tombstones(retention_days=30)
    assert purged_kept == 0
    assert _obs_present(obs.observation_id)

    # retention=30 with now=40d in future → tomb is 50d old → purged.
    future = datetime.now(timezone.utc) + timedelta(days=40)
    purged = store.gc_expired_tombstones(retention_days=30, now=future)
    assert purged == 1
    _wait_obs_absent(obs.observation_id)
    assert not _obs_present(obs.observation_id)


def test_retention_skips_unparseable_deleted_at(single_zenohd: Any) -> None:  # noqa: ARG001
    """A tombstone with a garbled ``deleted_at`` is kept (conservative)."""
    obs = _mk_obs('garbled deleted_at')
    store.put_observation(obs)
    bad_tomb = Tombstone(observation_id=obs.observation_id, deleted_at='not-a-date')
    store.get_session().put(obs.tombstone_key_expr(), bad_tomb.to_json())
    _wait_tomb_key_present(obs)

    purged = store.gc_expired_tombstones(retention_days=0)  # cutoff = now
    assert purged == 0
    # Both still present — bad timestamp should not unlock purge.
    assert _obs_present(obs.observation_id)
    assert _tomb_keys_for(obs.observation_id) != []


def test_force_id_purges_unparseable_key(single_zenohd: Any) -> None:  # noqa: ARG001
    """The per-id sweep purges an obs key whose payload cannot be parsed.

    Simulates the split-brain edge case codex flagged on b09b82c: a key is
    present on the mesh but the live query cannot materialize it as an
    :class:`Observation` (here: malformed JSON). The old implementation
    could only reach it via the best-effort wildcard broadcast; since the
    Phase B per-id enumeration (PR #179 Codex P1 fix) the key itself is
    located and exact-deleted regardless of its payload, so the purge now
    reports it as removed.
    """
    obs_id = '0' * 32
    malformed_key = f'mem/obs/claude/claude-code/xxx/sess/{obs_id}'
    store.get_session().put(malformed_key, '{ not valid json')
    wait_until(
        lambda: storage_has(store.get_session(), malformed_key),
        'the malformed obs key to be stored',
    )

    # Sanity: payload is unparseable, so the payload-level lookup misses it.
    assert store.find_observation_by_id(obs_id) is None
    sess = store.get_session()
    pre = [str(r.ok.key_expr) for r in sess.get('mem/obs/**', timeout=2.0) if r.ok]
    assert malformed_key in pre

    obs_removed, tomb_removed = store.physical_delete_observation(obs_id)
    # Key-level enumeration finds and removes it without parsing the payload.
    assert obs_removed is True
    assert tomb_removed is False

    wait_until(
        lambda: malformed_key not in [str(r.ok.key_expr) for r in sess.get('mem/obs/**', timeout=2.0) if r.ok],
        'the wildcard broadcast to sweep the malformed key',
    )
    post = [str(r.ok.key_expr) for r in sess.get('mem/obs/**', timeout=2.0) if r.ok]
    assert malformed_key not in post, (
        f'wildcard broadcast should have swept {malformed_key}, but still present in {post}'
    )


def test_gc_skips_tomb_with_key_body_id_mismatch(single_zenohd: Any) -> None:  # noqa: ARG001
    """An aged tomb whose key-suffix disagrees with its body id must not purge an unrelated obs.

    Guards against the destructive path codex flagged on b09b82c: mirroring
    ``tomb_key`` → ``obs_key`` blindly would let a corrupted/misrouted
    tombstone delete an innocent observation. The gc sweep must refuse to
    act on such a mismatch.
    """
    protected = _mk_obs('must survive mismatched-tomb gc')
    store.put_observation(protected)

    # Bogus tomb: stored at a key ending with ``protected.observation_id`` but
    # whose body claims a different observation_id. Aged so retention would
    # otherwise purge it.
    aged = datetime.now(timezone.utc) - timedelta(days=60)
    bogus_tomb = Tombstone(
        observation_id='f' * 32,  # disagrees with the key suffix
        reason='bogus',
        deleted_at=aged.strftime('%Y-%m-%dT%H:%M:%S.%fZ'),
    )
    store.get_session().put(protected.tombstone_key_expr(), bogus_tomb.to_json())
    _wait_obs_present(protected.observation_id)
    _wait_tomb_key_present(protected)

    purged = store.gc_expired_tombstones(retention_days=30)
    # Mismatch must veto the purge for both the tomb and the mirrored obs.
    assert purged == 0
    _barrier('mismatched-tomb-gc')
    assert _obs_present(protected.observation_id), 'protected obs was purged by a mismatched-body tombstone'


class _RaisingDeleteSession:
    """Session fake that raises on every ``delete`` call.

    Simulates a Zenoh backend that rejects wildcard ``session.delete``
    patterns, which the code must tolerate under :func:`store.physical_delete_observation`.
    ``get`` returns no replies so the per-key enumeration paths stay inert.
    """

    def __init__(self) -> None:
        self.delete_calls: list[str] = []

    def delete(self, key_expr: Any, *args: Any, **kwargs: Any) -> None:  # noqa: ARG002
        self.delete_calls.append(str(key_expr))
        raise RuntimeError(f'backend refuses wildcard delete: {key_expr}')

    def get(self, *args: Any, **kwargs: Any) -> Any:  # noqa: ARG002
        return iter([])

    def put(self, *args: Any, **kwargs: Any) -> None:  # noqa: ARG002
        pass

    def close(self) -> None:
        pass


def test_broadcast_delete_best_effort_never_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    """_broadcast_delete_best_effort must swallow backend-level refusals.

    Guards the regression codex flagged on the first fix pass: an
    unconditional wildcard delete would crash every ``gc --force-id`` on a
    backend that rejects the pattern. The helper must log + return False
    instead of propagating.
    """
    fake = _RaisingDeleteSession()
    monkeypatch.setattr(transport, '_session', fake)
    ok = store._broadcast_delete_best_effort('mem/obs/*/*/*/*/abc')
    assert ok is False
    assert fake.delete_calls == ['mem/obs/*/*/*/*/abc']


def test_physical_delete_survives_wildcard_rejection(monkeypatch: pytest.MonkeyPatch) -> None:
    """physical_delete_observation must not raise when the broadcast step fails.

    Asserts that the per-key path short-circuits cleanly (no local data in
    this fake) and the wildcard broadcast exceptions are swallowed — the
    emergency purge must stay callable on any backend.
    """
    fake = _RaisingDeleteSession()
    monkeypatch.setattr(transport, '_session', fake)
    obs_removed, tomb_removed = store.physical_delete_observation('0' * 32)
    assert obs_removed is False
    assert tomb_removed is False
    # Both wildcard patterns were attempted despite raising each time.
    # Since ADR-0019 Phase B the broadcasts cover all namespaces (mem/**/...).
    assert any('/obs/' in k for k in fake.delete_calls), fake.delete_calls
    assert any('/tomb/' in k for k in fake.delete_calls), fake.delete_calls


# ---------------------------------------------------------------------------
# --project filter tests
# ---------------------------------------------------------------------------


def _mk_aged_tombstone(obs: Observation, days_ago: int = 60) -> None:
    """Emit a back-dated tombstone for *obs* so retention would sweep it."""
    aged = datetime.now(timezone.utc) - timedelta(days=days_ago)
    tomb = Tombstone(
        observation_id=obs.observation_id,
        reason='aged',
        deleted_at=aged.strftime('%Y-%m-%dT%H:%M:%S.%fZ'),
    )
    store.get_session().put(obs.tombstone_key_expr(), tomb.to_json())


def test_gc_project_filter_isolates(single_zenohd: Any) -> None:  # noqa: ARG001
    """Gc --project B must NOT remove tombstones whose observation has project=A."""
    obs_a = _mk_obs('project-A obs', project='proj-a')
    store.put_observation(obs_a)
    _mk_aged_tombstone(obs_a)
    _wait_obs_present(obs_a.observation_id)
    _wait_tomb_key_present(obs_a)

    purged = store.gc_expired_tombstones(retention_days=30, project='proj-b')
    assert purged == 0
    _barrier('gc-project-isolate')
    assert _obs_present(obs_a.observation_id), 'proj-a obs must survive gc --project proj-b'
    assert _tomb_keys_for(obs_a.observation_id) != [], 'proj-a tomb must survive gc --project proj-b'


def test_gc_project_filter_targets(single_zenohd: Any) -> None:  # noqa: ARG001
    """Gc --project A removes tombstones whose observation has project=A."""
    obs_a = _mk_obs('project-A obs to purge', project='proj-a')
    store.put_observation(obs_a)
    _mk_aged_tombstone(obs_a)
    _wait_obs_present(obs_a.observation_id)
    _wait_tomb_key_present(obs_a)

    purged = store.gc_expired_tombstones(retention_days=30, project='proj-a')
    assert purged >= 1
    _wait_obs_absent(obs_a.observation_id)
    _wait_tomb_absent(obs_a.observation_id)
    assert not _obs_present(obs_a.observation_id)
    assert _tomb_keys_for(obs_a.observation_id) == []


def test_gc_no_project_unchanged(single_zenohd: Any) -> None:  # noqa: ARG001
    """--project omitted sweeps all projects (existing behaviour unchanged)."""
    obs_a = _mk_obs('multi-proj gc test A', project='proj-x')
    obs_b = _mk_obs('multi-proj gc test B', project='proj-y')
    store.put_observation(obs_a)
    store.put_observation(obs_b)
    _mk_aged_tombstone(obs_a)
    _mk_aged_tombstone(obs_b)
    _wait_obs_present(obs_a.observation_id)
    _wait_obs_present(obs_b.observation_id)
    _wait_tomb_key_present(obs_a)
    _wait_tomb_key_present(obs_b)

    purged = store.gc_expired_tombstones(retention_days=30)
    assert purged >= 2
    _wait_obs_absent(obs_a.observation_id)
    _wait_obs_absent(obs_b.observation_id)
    assert not _obs_present(obs_a.observation_id)
    assert not _obs_present(obs_b.observation_id)


def test_gc_force_id_with_project_ignores_project(single_zenohd: Any) -> None:  # noqa: ARG001
    """--force-id takes precedence; --project is irrelevant to the ID-based path.

    When both --force-id and --project are supplied, physical_delete_observation
    is called for the given ID without any project check. This preserves the
    single-ID emergency-purge semantics.
    """
    obs = _mk_obs('force-id-project-combo', project='proj-z')
    store.put_observation(obs)
    store.put_tombstone(obs, reason='combo-test')
    _wait_obs_present(obs.observation_id)
    _wait_tomb_key_present(obs)

    # Simulates: mesh-mem gc --force-id <id> --project other-proj
    # _cmd_gc short-circuits to physical_delete_observation when force_id is set.
    obs_removed, tomb_removed = store.physical_delete_observation(obs.observation_id)
    assert obs_removed is True
    assert tomb_removed is True
    _wait_obs_absent(obs.observation_id)
    _wait_tomb_absent(obs.observation_id)
    assert not _obs_present(obs.observation_id)
    assert _tomb_keys_for(obs.observation_id) == []


# ---------------------------------------------------------------------------
# Issue #32 — project-scoped gc fast path via SQLite index
# ---------------------------------------------------------------------------


def test_gc_project_filter_skips_global_tomb_scan(
    single_zenohd: Any,  # noqa: ARG001
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Gc --project X must NOT enumerate the full mem/tomb/** Zenoh namespace (#32).

    Spy on ``_list_tombstones`` and assert it is *not* called when the
    SQLite-backed fast path can answer the project-scoped query. This
    is what unlocks O(N) on the project subset instead of O(M) on the
    global tombstone count.
    """
    obs = _mk_obs('proj-X tombed', project='proj-fast')
    store.put_observation(obs)
    _mk_aged_tombstone(obs)
    _wait_obs_present(obs.observation_id)
    _wait_tomb_key_present(obs)

    list_tomb_calls: list[bool] = []
    real_list = purge._list_tombstones

    def spy() -> Any:
        list_tomb_calls.append(True)
        return real_list()

    # The sweep internals live in purge.py now (#167).
    monkeypatch.setattr(purge, '_list_tombstones', spy)

    purged = store.gc_expired_tombstones(retention_days=30, project='proj-fast')
    assert purged == 1
    assert not list_tomb_calls, 'project-scoped gc must not invoke _list_tombstones (full mem/tomb/** scan)'
    _wait_obs_absent(obs.observation_id)
    _wait_tomb_absent(obs.observation_id)
    assert not _obs_present(obs.observation_id)
    assert _tomb_keys_for(obs.observation_id) == []


def test_gc_project_filter_always_rebuilds_for_correctness(
    single_zenohd: Any,  # noqa: ARG001
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Project-scoped gc must rebuild even when the SQLite sidecar is non-empty.

    Codex review P1: a partial sidecar (some rows from earlier short-
    lived runs) would otherwise let ``gc --project ...`` silently miss
    older project tombstones that legacy ``mem/tomb/**`` would have
    swept. The fix is to always realign the index from Zenoh before the
    project-scoped query, dropping the previous ``row_count() == 0``
    short-circuit.
    """
    from kioku_mesh.local_index import LocalIndex

    pre = _mk_obs('pre-existing live row', project='proj-pre')
    store.put_observation(pre)
    target = _mk_obs('to-be-purged in same proj', project='proj-pre')
    store.put_observation(target)
    _mk_aged_tombstone(target)
    _wait_obs_present(pre.observation_id)
    _wait_obs_present(target.observation_id)
    _wait_tomb_key_present(target)

    rebuild_calls: list[bool] = []
    orig = LocalIndex.rebuild_from_zenoh

    def tracking_rebuild(self: LocalIndex, session: object) -> Any:
        rebuild_calls.append(True)
        return orig(self, session)

    monkeypatch.setattr(LocalIndex, 'rebuild_from_zenoh', tracking_rebuild)

    purged = store.gc_expired_tombstones(retention_days=30, project='proj-pre')
    assert purged == 1
    assert rebuild_calls, (
        'project-scoped gc must always rebuild before the SQLite query (codex P1) '
        'even when the index already has rows from prior writes'
    )


def test_gc_project_filter_falls_back_when_index_disabled(
    single_zenohd: Any,  # noqa: ARG001
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Gc fast path silently falls through to the global Zenoh scan when the index is disabled.

    With ``KIOKU_MESH_DISABLE_INDEX=1`` the SQLite-fast path cannot run;
    correctness is preserved by the legacy ``_list_tombstones`` sweep.
    """
    monkeypatch.setenv('KIOKU_MESH_DISABLE_INDEX', '1')
    store._reset_index()  # reopen as disabled

    obs = _mk_obs('disabled-index gc fallback', project='proj-fb')
    store.put_observation(obs)
    _mk_aged_tombstone(obs)
    _wait_obs_present(obs.observation_id)
    _wait_tomb_key_present(obs)

    purged = store.gc_expired_tombstones(retention_days=30, project='proj-fb')
    assert purged == 1
    _wait_obs_absent(obs.observation_id)
    _wait_tomb_absent(obs.observation_id)
    assert not _obs_present(obs.observation_id)
    assert _tomb_keys_for(obs.observation_id) == []


def _mk_pc_obs(content: str, *, pc_id: str, session_id: str) -> Observation:
    return Observation(
        content=content,
        agent_family='claude',
        client_id='claude-code',
        pc_id=pc_id,
        session_id=session_id,
        project='bulk-pc-test',
    )


def test_bulk_purge_by_pc_id_dry_run_lists_matches_without_deleting(
    single_zenohd: Any,  # noqa: ARG001
) -> None:
    target_pc = 'a' * 32
    other_pc = 'b' * 32
    target_obs = [_mk_pc_obs(f'bench-{i}', pc_id=target_pc, session_id='bench-tier4-x') for i in range(3)]
    keep_obs = _mk_pc_obs('legit', pc_id=other_pc, session_id='real-sess')
    for o in target_obs:
        store.put_observation(o)
    store.put_observation(keep_obs)
    for o in target_obs:
        _wait_obs_present(o.observation_id)
    _wait_obs_present(keep_obs.observation_id)

    result = store.bulk_purge_by_pc_id(target_pc, execute=False)
    assert result.executed is False
    assert len(result.matches) == 3
    assert result.purged == 0
    assert result.sessions['bench-tier4-x'] == 3

    # All target obs still present after dry-run.
    for o in target_obs:
        assert _obs_present(o.observation_id)
    assert _obs_present(keep_obs.observation_id)


def test_bulk_purge_by_pc_id_execute_deletes_only_matching_pc(
    single_zenohd: Any,  # noqa: ARG001
) -> None:
    target_pc = 'c' * 32
    other_pc = 'd' * 32
    target_obs = [_mk_pc_obs(f'bench-{i}', pc_id=target_pc, session_id='bench-A') for i in range(2)]
    keep_obs = _mk_pc_obs('survivor', pc_id=other_pc, session_id='real')
    for o in target_obs:
        store.put_observation(o)
    store.put_observation(keep_obs)
    for o in target_obs:
        _wait_obs_present(o.observation_id)
    _wait_obs_present(keep_obs.observation_id)

    result = store.bulk_purge_by_pc_id(target_pc, execute=True)
    assert result.executed is True
    assert result.purged == 2
    assert result.failures == 0
    for o in target_obs:
        _wait_obs_absent(o.observation_id)

    for o in target_obs:
        assert not _obs_present(o.observation_id)
    assert _obs_present(keep_obs.observation_id), 'unrelated pc_id must survive purge'


def test_bulk_purge_by_pc_id_session_prefix_narrows_scope(
    single_zenohd: Any,  # noqa: ARG001
) -> None:
    pc = 'e' * 32
    bench_obs = _mk_pc_obs('bench', pc_id=pc, session_id='bench-tier4-7')
    real_obs = _mk_pc_obs('real work', pc_id=pc, session_id='engineering-1')
    store.put_observation(bench_obs)
    store.put_observation(real_obs)
    _wait_obs_present(bench_obs.observation_id)
    _wait_obs_present(real_obs.observation_id)

    result = store.bulk_purge_by_pc_id(pc, session_prefix='bench', execute=True)
    assert result.purged == 1
    assert result.failures == 0
    _wait_obs_absent(bench_obs.observation_id)

    assert not _obs_present(bench_obs.observation_id)
    assert _obs_present(real_obs.observation_id), 'session_prefix must shield non-bench sessions'


def test_bulk_purge_by_pc_id_no_match_returns_empty(
    single_zenohd: Any,  # noqa: ARG001
) -> None:
    result = store.bulk_purge_by_pc_id('9' * 32, execute=True)
    assert result.matches == []
    assert result.executed is False
    assert result.purged == 0


def test_bulk_purge_by_pc_id_also_purges_mirrored_tombstone(
    single_zenohd: Any,  # noqa: ARG001
) -> None:
    """Legitimate tombstones under the targeted pc_id are cleaned up too.

    The bulk path skips the global ``mem/tomb/**`` sweep but mirrors each
    matched obs into ``mem/tomb/...`` exact-key delete (codex review
    IMPORTANT 2). Without this, a legitimate ``mesh-mem delete`` call that
    happened earlier on the targeted pc_id would leave its tomb behind,
    and a later ``rebuild_from_zenoh`` could resurrect bookkeeping.
    """
    pc = 'f' * 32
    obs = _mk_pc_obs('legit-then-tombed', pc_id=pc, session_id='real-1')
    store.put_observation(obs)
    store.put_tombstone(obs, reason='user-deleted')
    _wait_obs_present(obs.observation_id)
    _wait_tomb_key_present(obs)
    assert _tomb_keys_for(obs.observation_id) != []

    result = store.bulk_purge_by_pc_id(pc, execute=True)
    assert result.purged == 1
    assert result.tombs_purged == 1
    _wait_obs_absent(obs.observation_id)
    _wait_tomb_absent(obs.observation_id)
    assert not _obs_present(obs.observation_id)
    assert _tomb_keys_for(obs.observation_id) == []


# ---------------------------------------------------------------------------
# Issue #70 — shadow retention sweep
# ---------------------------------------------------------------------------


def test_gc_expired_shadows_purges_aged_shadow_absent_upstream(single_zenohd: Any) -> None:  # noqa: ARG001
    """Aged shadow whose Zenoh obs is genuinely gone → physical_delete."""
    obs = _mk_obs('aged shadow', project='shadow-gc')
    idx = store.get_index()
    # Note: obs is NOT put to Zenoh, so the live re-verify will not find it.
    idx.upsert(obs)
    aged = (datetime.now(timezone.utc) - timedelta(days=60)).strftime('%Y-%m-%dT%H:%M:%S.%fZ')
    idx.mark_shadowed_missing(obs.observation_id, aged)

    purged, revived = store.gc_expired_shadows(retention_days=30)
    assert (purged, revived) == (1, 0)
    assert idx.find_by_id(obs.observation_id, include_deleted=True) is None


def test_gc_expired_shadows_keeps_fresh_shadow(single_zenohd: Any) -> None:  # noqa: ARG001
    obs = _mk_obs('fresh shadow', project='shadow-gc')
    idx = store.get_index()
    idx.upsert(obs)
    fresh = datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%S.%fZ')
    idx.mark_shadowed_missing(obs.observation_id, fresh)

    # Fresh shadow has no expired candidates → early-return (0, 0) without
    # paying for the Zenoh re-verify scan.
    purged, revived = store.gc_expired_shadows(retention_days=30)
    assert (purged, revived) == (0, 0)
    assert idx.find_by_id(obs.observation_id, include_deleted=True) is not None


def test_gc_expired_shadows_respects_project_filter(single_zenohd: Any) -> None:  # noqa: ARG001
    a = _mk_obs('proj-a aged shadow', project='shadow-a')
    b = _mk_obs('proj-b aged shadow', project='shadow-b')
    idx = store.get_index()
    # Neither is put to Zenoh, so both would be purged if surfaced. The
    # project filter must isolate them.
    idx.upsert(a)
    idx.upsert(b)
    aged = (datetime.now(timezone.utc) - timedelta(days=60)).strftime('%Y-%m-%dT%H:%M:%S.%fZ')
    idx.mark_shadowed_missing(a.observation_id, aged)
    idx.mark_shadowed_missing(b.observation_id, aged)

    purged, revived = store.gc_expired_shadows(retention_days=30, project='shadow-a')
    assert (purged, revived) == (1, 0)
    assert idx.find_by_id(a.observation_id, include_deleted=True) is None
    assert idx.find_by_id(b.observation_id, include_deleted=True) is not None


def test_gc_expired_shadows_revives_when_zenoh_still_has_obs(single_zenohd: Any) -> None:  # noqa: ARG001
    """Aged shadow but Zenoh still observes the obs → upsert revives the row.

    Regression for the false-shadow-deletion path. A rebuild flagged a row
    as shadowed during a transient gap. Retention has now elapsed, but the
    obs is once again visible upstream. The sweep must NOT physical-delete
    — that would erase still-live data and leave no obvious recovery
    short of replaying the original put.
    """
    obs = _mk_obs('shadow but upstream still has it', project='shadow-revive')
    # Put to Zenoh so the live re-verify hits the obs.
    store.put_observation(obs)
    _wait_obs_present(obs.observation_id)

    idx = store.get_index()
    idx.upsert(obs)
    aged = (datetime.now(timezone.utc) - timedelta(days=60)).strftime('%Y-%m-%dT%H:%M:%S.%fZ')
    idx.mark_shadowed_missing(obs.observation_id, aged)
    # Row is hidden from default search due to shadowed_at.
    assert idx.find_by_id(obs.observation_id) is None

    purged, revived = store.gc_expired_shadows(retention_days=30)
    assert (purged, revived) == (0, 1)
    # Upsert cleared shadowed_at → row is live again.
    hit = idx.find_by_id(obs.observation_id)
    assert hit is not None
    assert hit.observation_id == obs.observation_id


def test_gc_expired_shadows_handles_mixed_revive_and_purge(single_zenohd: Any) -> None:  # noqa: ARG001
    """One shadow that Zenoh has + one shadow Zenoh doesn't → revive one, purge one."""
    surviving = _mk_obs('upstream still has me', project='shadow-mixed')
    gone = _mk_obs('upstream really lost me', project='shadow-mixed')
    store.put_observation(surviving)
    # ``gone`` is not put to Zenoh on purpose.
    _wait_obs_present(surviving.observation_id)

    idx = store.get_index()
    idx.upsert(surviving)
    idx.upsert(gone)
    aged = (datetime.now(timezone.utc) - timedelta(days=60)).strftime('%Y-%m-%dT%H:%M:%S.%fZ')
    idx.mark_shadowed_missing(surviving.observation_id, aged)
    idx.mark_shadowed_missing(gone.observation_id, aged)

    purged, revived = store.gc_expired_shadows(retention_days=30)
    assert (purged, revived) == (1, 1)
    assert idx.find_by_id(surviving.observation_id) is not None
    assert idx.find_by_id(gone.observation_id, include_deleted=True) is None


def test_cli_gc_retention_sweeps_both_tomb_and_shadow(single_zenohd: Any) -> None:  # noqa: ARG001
    """``mesh-mem gc --retention-days N`` sweeps tombstones AND shadows by default."""
    from kioku_mesh.__main__ import main as cli_main

    aged_iso = (datetime.now(timezone.utc) - timedelta(days=60)).strftime('%Y-%m-%dT%H:%M:%S.%fZ')

    # Aged tombstone path (replays the existing tomb-retention test setup).
    tombed = _mk_obs('cli-gc tomb', project='cli-shadow-mix')
    store.put_observation(tombed)
    aged_tomb = Tombstone(observation_id=tombed.observation_id, reason='aged', deleted_at=aged_iso)
    store.get_session().put(tombed.tombstone_key_expr(), aged_tomb.to_json())
    _wait_obs_present(tombed.observation_id)
    _wait_tomb_key_present(tombed)

    # Aged shadow path (purely local index manipulation).
    shadowed = _mk_obs('cli-gc shadow', project='cli-shadow-mix')
    idx = store.get_index()
    idx.upsert(shadowed)
    idx.mark_shadowed_missing(shadowed.observation_id, aged_iso)

    rc = cli_main(['gc', '--retention-days', '30'])
    assert rc == 0
    _wait_obs_absent(tombed.observation_id)
    assert not _obs_present(tombed.observation_id)
    assert idx.find_by_id(shadowed.observation_id, include_deleted=True) is None


def test_cli_gc_no_shadow_prune_flag_skips_shadow_only(single_zenohd: Any) -> None:  # noqa: ARG001
    """``--no-shadow-prune`` keeps shadows untouched while still sweeping tombs."""
    from kioku_mesh.__main__ import main as cli_main

    aged_iso = (datetime.now(timezone.utc) - timedelta(days=60)).strftime('%Y-%m-%dT%H:%M:%S.%fZ')

    tombed = _mk_obs('cli-gc tomb (no-shadow)', project='cli-no-shadow')
    store.put_observation(tombed)
    aged_tomb = Tombstone(observation_id=tombed.observation_id, reason='aged', deleted_at=aged_iso)
    store.get_session().put(tombed.tombstone_key_expr(), aged_tomb.to_json())
    _wait_obs_present(tombed.observation_id)
    _wait_tomb_key_present(tombed)

    shadowed = _mk_obs('cli-gc shadow (no-shadow)', project='cli-no-shadow')
    idx = store.get_index()
    idx.upsert(shadowed)
    idx.mark_shadowed_missing(shadowed.observation_id, aged_iso)

    rc = cli_main(['gc', '--retention-days', '30', '--no-shadow-prune'])
    assert rc == 0
    _wait_obs_absent(tombed.observation_id)
    assert not _obs_present(tombed.observation_id)
    # Shadow survives because --no-shadow-prune was set.
    assert idx.find_by_id(shadowed.observation_id, include_deleted=True) is not None


def test_rebuild_then_gc_pipeline_discovers_and_processes_stale_row(single_zenohd: Any) -> None:  # noqa: ARG001
    """The composed pipeline (rebuild → gc) covers the stale-but-not-yet-shadowed path.

    This is the underlying contract the CLI driver depends on (#70 Finding 2).
    ``gc_expired_shadows`` alone only sees pre-existing shadow rows; the
    discovery step that turns a stale local row into a shadow candidate is
    ``rebuild_from_zenoh``. Run them in the order the CLI does and verify
    that a row that started with no ``shadowed_at`` actually reaches the
    purge branch.
    """
    # Stale local row: live in SQLite, never published to Zenoh.
    stale = _mk_obs('stale only in index', project='pipeline-discovery')
    idx = store.get_index()
    idx.upsert(stale)

    # Surviving row: properly published. Rebuild must leave it live.
    surviving = _mk_obs('upstream-live alongside stale', project='pipeline-discovery')
    store.put_observation(surviving)
    _wait_obs_present(surviving.observation_id)

    # Pre-state: stale has no shadowed_at — list_expired_shadowed_obs alone
    # would not surface it.
    assert idx.find_by_id(stale.observation_id) is not None

    # Step 1: reconcile. After this, stale.shadowed_at is set to "now".
    stats = idx.rebuild_from_zenoh(store.get_session())
    assert stats.shadowed >= 1
    assert idx.find_by_id(stale.observation_id) is None  # hidden by shadow

    # Step 2: sweep. ``now`` injected a day into the future so the freshly
    # stamped shadow_at falls before the cutoff (cutoff = future - 0d).
    future = datetime.now(timezone.utc) + timedelta(days=1)
    purged, revived = store.gc_expired_shadows(retention_days=0, now=future)
    assert purged >= 1
    assert revived == 0  # surviving was never shadowed → not a candidate

    # End state: stale purged, surviving still live.
    assert idx.find_by_id(stale.observation_id, include_deleted=True) is None
    assert idx.find_by_id(surviving.observation_id) is not None


def test_cli_gc_runs_rebuild_then_sweep_for_stale_row(single_zenohd: Any) -> None:  # noqa: ARG001
    """End-to-end pin: a single ``mesh-mem gc`` invocation closes the loop.

    Reproduces the standalone-CLI scenario from #70 Finding 2: no external
    rebuild has run, the SQLite index carries a stale live row whose obs
    is absent from Zenoh, and a one-shot ``mesh-mem gc --retention-days 0``
    must discover it (via the in-driver rebuild) and purge it (via the
    re-verifying shadow sweep) in the same process.
    """
    from kioku_mesh.__main__ import main as cli_main

    stale = _mk_obs('cli-discovery stale', project='cli-shadow-discovery')
    idx = store.get_index()
    idx.upsert(stale)

    surviving = _mk_obs('cli-discovery surviving', project='cli-shadow-discovery')
    store.put_observation(surviving)
    _wait_obs_present(surviving.observation_id)

    # Pre: stale has no shadowed_at yet — list_expired_shadowed_obs would miss it.
    assert idx.find_by_id(stale.observation_id) is not None

    # Tiny sleep so the rebuild-stamped shadow_at falls strictly before the
    # sweep's cutoff (both walk-clock ``datetime.now``; without this gap a
    # zero-retention sweep on a fast machine could see equality and skip).
    time.sleep(0.01)

    rc = cli_main(['gc', '--retention-days', '0'])
    assert rc == 0

    # Single CLI invocation did rebuild → shadow → re-verify → purge.
    assert idx.find_by_id(stale.observation_id, include_deleted=True) is None
    assert idx.find_by_id(surviving.observation_id) is not None


# ---------------------------------------------------------------------------
# Replicated-entry tier check on the gc / bulk-purge paths
# ---------------------------------------------------------------------------


def _mk_private_obs(content: str, *, project: str = 'gc-tier', pc_id: str = 'gc-pc') -> Observation:
    obs = _mk_obs(content, project=project)
    obs.visibility = 'user'
    obs.scope_id = 'alice'
    obs.pc_id = pc_id
    return obs


def _mesh_copy(obs: Observation, content: str) -> Observation:
    copy = Observation.from_json(obs.to_json())
    copy.content = content
    copy.visibility = 'mesh'
    copy.scope_id = ''
    return copy


def _put_stored(key: str, payload: str) -> None:
    session = store.get_session()
    session.put(key, payload)
    wait_until(lambda: storage_has(session, key), f'zenoh storage to hold {key}')


def test_gc_expired_shadows_does_not_revive_from_foreign_tier(single_zenohd: Any) -> None:  # noqa: ARG001
    """A same-id entry in another tier must not revive (overwrite) a shadowed row."""
    private = _mk_private_obs('private original')
    idx = store.get_index()
    idx.upsert(private)
    aged = (datetime.now(timezone.utc) - timedelta(days=60)).strftime('%Y-%m-%dT%H:%M:%S.%fZ')
    idx.mark_shadowed_missing(private.observation_id, aged)
    foreign = _mesh_copy(private, 'foreign copy')
    _put_stored(foreign.key_expr, foreign.to_json())

    _purged, revived = store.gc_expired_shadows(retention_days=30, project='gc-tier')

    assert revived == 0
    row = idx.find_by_id(private.observation_id, include_deleted=True)
    assert row is None or row.content == 'private original'


def test_gc_expired_tombstones_ignores_tomb_from_foreign_tier(single_zenohd: Any) -> None:  # noqa: ARG001
    """An aged tomb under another tier must not purge a row of the same id."""
    private = _mk_private_obs('private original')
    idx = store.get_index()
    idx.upsert(private)
    foreign = _mesh_copy(private, 'foreign copy')
    aged = (datetime.now(timezone.utc) - timedelta(days=60)).strftime('%Y-%m-%dT%H:%M:%S.%fZ')
    tomb = Tombstone(observation_id=private.observation_id, deleted_at=aged)
    _put_stored(foreign.tombstone_key_expr(), tomb.to_json())

    purge.gc_expired_tombstones(retention_days=30, only_ids={private.observation_id})

    row = idx.find_by_id(private.observation_id, include_deleted=True)
    assert row is not None and row.content == 'private original'


def test_bulk_purge_keeps_index_row_of_another_tier(single_zenohd: Any) -> None:  # noqa: ARG001
    """Purging a mesh entry by pc_id must not drop the index row of a same-id entry in another tier."""
    pc = 'e' * 32
    private = _mk_private_obs('private original', pc_id=pc)
    idx = store.get_index()
    idx.upsert(private)
    foreign = _mesh_copy(private, 'foreign copy')
    _put_stored(foreign.key_expr, foreign.to_json())

    store.bulk_purge_by_pc_id(pc, execute=True)

    row = idx.find_by_id(private.observation_id, include_deleted=True)
    assert row is not None and row.content == 'private original'


# ---------------------------------------------------------------------------
# Tombstone gc when one id has live entries in several tiers
# ---------------------------------------------------------------------------


def _aged_tomb(obs: Observation) -> Tombstone:
    aged = (datetime.now(timezone.utc) - timedelta(days=60)).strftime('%Y-%m-%dT%H:%M:%S.%fZ')
    return Tombstone(observation_id=obs.observation_id, deleted_at=aged)


def _two_tier_entries() -> tuple[Observation, Observation]:
    private = _mk_private_obs('private original')
    mesh = _mesh_copy(private, 'mesh copy')
    _put_stored(private.key_expr, private.to_json())
    _put_stored(mesh.key_expr, mesh.to_json())
    return private, mesh


def test_gc_tombstone_keeps_other_tier_entry_when_id_is_ambiguous(single_zenohd: Any) -> None:  # noqa: ARG001
    """A mesh tomb may purge the mesh entry but never the same-id entry in another tier."""
    private, mesh = _two_tier_entries()
    _put_stored(mesh.tombstone_key_expr(), _aged_tomb(mesh).to_json())

    purge.gc_expired_tombstones(retention_days=30, only_ids={private.observation_id})

    sess = store.get_session()
    assert storage_has(sess, private.key_expr), 'entry in another tier must survive'


def test_gc_tombstone_skips_when_tomb_tier_matches_no_entry(single_zenohd: Any) -> None:  # noqa: ARG001
    """A tomb whose tier matches none of several live entries purges nothing."""
    private, mesh = _two_tier_entries()
    team = _mesh_copy(private, 'team tomb')
    team.visibility, team.scope_id = 'team', 'kioku-mesh'
    tomb_key = team.tombstone_key_expr()
    _put_stored(tomb_key, _aged_tomb(team).to_json())

    purged = purge.gc_expired_tombstones(retention_days=30, only_ids={private.observation_id})

    sess = store.get_session()
    assert purged == 0
    assert storage_has(sess, private.key_expr)
    assert storage_has(sess, mesh.key_expr)
    assert storage_has(sess, tomb_key)


def test_gc_tombstone_still_purges_matching_tier_and_true_orphan(single_zenohd: Any) -> None:  # noqa: ARG001
    """Unambiguous cases are unchanged: tier-matching tomb purges entry, tomb with no entry anywhere is swept."""
    matched = _mk_obs('matched tier', project='gc-tier-ok')
    store.put_observation(matched)
    _put_stored(matched.tombstone_key_expr(), _aged_tomb(matched).to_json())
    orphan = _mk_obs('orphan tomb', project='gc-tier-ok')
    _put_stored(orphan.tombstone_key_expr(), _aged_tomb(orphan).to_json())

    purged = purge.gc_expired_tombstones(retention_days=30, only_ids={matched.observation_id, orphan.observation_id})

    sess = store.get_session()
    assert purged == 2
    wait_until(lambda: not storage_has(sess, matched.key_expr), 'matched obs to be purged')
    wait_until(lambda: not storage_has(sess, orphan.tombstone_key_expr()), 'orphan tomb to be purged')


class _ObsDeleteFailsSession:
    """Session fake whose ``delete`` raises only for obs keys (A-B20, #350)."""

    def __init__(self) -> None:
        self.delete_calls: list[str] = []

    def delete(self, key_expr: Any, *args: Any, **kwargs: Any) -> None:  # noqa: ARG002
        self.delete_calls.append(str(key_expr))
        if '/obs/' in str(key_expr):
            raise RuntimeError(f'obs delete refused: {key_expr}')


class _DisabledIndex:
    disabled = True


class _FakeStoreModule:
    def __init__(self, session: Any) -> None:
        self._session = session
        self._index = _DisabledIndex()

    def get_session(self) -> Any:
        return self._session

    def get_index(self) -> Any:
        return self._index


def test_execute_bulk_purge_keeps_tomb_when_obs_delete_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    """A failed obs delete must not drop the tomb, or the logically deleted obs resurrects (#350 A-B20)."""
    session = _ObsDeleteFailsSession()
    monkeypatch.setattr(purge, '_store', lambda: _FakeStoreModule(session))
    obs_key = 'mem/obs/claude/cc/pc/sess/obsid1'
    tomb_key = 'mem/tomb/claude/cc/pc/sess/obsid1'

    result = purge.execute_bulk_purge([(obs_key, 'obsid1', 'sess')])

    assert result == (0, 0, 1)
    assert obs_key in session.delete_calls
    assert tomb_key not in session.delete_calls


class _FakeOk:
    class _Payload:
        def __init__(self, text: str) -> None:
            self._text = text

        def to_string(self) -> str:
            return self._text

    def __init__(self, key: str, payload_json: str) -> None:
        self.key_expr = key
        self.payload = self._Payload(payload_json)


def test_scan_obs_by_pc_id_skips_non_dict_payload(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A payload that is valid JSON but not an object must not abort the scan (#350 A-B21)."""
    import json as _json

    good = Observation(
        content='x',
        agent_family='claude',
        client_id='c',
        pc_id='p' * 32,
        session_id='s',
        project='proj',
        visibility='mesh',
    )
    replies = [
        _FakeOk(good.key_expr.replace(good.observation_id, uuid.uuid4().hex), '[]'),
        _FakeOk(good.key_expr.replace(good.observation_id, uuid.uuid4().hex), '"str"'),
        _FakeOk(good.key_expr.replace(good.observation_id, uuid.uuid4().hex), 'null'),
        _FakeOk(good.key_expr, _json.dumps(_json.loads(good.to_json()))),
    ]
    monkeypatch.setattr(purge, '_store', lambda: _FakeStoreModule(object()))
    monkeypatch.setattr(purge, '_iter_ok_replies_over', lambda *a, **k: iter(replies))

    with caplog.at_level('WARNING'):
        out = purge._scan_obs_by_pc_id('p' * 32, '')

    assert [o[1] for o in out] == [good.observation_id]
    assert 'non-object' in caplog.text


_JST = timezone(timedelta(hours=9))


def test_gc_expired_tombstones_normalizes_non_utc_now(monkeypatch: pytest.MonkeyPatch) -> None:
    """cutoff_iso must be the UTC instant of a non-UTC aware ``now`` (#350 A-B22)."""
    captured: list[str] = []
    monkeypatch.setattr(purge, '_store', lambda: _FakeStoreModule(object()))
    monkeypatch.setattr(purge, '_list_tombstones', lambda: [])
    monkeypatch.setattr(purge, '_gc_via_sqlite_index', lambda idx, cutoff_iso, *a: captured.append(cutoff_iso) or 0)
    _FakeStoreModule.get_index = lambda self: type(
        'I', (), {'disabled': False, 'rebuild_from_zenoh': lambda s, x: None}
    )()
    purge.gc_expired_tombstones(retention_days=0, now=datetime(2026, 12, 5, 12, 0, tzinfo=_JST), project='p')
    assert captured == ['2026-12-05T03:00:00.000000Z']


def test_gc_expired_shadows_normalizes_non_utc_now(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: list[str] = []

    class _Idx:
        disabled = False

        def list_expired_shadowed_obs(self, cutoff_iso: str, project: str = '') -> list[str]:
            captured.append(cutoff_iso)
            return []

    class _Store:
        def get_index(self) -> Any:
            return _Idx()

    monkeypatch.setattr(purge, '_store', lambda: _Store())
    purge.gc_expired_shadows(retention_days=0, now=datetime(2026, 12, 5, 12, 0, tzinfo=_JST))
    assert captured == ['2026-12-05T03:00:00.000000Z']


def test_collect_gc_candidates_normalizes_non_utc_now() -> None:
    seen: dict[str, str] = {}

    class _Idx:
        disabled = False

        def list_expired_ttl_obs(self, now_iso: str, project: str = '') -> list[Any]:
            seen['now'] = now_iso
            return []

        def distinct_projects(self) -> list[str]:
            return ['p']

        def list_tombstoned_obs_in_project(self, proj: str, cutoff_iso: str) -> list[Any]:
            seen['cutoff'] = cutoff_iso
            return []

        def list_expired_shadowed_obs(self, cutoff_iso: str, project: str = '') -> list[str]:
            return []

    purge.collect_gc_candidates(_Idx(), retention_days=0, now=datetime(2026, 12, 5, 12, 0, tzinfo=_JST))  # type: ignore[arg-type]
    assert seen == {'now': '2026-12-05T03:00:00.000000Z', 'cutoff': '2026-12-05T03:00:00.000000Z'}


def test_purge_tomb_within_tier_keeps_tomb_when_obs_delete_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    """Obs must be deleted before the tomb, so a failed obs delete leaves the tomb (#372)."""
    session = _ObsDeleteFailsSession()
    monkeypatch.setattr(purge, 'delete_key', lambda k: session.delete(k))
    monkeypatch.setattr(purge, '_live_tiers_for_id', lambda oid: set())
    tomb_key = 'mem/tomb/claude/cc/pc/sess/obsid1'
    tomb = Tombstone(observation_id='obsid1', deleted_at='2020-01-01T00:00:00.000000Z')

    with pytest.raises(RuntimeError):
        purge._purge_tomb_within_tier(_FakeStoreModule(session), tomb_key, tomb)  # type: ignore[arg-type]

    assert tomb_key not in session.delete_calls
