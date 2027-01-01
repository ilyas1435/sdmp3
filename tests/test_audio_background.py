"""Exercise the real ffmpeg mix, not just the generated command."""
import io
import json
import os
import math
from pathlib import Path
import shutil
import struct
import subprocess
import tempfile
import unittest
import wave
from unittest import mock

import project
import sdmp3_state


def tone(path, frequency, duration, amplitude=0.1, rate=24000, channels=1):
    samples = bytearray()
    for i in range(round(rate * duration)):
        value = round(32767 * amplitude * math.sin(2 * math.pi * frequency * i / rate))
        samples.extend(struct.pack('<h', value) * channels)
    with wave.open(str(path), 'wb') as output:
        output.setparams((channels, 2, rate, 0, 'NONE', 'not compressed'))
        output.writeframes(samples)


def decode(path):
    output = subprocess.run([
        'ffmpeg', '-v', 'error', '-i', str(path), '-f', 's16le',
        '-ac', '1', '-ar', '24000', '-',
    ], check=True, capture_output=True, timeout=20).stdout
    return [value[0] / 32768 for value in struct.iter_unpack('<h', output)]


def amplitude(samples, frequency, start, end):
    region = samples[round(start * 24000):round(end * 24000)]
    real = sum(value * math.cos(2 * math.pi * frequency * i / 24000)
               for i, value in enumerate(region))
    imag = sum(value * math.sin(2 * math.pi * frequency * i / 24000)
               for i, value in enumerate(region))
    return 2 * math.hypot(real, imag) / len(region)


@unittest.skipUnless(shutil.which('ffmpeg'), 'ffmpeg is required for audio integration tests')
class AudioBackgroundTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="sdmp3-audio-'")
        self.root = Path(self.temp.name)
        self.cache = self.root / 'cache'
        self.state = self.root / 'state'
        self.patch = mock.patch.object(project, 'TTS_CACHE_DIR', str(self.cache))
        self.patch.start()
        self.state_patch = mock.patch.object(sdmp3_state, 'STATE_DIR', str(self.state))
        self.state_patch.start()
        project.setup_tts_cache()
        self.voice = self.root / 'voice.wav'
        self.background = self.root / 'background.wav'
        self.intro = self.root / 'intro.wav'
        tone(self.voice, 440, 0.4, amplitude=0.06)
        tone(self.background, 1000, 0.09, amplitude=0.25, rate=32000, channels=2)
        tone(self.intro, 0, 0.3, rate=48000, channels=2)
        self.saved_settings = dict(project.APP_INDEX_SETTINGS)
        project.APP_INDEX_SETTINGS = dict(sdmp3_state.DEFAULT_INDEX_SETTINGS)
        self.active = project.ACTIVE_THREAD
        project.ACTIVE_THREAD = None
        project.reset_state()
        self.client = project.app.test_client()

    def tearDown(self):
        project.APP_INDEX_SETTINGS = self.saved_settings
        project.ACTIVE_THREAD = self.active
        project.reset_state()
        self.state_patch.stop()
        self.patch.stop()
        self.temp.cleanup()

    def mix(self, name='out.mp3', **kwargs):
        out = self.root / name
        project.combine_mp3_chunks([str(self.voice)] * 2, str(out), **kwargs)
        return decode(out)

    def test_background_loops_to_end_at_default_gain_without_quieting_voice(self):
        result = self.mix(background_audio_path=str(self.background))
        self.assertAlmostEqual(len(result) / 24000, 0.8, delta=0.06)
        # Standard stereo -> mono downmix adds sqrt(2) for identical channels.
        self.assertAlmostEqual(amplitude(result, 1000, 0.5, 0.75), 0.005 * math.sqrt(2), delta=0.0015)
        self.assertAlmostEqual(amplitude(result, 440, 0.5, 0.75), 0.06, delta=0.007)

    def test_background_does_not_play_during_custom_intro(self):
        result = self.mix(
            obfuscate=True, custom_audio_path=str(self.intro),
            background_audio_path=str(self.background))
        self.assertAlmostEqual(len(result) / 24000, 1.1, delta=0.07)
        self.assertLess(max(abs(value) for value in result[:round(0.2 * 24000)]), 0.0002)
        self.assertAlmostEqual(amplitude(result, 1000, 0.5, 1.0), 0.005 * math.sqrt(2), delta=0.0015)

    def test_noise_intro_is_not_mixed_with_background_either(self):
        def silence(path, **kwargs):
            shutil.copyfile(self.intro, path)
        with mock.patch.object(project, 'generate_static_noise', side_effect=silence) as noise:
            result = self.mix(obfuscate=True, background_audio_path=str(self.background))
        noise.assert_called_once()
        self.assertLess(max(abs(value) for value in result[:round(0.2 * 24000)]), 0.0002)
        self.assertGreater(amplitude(result, 1000, 0.5, 1), 0.003)

    def test_volume_control_and_zero_volume(self):
        louder = self.mix('louder.mp3', background_audio_path=str(self.background), background_volume=0.1)
        silent = self.mix('silent.mp3', background_audio_path=str(self.background), background_volume=0)
        self.assertAlmostEqual(amplitude(louder, 1000, 0.5, 0.75), 0.025 * math.sqrt(2), delta=0.004)
        self.assertLess(amplitude(silent, 1000, 0.5, 0.75), 0.0003)

    def test_no_background_keeps_existing_intro_mode(self):
        tone(self.intro, 0, 0.3)
        result = self.mix(obfuscate=True, custom_audio_path=str(self.intro))
        self.assertAlmostEqual(len(result) / 24000, 1.1, delta=0.06)
        self.assertLess(max(abs(value) for value in result[:round(0.2 * 24000)]), 0.0002)

    def test_failed_mix_removes_partial_output(self):
        out = self.root / 'partial.mp3'
        def fail(cmd, **kwargs):
            out.write_bytes(b'partial')
            raise RuntimeError('failed mix')
        with mock.patch.object(project, '_run_ffmpeg', side_effect=fail):
            with self.assertRaisesRegex(RuntimeError, 'failed mix'):
                project.combine_mp3_chunks([str(self.voice)], str(out),
                                           background_audio_path=str(self.background))
        self.assertFalse(out.exists())

    def test_invalid_gains_are_rejected(self):
        for value in (-0.01, 1.01, 'nan', 'inf', None, True, ''):
            with self.subTest(value=value), self.assertRaises(ValueError):
                project.background_volume_value(value)

    def test_upload_validates_audio_and_preserves_previous_file_on_failure(self):
        data = self.background.read_bytes()
        response = self.client.post('/api/tts/background', data={
            'file': (io.BytesIO(data), 'خلفية.wav')})
        self.assertEqual(response.status_code, 200, response.get_json())
        cached = Path(project.tts_background_audio_path())
        self.assertEqual(cached.read_bytes(), data)
        self.assertFalse((self.cache / 'background_audio.bin').exists())
        self.assertEqual(project.tts_background_audio_path(),
                         os.path.join(str(self.state), sdmp3_state.TTS_BACKGROUND_FILE))
        settings = self.client.get('/api/index_settings').get_json()['settings']
        self.assertEqual(settings['background_name'], 'خلفية.wav')
        bad = self.client.post('/api/tts/background', data={
            'file': (io.BytesIO(b'not audio'), 'broken.mp3')})
        self.assertEqual(bad.status_code, 400, bad.get_json())
        self.assertEqual(cached.read_bytes(), data)
        self.assertEqual(list(self.state.glob('*.tmp')), [])
        # Replacing overwrites the one fixed file in place; no second copy remains.
        replacement = self.root / 'replacement.wav'
        tone(replacement, 500, 0.08, amplitude=0.2, rate=32000, channels=2)
        data2 = replacement.read_bytes()
        replaced = self.client.post('/api/tts/background', data={
            'file': (io.BytesIO(data2), 'بديل.wav')})
        self.assertEqual(replaced.status_code, 200, replaced.get_json())
        self.assertEqual(cached.read_bytes(), data2)
        self.assertEqual([p.name for p in self.state.iterdir()
                          if p.name.startswith(sdmp3_state.TTS_BACKGROUND_FILE)],
                         [sdmp3_state.TTS_BACKGROUND_FILE])
        settings = self.client.get('/api/index_settings').get_json()['settings']
        self.assertEqual(settings['background_name'], 'بديل.wav')

    def test_background_survives_restart_and_name_restores(self):
        data = self.background.read_bytes()
        self.assertEqual(self.client.post('/api/tts/background', data={
            'file': (io.BytesIO(data), 'خلفية-دائمة.wav')}).status_code, 200)
        saved = self.client.post('/api/index_settings', json={
            'background_audio': True, 'background_volume': 0.04})
        self.assertEqual(saved.status_code, 200, saved.get_json())
        # Simulate a new process: rebuild in-memory settings from the state file.
        fresh = sdmp3_state.load_index_settings()
        self.assertTrue(fresh['background_audio'])
        self.assertAlmostEqual(fresh['background_volume'], 0.04)
        self.assertEqual(fresh['background_name'], 'خلفية-دائمة.wav')
        self.assertTrue(Path(project.tts_background_audio_path()).is_file())
        project.APP_INDEX_SETTINGS = fresh
        payload = self.client.get('/api/index_settings').get_json()['settings']
        self.assertEqual(payload['background_name'], 'خلفية-دائمة.wav')
        with mock.patch.object(project.threading, 'Thread') as worker:
            response = self.client.post('/api/tts_index', json={
                'index': 'الفهرس', 'background_audio': True})
        self.assertEqual(response.status_code, 200, response.get_json())
        worker.assert_called_once()

    def test_upload_cannot_replace_file_while_busy(self):
        with mock.patch.object(project, 'busy_worker_reason', return_value='busy'):
            response = self.client.post('/api/tts/background', data={
                'file': (io.BytesIO(self.background.read_bytes()), 'new.wav')})
        self.assertEqual(response.status_code, 409)
        self.assertFalse(Path(project.tts_background_audio_path()).exists())

    def test_missing_background_file_does_not_claim_a_saved_name(self):
        Path(project.tts_background_audio_path()).parent.mkdir(parents=True, exist_ok=True)
        project.APP_INDEX_SETTINGS['background_name'] = 'stale.wav'
        payload = self.client.get('/api/index_settings').get_json()['settings']
        self.assertEqual(payload['background_name'], '')

    def test_route_requires_upload_and_checks_volume_before_starting(self):
        with mock.patch.object(project.threading, 'Thread') as worker:
            for body in (
                {'background_audio': True},
                {'background_volume': 'nan'},
                {'background_audio': 'false'},
            ):
                response = self.client.post('/api/tts_index', json={'index': 'الفهرس', **body})
                self.assertEqual(response.status_code, 400, response.get_json())
            worker.assert_not_called()

    def test_route_passes_background_options_separately_from_intro(self):
        target = Path(project.tts_background_audio_path()); target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(self.background, target)
        with mock.patch.object(project.threading, 'Thread') as worker:
            response = self.client.post('/api/tts_index', json={
                'index': 'الفهرس', 'obfuscate': 'file',
                'background_audio': True, 'background_volume': 0.03})
        self.assertTrue(response.get_json().get('success'), response.get_json())
        args = worker.call_args.kwargs['args']
        self.assertEqual(args[5], 'file')
        self.assertEqual(args[7:9], (True, 0.03))
        self.assertEqual(args[-2:], ('edge', 'taym'))

    def test_worker_combines_both_features_and_cleans_chunks(self):
        target = Path(project.tts_background_audio_path()); target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(self.background, target)
        shutil.copyfile(self.intro, self.cache / 'custom_audio.mp3')
        def synthesize(text, voice, rate, out_path):
            shutil.copyfile(self.voice, out_path)
        project.reset_state(status='copying', action='tts')
        with mock.patch.object(project, 'EDGE_TTS_AVAILABLE', True), \
                mock.patch.object(project, 'WAKELOCK_ENABLED', False), \
                mock.patch.object(project, 'synthesize_chunk_with_retry', side_effect=synthesize):
            project.tts_thread_task('نص الفهرس.', 'ar-AE-HamdanNeural', '+0%',
                                    'combined.mp3', 3000, 'file', None, True, 0.02)
        state = project.get_state_snapshot()
        self.assertEqual(state['status'], 'done', state)
        result = decode(self.cache / 'combined.mp3')
        self.assertLess(max(abs(value) for value in result[:round(0.2 * 24000)]), 0.0002)
        self.assertGreater(amplitude(result, 1000, 0.4, 0.6), 0.003)
        self.assertEqual(list(self.cache.glob('chunk_*.mp3')), [])

    def test_destination_tts_file_receives_random_timestamp_spoof(self):
        destination = self.root / 'card'
        destination.mkdir()
        project.reset_state(status='copying', action='tts')
        with mock.patch.object(project, 'EDGE_TTS_AVAILABLE', True), \
                mock.patch.object(project, 'WAKELOCK_ENABLED', False), \
                mock.patch.object(project, 'synthesize_chunk_with_retry',
                                  side_effect=lambda text, voice, rate, path:
                                  shutil.copyfile(self.voice, path)), \
                mock.patch.object(project, 'random_spoof_timestamp', return_value=1700000000), \
                mock.patch.object(project, 'apply_spoof_time', return_value=True) as apply_time:
            project.tts_thread_task('فهرس', 'ar-AE-HamdanNeural', '+0%',
                                    'JOC_Index.mp3', 3000, False, str(destination))
        saved_file = destination / 'JOC_Index.mp3'
        apply_time.assert_called_once_with(str(saved_file), 1700000000)
        state = project.get_state_snapshot()
        self.assertEqual(state['status'], 'done', state)
        self.assertEqual(state['spoof_total'], 1)
        self.assertEqual(state['spoof_done'], 1)
        self.assertEqual(state['spoof_error'], '')

    def test_timestamp_spoof_failure_is_reported_without_losing_audio(self):
        destination = self.root / 'card'
        destination.mkdir()
        project.reset_state(status='copying', action='tts')
        with mock.patch.object(project, 'EDGE_TTS_AVAILABLE', True), \
                mock.patch.object(project, 'WAKELOCK_ENABLED', False), \
                mock.patch.object(project, 'synthesize_chunk_with_retry',
                                  side_effect=lambda text, voice, rate, path:
                                  shutil.copyfile(self.voice, path)), \
                mock.patch.object(project, 'apply_spoof_time', return_value=False):
            project.tts_thread_task('فهرس', 'ar-AE-HamdanNeural', '+0%',
                                    'JOC_Index.mp3', 3000, False, str(destination))
        state = project.get_state_snapshot()
        self.assertEqual(state['status'], 'done', state)
        self.assertTrue((destination / 'JOC_Index.mp3').is_file())
        self.assertEqual(state['spoof_done'], 0)
        self.assertIn('تعذر تمويه', state['spoof_error'])

    def test_downloaded_tts_does_not_change_its_timestamp(self):
        project.reset_state(status='copying', action='tts')
        with mock.patch.object(project, 'EDGE_TTS_AVAILABLE', True), \
                mock.patch.object(project, 'WAKELOCK_ENABLED', False), \
                mock.patch.object(project, 'synthesize_chunk_with_retry',
                                  side_effect=lambda text, voice, rate, path:
                                  shutil.copyfile(self.voice, path)), \
                mock.patch.object(project, 'apply_spoof_time') as apply_time:
            project.tts_thread_task('فهرس', 'ar-AE-HamdanNeural', '+0%',
                                    'JOC_Index.mp3', 3000)
        apply_time.assert_not_called()
        state = project.get_state_snapshot()
        self.assertEqual(state['spoof_total'], 0)
        self.assertEqual(state['tts_saved_path'], '')

    def test_speechify_worker_uses_selected_voice_and_merges_chunks(self):
        seen = []
        def synth(text, voice, out_path, api_key):
            seen.append((text, voice, api_key))
            shutil.copyfile(self.voice, out_path)
        project.reset_state(status='copying', action='tts')
        with mock.patch.object(project, 'get_speechify_api_key', return_value='sk-test'), \
                mock.patch.object(project, 'WAKELOCK_ENABLED', False), \
                mock.patch.object(project, 'synthesize_speechify_chunk_with_retry',
                                  side_effect=synth):
            project.tts_thread_task('فهرس عربي', 'jad', '+0%', 'speechify.mp3',
                                    3000, False, None, False, 0.02,
                                    'speechify', 'jad')
        state = project.get_state_snapshot()
        self.assertEqual(state['status'], 'done', state)
        self.assertEqual(state['tts_name'], 'speechify.mp3')
        self.assertTrue((self.cache / 'speechify.mp3').is_file())
        self.assertTrue(seen)
        self.assertEqual(seen[0][1:], ('jad', 'sk-test'))
        self.assertEqual(list(self.cache.glob('chunk_*.mp3')), [])

    def test_speechify_route_requires_key_and_passes_engine_to_worker(self):
        with mock.patch.object(project, 'get_speechify_api_key', return_value=''):
            missing = self.client.post('/api/tts_index', json={
                'index': 'فهرس', 'engine': 'speechify', 'voice': 'taym'})
        self.assertEqual(missing.status_code, 400)
        self.assertIn('مفتاح Speechify', missing.get_json()['error'])
        with mock.patch.object(project, 'get_speechify_api_key', return_value='sk'), \
                mock.patch.object(project.threading, 'Thread') as worker:
            response = self.client.post('/api/tts_index', json={
                'index': 'فهرس', 'engine': 'speechify',
                'speechify_voice': 'taym', 'voice': 'ignored'})
        self.assertEqual(response.status_code, 200, response.get_json())
        args = worker.call_args.kwargs['args']
        self.assertEqual(args[1], 'taym')
        self.assertEqual(args[-2:], ('speechify', 'taym'))

    def test_background_settings_are_saved_and_invalid_gain_is_reported(self):
        with mock.patch.object(sdmp3_state, 'STATE_DIR', str(self.root)):
            response = self.client.post('/api/index_settings', json={
                'background_audio': True, 'background_volume': 0.02})
            self.assertEqual(response.status_code, 200)
            loaded = sdmp3_state.load_index_settings()
            self.assertEqual(loaded['background_volume'], 0.02)
            self.assertIs(loaded['background_audio'], True)
            bad = self.client.post('/api/index_settings', json={'background_volume': 'nan'})
            self.assertEqual(bad.status_code, 400)


class SpeechifySettingsTests(unittest.TestCase):
    """Key storage, engine metadata and Speechify request shape (no network)."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="sdmp3-speechify-")
        self.state_dir = self.temp.name
        self.state_patch = mock.patch.object(sdmp3_state, 'STATE_DIR', self.state_dir)
        self.state_patch.start()
        self.saved_settings = dict(project.APP_INDEX_SETTINGS)
        project.APP_INDEX_SETTINGS = dict(sdmp3_state.DEFAULT_INDEX_SETTINGS)
        self.env_patch = mock.patch.dict(os.environ, {}, clear=False)
        self.env_patch.start()
        os.environ.pop('SPEECHIFY_API_KEY', None)
        self.client = project.app.test_client()

    def tearDown(self):
        project.APP_INDEX_SETTINGS = self.saved_settings
        self.env_patch.stop()
        self.state_patch.stop()
        self.temp.cleanup()

    def test_defaults_and_metadata_expose_taym_first_with_edge_default(self):
        self.assertEqual(sdmp3_state.DEFAULT_INDEX_SETTINGS['tts_engine'], 'edge')
        self.assertEqual(sdmp3_state.DEFAULT_INDEX_SETTINGS['speechify_voice'], 'taym')
        data = self.client.get('/api/tts/voices').get_json()
        self.assertEqual(data['default_engine'], 'edge')
        self.assertEqual(data['engines']['edge']['default_voice'], 'ar-AE-HamdanNeural')
        sp = data['engines']['speechify']
        self.assertEqual(sp['default_voice'], 'taym')
        self.assertEqual(sp['voice_order'], ['taym', 'jad', 'ismail'])
        self.assertEqual(set(sp['voices'].keys()), {'taym', 'jad', 'ismail'})
        self.assertEqual(sp['model'], 'simba-3.5')
        self.assertEqual(sp['language'], 'ar')
        self.assertFalse(sp['key_set'])

    def test_settings_accept_engine_and_speechify_voice_and_drop_bad_values(self):
        response = self.client.post('/api/index_settings', json={
            'tts_engine': 'speechify', 'speechify_voice': 'taym'})
        self.assertEqual(response.status_code, 200)
        saved = sdmp3_state.load_index_settings()
        self.assertEqual(saved['tts_engine'], 'speechify')
        self.assertEqual(saved['speechify_voice'], 'taym')
        self.client.post('/api/index_settings', json={
            'tts_engine': 'bad-engine', 'speechify_voice': 'aseel'})
        loaded = sdmp3_state.load_index_settings()
        self.assertEqual(loaded['tts_engine'], 'speechify')
        self.assertEqual(loaded['speechify_voice'], 'taym')

    def test_key_is_saved_0600_masked_and_never_returned(self):
        secret = 'sk_test_secret_value_123'
        response = self.client.post('/api/tts/speechify/key', json={'api_key': secret})
        self.assertEqual(response.status_code, 200)
        data = response.get_json()
        self.assertTrue(data['ok'])
        self.assertTrue(data['key_set'])
        self.assertEqual(data['key_source'], 'saved')
        self.assertNotIn(secret, response.get_data(as_text=True))
        voices = self.client.get('/api/tts/voices')
        self.assertNotIn(secret, voices.get_data(as_text=True))
        self.assertTrue(voices.get_json()['engines']['speechify']['key_set'])
        path = os.path.join(self.state_dir, sdmp3_state.TTS_CREDENTIALS_FILE)
        self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
        with open(path, encoding='utf-8') as fh:
            self.assertIn(secret, fh.read())
        gone = self.client.delete('/api/tts/speechify/key').get_json()
        self.assertFalse(gone['key_set'])
        self.assertFalse(project.get_speechify_api_key())

    def test_environment_key_takes_priority(self):
        self.client.post('/api/tts/speechify/key', json={'api_key': 'sk_saved'})
        with mock.patch.dict(os.environ, {'SPEECHIFY_API_KEY': 'sk_env'}):
            self.assertEqual(project.get_speechify_api_key(), 'sk_env')
            status = project.speechify_key_status()
            self.assertEqual(status, {'key_set': True, 'key_source': 'env'})

    def test_speechify_stream_request_body_and_headers(self):
        out = os.path.join(self.state_dir, 'chunk.mp3')
        captured = {}
        class Response:
            headers = {'Content-Type': 'audio/mpeg'}
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def read(self):
                captured['url'] = captured['req'].full_url
                captured['method'] = captured['req'].get_method()
                captured['auth'] = captured['req'].get_header('Authorization')
                captured['accept'] = captured['req'].get_header('Accept')
                captured['body'] = json.loads(captured['req'].data.decode('utf-8'))
                return b'ID3-audio-bytes'
        def fake_urlopen(req, timeout=None):
            captured['req'] = req
            captured['timeout'] = timeout
            return Response()
        with mock.patch.object(project.urllib.request, 'urlopen', side_effect=fake_urlopen):
            project.synthesize_speechify_chunk('نص عربي', 'jad', out, api_key='sk_live',
                                               timeout=30)
        self.assertEqual(captured['url'], 'https://api.speechify.ai/v1/audio/stream')
        self.assertEqual(captured['method'], 'POST')
        self.assertEqual(captured['auth'], 'Bearer sk_live')
        self.assertEqual(captured['accept'], 'audio/mpeg')
        self.assertEqual(captured['body'], {
            'input': 'نص عربي', 'voice_id': 'jad', 'model': 'simba-3.5', 'language': 'ar'})
        self.assertNotIn('rate', captured['body'])
        self.assertNotIn('voice_settings', captured['body'])
        with open(out, 'rb') as fh:
            self.assertEqual(fh.read(), b'ID3-audio-bytes')

    def test_http_errors_are_readable_and_never_include_the_key(self):
        body = io.BytesIO(b'{"error":{"code":"invalid_api_key","message":"bad key"}}')
        exc = project.urllib.error.HTTPError(
            'https://api.speechify.ai/v1/audio/stream', 401, 'Unauthorized', {}, body)
        err = project._speechify_error_from_http(exc)
        self.assertEqual(err.status, 401)
        self.assertIn('مفتاح Speechify غير صالح', str(err))
        self.assertNotIn('sk_secret', str(err))
        exc429 = project.urllib.error.HTTPError(
            'https://api.speechify.ai/v1/audio/stream', 429, 'Too Many Requests',
            {'Retry-After': '3'}, io.BytesIO(b'{}'))
        err429 = project._speechify_error_from_http(exc429)
        self.assertEqual(err429.status, 429)
        self.assertEqual(err429.retry_after, 3.0)
        self.assertIn('حد طلبات Speechify', str(err429))

    def test_connection_test_route_uses_arabic_male_voices_endpoint(self):
        seen = {}
        class Response:
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def read(self): return b'{"voices":[]}'
        def fake_urlopen(req, timeout=None):
            seen['url'] = req.full_url
            seen['auth'] = req.get_header('Authorization')
            return Response()
        with mock.patch.object(project.urllib.request, 'urlopen', side_effect=fake_urlopen):
            response = self.client.post('/api/tts/speechify/test', json={'api_key': 'sk_test'})
        self.assertEqual(response.status_code, 200, response.get_json())
        self.assertTrue(response.get_json()['ok'])
        self.assertIn('/v1/voices?', seen['url'])
        self.assertIn('locale=ar', seen['url'])
        self.assertIn('model=simba-3.5', seen['url'])
        self.assertIn('gender=male', seen['url'])
        self.assertEqual(seen['auth'], 'Bearer sk_test')
