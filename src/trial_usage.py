"""Private per-run usage receipts for customer native CAD processing.

Stores one JSON file per processing attempt under a private subdirectory of the
existing metadata tree.  Completely independent of the immutable quotation
snapshot.

Design rules
------------
- Records true monotonic wall-clock elapsed time (not CPU billing).
- model_requests=0 is scoped explicitly to *this processing run only* (native-
  only CustomerBatchQuoteService suppresses all AI enqueue).  It does not make
  any claim about the broader system or historical runs.
- Costs, tokens in CNY, or any fabricated monetary figure are never stored.
- Unobservable metrics (peak RSS when observer was absent, pre-existing runs
  without instrumentation) are stored as null, never as 0 or a fabricated value.
- Each attempt has a unique attempt_id; re-enqueued retries generate a new id.
- Usage records are staff-only; they never appear in customer projections.
- Callback failure must be isolated: a failed write must not change the status
  of an already-completed quotation run.
"""
from __future__ import annotations

import json
import math
import os
import re
import time
from pathlib import Path
from typing import Optional

from prep_record import atomic_write, stamp

USAGE_VERSION = 1
ATTEMPT_ID = re.compile(r'U[0-9a-f]{32}\Z')
BATCH_ID = re.compile(r'BATCH-[a-f0-9]{32}\Z')
RUN_ID = re.compile(r'RUN-[a-f0-9]{32}\Z')
OWNER_ID = re.compile(r'[0-9a-f]{64}\Z')
CAD_DOCUMENT_ID = re.compile(r'CAD-[0-9a-f]{32}\Z')
CAD_JOB_ID = re.compile(r'R[0-9a-f]{32}\Z')

# Maximum size for a single usage file.
MAX_USAGE_FILE_BYTES = 32 * 1024


def _finite_positive_or_none(value, name: str) -> Optional[float]:
    """Return value if it is a finite positive number, else raise ValueError."""
    if value is None:
        return None
    if not (type(value) in {int, float} and math.isfinite(float(value)) and float(value) >= 0):
        raise ValueError(f'trial_usage: {name} must be finite and non-negative, got {value!r}')
    return float(value)


class TrialUsageStore:
    """Write and read per-attempt native processing receipts.

    Directory layout (under app.meta / 'trial-usage'):
        <batch_id>/<attempt_id>.json

    Each receipt is written atomically and never mutated after creation.
    """

    def __init__(self, root: Path) -> None:
        self.root = Path(root)
        if self.root.is_symlink():
            raise RuntimeError('trial_usage: storage root must not be a symlink')
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)

    # ------------------------------------------------------------------
    # Write
    # ------------------------------------------------------------------

    def record(
        self,
        *,
        attempt_id: str,
        owner: str,
        batch_id: str,
        run_id: str,
        wall_elapsed_seconds: float,
        outcome: str,
        # Native CAD metrics — null when observer was not present.
        observed_peak_rss_bytes: Optional[int],
        native_elapsed_seconds: Optional[float],
        limit_reason: Optional[str],
        # Scope clarification (never fabricated monetary values).
        model_requests: int = 0,
        model_requests_scope: str = 'this_processing_run_native_only',
        # Auditable native execution count for this batch run.
        native_execution_count: Optional[int] = 0,
        cad_document_id: Optional[str] = None,
        cad_job_id: Optional[str] = None,
        source_sha256: Optional[str] = None,
    ) -> Path:
        """Write an immutable usage receipt and return its path.

        Idempotency: if a file for attempt_id already exists and contains the
        same recorded_at (i.e. the identical write), it is returned as-is.
        If the file exists with *different* content (conflict), raises
        RuntimeError rather than silently overwriting immutable data.

        Parameters
        ----------
        attempt_id:
            Unique id for this processing attempt (U + 32 hex chars).
        owner:
            64-hex-char customer session owner hash.
        batch_id:
            BATCH-... order identifier.
        run_id:
            RUN-... quotation run identifier.
        wall_elapsed_seconds:
            True monotonic wall time for the whole processing attempt.
        outcome:
            A terminal attempt status, or 'unknown' if final state was unreadable.
        observed_peak_rss_bytes:
            Sampled peak RSS from the limited runner, or None if unavailable.
        native_elapsed_seconds:
            Elapsed time reported by the limited runner, or None if unavailable.
        limit_reason:
            Termination reason from cad_worker_limits, or None.
        model_requests:
            Number of AI/model API calls in this run.  For native-only customer
            processing this is always 0.  Scoped to this run only.
        model_requests_scope:
            Human-readable scope label; never claims system-wide zero.
        native_execution_count:
            Number of observed fresh native executions in this attempt.  0
            means no new execution; None means attribution was unobservable.
        cad_document_id, cad_job_id, source_sha256:
            Optional source-bound identifiers.  A job key is present only for
            a new native job, never for a reused ready/active result.

        Raises
        ------
        ValueError
            If any numeric field is NaN/infinite/negative, or IDs are invalid.
        RuntimeError
            If the storage root is a symlink, or if attempt_id already exists
            with conflicting content.
        """
        # Validate IDs.
        if not (isinstance(attempt_id, str) and ATTEMPT_ID.fullmatch(attempt_id)):
            raise ValueError(f'trial_usage: invalid attempt_id {attempt_id!r}')
        if not (isinstance(owner, str) and OWNER_ID.fullmatch(owner)):
            raise ValueError('trial_usage: invalid owner')
        if not (isinstance(batch_id, str) and BATCH_ID.fullmatch(batch_id)):
            raise ValueError(f'trial_usage: invalid batch_id {batch_id!r}')
        if not (isinstance(run_id, str) and RUN_ID.fullmatch(run_id)):
            raise ValueError(f'trial_usage: invalid run_id {run_id!r}')
        if not (isinstance(outcome, str) and outcome in
                {'completed', 'completed_with_issues', 'failed', 'interrupted', 'unknown'}):
            raise ValueError(f'trial_usage: invalid outcome {outcome!r}')
        if type(model_requests) is not int or model_requests < 0:
            raise ValueError('trial_usage: model_requests must be a non-negative int')
        if (native_execution_count is not None
                and (type(native_execution_count) is not int or native_execution_count < 0)):
            raise ValueError('trial_usage: native_execution_count must be a non-negative int or None')
        for value, pattern, name in (
            (cad_document_id, CAD_DOCUMENT_ID, 'cad_document_id'),
            (cad_job_id, CAD_JOB_ID, 'cad_job_id'),
            (source_sha256, OWNER_ID, 'source_sha256'),
        ):
            if value is not None and not (isinstance(value, str) and pattern.fullmatch(value)):
                raise ValueError('trial_usage: invalid ' + name)

        wall_elapsed_seconds = _finite_positive_or_none(wall_elapsed_seconds, 'wall_elapsed_seconds')
        if wall_elapsed_seconds is None:
            raise ValueError('trial_usage: wall_elapsed_seconds is required')
        native_elapsed_seconds = _finite_positive_or_none(native_elapsed_seconds, 'native_elapsed_seconds')
        if observed_peak_rss_bytes is not None:
            if not (type(observed_peak_rss_bytes) is int and observed_peak_rss_bytes >= 0):
                raise ValueError('trial_usage: observed_peak_rss_bytes must be a non-negative int or None')

        batch_dir = self.root / batch_id
        if batch_dir.is_symlink():
            raise RuntimeError('trial_usage: batch directory must not be a symlink')
        batch_dir.mkdir(mode=0o700, exist_ok=True)

        receipt = {
            'version': USAGE_VERSION,
            'attempt_id': attempt_id,
            'owner': owner,
            'batch_id': batch_id,
            'run_id': run_id,
            'recorded_at': stamp(),
            'wall_elapsed_seconds': round(wall_elapsed_seconds, 3),
            'outcome': outcome,
            # Native CAD resource metrics.
            'native_elapsed_seconds': (
                round(native_elapsed_seconds, 3) if native_elapsed_seconds is not None else None
            ),
            'observed_peak_rss_bytes': observed_peak_rss_bytes,
            'rss_note': (
                'Sampled poll maximum; not a kernel-measured high-water mark.'
                if observed_peak_rss_bytes is not None else None
            ),
            'limit_reason': limit_reason,
            # Model usage — scoped to this run only; no fabricated monetary values.
            'model_requests': model_requests,
            'model_requests_scope': model_requests_scope,
            # Auditable native execution count.
            'native_execution_count': native_execution_count,
            'cad_document_id': cad_document_id,
            'cad_job_id': cad_job_id,
            'source_sha256': source_sha256,
        }

        path = batch_dir / (attempt_id + '.json')

        # Idempotency guard: if the file already exists, check for conflict.
        if path.exists() and not path.is_symlink():
            try:
                existing_size = path.stat().st_size
                if existing_size <= MAX_USAGE_FILE_BYTES:
                    existing = json.loads(path.read_text(encoding='utf-8'))
                    # Same attempt_id with same identity fields → idempotent return.
                    if (isinstance(existing, dict)
                            and existing.get('attempt_id') == attempt_id
                            and existing.get('owner') == owner
                            and existing.get('batch_id') == batch_id
                            and existing.get('run_id') == run_id):
                        return path
            except (OSError, json.JSONDecodeError, ValueError):
                pass
            # File exists but identity doesn't match → conflict; refuse to overwrite.
            raise RuntimeError(
                f'trial_usage: attempt_id {attempt_id!r} already exists with conflicting content'
            )

        atomic_write(
            path,
            json.dumps(receipt, ensure_ascii=False, allow_nan=False, indent=2) + '\n',
        )
        return path

    # ------------------------------------------------------------------
    # Read (staff-only)
    # ------------------------------------------------------------------

    def get(self, batch_id: str, run_id: str, owner: str) -> Optional[dict]:
        """Return the most recent usage receipt for (batch_id, run_id, owner).

        Returns None if no matching receipt exists.  Verifies owner to prevent
        cross-customer leakage.  Never raises on missing/corrupt files.
        """
        if not (isinstance(batch_id, str) and BATCH_ID.fullmatch(batch_id)):
            return None
        if not (isinstance(run_id, str) and RUN_ID.fullmatch(run_id)):
            return None
        if not (isinstance(owner, str) and OWNER_ID.fullmatch(owner)):
            return None

        batch_dir = self.root / batch_id
        if batch_dir.is_symlink() or not batch_dir.is_dir():
            return None

        candidates = []
        try:
            for entry in batch_dir.iterdir():
                if not ATTEMPT_ID.fullmatch(entry.stem) or entry.suffix != '.json':
                    continue
                if entry.is_symlink() or not entry.is_file():
                    continue
                candidates.append(entry)
        except OSError:
            return None

        # Find the most recent receipt matching (batch_id, run_id, owner).
        best: Optional[dict] = None
        for path in candidates:
            try:
                if path.stat().st_size > MAX_USAGE_FILE_BYTES:
                    continue
                data = json.loads(path.read_text(encoding='utf-8'))
                if not isinstance(data, dict):
                    continue
                if data.get('batch_id') != batch_id:
                    continue
                if data.get('run_id') != run_id:
                    continue
                if data.get('owner') != owner:
                    continue
                if best is None or data.get('recorded_at', '') > best.get('recorded_at', ''):
                    best = data
            except (OSError, json.JSONDecodeError, ValueError):
                continue

        return best

    # ------------------------------------------------------------------
    # Staff projection (safe subset, no raw owner hash)
    # ------------------------------------------------------------------

    @staticmethod
    def staff_projection(receipt: Optional[dict]) -> Optional[dict]:
        """Return a safe staff-visible subset of a usage receipt.

        Omits the owner hash (internal identity).  Returns None if no receipt.
        """
        if receipt is None:
            return None
        return {
            'attempt_id': receipt.get('attempt_id'),
            'recorded_at': receipt.get('recorded_at'),
            'wall_elapsed_seconds': receipt.get('wall_elapsed_seconds'),
            'outcome': receipt.get('outcome'),
            'native_elapsed_seconds': receipt.get('native_elapsed_seconds'),
            'observed_peak_rss_bytes': receipt.get('observed_peak_rss_bytes'),
            'rss_note': receipt.get('rss_note'),
            'limit_reason': receipt.get('limit_reason'),
            'model_requests': receipt.get('model_requests'),
            'model_requests_scope': receipt.get('model_requests_scope'),
            'native_execution_count': receipt.get('native_execution_count'),
        }
