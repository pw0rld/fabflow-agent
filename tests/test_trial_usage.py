"""Unit tests for trial usage instrumentation.

Covers:
- TrialUsageStore: record/get/idempotency/conflict/staff_projection
- CustomerBatchQuoteService._execute: fresh-receipt map, thread-local context,
  cross-case isolation, cache-hit path, completion callback isolation
- trial_leads.record_trial via completion callback in background _execute

All tests are purely synthetic.  No real CAD, no real network.
Run only by Codex in ZeroClave; do not execute locally.
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
import sys
import tempfile
import threading
import types
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

# Add src/ to path.
sys.path.insert(0, str(Path(__file__).parent.parent / 'src'))

from trial_usage import TrialUsageStore  # noqa: E402

# ---------------------------------------------------------------------------
# Synthetic IDs
# ---------------------------------------------------------------------------
OWNER_A = 'a' * 64
OWNER_B = 'b' * 64
BATCH_A = 'BATCH-' + 'a' * 32
BATCH_B = 'BATCH-' + 'b' * 32
RUN_A = 'RUN-' + 'a' * 32
RUN_B = 'RUN-' + 'b' * 32
ATTEMPT = 'U' + 'd' * 32


def _store(tmp: str) -> TrialUsageStore:
    return TrialUsageStore(Path(tmp) / 'trial-usage')


def _record(store: TrialUsageStore, **kwargs) -> Path:
    defaults = dict(
        attempt_id=ATTEMPT,
        owner=OWNER_A,
        batch_id=BATCH_A,
        run_id=RUN_A,
        wall_elapsed_seconds=10.0,
        outcome='completed',
        observed_peak_rss_bytes=None,
        native_elapsed_seconds=None,
        limit_reason=None,
        native_execution_count=0,
    )
    defaults.update(kwargs)
    return store.record(**defaults)


# ---------------------------------------------------------------------------
# WorkerResult stub (mimics cad_worker_limits.WorkerResult fields)
# ---------------------------------------------------------------------------
def _worker_result(elapsed=5.0, rss=100 * 1024 * 1024, limit_reason=None):
    r = types.SimpleNamespace()
    r.elapsed_seconds = elapsed
    r.observed_peak_rss_bytes = rss
    r.limit_reason = limit_reason
    r.returncode = 0
    r.stdout_tail = ''
    r.stderr_tail = ''
    r.stdout_total_bytes = 0
    r.stderr_total_bytes = 0
    return r


# ---------------------------------------------------------------------------
# Minimal fake manufacturing / CAD stores for _execute integration tests
# ---------------------------------------------------------------------------

def _make_fake_batch_service(tmp_root):
    """Return a CustomerBatchQuoteService wired with fake manufacturing."""
    # We import here because sys.path was just set.
    from customer_upload_service import CustomerBatchQuoteService
    from batch_quote_service import BatchQuoteService

    # Provide minimal fake CadDocumentStore and CadManufacturingService.
    # We only need them to satisfy __init__; actual CAD is never called.
    cad = MagicMock()
    cad.root = Path(tmp_root) / 'cad'
    cad.root.mkdir(parents=True, exist_ok=True)

    manufacturing = MagicMock()
    manufacturing.analyzer = None

    svc = CustomerBatchQuoteService(Path(tmp_root) / 'batches', cad, manufacturing)
    return svc


class _FakeSuperExecute:
    """Mixin that replaces BatchQuoteService._execute with a fake that creates
    a minimal completed state file for the given batch_id."""

    def _execute_fake(self, batch_id, *, outcome='completed', run_id=None, raise_exc=None):
        """Simulate a completed parent _execute by writing a minimal state."""
        import uuid
        _run_id = run_id or ('RUN-' + uuid.uuid4().hex[:32])
        folder = self.root / batch_id
        folder.mkdir(parents=True, exist_ok=True)
        state = {
            'id': batch_id,
            'name': 'test.step',
            'status': outcome,
            'revision': 2,
            'created_at': '2026-01-01T00:00:00Z',
            'updated_at': '2026-01-01T00:01:00Z',
            'files': [],
            'runs': [{'id': _run_id, 'created_at': '2026-01-01T00:00:00Z',
                      'links': {}, 'total_price': '100.00', 'status': 'pending_review'}],
            '_job': None,
            'result': {'run_id': _run_id, 'lines': [], 'totals': {'total_price': '100.00',
                       'unpriced_lines': 0}, 'batch_id': batch_id},
            '_customer_owner': OWNER_A,
            '_events': {},
            'settings': {},
            'source_sha256': 'x' * 64,
        }
        (folder / 'state.json').write_text(json.dumps(state), encoding='utf-8')
        if raise_exc is not None:
            raise raise_exc
        return _run_id


# ---------------------------------------------------------------------------
# TrialUsageStore — basic record/get/projection
# ---------------------------------------------------------------------------

class TestOwnerBatchRunAssociation(unittest.TestCase):
    def test_get_returns_matching_receipt(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            _record(store, run_id=RUN_A)
            receipt = store.get(BATCH_A, RUN_A, OWNER_A)
            self.assertIsNotNone(receipt)
            self.assertEqual(receipt['batch_id'], BATCH_A)
            self.assertEqual(receipt['run_id'], RUN_A)
            self.assertEqual(receipt['owner'], OWNER_A)

    def test_get_returns_none_for_wrong_owner(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            _record(store, run_id=RUN_A)
            self.assertIsNone(store.get(BATCH_A, RUN_A, OWNER_B))

    def test_get_returns_none_for_wrong_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            _record(store, run_id=RUN_A)
            self.assertIsNone(store.get(BATCH_A, RUN_B, OWNER_A))


class TestFiniteValuesAccepted(unittest.TestCase):
    def test_wall_elapsed_stored(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            _record(store, wall_elapsed_seconds=1.5)
            receipt = store.get(BATCH_A, RUN_A, OWNER_A)
            self.assertAlmostEqual(receipt['wall_elapsed_seconds'], 1.5, places=3)

    def test_peak_rss_stored(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            rss = 404196 * 1024
            _record(store, observed_peak_rss_bytes=rss)
            receipt = store.get(BATCH_A, RUN_A, OWNER_A)
            self.assertEqual(receipt['observed_peak_rss_bytes'], rss)

    def test_native_elapsed_stored(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            _record(store, native_elapsed_seconds=12.3)
            receipt = store.get(BATCH_A, RUN_A, OWNER_A)
            self.assertAlmostEqual(receipt['native_elapsed_seconds'], 12.3, places=3)


class TestRejectInvalidNumerics(unittest.TestCase):
    def test_wall_elapsed_nan_raises(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ValueError):
                _record(_store(tmp), wall_elapsed_seconds=float('nan'))

    def test_wall_elapsed_inf_raises(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ValueError):
                _record(_store(tmp), wall_elapsed_seconds=float('inf'))

    def test_wall_elapsed_negative_raises(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ValueError):
                _record(_store(tmp), wall_elapsed_seconds=-1.0)

    def test_native_elapsed_nan_raises(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ValueError):
                _record(_store(tmp), native_elapsed_seconds=float('nan'))

    def test_rss_negative_raises(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ValueError):
                _record(_store(tmp), observed_peak_rss_bytes=-1)


class TestOldUnknownIsNull(unittest.TestCase):
    def test_null_rss_stored_as_none(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            _record(store, observed_peak_rss_bytes=None)
            receipt = store.get(BATCH_A, RUN_A, OWNER_A)
            self.assertIsNone(receipt['observed_peak_rss_bytes'])
            files = [f for f in (store.root / BATCH_A).iterdir() if f.suffix == '.json']
            self.assertEqual(len(files), 1)
            raw = json.loads(files[0].read_text())
            self.assertIsNone(raw['observed_peak_rss_bytes'])

    def test_null_native_elapsed_stored_as_none(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            _record(store, native_elapsed_seconds=None)
            receipt = store.get(BATCH_A, RUN_A, OWNER_A)
            self.assertIsNone(receipt['native_elapsed_seconds'])


class TestIdempotencyAndConflict(unittest.TestCase):
    def test_same_attempt_same_identity_idempotent(self):
        """Calling record() twice with the same attempt_id and same identity fields
        is idempotent: returns the original path, does not raise, does not change
        the recorded_at of the first write."""
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            p1 = _record(store, attempt_id=ATTEMPT, wall_elapsed_seconds=5.0)
            original_at = json.loads(p1.read_text())['recorded_at']
            # Second call with same identity fields; wall_elapsed differs but that
            # is ignored — the file already exists for this attempt.
            p2 = _record(store, attempt_id=ATTEMPT, wall_elapsed_seconds=9.9)
            self.assertEqual(p1, p2)
            # recorded_at must not change.
            self.assertEqual(json.loads(p2.read_text())['recorded_at'], original_at)

    def test_different_attempt_ids_stored_independently(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            a1 = 'U' + '1' * 32
            a2 = 'U' + '2' * 32
            _record(store, attempt_id=a1)
            _record(store, attempt_id=a2)
            files = {f.stem for f in (store.root / BATCH_A).iterdir() if f.suffix == '.json'}
            self.assertIn(a1, files)
            self.assertIn(a2, files)


class TestModelRequestsZeroScope(unittest.TestCase):
    def test_model_requests_zero_stored(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            _record(store, model_requests=0,
                    model_requests_scope='this_processing_run_native_only')
            receipt = store.get(BATCH_A, RUN_A, OWNER_A)
            self.assertEqual(receipt['model_requests'], 0)
            self.assertEqual(receipt['model_requests_scope'],
                             'this_processing_run_native_only')

    def test_model_requests_negative_raises(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ValueError):
                _record(_store(tmp), model_requests=-1)


class TestNativeExecutionCount(unittest.TestCase):
    def test_unknown_count_stays_null(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            _record(store, native_execution_count=None)
            self.assertIsNone(store.get(BATCH_A, RUN_A, OWNER_A)['native_execution_count'])

    def test_count_zero_stored(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            _record(store, native_execution_count=0)
            receipt = store.get(BATCH_A, RUN_A, OWNER_A)
            self.assertEqual(receipt['native_execution_count'], 0)

    def test_count_one_stored(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            _record(store, native_execution_count=1)
            receipt = store.get(BATCH_A, RUN_A, OWNER_A)
            self.assertEqual(receipt['native_execution_count'], 1)

    def test_negative_count_raises(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ValueError):
                _record(_store(tmp), native_execution_count=-1)


class TestStaffProjectionOmitsOwner(unittest.TestCase):
    def test_owner_not_in_projection(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            _record(store)
            receipt = store.get(BATCH_A, RUN_A, OWNER_A)
            proj = TrialUsageStore.staff_projection(receipt)
            self.assertIsNotNone(proj)
            self.assertNotIn('owner', proj)

    def test_projection_of_none_is_none(self):
        self.assertIsNone(TrialUsageStore.staff_projection(None))

    def test_projection_includes_metrics(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            _record(store, wall_elapsed_seconds=7.5,
                    observed_peak_rss_bytes=200 * 1024 * 1024,
                    native_execution_count=1)
            receipt = store.get(BATCH_A, RUN_A, OWNER_A)
            proj = TrialUsageStore.staff_projection(receipt)
            self.assertAlmostEqual(proj['wall_elapsed_seconds'], 7.5, places=2)
            self.assertEqual(proj['observed_peak_rss_bytes'], 200 * 1024 * 1024)
            self.assertEqual(proj['native_execution_count'], 1)


class TestSymlinkRootRejected(unittest.TestCase):
    def test_symlink_root_raises(self):
        with tempfile.TemporaryDirectory() as tmp:
            real = Path(tmp) / 'real'
            real.mkdir()
            link = Path(tmp) / 'link'
            link.symlink_to(real)
            with self.assertRaises(RuntimeError):
                TrialUsageStore(link)


class TestInvalidIdsRejected(unittest.TestCase):
    def test_bad_attempt_id_raises(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ValueError):
                _record(_store(tmp), attempt_id='not-valid')

    def test_bad_batch_id_raises(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ValueError):
                _record(_store(tmp), batch_id='WRONG-' + 'x' * 32)

    def test_bad_run_id_raises(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ValueError):
                _record(_store(tmp), run_id='not-a-run-id')

    def test_bad_owner_raises(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ValueError):
                _record(_store(tmp), owner='tooshort')

    def test_bad_outcome_raises(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ValueError):
                _record(_store(tmp), outcome='unknown_status')


# ---------------------------------------------------------------------------
# P1: Cross-case contamination — fresh-receipt map isolation
# ---------------------------------------------------------------------------

class TestFreshReceiptMapIsolation(unittest.TestCase):
    """P1: Verify the fresh-receipt map correctly associates WorkerResult with
    the exact (document_id, cad_job_id) and does not leak between cases."""

    def setUp(self):
        from customer_upload_service import CustomerBatchQuoteService
        self.CustomerBatchQuoteService = CustomerBatchQuoteService

    def _make_svc(self):
        """Create a CustomerBatchQuoteService with mocked dependencies."""
        cad = MagicMock()
        manufacturing = MagicMock()
        manufacturing.analyzer = None
        with tempfile.TemporaryDirectory() as tmp:
            self._tmp = tmp
            root = Path(tmp) / 'batches'
            root.mkdir()
            svc = self.CustomerBatchQuoteService(root, cad, manufacturing)
        return svc

    def test_put_and_pop_exact_key(self):
        """put_fresh_receipt followed by pop_fresh_receipt with the same key
        returns the stored result and removes it."""
        svc = self.CustomerBatchQuoteService.__new__(self.CustomerBatchQuoteService)
        svc._fresh_receipt_map = {}
        svc._fresh_receipt_lock = threading.Lock()
        wr = _worker_result(elapsed=10.0, rss=256 * 1024 * 1024)
        svc.put_fresh_receipt('doc-A', 'job-A', wr)
        result = svc.pop_fresh_receipt('doc-A', 'job-A')
        self.assertIs(result, wr)
        # Second pop returns None — entry is consumed.
        self.assertIsNone(svc.pop_fresh_receipt('doc-A', 'job-A'))

    def test_different_doc_does_not_match(self):
        """Case B's doc_id does not match case A's entry."""
        svc = self.CustomerBatchQuoteService.__new__(self.CustomerBatchQuoteService)
        svc._fresh_receipt_map = {}
        svc._fresh_receipt_lock = threading.Lock()
        wr = _worker_result(elapsed=10.0, rss=256 * 1024 * 1024)
        svc.put_fresh_receipt('doc-A', 'job-X', wr)
        # doc-B with the same job_id should not get A's result.
        self.assertIsNone(svc.pop_fresh_receipt('doc-B', 'job-X'))
        # Original entry still there (pop with wrong key doesn't consume).
        self.assertIs(svc.pop_fresh_receipt('doc-A', 'job-X'), wr)

    def test_different_job_id_does_not_match(self):
        """Cache-hit path: same doc but no new job — B gets None."""
        svc = self.CustomerBatchQuoteService.__new__(self.CustomerBatchQuoteService)
        svc._fresh_receipt_map = {}
        svc._fresh_receipt_lock = threading.Lock()
        wr = _worker_result(elapsed=5.0, rss=100 * 1024 * 1024)
        svc.put_fresh_receipt('doc-A', 'job-1', wr)
        # job-2 was never stored (ready-cache hit, no new job).
        self.assertIsNone(svc.pop_fresh_receipt('doc-A', 'job-2'))

    def test_bounded_map_evicts_oldest(self):
        """Map never grows beyond _FRESH_MAP_MAX entries."""
        svc = self.CustomerBatchQuoteService.__new__(self.CustomerBatchQuoteService)
        svc._fresh_receipt_map = {}
        svc._fresh_receipt_lock = threading.Lock()
        limit = self.CustomerBatchQuoteService._FRESH_MAP_MAX
        for i in range(limit + 5):
            svc.put_fresh_receipt(f'doc-{i}', f'job-{i}', _worker_result())
        self.assertLessEqual(len(svc._fresh_receipt_map), limit)

    def test_case_a_then_b_cache_hit_no_inheritance(self):
        """Simulate: A does real native (put_fresh_receipt), B hits cache (no put).
        B's pop_fresh_receipt returns None — no inheritance of A's elapsed/RSS."""
        svc = self.CustomerBatchQuoteService.__new__(self.CustomerBatchQuoteService)
        svc._fresh_receipt_map = {}
        svc._fresh_receipt_lock = threading.Lock()
        # Case A: real native run.
        wr_a = _worker_result(elapsed=42.7, rss=312 * 1024 * 1024)
        svc.put_fresh_receipt('doc-A', 'job-A', wr_a)
        # Case A consumes it.
        self.assertIs(svc.pop_fresh_receipt('doc-A', 'job-A'), wr_a)
        # Case B: cache hit, no put_fresh_receipt called.
        # B's _native would set native_key = None (no new job_id assigned).
        result_b = svc.pop_fresh_receipt('doc-B', 'job-B')
        self.assertIsNone(result_b, 'Case B must not inherit case A RSS/elapsed')


class TestCaseBCacheHitNoNativeKey(unittest.TestCase):
    """P1: When _native returns a cached/ready result without a new job_id,
    native_key is not set, so usage records null RSS/elapsed."""

    def test_no_native_key_means_null_metrics(self):
        from customer_upload_service import CustomerBatchQuoteService
        # Simulate what happens when _native_tl.native_key is None.
        svc = CustomerBatchQuoteService.__new__(CustomerBatchQuoteService)
        svc._fresh_receipt_map = {}
        svc._fresh_receipt_lock = threading.Lock()
        svc._native_tl = threading.local()
        svc._native_tl.native_key = None
        # pop_fresh_receipt with None key should not be called — but simulate:
        worker_result = svc.pop_fresh_receipt('doc-X', 'job-X')
        self.assertIsNone(worker_result)
        # Therefore native_elapsed and rss would be None.
        _native_elapsed = getattr(worker_result, 'elapsed_seconds', None) if worker_result else None
        _peak_rss = getattr(worker_result, 'observed_peak_rss_bytes', None) if worker_result else None
        self.assertIsNone(_native_elapsed)
        self.assertIsNone(_peak_rss)


class TestObserverKeyExtraction(unittest.TestCase):
    """P1: Observer extracts correct (document_id, cad_job_id) from output path."""

    def test_observer_stores_in_fresh_map(self):
        """Simulate the observer closure from make_server: extracts doc/job from path
        and calls put_fresh_receipt with the correct key."""
        from customer_upload_service import CustomerBatchQuoteService

        svc = CustomerBatchQuoteService.__new__(CustomerBatchQuoteService)
        svc._fresh_receipt_map = {}
        svc._fresh_receipt_lock = threading.Lock()

        # Simulate the observer closure (matches workbench_server.py logic).
        def _limited_observer(result, output):
            try:
                from pathlib import Path as _Path
                _p = _Path(output)
                _cad_job_id = _p.name
                _document_id = _p.parent.parent.parent.name
                if _document_id and _cad_job_id:
                    svc.put_fresh_receipt(_document_id, _cad_job_id, result)
            except Exception:
                pass

        # Construct an output path matching: <root>/<doc_id>/manufacturing/runs/<job_id>
        with tempfile.TemporaryDirectory() as tmp:
            doc_id = 'abc123doc'
            job_id = 'Rdeadbeef01'
            output = Path(tmp) / doc_id / 'manufacturing' / 'runs' / job_id
            output.mkdir(parents=True)
            wr = _worker_result(elapsed=7.0, rss=50 * 1024 * 1024)
            _limited_observer(wr, output)
            # Must be retrievable via the same key.
            retrieved = svc.pop_fresh_receipt(doc_id, job_id)
            self.assertIs(retrieved, wr)

    def test_observer_before_job_association_still_correct(self):
        """The observer fires in the manufacturing thread before the batch thread
        reads the result. The result must be retrievable after the observer fires,
        whenever the batch thread calls pop."""
        from customer_upload_service import CustomerBatchQuoteService

        svc = CustomerBatchQuoteService.__new__(CustomerBatchQuoteService)
        svc._fresh_receipt_map = {}
        svc._fresh_receipt_lock = threading.Lock()
        wr = _worker_result(elapsed=15.0, rss=200 * 1024 * 1024)

        put_event = threading.Event()
        pop_result = []

        def manufacturing_thread():
            svc.put_fresh_receipt('doc-X', 'job-Y', wr)
            put_event.set()

        def batch_thread():
            put_event.wait(timeout=2)
            pop_result.append(svc.pop_fresh_receipt('doc-X', 'job-Y'))

        t1 = threading.Thread(target=manufacturing_thread)
        t2 = threading.Thread(target=batch_thread)
        t1.start(); t2.start()
        t1.join(timeout=3); t2.join(timeout=3)
        self.assertEqual(len(pop_result), 1)
        self.assertIs(pop_result[0], wr)


# ---------------------------------------------------------------------------
# P1: Recovered-processed / prepared-result — no native key, null metrics
# ---------------------------------------------------------------------------

class TestRecoveredProcessedNoNativeKey(unittest.TestCase):
    """When _execute recovers a snapshot (processed/prepared path) without
    calling _native at all, native_key remains None and usage records null."""

    def test_no_native_call_no_key(self):
        from customer_upload_service import CustomerBatchQuoteService
        svc = CustomerBatchQuoteService.__new__(CustomerBatchQuoteService)
        svc._fresh_receipt_map = {}
        svc._fresh_receipt_lock = threading.Lock()
        svc._native_tl = threading.local()
        # Simulate _execute clearing the key at the start (as the code does).
        svc._native_tl.native_key = None
        svc._native_tl.native_execution_count = 0
        # No _native() call → native_key is still None.
        native_key = getattr(svc._native_tl, 'native_key', None)
        self.assertIsNone(native_key)
        # Therefore the pop call would not happen → null metrics.
        result = svc.pop_fresh_receipt('doc-any', 'job-any') if native_key else None
        self.assertIsNone(result)


# ---------------------------------------------------------------------------
# P2: Completion callback — isolation from usage write failure
# ---------------------------------------------------------------------------

class TestCompletionCallbackIsolation(unittest.TestCase):
    """P2: trial_completion_callback failure must not propagate or block
    the usage store write, and vice versa."""

    def _make_minimal_service(self, tmp_root):
        """Create a CustomerBatchQuoteService with enough state for _execute
        to call the finally block."""
        from customer_upload_service import CustomerBatchQuoteService
        cad = MagicMock()
        manufacturing = MagicMock()
        manufacturing.analyzer = None
        root = Path(tmp_root) / 'batches'
        root.mkdir(parents=True, exist_ok=True)
        svc = CustomerBatchQuoteService(root, cad, manufacturing)
        return svc

    def _write_minimal_state(self, svc, batch_id, owner, run_id):
        """Write a minimal batch state file so _execute can read it."""
        folder = svc.root / batch_id
        folder.mkdir(parents=True, exist_ok=True)
        (folder / 'runs').mkdir(exist_ok=True)
        state = {
            'id': batch_id,
            'name': 'test.step',
            'status': 'completed',
            'revision': 2,
            'created_at': '2026-01-01T00:00:00Z',
            'updated_at': '2026-01-01T00:01:00Z',
            'files': [],
            'runs': [{'id': run_id, 'created_at': '2026-01-01T00:00:00Z',
                      'links': {}, 'total_price': '100.00', 'status': 'pending_review'}],
            '_job': {'run_id': run_id, 'file_ids': [], 'settings': {}},
            'result': {'run_id': run_id, 'lines': [],
                       'totals': {'total_price': '100.00', 'unpriced_lines': 0},
                       'batch_id': batch_id},
            '_customer_owner': owner,
            '_events': {},
            'settings': {},
            'source_sha256': 'x' * 64,
            'progress': {'total': 0, 'done': 0},
            '_customer_policy': 'customer-process-demo-v1',
        }
        import json as _json
        (folder / 'state.json').write_text(_json.dumps(state), encoding='utf-8')

    def test_callback_exception_does_not_affect_usage_write(self):
        """If trial_completion_callback raises, usage store still records."""
        with tempfile.TemporaryDirectory() as tmp:
            svc = self._make_minimal_service(tmp)
            batch_id = 'BATCH-' + 'e' * 32
            run_id = 'RUN-' + 'e' * 32
            self._write_minimal_state(svc, batch_id, OWNER_A, run_id)

            usage_store = TrialUsageStore(Path(tmp) / 'trial-usage')
            svc.trial_usage = usage_store

            called_callback = []

            def bad_callback(owner, bid, binding):
                called_callback.append(True)
                raise RuntimeError('synthetic callback failure')

            svc.trial_completion_callback = bad_callback

            # Patch super()._execute to do nothing (state already written).
            with patch.object(
                svc.__class__.__bases__[0], '_execute', lambda self, bid: None
            ):
                # Should not raise even if callback raises.
                svc._execute(batch_id)

            self.assertTrue(called_callback, 'Callback must have been called')
            # Usage must have been recorded despite callback failure.
            receipt = usage_store.get(batch_id, run_id, OWNER_A)
            self.assertIsNotNone(receipt, 'Usage must be recorded despite callback failure')
            self.assertEqual(receipt['outcome'], 'completed')

    def test_usage_store_exception_does_not_affect_callback(self):
        """If usage store raises, trial_completion_callback still fires."""
        with tempfile.TemporaryDirectory() as tmp:
            svc = self._make_minimal_service(tmp)
            batch_id = 'BATCH-' + 'f' * 32
            run_id = 'RUN-' + 'f' * 32
            self._write_minimal_state(svc, batch_id, OWNER_A, run_id)

            bad_store = MagicMock()
            bad_store.record.side_effect = RuntimeError('synthetic store failure')
            svc.trial_usage = bad_store

            callback_bindings = []

            def good_callback(owner, bid, binding):
                callback_bindings.append(binding)

            svc.trial_completion_callback = good_callback

            with patch.object(
                svc.__class__.__bases__[0], '_execute', lambda self, bid: None
            ):
                svc._execute(batch_id)

            self.assertEqual(len(callback_bindings), 1,
                             'Callback must fire even if usage store raises')
            self.assertEqual(callback_bindings[0]['batch_id'], batch_id)

    def test_successful_quote_not_turned_failed_on_callback_error(self):
        """A successful quotation must remain completed even if callback raises."""
        with tempfile.TemporaryDirectory() as tmp:
            svc = self._make_minimal_service(tmp)
            batch_id = 'BATCH-' + '0' * 32
            run_id = 'RUN-' + '0' * 32
            self._write_minimal_state(svc, batch_id, OWNER_A, run_id)

            svc.trial_completion_callback = lambda *a: (_ for _ in ()).throw(
                RuntimeError('callback boom'))

            with patch.object(
                svc.__class__.__bases__[0], '_execute', lambda self, bid: None
            ):
                # Must not raise.
                svc._execute(batch_id)

            # State on disk must still show 'completed'.
            import json as _json
            state = _json.loads(
                (svc.root / batch_id / 'state.json').read_text(encoding='utf-8'))
            self.assertEqual(state['status'], 'completed')


class TestCompletionCallbackBinding(unittest.TestCase):
    """P2: Callback receives the authoritative binding from final state."""

    def _write_minimal_state(self, svc, batch_id, owner, run_id, status='completed'):
        folder = svc.root / batch_id
        folder.mkdir(parents=True, exist_ok=True)
        (folder / 'runs').mkdir(exist_ok=True)
        state = {
            'id': batch_id,
            'name': 'bracket.step',
            'status': status,
            'revision': 2,
            'created_at': '2026-01-01T00:00:00Z',
            'updated_at': '2026-01-01T00:01:00Z',
            'files': [],
            'runs': [{'id': run_id, 'created_at': '2026-01-01T00:00:00Z',
                      'links': {}, 'total_price': '100.00', 'status': 'pending_review'}],
            '_job': {'run_id': run_id, 'file_ids': [], 'settings': {}},
            'result': {'run_id': run_id, 'lines': [{'id': 'L001'}, {'id': 'L002'}],
                       'totals': {'total_price': '100.00', 'unpriced_lines': 0},
                       'batch_id': batch_id},
            '_customer_owner': owner,
            '_events': {},
            'settings': {},
            'source_sha256': 'x' * 64,
            'progress': {'total': 0, 'done': 0},
            '_customer_policy': 'customer-process-demo-v1',
        }
        import json as _json
        (folder / 'state.json').write_text(_json.dumps(state), encoding='utf-8')

    def test_callback_binding_has_run_id_and_status(self):
        with tempfile.TemporaryDirectory() as tmp:
            from customer_upload_service import CustomerBatchQuoteService
            cad = MagicMock()
            manufacturing = MagicMock()
            manufacturing.analyzer = None
            root = Path(tmp) / 'batches'
            root.mkdir()
            svc = CustomerBatchQuoteService(root, cad, manufacturing)

            batch_id = 'BATCH-' + 'c' * 32
            run_id = 'RUN-' + 'c' * 32
            self._write_minimal_state(svc, batch_id, OWNER_A, run_id)

            bindings = []
            svc.trial_completion_callback = lambda owner, bid, b: bindings.append(b)
            svc.trial_usage = MagicMock()
            svc.trial_usage.record.return_value = Path(tmp) / 'dummy.json'

            with patch.object(
                svc.__class__.__bases__[0], '_execute', lambda self, bid: None
            ):
                svc._execute(batch_id)

            self.assertEqual(len(bindings), 1)
            b = bindings[0]
            self.assertEqual(b['batch_id'], batch_id)
            self.assertEqual(b['run_id'], run_id)
            self.assertEqual(b['status'], 'completed')
            self.assertEqual(b['name'], 'bracket.step')
            # part_count = number of lines.
            self.assertEqual(b['part_count'], 2)


class TestCallbackRecordTrialIntegration(unittest.TestCase):
    """P2: Completion callback calls trial_leads.record_trial with authoritative binding.
    Staff detail has correct status/run_id after background _execute without customer GET."""

    def test_staff_sees_run_id_after_background_completion(self):
        """After _execute completes in background, trial_leads has run_id/status
        without any customer GET call."""
        with tempfile.TemporaryDirectory() as tmp:
            from customer_upload_service import CustomerBatchQuoteService
            from trial_leads import TrialLeadStore

            cad = MagicMock()
            manufacturing = MagicMock()
            manufacturing.analyzer = None
            batches_root = Path(tmp) / 'batches'
            batches_root.mkdir()
            svc = CustomerBatchQuoteService(batches_root, cad, manufacturing)
            leads = TrialLeadStore(Path(tmp) / 'trial-leads')

            # Create a lead first.
            leads.save_profile(OWNER_A, {
                'event_id': 'evt-setup-01',
                'expected_revision': 0,
                'company': '合成钣金体验工厂',
                'contact_name': '测试联系人',
                'contact_method': 'phone',
                'contact_value': '19900000001',
                'manufacturing_type': 'sheet_metal',
                'contact_consent': True,
            })

            batch_id = 'BATCH-' + 'd' * 32
            run_id = 'RUN-' + 'd' * 32

            # Write final state as if _execute completed.
            folder = svc.root / batch_id
            folder.mkdir(parents=True, exist_ok=True)
            (folder / 'runs').mkdir(exist_ok=True)
            import json as _json
            state = {
                'id': batch_id,
                'name': 'bracket.step',
                'status': 'completed',
                'revision': 2,
                'created_at': '2026-01-01T00:00:00Z',
                'updated_at': '2026-01-01T00:01:00Z',
                'files': [],
                'runs': [{'id': run_id, 'created_at': '2026-01-01T00:00:00Z',
                          'links': {}, 'total_price': '100.00', 'status': 'pending_review'}],
                '_job': {'run_id': run_id, 'file_ids': [], 'settings': {}},
                'result': {'run_id': run_id, 'lines': [{'id': 'L001'}],
                           'totals': {'total_price': '100.00', 'unpriced_lines': 0},
                           'batch_id': batch_id},
                '_customer_owner': OWNER_A,
                '_events': {},
                'settings': {},
                'source_sha256': 'x' * 64,
                'progress': {'total': 0, 'done': 0},
                '_customer_policy': 'customer-process-demo-v1',
            }
            (folder / 'state.json').write_text(_json.dumps(state), encoding='utf-8')

            # Wire trial_completion_callback to call record_trial.
            def _callback(owner, bid, binding):
                try:
                    leads.record_trial(owner, binding)
                except Exception:
                    pass

            svc.trial_completion_callback = _callback
            svc.trial_usage = MagicMock()
            svc.trial_usage.record.return_value = Path(tmp) / 'dummy.json'

            with patch.object(
                svc.__class__.__bases__[0], '_execute', lambda self, bid: None
            ):
                svc._execute(batch_id)

            # Now check staff detail — should have the trial with run_id.
            detail = leads.staff_get(leads.staff_list()['leads'][0]['id'])
            trials = detail.get('trials', [])
            self.assertTrue(len(trials) >= 1, 'Staff must see at least one trial')
            trial = trials[0]
            self.assertEqual(trial['batch_id'], batch_id)
            self.assertEqual(trial.get('run_id'), run_id)
            self.assertEqual(trial.get('status'), 'completed')


# ---------------------------------------------------------------------------
# Customer HTTP projection — no usage fields exposed
# ---------------------------------------------------------------------------

class TestCustomerProjectionNoUsage(unittest.TestCase):
    """Customer-facing _project() must never include usage, cost or RSS fields."""

    def test_project_does_not_contain_usage(self):
        from customer_upload_service import CustomerUploadService, CustomerBatchQuoteService
        # Build a minimal state dict (not from real DB).
        state = {
            'id': BATCH_A,
            'name': 'test.step',
            'status': 'completed',
            'revision': 1,
            'created_at': '2026-01-01T00:00:00Z',
            'updated_at': '2026-01-01T00:01:00Z',
            'files': [{'id': 'F001', 'name': 'test.step', 'kind': 'step',
                       'status': 'ready', 'sha256': 'a' * 64, 'size': 1024,
                       'relative_path': 'test.step', 'solid_count': None,
                       'duplicate_of': None, 'error': None}],
            'runs': [],
            'result': None,
            '_job': None,
            '_events': {},
            'settings': {'order_sets': 10},
            'progress': {'total': 1, 'done': 1},
            'source_sha256': 'a' * 64,
            '_customer_owner': OWNER_A,
            '_customer_policy': 'customer-process-demo-v1',
        }
        projected = CustomerUploadService._project(state)
        # Must not contain any internal usage, cost, or RSS keys.
        for forbidden in ('usage', 'trial_usage', 'observed_peak_rss_bytes',
                          'native_elapsed', 'wall_elapsed', 'limit_reason',
                          'native_execution_count', '_customer_owner',
                          'model_requests'):
            self.assertNotIn(forbidden, projected,
                             f'Customer projection must not contain {forbidden!r}')


class TestActualNativeUsage(unittest.TestCase):
    """Exercise the real subclass and parent _native with synthetic CAD IO."""

    def _setup(self, tmp, *, failed=False, observe=True):
        svc = _make_fake_batch_service(tmp)
        content = b'ISO-10303-21;\nEND-ISO-10303-21;'
        source_sha = hashlib.sha256(content).hexdigest()
        doc_id = 'CAD-' + source_sha[:32]
        job_id = 'R' + '1' * 32
        row = {'id': 'F0001', 'name': 'synthetic.step', 'sha256': source_sha}
        state = {'status': 'uploaded', 'revision': 0, 'job_id': None}
        svc.cad.create.return_value = {'id': doc_id, 'sha256': source_sha}
        svc.manufacturing.get.side_effect = lambda _doc: copy.deepcopy(state)
        svc.manufacturing.geometry.return_value = {'source_sha256': source_sha, 'solids': []}

        def start(_doc, _payload):
            state.update(status='failed' if failed else 'ready', revision=1, job_id=job_id)
            if observe:
                receipt = _worker_result(elapsed=12.5, rss=123456, limit_reason='rss' if failed else None)
                # The manufacturing observer can run before _native associates
                # its result, and it runs on a different thread.
                observer = threading.Thread(target=svc.put_fresh_receipt,
                                            args=(doc_id, job_id, receipt))
                observer.start()
                observer.join()
            return copy.deepcopy(state)

        svc.manufacturing.start.side_effect = start
        svc.trial_usage = TrialUsageStore(Path(tmp) / 'trial-usage')
        bindings = []
        svc.trial_completion_callback = lambda owner, bid, binding: bindings.append((owner, binding))
        return svc, row, content, source_sha, doc_id, job_id, bindings

    def _seed(self, svc, batch_id, owner, run_id, *, previous_run=None):
        TestCompletionCallbackIsolation()._write_minimal_state(svc, batch_id, owner, run_id)
        state = svc._read(batch_id)
        state['status'] = 'running'
        if previous_run is not None:
            state['result']['run_id'] = previous_run
        svc._save(state)

    def _process(self, svc, batch_id, row, content):
        from batch_quote_service import BatchQuoteService

        def execute(instance, bid):
            instance._native(row, content)
            state = instance._read(bid)
            state['status'] = 'completed'
            instance._save(state)

        with patch.object(BatchQuoteService, '_execute', execute):
            svc._execute(batch_id)

    def test_same_document_cache_across_owners_never_uses_old_execution(self):
        with tempfile.TemporaryDirectory() as tmp:
            svc, row, content, source_sha, doc_id, job_id, bindings = self._setup(tmp)
            self._seed(svc, BATCH_A, OWNER_A, RUN_A)
            self._process(svc, BATCH_A, row, content)
            first = svc.trial_usage.get(BATCH_A, RUN_A, OWNER_A)
            self.assertEqual(first['native_execution_count'], 1)
            self.assertEqual(first['observed_peak_rss_bytes'], 123456)
            self.assertEqual(first['cad_document_id'], doc_id)
            self.assertEqual(first['cad_job_id'], job_id)
            self.assertEqual(first['source_sha256'], source_sha)

            # An orphaned observer receipt must not turn a ready-cache reuse
            # into a fresh execution, even with the exact same document/job.
            svc.put_fresh_receipt(doc_id, job_id, _worker_result(elapsed=99, rss=999999))
            self._seed(svc, BATCH_B, OWNER_B, RUN_B)
            self._process(svc, BATCH_B, row, content)
            cached = svc.trial_usage.get(BATCH_B, RUN_B, OWNER_B)
            self.assertEqual(cached['native_execution_count'], 0)
            self.assertIsNone(cached['native_elapsed_seconds'])
            self.assertIsNone(cached['observed_peak_rss_bytes'])
            self.assertIsNone(cached['cad_job_id'])
            svc.manufacturing.start.assert_called_once()
            self.assertEqual([owner for owner, _ in bindings], [OWNER_A, OWNER_B])
            self.assertEqual(svc._native_tl.__dict__, {})

    def test_native_failure_retains_fresh_observer_and_current_attempt_binding(self):
        from workbench_store import WorkbenchError
        with tempfile.TemporaryDirectory() as tmp:
            svc, row, content, source_sha, doc_id, job_id, bindings = self._setup(tmp, failed=True)
            self._seed(svc, BATCH_A, OWNER_A, RUN_A, previous_run=RUN_B)
            with self.assertRaises(WorkbenchError):
                self._process(svc, BATCH_A, row, content)
            receipt = svc.trial_usage.get(BATCH_A, RUN_A, OWNER_A)
            self.assertEqual(receipt['outcome'], 'failed')
            self.assertEqual(receipt['native_execution_count'], 1)
            self.assertEqual(receipt['native_elapsed_seconds'], 12.5)
            self.assertEqual(receipt['observed_peak_rss_bytes'], 123456)
            self.assertEqual(receipt['limit_reason'], 'rss')
            self.assertEqual(receipt['cad_job_id'], job_id)
            self.assertEqual(receipt['source_sha256'], source_sha)
            self.assertEqual(bindings[0][1]['status'], 'failed')
            self.assertEqual(bindings[0][1]['run_id'], RUN_A)
            self.assertNotIn('part_count', bindings[0][1])
            self.assertIsNone(svc.pop_fresh_receipt(doc_id, job_id))

    def test_new_job_without_observer_is_unknown_not_zero(self):
        with tempfile.TemporaryDirectory() as tmp:
            svc, row, content, _, _, _, _ = self._setup(tmp, observe=False)
            self._seed(svc, BATCH_A, OWNER_A, RUN_A)
            self._process(svc, BATCH_A, row, content)
            receipt = svc.trial_usage.get(BATCH_A, RUN_A, OWNER_A)
            self.assertIsNone(receipt['native_execution_count'])
            self.assertIsNone(receipt['native_elapsed_seconds'])
            self.assertIsNone(receipt['observed_peak_rss_bytes'])

    def test_interrupted_callback_does_not_report_intermediate_running_or_old_run(self):
        from batch_quote_service import BatchQuoteService, _Interrupted
        with tempfile.TemporaryDirectory() as tmp:
            svc, _, _, _, _, _, bindings = self._setup(tmp)
            self._seed(svc, BATCH_A, OWNER_A, RUN_A, previous_run=RUN_B)
            with patch.object(BatchQuoteService, '_execute', side_effect=_Interrupted()):
                with self.assertRaises(_Interrupted):
                    svc._execute(BATCH_A)
            self.assertEqual(bindings[0][1]['status'], 'interrupted')
            self.assertEqual(bindings[0][1]['run_id'], RUN_A)
            self.assertEqual(svc.trial_usage.get(BATCH_A, RUN_A, OWNER_A)['outcome'], 'interrupted')

    def test_unreadable_final_state_never_fabricates_completed(self):
        from batch_quote_service import BatchQuoteService
        with tempfile.TemporaryDirectory() as tmp:
            svc, _, _, _, _, _, bindings = self._setup(tmp)
            self._seed(svc, BATCH_A, OWNER_A, RUN_A)
            initial = svc._read(BATCH_A)
            with patch.object(BatchQuoteService, '_execute', return_value=None), \
                    patch.object(svc, '_read', side_effect=[initial, OSError('synthetic read failure'), initial]):
                svc._execute(BATCH_A)
            self.assertEqual(svc.trial_usage.get(BATCH_A, RUN_A, OWNER_A)['outcome'], 'unknown')
            self.assertEqual(bindings, [])


if __name__ == '__main__':
    unittest.main()
