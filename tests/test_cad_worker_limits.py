"""Tests for src/cad_worker_limits.py.

All tests are explicitly Linux-only: they are skipped on platforms where
/proc is absent or the process-group model differs.

These tests are written here and run ONLY by Codex in ZeroClave.
Do NOT run them locally.  No network, no CAD, no browser.

Uses only stdlib: unittest, os, sys, signal, subprocess, textwrap, time,
unittest.mock.  No pytest dependency.
"""
from __future__ import annotations

import os
import signal
import subprocess
import sys
import textwrap
import time
import unittest
import unittest.mock

# Ensure src/ is on the path when running from the repo root.
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'src'))


def _is_linux() -> bool:
    return sys.platform == 'linux'


def _py_cmd(source: str) -> list:
    """Return a command that runs *source* with the current interpreter."""
    return [sys.executable, '-c', textwrap.dedent(source)]


def _pid_exists(pid: int) -> bool:
    """Return True if *pid* still exists (including zombies)."""
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _wait_pid_gone(pid: int, timeout: float = 5.0) -> bool:
    """Return True when *pid* disappears (zombie or fully gone) within timeout."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not _pid_exists(pid):
            return True
        # Also accept zombie state.
        try:
            stat = open(f'/proc/{pid}/status').read()
            if 'Z (zombie)' in stat or 'zombie' in stat.lower():
                return True
        except OSError:
            return True
        time.sleep(0.05)
    return False


@unittest.skipUnless(_is_linux(), 'cad_worker_limits requires Linux /proc and process groups')
class TestCadWorkerLimits(unittest.TestCase):

    def _import(self):
        """Import the module under test (lazy, so path insertion takes effect)."""
        import importlib
        import cad_worker_limits
        importlib.reload(cad_worker_limits)
        return cad_worker_limits

    def setUp(self):
        self.m = self._import()

    # -------------------------------------------------------------------------
    # 1. Normal successful run — zero returncode, no limit_reason
    # -------------------------------------------------------------------------

    def test_success_zero_returncode(self):
        result = self.m.run_limited(
            _py_cmd("import sys; sys.stdout.write('hello\\n'); sys.exit(0)"),
            timeout_seconds=10,
        )
        self.assertEqual(result.returncode, 0)
        self.assertIsNone(result.limit_reason)
        self.assertIn('hello', result.stdout_tail)
        self.assertGreaterEqual(result.elapsed_seconds, 0)
        if result.observed_peak_rss_bytes is not None:
            self.assertGreaterEqual(result.observed_peak_rss_bytes, 0)

    # -------------------------------------------------------------------------
    # 2. Non-zero exit — returncode propagated, no limit_reason
    # -------------------------------------------------------------------------

    def test_nonzero_returncode(self):
        result = self.m.run_limited(
            _py_cmd("import sys; sys.stderr.write('bad file\\n'); sys.exit(3)"),
            timeout_seconds=10,
        )
        self.assertEqual(result.returncode, 3)
        self.assertIsNone(result.limit_reason)
        self.assertIn('bad file', result.stderr_tail)

    # -------------------------------------------------------------------------
    # 3. Fast log overflow (stdout flood), no grandchild
    # -------------------------------------------------------------------------

    def test_log_limit_exceeded_simple(self):
        result = self.m.run_limited(
            _py_cmd("""
                import sys
                chunk = b'x' * 65536
                for _ in range(32):
                    sys.stdout.buffer.write(chunk)
                    sys.stdout.flush()
                sys.exit(0)
            """),
            log_limit_bytes=512 * 1024,
            timeout_seconds=20,
        )
        self.assertEqual(result.limit_reason, 'log')

    # -------------------------------------------------------------------------
    # 4. Log overflow WITH grandchild process — grandchild must be cleaned up
    # -------------------------------------------------------------------------

    def test_log_limit_with_grandchild_cleanup(self):
        """Log overflow while a grandchild is running; whole group must die."""
        # Build child_source separately so pid_file is expanded at Python level
        # before being passed as a string literal — no nested quote conflicts.
        import tempfile
        with tempfile.NamedTemporaryFile(suffix='.pid', delete=False) as pf:
            pid_file = pf.name

        # Grandchild: ignore SIGTERM, write PID, sleep.
        child_source = (
            'import os, signal, time;'
            ' signal.signal(signal.SIGTERM, signal.SIG_IGN);'
            ' open(' + repr(pid_file) + ', "w").write(str(os.getpid()));'
            ' time.sleep(60)'
        )

        # Leader: spawn grandchild, readiness handshake (wait for PID file),
        # then flood stdout so the log limit fires.
        leader_source = textwrap.dedent(f"""\
            import subprocess, sys, time
            child = subprocess.Popen([sys.executable, '-c', {child_source!r}])
            # Readiness handshake: wait up to 5 s for grandchild to write PID.
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                try:
                    data = open({pid_file!r}).read().strip()
                    if data:
                        int(data)
                        break
                except (OSError, ValueError):
                    pass
                time.sleep(0.05)
            else:
                sys.stderr.write('grandchild readiness timeout\\n')
                sys.exit(1)
            chunk = b'y' * 65536
            for _ in range(32):
                sys.stdout.buffer.write(chunk)
                sys.stdout.flush()
            sys.exit(0)
        """)

        grandchild_pid = None
        try:
            result = self.m.run_limited(
                _py_cmd(leader_source),
                log_limit_bytes=256 * 1024,
                timeout_seconds=20,
            )
            self.assertEqual(result.limit_reason, 'log')

            # PID file must exist and be parseable — mandatory assertion.
            with open(pid_file) as f:
                grandchild_pid = int(f.read().strip())
            gone = _wait_pid_gone(grandchild_pid, timeout=5.0)
            self.assertTrue(
                gone,
                f'Grandchild {grandchild_pid} still alive after log-limit cleanup',
            )
        finally:
            # Kill any surviving grandchild so a failed test leaves no residue.
            if grandchild_pid is not None:
                try:
                    os.kill(grandchild_pid, signal.SIGKILL)
                except OSError:
                    pass
            try:
                os.unlink(pid_file)
            except OSError:
                pass

    # -------------------------------------------------------------------------
    # 5. RSS injection: synthetic reader always returns above threshold
    # -------------------------------------------------------------------------

    def test_rss_limit_exceeded_via_injection(self):
        def _always_high(pid: int):
            return 500 * 1024 * 1024

        result = self.m.run_limited(
            _py_cmd("import time; time.sleep(30)"),
            rss_limit_bytes=1 * 1024 * 1024,
            timeout_seconds=20,
            _rss_reader=_always_high,
            _poll_interval=0.05,
        )
        self.assertEqual(result.limit_reason, 'rss')
        self.assertEqual(result.observed_peak_rss_bytes, 500 * 1024 * 1024)

    # -------------------------------------------------------------------------
    # 6. Timeout
    # -------------------------------------------------------------------------

    def test_timeout(self):
        result = self.m.run_limited(
            _py_cmd("import time; time.sleep(60)"),
            timeout_seconds=1.0,
            _poll_interval=0.1,
        )
        self.assertEqual(result.limit_reason, 'timeout')
        self.assertGreaterEqual(result.elapsed_seconds, 1.0)

    # -------------------------------------------------------------------------
    # 7. Launch failure (bad executable)
    # -------------------------------------------------------------------------

    def test_launch_failed(self):
        result = self.m.run_limited(
            ['/nonexistent_binary_cad_test_xyz'],
            timeout_seconds=10,
        )
        self.assertEqual(result.limit_reason, 'launch_failed')
        self.assertIsNone(result.returncode)

    # -------------------------------------------------------------------------
    # 8. /proc reader returns None for still-alive process → proc_unavailable
    # -------------------------------------------------------------------------

    def test_proc_unavailable_for_live_process(self):
        """Reader always returns None; child is alive → proc_unavailable."""
        def _no_proc(pid: int):
            return None

        result = self.m.run_limited(
            _py_cmd("import time; time.sleep(30)"),
            timeout_seconds=20,
            _rss_reader=_no_proc,
            _poll_interval=0.05,
        )
        self.assertEqual(result.limit_reason, 'proc_unavailable')

    # -------------------------------------------------------------------------
    # 9. RSS reader returns None AFTER child has already exited (race)
    #    Should NOT be treated as proc_unavailable — normal exit applies.
    # -------------------------------------------------------------------------

    def test_rss_none_after_child_already_exited(self):
        """Mock poll() to report exit at the same moment reader returns None."""
        # We use unittest.mock to control the interleaving.
        # Scenario: proc.poll() returns 0 on second call, reader returns None.
        # The monitor sees None from reader, re-checks poll() → child is gone.
        # Result must be normal exit (returncode=0, limit_reason=None).
        import importlib
        m = self.m

        result_holder = []

        def _run():
            # This reader returns None always.
            def _reader(pid):
                return None

            # We patch Popen so we control the proc object.
            real_popen = subprocess.Popen

            call_count = [0]

            class FakeProc:
                pid = 99999999  # fake PID, won't exist
                returncode = 0

                def poll(self_inner):
                    call_count[0] += 1
                    # First call: not done yet (triggers RSS read → None).
                    if call_count[0] <= 1:
                        return None
                    # Second call (after reader returns None): done.
                    return 0

                def wait(self_inner, timeout=None):
                    return 0

            with unittest.mock.patch('subprocess.Popen', return_value=FakeProc()):
                # Also patch _kill_group_if_alive to prevent killing fake PID.
                with unittest.mock.patch.object(m, '_kill_group_if_alive'):
                    try:
                        result = m.run_limited(
                            ['/bin/true'],
                            timeout_seconds=10,
                            _rss_reader=_reader,
                            _poll_interval=0.01,
                        )
                        result_holder.append(result)
                    except Exception as e:
                        result_holder.append(e)

        _run()
        self.assertEqual(len(result_holder), 1)
        result = result_holder[0]
        if isinstance(result, Exception):
            self.fail(f'Unexpected exception: {result}')
        # The race path: reader returned None but child had exited.
        # limit_reason must NOT be proc_unavailable.
        self.assertNotEqual(result.limit_reason, 'proc_unavailable')

    # -------------------------------------------------------------------------
    # 10. Reader raises exception for still-alive process → proc_unavailable
    # -------------------------------------------------------------------------

    def test_reader_exception_for_live_process(self):
        """Reader raises; process still alive → proc_unavailable, cleanup."""
        def _raises(pid: int):
            raise RuntimeError('simulated /proc read error')

        result = self.m.run_limited(
            _py_cmd("import time; time.sleep(30)"),
            timeout_seconds=20,
            _rss_reader=_raises,
            _poll_interval=0.05,
        )
        self.assertEqual(result.limit_reason, 'proc_unavailable')
        # Must have been cleaned up — no child should still be running.
        # (We can't easily get the PID here, but the fact that run_limited
        #  returned proves the wait/reap completed.)

    # -------------------------------------------------------------------------
    # 11. Fast exit bypass guard: post-exit log-size check
    # -------------------------------------------------------------------------

    def test_post_exit_log_size_guard(self):
        """Process exits before first poll; post-exit check must catch log overflow."""
        limit = 4096
        result = self.m.run_limited(
            _py_cmd(f"""
                import sys
                sys.stdout.buffer.write(b'Z' * {limit + 1})
                sys.stdout.flush()
                sys.exit(0)
            """),
            log_limit_bytes=limit,
            timeout_seconds=10,
            _poll_interval=5.0,  # large poll so in-loop check is unlikely to fire
        )
        self.assertEqual(result.limit_reason, 'log')

    # -------------------------------------------------------------------------
    # 12. SIGTERM-resistant process group: child ignores SIGTERM, must still die
    #     and leader must be fully reaped before run_limited returns.
    # -------------------------------------------------------------------------

    def test_sigterm_resistant_group_cleaned_up(self):
        """Group ignoring SIGTERM must be escalated to SIGKILL and reaped."""
        result = self.m.run_limited(
            _py_cmd("""
                import signal, time
                signal.signal(signal.SIGTERM, signal.SIG_IGN)
                time.sleep(60)
            """),
            timeout_seconds=1.0,
            _poll_interval=0.1,
        )
        self.assertEqual(result.limit_reason, 'timeout')
        # run_limited must have reaped the leader (proc.returncode is set).
        self.assertIsNotNone(result.returncode)

    # -------------------------------------------------------------------------
    # 13. Normal exit leader with lingering grandchild — grandchild cleaned up
    # -------------------------------------------------------------------------

    def test_normal_exit_leader_grandchild_cleanup(self):
        """Leader exits normally; grandchild ignores SIGTERM.  Group still cleaned."""
        # Build child_source separately to avoid nested quote conflicts.
        import tempfile
        with tempfile.NamedTemporaryFile(suffix='.pid', delete=False) as pf:
            pid_file = pf.name

        # Grandchild: ignore SIGTERM, write PID, sleep.
        child_source = (
            'import os, signal, time;'
            ' signal.signal(signal.SIGTERM, signal.SIG_IGN);'
            ' open(' + repr(pid_file) + ', "w").write(str(os.getpid()));'
            ' time.sleep(60)'
        )

        # Leader: spawn grandchild, readiness handshake, then exit normally.
        leader_source = textwrap.dedent(f"""\
            import subprocess, sys, time
            child = subprocess.Popen([sys.executable, '-c', {child_source!r}])
            # Readiness handshake: wait up to 5 s for grandchild to write PID.
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                try:
                    data = open({pid_file!r}).read().strip()
                    if data:
                        int(data)
                        break
                except (OSError, ValueError):
                    pass
                time.sleep(0.05)
            else:
                sys.stderr.write('grandchild readiness timeout\\n')
                sys.exit(1)
            # Leader exits normally with success.
            sys.exit(0)
        """)

        grandchild_pid = None
        try:
            result = self.m.run_limited(
                _py_cmd(leader_source),
                timeout_seconds=10,
                _poll_interval=0.1,
            )
            # Leader exited normally.
            self.assertEqual(result.returncode, 0)
            self.assertIsNone(result.limit_reason)

            # PID file must exist and be parseable — mandatory assertion.
            with open(pid_file) as f:
                grandchild_pid = int(f.read().strip())
            gone = _wait_pid_gone(grandchild_pid, timeout=5.0)
            self.assertTrue(
                gone,
                f'Grandchild {grandchild_pid} still alive after normal-exit cleanup',
            )
        finally:
            # Kill any surviving grandchild so a failed test leaves no residue.
            if grandchild_pid is not None:
                try:
                    os.kill(grandchild_pid, signal.SIGKILL)
                except OSError:
                    pass
            try:
                os.unlink(pid_file)
            except OSError:
                pass

    # -------------------------------------------------------------------------
    # 14. Next task runnable after a previous limit termination
    # -------------------------------------------------------------------------

    def test_next_task_runnable_after_limit(self):
        r1 = self.m.run_limited(
            _py_cmd("import time; time.sleep(60)"),
            timeout_seconds=0.5,
            _poll_interval=0.1,
        )
        self.assertEqual(r1.limit_reason, 'timeout')

        r2 = self.m.run_limited(
            _py_cmd("import sys; sys.exit(0)"),
            timeout_seconds=10,
        )
        self.assertEqual(r2.returncode, 0)
        self.assertIsNone(r2.limit_reason)

    # -------------------------------------------------------------------------
    # 15. Invalid configuration rejected
    # -------------------------------------------------------------------------

    def test_invalid_config_rss_zero(self):
        with self.assertRaises((ValueError, TypeError)):
            self.m.run_limited(_py_cmd("pass"), rss_limit_bytes=0)

    def test_invalid_config_timeout_nan(self):
        with self.assertRaises((ValueError, TypeError)):
            self.m.run_limited(_py_cmd("pass"), timeout_seconds=float('nan'))

    def test_invalid_config_log_negative(self):
        with self.assertRaises((ValueError, TypeError)):
            self.m.run_limited(_py_cmd("pass"), log_limit_bytes=-1)

    def test_invalid_config_rss_inf(self):
        with self.assertRaises((ValueError, TypeError)):
            self.m.run_limited(_py_cmd("pass"), rss_limit_bytes=float('inf'))

    def test_invalid_config_rss_reader_none(self):
        with self.assertRaises((ValueError, TypeError)):
            self.m.run_limited(_py_cmd("pass"), _rss_reader=None)

    def test_invalid_config_poll_interval_zero(self):
        with self.assertRaises((ValueError, TypeError)):
            self.m.run_limited(_py_cmd("pass"), _poll_interval=0)

    # -------------------------------------------------------------------------
    # 16. Unobservable RSS remains None; not fabricated
    # -------------------------------------------------------------------------

    def test_unobservable_rss_is_none(self):
        """When reader returns None, observed_peak_rss_bytes must be None."""
        def _no_rss(pid):
            return None

        result = self.m.run_limited(
            _py_cmd("import sys; sys.exit(0)"),
            timeout_seconds=10,
            _rss_reader=_no_rss,
            _poll_interval=0.05,
        )
        self.assertIsNone(result.observed_peak_rss_bytes)

    # -------------------------------------------------------------------------
    # 17. 0 RSS is a valid observed value (not replaced)
    # -------------------------------------------------------------------------

    def test_zero_rss_is_valid(self):
        """A reader that returns 0 is a valid observation, not filtered out."""
        def _zero_rss(pid):
            return 0

        result = self.m.run_limited(
            _py_cmd("import sys; sys.exit(0)"),
            timeout_seconds=10,
            _rss_reader=_zero_rss,
            _poll_interval=0.05,
        )
        # 0 is below any sane limit, so the run should succeed.
        # observed_peak_rss_bytes should be 0 (observed) or None if the child
        # exited before the first poll — both are acceptable, but if set, must
        # be exactly 0.
        if result.observed_peak_rss_bytes is not None:
            self.assertEqual(result.observed_peak_rss_bytes, 0)

    # -------------------------------------------------------------------------
    # 18. WorkerResult has stdout_total_bytes / stderr_total_bytes
    # -------------------------------------------------------------------------

    def test_total_bytes_fields_present(self):
        result = self.m.run_limited(
            _py_cmd("import sys; sys.stdout.write('abc'); sys.exit(0)"),
            timeout_seconds=10,
        )
        # Fields exist on WorkerResult.
        self.assertTrue(hasattr(result, 'stdout_total_bytes'))
        self.assertTrue(hasattr(result, 'stderr_total_bytes'))
        # For a simple successful run the total must be >= the tail length.
        if result.stdout_total_bytes is not None:
            self.assertGreaterEqual(result.stdout_total_bytes, len(result.stdout_tail.encode()))

    # -------------------------------------------------------------------------
    # 19. Diagnostic truncated flag uses actual file size, not tail length
    # -------------------------------------------------------------------------

    def test_truncated_flag_reflects_actual_size(self):
        """Writes more than _TAIL_BYTES; stdout_total_bytes must reflect full size."""
        import cad_worker_limits as m
        large = m._TAIL_BYTES + 100  # slightly over the tail cap
        result = self.m.run_limited(
            _py_cmd(f"""
                import sys
                sys.stdout.buffer.write(b'A' * {large})
                sys.exit(0)
            """),
            timeout_seconds=10,
        )
        self.assertEqual(result.returncode, 0)
        # stdout_total_bytes must reflect the full write, not the tail cap.
        if result.stdout_total_bytes is not None:
            self.assertGreaterEqual(result.stdout_total_bytes, large)


if __name__ == '__main__':
    unittest.main()
