import errno
import io
import os
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

import project


class CopySleepReliabilityTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.src = self.root / 'source.mp3'
        self.dst = self.root / 'copy.mp3'
        self.src.write_bytes(b'natural-order-preserved' * 100)
        self.wake = mock.patch.multiple(project, WAKELOCK_ENABLED=True, _WAKELOCK_OWNED=False)
        self.wake.start()
        project.reset_state()

    def tearDown(self):
        self.wake.stop()
        project.reset_state()
        self.temp.cleanup()

    def test_wake_lock_failure_is_not_silent_or_followed_by_unlock(self):
        with mock.patch.object(project.shutil, 'which', return_value='/bin/termux-wake-lock'), \
                mock.patch.object(project.subprocess, 'run',
                                  return_value=SimpleNamespace(returncode=1, stderr='service denied')) as run:
            warning = project.acquire_wakelock()
            project.release_wakelock()
        self.assertIn('غير مقيّد', warning)
        self.assertFalse(project._WAKELOCK_OWNED)
        self.assertEqual(run.call_count, 1)

    def test_successful_native_request_is_released_once(self):
        with mock.patch.object(project.shutil, 'which', return_value='/bin/termux-wake-lock'), \
                mock.patch.object(project.subprocess, 'run',
                                  return_value=SimpleNamespace(returncode=0)) as run:
            self.assertEqual(project.acquire_wakelock(), '')
            self.assertTrue(project._WAKELOCK_OWNED)
            project.release_wakelock()
            project.release_wakelock()
        self.assertEqual(run.call_count, 2)
        self.assertEqual(run.call_args.args[0], ['termux-wake-unlock'])

    def test_explicitly_disabled_lock_never_unlocks_another_session(self):
        with mock.patch.object(project, 'WAKELOCK_ENABLED', False), \
                mock.patch.object(project.subprocess, 'run') as run:
            self.assertEqual(project.acquire_wakelock(), '')
            project.release_wakelock()
        run.assert_not_called()

    def test_wake_lock_timeout_is_reported(self):
        with mock.patch.object(project.shutil, 'which', return_value='/bin/termux-wake-lock'), \
                mock.patch.object(project.subprocess, 'run',
                                  side_effect=subprocess.TimeoutExpired('wake-lock', 8)):
            self.assertIn('تعذر', project.acquire_wakelock())

    def test_missing_termux_command_warns_on_android(self):
        with mock.patch.dict(os.environ, {'TERMUX_VERSION': 'test'}), \
                mock.patch.object(project.shutil, 'which', return_value=None), \
                mock.patch.object(project.subprocess, 'run', side_effect=FileNotFoundError()):
            self.assertIn('Termux', project.acquire_wakelock())

    def closing_failure(self):
        real_open, real_close = os.open, os.close
        dest_fds = set()

        def opened(path, flags, *args):
            fd = real_open(path, flags, *args)
            if str(path) == str(self.dst) and flags & os.O_WRONLY:
                dest_fds.add(fd)
            return fd

        def closed(fd):
            real_close(fd)
            if fd in dest_fds:
                dest_fds.remove(fd)
                raise OSError(errno.EIO, 'delayed destination close error')
        return mock.patch.object(project.os, 'open', side_effect=opened), \
            mock.patch.object(project.os, 'close', side_effect=closed)

    def test_file_close_error_fails_and_deletes_destination(self):
        opened, closed = self.closing_failure()
        with opened, closed, self.assertRaises(OSError):
            project.copy_file_sequential(str(self.src), str(self.dst))
        self.assertFalse(self.dst.exists())

    def test_zip_stream_close_error_fails_and_deletes_destination(self):
        opened, closed = self.closing_failure()
        with opened, closed, self.assertRaises(OSError):
            project.copy_stream_sequential(io.BytesIO(b'archive bytes'), str(self.dst))
        self.assertFalse(self.dst.exists())

    def test_wait_diagnostics_distinguish_io_from_flush_without_400_second_sleep(self):
        with mock.patch.object(project.time, 'monotonic', side_effect=[0, 400]):
            result = project._timed_file_io('write', str(self.dst), lambda: 23)
        self.assertEqual(result, 23)
        self.assertEqual(project.get_state_snapshot()['io_wait_seconds'], 400)
        self.assertEqual(project.get_state_snapshot()['io_wait_operation'], 'write')
        with mock.patch.object(project.time, 'monotonic', side_effect=[0, 400]), \
                mock.patch.object(project, 'flush_destination', return_value=''):
            project.sync_with_heartbeat(dest=str(self.root))
        self.assertEqual(project.get_state_snapshot()['sync_longest_seconds'], 400)
        self.assertFalse(project.get_state_snapshot()['syncing'])

    def test_slow_error_is_recorded_and_still_raised(self):
        with mock.patch.object(project.time, 'monotonic', side_effect=[0, 20]), \
                self.assertRaises(OSError):
            project._timed_file_io('close', str(self.dst),
                                   mock.Mock(side_effect=OSError(errno.EIO, 'bad card')))
        self.assertEqual(project.get_state_snapshot()['io_wait_operation'], 'close')

    def test_worker_reports_power_warning_but_keeps_copying_sequentially(self):
        dest = self.root / 'dest'
        dest.mkdir()
        second = self.root / 'track10.mp3'
        second.write_bytes(b'next')
        with mock.patch.object(project, 'acquire_wakelock', return_value='منع السكون غير متاح'), \
                mock.patch.object(project, 'release_wakelock'), \
                mock.patch.object(project, 'flush_destination', return_value=''), \
                mock.patch.object(project, 'has_enough_space', return_value=True), \
                mock.patch.object(project, 'invalidate_cache_for_path'), \
                mock.patch.object(project, 'copy_file_sequential',
                                  wraps=project.copy_file_sequential) as copy:
            project.copy_thread_task([str(self.src), str(second)], str(dest))
        state = project.get_state_snapshot()
        self.assertEqual(state['status'], 'done', state)
        self.assertEqual(state['power_warning'], 'منع السكون غير متاح')
        self.assertEqual([call.args[0] for call in copy.call_args_list], [str(self.src), str(second)])
        self.assertEqual((dest / self.src.name).read_bytes(), self.src.read_bytes())
        self.assertEqual(state['verified'], 2, state)
