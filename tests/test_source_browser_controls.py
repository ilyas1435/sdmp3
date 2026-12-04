"""Exercise source-browser selection in the rendered page."""
import os
from pathlib import Path
import json
import shutil
import subprocess
import tempfile
import threading
import unittest

from werkzeug.serving import make_server

import project


@unittest.skipUnless(
    shutil.which('node') and os.path.isfile('/repl/tools/bin/chromium'),
    'Full-page test requires Node.js and Chromium',
)
class SourceBrowserControlsTests(unittest.TestCase):
    def test_search_selection_range_autocomplete_and_root_drop(self):
        with tempfile.TemporaryDirectory(prefix='sdmp3-source-ui-') as temporary:
            source = Path(temporary) / 'source'
            container = source / 'حاوية'
            child_folder = container / 'Audio'
            child_folder.mkdir(parents=True)
            deep_folder = child_folder / 'Album'
            deep_folder.mkdir()
            video_folder = container / 'Video'
            video_folder.mkdir()
            (deep_folder / 'nested.mp3').write_bytes(b'nested')
            child_file = container / 'track.mp3'
            child_file.write_bytes(b'track')

            range_items = []
            for name in ('range-a.mp3', 'range-c.mp3'):
                path = source / name
                path.write_bytes(name.encode())
            range_items.append({
                'path': str(source / 'range-a.mp3'),
                'name': 'range-a.mp3',
                'is_dir': False,
            })
            range_folder = source / 'range-folder'
            range_folder.mkdir()
            range_items.append({
                'path': str(range_folder),
                'name': 'range-folder',
                'is_dir': True,
            })
            range_items.append({
                'path': str(source / 'range-c.mp3'),
                'name': 'range-c.mp3',
                'is_dir': False,
            })

            destination = Path(temporary) / 'destination'
            (destination / 'Music' / 'Deep').mkdir(parents=True)
            (destination / 'Movies').mkdir()
            for number in range(20):
                (destination / ('Z folder {:02d}'.format(number))).mkdir()

            server = make_server('127.0.0.1', 0, project.app, threaded=True)
            worker = threading.Thread(target=server.serve_forever, daemon=True)
            worker.start()
            try:
                env = dict(
                    os.environ,
                    SDMP3_TEST_URL='http://127.0.0.1:{}'.format(server.server_port),
                    SDMP3_SOURCE_CASE=json.dumps({
                        'container': str(container),
                        'childFolder': str(child_folder),
                        'deepFolder': str(deep_folder),
                        'childFile': str(child_file),
                        'videoFolder': str(video_folder),
                        'rangeItems': range_items,
                        'destination': str(destination),
                        'searchPath': '/storage/source/رياضيات/مرئيات',
                    }, ensure_ascii=False),
                )
                result = subprocess.run(
                    ['node', str(Path(__file__).with_suffix('.js'))],
                    env=env, capture_output=True, text=True, timeout=45,
                )
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn('one-level autocomplete', result.stdout)
            finally:
                server.shutdown()
                worker.join(timeout=5)
                server.server_close()


if __name__ == '__main__':
    unittest.main()
