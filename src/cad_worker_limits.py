"""Resource-limited subprocess runner for customer native CAD jobs (Linux only).

This module runs the CAD geometry script in a child process group so that the
entire group (parent + any grandchildren spawned by the CAD engine) can be
cleanly terminated on timeout, RSS excess, or log overflow.

Design constraints
------------------
- NO preexec_fn / os.setpgrp on the parent side of a multi-threaded server.
  ``start_new_session=True`` is passed to Popen instead; it calls setsid() in
  the child after fork, which is safe in a fork-exec sequence.
- PGID is set to proc.pid directly after start_new_session=True (the child
  becomes the session and process-group leader), avoiding a getpgid race.
- NO RLIMIT_AS.  Virtual address space != RSS (libraries map large VA windows).
  RSS is polled from /proc/<pid>/status (Linux only).
- OOM is not inferred from SIGKILL alone.  limit_reason is 'rss' only when the
  monitor explicitly exceeded the threshold and sent the signal.  Signal exit
  without a monitor decision is reported as returncode only.
- Observed peak RSS is a sampled maximum, not a kernel-measured watermark.
  The diagnostic explicitly labels it as an observation.  0 is a valid observed
  value and is never replaced with a fabricated value.
- stdout/stderr are captured to private temp files outside the CAD output
  directory (the geometry engine requires the output directory to be empty).
  The temp files remain open until after tail reading; TemporaryDirectory
  cleanup happens last, after all reads are done.
- At most 8 KiB of tail is returned per stream.  The diagnostic records actual
  total byte counts (from file size) for the truncated flags, not tail lengths.
- Log-byte monitoring counts actual bytes written, checked both during the run
  and once more after exit (fast-exit bypass guard).
- On any limit/error the monitor terminates the whole process group:
  SIGTERM → check if still alive → SIGKILL only if needed.  The 3-second grace
  period is not applied when the process is already gone.
- The main child is always waited/reaped before returning.  A failed wait is
  propagated, not swallowed, so the caller is never given a false success.
- Post-exit RSS reads are skipped (the PID may be reused after reaping).
- RSS reader returning None is treated as proc_unavailable ONLY if the process
  is still alive at the time.  If it has already exited, the None is ignored
  and normal exit processing applies.
- Limits and the RSS-reader function are injectable for testing (small values,
  synthetic /proc readers).  NaN / non-finite / non-positive values are
  rejected at construction time.  _rss_reader=None is not permitted.
"""
from __future__ import annotations

import math
import os
import signal
import subprocess
import tempfile
import time
from typing import Callable, Optional

# ---------------------------------------------------------------------------
# Public defaults
# ---------------------------------------------------------------------------
DEFAULT_RSS_LIMIT_BYTES: int = 448 * 1024 * 1024   # 448 MiB
DEFAULT_TIMEOUT_SECONDS: float = 180.0
DEFAULT_LOG_LIMIT_BYTES: int = 1 * 1024 * 1024     # 1 MiB cumulative stdout+stderr
_TAIL_BYTES: int = 8 * 1024                         # max tail returned per stream
_POLL_INTERVAL: float = 0.5                         # RSS poll cadence (seconds)
_SIGTERM_GRACE: float = 3.0                         # max wait after SIGTERM before SIGKILL


# ---------------------------------------------------------------------------
# /proc RSS reader (Linux)
# ---------------------------------------------------------------------------

def _read_proc_rss_bytes(pid: int) -> Optional[int]:
    """Return VmRSS in bytes from /proc/<pid>/status, or None if unavailable."""
    try:
        path = f'/proc/{pid}/status'
        with open(path, 'r', encoding='ascii', errors='replace') as fh:
            for line in fh:
                if line.startswith('VmRSS:'):
                    # Format: "VmRSS:   404196 kB"
                    parts = line.split()
                    if len(parts) >= 2:
                        return int(parts[1]) * 1024
    except (OSError, ValueError):
        pass
    return None


# ---------------------------------------------------------------------------
# Process-group termination
# ---------------------------------------------------------------------------

def _kill_group_if_alive(pgid: int, *, grace: float = _SIGTERM_GRACE) -> None:
    """Terminate a process group: SIGTERM, wait up to *grace* seconds, then SIGKILL.

    The grace sleep is skipped if the group is already gone after SIGTERM,
    so healthy/fast tasks are not penalised with an unconditional 3-second wait.
    """
    # SIGTERM first.
    try:
        os.killpg(pgid, signal.SIGTERM)
    except OSError:
        # Group already gone.
        return

    # Wait up to grace seconds for the group to disappear.
    deadline = time.monotonic() + grace
    while time.monotonic() < deadline:
        try:
            # killpg(pgid, 0) tests existence without sending a signal.
            os.killpg(pgid, 0)
        except OSError:
            # Group is gone; no need for SIGKILL.
            return
        time.sleep(0.1)

    # Group still alive: escalate.
    try:
        os.killpg(pgid, signal.SIGKILL)
    except OSError:
        pass


# ---------------------------------------------------------------------------
# Result container
# ---------------------------------------------------------------------------

class WorkerResult:
    """Outcome of a limited subprocess run.

    All fields that could not be observed are None, never 0 or fabricated.
    0 is a valid observed value for returncode and observed_peak_rss_bytes.
    """
    __slots__ = (
        'returncode',
        'stdout_tail',
        'stderr_tail',
        'stdout_total_bytes',
        'stderr_total_bytes',
        'elapsed_seconds',
        'observed_peak_rss_bytes',
        'limit_reason',
    )

    def __init__(
        self,
        *,
        returncode: Optional[int],
        stdout_tail: str,
        stderr_tail: str,
        stdout_total_bytes: Optional[int],
        stderr_total_bytes: Optional[int],
        elapsed_seconds: float,
        observed_peak_rss_bytes: Optional[int],
        limit_reason: Optional[str],
    ) -> None:
        self.returncode = returncode
        self.stdout_tail = stdout_tail
        self.stderr_tail = stderr_tail
        # Actual byte counts for truncation detection; None if unreadable.
        self.stdout_total_bytes = stdout_total_bytes
        self.stderr_total_bytes = stderr_total_bytes
        self.elapsed_seconds = elapsed_seconds
        # Sampling note stored in diagnostic, not here — callers read the field name.
        self.observed_peak_rss_bytes = observed_peak_rss_bytes
        # One of: 'timeout', 'rss', 'log', 'proc_unavailable', 'launch_failed', or None.
        self.limit_reason = limit_reason


# ---------------------------------------------------------------------------
# Configuration validator
# ---------------------------------------------------------------------------

def _check_positive_finite(value: float, name: str) -> float:
    if not (math.isfinite(value) and value > 0):
        raise ValueError(
            f'cad_worker_limits: {name} must be finite and positive, got {value!r}'
        )
    return value


# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------

def run_limited(
    command: list,
    *,
    env: Optional[dict] = None,
    rss_limit_bytes: int = DEFAULT_RSS_LIMIT_BYTES,
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    log_limit_bytes: int = DEFAULT_LOG_LIMIT_BYTES,
    # Injected for testing: replace the /proc reader or poll interval.
    # _rss_reader must not be None; use a no-op that always returns a value
    # if you need to disable RSS-based limits in a test.
    _rss_reader: Callable[[int], Optional[int]] = _read_proc_rss_bytes,
    _poll_interval: float = _POLL_INTERVAL,
) -> WorkerResult:
    """Run *command* in a new session/process-group with resource limits.

    Parameters
    ----------
    command:
        Argument list passed to Popen.  Never echoed in exceptions or logs.
    env:
        Full environment for the child (defaults to current process env with
        OMP_NUM_THREADS and OPENBLAS_NUM_THREADS forced to '1').
    rss_limit_bytes:
        Maximum observed RSS before the process group is terminated.
    timeout_seconds:
        Wall-clock deadline for the entire run.
    log_limit_bytes:
        Combined stdout+stderr byte limit.  Exceeding it terminates the group.
    _rss_reader:
        Callable(pid) -> Optional[int].  Must not be None.
    _poll_interval:
        Seconds between monitor polls.

    Returns
    -------
    WorkerResult with true observed values; nothing is fabricated.

    Raises
    ------
    ValueError
        If any limit is non-finite, non-positive, or _rss_reader is None.
    RuntimeError
        If the main child process cannot be reaped (indicates a system-level
        problem; the caller should not treat the run as successful).
    """
    _check_positive_finite(float(rss_limit_bytes), 'rss_limit_bytes')
    _check_positive_finite(float(timeout_seconds), 'timeout_seconds')
    _check_positive_finite(float(log_limit_bytes), 'log_limit_bytes')
    if _rss_reader is None:
        raise ValueError('cad_worker_limits: _rss_reader must not be None')
    if not (math.isfinite(float(_poll_interval)) and float(_poll_interval) > 0):
        raise ValueError(
            f'cad_worker_limits: _poll_interval must be finite and positive, '
            f'got {_poll_interval!r}'
        )

    if env is None:
        env = {**os.environ, 'OMP_NUM_THREADS': '1', 'OPENBLAS_NUM_THREADS': '1'}

    # Use a private temp dir for log files so the CAD output dir stays empty.
    # We do NOT use 'with' here — we need the directory to outlive the try/finally
    # block so we can read tails after the process is reaped and files are closed.
    tmpdir_obj = tempfile.TemporaryDirectory(prefix='cad_worker_')
    tmpdir = tmpdir_obj.name
    stdout_path = os.path.join(tmpdir, 'stdout.bin')
    stderr_path = os.path.join(tmpdir, 'stderr.bin')

    started = time.monotonic()
    limit_reason: Optional[str] = None
    observed_peak_rss: Optional[int] = None
    proc: Optional[subprocess.Popen] = None
    # pgid = proc.pid because start_new_session=True makes the child the
    # process-group and session leader.  No getpgid() race needed.
    pgid: Optional[int] = None

    try:
        fout = open(stdout_path, 'wb')
        ferr = open(stderr_path, 'wb')
        try:
            try:
                proc = subprocess.Popen(
                    command,
                    stdout=fout,
                    stderr=ferr,
                    env=env,
                    start_new_session=True,
                )
            except OSError:
                elapsed = time.monotonic() - started
                return WorkerResult(
                    returncode=None,
                    stdout_tail='',
                    stderr_tail='',
                    stdout_total_bytes=None,
                    stderr_total_bytes=None,
                    elapsed_seconds=round(elapsed, 3),
                    observed_peak_rss_bytes=None,
                    limit_reason='launch_failed',
                )

            # With start_new_session=True the child is the process-group leader.
            pgid = proc.pid

            # ----------------------------------------------------------------
            # Monitor loop
            # ----------------------------------------------------------------
            while True:
                # --- check exit ---
                rc = proc.poll()
                if rc is not None:
                    break

                elapsed = time.monotonic() - started

                # --- timeout ---
                if elapsed >= timeout_seconds:
                    limit_reason = 'timeout'
                    break

                # --- RSS ---
                try:
                    rss = _rss_reader(proc.pid)
                except Exception:
                    rss = None
                    # Reader threw: check whether child is still alive.
                    if proc.poll() is not None:
                        # Child just exited; treat as normal exit, break loop.
                        break
                    # Still alive but reader broken: fail-closed.
                    limit_reason = 'proc_unavailable'
                    break

                if rss is None:
                    # Reader returned None: re-check if child is still alive.
                    if proc.poll() is not None:
                        # Child exited between our poll() and the RSS read.
                        # Normal exit processing applies; break.
                        break
                    # Still alive and /proc unreadable: fail-closed.
                    limit_reason = 'proc_unavailable'
                    break

                # 0 is a valid RSS observation.
                if observed_peak_rss is None or rss > observed_peak_rss:
                    observed_peak_rss = rss
                if rss > rss_limit_bytes:
                    limit_reason = 'rss'
                    break

                # --- log size (live check via file positions) ---
                try:
                    log_total = fout.seek(0, 2) + ferr.seek(0, 2)
                except OSError:
                    log_total = 0
                if log_total > log_limit_bytes:
                    limit_reason = 'log'
                    break

                time.sleep(_poll_interval)

        finally:
            # Close the write-side file handles so the temp files can be read.
            # Must happen before tail reading and before TemporaryDirectory cleanup.
            try:
                fout.close()
            except Exception:
                pass
            try:
                ferr.close()
            except Exception:
                pass

            # Terminate the process group for all limit reasons AND for any
            # unexpected monitor exit (e.g. an unhandled exception above).
            # Also covers normal-exit of the leader with lingering group members.
            if pgid is not None:
                _kill_group_if_alive(pgid)

            # Reap the main child.  A failure here is not silently swallowed.
            if proc is not None:
                try:
                    proc.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    # Last-ditch SIGKILL and final wait.
                    try:
                        os.killpg(pgid, signal.SIGKILL)
                    except OSError:
                        pass
                    try:
                        proc.wait(timeout=5)
                    except subprocess.TimeoutExpired as exc:
                        raise RuntimeError(
                            'cad_worker_limits: could not reap child process'
                        ) from exc

    except RuntimeError:
        raise
    except Exception:
        # An unexpected exception during setup or monitoring: clean up what we
        # can, then re-raise so the caller is not given a false success.
        if pgid is not None:
            try:
                _kill_group_if_alive(pgid)
            except Exception:
                pass
        if proc is not None:
            try:
                proc.wait(timeout=5)
            except Exception:
                pass
        raise

    # -------------------------------------------------------------------------
    # Post-exit: all file handles are closed; child is reaped.
    # -------------------------------------------------------------------------

    # Record actual byte counts from file sizes (before reading tails) so that
    # the diagnostic can compute accurate truncated flags.
    try:
        stdout_total = os.path.getsize(stdout_path)
    except OSError:
        stdout_total = None
    try:
        stderr_total = os.path.getsize(stderr_path)
    except OSError:
        stderr_total = None

    # --- post-exit log-size guard (fast-exit bypass) ---
    # Only update limit_reason if no limit was already set.
    if limit_reason is None:
        post_log = (stdout_total or 0) + (stderr_total or 0)
        if post_log > log_limit_bytes:
            limit_reason = 'log'

    # Post-exit RSS reads are intentionally skipped: the PID may be reused
    # after reaping and would give a meaningless or wrong value.

    elapsed = time.monotonic() - started
    returncode = proc.returncode if proc is not None else None

    # --- read tails ---
    def _tail(path: str) -> str:
        try:
            size = os.path.getsize(path)
            with open(path, 'rb') as fh:
                if size > _TAIL_BYTES:
                    fh.seek(size - _TAIL_BYTES)
                raw = fh.read(_TAIL_BYTES)
            return raw.decode('utf-8', errors='replace')
        except OSError:
            return ''

    stdout_tail = _tail(stdout_path)
    stderr_tail = _tail(stderr_path)

    # Clean up temp directory now that all reads are done.
    try:
        tmpdir_obj.cleanup()
    except Exception:
        pass

    return WorkerResult(
        returncode=returncode,
        stdout_tail=stdout_tail,
        stderr_tail=stderr_tail,
        stdout_total_bytes=stdout_total,
        stderr_total_bytes=stderr_total,
        elapsed_seconds=round(elapsed, 3),
        observed_peak_rss_bytes=observed_peak_rss,
        limit_reason=limit_reason,
    )
