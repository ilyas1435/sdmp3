import os
import tempfile
import errno
import ctypes
import threading
import time
import unittest
import zipfile
from unittest import mock

import project
import sdmp3_cli
import sdmp3_groups
from sdmp3_version import validate_version


class PlanTransferTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.root = os.path.join(self.tempdir.name, 'source')
        self.dest = os.path.join(self.tempdir.name, 'destination')
        os.makedirs(self.root)

    def tearDown(self):
        self.tempdir.cleanup()

    def test_skips_symlinks_without_leaving_the_selected_tree(self):
        external = os.path.join(self.tempdir.name, 'external')
        os.makedirs(external)
        with open(os.path.join(self.root, 'ordinary.mp3'), 'wb') as fh:
            fh.write(b'abc')
        with open(os.path.join(external, 'outside.mp3'), 'wb') as fh:
            fh.write(b'not part of the selection')

        external_file_link = os.path.join(self.root, 'linked-file.mp3')
        external_dir_link = os.path.join(self.root, 'linked-folder')
        cycle_link = os.path.join(self.root, 'cycle')
        root_link = os.path.join(self.tempdir.name, 'source-link')
        try:
            os.symlink(os.path.join(external, 'outside.mp3'), external_file_link)
            os.symlink(external, external_dir_link)
            os.symlink(self.root, cycle_link)
            os.symlink(self.root, root_link)
        except (NotImplementedError, OSError) as exc:
            self.skipTest('symlinks are not available: {}'.format(exc))

        tasks, total_files, total_bytes, skipped = project.plan_transfer(
            [self.root, root_link], self.dest)

        copied_sources = [src for src, _dst, kind in tasks if kind == 'file']
        self.assertEqual(copied_sources, [os.path.join(self.root, 'ordinary.mp3')])
        self.assertEqual(total_files, 1)
        self.assertEqual(total_bytes, 3)
        skipped_paths = {path for path, _reason in skipped}
        self.assertTrue({external_file_link, external_dir_link, cycle_link, root_link}
                        .issubset(skipped_paths))

    def test_keeps_natural_depth_first_copy_order(self):
        for path in (
            os.path.join(self.root, 'Disc 10'),
            os.path.join(self.root, 'Disc 2'),
        ):
            os.makedirs(path)
            with open(os.path.join(path, '01.mp3'), 'wb') as fh:
                fh.write(b'x')
        for name in ('track 10.mp3', 'track 2.mp3'):
            with open(os.path.join(self.root, name), 'wb') as fh:
                fh.write(b'x')

        tasks, _total_files, _total_bytes, _skipped = project.plan_transfer(
            [self.root], self.dest)

        relative_order = [os.path.relpath(src, self.root) for src, _dst, _kind in tasks]
        self.assertEqual(relative_order, [
            '.',
            'Disc 2',
            os.path.join('Disc 2', '01.mp3'),
            'Disc 10',
            os.path.join('Disc 10', '01.mp3'),
            'track 2.mp3',
            'track 10.mp3',
        ])

    def test_excluding_every_child_still_copies_the_selected_folder(self):
        folder = os.path.join(self.root, 'container')
        nested = os.path.join(folder, 'nested')
        os.makedirs(nested)
        with open(os.path.join(nested, 'track.mp3'), 'wb') as fh:
            fh.write(b'x')

        tasks, total_files, total_bytes, skipped = project.plan_transfer(
            [folder], self.dest, excludes={nested})

        self.assertEqual(skipped, [])
        self.assertEqual(tasks, [(folder, os.path.join(self.dest, 'container'), 'dir')])
        self.assertEqual((total_files, total_bytes), (0, 0))

    def test_fat_unsafe_trailing_dots_and_spaces_are_sanitised_only_on_destination(self):
        root = os.path.join(self.root, 'جذر ..')
        folder = os.path.join(root, '02 - الدرس ..')
        other = os.path.join(root, '02 - الدرس')
        os.makedirs(folder)
        os.makedirs(other)
        track = os.path.join(folder, '01 - ملف ')
        with open(track, 'wb') as fh:
            fh.write(b'x')
        with open(os.path.join(other, '02 - ملف'), 'wb') as fh:
            fh.write(b'y')

        tasks, _files, _bytes, skipped = project.plan_transfer([root], self.dest)

        self.assertEqual(skipped, [])
        destinations = [(kind, os.path.relpath(dst, self.dest))
                        for _src, dst, kind in tasks]
        self.assertEqual(destinations, [
            ('dir', 'جذر'),
            ('dir', os.path.join('جذر', '02 - الدرس')),
            ('file', os.path.join('جذر', '02 - الدرس', '02 - ملف')),
            ('dir', os.path.join('جذر', '02 - الدرس (2)')),
            ('file', os.path.join('جذر', '02 - الدرس (2)', '01 - ملف')),
        ])
        self.assertTrue(os.path.isdir(root))
        self.assertTrue(os.path.isfile(track))
        self.assertEqual(project.plan_entry_name(root), 'جذر')


class CopyWorkerReliabilityTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.root = os.path.join(self.tempdir.name, 'source')
        self.dest = os.path.join(self.tempdir.name, 'destination')
        os.makedirs(self.root)
        os.makedirs(self.dest)
        project.reset_state()

    def tearDown(self):
        project.reset_state()
        self.tempdir.cleanup()

    def write_source(self, name, data):
        path = os.path.join(self.root, name)
        with open(path, 'wb') as fh:
            fh.write(data)
        return path

    def destination_path(self, name):
        return os.path.join(self.dest, os.path.basename(self.root), name)

    def run_worker(self, verify=False, verify_content=False):
        with mock.patch.object(project, 'has_enough_space', return_value=True), \
                mock.patch.object(project, 'acquire_wakelock'), \
                mock.patch.object(project, 'release_wakelock'), \
                mock.patch.object(project, 'invalidate_cache_for_path'), \
                mock.patch.object(project, 'flush_destination', return_value=''):
            project.copy_thread_task([self.root], self.dest, verify=verify,
                                     verify_content=verify_content)
        return project.get_state_snapshot()

    def test_worker_copies_a_trailing_dot_folder_to_a_fat_safe_destination(self):
        folder = os.path.join(self.root, 'الدرس ..')
        os.makedirs(folder)
        with open(os.path.join(folder, '01.mp3'), 'wb') as fh:
            fh.write(b'audio')

        snapshot = self.run_worker(verify=True)

        self.assertEqual(snapshot['status'], 'done', snapshot)
        self.assertEqual(snapshot['copied'], 1, snapshot)
        out = self.destination_path(os.path.join('الدرس', '01.mp3'))
        with open(out, 'rb') as fh:
            self.assertEqual(fh.read(), b'audio')
        self.assertFalse(os.path.exists(self.destination_path('الدرس ..')))

    def test_cancel_during_a_file_removes_partial_mp3_and_finishes_cancelled(self):
        self.write_source('track.mp3', b'a' * (project.SENDFILE_CHUNK * 3))
        original_copy = project.copy_file_sequential

        def cancel_after_first_chunk(src, dst, cancel_check=None, on_bytes=None):
            def report_bytes(count):
                if on_bytes is not None:
                    on_bytes(count)
                project.set_state(cancel=True)
            return original_copy(src, dst, cancel_check=cancel_check,
                                 on_bytes=report_bytes)

        with mock.patch.object(project, 'copy_file_sequential',
                               side_effect=cancel_after_first_chunk):
            snapshot = self.run_worker()

        self.assertEqual(snapshot['status'], 'cancelled')
        self.assertFalse(os.path.exists(self.destination_path('track.mp3')))

    def test_flush_error_after_cancellation_finishes_with_an_error_status(self):
        self.write_source('track.mp3', b'a' * (project.SENDFILE_CHUNK * 3))
        original_copy = project.copy_file_sequential

        def cancel_after_first_chunk(src, dst, cancel_check=None, on_bytes=None):
            def report_bytes(count):
                if on_bytes is not None:
                    on_bytes(count)
                project.set_state(cancel=True)
            return original_copy(src, dst, cancel_check=cancel_check,
                                 on_bytes=report_bytes)

        with mock.patch.object(project, 'copy_file_sequential',
                               side_effect=cancel_after_first_chunk), \
                mock.patch.object(project, 'sync_with_heartbeat',
                                  side_effect=OSError(errno.EIO, 'simulated flush failure')):
            snapshot = self.run_worker()

        self.assertEqual(snapshot['status'], 'error')
        self.assertEqual(snapshot['phase'], 'error')
        self.assertIn('تم إلغاء النسخ', snapshot['file'])
        self.assertIn('تعذر تثبيت البيانات', snapshot['file'])
        self.assertFalse(os.path.exists(self.destination_path('track.mp3')))

    def test_buffered_copy_completes_short_writes_without_changing_bytes(self):
        payload = b'playback-order-preserved'
        src = self.write_source('track.mp3', payload)
        dst = os.path.join(self.tempdir.name, 'short-write.mp3')
        real_write = os.write
        writes = []

        def short_write(fd, data):
            count = real_write(fd, data[:3])
            writes.append(count)
            return count

        with mock.patch.object(project.os, 'sendfile',
                               side_effect=OSError(errno.EINVAL, 'unsupported')), \
                mock.patch.object(project.os, 'write', side_effect=short_write):
            written = project.copy_file_sequential(src, dst)

        with open(dst, 'rb') as fh:
            copied = fh.read()
        self.assertEqual(written, len(payload))
        self.assertEqual(copied, payload)
        self.assertGreater(len(writes), 1)
        self.assertTrue(all(count > 0 for count in writes))

    def test_write_error_after_a_short_write_removes_partial_file_and_reports_failure(self):
        self.write_source('track.mp3', b'not-a-complete-copy')
        real_write = os.write
        calls = []

        def short_then_fail(fd, data):
            calls.append(None)
            if len(calls) == 1:
                return real_write(fd, data[:4])
            raise OSError(errno.EIO, 'simulated card write failure')

        with mock.patch.object(project.os, 'sendfile',
                               side_effect=OSError(errno.EINVAL, 'unsupported')), \
                mock.patch.object(project.os, 'write', side_effect=short_then_fail):
            snapshot = self.run_worker()

        self.assertEqual(snapshot['status'], 'done')
        self.assertEqual(snapshot['failed'], 1)
        self.assertTrue(snapshot['errors'])
        self.assertFalse(os.path.exists(self.destination_path('track.mp3')))

    def test_final_flush_error_finishes_in_error_instead_of_staying_copying(self):
        self.write_source('track.mp3', b'complete file')
        with mock.patch.object(project, 'sync_with_heartbeat',
                               side_effect=OSError(errno.EIO, 'simulated flush failure')):
            snapshot = self.run_worker()

        self.assertEqual(snapshot['status'], 'error')
        self.assertEqual(snapshot['phase'], 'error')
        self.assertIn('flush failure', snapshot['log'])
        self.assertIn('تعذر إكمال النسخ', snapshot['file'])

    def test_periodic_flush_targets_only_the_copy_destination(self):
        self.write_source('track.mp3', b'flush me')
        calls = []

        def record_sync(phase_after='copying', dest=None):
            calls.append((phase_after, dest))

        with mock.patch.object(project, 'SYNC_THRESHOLD', 1), \
                mock.patch.object(project, 'sync_with_heartbeat',
                                  side_effect=record_sync):
            snapshot = self.run_worker()

        self.assertEqual(snapshot['status'], 'done')
        self.assertGreaterEqual(len(calls), 2)  # periodic checkpoint and final flush
        self.assertTrue(all(dest == self.dest for _phase, dest in calls))

    def test_verification_size_mismatch_is_reported_in_the_terminal_result(self):
        self.write_source('track.mp3', b'expected complete content')
        original_verify = project.verify_copied_files

        def alter_before_verify(planned, roots, **kwargs):
            destination = next(iter(planned))
            with open(destination, 'wb') as fh:
                fh.write(b'x')
            return original_verify(planned, roots, **kwargs)

        with mock.patch.object(project, 'verify_copied_files',
                               side_effect=alter_before_verify):
            snapshot = self.run_worker(verify=True)

        self.assertEqual(snapshot['status'], 'done')
        self.assertEqual(snapshot['verified'], 0)
        self.assertEqual(snapshot['verify_total'], 1)
        self.assertEqual(len(snapshot['verify_failed']), 1)
        self.assertIn('التحقق وجد 1 ملفاً مخالفاً', snapshot['file'])

    def test_content_verification_detects_same_size_corruption(self):
        self.write_source('track.mp3', b'original')
        original_copy = project.copy_file_sequential

        def corrupt_after_copy(src, dst, cancel_check=None, on_bytes=None):
            written = original_copy(src, dst, cancel_check=cancel_check,
                                    on_bytes=on_bytes)
            with open(dst, 'wb') as fh:
                fh.write(b'corrupt!')
            return written

        with mock.patch.object(project, 'copy_file_sequential',
                               side_effect=corrupt_after_copy):
            # Content mode must enable verification even if fast-size mode is off.
            snapshot = self.run_worker(verify=False, verify_content=True)

        self.assertEqual(snapshot['status'], 'done')
        self.assertEqual(snapshot['verify_mode'], 'content')
        self.assertTrue(snapshot['verify_content'])
        self.assertEqual(snapshot['verify_total'], 1)
        self.assertEqual(snapshot['verified'], 0)
        self.assertTrue(any('SHA-256' in failure for failure in snapshot['verify_failed']))
        self.assertIn('مقارنة محتوى الملفات وجدت 1 ملفاً مخالفاً', snapshot['file'])

    def test_content_verification_accepts_matching_bytes(self):
        src = self.write_source('track.mp3', b'identical content')
        dst = os.path.join(self.tempdir.name, 'copy.mp3')
        with open(dst, 'wb') as fh:
            fh.write(b'identical content')

        verified, failures, cancelled = project.verify_copied_files(
            {dst: os.path.getsize(src)}, [dst],
            source_by_dest={dst: src}, verify_content=True)

        self.assertEqual((verified, failures, cancelled), (1, [], False))

    def test_content_verification_can_be_cancelled_during_readback(self):
        src = self.write_source('track.mp3', b'content')
        dst = os.path.join(self.tempdir.name, 'copy.mp3')
        with open(dst, 'wb') as fh:
            fh.write(b'content')
        checks = [0]

        def cancel_after_readback_starts():
            checks[0] += 1
            return checks[0] >= 3

        verified, failures, cancelled = project.verify_copied_files(
            {dst: 7}, [dst], cancel_check=cancel_after_readback_starts,
            source_by_dest={dst: src}, verify_content=True)

        self.assertEqual(verified, 0)
        self.assertEqual(failures, [])
        self.assertTrue(cancelled)

    def test_stale_zero_size_stat_is_rechecked_not_reported(self):
        # Android FUSE can answer a stat with size 0 right after a write/flush.
        # A fresh fd-based stat must clear the false mismatch.
        path = os.path.join(self.tempdir.name, 'stale.mp3')
        with open(path, 'wb') as fh:
            fh.write(b'abcdef')
        real_stat = os.stat
        calls = [0]

        def stat_with_stale_size(target, *args, **kwargs):
            if os.path.abspath(target) == path:
                calls[0] += 1
                if calls[0] == 1:
                    result = real_stat(target, *args, **kwargs)
                    return os.stat_result((result.st_mode,) + (0,) * 9)
            return real_stat(target, *args, **kwargs)

        with mock.patch.object(project.os, 'stat', side_effect=stat_with_stale_size), \
                mock.patch.object(project, 'VERIFY_RECHECK_SECONDS', 0.01):
            verified, failures, cancelled = project.verify_copied_files(
                {path: 6}, [path])

        self.assertEqual((verified, failures, cancelled), (1, [], False))

    def test_briefly_missing_destination_is_rechecked_not_reported(self):
        # A volume can be unavailable for a moment after syncfs(). Files that
        # are present on the next look must not be reported as "غير موجود".
        path = os.path.join(self.tempdir.name, 'momentary.mp3')
        with open(path, 'wb') as fh:
            fh.write(b'abcdef')
        real_stat = os.stat
        calls = [0]

        def stat_with_missing(target, *args, **kwargs):
            if os.path.abspath(target) == path:
                calls[0] += 1
                if calls[0] == 1:
                    raise FileNotFoundError(errno.ENOENT, 'stale dentry', target)
            return real_stat(target, *args, **kwargs)

        with mock.patch.object(project.os, 'stat', side_effect=stat_with_missing), \
                mock.patch.object(project, 'VERIFY_RECHECK_SECONDS', 0.01):
            verified, failures, cancelled = project.verify_copied_files(
                {path: 6}, [path])

        self.assertEqual((verified, failures, cancelled), (1, [], False))

    def test_real_size_mismatch_still_fails_after_the_recheck(self):
        path = os.path.join(self.tempdir.name, 'wrong.mp3')
        with open(path, 'wb') as fh:
            fh.write(b'abc')
        with mock.patch.object(project, 'VERIFY_RECHECK_SECONDS', 0.01):
            verified, failures, cancelled = project.verify_copied_files(
                {path: 999}, [path])

        self.assertEqual((verified, cancelled), (0, False))
        self.assertEqual(len(failures), 1)
        self.assertIn('المتوقع 999', failures[0][1])

    def test_recheck_pause_is_shared_by_all_suspicious_files(self):
        first = os.path.join(self.tempdir.name, 'one.mp3')
        second = os.path.join(self.tempdir.name, 'two.mp3')
        for path in (first, second):
            with open(path, 'wb') as fh:
                fh.write(b'abc')
        sleeps = []

        with mock.patch.object(project, 'VERIFY_RECHECK_SECONDS', 0.01), \
                mock.patch.object(project.time, 'sleep',
                                  side_effect=lambda seconds: sleeps.append(seconds)):
            verified, failures, cancelled = project.verify_copied_files(
                {first: 99, second: 99}, [first, second])

        self.assertEqual(len(sleeps), 1)  # not one pause per file
        self.assertEqual((verified, cancelled), (0, False))
        self.assertEqual(len(failures), 2)

    def test_flush_fallback_warning_is_kept_in_transfer_result(self):
        self.write_source('track.mp3', b'completed')
        warning = 'تعذر تثبيت الوجهة مباشرة: خطأ إدخال/إخراج'
        with mock.patch.object(project, 'sync_with_heartbeat', return_value=warning):
            snapshot = self.run_worker()

        self.assertEqual(snapshot['status'], 'done')
        self.assertIn(warning, snapshot['flush_warning'])
        self.assertIn(warning, snapshot['file'])

    def test_syncfs_failure_is_reported_after_global_fallback(self):
        with tempfile.TemporaryDirectory() as dest:
            def failed_syncfs(_fd):
                ctypes.set_errno(errno.EIO)
                return -1

            with mock.patch.object(project, '_syncfs_fn', return_value=failed_syncfs), \
                    mock.patch.object(project.os, 'sync') as global_sync:
                warning = project.flush_destination(dest)

        self.assertIn('تعذر تثبيت الوجهة مباشرة', warning)
        self.assertIn('تثبيت بيانات الكارت', warning)
        global_sync.assert_called_once_with()

    def test_unsupported_syncfs_uses_fallback_without_false_warning(self):
        with tempfile.TemporaryDirectory() as dest:
            calls = []

            def unsupported_syncfs(_fd):
                calls.append(None)
                ctypes.set_errno(errno.EINVAL)
                return -1

            with mock.patch.object(project, '_SYNCFS_UNSUPPORTED_DEVICES', set()), \
                    mock.patch.object(project, '_syncfs_fn',
                                      return_value=unsupported_syncfs), \
                    mock.patch.object(project.os, 'sync') as global_sync:
                first_warning = project.flush_destination(dest)
                second_warning = project.flush_destination(dest)

        self.assertEqual(first_warning, '')
        self.assertEqual(second_warning, '')
        self.assertEqual(len(calls), 1)  # Unsupported capability is cached per filesystem.
        self.assertEqual(global_sync.call_count, 2)

    def test_syncfs_permission_restriction_uses_fallback_without_false_warning(self):
        with tempfile.TemporaryDirectory() as dest:
            def restricted_syncfs(_fd):
                ctypes.set_errno(errno.EPERM)
                return -1

            with mock.patch.object(project, '_SYNCFS_UNSUPPORTED_DEVICES', set()), \
                    mock.patch.object(project, '_syncfs_fn',
                                      return_value=restricted_syncfs), \
                    mock.patch.object(project.os, 'sync') as global_sync:
                warning = project.flush_destination(dest)

        self.assertEqual(warning, '')
        global_sync.assert_called_once_with()

    def test_syncfs_enoent_uses_fallback_without_warning(self):
        with tempfile.TemporaryDirectory() as dest:
            calls = []

            def syncfs_reports_enoent(_fd):
                calls.append(None)
                ctypes.set_errno(errno.ENOENT)
                return -1

            with mock.patch.object(project, '_SYNCFS_UNSUPPORTED_DEVICES', set()), \
                    mock.patch.object(project, '_syncfs_fn',
                                      return_value=syncfs_reports_enoent), \
                    mock.patch.object(project.os, 'sync') as fallback:
                first_warning = project.flush_destination(dest)
                second_warning = project.flush_destination(dest)

        self.assertEqual(first_warning, '')
        self.assertEqual(second_warning, '')
        self.assertEqual(len(calls), 1)
        self.assertEqual(fallback.call_count, 2)

    def test_missing_destination_open_is_not_mistaken_for_syncfs_enoent(self):
        missing_destination = '/definitely-not-an-sdmp3-destination'
        with mock.patch.object(project, '_syncfs_fn'), \
                mock.patch.object(project.os, 'open',
                                  side_effect=FileNotFoundError(errno.ENOENT, 'missing')), \
                mock.patch.object(project.os, 'sync') as fallback:
            warning = project.flush_destination(missing_destination)
        self.assertIn('open; errno=2', warning)
        self.assertIn('غير موجود', warning)
        fallback.assert_called_once_with()

    def test_global_flush_failure_raises_a_clear_error(self):
        with mock.patch.object(project, '_syncfs_fn', return_value=None), \
                mock.patch.object(project.os, 'sync',
                                  side_effect=OSError(errno.EIO, 'simulated flush failure')):
            with self.assertRaisesRegex(RuntimeError, 'تعذر تثبيت البيانات على الوجهة'):
                project.flush_destination('/unused')

    def test_android_directory_access_restrictions_do_not_report_bad_card(self):
        for code in (errno.EACCES, errno.EPERM):
            with self.subTest(errno=code), \
                    mock.patch.object(project, '_syncfs_fn') as syncfs_factory, \
                    mock.patch.object(project.os, 'open',
                                      side_effect=OSError(code, 'directory restricted')), \
                    mock.patch.object(project.os, 'sync') as fallback:
                self.assertEqual(project.flush_destination('/storage/card'), '')
                fallback.assert_called_once_with()
                syncfs_factory.return_value.assert_not_called()

    def test_syncfs_access_denied_uses_global_fallback(self):
        with tempfile.TemporaryDirectory() as dest:
            def denied(_fd):
                ctypes.set_errno(errno.EACCES)
                return -1

            with mock.patch.object(project, '_SYNCFS_UNSUPPORTED_DEVICES', set()), \
                    mock.patch.object(project, '_syncfs_fn', return_value=denied), \
                    mock.patch.object(project.os, 'sync') as fallback:
                self.assertEqual(project.flush_destination(dest), '')
                fallback.assert_called_once_with()

    def test_restricted_directory_does_not_hide_global_flush_failure(self):
        with mock.patch.object(project, '_syncfs_fn'), \
                mock.patch.object(project.os, 'open',
                                  side_effect=PermissionError(errno.EACCES, 'denied')), \
                mock.patch.object(project.os, 'sync',
                                  side_effect=OSError(errno.EIO, 'writeback failed')):
            with self.assertRaisesRegex(RuntimeError, 'تعذر تثبيت البيانات'):
                project.flush_destination('/storage/card')

    def test_real_directory_io_error_is_not_hidden_by_fallback(self):
        with mock.patch.object(project, '_syncfs_fn'), \
                mock.patch.object(project.os, 'open',
                                  side_effect=OSError(errno.EIO, 'card I/O error')), \
                mock.patch.object(project.os, 'sync') as fallback:
            warning = project.flush_destination('/storage/card')
        self.assertIn('خطأ إدخال/إخراج', warning)
        self.assertIn('open; errno=5', warning)
        fallback.assert_called_once_with()

    def test_zero_byte_write_fails_instead_of_looping_forever(self):
        source = self.write_source('track.mp3', b'payload')
        destination = self.destination_path('track.mp3')
        os.makedirs(os.path.dirname(destination))
        with mock.patch.object(project.os, 'sendfile',
                               side_effect=OSError(errno.EINVAL, 'unsupported')), \
                mock.patch.object(project.os, 'write', return_value=0):
            with self.assertRaisesRegex(OSError, 'made no progress'):
                project.copy_file_sequential(source, destination)
        self.assertFalse(os.path.exists(destination))

    def test_fast_verification_only_checks_copied_paths_without_reading_content(self):
        destination = os.path.join(self.dest, 'track.mp3')
        with open(destination, 'wb') as fh:
            fh.write(b'abc')
        with mock.patch.object(project.os, 'scandir',
                               side_effect=AssertionError('must not scan destination')), \
                mock.patch('builtins.open',
                           side_effect=AssertionError('must not read file content')):
            result = project.verify_copied_files({destination: 3}, [self.dest])
        self.assertEqual(result, (1, [], False))

    def test_verification_reports_missing_and_nonregular_files(self):
        missing = os.path.join(self.dest, 'missing.mp3')
        result = project.verify_copied_files(
            {missing: 3, self.root: 0}, [self.dest])
        self.assertEqual(result[0], 0)
        self.assertEqual(len(result[1]), 2)
        self.assertFalse(result[2])

    def test_worker_copies_naturally_ordered_tracks_one_at_a_time(self):
        expected = ['track 2.mp3', 'track 10.mp3', 'track 100.mp3']
        for index, name in enumerate(reversed(expected)):
            self.write_source(name, ('track-{}'.format(index)).encode())

        original_copy = project.copy_file_sequential
        copied_sources = []
        active = 0
        max_active = 0
        guard = threading.Lock()

        def track_copy(src, dst, cancel_check=None, on_bytes=None):
            nonlocal active, max_active
            with guard:
                active += 1
                max_active = max(max_active, active)
            try:
                copied_sources.append(os.path.basename(src))
                time.sleep(0.01)
                return original_copy(src, dst, cancel_check=cancel_check,
                                     on_bytes=on_bytes)
            finally:
                with guard:
                    active -= 1

        with mock.patch.object(project, 'copy_file_sequential', side_effect=track_copy):
            snapshot = self.run_worker(verify=True)

        self.assertEqual(snapshot['status'], 'done')
        self.assertEqual(copied_sources, expected)
        self.assertEqual(max_active, 1)
        for name in expected:
            with open(self.destination_path(name), 'rb') as fh:
                self.assertTrue(fh.read().startswith(b'track-'))

    def test_worker_retries_a_transient_card_error_and_counts_bytes_once(self):
        self.write_source('track.mp3', b'z' * 8)
        original_copy = project.copy_file_sequential
        calls = []

        def flaky(src, dst, cancel_check=None, on_bytes=None):
            calls.append(None)
            if len(calls) == 1:
                # A weak card reporting EBUSY halfway through: the attempt dies
                # after reporting 4 bytes, then the retry succeeds.
                if on_bytes is not None:
                    on_bytes(4)
                raise OSError(errno.EBUSY, 'simulated busy card')
            return original_copy(src, dst, cancel_check=cancel_check,
                                 on_bytes=on_bytes)

        with mock.patch.object(project, 'copy_file_sequential', side_effect=flaky), \
                mock.patch.object(project.time, 'sleep'):
            snapshot = self.run_worker()

        self.assertEqual(snapshot['status'], 'done')
        self.assertEqual(snapshot['failed'], 0)
        self.assertEqual(snapshot['copied'], 1)
        # The failed attempt's 4 reported bytes are rewound, not counted twice.
        self.assertEqual(snapshot['copied_bytes'], 8)
        self.assertEqual(snapshot['file'].count('فشل'), 0)

    def test_worker_stops_after_the_card_flips_to_read_only(self):
        for index in range(5):
            self.write_source('track {}.mp3'.format(index), b'x')

        def always_read_only(src, dst, cancel_check=None, on_bytes=None):
            raise OSError(errno.EROFS, 'simulated read-only mount')

        with mock.patch.object(project, 'copy_file_sequential',
                               side_effect=always_read_only):
            snapshot = self.run_worker()

        self.assertEqual(snapshot['status'], 'error')
        self.assertIn('القراءة فقط', snapshot['file'])
        self.assertIn('القراءة فقط', snapshot['log'])


class DestinationProbeTests(unittest.TestCase):
    def test_system_status_never_writes_a_probe_to_the_card(self):
        df_output = ('Filesystem Size Used Avail Use% Mounted on\n'
                     '/dev/block/dm-5 59G 1G 58G 2% /storage/FAKE-0001\n')
        with mock.patch.object(project, '_sd_status_cache',
                               {'path': None, 'ts': 0.0, 'value': None}), \
                mock.patch.object(project.subprocess, 'check_output',
                                  return_value=df_output), \
                mock.patch.object(project, 'storage_kind', return_value='sdcard'), \
                mock.patch.object(project, 'check_destination',
                                  side_effect=AssertionError('must not write')) as probe:
            info = project.removable_sd()

        probe.assert_not_called()
        self.assertEqual(info['path'], '/storage/FAKE-0001')
        self.assertEqual(info['kind'], 'sdcard')
        # Writability is measured by a real user-started check, never here.
        self.assertIsNone(info['writable'])

    def test_destination_probe_does_not_fsync(self):
        with tempfile.TemporaryDirectory() as tempdir, \
                mock.patch.object(project.os, 'fsync',
                                  side_effect=AssertionError('must not fsync')):
            self.assertIsNone(project.check_destination(tempdir))

    def test_speed_probe_writes_and_cleans_up_without_fsync(self):
        with tempfile.TemporaryDirectory() as tempdir, \
                mock.patch.object(project.os, 'fsync',
                                  side_effect=AssertionError('must not fsync')):
            mbps = project.probe_card_speed(tempdir, size_mb=1, timeout=10)
            leftover = [name for name in os.listdir(tempdir)
                        if name.startswith('.sdmp3')]

        self.assertIsInstance(mbps, float)
        self.assertGreater(mbps, 0)
        self.assertEqual(leftover, [])

    def test_start_route_refuses_before_probing_while_a_worker_runs(self):
        with tempfile.TemporaryDirectory() as tempdir:
            source = os.path.join(tempdir, 'source')
            destination = os.path.join(tempdir, 'destination')
            os.makedirs(source)
            os.makedirs(destination)
            worker = threading.Thread(target=lambda: time.sleep(0.5), daemon=True)
            worker.start()
            project.reset_state()
            project.set_state(status='copying')
            try:
                with mock.patch.object(project, 'ACTIVE_THREAD', worker), \
                        mock.patch.object(project, 'check_destination',
                                          side_effect=AssertionError('must not probe')) as probe:
                    response = project.app.test_client().post('/transfer/start', json={
                        'paths': [source], 'dest': destination, 'verify': False})
                body = response.get_json()
                self.assertEqual(response.status_code, 200)
                self.assertIn('error', body)
                probe.assert_not_called()
            finally:
                worker.join()
                project.reset_state()

    def test_benchmark_refuses_before_probing_while_a_worker_runs(self):
        with tempfile.TemporaryDirectory() as destination:
            worker = threading.Thread(target=lambda: time.sleep(0.5), daemon=True)
            worker.start()
            project.reset_state()
            project.set_state(status='copying')
            try:
                with mock.patch.object(project, 'ACTIVE_THREAD', worker), \
                        mock.patch.object(project, 'check_destination',
                                          side_effect=AssertionError('must not probe')) as probe:
                    response = project.app.test_client().post('/api/benchmark',
                                                              json={'dest': destination})
                body = response.get_json()
                self.assertEqual(response.status_code, 200)
                self.assertIn('error', body)
                probe.assert_not_called()
            finally:
                worker.join()
                project.reset_state()


class TransientRetryTests(unittest.TestCase):
    def test_transient_error_is_retried_once(self):
        calls = []

        def flaky():
            calls.append(None)
            if len(calls) == 1:
                raise OSError(errno.EBUSY, 'busy')
            return 'ok'

        with mock.patch.object(project.time, 'sleep') as sleep:
            self.assertEqual(project.run_with_retries(flaky), 'ok')
        self.assertEqual(len(calls), 2)
        sleep.assert_called_once()

    def test_read_only_card_is_not_retried(self):
        calls = []

        def read_only():
            calls.append(None)
            raise OSError(errno.EROFS, 'read-only file system')

        with self.assertRaises(OSError):
            project.run_with_retries(read_only)
        self.assertEqual(len(calls), 1)

    def test_retry_budget_stops_retrying_on_a_dying_card(self):
        budget = project.RetryBudget(limit=2)
        calls = []

        def always_busy():
            calls.append(None)
            raise OSError(errno.EBUSY, 'busy')

        with mock.patch.object(project.time, 'sleep'), self.assertRaises(OSError):
            project.run_with_retries(always_busy, _budget=budget)

        self.assertEqual(budget.remaining, 0)
        # Three attempts: the original plus the two the budget allowed.
        self.assertEqual(len(calls), 3)

    def test_cancellation_stops_retrying(self):
        calls = []

        def always_busy():
            calls.append(None)
            raise OSError(errno.EBUSY, 'busy')

        with self.assertRaises(OSError):
            project.run_with_retries(always_busy, _cancel_check=lambda: True)
        self.assertEqual(len(calls), 1)

    def test_eio_gets_more_retries_than_other_transient_errors(self):
        # EIO on a weak card gets EIO_RETRIES attempts, not just TRANSIENT_IO_RETRIES.
        calls = []

        def always_eio():
            calls.append(None)
            raise OSError(errno.EIO, 'simulated weak card I/O error')

        sleeps = []
        with mock.patch.object(project.time, 'sleep', side_effect=lambda s: sleeps.append(s)):
            with self.assertRaises(OSError):
                project.run_with_retries(always_eio)

        # One original attempt + EIO_RETRIES retries = EIO_RETRIES + 1 calls.
        self.assertEqual(len(calls), project.EIO_RETRIES + 1)
        # All pauses should be at least EIO_DELAY based.
        self.assertTrue(all(s >= project.EIO_DELAY for s in sleeps))

    def test_eio_retries_succeed_after_intermittent_failures(self):
        calls = []

        def intermittent_eio():
            calls.append(None)
            if len(calls) <= 2:
                raise OSError(errno.EIO, 'simulated weak card I/O error')
            return 'ok'

        with mock.patch.object(project.time, 'sleep'):
            self.assertEqual(project.run_with_retries(intermittent_eio), 'ok')
        self.assertEqual(len(calls), 3)


class FakeZipInfo(object):
    """Minimal stand-in for a ZipInfo, so flag handling can be tested directly."""

    def __init__(self, name, flags=0, size=1, is_dir=False):
        self.filename = name
        self.flag_bits = flags
        self.file_size = size
        self._is_dir = is_dir

    def is_dir(self):
        return self._is_dir


class FakeZip(object):
    def __init__(self, infos):
        self._infos = infos

    def infolist(self):
        return self._infos


class ZipArchiveTests(unittest.TestCase):
    """Selected and nested `.zip` files are unpacked, in order, in one write pass."""

    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.root = self.tempdir.name
        self.dest = os.path.join(self.root, 'destination')
        os.makedirs(self.dest)
        project.reset_state()

    def tearDown(self):
        project.reset_state()
        self.tempdir.cleanup()

    def make_zip(self, name, members):
        path = os.path.join(self.root, name)
        with zipfile.ZipFile(path, 'w') as zf:
            for member, data in members:
                zf.writestr(member, data)
        return path

    def test_folder_name_is_the_archive_base_name(self):
        self.assertEqual(project.zip_folder_name('/x/My Album.ZIP'), 'My Album')
        self.assertEqual(project.zip_folder_name('/x/no-suffix'), 'no-suffix')

    def test_members_come_out_in_natural_order(self):
        infos = [FakeZipInfo(n) for n in
                 ('track 10.mp3', 'track 2.mp3', 'Disc 2/b.mp3', 'Disc 10/a.mp3')]
        ordered = [name for name, _info in project.zip_member_infos(FakeZip(infos))]
        self.assertEqual(ordered, [
            'Disc 2/b.mp3', 'Disc 10/a.mp3', 'track 2.mp3', 'track 10.mp3'])

    def test_archive_junk_is_not_written_to_the_card(self):
        infos = [FakeZipInfo(n) for n in
                 ('__MACOSX/._track.mp3', '.DS_Store', 'Thumbs.db',
                  'disc/._track.mp3', 'track.mp3')]
        ordered = [name for name, _info in project.zip_member_infos(FakeZip(infos))]
        self.assertEqual(ordered, ['track.mp3'])

    def test_encrypted_archive_is_refused_before_writing(self):
        infos = [FakeZipInfo('track.mp3', flags=0x1)]
        with self.assertRaises(project.ZipArchiveError):
            project.zip_member_infos(FakeZip(infos))

    def test_backslashes_and_dot_prefix_are_normalised(self):
        infos = [FakeZipInfo('.\\disc\\track.mp3')]
        ordered = [name for name, _info in project.zip_member_infos(FakeZip(infos))]
        self.assertEqual(ordered, ['disc/track.mp3'])

    def test_extract_creates_nested_folders_and_writes_each_byte_once(self):
        zip_path = self.make_zip('album.zip', [
            ('02 Track B.mp3', b'B-content'),
            ('01 Track A.mp3', b'A-content'),
            ('subdir/03 Track C.mp3', b'C-content'),
        ])
        written = []

        def on_member(target, size):
            written.append((os.path.relpath(target, self.dest), size))

        count, total = project.extract_zip_to_dest(
            zip_path, os.path.join(self.dest, 'album'),
            on_member=on_member)

        self.assertEqual(count, 3)
        self.assertEqual(total, 27)
        # Write order is the FAT directory-entry order the player follows.
        self.assertEqual([name for name, _size in written], [
            os.path.join('album', '01 Track A.mp3'),
            os.path.join('album', '02 Track B.mp3'),
            os.path.join('album', 'subdir', '03 Track C.mp3'),
        ])
        with open(os.path.join(self.dest, 'album', '02 Track B.mp3'), 'rb') as fh:
            self.assertEqual(fh.read(), b'B-content')
        # One pass: the archive itself is never copied, and nothing is staged.
        self.assertFalse(os.path.exists(os.path.join(self.dest, 'album.zip')))
        self.assertEqual(sorted(os.listdir(self.dest)), ['album'])

    def test_extract_refuses_path_traversal(self):
        zip_path = self.make_zip('evil.zip', [('../../etc/passwd', b'evil')])
        with self.assertRaises(project.ZipArchiveError):
            project.extract_zip_to_dest(zip_path, os.path.join(self.dest, 'evil'))
        self.assertFalse(os.path.exists(os.path.join(self.root, 'etc')))

    def test_absolute_member_is_confined_to_the_destination(self):
        # An archive may carry "/etc/passwd" or a Windows drive path. Both must
        # be written inside the chosen folder (or refused), never at the root.
        self.assertEqual(project.zip_member_target('/tmp/dest', '/etc/passwd'),
                         '/tmp/dest/etc/passwd')
        with self.assertRaises(project.ZipArchiveError):
            project.zip_member_target('/tmp/dest', 'C:/windows/system32/x')

    def test_zip_members_get_fat_safe_names_and_collisions_are_refused(self):
        self.assertEqual(
            project.zip_member_target('/tmp/dest', 'folder ../track.mp3 '),
            '/tmp/dest/folder/track.mp3')
        zip_path = self.make_zip('dots.zip', [
            ('folder ./track.mp3 ', b'one'),
            ('bad?name.mp3', b'two'),
        ])
        target = os.path.join(self.dest, 'dots')
        count, _total = project.extract_zip_to_dest(zip_path, target)
        self.assertEqual(count, 2)
        with open(os.path.join(target, 'folder', 'track.mp3'), 'rb') as fh:
            self.assertEqual(fh.read(), b'one')
        self.assertTrue(os.path.isfile(os.path.join(target, 'bad_name.mp3')))
        conflicting = self.make_zip('clash.zip', [
            ('folder/file.mp3', b'a'), ('folder./file.mp3', b'b')])
        with self.assertRaises(project.ZipArchiveError):
            project.extract_zip_to_dest(conflicting, os.path.join(self.dest, 'clash'))

    def test_corrupt_archive_raises_a_readable_error(self):
        path = os.path.join(self.root, 'broken.zip')
        with open(path, 'wb') as fh:
            fh.write(b'not a zip at all')
        with self.assertRaises(project.ZipArchiveError):
            project.extract_zip_to_dest(path, os.path.join(self.dest, 'broken'))

    def test_cancel_removes_the_empty_folder(self):
        zip_path = self.make_zip('album.zip', [('track.mp3', b'audio')])
        with self.assertRaises(project.TransferCancelled):
            project.extract_zip_to_dest(
                zip_path, os.path.join(self.dest, 'album'),
                cancel_check=lambda: True)
        self.assertFalse(os.path.exists(os.path.join(self.dest, 'album')))

    def test_plan_expands_a_selected_archive_into_its_own_folder(self):
        zip_path = self.make_zip('album.zip', [('b.mp3', b'bb'), ('a.mp3', b'a')])
        tasks, total_files, total_bytes, skipped = project.plan_transfer(
            [zip_path], self.dest)

        self.assertEqual(skipped, [])
        self.assertEqual([(dst, kind) for _src, dst, kind in tasks], [
            (os.path.join(self.dest, 'album'), 'dir'),
            (os.path.join(self.dest, 'album'), 'zip'),
        ])
        self.assertEqual(total_files, 2)
        self.assertEqual(total_bytes, 3)

    def test_plan_expands_an_archive_inside_a_selected_folder(self):
        folder = os.path.join(self.root, 'music')
        os.makedirs(folder)
        zip_path = self.make_zip(os.path.join('music', 'inner.zip'),
                                 [('a.mp3', b'a')])
        tasks, files, total_bytes, skipped = project.plan_transfer([folder], self.dest)

        self.assertEqual(skipped, [])
        self.assertEqual([(dst, kind) for _src, dst, kind in tasks], [
            (os.path.join(self.dest, 'music'), 'dir'),
            (os.path.join(self.dest, 'music', 'inner'), 'dir'),
            (os.path.join(self.dest, 'music', 'inner'), 'zip'),
        ])
        self.assertIn((zip_path, os.path.join(self.dest, 'music', 'inner'), 'zip'),
                      tasks)
        self.assertEqual(files, 1)
        self.assertEqual(total_bytes, 1)
        self.assertNotIn((zip_path,
                          os.path.join(self.dest, 'music', 'inner.zip'), 'file'),
                         tasks)

    def test_plan_refuses_two_archives_with_the_same_target(self):
        folder = os.path.join(self.root, 'music')
        os.makedirs(folder)
        self.make_zip(os.path.join('music', 'same.zip'), [('a.mp3', b'a')])
        self.make_zip(os.path.join('music', 'SAME.ZIP'), [('b.mp3', b'b')])

        with self.assertRaisesRegex(RuntimeError, 'أرشيفان بنفس الاسم'):
            project.plan_transfer([folder], self.dest)

    def test_a_folder_named_like_an_archive_is_not_unpacked(self):
        folder = os.path.join(self.root, 'box.zip')
        os.makedirs(folder)
        with open(os.path.join(folder, 'track.mp3'), 'wb') as fh:
            fh.write(b'audio')

        self.assertEqual(project.selected_archives([folder]), [])
        tasks, total_files, _bytes, _skipped = project.plan_transfer([folder], self.dest)
        self.assertEqual([kind for _src, _dst, kind in tasks], ['dir', 'file'])
        self.assertEqual(tasks[0][1], os.path.join(self.dest, 'box.zip'))
        self.assertEqual(total_files, 1)

    def test_plan_reports_a_corrupt_archive_instead_of_raising(self):
        path = os.path.join(self.root, 'broken.zip')
        with open(path, 'wb') as fh:
            fh.write(b'nope')
        tasks, total_files, _bytes, skipped = project.plan_transfer([path], self.dest)

        self.assertEqual(tasks, [])
        self.assertEqual(total_files, 0)
        self.assertEqual(len(skipped), 1)
        self.assertEqual(skipped[0][0], path)


class ZipWorkerTests(unittest.TestCase):
    """The copy worker itself unpacks an archive: same queue, same reporting."""

    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.root = os.path.join(self.tempdir.name, 'source')
        self.dest = os.path.join(self.tempdir.name, 'destination')
        os.makedirs(self.root)
        os.makedirs(self.dest)
        project.reset_state()

    def tearDown(self):
        project.reset_state()
        self.tempdir.cleanup()

    def run_zip_worker(self, paths, verify=True):
        with mock.patch.object(project, 'has_enough_space', return_value=True), \
                mock.patch.object(project, 'acquire_wakelock'), \
                mock.patch.object(project, 'release_wakelock'), \
                mock.patch.object(project, 'invalidate_cache_for_path'), \
                mock.patch.object(project, 'flush_destination', return_value=''):
            project.copy_thread_task(paths, self.dest, verify=verify)
        return project.get_state_snapshot()

    def test_selected_archive_is_unpacked_and_reported(self):
        zip_path = os.path.join(self.root, 'album.zip')
        with zipfile.ZipFile(zip_path, 'w') as zf:
            zf.writestr('02 Track B.mp3', b'B' * 32)
            zf.writestr('01 Track A.mp3', b'A' * 48)

        snapshot = self.run_zip_worker([zip_path])

        self.assertEqual(snapshot['status'], 'done')
        self.assertEqual(snapshot['copied'], 2)
        self.assertEqual(snapshot['zip_archives'], 1)
        self.assertEqual(snapshot['zip_files'], 2)
        self.assertEqual(snapshot['verify_total'], 2)
        self.assertEqual(snapshot['verified'], 2)
        self.assertEqual(snapshot['failed'], 0)
        self.assertTrue(os.path.isfile(
            os.path.join(self.dest, 'album', '01 Track A.mp3')))
        # The archive is a source, never a destination file.
        self.assertFalse(os.path.exists(os.path.join(self.dest, 'album.zip')))

    def test_archive_inside_a_selected_folder_is_unpacked_in_place(self):
        folder = os.path.join(self.root, 'collection')
        os.makedirs(folder)
        zip_path = os.path.join(folder, 'disc.zip')
        with zipfile.ZipFile(zip_path, 'w') as zf:
            zf.writestr('track.mp3', b'audio')

        snapshot = self.run_zip_worker([folder])

        self.assertEqual(snapshot['status'], 'done')
        self.assertEqual(snapshot['copied'], 1)
        self.assertEqual(snapshot['zip_archives'], 1)
        self.assertEqual(snapshot['zip_files'], 1)
        self.assertTrue(os.path.isfile(os.path.join(
            self.dest, 'collection', 'disc', 'track.mp3')))
        self.assertFalse(os.path.exists(os.path.join(
            self.dest, 'collection', 'disc.zip')))

    def test_an_archive_from_the_destination_folder_still_unpacks(self):
        # Regression: the extraction folder used to be fed back into the queue,
        # which tripped the "destination is the source itself" guard even though
        # the files were written correctly.
        zip_path = os.path.join(self.dest, 'album.zip')
        with zipfile.ZipFile(zip_path, 'w') as zf:
            zf.writestr('track.mp3', b'audio')

        snapshot = self.run_zip_worker([zip_path])

        self.assertEqual(snapshot['status'], 'done')
        self.assertTrue(os.path.isfile(
            os.path.join(self.dest, 'album', 'track.mp3')))

    def test_one_corrupt_archive_does_not_stop_the_rest(self):
        broken = os.path.join(self.root, 'broken.zip')
        with open(broken, 'wb') as fh:
            fh.write(b'not a zip')
        good = os.path.join(self.root, 'good.zip')
        with zipfile.ZipFile(good, 'w') as zf:
            zf.writestr('track.mp3', b'audio')
        plain = os.path.join(self.root, 'note.txt')
        with open(plain, 'wb') as fh:
            fh.write(b'hello')

        snapshot = self.run_zip_worker([broken, good, plain], verify=False)

        self.assertEqual(snapshot['status'], 'done')
        self.assertEqual(snapshot['zip_archives'], 1)
        self.assertTrue(os.path.isfile(os.path.join(self.dest, 'good', 'track.mp3')))
        self.assertTrue(os.path.isfile(os.path.join(self.dest, 'note.txt')))
        # The unreadable archive is reported as a skipped item, and the rest of
        # the transfer still runs.
        self.assertEqual(snapshot['failed'], 0)
        self.assertEqual(len(snapshot['skipped']), 1)
        self.assertIn('broken.zip', snapshot['skipped'][0])
        # The corrupt archive leaves no half-made folder behind.
        self.assertFalse(os.path.exists(os.path.join(self.dest, 'broken')))

    def test_content_verification_accepts_unpacked_files(self):
        zip_path = os.path.join(self.root, 'album.zip')
        with zipfile.ZipFile(zip_path, 'w') as zf:
            zf.writestr('track.mp3', b'audio-bytes')

        snapshot = self.run_zip_worker([zip_path], verify=True)
        # verify_content is off here, but the size map must still be complete.
        self.assertEqual(snapshot['verify_failed'], [])

        project.reset_state()
        with mock.patch.object(project, 'has_enough_space', return_value=True), \
                mock.patch.object(project, 'acquire_wakelock'), \
                mock.patch.object(project, 'release_wakelock'), \
                mock.patch.object(project, 'invalidate_cache_for_path'), \
                mock.patch.object(project, 'flush_destination', return_value=''):
            project.copy_thread_task([zip_path], self.dest, verify=True,
                                     verify_content=True)
        snapshot = project.get_state_snapshot()
        self.assertEqual(snapshot['status'], 'done')
        self.assertEqual(snapshot['verify_failed'], [])
        self.assertEqual(snapshot['verified'], 1)


class SearchRankingTests(unittest.TestCase):
    def test_cached_search_returns_only_the_best_forty_matches(self):
        root = tempfile.mkdtemp(prefix='sdmp3-search-test-')
        items = [
            {'name': 'Track {:03d}.mp3'.format(i),
             'name_lower': 'track {:03d}.mp3'.format(i).lower(),
             'path': os.path.join(root, 'Track {:03d}.mp3'.format(i)),
             'is_dir': False}
            for i in range(250)
        ]
        with project.folder_cache_lock:
            project.FOLDER_CACHE[root] = {
                'items': items, 'count': len(items), 'built_at': 0,
            }
        try:
            project.app.testing = True
            response = project.app.test_client().get(
                '/api/search',
                query_string={'q': 'track', 'root': root, 'folders_only': 'false'})
            body = response.get_json()
        finally:
            with project.folder_cache_lock:
                project.FOLDER_CACHE.pop(root, None)
            project.app.testing = False
            os.rmdir(root)

        self.assertEqual(response.status_code, 200)
        self.assertTrue(body['from_cache'])
        self.assertEqual(len(body['results']), project.SEARCH_MAX_RESULTS)
        self.assertEqual(
            [item['name'] for item in body['results']],
            ['Track {:03d}.mp3'.format(i) for i in range(project.SEARCH_MAX_RESULTS)])


class ZipSearchTests(unittest.TestCase):
    """Archives look like folders in search but must stay files for extraction."""

    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.root = os.path.join(self.tempdir.name, 'source')
        os.makedirs(os.path.join(self.root, 'مجلد'))
        self.zip_path = os.path.join(self.root, 'مجموعة.zip')
        with zipfile.ZipFile(self.zip_path, 'w') as archive:
            archive.writestr('01.mp3', b'audio')
        with open(os.path.join(self.root, 'track.mp3'), 'wb') as handle:
            handle.write(b'audio')
        self.old_history = project.SEARCH_HISTORY
        project.SEARCH_HISTORY = {'version': 1, 'items': [], 'queries': []}
        project.app.testing = True

    def tearDown(self):
        with project.folder_cache_lock:
            project.FOLDER_CACHE.pop(self.root, None)
        project.SEARCH_HISTORY = self.old_history
        project.app.testing = False
        self.tempdir.cleanup()

    def search(self, **extra):
        params = {'q': 'مجموعة', 'root': self.root, 'folders_only': 'true'}
        params.update(extra)
        response = project.app.test_client().get('/api/search', query_string=params)
        return response.get_json()

    def find_zip(self, body):
        hits = [item for item in body['results'] if item['name'] == 'مجموعة.zip']
        self.assertEqual(len(hits), 1, body['results'])
        return hits[0]

    def test_uncached_search_includes_zip_when_folders_only_is_checked(self):
        body = self.search()
        self.assertFalse(body['from_cache'])
        hit = self.find_zip(body)
        self.assertFalse(hit['is_dir'])
        self.assertTrue(hit['is_zip'])
        self.assertEqual(hit['path'], self.zip_path)
        # The shared tree row hides sizes for folder-like hits; no stat needed.
        self.assertNotIn('size', hit)
        self.assertNotIn('track.mp3', [item['name'] for item in body['results']])

    def test_cached_search_keeps_the_same_zip_hit(self):
        items = project.build_cache_index(self.root)
        self.assertTrue(any(it.get('is_zip') for it in items))
        with project.folder_cache_lock:
            project.FOLDER_CACHE[self.root] = {
                'items': items, 'count': len(items), 'built_at': 0,
            }

        body = self.search()
        self.assertTrue(body['from_cache'])
        hit = self.find_zip(body)
        self.assertFalse(hit['is_dir'])
        self.assertTrue(hit['is_zip'])

    def test_committed_search_and_selection_remember_zip_as_a_file(self):
        with mock.patch.object(project, 'save_search_history'):
            self.search(remember='1')
        items = project.SEARCH_HISTORY['items']
        hit = next(item for item in items if item['path'] == self.zip_path)
        self.assertTrue(hit['is_zip'])
        self.assertFalse(hit['is_dir'])
        self.assertEqual(project.selected_archives([self.zip_path]), [self.zip_path])

        with mock.patch.object(project, 'save_search_history'):
            response = project.app.test_client().post('/api/history/update', json={
                'selected_folders': [{'path': self.zip_path, 'name': 'مجموعة.zip',
                                      'is_dir': False, 'is_zip': True}],
            })
        self.assertTrue(response.get_json()['items'][0]['is_zip'])


class ExcludedBranchSelectionTests(unittest.TestCase):
    def test_container_exclusions_preserve_reincluded_nested_folder_path(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = os.path.join(temporary, 'container')
            audio = os.path.join(root, 'Audio')
            included = os.path.join(audio, 'Album')
            video = os.path.join(root, 'Video')
            os.makedirs(included)
            os.makedirs(video)
            with open(os.path.join(root, 'visible.mp3'), 'wb') as fh:
                fh.write(b'visible')
            with open(os.path.join(audio, 'unselected.mp3'), 'wb') as fh:
                fh.write(b'unselected')
            selected_file = os.path.join(included, 'track.mp3')
            with open(selected_file, 'wb') as fh:
                fh.write(b'chosen')

            excludes = [
                os.path.join(root, 'track.mp3'),
                video,
                os.path.join(audio, 'unselected.mp3'),
            ]
            response = project.app.test_client().post('/api/sizes', json={
                'paths': [root],
                'excludes': excludes,
            })
            self.assertEqual(response.status_code, 200)
            sizes = response.get_json()['sizes']
            self.assertEqual(sizes[root]['bytes'], len(b'visible') + len(b'chosen'))

            tasks, files, total_bytes, skipped = project.plan_transfer(
                [root],
                os.path.join(temporary, 'destination'),
                excludes=set(excludes),
            )
            self.assertEqual(skipped, [])
            self.assertEqual(files, 2)
            self.assertEqual(total_bytes, len(b'visible') + len(b'chosen'))
            written = [source for source, _target, kind in tasks if kind == 'file']
            self.assertEqual(written, [
                selected_file,
                os.path.join(root, 'visible.mp3'),
            ])


class PageControlsTests(unittest.TestCase):
    """The page must ship the controls the copy flow depends on."""

    def setUp(self):
        project.app.testing = True
        self.html = project.app.test_client().get('/').get_data(as_text=True)

    def test_page_offers_select_all_in_the_browser_header(self):
        self.assertIn('id="selectAllBtn"', self.html)
        self.assertIn('function toggleSelectAllInView()', self.html)
        self.assertIn('function syncSelectAllButton()', self.html)
        self.assertEqual(self.html.count('<script>'), 1)

    def test_source_browser_exposes_parent_range_and_folder_only_selection(self):
        self.assertIn('class="item-parent"', self.html)
        self.assertIn('id="rangeSelectBtn"', self.html)
        self.assertIn('function toggleRangeSelectionMode()', self.html)
        self.assertIn('function selectFolderAsContainer(path)', self.html)
        self.assertIn("selectionState === 'mixed'", self.html)

    def test_report_prints_a_human_duration_never_raw_seconds(self):
        self.assertIn('function humanDuration(', self.html)
        self.assertNotIn("data.copy_seconds + ' ث'", self.html)
        self.assertNotIn("data.verify_seconds + ' ث'", self.html)

    def test_sort_row_has_no_hardcoded_inline_colours(self):
        # The select used to carry its own inline colours and font size; it is
        # styled from the theme tokens in CSS now.
        self.assertNotIn('id="sourceSort" style=', self.html)

    def test_sort_row_pushes_select_all_to_the_far_left(self):
        # «تحديد الكل» sits beside the section title, pushed to the far edge by
        # margin-inline-start:auto on the section-controls wrapper.
        self.assertIn('margin-inline-start:auto', self.html)
        self.assertIn('id="selectAllBtn"', self.html)

    def test_every_tree_row_is_ordered_among_its_siblings(self):
        # The selected-items list *is* the copy queue, and it is one tree: the
        # arrows move any row among its own siblings, so the shown order is the
        # order the worker receives. A selected .zip is a root too.
        self.assertIn('function moveQueueNodeInOrder(id, delta)', self.html)
        self.assertIn('function queueNodeIsOrderable(node)', self.html)
        self.assertIn('return node.kind === \'created\' || !!node.isDir || isZipRoot(node.path);',
                      self.html)
        self.assertIn('function isZipRoot(name)', self.html)
        self.assertIn('function orderButton(iconId, label, disabled, onClick)', self.html)
        self.assertIn('id="ico-arrow-up"', self.html)
        self.assertIn('id="ico-arrow-down"', self.html)
        # The pair is a column, not a row, and the order number was removed.
        self.assertIn('.order-ctl { display:flex; flex-direction:column;', self.html)
        self.assertIn('.order-btn:active:not(:disabled) { transform:scale(.85);', self.html)
        self.assertNotIn('.order-num', self.html)
        # The arrows are the first cell of the row (the far edge in RTL), before
        # the row checkbox; a plain file keeps the empty slot so names align.
        self.assertIn('row.appendChild(ctl);', self.html)
        self.assertIn("let slot = queueEl('span', 'order-slot');", self.html)

    def test_selected_row_is_one_browser_like_line(self):
        # The window now reads like the source browser: chevron, icon, name, chip,
        # size and remove on one line, instead of a two-line card per item.
        self.assertIn("row.appendChild(browseToggle);", self.html)
        self.assertIn("browseToggle.className = 'selected-browse-toggle root'", self.html)
        self.assertIn("let slot = queueEl('span', 'selected-row-chevron-slot');", self.html)
        self.assertIn("let iconEl = queueEl('span', 'selected-row-icon');", self.html)
        self.assertNotIn('.selected-row-top {', self.html)
        self.assertNotIn('.selected-row-meta {', self.html)
        self.assertIn('.selected-browse-toggle { width:24px; height:24px; flex:0 0 24px; padding:0; border:0;',
                      self.html)
        self.assertIn('id="ico-remove"', self.html)
        self.assertIn("let removeBtn = queueEl('button', 'selected-remove');", self.html)
        self.assertIn("removeBtn.innerHTML = spriteIcon('ico-remove');", self.html)
        self.assertNotIn("removeBtn.textContent = 'إزالة'", self.html)

    def test_bulk_bar_removes_rows_without_a_notice_or_undo(self):
        self.assertIn("data-bulk-act', 'remove'", self.html)
        self.assertIn('function removeBulkSelection(paths)', self.html)
        self.assertNotIn('function showQueueUndo(', self.html)
        self.assertNotIn('id="bulkUndo"', self.html)
        self.assertNotIn("className = 'bulk-undo'", self.html)

    def test_selected_modal_has_touch_range_without_dynamic_text_or_layout_hints(self):
        self.assertIn("rangeButton.id = 'bulkRangeBtn';", self.html)
        self.assertIn('function toggleBulkRangeMode(force)', self.html)
        self.assertIn('function handleBulkRangeCheckbox(input)', self.html)
        self.assertIn("rangeButton.innerHTML = document.querySelector('#rangeSelectBtn svg').outerHTML;", self.html)
        self.assertNotIn("rangeButton.textContent = 'مدى';", self.html)
        self.assertNotIn('id="rangeSelectHint"', self.html)
        self.assertNotIn('اختر العنصر الأول ثم الأخير', self.html)
        self.assertNotIn('حُددت البداية؛ اضغط العنصر الأخير', self.html)

    def test_selected_modal_hides_routine_status_text_but_keeps_errors(self):
        self.assertIn("kind === 'warning' || kind === 'error'", self.html)
        self.assertNotIn("setGroupStatus('اكتب اسماً ثم Enter", self.html)
        self.assertNotIn("setGroupStatus('Enter يحفظ، Esc يلغي.'", self.html)
        self.assertIn("setGroupStatus(err, 'warning')", self.html)

    def test_every_row_chip_is_an_icon_without_the_word(self):
        # «بدون مجلد» on every row was noise: the dashed chip says it by shape,
        # and with one tree a member needs its way out at any depth.
        self.assertIn("chip.innerHTML = spriteIcon('ico-folder');", self.html)
        self.assertIn("chip.setAttribute('data-act', 'assign');", self.html)
        self.assertNotIn(": 'بدون مجلد';", self.html)

    def test_created_folders_are_ordered_like_the_queue(self):
        # A created folder is a node like any other: the same arrows move it
        # among its siblings, and the children order it shows is the order sent.
        self.assertIn('function moveQueueNodeInOrder(id, delta)', self.html)
        self.assertIn('let movable = loc.array.filter(queueNodeIsOrderable);', self.html)
        self.assertIn('loc.array[loc.index] = other;', self.html)
        self.assertIn("let row = queueEl('div', 'queue-node selected-row' +", self.html)

    def test_the_queue_is_one_destination_tree(self):
        # Created folders and selected folders are the same row/node; only the
        # dot says the folder was made here. No band, no separate panel.
        self.assertIn('function queueNodeRow(node, depth, orderPos)', self.html)
        self.assertIn('function renderQueueNodes(nodes, depth, out, orderPositions)', self.html)
        self.assertIn("queueEl('div', 'queue-children queue-depth-' + Math.min(depth + 1, 3))",
                      self.html)
        self.assertIn("queueEl('span', 'queue-created-dot')", self.html)
        self.assertIn('function queueSegments()', self.html)
        self.assertIn('function queueTreeFromLegacy(paths, groups)', self.html)
        self.assertNotIn('id="groupTree"', self.html)
        self.assertNotIn('id="groupSectionToggle"', self.html)
        self.assertNotIn('data-act="child"', self.html)
        self.assertNotIn('data-act="move"', self.html)
        self.assertNotIn('groupParentModal', self.html)
        # The old coloured band is gone for good.
        self.assertNotIn("queueEl('div', 'queue-band')", self.html)
        self.assertNotIn('.queue-band {', self.html)

    def test_dropping_a_row_on_a_folder_nests_in_the_plan_only(self):
        # Dropping a node on a container makes it a child in the plan; dropping
        # it on the empty surface returns it to the destination root. Cycles,
        # duplicate sibling names and the source tree are all respected.
        self.assertIn('function dropNodeInto(node, container)', self.html)
        self.assertIn('function queueDropError(node, container)', self.html)
        self.assertIn('if (node.id === container.id) return', self.html)
        self.assertIn('if (queueDescendantIds(node).has(container.id)) {', self.html)
        self.assertIn('function applyQueueDrop(target, payload)', self.html)
        self.assertIn('root: true', self.html)

    def test_an_empty_copy_folder_stays_visible(self):
        # A folder exists before it has items; the window must not replace the
        # queue with "no items selected" and lose it.
        self.assertNotIn("list.innerHTML = '<div style=\"text-align:center; padding:40px;", self.html)
        self.assertIn("queueEl('div', 'queue-empty-selection'", self.html)
        self.assertIn('if (!pathsArray.length) bulkSelectedPaths.clear();', self.html)

    def test_new_copy_folder_only_takes_the_ticked_rows(self):
        # A new folder starts empty; assigning selected rows is an explicit action.
        self.assertIn('function startNewGroup()', self.html)
        self.assertIn('queueTree.push(created);', self.html)
        self.assertIn('bulkSelectedPaths.clear();', self.html)
        self.assertNotIn('let ticked = Array.from(bulkSelectedPaths)', self.html)
        self.assertNotIn('ثم اسحب العناصر إليه', self.html)
        # An empty created folder is legal and is created on the destination.
        self.assertIn("out.push({dest: rel, paths: []});", self.html)

    def test_bulk_actions_are_one_move_button(self):
        # Two guessed icons (in/out) became one labelled control: «نقل إلى…»
        # opens the same sheet the row chip does, and that sheet lists
        # «بدون مجلد» at the top, so it is also the way out.
        self.assertIn("moveButton.className = 'bulk-move';", self.html)
        self.assertIn("moveButton.setAttribute('data-bulk-act', 'assign');", self.html)
        self.assertIn('<span>نقل إلى…</span>', self.html)
        self.assertNotIn("data-bulk-act', 'clear'", self.html)
        self.assertNotIn('.bulk-icon {', self.html)
        self.assertIn('بدون مجلد — جذر الوجهة', self.html)

    def test_the_queue_tools_share_one_row(self):
        # The queue tools sit together: new folder and saved operations, both
        # icon-only buttons beside the title.
        tools = self.html.split('<div class="selected-tools">', 1)[1].split('</div>', 1)[0]
        self.assertIn('id="savedOperationsBtn"', tools)
        self.assertIn('href="#ico-folder-plus"', tools)
        self.assertNotIn('ico-spark', tools)
        self.assertIn('title="مجلد جديد فارغ"', tools)
        self.assertIn('title="العمليات المحفوظة"', tools)

    def test_the_worker_receives_the_tree_as_ordered_segments(self):
        # The list shows a container before what is inside it; `segments` keeps
        # that pre-order and each created folder travels as a dest-only entry.
        self.assertIn('segments: segments,', self.html)
        self.assertIn('let segments = queueSegments();', self.html)
        self.assertIn("out.push({dest: rel, paths: []});", self.html)
        self.assertIn("out.push({dest: parentDest, paths: [node.path]});", self.html)
        self.assertIn('syncQueueTreeWithSelection();', self.html)
        self.assertNotIn('usedGroups', self.html)

    def test_the_queue_has_no_written_explanation(self):
        # The list explains itself; the paragraph above it cost a row of space.
        self.assertNotIn('order-hint', self.html)
        self.assertNotIn('القائمة هي ترتيب النسخ', self.html)

    def test_touch_drag_is_a_long_press_not_an_html5_drag(self):
        # HTML5 drag & drop never fires on a touch screen, and the phone is the
        # target device: a 260ms press lifts the row, an >8px move scrolls.
        self.assertIn("selectedListEl.addEventListener('pointerdown'", self.html)
        self.assertIn('setTimeout(startQueueTouchDrag, 260)', self.html)
        self.assertIn('if (Math.abs(e.clientX - queuePress.startX) > 8 ||', self.html)
        self.assertIn("document.body.classList.add('queue-dragging')", self.html)

    def test_a_created_folder_rename_is_a_single_segment(self):
        # The name of a created folder is one FAT segment, validated before the
        # copy so a bad name cannot reach the destination.
        self.assertIn('function groupSegmentError(seg)', self.html)
        self.assertIn('GROUP_SEG_MAX', self.html)
        self.assertIn('function groupSiblingNameError(name, node)', self.html)
        self.assertIn('function commitGroupRename()', self.html)

    def test_copy_request_sends_the_plan_order_never_a_resort(self):
        # `segments` is built by walking the tree in the order shown; nothing
        # re-sorts roots, so the queue on the card is the queue on screen.
        self.assertNotIn('inCopyOrder', self.html)
        self.assertNotIn('usedGroups', self.html)
        self.assertIn('(function walk(nodes, parentDest) {', self.html)
        self.assertIn('})(queueTree, \'\');', self.html)

    def test_sort_options_are_short_enough_to_match_the_button(self):
        # «التاريخ (الأحدث أولاً)» made the select twice as long as the button
        # beside it; the row label already says the list is sorted by date.
        self.assertNotIn('التاريخ (الأحدث أولاً)', self.html)
        self.assertNotIn('التاريخ (الأقدم أولاً)', self.html)
        self.assertIn('width:76px; max-width:24vw;', self.html)

    def test_page_offers_the_resume_button_and_request(self):
        self.assertIn('id="resumeCopyBtn"', self.html)
        self.assertIn('function resumeCopy()', self.html)
        self.assertIn('resume: true', self.html)


class TransferRouteTests(unittest.TestCase):
    def test_main_page_loads_the_tree_queue_and_bulk_assignment_controls(self):
        client = project.app.test_client()
        page = client.get('/')
        self.assertEqual(page.status_code, 200)
        html = page.get_data(as_text=True)
        self.assertIn('SDMP3GroupOps', html)
        self.assertIn('v{}'.format(project.get_app_version()), html)
        self.assertNotIn('groupParentModal', html)
        self.assertIn('data-bulk-act', html)
        self.assertIn('bulk-item-check', html)
        self.assertIn('function queueTreeFromLegacy(paths, groups)', html)
        self.assertIn('function queueNodeRow(node, depth, orderPos)', html)
        self.assertIn('function queueSegments()', html)
        self.assertIn("browseToggle.innerHTML = spriteIcon('ico-chevron-right');", html)
        self.assertIn("browseToggle.setAttribute('aria-expanded'", html)
        self.assertIn('selectedBrowseExpanded', html)
        self.assertIn('renderSelectedBrowseBranch', html)
        move_function = html.split('function movePathsToNode(paths, containerNode) {', 1)[1].split(
            'function assignPathsToGroup', 1)[0]
        self.assertIn('bulkSelectedPaths.clear()', move_function)
        self.assertNotIn('selectedPaths.clear()', move_function)
        helper = client.get('/static/sdmp3_group_ops.js')
        self.assertEqual(helper.status_code, 200)
        helper.close()

    def test_transfer_route_accepts_ordered_segments_with_an_empty_created_folder(self):
        with tempfile.TemporaryDirectory() as tempdir:
            source = os.path.join(tempdir, 'source')
            destination = os.path.join(tempdir, 'destination')
            os.makedirs(source)
            os.makedirs(destination)
            project.reset_state()
            try:
                with mock.patch.object(project, 'check_destination', return_value=None), \
                        mock.patch.object(project.threading, 'Thread') as thread_factory, \
                        mock.patch.object(project, 'ACTIVE_THREAD', None):
                    response = project.app.test_client().post('/transfer/start', json={
                        'paths': [source],
                        'dest': destination,
                        'segments': [
                            {'dest': 'A', 'paths': []},
                            {'dest': 'A', 'paths': [source]},
                        ],
                        'verify': False,
                    })

                self.assertEqual(response.status_code, 200)
                self.assertTrue(response.get_json()['success'])
                self.assertEqual(
                    thread_factory.call_args.kwargs['kwargs']['segments'],
                    [('A', []), ('A', [source])])
            finally:
                project.reset_state()

    def test_selected_folder_browse_api_returns_children_for_exclusions(self):
        with tempfile.TemporaryDirectory() as tempdir:
            folder = os.path.join(tempdir, 'selected')
            child_folder = os.path.join(folder, 'album')
            os.makedirs(child_folder)
            with open(os.path.join(folder, 'track.mp3'), 'wb') as output:
                output.write(b'audio')
            with open(os.path.join(child_folder, 'inside.mp3'), 'wb') as output:
                output.write(b'audio')

            response = project.app.test_client().get(
                '/api/items', query_string={'path': folder, 'sort': 'name'})

        self.assertEqual(response.status_code, 200)
        items = response.get_json()['items']
        self.assertEqual({item['name'] for item in items}, {'album', 'track.mp3'})
        self.assertEqual(
            {item['name']: item['is_dir'] for item in items},
            {'album': True, 'track.mp3': False},
        )

    def test_transfer_route_preserves_nested_copy_group_paths(self):
        with tempfile.TemporaryDirectory() as tempdir:
            source = os.path.join(tempdir, 'source')
            destination = os.path.join(tempdir, 'destination')
            os.makedirs(source)
            os.makedirs(destination)
            project.reset_state()
            try:
                with mock.patch.object(project, 'check_destination', return_value=None), \
                        mock.patch.object(project.threading, 'Thread') as thread_factory, \
                        mock.patch.object(project, 'ACTIVE_THREAD', None):
                    response = project.app.test_client().post('/transfer/start', json={
                        'paths': [source],
                        'dest': destination,
                        'groups': [{'name': 'المادة/الدرس', 'paths': [source]}],
                        'verify': False,
                    })

                self.assertEqual(response.status_code, 200)
                self.assertTrue(response.get_json()['success'])
                args = thread_factory.call_args.kwargs['args']
                self.assertEqual(args[3], [('المادة/الدرس', [source])])
            finally:
                project.reset_state()

    def test_transfer_route_keeps_group_member_order(self):
        # The selected-items window lets the arrows order the roots *inside* a
        # copy folder; that array is the copy order, so the route must hand the
        # worker exactly that sequence instead of re-sorting it.
        with tempfile.TemporaryDirectory() as tempdir:
            first = os.path.join(tempdir, 'first')
            second = os.path.join(tempdir, 'second')
            destination = os.path.join(tempdir, 'destination')
            os.makedirs(first)
            os.makedirs(second)
            os.makedirs(destination)
            project.reset_state()
            try:
                with mock.patch.object(project, 'check_destination', return_value=None), \
                        mock.patch.object(project.threading, 'Thread') as thread_factory, \
                        mock.patch.object(project, 'ACTIVE_THREAD', None):
                    response = project.app.test_client().post('/transfer/start', json={
                        'paths': [first, second],
                        'dest': destination,
                        'groups': [{'name': 'مجلد', 'paths': [second, first]}],
                        'verify': False,
                    })

                self.assertEqual(response.status_code, 200)
                self.assertTrue(response.get_json()['success'])
                args = thread_factory.call_args.kwargs['args']
                self.assertEqual(args[3], [('مجلد', [second, first])])
            finally:
                project.reset_state()

    def test_transfer_start_forwards_resume_to_the_worker(self):
        with tempfile.TemporaryDirectory() as tempdir:
            source = os.path.join(tempdir, 'source')
            destination = os.path.join(tempdir, 'destination')
            os.makedirs(source)
            os.makedirs(destination)
            with open(os.path.join(source, 'track.mp3'), 'wb') as fh:
                fh.write(b'audio')
            project.reset_state()
            try:
                with mock.patch.object(project, 'check_destination', return_value=None), \
                        mock.patch.object(project.threading, 'Thread') as thread_factory, \
                        mock.patch.object(project, 'ACTIVE_THREAD', None):
                    response = project.app.test_client().post('/transfer/start', json={
                        'paths': [source],
                        'dest': destination,
                        'verify': True,
                        'resume': True,
                    })

                self.assertEqual(response.status_code, 200)
                self.assertTrue(response.get_json()['success'])
                args = thread_factory.call_args.kwargs['args']
                self.assertTrue(args[-1])
            finally:
                project.reset_state()

    def test_zip_only_transfer_starts_the_worker_without_extracting_in_the_request(self):
        with tempfile.TemporaryDirectory() as tempdir:
            source = os.path.join(tempdir, 'source')
            destination = os.path.join(tempdir, 'destination')
            os.makedirs(source)
            os.makedirs(destination)
            zip_path = os.path.join(source, 'album.zip')
            with zipfile.ZipFile(zip_path, 'w') as zf:
                zf.writestr('track.mp3', b'audio')
            project.reset_state()
            try:
                with mock.patch.object(project, 'check_destination', return_value=None), \
                        mock.patch.object(project.threading, 'Thread') as thread_factory, \
                        mock.patch.object(project, 'ACTIVE_THREAD', None):
                    response = project.app.test_client().post('/transfer/start', json={
                        'paths': [zip_path],
                        'dest': destination,
                        'verify': False,
                    })

                body = response.get_json()
                self.assertEqual(response.status_code, 200)
                self.assertTrue(body['success'])
                # The request must not unpack anything: a big archive over a slow
                # card has to run in the worker, with progress and cancel.
                self.assertFalse(os.path.exists(os.path.join(destination, 'album')))
                args = thread_factory.call_args.kwargs['args']
                self.assertEqual(args[0], [zip_path])
                thread_factory.return_value.start.assert_called_once()
            finally:
                project.reset_state()

    def test_existing_archive_folder_asks_before_merging(self):
        with tempfile.TemporaryDirectory() as tempdir:
            source = os.path.join(tempdir, 'source')
            destination = os.path.join(tempdir, 'destination')
            os.makedirs(source)
            os.makedirs(os.path.join(destination, 'album'))
            zip_path = os.path.join(source, 'album.zip')
            with zipfile.ZipFile(zip_path, 'w') as zf:
                zf.writestr('track.mp3', b'audio')
            project.reset_state()
            try:
                with mock.patch.object(project, 'check_destination', return_value=None), \
                        mock.patch.object(project.threading, 'Thread') as thread_factory, \
                        mock.patch.object(project, 'ACTIVE_THREAD', None):
                    response = project.app.test_client().post('/transfer/start', json={
                        'paths': [zip_path], 'dest': destination, 'verify': False})

                body = response.get_json()
                self.assertTrue(body['needs_extract_confirm'])
                self.assertEqual(body['folders'], ['album'])
                thread_factory.assert_not_called()

                # Confirmed: the worker is now started and still does the writing.
                with mock.patch.object(project, 'check_destination', return_value=None), \
                        mock.patch.object(project.threading, 'Thread') as thread_factory2, \
                        mock.patch.object(project, 'ACTIVE_THREAD', None):
                    response = project.app.test_client().post('/transfer/start', json={
                        'paths': [zip_path], 'dest': destination,
                        'verify': False, 'confirm_extract': True})
                self.assertTrue(response.get_json()['success'])
                thread_factory2.return_value.start.assert_called_once()
            finally:
                project.reset_state()

    def test_two_archives_with_the_same_name_are_refused(self):
        with tempfile.TemporaryDirectory() as tempdir:
            first = os.path.join(tempdir, 'a')
            second = os.path.join(tempdir, 'b')
            destination = os.path.join(tempdir, 'destination')
            for folder in (first, second, destination):
                os.makedirs(folder)
            for folder in (first, second):
                with zipfile.ZipFile(os.path.join(folder, 'album.zip'), 'w') as zf:
                    zf.writestr('track.mp3', b'audio')
            project.reset_state()
            try:
                with mock.patch.object(project, 'check_destination', return_value=None), \
                        mock.patch.object(project.threading, 'Thread') as thread_factory, \
                        mock.patch.object(project, 'ACTIVE_THREAD', None):
                    response = project.app.test_client().post('/transfer/start', json={
                        'paths': [os.path.join(first, 'album.zip'),
                                  os.path.join(second, 'album.zip')],
                        'dest': destination, 'verify': False})

                body = response.get_json()
                self.assertNotIn('success', body)
                self.assertIn('أرشيفان بنفس الاسم', body['error'])
                thread_factory.assert_not_called()
            finally:
                project.reset_state()

    def test_archive_inside_the_destination_folder_is_not_a_self_copy(self):
        # The user picked a zip that already sits on the destination: it must
        # unpack into `album/`, not be refused as "destination is the source".
        with tempfile.TemporaryDirectory() as tempdir:
            destination = os.path.join(tempdir, 'destination')
            os.makedirs(destination)
            zip_path = os.path.join(destination, 'album.zip')
            with zipfile.ZipFile(zip_path, 'w') as zf:
                zf.writestr('track.mp3', b'audio')
            project.reset_state()
            try:
                with mock.patch.object(project, 'check_destination', return_value=None), \
                        mock.patch.object(project.threading, 'Thread') as thread_factory, \
                        mock.patch.object(project, 'ACTIVE_THREAD', None):
                    response = project.app.test_client().post('/transfer/start', json={
                        'paths': [zip_path], 'dest': destination, 'verify': False})

                body = response.get_json()
                self.assertTrue(body.get('success'), body)
                thread_factory.return_value.start.assert_called_once()
            finally:
                project.reset_state()

    def test_folder_named_like_an_archive_keeps_the_self_copy_check(self):
        # A directory called `x.zip` is copied as a folder. Choosing its parent
        # as the destination would copy it onto itself, so it must be refused
        # exactly like any other folder.
        with tempfile.TemporaryDirectory() as tempdir:
            folder = os.path.join(tempdir, 'box.zip')
            os.makedirs(folder)
            with open(os.path.join(folder, 'track.mp3'), 'wb') as fh:
                fh.write(b'audio')
            project.reset_state()
            try:
                with mock.patch.object(project, 'check_destination', return_value=None), \
                        mock.patch.object(project.threading, 'Thread') as thread_factory, \
                        mock.patch.object(project, 'ACTIVE_THREAD', None):
                    response = project.app.test_client().post('/transfer/start', json={
                        'paths': [folder], 'dest': tempdir, 'verify': False})

                body = response.get_json()
                self.assertIn('الوجهة هي مجلد المصدر نفسه', body['error'])
                thread_factory.assert_not_called()
            finally:
                project.reset_state()

    def test_content_verification_flag_reaches_worker_and_enables_verification(self):
        with tempfile.TemporaryDirectory() as tempdir:
            source = os.path.join(tempdir, 'source')
            destination = os.path.join(tempdir, 'destination')
            os.makedirs(source)
            os.makedirs(destination)
            project.reset_state()
            try:
                with mock.patch.object(project, 'check_destination', return_value=None), \
                        mock.patch.object(project.threading, 'Thread') as thread_factory, \
                        mock.patch.object(project, 'ACTIVE_THREAD', None):
                    response = project.app.test_client().post('/transfer/start', json={
                        'paths': [source],
                        'dest': destination,
                        'verify': False,
                        'verify_content': True,
                    })

                self.assertEqual(response.status_code, 200)
                self.assertTrue(response.get_json()['success'])
                args = thread_factory.call_args.kwargs['args']
                self.assertEqual(args[4:6], (True, True))
                snapshot = project.get_state_snapshot()
                self.assertEqual(snapshot['verify_mode'], 'content')
                self.assertTrue(snapshot['verify_content'])
            finally:
                project.reset_state()


class CliProcessIdentityTests(unittest.TestCase):
    def test_stale_pid_file_does_not_match_a_reused_pid(self):
        with tempfile.TemporaryDirectory() as tempdir:
            proc_root = os.path.join(tempdir, 'proc')
            state_file = os.path.join(tempdir, 'instance.json')
            pid_dir = os.path.join(proc_root, '12345')
            os.makedirs(pid_dir)
            with open(state_file, 'w', encoding='utf-8') as fh:
                fh.write('{"pid":12345,"port":5050,"host":"0.0.0.0"}')
            with open(os.path.join(pid_dir, 'cmdline'), 'wb') as fh:
                fh.write(b'/usr/bin/python\0/other/program.py\0')

            with mock.patch.object(sdmp3_cli, 'PROC_ROOT', proc_root):
                with mock.patch.object(sdmp3_cli, 'STATE_FILE', state_file):
                    with mock.patch.object(sdmp3_cli, 'APP_PY', '/opt/sdmp3/project.py'):
                        with mock.patch.object(sdmp3_cli, 'pid_alive', return_value=True):
                            self.assertIsNone(sdmp3_cli.read_instance())

    def test_live_sdmp3_pid_file_is_accepted(self):
        with tempfile.TemporaryDirectory() as tempdir:
            proc_root = os.path.join(tempdir, 'proc')
            state_file = os.path.join(tempdir, 'instance.json')
            pid_dir = os.path.join(proc_root, '54321')
            os.makedirs(pid_dir)
            with open(state_file, 'w', encoding='utf-8') as fh:
                fh.write('{"pid":54321,"port":5050,"host":"0.0.0.0"}')
            with open(os.path.join(pid_dir, 'cmdline'), 'wb') as fh:
                fh.write(b'/usr/bin/python\0/opt/sdmp3/project.py\0')

            with mock.patch.object(sdmp3_cli, 'PROC_ROOT', proc_root):
                with mock.patch.object(sdmp3_cli, 'STATE_FILE', state_file):
                    with mock.patch.object(sdmp3_cli, 'APP_PY', '/opt/sdmp3/project.py'):
                        with mock.patch.object(sdmp3_cli, 'pid_alive', return_value=True):
                            instance = sdmp3_cli.read_instance()

        self.assertEqual(instance['pid'], 54321)


class AppVersionTests(unittest.TestCase):
    def test_version_is_major_minor_and_matches_app_and_cli(self):
        version_path = os.path.join(os.path.dirname(project.__file__), 'VERSION')
        with open(version_path, encoding='utf-8') as handle:
            file_version = handle.read().strip()

        self.assertEqual(validate_version(file_version), file_version)
        self.assertEqual(project.get_app_version(), file_version)
        self.assertEqual(sdmp3_cli.app_version(), file_version)

        client = project.app.test_client()
        page = client.get('/')
        self.assertEqual(page.status_code, 200)
        self.assertIn('v{}'.format(file_version), page.get_data(as_text=True))
        system = client.get('/api/system')
        self.assertEqual(system.status_code, 200)
        self.assertEqual(system.get_json()['version'], file_version)

    def test_version_validator_rejects_three_part_and_malformed_values(self):
        for invalid in ('3', '3.0.1', '3.1.0', 'v3.0', '3.x', '', ' 3.0.1 '):
            with self.subTest(version=invalid):
                with self.assertRaises(ValueError):
                    validate_version(invalid)

    def test_app_and_cli_reject_invalid_version_files(self):
        with mock.patch('builtins.open', mock.mock_open(read_data='3.0.1')):
            with self.assertRaisesRegex(ValueError, 'major.minor'):
                project._read_app_version()
        with mock.patch('builtins.open', mock.mock_open(read_data='3.0.1')):
            with self.assertRaisesRegex(ValueError, 'major.minor'):
                sdmp3_cli.app_version()

    def test_running_app_version_does_not_change_when_version_file_is_replaced(self):
        running_version = project.get_app_version()
        with mock.patch('builtins.open', mock.mock_open(read_data='99.99')):
            self.assertEqual(project.get_app_version(), running_version)


class CopyGroupValidationTests(unittest.TestCase):
    def test_non_string_group_name_is_a_validation_error_not_an_exception(self):
        groups, error = sdmp3_groups.prepare_copy_groups(
            [{'name': 123, 'paths': ['/sdcard/a.mp3']}], ['/sdcard/a.mp3'])
        self.assertEqual(groups, [])
        self.assertTrue(error)

    def test_valid_group_still_prepares(self):
        groups, error = sdmp3_groups.prepare_copy_groups(
            [{'name': 'دروس', 'paths': ['/sdcard/a.mp3']}], ['/sdcard/a.mp3'])
        self.assertEqual(error, None)
        self.assertEqual(groups, [('دروس', ['/sdcard/a.mp3'])])


class ResumeCopyTests(unittest.TestCase):
    """A resume re-plans safely, skips only verified-size files, and verifies all."""

    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.root = os.path.join(self.tempdir.name, 'source')
        self.dest = os.path.join(self.tempdir.name, 'destination')
        self.folder = os.path.join(self.root, 'album')
        os.makedirs(self.folder)
        os.makedirs(self.dest)
        self.first = os.path.join(self.folder, '01 First.mp3')
        self.second = os.path.join(self.folder, '02 Second.mp3')
        with open(self.first, 'wb') as fh:
            fh.write(b'A' * 24)
        with open(self.second, 'wb') as fh:
            fh.write(b'B' * 16)
        self.first_out = os.path.join(self.dest, 'album', '01 First.mp3')
        self.second_out = os.path.join(self.dest, 'album', '02 Second.mp3')
        project.reset_state()

    def tearDown(self):
        project.reset_state()
        self.tempdir.cleanup()

    def test_resume_rechecks_content_before_skipping_a_same_size_file(self):
        os.makedirs(os.path.dirname(self.first_out))
        with open(self.first_out, 'wb') as fh:
            fh.write(b'X' * 24)  # same size, wrong bytes

        with mock.patch.object(project, 'has_enough_space', return_value=True), \
                mock.patch.object(project, 'acquire_wakelock'), \
                mock.patch.object(project, 'release_wakelock'), \
                mock.patch.object(project, 'invalidate_cache_for_path'), \
                mock.patch.object(project, 'flush_destination', return_value=''), \
                mock.patch.object(project, 'copy_file_sequential',
                                  wraps=project.copy_file_sequential) as copy_spy:
            project.copy_thread_task(
                [self.folder], self.dest, verify=True, verify_content=True,
                resume=True)
            snapshot = project.get_state_snapshot()

        self.assertEqual(snapshot['status'], 'done', snapshot)
        self.assertEqual(snapshot['verified'], 2, snapshot)
        self.assertEqual(snapshot['verify_failed'], [], snapshot)
        self.assertEqual(copy_spy.call_count, 2, copy_spy.call_args_list)
        self.assertEqual(copy_spy.call_args_list[0].args[0], self.first)
        with open(self.first_out, 'rb') as fh:
            self.assertEqual(fh.read(), b'A' * 24)

    def test_resume_skips_completed_size_and_still_verifies_every_file(self):
        os.makedirs(os.path.dirname(self.first_out))
        with open(self.first_out, 'wb') as fh:
            fh.write(b'A' * 24)

        with mock.patch.object(project, 'has_enough_space', return_value=True), \
                mock.patch.object(project, 'acquire_wakelock'), \
                mock.patch.object(project, 'release_wakelock'), \
                mock.patch.object(project, 'invalidate_cache_for_path'), \
                mock.patch.object(project, 'flush_destination', return_value=''), \
                mock.patch.object(project, 'copy_file_sequential',
                                  wraps=project.copy_file_sequential) as copy_spy:
            project.copy_thread_task(
                [self.folder], self.dest, verify=True, verify_content=False,
                resume=True)
            snapshot = project.get_state_snapshot()

        self.assertEqual(snapshot['status'], 'done', snapshot)
        self.assertEqual(snapshot['copied'], 2, snapshot)
        self.assertEqual(snapshot['verify_total'], 2, snapshot)
        self.assertEqual(snapshot['verified'], 2, snapshot)
        self.assertEqual(snapshot['verify_failed'], [], snapshot)
        self.assertEqual(snapshot['failed'], 0, snapshot)
        self.assertEqual(snapshot['copied_bytes'], 16, snapshot)
        self.assertEqual(copy_spy.call_count, 1, copy_spy.call_args_list)
        self.assertEqual(copy_spy.call_args_list[0].args[0], self.second)
        self.assertEqual(copy_spy.call_args_list[0].args[1], self.second_out)
        with open(self.first_out, 'rb') as fh:
            self.assertEqual(fh.read(), b'A' * 24)
        with open(self.second_out, 'rb') as fh:
            self.assertEqual(fh.read(), b'B' * 16)


    def test_resume_forces_verification_even_when_request_disables_it(self):
        os.makedirs(os.path.dirname(self.first_out))
        with open(self.first_out, 'wb') as fh:
            fh.write(b'A' * 24)
        with mock.patch.object(project, 'has_enough_space', return_value=True), \
                mock.patch.object(project, 'acquire_wakelock'), \
                mock.patch.object(project, 'release_wakelock'), \
                mock.patch.object(project, 'invalidate_cache_for_path'), \
                mock.patch.object(project, 'flush_destination', return_value=''):
            project.copy_thread_task(
                [self.folder], self.dest, verify=False, verify_content=False,
                resume=True)
            snapshot = project.get_state_snapshot()
        self.assertEqual(snapshot['status'], 'done', snapshot)
        self.assertEqual(snapshot['verify_total'], 2, snapshot)
        self.assertEqual(snapshot['verified'], 2, snapshot)
        self.assertEqual(snapshot['verify_failed'], [], snapshot)

    def test_auto_spoof_spoofs_only_copied_tree_not_unrelated_destination(self):
        import datetime
        unrelated = os.path.join(self.dest, 'already-there.mp3')
        with open(unrelated, 'wb') as fh:
            fh.write(b'keep me')
        old = 1430000000
        os.utime(unrelated, (old, old))
        before = os.stat(unrelated)
        previous = project.APP_SETTINGS.get('auto_spoof')
        project.APP_SETTINGS['auto_spoof'] = True
        try:
            with mock.patch.object(project, 'has_enough_space', return_value=True), \
                    mock.patch.object(project, 'acquire_wakelock'), \
                    mock.patch.object(project, 'release_wakelock'), \
                    mock.patch.object(project, 'invalidate_cache_for_path'), \
                    mock.patch.object(project, 'flush_destination', return_value=''):
                project.copy_thread_task([self.folder], self.dest, verify=True)
                snapshot = project.get_state_snapshot()
        finally:
            if previous is None:
                project.APP_SETTINGS.pop('auto_spoof', None)
            else:
                project.APP_SETTINGS['auto_spoof'] = previous
        self.assertEqual(snapshot['status'], 'done', snapshot)
        self.assertEqual(snapshot['spoof_error'], '', snapshot)
        self.assertEqual(snapshot['spoof_total'], 3, snapshot)
        self.assertEqual(snapshot['spoof_done'], 3, snapshot)
        lo = int(datetime.datetime(2020, 1, 1).timestamp())
        hi = int(datetime.datetime(2022, 12, 31, 23, 59, 59).timestamp())
        for path in (self.first_out, self.second_out,
                     os.path.dirname(self.first_out)):
            stamp = os.stat(path).st_mtime
            self.assertTrue(lo <= int(stamp) <= hi, (path, stamp))
        after = os.stat(unrelated)
        self.assertEqual(after.st_atime_ns, before.st_atime_ns)
        self.assertEqual(after.st_mtime_ns, before.st_mtime_ns)


class NaturalSortKeyTests(unittest.TestCase):
    """Superscript digits (³, ²) are isdigit() but not parseable by int()."""

    def test_superscript_digits_do_not_raise(self):
        self.assertEqual(project.natural_sort_key('شرح 10³'), ['شرح ', 10, '³'])

    def test_numbers_still_sort_naturally(self):
        names = ['10', '2', '1']
        self.assertEqual(sorted(names, key=project.natural_sort_key),
                         ['1', '2', '10'])

    def test_copy_plans_a_folder_name_with_a_superscript_digit(self):
        with tempfile.TemporaryDirectory() as tempdir:
            source = os.path.join(tempdir, 'مصدر')
            folder = os.path.join(source, 'درجة 10³')
            destination = os.path.join(tempdir, 'destination')
            os.makedirs(folder)
            os.makedirs(destination)
            track = os.path.join(folder, '01 درس.mp3')
            with open(track, 'wb') as fh:
                fh.write(b'audio')
            project.reset_state()
            try:
                with mock.patch.object(project, 'has_enough_space', return_value=True), \
                        mock.patch.object(project, 'acquire_wakelock'), \
                        mock.patch.object(project, 'release_wakelock'), \
                        mock.patch.object(project, 'invalidate_cache_for_path'):
                    project.copy_thread_task([source], destination, verify=True)
                    snapshot = project.get_state_snapshot()
            finally:
                project.reset_state()

            self.assertEqual(snapshot['status'], 'done', snapshot)
            self.assertEqual(snapshot['copied'], 1, snapshot)
            out = os.path.join(destination, 'مصدر', 'درجة 10³', '01 درس.mp3')
            with open(out, 'rb') as fh:
                self.assertEqual(fh.read(), b'audio')


class CopyRootOrderTests(unittest.TestCase):
    """The selected-items list is the queue: its folder order wins."""

    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.dest = os.path.join(self.tempdir.name, 'destination')
        os.makedirs(self.dest)
        # Deliberately reverse-alphabetical selection: the old planner sorted
        # roots with natural_sort_key, so A used to be copied before B.
        self.b = os.path.join(self.tempdir.name, 'B')
        self.a = os.path.join(self.tempdir.name, 'A')
        for folder in (self.b, self.a):
            os.makedirs(folder)
            for name in ('2.mp3', '10.mp3'):
                with open(os.path.join(folder, name), 'wb') as fh:
                    fh.write(name.encode())
        project.reset_state()

    def tearDown(self):
        project.reset_state()
        self.tempdir.cleanup()

    def test_plan_follows_the_given_root_order_and_keeps_natural_sort_inside(self):
        tasks, files, _bytes, skipped = project.plan_transfer([self.b, self.a], self.dest)

        self.assertEqual(skipped, [])
        self.assertEqual(files, 4)
        dirs = [src for src, _dst, kind in tasks if kind == 'dir']
        self.assertEqual(dirs, [self.b, self.a])
        written = [os.path.basename(src) for src, _dst, kind in tasks if kind == 'file']
        # Reading order inside a folder is still 2 then 10 (natural, not 10 first).
        self.assertEqual(written, ['2.mp3', '10.mp3', '2.mp3', '10.mp3'])

    def test_worker_copies_the_roots_in_the_given_order(self):
        with mock.patch.object(project, 'has_enough_space', return_value=True), \
                mock.patch.object(project, 'acquire_wakelock'), \
                mock.patch.object(project, 'release_wakelock'), \
                mock.patch.object(project, 'invalidate_cache_for_path'), \
                mock.patch.object(project, 'flush_destination', return_value=''), \
                mock.patch.object(project, 'copy_file_sequential',
                                  wraps=project.copy_file_sequential) as copy_spy:
            project.copy_thread_task([self.b, self.a], self.dest, verify=True)
            snapshot = project.get_state_snapshot()

        self.assertEqual(snapshot['status'], 'done', snapshot)
        self.assertEqual(snapshot['copied'], 4, snapshot)
        self.assertEqual(snapshot['verify_failed'], [], snapshot)
        self.assertEqual([call.args[0] for call in copy_spy.call_args_list], [
            os.path.join(self.b, '2.mp3'),
            os.path.join(self.b, '10.mp3'),
            os.path.join(self.a, '2.mp3'),
            os.path.join(self.a, '10.mp3'),
        ])

    def test_group_segments_copy_in_the_order_they_are_sent(self):
        # Copy folders are segments: the worker walks them in list order, so the
        # arrows in «مجلدات النسخ» decide which folder is written first.
        other = os.path.join(self.tempdir.name, 'Other')
        os.makedirs(other)
        with open(os.path.join(other, 'x.mp3'), 'wb') as fh:
            fh.write(b'x')

        with mock.patch.object(project, 'has_enough_space', return_value=True), \
                mock.patch.object(project, 'acquire_wakelock'), \
                mock.patch.object(project, 'release_wakelock'), \
                mock.patch.object(project, 'invalidate_cache_for_path'), \
                mock.patch.object(project, 'flush_destination', return_value=''), \
                mock.patch.object(project, 'copy_file_sequential',
                                  wraps=project.copy_file_sequential) as copy_spy:
            project.copy_thread_task([self.a, self.b, other], self.dest, verify=True,
                                     groups=[('ثاني', [other]), ('أول', [self.a])])
            snapshot = project.get_state_snapshot()

        self.assertEqual(snapshot['status'], 'done', snapshot)
        # «ثاني» was sent first even though «أول» sorts before it.
        self.assertEqual([call.args[1] for call in copy_spy.call_args_list], [
            os.path.join(self.dest, 'ثاني', 'Other', 'x.mp3'),
            os.path.join(self.dest, 'أول', 'A', '2.mp3'),
            os.path.join(self.dest, 'أول', 'A', '10.mp3'),
            os.path.join(self.dest, 'B', '2.mp3'),
            os.path.join(self.dest, 'B', '10.mp3'),
        ])

    def test_a_selected_archive_is_ordered_like_a_folder(self):
        archive = os.path.join(self.tempdir.name, 'pack.zip')
        with zipfile.ZipFile(archive, 'w') as zf:
            zf.writestr('inside.mp3', b'x')

        tasks, _files, _bytes, skipped = project.plan_transfer([archive, self.a], self.dest)
        self.assertEqual(skipped, [])
        self.assertEqual([(os.path.basename(dst), kind) for _src, dst, kind in tasks[:3]],
                         [('pack', 'dir'), ('pack', 'zip'), ('A', 'dir')])

        tasks, _files, _bytes, _skipped = project.plan_transfer([self.a, archive], self.dest)
        self.assertEqual([(os.path.basename(dst), kind) for _src, dst, kind in tasks[:3]],
                         [('A', 'dir'), ('2.mp3', 'file'), ('10.mp3', 'file')])

    def test_a_group_segment_keeps_the_same_order(self):
        tasks, _files, _bytes, _skipped = project.plan_transfer([self.b, self.a], self.dest)
        self.assertEqual([src for src, _dst, kind in tasks if kind == 'dir'],
                         [self.b, self.a])

        # The worker plans a group as its own segment; its paths arrive in list
        # order, so the folder order survives inside a copy folder too.
        with mock.patch.object(project, 'has_enough_space', return_value=True), \
                mock.patch.object(project, 'acquire_wakelock'), \
                mock.patch.object(project, 'release_wakelock'), \
                mock.patch.object(project, 'invalidate_cache_for_path'), \
                mock.patch.object(project, 'flush_destination', return_value=''), \
                mock.patch.object(project, 'copy_file_sequential',
                                  wraps=project.copy_file_sequential) as copy_spy:
            project.copy_thread_task([self.b, self.a], self.dest, verify=True,
                                     groups=[('ضم', [self.b, self.a])])
            snapshot = project.get_state_snapshot()

        self.assertEqual(snapshot['status'], 'done', snapshot)
        self.assertEqual([call.args[1] for call in copy_spy.call_args_list], [
            os.path.join(self.dest, 'ضم', 'B', '2.mp3'),
            os.path.join(self.dest, 'ضم', 'B', '10.mp3'),
            os.path.join(self.dest, 'ضم', 'A', '2.mp3'),
            os.path.join(self.dest, 'ضم', 'A', '10.mp3'),
        ])


class TtsResilienceTests(unittest.TestCase):
    """A long index must never freeze silently at «تم 5 من 7 جزء»."""

    def setUp(self):
        project.reset_state(status='copying', action='tts', start_time=time.time())

    def tearDown(self):
        project.reset_state()

    def test_chunk_timeout_grows_with_text_and_stays_bounded(self):
        short = project.chunk_timeout('')
        long_chunk = project.chunk_timeout('x' * 3000)
        huge = project.chunk_timeout('x' * 200000)
        self.assertGreaterEqual(short, project.TTS_CHUNK_TIMEOUT_MIN)
        self.assertGreater(long_chunk, short)
        self.assertLessEqual(huge, project.TTS_CHUNK_TIMEOUT_MAX)

    def test_network_call_is_bounded_by_a_deadline(self):
        # The fake transport accepts the connection and then never answers,
        # which is exactly what a dropped Edge socket looks like.
        calls = []

        class NeverAnswers:
            def __init__(self, *args, **kwargs):
                calls.append(args)

            async def save(self, path):
                await __import__('asyncio').sleep(30)

        fake = type('FakeEdge', (), {'Communicate': NeverAnswers})
        with mock.patch.object(project, 'edge_tts', fake):
            started = time.time()
            with self.assertRaises(Exception):
                project.synthesize_chunk_mp3('نص', 'ar-EG-SalmaNeural', '+0%',
                                             os.path.join(project.TTS_CACHE_DIR, 'chunk_x.mp3'),
                                             timeout=0.2)
            self.assertLess(time.time() - started, 5)
        self.assertEqual(len(calls), 1)

    def test_a_stalled_chunk_ends_the_run_with_a_named_error(self):
        release = threading.Event()

        def stalled(text, voice, rate, path, attempts=None):
            release.wait(30)
            raise RuntimeError('مهلة')

        worker = threading.Thread(
            target=project.tts_thread_task,
            args=('نص طويل بعض الشيء لتقسيمه إلى أجزاء', 'ar-EG-SalmaNeural', '+0%',
                  'JOC_Test.mp3', 6),
            daemon=True)
        with mock.patch.object(project, 'EDGE_TTS_AVAILABLE', True), \
                mock.patch.object(project, 'WAKELOCK_ENABLED', False), \
                mock.patch.object(project, 'synthesize_chunk_with_retry', stalled), \
                mock.patch.object(project, 'chunk_timeout', lambda text: 0.05), \
                mock.patch.object(project, 'TTS_CHUNK_GRACE', 0.2):
            started = time.time()
            worker.start()
            worker.join(15)
            elapsed = time.time() - started
            release.set()
        snapshot = project.get_state_snapshot()
        self.assertFalse(worker.is_alive(), 'the TTS worker stayed blocked forever')
        self.assertLess(elapsed, 10)
        self.assertEqual(snapshot['status'], 'error', snapshot)
        self.assertIn('الجزء', snapshot['log'])
        self.assertIn('تعذر إنشاء الفهرس الصوتي', snapshot['file'])
        self.assertTrue(snapshot['time_taken'])

    def test_cancel_lands_while_a_chunk_is_waiting(self):
        release = threading.Event()
        entered = threading.Event()

        def stalled(text, voice, rate, path, attempts=None):
            entered.set()
            release.wait(30)
            raise RuntimeError('مهلة')

        worker = threading.Thread(
            target=project.tts_thread_task,
            args=('نص طويل بعض الشيء لتقسيمه إلى أجزاء', 'ar-EG-SalmaNeural', '+0%',
                  'JOC_Test.mp3', 6),
            daemon=True)
        with mock.patch.object(project, 'EDGE_TTS_AVAILABLE', True), \
                mock.patch.object(project, 'WAKELOCK_ENABLED', False), \
                mock.patch.object(project, 'synthesize_chunk_with_retry', stalled):
            worker.start()
            self.assertTrue(entered.wait(5), 'the worker never reached the network call')
            project.set_state(cancel=True)
            worker.join(10)
            alive = worker.is_alive()
            release.set()
        snapshot = project.get_state_snapshot()
        self.assertFalse(alive, 'Cancel did nothing while a chunk was waiting')
        self.assertEqual(snapshot['status'], 'cancelled', snapshot)


class ResumeAfterErrorTests(unittest.TestCase):
    """A real unplug mid-copy, then the real resume request, end to end."""

    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.root = os.path.join(self.tempdir.name, 'source')
        self.music = os.path.join(self.root, 'music')
        self.dest = os.path.join(self.tempdir.name, 'destination')
        os.makedirs(self.music)
        os.makedirs(self.dest)
        self.names = ['01 first.mp3', '02 second.mp3', '03 third.mp3']
        self.payloads = [b'A' * 24, b'B' * 16, b'C' * 8]
        for name, payload in zip(self.names, self.payloads):
            with open(os.path.join(self.music, name), 'wb') as fh:
                fh.write(payload)
        self.out = {name: os.path.join(self.dest, 'music', name)
                    for name in self.names}
        project.reset_state()

    def tearDown(self):
        project.reset_state()
        self.tempdir.cleanup()

    def _start(self, payload):
        with mock.patch.object(project, 'check_destination', return_value=None), \
                mock.patch.object(project, 'acquire_wakelock'), \
                mock.patch.object(project, 'release_wakelock'):
            response = project.app.test_client().post('/transfer/start',
                                                      json=payload)
        body = response.get_json()
        self.assertTrue(body.get('success'), body)
        project.ACTIVE_THREAD.join(30)
        return project.get_state_snapshot()

    def test_unplug_then_resume_rewrites_only_what_is_missing(self):
        real_copy = project.copy_file_sequential

        def unplug_mid_copy(src, dst, cancel_check=None, on_bytes=None):
            if os.path.basename(src) == '02 second.mp3':
                # A yanked USB device leaves the half-written file behind and
                # cannot even unlink it: the error path never runs.
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                with open(dst, 'wb') as fh:
                    fh.write(b'PART')
                raise OSError(errno.ENODEV, 'No such device')
            return real_copy(src, dst, cancel_check=cancel_check,
                             on_bytes=on_bytes)

        payload = {'paths': [self.music], 'dest': self.dest, 'verify': True}
        with mock.patch.object(project, 'copy_file_sequential',
                               side_effect=unplug_mid_copy):
            first = self._start(payload)

        self.assertEqual(first['status'], 'done', first)
        self.assertEqual(first['failed'], 1, first)
        self.assertIn('02 second.mp3', ' '.join(first['errors']))
        self.assertEqual(first['verified'], 2, first)
        with open(self.out['02 second.mp3'], 'rb') as fh:
            self.assertEqual(fh.read(), b'PART')
        before = os.stat(self.out['01 first.mp3'])

        second = self._start(dict(payload, resume=True, confirm_merge=True))

        self.assertEqual(second['status'], 'done', second)
        self.assertEqual(second['failed'], 0, second)
        self.assertEqual(second['verify_total'], 3, second)
        self.assertEqual(second['verified'], 3, second)
        self.assertEqual(second['verify_failed'], [], second)
        # The complete file was not rewritten ...
        after = os.stat(self.out['01 first.mp3'])
        self.assertEqual(after.st_ino, before.st_ino)
        self.assertEqual(after.st_mtime_ns, before.st_mtime_ns)
        # ... and only the one file that was missing was written this run.
        self.assertEqual(second['copied_bytes'], 16, second)
        for name, expected in zip(self.names, self.payloads):
            with open(self.out[name], 'rb') as fh:
                self.assertEqual(fh.read(), expected, name)

        # A second resume changes nothing at all and still verifies everything.
        third = self._start(dict(payload, resume=True, confirm_merge=True))
        self.assertEqual(third['status'], 'done', third)
        self.assertEqual(third['copied_bytes'], 0, third)
        self.assertEqual(third['verified'], 3, third)

    def test_resume_checks_archive_members_without_rewriting_complete_files(self):
        archive = os.path.join(self.root, 'album.zip')
        with zipfile.ZipFile(archive, 'w') as zf:
            zf.writestr('01.mp3', b'Z' * 8)
        payload = {'paths': [archive], 'dest': self.dest, 'verify': True}
        first = self._start(payload)
        self.assertEqual(first['status'], 'done', first)
        extracted = os.path.join(self.dest, 'album', '01.mp3')
        with open(extracted, 'rb') as fh:
            self.assertEqual(fh.read(), b'Z' * 8)

        with mock.patch.object(project, 'extract_zip_to_dest',
                               wraps=project.extract_zip_to_dest) as extract_spy:
            second = self._start(dict(payload, resume=True, confirm_extract=True))

        self.assertEqual(second['status'], 'done', second)
        self.assertEqual(extract_spy.call_count, 1, extract_spy.call_args_list)
        self.assertEqual(second['resumed'], 1)
        self.assertEqual(second['copied_bytes'], 0)
        with open(extracted, 'rb') as fh:
            self.assertEqual(fh.read(), b'Z' * 8)

    def test_resume_with_a_missing_source_reports_an_error_and_writes_nothing(self):
        missing = os.path.join(self.tempdir.name, 'unplugged')
        payload = {'paths': [missing], 'dest': self.dest, 'verify': True,
                   'resume': True}
        snapshot = self._start(payload)
        self.assertEqual(snapshot['status'], 'error', snapshot)
        self.assertTrue(snapshot['file'], snapshot)
        self.assertEqual(os.listdir(self.dest), [])


if __name__ == '__main__':
    unittest.main()
