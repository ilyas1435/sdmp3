"""Exercise the actual rendered page, real HTTP routes, and selection state."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
import unittest
from unittest import mock

from werkzeug.serving import make_server

import project
import sdmp3_state


@unittest.skipUnless(
    shutil.which('node') and os.path.isfile('/repl/tools/bin/chromium'),
    'Full-page test requires Node.js and Chromium',
)
class SavedRestoreBrowserTests(unittest.TestCase):
    def test_restores_partial_and_all_missing_operations_in_real_page(self):
        with tempfile.TemporaryDirectory() as temporary:
            with mock.patch.object(sdmp3_state, 'STATE_DIR', temporary):
                good = os.path.join(temporary, 'track2.mp3')
                removed = os.path.join(temporary, 'removed.mp3')
                folder = os.path.join(temporary, 'album')
                os.mkdir(folder)
                for path in (good, removed):
                    Path(path).write_bytes(b'audio')
                skip = os.path.join(folder, 'skip.mp3')
                Path(skip).write_bytes(b'exclude')
                client = project.app.test_client()
                payload = {
                    'name': 'partial',
                    'paths': [
                        {'path': removed, 'is_dir': False},
                        {'path': good, 'is_dir': False},
                        {'path': folder, 'is_dir': True},
                        {'path': '/sdcard/Download/intro8.mp3', 'is_dir': False},
                    ],
                    'groups': [{'name': 'Audio/Albums', 'paths': [removed, good, folder]}],
                    'excludes': [skip],
                }
                partial = client.post('/api/saved_operations', json=payload)
                self.assertEqual(partial.status_code, 201)
                payload['name'] = 'partial with request failures'
                failing = client.post('/api/saved_operations', json=payload)
                self.assertEqual(failing.status_code, 201)
                failing_id = failing.get_json()['operation']['id']
                payload.update(name='all missing', paths=[{'path': removed, 'is_dir': False}],
                               groups=[], excludes=[])
                missing = client.post('/api/saved_operations', json=payload)
                self.assertEqual(missing.status_code, 201)
                payload.update(name='detail request failure',
                               paths=[{'path': good, 'is_dir': False}],
                               groups=[], excludes=[])
                detail_failure = client.post('/api/saved_operations', json=payload)
                self.assertEqual(detail_failure.status_code, 201)
                detail_failure_id = detail_failure.get_json()['operation']['id']
                size_path = '/sdcard/Download/nB'
                payload.update(
                    name='size path exception',
                    paths=[{'path': size_path, 'is_dir': False},
                           {'path': good, 'is_dir': False}],
                    groups=[{'name': 'Keep', 'paths': [size_path, good]}],
                    excludes=[],
                )
                size_failure = client.post('/api/saved_operations', json=payload)
                self.assertEqual(size_failure.status_code, 201)
                size_failure_id = size_failure.get_json()['operation']['id']
                os.remove(removed)
                server = make_server('127.0.0.1', 0, project.app, threaded=True)
                worker = threading.Thread(target=server.serve_forever, daemon=True)
                worker.start()
                try:
                    env = dict(os.environ, SDMP3_TEST_URL=f'http://127.0.0.1:{server.server_port}',
                               SDMP3_RESTORE_CASES=json.dumps([
                                   {'id': partial.get_json()['operation']['id'],
                                    'paths': [good, folder], 'warning': 'تم تجاهل 2'},
                                   {'id': missing.get_json()['operation']['id'],
                                    'paths': [], 'warning': 'تم تجاهل 1'},
                                   {'id': failing_id,
                                     'paths': [good, folder], 'warning': 'تم تجاهل 2'},
                                   {'id': detail_failure_id, 'paths': [],
                                    'expectedError':
                                        f'GET /api/saved_operations/{detail_failure_id}'},
                                   {'id': size_failure_id, 'paths': [good],
                                    'warning': 'تم تجاهل 1',
                                    'groups': [{'name': 'Keep', 'paths': [good]}]},
                               ]))
                    original_status = project.app.view_functions['get_paths_status']
                    original_sizes = project.app.view_functions['get_items_sizes']
                    inject_errors = {
                        'operation_id': '', 'batch': 0, 'item': 0, 'sizes': 0,
                        'size_path': 0,
                    }

                    def read_with_injected_errors(operation_id):
                        if operation_id == detail_failure_id:
                            response = project.jsonify({
                                'error': "خطأ داخلي: '/sdcard/Download/intro8.mp3'",
                            })
                            response.status_code = 500
                            return response
                        response = original_read(operation_id)
                        inject_errors['operation_id'] = operation_id
                        return response

                    def status_with_injected_errors():
                        if inject_errors['operation_id'] == size_failure_id:
                            entries = project.request.get_json()['paths']
                            return project.jsonify({
                                'missing': [],
                                'types': {entry['path']: (
                                    'directory' if entry['is_dir'] else 'file'
                                ) for entry in entries},
                            })
                        if inject_errors['operation_id'] == failing_id:
                            entries = project.request.get_json()['paths']
                            if len(entries) > 1:
                                inject_errors['batch'] += 1
                                raise KeyError('/sdcard/Download/intro8.mp3')
                            if entries[0]['path'] == '/sdcard/Download/intro8.mp3':
                                inject_errors['item'] += 1
                                raise KeyError('/sdcard/Download/intro8.mp3')
                        return original_status()

                    def sizes_with_injected_errors():
                        if inject_errors['operation_id'] == failing_id:
                            inject_errors['sizes'] += 1
                            raise KeyError('/sdcard/Download/intro8.mp3')
                        if inject_errors['operation_id'] == size_failure_id:
                            real_stat = os.stat

                            def stat_with_one_key_error(path, *args, **kwargs):
                                if os.fspath(path) == size_path:
                                    raise KeyError(size_path)
                                return real_stat(path, *args, **kwargs)

                            with mock.patch.object(
                                project.os, 'stat', side_effect=stat_with_one_key_error
                            ):
                                response = original_sizes()
                            inject_errors['size_path'] += 1
                            return response
                        return original_sizes()

                    original_read = project.app.view_functions['api_saved_operation']
                    with mock.patch.dict(project.app.view_functions, {
                        'api_saved_operation': read_with_injected_errors,
                        'get_paths_status': status_with_injected_errors,
                        'get_items_sizes': sizes_with_injected_errors,
                    }):
                        result = subprocess.run(
                            ['node', str(Path(__file__).with_suffix('.js'))],
                            env=env, capture_output=True, text=True, timeout=55,
                        )
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                    loaded = json.loads(result.stdout.strip().splitlines()[-1])
                    # An operation saved with only `groups` converts to the
                    # same tree the page now edits, so a legacy operation opens
                    # exactly as it did before.
                    albums_tree = [{
                        'kind': 'created', 'name': 'Audio', 'children': [{
                            'kind': 'created', 'name': 'Albums', 'children': [
                                {'kind': 'path', 'path': good, 'children': []},
                                {'kind': 'path', 'path': folder, 'children': []},
                            ]}]}]
                    self.assertEqual(loaded[0]['tree'], albums_tree)
                    self.assertEqual(loaded[0]['excludes'], [skip])
                    tasks, count, _, _ = project.plan_transfer(
                        loaded[0]['paths'], os.path.join(temporary, 'destination'),
                        excludes=set(loaded[0]['excludes']),
                    )
                    self.assertEqual(count, 1)
                    self.assertFalse(any(source == removed for source, _, _ in tasks))
                    self.assertEqual(inject_errors['batch'], 1)
                    self.assertEqual(inject_errors['item'], 1)
                    self.assertEqual(inject_errors['sizes'], 1)
                    self.assertEqual(inject_errors['size_path'], 1)
                    self.assertIn('تعذر حساب الأحجام', loaded[2]['warning'])
                    self.assertEqual(loaded[2]['tree'], loaded[0]['tree'])
                    self.assertEqual(loaded[2]['excludes'], loaded[0]['excludes'])
                    self.assertIn('قراءة بيانات العملية المحفوظة', loaded[3]['status'])
                    self.assertIn('/sdcard/Download/intro8.mp3', loaded[3]['status'])
                    self.assertEqual(loaded[4]['paths'], [good])
                    self.assertEqual(loaded[4]['tree'], [{
                        'kind': 'created', 'name': 'Keep', 'children': [
                            {'kind': 'path', 'path': good, 'children': []},
                        ]}])
                    print('Full-page restore: partial selection, groups, exclusions, '
                          'empty selection, failed batch/item/size requests, '
                          'modal closure, and copy plan passed.')
                finally:
                    server.shutdown()
                    worker.join(timeout=5)
                    server.server_close()
