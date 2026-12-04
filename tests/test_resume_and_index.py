"""Regressions for route-driven resumes and the names-only index."""
import errno
import os
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

import project
import sdmp3_state


class ResumeAndIndexTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.source = self.root / 'source'
        self.dest = self.root / 'destination'
        self.source.mkdir()
        self.dest.mkdir()
        self.client = project.app.test_client()
        project.reset_state()

    def tearDown(self):
        project.reset_state()
        self.temp.cleanup()

    def start(self, payload):
        with mock.patch.object(project, 'check_destination', return_value=None), \
                mock.patch.object(project, 'flush_destination', return_value=''), \
                mock.patch.object(project, 'acquire_wakelock'), \
                mock.patch.object(project, 'release_wakelock'):
            response = self.client.post('/transfer/start', json=payload).get_json()
            self.assertTrue(response.get('success'), response)
            project.ACTIVE_THREAD.join(10)
            self.assertFalse(project.ACTIVE_THREAD.is_alive())
        return project.get_state_snapshot()

    def test_organized_cancel_resume_preserves_complete_files_and_natural_order(self):
        folder = self.source / 'Album'
        folder.mkdir()
        for name in ('10.mp3', '2.mp3', '1.mp3'):
            (folder / name).write_bytes(name.encode())
        payload = {
            'paths': [str(folder)], 'dest': str(self.dest), 'verify': True,
            'segments': [{'dest': 'Outer/Inner', 'paths': []},
                         {'dest': 'Outer/Inner', 'paths': [str(folder)]}],
        }
        real_copy = project.copy_file_sequential
        def cancel_second(src, dst, **kwargs):
            if os.path.basename(src) == '2.mp3':
                raise project.TransferCancelled()
            return real_copy(src, dst, **kwargs)
        with mock.patch.object(project, 'copy_file_sequential', side_effect=cancel_second):
            self.assertEqual(self.start(payload)['status'], 'cancelled')
        output = self.dest / 'Outer/Inner/Album'
        before = (output / '1.mp3').stat().st_mtime_ns
        with mock.patch.object(project, 'copy_file_sequential', wraps=real_copy) as copier:
            result = self.start(dict(payload, resume=True, confirm_merge=True))
        self.assertEqual(result['status'], 'done', result)
        self.assertEqual([Path(c.args[0]).name for c in copier.call_args_list],
                         ['2.mp3', '10.mp3'])
        self.assertEqual((output / '1.mp3').stat().st_mtime_ns, before)
        self.assertEqual((result['resumed'], result['verified']), (1, 3))
        with mock.patch.object(project, 'copy_file_sequential') as copier:
            result = self.start(dict(payload, resume=True, confirm_merge=True))
        copier.assert_not_called()
        self.assertEqual((result['resumed'], result['copied_bytes']), (3, 0))

    def test_zip_resume_skips_complete_members_and_replaces_partial_members(self):
        archive = self.source / 'Album.zip'
        with zipfile.ZipFile(archive, 'w') as zf:
            for name in ('1.mp3', '2.mp3', '10.mp3'):
                zf.writestr(name, b'payload-' + name.encode())
        output = self.dest / 'Organized/Album'
        output.mkdir(parents=True)
        (output / '1.mp3').write_bytes(b'payload-1.mp3')
        (output / '2.mp3').write_bytes(b'partial')
        before = (output / '1.mp3').stat().st_mtime_ns
        payload = {
            'paths': [str(archive)], 'dest': str(self.dest), 'verify': True,
            'resume': True, 'confirm_merge': True, 'confirm_extract': True,
            'segments': [{'dest': 'Organized', 'paths': [str(archive)]}],
        }
        with mock.patch.object(project, 'copy_stream_sequential',
                               wraps=project.copy_stream_sequential) as writer:
            result = self.start(payload)
        self.assertEqual(result['status'], 'done', result)
        self.assertEqual([Path(c.args[1]).name for c in writer.call_args_list],
                         ['2.mp3', '10.mp3'])
        self.assertEqual((output / '1.mp3').stat().st_mtime_ns, before)
        self.assertEqual((result['resumed'], result['verified']), (1, 3))
        with mock.patch.object(project, 'copy_stream_sequential') as writer:
            result = self.start(payload)
        writer.assert_not_called()
        self.assertEqual((result['resumed'], result['copied_bytes']), (3, 0))

    def test_zip_content_resume_replaces_same_size_corruption(self):
        archive = self.source / 'Album.zip'
        with zipfile.ZipFile(archive, 'w') as zf:
            zf.writestr('1.mp3', b'correct')
            zf.writestr('2.mp3', b'correct')
        output = self.dest / 'Album'
        output.mkdir()
        (output / '1.mp3').write_bytes(b'CORRUPT')
        (output / '2.mp3').write_bytes(b'correct')
        with mock.patch.object(project, 'copy_stream_sequential',
                               wraps=project.copy_stream_sequential) as writer:
            result = self.start({
                'paths': [str(archive)], 'dest': str(self.dest),
                'resume': True, 'verify_content': True, 'confirm_extract': True,
            })
        self.assertEqual(result['status'], 'done', result)
        self.assertEqual(result['resumed'], 1)
        self.assertEqual(writer.call_count, 1)
        self.assertEqual((output / '1.mp3').read_bytes(), b'correct')

    def test_zip_resume_after_cancellation_or_write_error_keeps_first_member(self):
        for failure in (project.TransferCancelled(),
                        OSError(errno.ENOSPC, 'card full')):
            with self.subTest(failure=type(failure).__name__):
                archive = self.source / ('Album{}.zip'.format(type(failure).__name__))
                with zipfile.ZipFile(archive, 'w') as zf:
                    zf.writestr('1.mp3', b'first complete')
                    zf.writestr('2.mp3', b'second complete')
                output = self.dest / archive.stem
                payload = {'paths': [str(archive)], 'dest': str(self.dest), 'verify': True}
                real_writer = project.copy_stream_sequential
                def fail_second(reader, target, **kwargs):
                    if Path(target).name == '2.mp3':
                        raise failure
                    return real_writer(reader, target, **kwargs)
                with mock.patch.object(project, 'copy_stream_sequential',
                                       side_effect=fail_second):
                    result = self.start(payload)
                self.assertIn(result['status'], ('cancelled', 'error'), result)
                before = (output / '1.mp3').stat().st_mtime_ns
                with mock.patch.object(project, 'copy_stream_sequential',
                                       wraps=real_writer) as writer:
                    result = self.start(dict(payload, resume=True, confirm_extract=True))
                self.assertEqual(result['status'], 'done', result)
                self.assertEqual([Path(c.args[1]).name for c in writer.call_args_list],
                                 ['2.mp3'])
                self.assertEqual((output / '1.mp3').stat().st_mtime_ns, before)
                self.assertEqual((result['resumed'], result['verified']), (1, 2))

    def test_resume_content_comparison_can_be_cancelled(self):
        source = self.source / '1.mp3'
        target = self.dest / '1.mp3'
        source.write_bytes(b'correct')
        target.write_bytes(b'correct')
        with self.assertRaises(project.TransferCancelled):
            project._resume_file_complete(str(source), str(target), True,
                                          cancel_check=lambda: True)

    def test_resume_uses_fresh_descriptor_size_not_stale_fuse_stat(self):
        source = self.source / '1.mp3'
        target = self.dest / '1.mp3'
        source.write_bytes(b'correct')
        target.write_bytes(b'correct')
        real_stat = os.stat
        def stale(path, *args, **kwargs):
            if os.fspath(path) == str(target):
                raise FileNotFoundError(errno.ENOENT, 'stale FUSE entry')
            return real_stat(path, *args, **kwargs)
        with mock.patch.object(project.os, 'stat', side_effect=stale):
            self.assertTrue(project._resume_file_complete(str(source), str(target)))

    def test_resume_does_not_require_space_for_files_already_on_card(self):
        source = self.source / '1.mp3'
        target = self.dest / '1.mp3'
        source.write_bytes(b'correct')
        target.write_bytes(b'correct')
        with mock.patch.object(project, 'has_enough_space',
                               side_effect=lambda dest, size: size == 0) as space:
            result = self.start({'paths': [str(source)], 'dest': str(self.dest),
                                 'resume': True, 'verify': True})
        self.assertEqual(result['status'], 'done', result)
        space.assert_not_called()
        self.assertEqual(result['resumed'], 1)

    def test_names_only_index_outputs_names_in_all_modes_and_saves_setting(self):
        album = self.source / 'ألبوم'
        album.mkdir()
        (album / 'مقطع.mp3').write_bytes(b'audio')
        for mode in (1, 2, 3):
            target = album if mode == 3 else self.source
            data = self.client.post('/api/joc_index', json={
                'path': str(target), 'mode': mode, 'template': 5,
                'strip_symbols': False, 'start_x': 37,
            }).get_json()
            self.assertTrue(data.get('success'), data)
            self.assertNotIn('37', data['output'])
            self.assertNotIn(':', data['output'])
            self.assertTrue(all(line.rstrip().endswith('.')
                                for line in data['output'].splitlines() if line.strip()), data)
            self.assertIn('مقطع' if mode != 1 else 'ألبوم', data['output'])
        with mock.patch.object(sdmp3_state, 'STATE_DIR', str(self.root)):
            response = self.client.post('/api/index_settings',
                                        json={'joc_template': '5'})
            self.assertEqual(response.status_code, 200)
            data = self.client.get('/api/index_settings').get_json()
            self.assertEqual(data['settings']['joc_template'], '5')


if __name__ == '__main__':
    unittest.main()
