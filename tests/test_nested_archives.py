"""Nested ZIP extraction, accounting, resume, limits and temporary-file cleanup."""
import io
import os
from pathlib import Path
import tempfile
import unittest
import zipfile
from unittest import mock

import project
import sdmp3_archives


def archive_bytes(members):
    output = io.BytesIO()
    with zipfile.ZipFile(output, 'w', zipfile.ZIP_DEFLATED) as archive:
        for name, contents in members:
            archive.writestr(name, contents)
    return output.getvalue()


class NestedArchiveTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.dest = self.root / 'destination'
        self.dest.mkdir()
        self.source = self.root / 'outer.zip'
        self.deep = archive_bytes([('10.mp3', b'ten'), ('2.mp3', b'two')])
        self.inner = archive_bytes([('Disc.zip', self.deep), ('z.mp3', b'end')])
        self.source.write_bytes(archive_bytes([
            ('Album 10.zip', self.inner),
            ('Album 2.zip', self.deep),
            ('last.mp3', b'last'),
        ]))
        self.relative = [
            'Album 2/2.mp3', 'Album 2/10.mp3',
            'Album 10/Disc/2.mp3', 'Album 10/Disc/10.mp3',
            'Album 10/z.mp3', 'last.mp3',
        ]
        project.reset_state()

    def tearDown(self):
        project.reset_state()
        self.temp.cleanup()

    def run_worker(self, resume=False, verify_content=False):
        payload = {
            'paths': [str(self.source)], 'dest': str(self.dest),
            'segments': [{'dest': 'Organized', 'paths': [str(self.source)]}],
            'verify': True, 'verify_content': verify_content, 'resume': resume,
            'confirm_merge': True, 'confirm_extract': True,
        }
        with mock.patch.object(project, 'check_destination', return_value=None), \
                mock.patch.object(project, 'flush_destination', return_value=''), \
                mock.patch.object(project, 'acquire_wakelock'), \
                mock.patch.object(project, 'release_wakelock'):
            body = project.app.test_client().post('/transfer/start', json=payload).get_json()
            self.assertTrue(body.get('success'), body)
            project.ACTIVE_THREAD.join(10)
            self.assertFalse(project.ACTIVE_THREAD.is_alive())
        return project.get_state_snapshot()

    def test_planning_counts_only_final_files_and_their_uncompressed_bytes(self):
        manifest = {}
        tasks, count, size, skipped = project.plan_transfer(
            [str(self.source)], str(self.dest), archive_entries=manifest)
        self.assertEqual(skipped, [])
        self.assertEqual([kind for _src, _dst, kind in tasks], ['dir', 'zip'])
        self.assertEqual((count, size), (6, 19))
        self.assertEqual([rel for rel, _size in manifest[str(self.source)]], self.relative)

    def test_direct_extraction_writes_deep_files_once_in_natural_order(self):
        written = []
        target = self.dest / 'outer'
        count, size = project.extract_zip_to_dest(
            str(self.source), str(target),
            on_member=lambda path, size: written.append(Path(path).relative_to(target).as_posix()))
        self.assertEqual((count, size), (6, 19))
        self.assertEqual(written, self.relative)
        self.assertEqual(list(target.rglob('*.zip')), [])
        self.assertEqual((target / 'Album 10/Disc/2.mp3').read_bytes(), b'two')

    def test_worker_verifies_deep_members_and_resume_writes_nothing(self):
        first = self.run_worker()
        self.assertEqual(first['status'], 'done', first)
        self.assertEqual((first['total'], first['total_bytes']), (6, 19))
        self.assertEqual((first['copied'], first['verified']), (6, 6))
        self.assertEqual(first['zip_files'], 6)
        with mock.patch.object(project, 'copy_stream_sequential') as writer:
            resumed = self.run_worker(resume=True, verify_content=True)
        writer.assert_not_called()
        self.assertEqual(resumed['status'], 'done', resumed)
        self.assertEqual((resumed['resumed'], resumed['resumed_bytes']), (6, 19))
        self.assertEqual(resumed['copied_bytes'], 0)
        self.assertEqual(resumed['verified'], 6)

    def test_cancel_then_resume_skips_completed_members_at_every_depth(self):
        real_writer = project.copy_stream_sequential
        seen = []
        def stop_third(reader, target, **kwargs):
            seen.append(target)
            if len(seen) == 3:
                raise project.TransferCancelled()
            return real_writer(reader, target, **kwargs)
        with mock.patch.object(project, 'copy_stream_sequential', side_effect=stop_third):
            first = self.run_worker()
        self.assertEqual(first['status'], 'cancelled', first)
        with mock.patch.object(project, 'copy_stream_sequential', wraps=real_writer) as writer:
            resumed = self.run_worker(resume=True)
        self.assertEqual(resumed['status'], 'done', resumed)
        self.assertEqual(resumed['resumed'], 2)
        target = self.dest / 'Organized/outer'
        self.assertEqual([Path(call.args[1]).relative_to(target).as_posix()
                          for call in writer.call_args_list], self.relative[2:])

    def test_content_resume_replaces_corrupt_deep_leaf_only(self):
        self.run_worker()
        target = self.dest / 'Organized/outer/Album 10/Disc/2.mp3'
        target.write_bytes(b'BAD')
        with mock.patch.object(project, 'copy_stream_sequential',
                               wraps=project.copy_stream_sequential) as writer:
            result = self.run_worker(resume=True, verify_content=True)
        self.assertEqual(result['status'], 'done', result)
        self.assertEqual(writer.call_count, 1)
        self.assertEqual(Path(writer.call_args.args[1]), target)
        self.assertEqual(result['resumed'], 5)
        self.assertEqual(target.read_bytes(), b'two')

    def test_empty_nested_archive_becomes_an_empty_folder(self):
        self.source.write_bytes(archive_bytes([('empty.zip', archive_bytes([]))]))
        result = self.run_worker()
        self.assertEqual(result['status'], 'done', result)
        self.assertTrue((self.dest / 'Organized/outer/empty').is_dir())
        self.assertEqual(result['total'], 0)

    def test_unsafe_or_conflicting_nested_names_are_reported_before_copying(self):
        for members in (
                [('bad.zip', archive_bytes([('../outside.mp3', b'bad')]))],
                [('a.zip', self.deep), ('a/existing.mp3', b'conflict')],
                [('a.zip', self.deep), ('A.ZIP', self.deep)],
                [('a.zip', archive_bytes([('file', b'x'), ('file/child', b'y')]))],
                [('broken.zip', b'not an archive')]):
            with self.subTest(names=[name for name, _data in members]):
                self.source.write_bytes(archive_bytes(members))
                tasks, total, size, skipped = project.plan_transfer(
                    [str(self.source)], str(self.dest))
                self.assertEqual((tasks, total, size), ([], 0, 0))
                self.assertEqual(len(skipped), 1)
                self.assertTrue(skipped[0][1])
                self.assertEqual(list(self.dest.iterdir()), [])

    def test_depth_and_member_limits_report_errors_instead_of_recursing_forever(self):
        for setting, value in (('NESTED_ZIP_MAX_DEPTH', 1), ('ZIP_MAX_MEMBERS', 2)):
            with self.subTest(limit=setting), mock.patch.object(sdmp3_archives, setting, value):
                tasks, _count, _size, skipped = project.plan_transfer(
                    [str(self.source)], str(self.dest))
                self.assertEqual(tasks, [])
                self.assertEqual(len(skipped), 1)

    def test_temp_files_are_closed_after_success_cancel_and_corruption(self):
        real_spool = tempfile.SpooledTemporaryFile
        for outcome in ('success', 'cancel', 'corrupt'):
            spools = []
            def track(*args, **kwargs):
                spool = real_spool(*args, **kwargs)
                spools.append(spool)
                return spool
            if outcome == 'corrupt':
                self.source.write_bytes(archive_bytes([
                    ('bad.zip', archive_bytes([('broken.zip', b'invalid')]))]))
            def on_member(_target, _size):
                if outcome == 'cancel':
                    raise project.TransferCancelled()
            with self.subTest(outcome=outcome), \
                    mock.patch.object(sdmp3_archives, 'ZIP_SPOOL_MEMORY', 1), \
                    mock.patch.object(sdmp3_archives.tempfile, 'SpooledTemporaryFile',
                                      side_effect=track):
                if outcome == 'success':
                    project.extract_zip_to_dest(str(self.source), str(self.dest / outcome))
                else:
                    error = project.TransferCancelled if outcome == 'cancel' else project.ZipArchiveError
                    with self.assertRaises(error):
                        project.extract_zip_to_dest(str(self.source), str(self.dest / outcome),
                                                    on_member=on_member)
            self.assertTrue(spools)
            self.assertTrue(all(spool.closed for spool in spools))

    def test_low_internal_temp_space_has_an_explicit_error(self):
        with mock.patch.object(sdmp3_archives, 'ZIP_SPOOL_MEMORY', 1), \
                mock.patch.object(sdmp3_archives.shutil, 'disk_usage',
                                  return_value=mock.Mock(free=0)):
            tasks, _count, _size, skipped = project.plan_transfer(
                [str(self.source)], str(self.dest))
        self.assertEqual(tasks, [])
        self.assertIn('المساحة المؤقتة', skipped[0][1])

    def test_encrypted_inner_archive_is_reported_before_writing(self):
        encrypted = bytearray(self.deep)
        position = 0
        while True:
            position = encrypted.find(b'PK\x01\x02', position)
            if position < 0:
                break
            encrypted[position + 8] |= 1
            position += 4
        self.source.write_bytes(archive_bytes([('locked.zip', bytes(encrypted))]))
        tasks, _count, _size, skipped = project.plan_transfer(
            [str(self.source)], str(self.dest))
        self.assertEqual(tasks, [])
        self.assertIn('كلمة مرور', skipped[0][1])
        self.assertEqual(list(self.dest.iterdir()), [])

    def test_cancellation_while_preparing_inner_archive_closes_its_spool(self):
        real_spool = tempfile.SpooledTemporaryFile
        spools = []
        calls = [0]
        def track(*args, **kwargs):
            spool = real_spool(*args, **kwargs)
            spools.append(spool)
            return spool
        def cancelled():
            calls[0] += 1
            return calls[0] >= 3
        with mock.patch.object(sdmp3_archives, 'ZIP_READ_BLOCK', 16), \
                mock.patch.object(sdmp3_archives.tempfile, 'SpooledTemporaryFile',
                                  side_effect=track):
            with self.assertRaises(project.TransferCancelled):
                project.extract_zip_to_dest(
                    str(self.source), str(self.dest / 'outer'),
                    expected_total=6, cancel_check=cancelled)
        self.assertTrue(spools)
        self.assertTrue(all(spool.closed for spool in spools))

    def test_existing_symlink_cannot_redirect_nested_writes_outside_destination(self):
        output = self.dest / 'outer'
        output.mkdir()
        outside = self.root / 'outside'
        outside.mkdir()
        os.symlink(outside, output / 'Album 2', target_is_directory=True)
        with self.assertRaises(project.ZipArchiveError):
            project.extract_zip_to_dest(str(self.source), str(output))
        self.assertEqual(list(outside.iterdir()), [])


if __name__ == '__main__':
    unittest.main()
