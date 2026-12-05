"""Exercise the real ffmpeg mix, not just the generated command."""
import io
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
        self.patch = mock.patch.object(project, 'TTS_CACHE_DIR', str(self.cache))
        self.patch.start()
        project.setup_tts_cache()
        self.voice = self.root / 'voice.wav'
        self.background = self.root / 'background.wav'
        self.intro = self.root / 'intro.wav'
        tone(self.voice, 440, 0.4, amplitude=0.06)
        tone(self.background, 1000, 0.09, amplitude=0.25, rate=32000, channels=2)
        tone(self.intro, 0, 0.3, rate=48000, channels=2)
        self.saved_settings = dict(project.APP_INDEX_SETTINGS)
        self.active = project.ACTIVE_THREAD
        project.ACTIVE_THREAD = None
        project.reset_state()
        self.client = project.app.test_client()

    def tearDown(self):
        project.APP_INDEX_SETTINGS = self.saved_settings
        project.ACTIVE_THREAD = self.active
        project.reset_state()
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
        cached = self.cache / 'background_audio.bin'
        self.assertEqual(cached.read_bytes(), data)
        bad = self.client.post('/api/tts/background', data={
            'file': (io.BytesIO(b'not audio'), 'broken.mp3')})
        self.assertEqual(bad.status_code, 400, bad.get_json())
        self.assertEqual(cached.read_bytes(), data)
        self.assertEqual(list(self.cache.glob('background_*.tmp')), [])

    def test_upload_cannot_replace_file_while_busy(self):
        with mock.patch.object(project, 'busy_worker_reason', return_value='busy'):
            response = self.client.post('/api/tts/background', data={
                'file': (io.BytesIO(self.background.read_bytes()), 'new.wav')})
        self.assertEqual(response.status_code, 409)
        self.assertFalse((self.cache / 'background_audio.bin').exists())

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
        shutil.copyfile(self.background, self.cache / 'background_audio.bin')
        with mock.patch.object(project.threading, 'Thread') as worker:
            response = self.client.post('/api/tts_index', json={
                'index': 'الفهرس', 'obfuscate': 'file',
                'background_audio': True, 'background_volume': 0.03})
        self.assertTrue(response.get_json().get('success'), response.get_json())
        args = worker.call_args.kwargs['args']
        self.assertEqual(args[5], 'file')
        self.assertEqual(args[-2:], (True, 0.03))

    def test_worker_combines_both_features_and_cleans_chunks(self):
        shutil.copyfile(self.background, self.cache / 'background_audio.bin')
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
