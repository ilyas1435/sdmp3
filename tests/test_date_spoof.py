import datetime
import os
import shutil
import struct
import tempfile
import unittest
import zlib

import project
import sdmp3_date_spoof as ds
import tools.file_metadata as meta_tool


def _read(path):
    with open(path, 'rb') as handle:
        return handle.read()


def _png_chunk(ctype, body):
    crc = struct.pack('>I', zlib.crc32(ctype + body) & 0xFFFFFFFF)
    return struct.pack('>I', len(body)) + ctype + body + crc


def _jpeg_fixture():
    date = b'2024:06:07 08:09:10\x00'  # 20 bytes
    gpsdate = b'2024:06:07\x00'        # 11 bytes
    ifd0 = (struct.pack('<H', 2)
            + struct.pack('<HHII', 0x8769, 4, 1, 38)
            + struct.pack('<HHII', 0x8825, 4, 1, 76)
            + struct.pack('<I', 0))
    exif = (struct.pack('<H', 1)
            + struct.pack('<HHII', 0x9003, 2, len(date), 56)
            + struct.pack('<I', 0))
    gps = (struct.pack('<H', 1)
           + struct.pack('<HHII', 0x001D, 2, len(gpsdate), 94)
           + struct.pack('<I', 0))
    tiff = b'II*\x00\x08\x00\x00\x00' + ifd0 + exif + date + gps + gpsdate
    assert len(tiff) == 105, len(tiff)
    payload = b'Exif\x00\x00' + tiff
    return (b'\xff\xd8\xff\xe1'
            + struct.pack('>H', len(payload) + 2) + payload + b'\xff\xd9')


def _png_fixture():
    text = b'Creation Time\x00 2024-06-07T08:09:10Z'
    time_body = struct.pack('>HBBBBB', 2024, 6, 7, 8, 9, 10)
    return (b'\x89PNG\r\n\x1a\n'
            + _png_chunk(b'IHDR', struct.pack('>IIBBBBB', 1, 1, 8, 2, 0, 0, 0))
            + _png_chunk(b'tEXt', text)
            + _png_chunk(b'tIME', time_body)
            + _png_chunk(b'IEND', b''))


def _synchsafe(value):
    return bytes(((value >> 21) & 0x7F, (value >> 14) & 0x7F,
                  (value >> 7) & 0x7F, value & 0x7F))


def _mp3_fixture():
    text = b'\x032024-06-07T08:09:10'
    frame = b'TDRC' + _synchsafe(len(text)) + b'\x00\x00' + text
    tag = b'ID3\x04\x00\x00' + _synchsafe(len(frame)) + frame
    id3v1 = bytearray(b'TAG' + b' ' * 125)
    id3v1[93:97] = b'2024'
    return tag + b'\xff\xfb' + b'\x00' * 40 + bytes(id3v1)


def _atom(kind, payload):
    return struct.pack('>I', len(payload) + 8) + kind + payload


def _mp4_fixture():
    recent = 1717747750 + 2082844800
    mvhd = _atom(b'mvhd', b'\x00\x00\x00\x00'
                 + struct.pack('>IIII', recent, recent, 1000, 0)
                 + b'\x00' * 80)
    day = _atom(b'\xa9day', _atom(b'data', struct.pack('>II', 1, 0)
                                  + b'2024-06-07T08:09:10Z'))
    meta = _atom(b'meta', b'\x00\x00\x00\x00'
                 + _atom(b'ilst', day))
    moov = _atom(b'moov', mvhd + _atom(b'udta', meta))
    return _atom(b'ftyp', b'M4A \x00\x00\x00\x00M4A ') + moov


def _flac_fixture():
    comment = b'DATE=2024-06-07'
    body = (struct.pack('<I', 0) + struct.pack('<I', 1)
            + struct.pack('<I', len(comment)) + comment)
    header = bytes((0x84, (len(body) >> 16) & 0xFF,
                    (len(body) >> 8) & 0xFF, len(body) & 0xFF))
    return b'fLaC' + header + body


def _wav_fixture():
    info_body = b'INFO' + b'ICRD' + struct.pack('<I', 20) + b'2024-06-07T08:09:00\x00'
    data = b'RIFF' + struct.pack('<I', 4 + len(info_body) + 8)
    return data + b'WAVE' + b'LIST' + struct.pack('<I', len(info_body)) + info_body


class DateSpoofTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix='sdmp3_spoof_')

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_spoof_tree_scrubs_embedded_dates_and_filesystem_times(self):
        files = {
            'photo.jpg': _jpeg_fixture(),
            'photo.png': _png_fixture(),
            'track.mp3': _mp3_fixture(),
            'audio.m4a': _mp4_fixture(),
            'album.flac': _flac_fixture(),
            'sound.wav': _wav_fixture(),
            'doc.pdf': (b'%PDF-1.4\n1 0 obj<< /CreationDate (D:20240607080910+03\'00\') '
                        b'/ModDate (D:20240607080910Z) >>endobj\n%%EOF'),
        }
        paths = {}
        for name, payload in files.items():
            path = os.path.join(self.tmp, name)
            with open(path, 'wb') as handle:
                handle.write(payload)
            paths[name] = path
        start_ts = datetime.datetime(2023, 5, 6, 7, 8, 9).timestamp()
        done, error = project.spoof_tree(self.tmp, start_ts)
        self.assertIsNone(error)
        self.assertEqual(done, len(files) + 1)  # files + destination root

        for name, path in paths.items():
            st = os.stat(path)
            self.assertEqual(datetime.datetime.fromtimestamp(st.st_mtime).year, 2023, name)
            self.assertEqual(datetime.datetime.fromtimestamp(st.st_atime).year, 2023, name)
            with open(path, 'rb') as handle:
                data = handle.read()
            self.assertNotIn(b'2024', data, name)
            self.assertIn(b'2023', data, name)

        with open(paths['photo.jpg'], 'rb') as handle:
            jpg = handle.read()
        tiff_start = jpg.find(b'Exif\x00\x00') + 6
        parsed = meta_tool._parse_tiff_bytes(jpg[tiff_start:])
        self.assertTrue(parsed['date_taken'].startswith('2023-05-06 07:'), parsed['date_taken'])
        self.assertTrue(parsed['gps_date'].startswith('2023-05-06'))

        png = _read(paths['photo.png'])
        pos = 8
        chunks = {}
        while pos + 12 <= len(png):
            length = struct.unpack_from('>I', png, pos)[0]
            ctype = png[pos + 4:pos + 8]
            body = png[pos + 8:pos + 8 + length]
            crc = struct.unpack_from('>I', png, pos + 8 + length)[0]
            self.assertEqual(crc, zlib.crc32(ctype + body) & 0xFFFFFFFF)
            chunks[ctype] = body
            pos += 12 + length
        self.assertEqual(struct.unpack('>HBBB', chunks[b'tIME'][:5]),
                         (2023, 5, 6, 7))
        self.assertIn(b'2023-05-06T07:', chunks[b'tEXt'])

        mp3 = _read(paths['track.mp3'])
        self.assertIn(b'2023-05-06T07:', mp3)
        self.assertEqual(mp3[-128 + 93:-128 + 97], b'2023')

        m4a = _read(paths['audio.m4a'])
        self.assertIn(b'2023-05-06T07:', m4a)
        mvhd_pos = m4a.find(b'mvhd') + 8
        creation = struct.unpack_from('>I', m4a, mvhd_pos + 4)[0]
        self.assertGreaterEqual(creation - 2082844800, int(start_ts))
        self.assertLessEqual(creation - 2082844800, int(start_ts) + 60 * len(files))

        flac = _read(paths['album.flac'])
        self.assertIn(b'DATE=2023-05-06', flac)
        wav = _read(paths['sound.wav'])
        self.assertIn(b'2023-05-06T07:', wav)
        pdf = _read(paths['doc.pdf'])
        self.assertIn(b'D:2023050607', pdf)
        self.assertEqual(len(pdf), len(files['doc.pdf']))

    def test_metadata_viewer_hides_unsettable_dates_and_keeps_old_times(self):
        path = os.path.join(self.tmp, 'photo.jpg')
        with open(path, 'wb') as handle:
            handle.write(_jpeg_fixture())
        old = datetime.datetime(2023, 5, 6, 7, 8, 9).timestamp()
        project.spoof_tree(self.tmp, old)
        before = os.stat(path)

        info = meta_tool.analyze(path)
        keys = [row['key'] for row in info['rows']]
        self.assertNotIn('changed', keys)
        self.assertNotIn('created', keys)
        self.assertNotIn('changed', info['dates'])
        self.assertNotIn('created', info['dates'])
        labels = [row['label'] for row in info['rows']]
        self.assertNotIn('آخر تغيير', labels)
        self.assertNotIn('تاريخ الإنشاء', labels)
        for row in info['rows']:
            self.assertNotIn('2026', row['value'])
            self.assertNotIn('2025', row['value'])
            self.assertNotIn('2024', row['value'])
        after = os.stat(path)
        self.assertEqual(after.st_atime_ns, before.st_atime_ns)
        self.assertEqual(after.st_mtime_ns, before.st_mtime_ns)

        folder = meta_tool.analyze(self.tmp)
        folder_labels = [row['label'] for row in folder['rows']]
        self.assertNotIn('آخر تغيير', folder_labels)
        self.assertNotIn('تاريخ الإنشاء', folder_labels)
        self.assertEqual(os.stat(self.tmp).st_atime_ns, os.stat(self.tmp).st_atime_ns)

    def test_scrub_skips_unknown_and_small_files_without_error(self):
        path = os.path.join(self.tmp, 'plain.txt')
        with open(path, 'w', encoding='utf-8') as handle:
            handle.write('2024-06-07 just text')
        self.assertFalse(ds.scrub_metadata_dates(path, 1683356889))
        self.assertFalse(ds.scrub_metadata_dates(os.path.join(self.tmp, 'none'), 1683356889))


if __name__ == '__main__':
    unittest.main()
