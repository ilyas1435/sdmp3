"""Advanced Toolbox: plugin discovery, presets, runner and MP3 compressor."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

import project
import sdmp3_tools


def _make_mp3(path, frequency=440, seconds=2):
    subprocess.run([
        'ffmpeg', '-hide_banner', '-loglevel', 'error', '-y',
        '-f', 'lavfi', '-i', 'sine=frequency={}:duration={}'.format(frequency, seconds),
        '-c:a', 'libmp3lame', '-b:a', '128k', path,
    ], check=True)


@unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'),
                     'ffmpeg/ffprobe are required')
class ToolboxTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.tmp = self.temp.name
        self.tools_dir = os.path.join(self.tmp, 'tools')
        shutil.copytree(sdmp3_tools.TOOLS_DIR, self.tools_dir)
        self.old_tools_dir = sdmp3_tools.TOOLS_DIR
        sdmp3_tools.TOOLS_DIR = self.tools_dir
        sdmp3_tools.reset_tool_state()
        project.app.testing = True
        self.client = project.app.test_client()

    def tearDown(self):
        try:
            sdmp3_tools.reset_tool_state()
        finally:
            sdmp3_tools.TOOLS_DIR = self.old_tools_dir
            self.temp.cleanup()

    def _wait_job(self, job_id, timeout=60):
        deadline = time.time() + timeout
        while time.time() < deadline:
            snap = self.client.get('/api/tool-progress').get_json()
            if snap.get('job_id') == job_id and not snap.get('active'):
                return snap
            time.sleep(0.05)
        self.fail('tool job did not finish')

    def test_catalog_schema_and_preset_coercion(self):
        tools = self.client.get('/api/tools').get_json()['tools']
        self.assertEqual([tool['id'] for tool in tools], ['audio_compressor'])
        tool = tools[0]
        self.assertEqual(tool['name'], 'ضاغط ملفات MP3 الجماعي')
        self.assertEqual(tool['icon'], '🎵')
        self.assertEqual(tool['category'], 'صوتيات')

        schema = self.client.get('/api/tools/audio_compressor').get_json()
        self.assertEqual(schema['presets']['output_mode'], 'overwrite')
        keys = [field['key'] for field in schema['fields']]
        self.assertEqual(keys, ['bitrate', 'sample_rate', 'channels', 'quality',
                                'speed', 'output_mode'])
        self.assertTrue(all(field['type'] == 'select' for field in schema['fields']))
        self.assertTrue(all(field.get('icon') for field in schema['fields']))
        coerced = sdmp3_tools.coerce_options(schema, {'bitrate': 32, 'speed': 1.5,
                                                      'channels': 1})
        self.assertEqual(coerced['bitrate'], 32)
        self.assertEqual(coerced['speed'], 1.5)
        self.assertEqual(coerced['channels'], 1)
        with self.assertRaises(sdmp3_tools.ToolError):
            sdmp3_tools.coerce_options(schema, {'bitrate': 999}, strict=True)

    def test_analysis_reports_totals_and_one_sample_per_folder(self):
        root = os.path.join(self.tmp, 'موسيقى')
        nested = os.path.join(root, 'العلماء', 'ابن باز')
        os.makedirs(nested)
        _make_mp3(os.path.join(root, 'أصل.mp3'), 440)
        _make_mp3(os.path.join(root, 'العلماء', 'فرع.mp3'), 550)
        _make_mp3(os.path.join(nested, 'عميق.mp3'), 660)
        response = self.client.post('/api/tools/audio_compressor/analyze',
                                    json={'path': root})
        self.assertEqual(response.status_code, 200)
        data = response.get_json()
        self.assertEqual(data['total_files'], 3)
        self.assertGreater(data['total_size'], 0)
        self.assertAlmostEqual(data['total_duration'], 6.0, delta=0.5)
        self.assertEqual(len(data['samples']), 3)
        for sample in data['samples']:
            self.assertTrue(sample['file'].endswith('.mp3'))
            self.assertGreater(sample['bitrate'], 0)
            self.assertGreater(sample['sample_rate'], 0)
            self.assertIn(sample['channels'], (1, 2))
        missing = self.client.post('/api/tools/audio_compressor/analyze',
                                   json={'path': os.path.join(self.tmp, 'nope')})
        self.assertEqual(missing.status_code, 400)

    def test_comp_mode_mirrors_tree_and_saves_presets(self):
        root = os.path.join(self.tmp, 'موسيقى')
        nested = os.path.join(root, 'العلماء')
        os.makedirs(nested)
        _make_mp3(os.path.join(root, 'أصل.mp3'), 440)
        _make_mp3(os.path.join(nested, 'فرع.mp3'), 550)
        response = self.client.post('/api/tools/audio_compressor/run', json={
            'path': root,
            'options': {
                'bitrate': 32, 'sample_rate': 22050, 'channels': 1,
                'quality': 7, 'speed': 1.5, 'output_mode': 'comp',
            },
        })
        self.assertEqual(response.status_code, 200, response.get_json())
        job_id = response.get_json()['job_id']
        snap = self._wait_job(job_id)
        self.assertEqual(snap['status'], 'done', snap)
        self.assertEqual((snap['completed'], snap['total'], snap['percent']),
                         (2, 2, 100.0))
        out_root = root + '_comp'
        for rel in ('أصل.mp3', 'العلماء/فرع.mp3'):
            target = os.path.join(out_root, rel)
            self.assertTrue(os.path.isfile(target), target)
            self.assertGreater(os.path.getsize(target), 0)
        with open(os.path.join(self.tools_dir, 'audio_compressor.json'),
                  encoding='utf-8') as handle:
            saved = json.load(handle)
        self.assertEqual(saved['presets']['bitrate'], 32)
        self.assertEqual(saved['presets']['speed'], 1.5)
        self.assertEqual(saved['presets']['output_mode'], 'comp')
        self.assertEqual(saved['name'], 'ضاغط ملفات MP3 الجماعي')

    def test_safe_overwrite_replaces_atomically_and_removes_tmp(self):
        root = os.path.join(self.tmp, 'overwrite')
        os.makedirs(root)
        target = os.path.join(root, 'قديم.mp3')
        _make_mp3(target, 330)
        before = os.path.getsize(target)
        response = self.client.post('/api/tools/audio_compressor/run', json={
            'path': root,
            'options': {
                'bitrate': 32, 'sample_rate': 16000, 'channels': 1,
                'quality': 9, 'speed': 1.0, 'output_mode': 'overwrite',
            },
        })
        self.assertEqual(response.status_code, 200, response.get_json())
        snap = self._wait_job(response.get_json()['job_id'])
        self.assertEqual(snap['status'], 'done', snap)
        self.assertTrue(os.path.isfile(target))
        self.assertFalse(os.path.exists(target + '.tmp.mp3'))
        self.assertLess(os.path.getsize(target), before)

    def test_parallel_progress_counter_is_thread_safe(self):
        root = os.path.join(self.tmp, 'parallel')
        os.makedirs(root)
        with open(os.path.join(self.tools_dir, 'parallel_runner.py'),
                  'w', encoding='utf-8') as handle:
            handle.write(
                'import time\n'
                'from concurrent.futures import ThreadPoolExecutor\n'
                'def analyze(root): return {"ok": True}\n'
                'def run(root, options, progress):\n'
                '    progress.set_total(24)\n'
                '    def work(i):\n'
                '        time.sleep(0.01)\n'
                '        progress.increment(1, current="item %d" % i)\n'
                '    with ThreadPoolExecutor(max_workers=8) as pool:\n'
                '        list(pool.map(work, range(24)))\n'
                '    return {"done": 24}\n'
            )
        with open(os.path.join(self.tools_dir, 'parallel_runner.json'),
                  'w', encoding='utf-8') as handle:
            json.dump({
                'name': 'Parallel Runner', 'icon': '🧪', 'description': 'test',
                'category': 'Test', 'fields': [{'key': 'v', 'label': 'V',
                                                'type': 'number', 'default': 1}],
                'presets': {},
            }, handle)
        response = self.client.post('/api/tools/parallel_runner/run',
                                    json={'path': root, 'options': {}})
        self.assertEqual(response.status_code, 200, response.get_json())
        snap = self._wait_job(response.get_json()['job_id'])
        self.assertEqual(snap['status'], 'done', snap)
        self.assertEqual((snap['completed'], snap['total'], snap['percent']),
                         (24, 24, 100.0))

    def test_active_item_progress_contributes_to_percent(self):
        root = os.path.join(self.tmp, 'partial')
        os.makedirs(root)
        with open(os.path.join(self.tools_dir, 'partial_runner.py'),
                  'w', encoding='utf-8') as handle:
            handle.write(
                'import time\n'
                'def analyze(root): return {"ok": True}\n'
                'def run(root, options, progress):\n'
                '    progress.set_total(1)\n'
                '    progress.item_progress("big", 0.4, current="big.mp3")\n'
                '    time.sleep(0.35)\n'
                '    progress.complete_item("big", current="big.mp3")\n'
                '    return {"done": 1}\n'
            )
        with open(os.path.join(self.tools_dir, 'partial_runner.json'),
                  'w', encoding='utf-8') as handle:
            json.dump({
                'name': 'Partial Runner', 'icon': '🧪', 'description': 'test',
                'category': 'Test', 'fields': [{'key': 'v', 'label': 'V',
                                                'type': 'number', 'default': 1}],
                'presets': {},
            }, handle)
        response = self.client.post('/api/tools/partial_runner/run',
                                    json={'path': root, 'options': {}})
        self.assertEqual(response.status_code, 200, response.get_json())
        job_id = response.get_json()['job_id']
        seen_partial = False
        deadline = time.time() + 5
        while time.time() < deadline:
            snap = self.client.get('/api/tool-progress').get_json()
            if snap.get('job_id') == job_id and snap.get('active'):
                if 10 <= float(snap.get('percent') or 0) < 100:
                    seen_partial = True
                    self.assertEqual(snap.get('completed'), 0)
                    break
            time.sleep(0.03)
        snap = self._wait_job(job_id)
        self.assertEqual(snap['status'], 'done', snap)
        self.assertEqual((snap['completed'], snap['total'], snap['percent']),
                         (1, 1, 100.0))
        self.assertTrue(seen_partial, 'expected partial percent before completion')

    def test_single_mp3_file_target(self):
        target = os.path.join(self.tmp, 'واحد.mp3')
        _make_mp3(target, 440)
        response = self.client.post('/api/tools/audio_compressor/analyze',
                                    json={'path': target})
        self.assertEqual(response.status_code, 200, response.get_json())
        self.assertEqual(response.get_json()['total_files'], 1)

    def test_busy_runner_rejects_second_job(self):
        root = os.path.join(self.tmp, 'slow')
        os.makedirs(root)
        slow_py = os.path.join(self.tools_dir, 'slow.py')
        slow_json = os.path.join(self.tools_dir, 'slow.json')
        with open(slow_py, 'w', encoding='utf-8') as handle:
            handle.write(
                'import time\n'
                'def analyze(root): return {"ok": True}\n'
                'def run(root, options, progress):\n'
                '    progress.set_total(1)\n'
                '    time.sleep(0.4)\n'
                '    progress.increment(1)\n'
                '    return {"done": 1}\n'
            )
        with open(slow_json, 'w', encoding='utf-8') as handle:
            json.dump({
                'name': 'Slow', 'icon': '⏱', 'description': 'slow',
                'category': 'Test',
                'fields': [{'key': 'v', 'label': 'V', 'type': 'number',
                            'default': 1}],
                'presets': {},
            }, handle)
        first = self.client.post('/api/tools/slow/run',
                                 json={'path': root, 'options': {}})
        self.assertEqual(first.status_code, 200, first.get_json())
        second = self.client.post('/api/tools/slow/run',
                                  json={'path': root, 'options': {}})
        self.assertEqual(second.status_code, 409)
        snap = self._wait_job(first.get_json()['job_id'])
        self.assertEqual(snap['status'], 'done', snap)


if __name__ == '__main__':
    unittest.main()
