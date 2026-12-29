"""Advanced Toolbox: plugin discovery, presets, runner and MP3 compressor."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import zipfile

import project
import sdmp3_tools


def _make_mp3(path, frequency=440, seconds=2):
    subprocess.run([
        'ffmpeg', '-hide_banner', '-loglevel', 'error', '-y',
        '-f', 'lavfi', '-i', 'sine=frequency={}:duration={}'.format(frequency, seconds),
        '-c:a', 'libmp3lame', '-b:a', '128k', path,
    ], check=True)


def _make_audio(path, frequency=440, seconds=1):
    subprocess.run([
        'ffmpeg', '-hide_banner', '-loglevel', 'error', '-y',
        '-f', 'lavfi', '-i', 'sine=frequency={}:duration={}'.format(frequency, seconds),
        path,
    ], check=True)


def _probe_codec(path):
    proc = subprocess.run([
        'ffprobe', '-v', 'error', '-select_streams', 'a:0',
        '-show_entries', 'stream=codec_name', '-of', 'default=nw=1:nk=1', path,
    ], check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    return proc.stdout.strip()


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
        self.assertEqual([tool['id'] for tool in tools],
                         ['audio_compressor', 'mp3_checker', 'file_metadata'])
        tool = tools[0]
        self.assertEqual(tool['name'], 'ضاغط ملفات MP3 الجماعي')
        self.assertEqual(tool['icon'], 'ico-music')
        self.assertEqual(tool['category'], 'صوتيات')
        checker = tools[1]
        self.assertEqual(checker['name'], 'فاحص ملفات MP3 التالفة')
        self.assertEqual(checker['icon'], 'ico-waveform')
        self.assertEqual(checker['category'], 'صوتيات')
        checker_schema = self.client.get('/api/tools/mp3_checker').get_json()
        self.assertEqual(checker_schema['ui']['summary'], 'mp3_check')
        self.assertEqual(checker_schema['ui']['archive_mode'], 'file')
        self.assertEqual(checker_schema['fields'][0]['key'], 'recursive')
        self.assertEqual(checker_schema['fields'][1]['key'], 'deep')
        self.assertTrue(checker_schema['presets']['recursive'])
        self.assertFalse(checker_schema['presets']['deep'])
        meta = tools[2]
        self.assertEqual(meta['name'], 'معلومات الملف والتواريخ')
        self.assertEqual(meta['icon'], 'ico-info')
        self.assertEqual(meta['category'], 'ملفات')
        meta_schema = self.client.get('/api/tools/file_metadata').get_json()
        self.assertEqual(meta_schema['fields'], [])
        self.assertEqual(meta_schema['presets'], {})
        self.assertEqual(meta_schema['ui']['summary'], 'metadata')
        self.assertTrue(meta_schema['ui']['analyze_only'])

        schema = self.client.get('/api/tools/audio_compressor').get_json()
        self.assertEqual(schema['presets'], {
            'bitrate': 0, 'sample_rate': 0, 'channels': 0,
            'quality': -1, 'speed': 1.0, 'output_mode': 'overwrite',
        })
        originals = {}
        for field in schema['fields']:
            originals[field['key']] = [opt['value'] for opt in field['options']]
        self.assertEqual(originals['bitrate'][0], 0)
        self.assertEqual(originals['sample_rate'][0], 0)
        self.assertEqual(originals['channels'][0], 0)
        self.assertEqual(originals['quality'][0], -1)
        self.assertEqual(schema['ui'].get('action_label'), 'ابدأ الضغط')
        keys = [field['key'] for field in schema['fields']]
        self.assertEqual(keys, ['bitrate', 'sample_rate', 'channels', 'quality',
                                'speed', 'output_mode'])
        self.assertTrue(all(field['type'] == 'select' for field in schema['fields']))
        self.assertTrue(all(field.get('icon', '').startswith('ico-')
                            for field in schema['fields']))
        self.assertTrue(all(field.get('tone') for field in schema['fields']))
        coerced = sdmp3_tools.coerce_options(schema, {'bitrate': 32, 'speed': 1.5,
                                                      'channels': 1})
        self.assertEqual(coerced['bitrate'], 32)
        self.assertEqual(coerced['speed'], 1.5)
        self.assertEqual(coerced['channels'], 1)
        with self.assertRaises(sdmp3_tools.ToolError):
            sdmp3_tools.coerce_options(schema, {'bitrate': 999}, strict=True)

    def test_presets_are_saved_on_change_without_touching_other_defaults(self):
        response = self.client.post('/api/tools/audio_compressor/presets', json={
            'options': {'bitrate': 48, 'speed': 1.5},
        })
        self.assertEqual(response.status_code, 200, response.get_json())
        saved = response.get_json()['presets']
        self.assertEqual(saved['bitrate'], 48)
        self.assertEqual(saved['speed'], 1.5)
        self.assertEqual(saved['sample_rate'], 0)
        self.assertEqual(saved['channels'], 0)
        self.assertEqual(saved['quality'], -1)
        self.assertEqual(saved['output_mode'], 'overwrite')
        schema = self.client.get('/api/tools/audio_compressor').get_json()
        self.assertEqual(schema['presets']['bitrate'], 48)
        self.assertEqual(schema['presets']['speed'], 1.5)
        self.assertEqual(schema['presets']['sample_rate'], 0)
        bad = self.client.post('/api/tools/audio_compressor/presets', json={
            'options': {'bitrate': 999},
        })
        self.assertEqual(bad.status_code, 400)
        missing = self.client.post('/api/tools/nope/presets', json={'options': {}})
        self.assertEqual(missing.status_code, 404)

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

    def test_metadata_tool_reports_dates_for_file_and_folder(self):
        import datetime
        root = os.path.join(self.tmp, 'بيانات')
        os.makedirs(root)
        target = os.path.join(root, 'ملف.txt')
        with open(target, 'w', encoding='utf-8') as handle:
            handle.write('hello metadata')
        stamp = datetime.datetime(2025, 3, 4, 5, 6, 7).timestamp()
        os.utime(target, (stamp, stamp))
        os.makedirs(os.path.join(root, 'فرعي'))

        analyzed = self.client.post('/api/tools/file_metadata/analyze',
                                    json={'path': target})
        self.assertEqual(analyzed.status_code, 200, analyzed.get_json())
        info = analyzed.get_json()
        self.assertEqual(info['kind'], 'file')
        self.assertEqual(info['name'], 'ملف.txt')
        self.assertEqual(info['extension'], '.txt')
        self.assertEqual(info['size'], len('hello metadata'))
        self.assertEqual(info['dates']['modified']['text'],
                         '2025-03-04 05:06:07')
        labels = [row['label'] for row in info['rows']]
        self.assertEqual(labels[0], 'جاهزية النقل')
        self.assertIn('آخر تعديل', labels)
        self.assertIn('آخر وصول', labels)
        self.assertIn('آخر تغيير', labels)
        self.assertIn('الحجم', labels)
        self.assertIn('النوع', labels)
        self.assertTrue(all(row.get('icon', '').startswith('ico-')
                            for row in info['rows']))
        self.assertTrue(all(row['value'] for row in info['rows']))
        rows = {row['key']: row for row in info['rows']}
        self.assertEqual(rows['modified']['portability'], 'portable')
        self.assertEqual(rows['modified']['marker_icon'], 'ico-globe')
        self.assertEqual(rows['changed']['portability'], 'internal')
        self.assertEqual(rows['changed']['marker_icon'], 'ico-lock')
        self.assertIn('portability', info)
        self.assertIn('جاهزية النقل', rows['portability']['label'])
        self.assertEqual(rows['portability']['key'], 'portability')

        folder = self.client.post('/api/tools/file_metadata/analyze',
                                  json={'path': root})
        self.assertEqual(folder.status_code, 200, folder.get_json())
        folder_info = folder.get_json()
        self.assertEqual(folder_info['kind'], 'folder')
        self.assertEqual(folder_info['file_count'], 1)
        self.assertEqual(folder_info['folder_count'], 1)
        self.assertIn('المحتوى', [row['label'] for row in folder_info['rows']])

        response = self.client.post('/api/tools/file_metadata/run', json={
            'path': target, 'options': {},
        })
        self.assertEqual(response.status_code, 200, response.get_json())
        snap = self._wait_job(response.get_json()['job_id'])
        self.assertEqual(snap['status'], 'done', snap)
        result = snap['result']
        self.assertEqual(result['summary']['title'], 'معلومات الملف')
        self.assertEqual(result['dates']['modified']['text'],
                         '2025-03-04 05:06:07')

        missing = self.client.post('/api/tools/file_metadata/analyze',
                                   json={'path': os.path.join(self.tmp, 'nope')})
        self.assertEqual(missing.status_code, 400)

    def test_metadata_audio_reports_technical_fields(self):
        import shutil
        import wave
        if not shutil.which('ffprobe'):
            self.skipTest('ffprobe not installed')
        path = os.path.join(self.tmp, 'صوت.wav')
        with wave.open(path, 'wb') as handle:
            handle.setnchannels(1)
            handle.setsampwidth(2)
            handle.setframerate(8000)
            handle.writeframes(b'\x00\x00' * 8000)
        response = self.client.post('/api/tools/file_metadata/analyze',
                                    json={'path': path})
        self.assertEqual(response.status_code, 200, response.get_json())
        info = response.get_json()
        rows = {row['key']: row for row in info['rows']}
        self.assertEqual(rows['sample_rate']['value'], '8000 Hz')
        self.assertEqual(rows['channels']['value'], '1 (مونو)')
        self.assertEqual(rows['duration']['value'], '0:01')
        self.assertIn('kbps', rows['bitrate']['value'])
        self.assertEqual(rows['privacy']['value'],
                         'لا توجد بيانات موقع أو جهاز ظاهرة')
        self.assertEqual(rows['privacy']['tone'], 'ok')

    def test_metadata_exif_reports_device_location_and_privacy(self):
        import struct as st

        def entry(tag, typ, count, raw):
            return st.pack('<HHI', tag, typ, count) + raw

        def inline_long(value):
            return st.pack('<I', value)

        make = b'Samsung\x00'
        model = b'SM-G991B\x00'
        software = b'Android 14\x00'
        date_time = b'2025:03:04 05:06:07\x00'
        lat = [24, 42, 48]
        lon = [46, 40, 12]
        lat_raw = b''.join(st.pack('<II', value, 1) for value in lat)
        lon_raw = b''.join(st.pack('<II', value, 1) for value in lon)
        ifd0 = [
            entry(0x010F, 2, len(make), st.pack('<I', 182)),
            entry(0x0110, 2, len(model), st.pack('<I', 190)),
            entry(0x0131, 2, len(software), st.pack('<I', 199)),
            entry(0x0132, 2, len(date_time), st.pack('<I', 210)),
            entry(0x8769, 4, 1, inline_long(86)),
            entry(0x8825, 4, 1, inline_long(128)),
        ]
        exif_ifd = [
            entry(0x9003, 2, len(date_time), st.pack('<I', 230)),
            entry(0xA002, 4, 1, inline_long(4000)),
            entry(0xA003, 4, 1, inline_long(3000)),
        ]
        gps_ifd = [
            entry(0x0001, 2, 2, b'N\x00\x00\x00'),
            entry(0x0002, 5, 3, st.pack('<I', 250)),
            entry(0x0003, 2, 2, b'E\x00\x00\x00'),
            entry(0x0004, 5, 3, st.pack('<I', 274)),
        ]
        def pack_ifd(items):
            return (st.pack('<H', len(items))
                    + b''.join(items)
                    + st.pack('<I', 0))
        tiff = (b'II*\x00\x08\x00\x00\x00'
                + pack_ifd(ifd0) + pack_ifd(exif_ifd) + pack_ifd(gps_ifd)
                + make + model + software + date_time + date_time
                + lat_raw + lon_raw)
        self.assertEqual(len(tiff), 298)
        payload = b'Exif\x00\x00' + tiff
        jpeg = (b'\xff\xd8\xff\xe1'
                + st.pack('>H', len(payload) + 2) + payload + b'\xff\xd9')
        path = os.path.join(self.tmp, 'صورة.jpg')
        with open(path, 'wb') as handle:
            handle.write(jpeg)
        response = self.client.post('/api/tools/file_metadata/analyze',
                                    json={'path': path})
        self.assertEqual(response.status_code, 200, response.get_json())
        info = response.get_json()
        rows = {row['key']: row for row in info['rows']}
        self.assertEqual(rows['taken']['value'], '2025-03-04 05:06:07')
        self.assertEqual(rows['dimensions']['value'], '4000 × 3000')
        self.assertEqual(rows['device']['value'], 'Samsung SM-G991B')
        self.assertEqual(rows['software']['value'], 'Android 14')
        self.assertEqual(rows['gps']['value'],
                         '24.713333° N, 46.670000° E')
        self.assertEqual(rows['privacy']['tone'], 'warn')
        self.assertIn('موقع جغرافي', rows['privacy']['value'])
        self.assertIn('بيانات جهاز/كاميرا', rows['privacy']['value'])
        self.assertEqual(info['media']['date_taken'], '2025-03-04 05:06:07')

    def test_metadata_tool_treats_zip_as_file_without_extracting(self):
        archive = os.path.join(self.tmp, 'بيانات.zip')
        with zipfile.ZipFile(archive, 'w') as zf:
            zf.writestr('داخل.txt', 'x')
        analyzed = self.client.post('/api/tools/file_metadata/analyze',
                                    json={'path': archive})
        self.assertEqual(analyzed.status_code, 200, analyzed.get_json())
        info = analyzed.get_json()
        self.assertEqual(info['kind'], 'file')
        self.assertEqual(info['path'], archive)
        self.assertEqual(info['size'], os.path.getsize(archive))
        self.assertEqual(info['extension'], '.zip')
        type_rows = [row for row in info['rows'] if row['key'] == 'type']
        self.assertEqual(type_rows[0]['value'], 'ملف ZIP')
        self.assertNotIn('archive', info)

    def test_mp3_checker_scans_damaged_and_deletes_only_damaged(self):
        root = os.path.join(self.tmp, 'فحص')
        nested = os.path.join(root, 'فرعي')
        os.makedirs(nested)
        good = os.path.join(root, 'سليم.mp3')
        good_nested = os.path.join(nested, 'سليم2.mp3')
        _make_mp3(good, 440)
        _make_mp3(good_nested, 550)
        truncated = os.path.join(root, 'مقطوع.mp3')
        with open(good, 'rb') as handle:
            data = handle.read()
        with open(truncated, 'wb') as handle:
            handle.write(data[:max(64, len(data) // 2)])
        junk = os.path.join(root, 'تالف.mp3')
        with open(junk, 'wb') as handle:
            handle.write(b'not an mp3 file ' * 100)
        outside = os.path.join(self.tmp, 'خارجي.mp3')
        with open(outside, 'wb') as handle:
            handle.write(b'junk outside')
        total = 4

        analyzed = self.client.post('/api/tools/mp3_checker/analyze',
                                    json={'path': root})
        self.assertEqual(analyzed.status_code, 200, analyzed.get_json())
        info = analyzed.get_json()
        self.assertEqual(info['mp3_count'], total)
        self.assertEqual(info['rows'][0]['label'], 'ملفات MP3')

        response = self.client.post('/api/tools/mp3_checker/run', json={
            'path': root, 'options': {'recursive': True},
        })
        self.assertEqual(response.status_code, 200, response.get_json())
        snap = self._wait_job(response.get_json()['job_id'])
        self.assertEqual(snap['status'], 'done', snap)
        result = snap['result']
        self.assertEqual(result['tool_id'], 'mp3_checker')
        self.assertEqual(result['checked'], total)
        self.assertEqual(result['healthy'], 2)
        self.assertEqual(result['damaged_count'], 2)
        damaged_paths = {item['path'] for item in result['damaged']}
        self.assertEqual(damaged_paths, {truncated, junk})
        self.assertTrue(all(item['reason'] for item in result['damaged']))
        rows = {row['key']: row for row in result['summary']['rows']}
        self.assertEqual(rows['damaged']['value'], '2')
        self.assertEqual(rows['damaged']['tone'], 'warn')

        # Deep mode reaches the same damaged files while walking all frames.
        deep_run = self.client.post('/api/tools/mp3_checker/run', json={
            'path': root, 'options': {'recursive': True, 'deep': True},
        })
        self.assertEqual(deep_run.status_code, 200, deep_run.get_json())
        deep_snap = self._wait_job(deep_run.get_json()['job_id'])
        self.assertEqual(deep_snap['status'], 'done', deep_snap)
        self.assertEqual(deep_snap['result']['damaged_count'], 2)
        self.assertIn('فحص عميق', deep_snap['result']['summary']['note'])

        # Non-recursive scan skips the nested valid file.
        response = self.client.post('/api/tools/mp3_checker/run', json={
            'path': root, 'options': {'recursive': False},
        })
        snap = self._wait_job(response.get_json()['job_id'])
        self.assertEqual(snap['result']['checked'], 3)
        self.assertEqual(snap['result']['healthy'], 1)

        delete = self.client.post('/api/tools/mp3_checker/delete', json={
            'path': root, 'files': [truncated, junk, good, outside],
        })
        self.assertEqual(delete.status_code, 200, delete.get_json())
        deleted = delete.get_json()
        self.assertEqual(set(deleted['deleted']), {truncated, junk})
        self.assertEqual(deleted['deleted_count'], 2)
        failed_paths = {item['path'] for item in deleted['failed']}
        self.assertIn(good, failed_paths)
        self.assertIn(outside, failed_paths)
        self.assertFalse(os.path.exists(truncated))
        self.assertFalse(os.path.exists(junk))
        self.assertTrue(os.path.isfile(good))
        self.assertTrue(os.path.isfile(outside))

        bad_list = self.client.post('/api/tools/mp3_checker/delete', json={
            'path': root, 'files': [],
        })
        self.assertEqual(bad_list.status_code, 400)
        missing = self.client.post('/api/tools/mp3_checker/delete', json={
            'path': os.path.join(self.tmp, 'nope'), 'files': [good],
        })
        self.assertEqual(missing.status_code, 400)
        non_mp3 = os.path.join(self.tmp, 'نص.txt')
        with open(non_mp3, 'w', encoding='utf-8') as handle:
            handle.write('x')
        rejected = self.client.post('/api/tools/mp3_checker/analyze',
                                    json={'path': non_mp3})
        self.assertEqual(rejected.status_code, 400)

    def test_mp3_checker_reports_empty_folder_and_single_file(self):
        root = os.path.join(self.tmp, 'فارغ')
        os.makedirs(root)
        response = self.client.post('/api/tools/mp3_checker/run', json={
            'path': root, 'options': {'recursive': True},
        })
        self.assertEqual(response.status_code, 200, response.get_json())
        snap = self._wait_job(response.get_json()['job_id'])
        self.assertEqual(snap['status'], 'done', snap)
        self.assertEqual(snap['result']['checked'], 0)
        self.assertIn('لم يتم العثور', snap['result']['summary']['note'])

        good = os.path.join(self.tmp, 'ملف.mp3')
        _make_mp3(good, 330)
        response = self.client.post('/api/tools/mp3_checker/run', json={
            'path': good, 'options': {'recursive': True},
        })
        snap = self._wait_job(response.get_json()['job_id'])
        self.assertEqual(snap['status'], 'done', snap)
        self.assertEqual(snap['result']['checked'], 1)
        self.assertEqual(snap['result']['healthy'], 1)
        self.assertEqual(snap['result']['damaged_count'], 0)
        self.assertEqual(snap['result']['summary']['rows'][1]['tone'], 'ok')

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

    def _make_zip(self, zip_path, files):
        with zipfile.ZipFile(zip_path, 'w', compression=zipfile.ZIP_DEFLATED) as zf:
            for name, source in files.items():
                zf.write(source, name)

    def test_zip_analyze_and_overwrite_returns_same_zip(self):
        source = os.path.join(self.tmp, 'zip_src')
        nested = os.path.join(source, 'فرع')
        os.makedirs(nested)
        first = os.path.join(source, 'أول.mp3')
        second = os.path.join(nested, 'ثاني.mp3')
        _make_mp3(first, 440)
        _make_mp3(second, 660)
        archive = os.path.join(self.tmp, 'حزمة.zip')
        self._make_zip(archive, {'أول.mp3': first, 'فرع/ثاني.mp3': second})

        analyzed = self.client.post('/api/tools/audio_compressor/analyze',
                                    json={'path': archive})
        self.assertEqual(analyzed.status_code, 200, analyzed.get_json())
        info = analyzed.get_json()
        self.assertEqual(info['total_files'], 2)
        self.assertEqual(info['root'], archive)
        self.assertEqual(info['archive'], archive)

        response = self.client.post('/api/tools/audio_compressor/run', json={
            'path': archive,
            'options': {
                'bitrate': 32, 'sample_rate': 16000, 'channels': 1,
                'quality': 9, 'speed': 1.0, 'output_mode': 'overwrite',
            },
        })
        self.assertEqual(response.status_code, 200, response.get_json())
        snap = self._wait_job(response.get_json()['job_id'])
        self.assertEqual(snap['status'], 'done', snap)
        result = snap['result']
        self.assertEqual(result['root'], archive)
        self.assertEqual(result['output_dir'], archive)
        self.assertNotIn('_tool_zip_', json.dumps(result, ensure_ascii=False))
        self.assertTrue(os.path.isfile(archive))
        with zipfile.ZipFile(archive) as zf:
            names = zf.namelist()
            self.assertIn('أول.mp3', names)
            self.assertIn('فرع/ثاني.mp3', names)
            self.assertFalse(any('.tmp' in name for name in names))
            self.assertGreater(zf.getinfo('أول.mp3').file_size, 0)
            self.assertGreater(zf.getinfo('فرع/ثاني.mp3').file_size, 0)

    def test_zip_comp_mode_writes_sibling_archive(self):
        source = os.path.join(self.tmp, 'zip_comp_src')
        os.makedirs(source)
        first = os.path.join(source, 'صوت.mp3')
        _make_mp3(first, 440)
        archive = os.path.join(self.tmp, 'الحزمة.zip')
        self._make_zip(archive, {'صوت.mp3': first})
        with open(archive, 'rb') as handle:
            before_bytes = handle.read()
        response = self.client.post('/api/tools/audio_compressor/run', json={
            'path': archive,
            'options': {
                'bitrate': 32, 'sample_rate': 16000, 'channels': 1,
                'quality': 9, 'speed': 1.0, 'output_mode': 'comp',
            },
        })
        self.assertEqual(response.status_code, 200, response.get_json())
        snap = self._wait_job(response.get_json()['job_id'])
        self.assertEqual(snap['status'], 'done', snap)
        result = snap['result']
        expected = os.path.join(self.tmp, 'الحزمة_comp.zip')
        self.assertEqual(result['output_dir'], expected)
        self.assertEqual(result['output_archive'], expected)
        self.assertTrue(os.path.isfile(expected))
        with open(archive, 'rb') as handle:
            self.assertEqual(handle.read(), before_bytes)
        with zipfile.ZipFile(expected) as zf:
            self.assertIn('صوت.mp3', zf.namelist())
            self.assertGreater(zf.getinfo('صوت.mp3').file_size, 0)

    def test_zip_traversal_is_rejected(self):
        archive = os.path.join(self.tmp, 'bad.zip')
        with zipfile.ZipFile(archive, 'w') as zf:
            zf.writestr('../خارج.txt', 'bad')
        response = self.client.post('/api/tools/audio_compressor/analyze',
                                    json={'path': archive})
        self.assertEqual(response.status_code, 400)
        self.assertFalse(os.path.exists(os.path.join(self.tmp, 'خارج.txt')))

    def test_original_defaults_keep_valid_audio(self):
        root = os.path.join(self.tmp, 'original_defaults')
        os.makedirs(root)
        target = os.path.join(root, 'كما-الأصل.mp3')
        _make_mp3(target, 440)
        response = self.client.post('/api/tools/audio_compressor/run', json={
            'path': root, 'options': {},
        })
        self.assertEqual(response.status_code, 200, response.get_json())
        snap = self._wait_job(response.get_json()['job_id'])
        self.assertEqual(snap['status'], 'done', snap)
        self.assertEqual(snap['options']['bitrate'], 0)
        self.assertEqual(snap['options']['quality'], -1)
        self.assertTrue(os.path.isfile(target))
        self.assertGreater(os.path.getsize(target), 0)
        self.assertFalse(os.path.exists(target + '.tmp.mp3'))

    def test_single_mp3_file_target(self):
        target = os.path.join(self.tmp, 'واحد.mp3')
        _make_mp3(target, 440)
        response = self.client.post('/api/tools/audio_compressor/analyze',
                                    json={'path': target})
        self.assertEqual(response.status_code, 200, response.get_json())
        self.assertEqual(response.get_json()['total_files'], 1)

    def test_single_file_comp_writes_sibling_mp3_without_folder(self):
        target = os.path.join(self.tmp, 'مفرد.mp3')
        _make_mp3(target, 440)
        with open(target, 'rb') as handle:
            original = handle.read()
        response = self.client.post('/api/tools/audio_compressor/run', json={
            'path': target,
            'options': {'bitrate': 64, 'output_mode': 'comp'},
        })
        self.assertEqual(response.status_code, 200, response.get_json())
        snap = self._wait_job(response.get_json()['job_id'])
        self.assertEqual(snap['status'], 'done', snap)
        result = snap['result']
        expected = os.path.join(self.tmp, 'مفرد_comp.mp3')
        self.assertTrue(os.path.isfile(expected), expected)
        self.assertFalse(os.path.isdir(os.path.join(self.tmp, 'مفرد_comp')))
        self.assertEqual(result['output_file'], expected)
        self.assertEqual(result['output_dir'], '')
        self.assertEqual(_probe_codec(expected), 'mp3')
        with open(target, 'rb') as handle:
            self.assertEqual(handle.read(), original)
        self.assertFalse(os.path.exists(target + '.tmp.mp3'))
        self.assertFalse(os.path.exists(expected + '.tmp.mp3'))

    def test_single_non_mp3_comp_creates_sibling_mp3_and_keeps_source(self):
        target = os.path.join(self.tmp, 'تسجيل.wav')
        _make_audio(target, 440)
        response = self.client.post('/api/tools/audio_compressor/run', json={
            'path': target,
            'options': {'output_mode': 'comp'},
        })
        self.assertEqual(response.status_code, 200, response.get_json())
        snap = self._wait_job(response.get_json()['job_id'])
        self.assertEqual(snap['status'], 'done', snap)
        expected = os.path.join(self.tmp, 'تسجيل_comp.mp3')
        self.assertTrue(os.path.isfile(expected), expected)
        self.assertFalse(os.path.isdir(os.path.join(self.tmp, 'تسجيل_comp')))
        self.assertTrue(os.path.isfile(target))
        self.assertEqual(_probe_codec(expected), 'mp3')
        self.assertGreater(snap['result']['saved_bytes'], 0)

    def test_non_mp3_overwrite_converts_to_mp3_and_keeps_original(self):
        target = os.path.join(self.tmp, 'صوت.flac')
        _make_audio(target, 550)
        analyzed = self.client.post('/api/tools/audio_compressor/analyze',
                                    json={'path': target})
        self.assertEqual(analyzed.status_code, 200, analyzed.get_json())
        data = analyzed.get_json()
        self.assertEqual(data['total_files'], 1)
        self.assertEqual(data['non_mp3_files'], 1)
        self.assertEqual(data['mp3_files'], 0)
        response = self.client.post('/api/tools/audio_compressor/run', json={
            'path': target,
            'options': {'output_mode': 'overwrite', 'bitrate': 64},
        })
        self.assertEqual(response.status_code, 200, response.get_json())
        snap = self._wait_job(response.get_json()['job_id'])
        self.assertEqual(snap['status'], 'done', snap)
        expected = os.path.join(self.tmp, 'صوت.mp3')
        self.assertTrue(os.path.isfile(expected), expected)
        self.assertTrue(os.path.isfile(target))
        self.assertEqual(_probe_codec(expected), 'mp3')
        self.assertEqual(snap['result']['output_file'], expected)
        self.assertGreater(snap['result']['saved_bytes'], 0)

    def test_non_mp3_folder_comp_handles_name_collisions(self):
        root = os.path.join(self.tmp, 'مختلط')
        os.makedirs(root)
        _make_audio(os.path.join(root, 'أصل.wav'), 440)
        _make_audio(os.path.join(root, 'أصل.flac'), 550)
        _make_mp3(os.path.join(root, 'أصلي.mp3'), 660)
        response = self.client.post('/api/tools/audio_compressor/run', json={
            'path': root,
            'options': {'bitrate': 64, 'output_mode': 'comp'},
        })
        self.assertEqual(response.status_code, 200, response.get_json())
        snap = self._wait_job(response.get_json()['job_id'])
        self.assertEqual(snap['status'], 'done', snap)
        out_root = root + '_comp'
        for name in ('أصل.mp3', 'أصل_1.mp3', 'أصلي.mp3'):
            target = os.path.join(out_root, name)
            self.assertTrue(os.path.isfile(target), target)
            self.assertEqual(_probe_codec(target), 'mp3')
        self.assertFalse(any(name.endswith('.wav') or name.endswith('.flac')
                             for name in os.listdir(out_root)))

    def test_zip_with_non_mp3_converts_members_to_mp3(self):
        source = os.path.join(self.tmp, 'zip_audio')
        os.makedirs(source)
        first = os.path.join(source, 'صوت.wav')
        second = os.path.join(source, 'موسيقى.flac')
        _make_audio(first, 440)
        _make_audio(second, 550)
        archive = os.path.join(self.tmp, 'أصوات.zip')
        self._make_zip(archive, {'صوت.wav': first, 'فرع/موسيقى.flac': second})
        response = self.client.post('/api/tools/audio_compressor/run', json={
            'path': archive,
            'options': {'bitrate': 64, 'output_mode': 'overwrite'},
        })
        self.assertEqual(response.status_code, 200, response.get_json())
        snap = self._wait_job(response.get_json()['job_id'])
        self.assertEqual(snap['status'], 'done', snap)
        with zipfile.ZipFile(archive) as zf:
            names = set(zf.namelist())
            self.assertIn('صوت.mp3', names)
            self.assertIn('فرع/موسيقى.mp3', names)
            self.assertIn('صوت.wav', names)
            self.assertGreater(zf.getinfo('صوت.mp3').file_size, 0)
            self.assertGreater(zf.getinfo('فرع/موسيقى.mp3').file_size, 0)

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
