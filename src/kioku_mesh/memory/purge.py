"""GC and bulk purge for kioku-mesh (extracted from ``store.py``, #167).

Named ``purge`` (not ``gc``) so the module does not shadow the stdlib
``gc`` module (ruff A005).

Owns every path that physically removes data from the mesh and the local
SQLite index:

    - ``delete_key`` / ``_broadcast_delete_best_effort``: the exact-key and
      best-effort wildcard Zenoh deletes the other paths build on
    - ``physical_delete_observation``: single-id emergency purge
      (``gc --force-id``)
    - ``scan_obs_by_pc_id`` / ``execute_bulk_purge`` /
      ``bulk_purge_by_pc_id``: pc-scoped mass cleanup (#66)
    - ``gc_expired_tombstones``: retention sweep, with the project-scoped
      SQLite fast path (#32) and the legacy global ``mem/tomb/**`` scan
    - ``gc_expired_shadows``: the rebuild-shadow → retention →
      physical-delete lifecycle (ADR-0011, Issue #70)

Collaborators that live in ``store`` (the session accessor, the index
handle, ``find_observation_by_id``, ``_parse_iso``) are resolved at call
time via :func:`_store` — the same lazy pattern as ``pending_queue`` /
``replication`` — so patching those *functions* on ``store`` keeps
affecting gc behavior and no sibling module is imported at load time.
Transport-owned internals (``_open_session``, ``_RETRYABLE_EXC``, the
``with_retry`` machinery) must be patched on kioku_mesh.transport``
instead (#172). ``store`` re-exports this module's surface, so
``store.gc_expired_tombstones`` and friends remain valid entry points.
"""

from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from dataclasses import field
from datetime import datetime
from datetime import timedelta
from datetime import timezone
import json
import logging
from types import ModuleType

from ..core.keyspace import broadcast_obs_selector
from ..core.keyspace import broadcast_tomb_selector
from ..core.keyspace import entry_matches_key
from ..core.keyspace import find_by_id_selector
from ..core.keyspace import key_tier_and_marker
from ..core.keyspace import mirror_to_obs_key
from ..core.keyspace import mirror_to_tomb_key
from ..core.keyspace import obs_id_from_key
from ..core.keyspace import OBS_MARKER
from ..core.keyspace import obs_tier
from ..core.keyspace import select_consistent_entries
from ..core.keyspace import TOMB_MARKER
from ..core.models import Observation
from ..core.models import Tombstone
from ..core.scope import obs_read_selectors
from ..core.scope import tomb_read_selectors
from ..core.transport import _iter_ok_replies
from ..core.transport import _iter_ok_replies_over
from ..core.transport import _iter_replies_over
from ..core.transport import _RETRYABLE_EXC
from ..core.transport import with_retry
from .local_index import LocalIndex

log = logging.getLogger(__name__)


def _store() -> ModuleType:
    """Return the ``store`` module, resolved lazily to avoid import cycles.

    Looked up at call time (not import time) so test monkeypatches on
    ``store`` attributes — ``get_session`` / ``get_index`` /
    ``find_observation_by_id`` — stay effective for gc internals.
    """
    from . import store

    return store


@with_retry
def delete_key(key_expr: str) -> None:
    """Physically remove a key from the mesh via ``session.delete``.

    Callers pass an exact key expression, not a wildcard — storage-backend
    support for wildcard delete is inconsistent across Zenoh versions, so
    the gc paths enumerate first and then delete one key at a time.
    """
    _store().get_session().delete(key_expr)


def _broadcast_delete_best_effort(key_expr: str) -> bool:
    """Send a wildcard ``session.delete`` as a best-effort broadcast.

    Unlike :func:`delete_key`, this helper accepts a wildcard key_expr and
    **does not raise** when the underlying backend rejects the pattern.
    Wildcard delete support varies by Zenoh version and storage plugin, so
    relying on it for correctness would regress the emergency-purge path
    on backends that refuse it. Failures are logged and swallowed; callers
    should treat the broadcast as additive insurance on top of exact-key
    deletes, not as a guaranteed purge.

    Returns ``True`` when the delete was issued without raising,
    ``False`` otherwise.
    """
    try:
        _store().get_session().delete(key_expr)
    except _RETRYABLE_EXC as e:
        log.warning('broadcast delete %s failed (retryable, ignored): %s', key_expr, e)
        return False
    except Exception as e:  # noqa: BLE001 — wildcard support varies; never crash the purge
        log.warning('broadcast delete %s failed (non-retryable, ignored): %s', key_expr, e)
        return False
    return True


@with_retry
def _list_tombstones() -> list[tuple[str, Tombstone]]:
    """Return ``(tomb_key_expr, tombstone)`` for every tombstone in the mesh.

    Used by gc only; the normal search path does not materialize tomb bodies.
    Malformed tomb payloads are logged and skipped so one bad record cannot
    block the whole sweep.
    """
    session = _store().get_session()
    out: list[tuple[str, Tombstone]] = []
    for ok in _iter_ok_replies_over(session, tomb_read_selectors()):
        key = str(ok.key_expr)
        # Canonical gate (ADR-0019 Phase B): the broadened selector can match
        # off-shape keys; never feed those into the delete paths.
        if obs_id_from_key(key) is None:
            log.debug('skip non-canonical tomb key in gc scan: %s', key)
            continue
        try:
            tomb = Tombstone.from_json(ok.payload.to_string())
        except Exception as e:  # noqa: BLE001
            log.warning('skip malformed tombstone at %s: %s', ok.key_expr, e)
            continue
        out.append((key, tomb))
    return out


def _delete_all_keys_for_id(observation_id: str) -> tuple[int, int]:
    """Enumerate and exact-delete every canonical obs / tomb key carrying ``observation_id``.

    Covers ALL namespaces (legacy + ADR-0019 tiers). This is the
    rolling-upgrade safety net (Codex review on PR #179): an old writer may
    have placed the tombstone under the legacy namespace while the
    observation itself lives under a tiered key (or vice versa), so
    deleting only the mirror-derived counterpart would leave the real key
    behind — and a later rebuild would resurrect the deleted observation.

    Enumerate-then-delete with exact keys (wildcard delete support varies
    by backend); only keys that pass the canonical parser AND whose leaf id
    matches are touched. Returns ``(obs_keys_deleted, tomb_keys_deleted)``.
    """
    session = _store().get_session()
    obs_deleted = 0
    tomb_deleted = 0
    for selector, is_obs in (
        (broadcast_obs_selector(observation_id), True),
        (broadcast_tomb_selector(observation_id), False),
    ):
        keys: list[str] = []
        for ok in _iter_ok_replies(session, selector):
            key = str(ok.key_expr)
            if obs_id_from_key(key) != observation_id:
                continue
            keys.append(key)
        for key in keys:
            session.delete(key)
            if is_obs:
                obs_deleted += 1
            else:
                tomb_deleted += 1
    return obs_deleted, tomb_deleted


def physical_delete_observation(observation_id: str) -> tuple[bool, bool]:
    """Physically purge an observation and any matching tombstones from the mesh.

    Locates every canonical obs / tomb key carrying ``observation_id`` via
    per-id leaf selectors across all namespaces (legacy + ADR-0019 tiers)
    and exact-deletes each — this covers the orphan-tomb case (a tomb
    replicated here without its obs) and the mixed-namespace case where
    the obs and its tombstone live under different prefixes.

    After the per-key deletes we additionally broadcast a wildcard-pattern
    ``session.delete`` for both ``mem/obs/*/*/*/*/{id}`` and
    ``mem/tomb/*/*/*/*/{id}`` via :func:`_broadcast_delete_best_effort`.
    This belt-and-suspenders step reaches any currently-connected storage
    replica whose copy we did not see via the live query (e.g. a peer
    whose replication lag meant our initial enumeration missed it). The
    broadcast is **best-effort** — wildcard delete support varies by
    Zenoh version and backend, so failures are logged and swallowed; we
    must not turn the emergency purge into a hard error on a backend that
    refuses the pattern.

    Returns:
        ``(obs_removed, tomb_removed)``. Reports what this router observed
        locally. A ``False`` return after broadcast still represents a
        best-effort purge across the mesh; callers should run the same
        command on every replica that might hold the key when a full
        split-brain guarantee is needed.
    """
    store = _store()
    # Per-id enumeration across ALL namespaces (legacy + tiered) replaces the
    # old global mem/tomb/** scan: cheaper on populated meshes and immune to
    # the mixed-namespace case where the obs and its tombstone live under
    # different prefixes (rolling upgrade).
    obs_deleted, tomb_deleted = _delete_all_keys_for_id(observation_id)
    obs_removed = obs_deleted > 0

    # Broadcast wildcard deletes so reachable peers that didn't surface
    # via the live query above still drop matching keys. Key layout is
    # ``mem/{obs|tomb}/{agent}/{client}/{pc}/{session}/{observation_id}``,
    # so ``*/*/*/*`` matches the four identity segments below the prefix.
    # Best-effort: wildcard delete support varies by backend.
    _broadcast_delete_best_effort(broadcast_obs_selector(observation_id))
    _broadcast_delete_best_effort(broadcast_tomb_selector(observation_id))

    # Drop the local SQLite row too; otherwise readers would still see the
    # observation via the index even though Zenoh has dropped it.
    store.get_index().physical_delete(observation_id)

    return (obs_removed, tomb_deleted > 0)


@dataclass
class BulkPurgeResult:
    """Outcome of :func:`bulk_purge_by_pc_id`.

    ``matches`` is always populated (used for the dry-run histogram); the
    delete counters are zero when ``executed=False``.
    """

    matches: list[tuple[str, str, str]] = field(default_factory=list)
    sessions: 'Counter[str]' = field(default_factory=Counter)
    purged: int = 0
    tombs_purged: int = 0
    failures: int = 0
    executed: bool = False


@with_retry
def _scan_obs_by_pc_id(
    pc_id: str,
    session_prefix: str,
) -> list[tuple[str, str, str]]:
    """Return ``(obs_key, observation_id, session_id)`` for matching obs.

    Reads ``mem/obs/**`` raw JSON instead of ``Observation.from_json`` so a
    payload with a now-invalid ``memory_type`` (legacy v0.2.2 enum) does not
    spam the per-record clamping WARNING during the scan — the bulk-purge
    callers do not need a parsed Observation, only the identity fields.
    """
    session = _store().get_session()
    out: list[tuple[str, str, str]] = []
    for ok in _iter_ok_replies_over(session, obs_read_selectors(), timeout=30.0):
        key_id = obs_id_from_key(str(ok.key_expr))
        if key_id is None:
            continue
        try:
            payload = json.loads(ok.payload.to_string())
        except (json.JSONDecodeError, ValueError):
            continue
        if not isinstance(payload, dict):
            log.warning('skip non-object obs payload under %s (got %s)', ok.key_expr, type(payload).__name__)
            continue
        if payload.get('pc_id') != pc_id:
            continue
        sid = payload.get('session_id', '')
        if session_prefix and not sid.startswith(session_prefix):
            continue
        obs_id = payload.get('observation_id')
        if not isinstance(obs_id, str) or obs_id != key_id:
            continue
        # Shared key tier / marker check (same as the replication subscriber).
        payload_tier = (payload.get('visibility') or '', payload.get('scope_id') or '')
        if not entry_matches_key(str(ok.key_expr), OBS_MARKER, obs_id, payload_tier):
            continue
        out.append((str(ok.key_expr), obs_id, sid))
    return out


def scan_obs_by_pc_id(
    pc_id: str,
    *,
    session_prefix: str = '',
) -> tuple[list[tuple[str, str, str]], 'Counter[str]']:
    """Return ``(matches, per-session counter)`` for a pc-scoped scan.

    Public scan-only entrypoint. The CLI calls this first (dry-run output +
    confirm prompt), then hands the same ``matches`` list to
    :func:`execute_bulk_purge` to avoid re-scanning ``mem/obs/**`` a second
    time on the destructive pass.
    """
    matches = _scan_obs_by_pc_id(pc_id, session_prefix)
    sessions: Counter[str] = Counter(sid for _, _, sid in matches)
    return matches, sessions


def execute_bulk_purge(
    matches: list[tuple[str, str, str]],
    *,
    progress_every: int = 500,
    on_progress: Callable[[int, int, int, int], None] | None = None,
) -> tuple[int, int, int]:
    """Delete every ``(obs_key, obs_id, _)`` in ``matches`` plus mirrored tombs.

    Returns ``(purged_obs, purged_tombs, failures)``. See
    :func:`bulk_purge_by_pc_id` for the rationale on skipping the global
    tomb sweep + wildcard broadcast and on the lexical obs→tomb mirror.
    """
    if not matches:
        return (0, 0, 0)
    store = _store()
    session = store.get_session()
    idx = store.get_index()
    purged = 0
    tombs_purged = 0
    failures = 0
    total = len(matches)
    for i, (obs_key, obs_id, _sid) in enumerate(matches, start=1):
        obs_deleted = False
        try:
            session.delete(obs_key)
            # Shared key tier check: only drop the index row when it lives in
            # the tier of the key just deleted, not a same-id row elsewhere.
            if not idx.disabled and entry_matches_key(obs_key, OBS_MARKER, obs_id, idx.known_tier(obs_id)):
                idx.physical_delete(obs_id)
            purged += 1
            obs_deleted = True
        except Exception as e:  # noqa: BLE001 — one bad key must not abort the sweep
            failures += 1
            log.warning('bulk purge failed for %s: %s', obs_id, e)
        # Mirror-delete the tomb slot only when the obs delete succeeded: a
        # surviving obs without its tomb would resurrect a logically deleted
        # observation (#350 A-B20). Lexical replace because keys share the
        # ``mem/{obs|tomb}/{ident}/{obs_id}`` layout. Counted separately and
        # wrapped in its own try so an obs-side success is never invalidated
        # by a tomb-side transport hiccup. The Zenoh ``delete`` is a no-op
        # when the tomb slot is absent (bench-obs case), so always safe.
        if obs_deleted:
            tomb_key = obs_key
            try:
                tomb_key = mirror_to_tomb_key(obs_key)
                session.delete(tomb_key)
                tombs_purged += 1
            except Exception as e:  # noqa: BLE001 — best-effort tomb cleanup
                log.debug('bulk purge tomb delete failed for %s: %s', tomb_key, e)
        if on_progress is not None and i % progress_every == 0:
            on_progress(i, total, purged, failures)
    return (purged, tombs_purged, failures)


def bulk_purge_by_pc_id(
    pc_id: str,
    *,
    session_prefix: str = '',
    execute: bool = False,
    progress_every: int = 500,
    on_progress: Callable[[int, int, int, int], None] | None = None,
) -> BulkPurgeResult:
    """Purge every obs that matches ``pc_id`` (and optionally a session prefix).

    Use case: a benchmark / smoke run on a peer host saved tens of thousands
    of synthetic observations under a throwaway ``session_id`` and they are
    now flooding the mesh. Operators scope the purge by ``pc_id`` and may
    further narrow with ``session_prefix`` so legitimate working memory on
    that host is not destroyed.

    Skips the global ``mem/tomb/**`` orphan sweep and the per-id wildcard
    broadcast that :func:`physical_delete_observation` performs. The global
    sweep stalls on ``GET_TIMEOUT`` past 30k tombstones, and the wildcard
    broadcast targets a single ``observation_id`` suffix — both are wrong
    primitives for a multi-id bulk path. Instead, for every matched obs we
    additionally exact-key delete the mirrored ``mem/tomb/...`` slot via
    :func:`execute_bulk_purge`, so any legitimate tombstones that happen to
    fall under the same ``pc_id`` are also cleaned up at O(1)/match.

    ``execute=False`` returns the match list + per-session histogram without
    issuing deletes (dry-run). ``progress_every`` / ``on_progress`` give the
    CLI a hook for streaming progress without coupling I/O into the gc path.

    Convenience wrapper that runs both phases back-to-back. The CLI uses
    :func:`scan_obs_by_pc_id` + :func:`execute_bulk_purge` directly so it
    can interpose a user-confirm prompt between the two phases without
    paying for a second scan.
    """
    matches, sessions = scan_obs_by_pc_id(pc_id, session_prefix=session_prefix)
    if not execute or not matches:
        return BulkPurgeResult(matches=matches, sessions=sessions, executed=False)
    purged, tombs_purged, failures = execute_bulk_purge(
        matches,
        progress_every=progress_every,
        on_progress=on_progress,
    )
    return BulkPurgeResult(
        matches=matches,
        sessions=sessions,
        purged=purged,
        tombs_purged=tombs_purged,
        failures=failures,
        executed=True,
    )


@dataclass(frozen=True)
class GcCandidate:
    """One row the stale-observation sweep would act on (Issue #272).

    ``action`` is what ``--execute`` would do, not what already happened:
    ``tombstone`` for a live-but-lapsed TTL row (soft delete, still
    recoverable until the retention sweep catches it), ``physical-delete``
    for rows that already sat in a hidden state past the retention window.
    """

    observation_id: str
    reason: str
    action: str
    project: str = ''
    detail: str = ''


@dataclass
class GcCandidates:
    """Grouped output of :func:`collect_gc_candidates`."""

    expired_ttl: list[GcCandidate] = field(default_factory=list)
    expired_tombstones: list[GcCandidate] = field(default_factory=list)
    expired_shadows: list[GcCandidate] = field(default_factory=list)

    def all(self) -> list[GcCandidate]:
        """Return every candidate, TTL first (the only bucket that soft-deletes)."""
        return [*self.expired_ttl, *self.expired_tombstones, *self.expired_shadows]

    def total(self) -> int:
        """Return the candidate count across all three buckets."""
        return len(self.expired_ttl) + len(self.expired_tombstones) + len(self.expired_shadows)


def collect_gc_candidates(
    idx: LocalIndex,
    *,
    retention_days: int = 30,
    project: str = '',
    now: datetime | None = None,
) -> GcCandidates:
    """Enumerate what a stale-observation sweep would touch, without touching it.

    Read-only by construction — it only calls the three listing methods on
    ``LocalIndex`` and never a delete path, so the dry-run CLI cannot destroy
    anything even if a later refactor forgets the ``--execute`` gate.

    Reuses the existing retention listings rather than re-deriving them:
    :meth:`~.local_index.LocalIndex.list_tombstoned_obs_in_project` (#32) and
    :meth:`~.local_index.LocalIndex.list_expired_shadowed_obs` (#70). The
    tombstone listing is project-scoped by design, so an empty ``project``
    fans out over :meth:`~.local_index.LocalIndex.distinct_projects` — that
    covers every project present in the index but, unlike the global
    ``mem/tomb/**`` scan, not orphan tombstones whose observation is absent
    locally. Those are left to ``kioku-mesh gc``.

    ``retention_days`` applies to the tombstone / shadow buckets only. TTL
    expiry is an absolute instant chosen by the writer, so a lapsed row is a
    candidate immediately — deferring it by a retention window would just
    reintroduce the residue this sweep exists to remove.
    """
    if retention_days < 0:
        raise ValueError(f'retention_days must be >= 0, got {retention_days}')
    if now is None:
        now = datetime.now(timezone.utc)
    now = now.astimezone(timezone.utc)
    now_iso = now.strftime('%Y-%m-%dT%H:%M:%S.%fZ')
    cutoff_iso = (now - timedelta(days=retention_days)).strftime('%Y-%m-%dT%H:%M:%S.%fZ')

    out = GcCandidates()
    if idx.disabled:
        return out

    for obs_id, proj, expires_at, summary in idx.list_expired_ttl_obs(now_iso=now_iso, project=project):
        out.expired_ttl.append(
            GcCandidate(
                observation_id=obs_id,
                reason='expired-ttl',
                action='tombstone',
                project=proj,
                detail=f'expires_at={expires_at} summary={summary[:60]}',
            )
        )

    projects = [project] if project else idx.distinct_projects()
    for proj in projects:
        for obs_id, _payload_json in idx.list_tombstoned_obs_in_project(proj, cutoff_iso):
            out.expired_tombstones.append(
                GcCandidate(
                    observation_id=obs_id,
                    reason='expired-tombstone',
                    action='physical-delete',
                    project=proj,
                    detail=f'tombstoned before {cutoff_iso}',
                )
            )

    for obs_id in idx.list_expired_shadowed_obs(cutoff_iso, project=project):
        out.expired_shadows.append(
            GcCandidate(
                observation_id=obs_id,
                reason='expired-shadow',
                action='physical-delete',
                project=project,
                detail=f'shadowed before {cutoff_iso}',
            )
        )
    return out


def _gc_via_sqlite_index(
    idx: LocalIndex,
    cutoff_iso: str,
    project: str,
    only_ids: set[str] | None = None,
) -> int:
    """Project-scoped gc that drives deletes from the local SQLite index.

    Bypasses the global ``mem/tomb/**`` scan and the per-id Zenoh fallback
    that the legacy path pays. Each obs+tomb is removed by the exact key
    expression derived from the cached payload, so the cost is O(N) on
    the project-scoped subset (#32). Orphan tombstones (no obs row) are
    silently skipped — same semantic as the legacy path's
    ``log.warning('skip orphan tomb ... under project filter')`` branch.

    ``only_ids`` bounds the sweep to a pre-approved id set; see
    :func:`gc_expired_tombstones`.
    """
    purged = 0
    for obs_id, payload_json in idx.list_tombstoned_obs_in_project(project, cutoff_iso):
        if only_ids is not None and obs_id not in only_ids:
            continue
        try:
            obs = Observation.from_json(payload_json)
        except Exception as e:  # noqa: BLE001
            log.warning('gc fast-path skip malformed payload for %s: %s', obs_id, e)
            continue
        delete_key(obs.key_expr)
        delete_key(obs.tombstone_key_expr())
        # Rolling-upgrade safety net: tomb/obs replicas may sit under other
        # namespaces than the payload-derived pair (Codex review on PR #179).
        try:
            _delete_all_keys_for_id(obs_id)
        except Exception as e:  # noqa: BLE001 — best-effort widening of an already-issued purge
            log.warning('gc fast-path cross-namespace sweep failed for %s: %s', obs_id, e)
        idx.physical_delete(obs_id)
        purged += 1
    return purged


def _tomb_key_consistent(tomb_key: str, tomb: Tombstone, obs: Observation | None) -> bool:
    """Return True when ``tomb_key`` may drive a purge of ``obs``.

    Defense against a misrouted / corrupted tombstone whose key suffix
    disagrees with its body ``observation_id``: mirroring ``tomb_key`` to
    ``mem/obs/...`` would otherwise delete an unrelated obs. The shared key
    tier / marker check (same as the replication subscriber) also requires
    the tomb to sit in the tier of the observation it purges. Either way the
    tomb is skipped conservatively — it stays, no obs is touched.
    """
    if tomb_key.rsplit('/', 1)[-1] != tomb.observation_id:
        log.warning('skip tomb with key-suffix/body mismatch: key=%s body_id=%s', tomb_key, tomb.observation_id)
        return False
    if not entry_matches_key(tomb_key, TOMB_MARKER, tomb.observation_id, obs_tier(obs) if obs else None):
        log.warning('skip tomb whose key tier/marker disagree with its observation: %s', tomb_key)
        return False
    return True


@with_retry
def _live_tiers_for_id(observation_id: str) -> set[tuple[str, str]]:
    """Return the ``(visibility, scope_id)`` tiers holding a consistent live entry for ``observation_id``."""
    session = _store().get_session()
    tiers: set[tuple[str, str]] = set()
    for ok in _iter_ok_replies(session, find_by_id_selector(observation_id)):
        key = str(ok.key_expr)
        try:
            obs = Observation.from_json(ok.payload.to_string())
        except Exception:  # noqa: BLE001
            continue
        if entry_matches_key(key, OBS_MARKER, observation_id, obs_tier(obs)):
            tiers.add(obs_tier(obs))
    return tiers


def _purge_tomb_within_tier(store: ModuleType, tomb_key: str, tomb: Tombstone) -> bool:
    """Purge ``tomb`` and its observation without widening past the tomb's tier; return True if purged.

    The same id may have live entries in several tiers, which the
    single-result lookup in the caller cannot represent. With several tiers,
    a tomb matching none of them is skipped, and a matching one removes only
    its own tier's keys. With one tier (or none: a true orphan) the
    cross-namespace sweep runs as before.
    """
    live_tiers = _live_tiers_for_id(tomb.observation_id)
    tomb_tier = (key_tier_and_marker(tomb_key) or ('', '', ''))[:2]
    if live_tiers and tomb_tier not in live_tiers:
        log.warning('skip tomb whose tier matches none of the live entries: %s', tomb_key)
        return False
    # Delete the obs before the tomb: if the obs delete fails the tomb must
    # stay, or the logically deleted obs would resurrect (#372).
    delete_key(mirror_to_obs_key(tomb_key))
    delete_key(tomb_key)
    if len(live_tiers) > 1:
        idx = store.get_index()
        if idx.known_tier(tomb.observation_id) == tomb_tier:
            idx.physical_delete(tomb.observation_id)
        return True
    # Rolling-upgrade safety net: the obs (or replica tombs) may live
    # under a different namespace than this tomb — e.g. a tiered obs
    # tombstoned by an old writer under the legacy prefix. Sweep every
    # canonical key for the id so nothing survives to resurrect on the
    # next rebuild (Codex review on PR #179).
    try:
        _delete_all_keys_for_id(tomb.observation_id)
    except Exception as e:  # noqa: BLE001 — best-effort widening of an already-issued purge
        log.warning('gc cross-namespace sweep failed for %s: %s', tomb.observation_id, e)
    # Mirror the purge into the SQLite sidecar so the row does not
    # outlive the Zenoh delete.
    store.get_index().physical_delete(tomb.observation_id)
    return True


def gc_expired_tombstones(
    retention_days: int = 30,
    now: datetime | None = None,
    project: str = '',
    only_ids: set[str] | None = None,
) -> int:
    """Physically purge tombstones older than ``retention_days`` along with their observations.

    When ``project`` is non-empty, only tombstones whose corresponding
    observation has ``project == project`` are purged. Orphan tombstones
    (observation absent) are skipped conservatively when a project filter is
    active because the project cannot be determined. When ``project`` is empty
    (default) all expired tombstones are swept regardless of project.

    ``only_ids`` bounds the sweep to a caller-supplied id set — the
    snapshot a confirmation prompt already showed the user. ``None``
    (default) keeps the unbounded behaviour ``kioku-mesh gc`` relies on;
    an empty set deletes nothing. ``gc-observations`` passes its reviewed
    candidates so the retention window cannot widen the blast radius
    between preview and execute (PR #273 review B1).

    ``--force-id`` callers use :func:`physical_delete_observation` directly
    and are not affected by this filter.

    Tombstones whose ``deleted_at`` cannot be parsed are left in place
    (conservative — never delete on ambiguity).

    Project-scoped path (``project != ''``) uses the local SQLite index
    (#32). gc is a batch operation, so correctness outranks the rebuild
    cost — we **always** ``rebuild_from_zenoh`` before the SQLite query
    rather than trusting that a non-empty sidecar reflects the full mesh.
    A previous ``row_count() == 0`` gate (codex review P1) silently
    missed older tombstones whenever the index had been partially
    populated by short-lived runs that did not align with zenoh. The
    rebuild is idempotent — repeat callers within the same process pay
    for two ``mem/{obs,tomb}/**`` scans, but no per-id Zenoh fallback,
    so total cost is still well below the legacy ``_list_tombstones``
    + per-id ``find_observation_by_id`` path on populated meshes.

    Returns:
        Count of tombstones purged. The matching observation key is also
        deleted when present, but the return value counts tomb sweeps only.
    """
    if retention_days < 0:
        raise ValueError(f'retention_days must be >= 0, got {retention_days}')
    if now is None:
        now = datetime.now(timezone.utc)
    now = now.astimezone(timezone.utc)
    cutoff = now - timedelta(days=retention_days)
    cutoff_iso = cutoff.strftime('%Y-%m-%dT%H:%M:%S.%fZ')

    store = _store()
    if project:
        idx = store.get_index()
        if not idx.disabled:
            try:
                idx.rebuild_from_zenoh(store.get_session())
                return _gc_via_sqlite_index(idx, cutoff_iso, project, only_ids)
            except Exception as e:  # noqa: BLE001
                log.warning(
                    'gc project-scoped fast path failed (%s); falling through to global Zenoh scan',
                    e,
                )

    purged = 0
    for tomb_key, tomb in _list_tombstones():
        if only_ids is not None and tomb.observation_id not in only_ids:
            continue
        deleted_dt = store._parse_iso(tomb.deleted_at)  # noqa: SLF001 — store collaborator, see _store()
        if deleted_dt is None:
            log.warning('skip tomb with unparseable deleted_at: %s', tomb_key)
            continue
        if deleted_dt >= cutoff:
            continue
        obs = store.find_observation_by_id(tomb.observation_id)
        if not _tomb_key_consistent(tomb_key, tomb, obs):
            continue
        if project:
            if obs is None:
                log.warning('skip orphan tomb (no obs found) under project filter: %s', tomb_key)
                continue
            if obs.project != project:
                continue
        if not _purge_tomb_within_tier(store, tomb_key, tomb):
            continue
        purged += 1
    return purged


def gc_expired_shadows(
    retention_days: int = 30,
    now: datetime | None = None,
    project: str = '',
    only_ids: set[str] | None = None,
) -> tuple[int, int]:
    """Sweep shadow rows older than the cutoff, re-verifying each against Zenoh.

    Shadows are rows that :meth:`LocalIndex.rebuild_from_zenoh` flagged
    because the row existed locally but did not appear in the Zenoh scan
    at that moment (ADR-0011, Issue #70). The shadow is a *guess about
    the past*, not a fact about now — a peer may have rejoined since,
    or a transient storage gap may have healed. So before physically
    deleting a long-shadowed row we re-query the live Zenoh state and
    branch:

    - ``obs_id`` still observable upstream → ``upsert`` the live obs,
      which clears ``shadowed_at`` (false-shadow recovery).
    - ``obs_id`` genuinely absent upstream → ``physical_delete`` the
      local row, completing the rebuild-shadow → retention →
      physical-delete lifecycle.

    This function operates only on rows that **already carry**
    ``shadowed_at``. Driving the *discovery* path — turning a stale-
    but-not-yet-shadowed live row into a shadow candidate — is the
    caller's responsibility, typically by running
    :meth:`LocalIndex.rebuild_from_zenoh` first. The CLI ``_cmd_gc``
    driver does that explicitly before invoking this function so that
    one-shot ``kioku-mesh gc`` (which skips startup rebuild per #38)
    still reaches the discovery branch.

    If the live Zenoh query fails the sweep is skipped entirely
    (returns ``(0, 0)``) — never delete on transport ambiguity.

    ``project`` mirrors the tombstone sweep filter. ``only_ids`` bounds the
    sweep to a caller-supplied id set the same way
    :func:`gc_expired_tombstones` does, so ``gc-observations`` acts on the
    snapshot it previewed rather than re-deriving one (PR #273 review B1).

    Returns ``(purged, revived)``.
    """
    if retention_days < 0:
        raise ValueError(f'retention_days must be >= 0, got {retention_days}')
    if now is None:
        now = datetime.now(timezone.utc)
    now = now.astimezone(timezone.utc)
    cutoff = now - timedelta(days=retention_days)
    cutoff_iso = cutoff.strftime('%Y-%m-%dT%H:%M:%S.%fZ')

    store = _store()
    idx = store.get_index()
    if idx.disabled:
        return (0, 0)
    candidate_ids = idx.list_expired_shadowed_obs(cutoff_iso, project=project)
    if only_ids is not None:
        candidate_ids = [obs_id for obs_id in candidate_ids if obs_id in only_ids]
    if not candidate_ids:
        return (0, 0)
    candidate_set = set(candidate_ids)

    # Live re-verify. Conservative on transport failure: skip the whole
    # sweep so we never destroy a row whose upstream state we did not
    # actually confirm to be absent.
    scanned: list[tuple[str, Observation]] = []
    try:
        session = store.get_session()
        # ADR-0019 Phase A: re-verify against legacy + tiered namespaces so a
        # row that lives under mem/{mesh,user,team}/... is not wrongly purged.
        for reply in _iter_replies_over(session, obs_read_selectors(), timeout=30.0):
            if not reply.ok:
                continue
            # Only a payload under a canonical key whose leaf id matches the
            # payload id may revive a shadowed row (Codex review on PR #177).
            key_id = obs_id_from_key(str(reply.ok.key_expr))
            if key_id is None:
                continue
            try:
                obs = Observation.from_json(reply.ok.payload.to_string())
            except Exception as e:  # noqa: BLE001
                log.warning('gc_expired_shadows skip malformed obs payload: %s', e)
                continue
            if obs.observation_id != key_id:
                continue
            if obs.observation_id in candidate_set:
                scanned.append((str(reply.ok.key_expr), obs))
    except Exception as e:  # noqa: BLE001
        log.warning('gc_expired_shadows Zenoh re-verify failed, skipping sweep: %s', e)
        return (0, 0)

    # Shared key tier / marker check (same as the replication subscriber): only
    # an entry in the shadowed row's own tier may revive it.
    consistent, _ = select_consistent_entries(scanned, [], idx.known_tier)
    zenoh_obs_by_id = {obs.observation_id: obs for obs in consistent}

    purged = 0
    revived = 0
    for obs_id in candidate_ids:
        obs = zenoh_obs_by_id.get(obs_id)
        if obs is not None:
            # Upsert revives the row: ON CONFLICT sets shadowed_at = NULL.
            idx.upsert(obs)
            revived += 1
        else:
            idx.physical_delete(obs_id)
            purged += 1
    return (purged, revived)
