"""File and folder metadata viewer for the sdmp3 Advanced Toolbox.

analyze(root)  synchronous metadata read
run(root, ...) same metadata as a job result

Reads filesystem dates, audio/video properties via ffprobe (when available),
tags, image EXIF/XMP/PNG/WebP metadata and a short privacy summary.
"""

import datetime
import json
import mimetypes
import os
import re
import shutil
import stat as stat_module
import struct
import subprocess
import zlib


IMAGE_EXTS = {
    '.jpg', '.jpeg', '.png', '.webp', '.gif', '.bmp', '.tif', '.tiff',
    '.heic', '.heif', '.avif',
}
AUDIO_EXTS = {
    '.mp3', '.m4a', '.m4b', '.aac', '.wav', '.ogg', '.oga', '.opus',
    '.flac', '.wma', '.amr', '.ape', '.aiff', '.aif', '.mid', '.midi',
}
VIDEO_EXTS = {
    '.mp4', '.mkv', '.mov', '.avi', '.webm', '.3gp', '.m4v', '.ts',
    '.flv', '.wmv', '.mpg', '.mpeg', '.ogv',
}
MEDIA_EXTS = IMAGE_EXTS | AUDIO_EXTS | VIDEO_EXTS

_TIFF_TYPES = {
    1: (1, 'B'), 2: (1, 's'), 3: (2, 'H'), 4: (4, 'I'), 5: (8, 'ratio'),
    6: (1, 'b'), 7: (1, 'raw'), 8: (2, 'h'), 9: (4, 'i'), 10: (8, 'sratio'),
    11: (4, 'f'), 12: (8, 'd'),
}

_TAG_SPECS = (
    ('title', 'العنوان', 'ico-music', False),
    ('artist', 'الفنان', 'ico-voice', False),
    ('album', 'الألبوم', 'ico-music', False),
    ('album_artist', 'فنان الألبوم', 'ico-voice', False),
    ('genre', 'التصنيف', 'ico-music', False),
    ('date', 'تاريخ الإصدار', 'ico-clock', True),
    ('year', 'سنة الإصدار', 'ico-clock', True),
    ('track', 'المقطع', 'ico-music', True),
    ('disc', 'القرص', 'ico-music', True),
    ('composer', 'الملحن', 'ico-voice', False),
    ('comment', 'التعليق', 'ico-text', False),
    ('description', 'الوصف', 'ico-text', False),
    ('copyright', 'حقوق النشر', 'ico-shield', False),
    ('author', 'المؤلف', 'ico-voice', False),
    ('creator', 'المنشئ', 'ico-voice', False),
)


def _format_size(num):
    value = max(0.0, float(num or 0))
    if value < 1024:
        return '{} بايت'.format(int(round(value)))
    if value < 1048576:
        return '{:.0f} ك.ب'.format(value / 1024.0)
    if value < 1073741824:
        return '{:.1f} م.ب'.format(value / 1048576.0)
    return '{:.2f} ج.ب'.format(value / 1073741824.0)


def _format_date(timestamp):
    try:
        value = float(timestamp)
        if value <= 0:
            return ''
        return datetime.datetime.fromtimestamp(value).strftime('%Y-%m-%d %H:%M:%S')
    except (TypeError, ValueError, OSError, OverflowError):
        return ''


def _date_entry(timestamp):
    return {
        'timestamp': float(timestamp or 0),
        'text': _format_date(timestamp),
    }


# How a date travels with the file / card when it is opened on another device.
_DATE_MARKERS = {
    'portable': {
        'marker_icon': 'ico-globe',
        'marker_text': 'كل الأجهزة',
        'marker_title': 'يظهر على أي جهاز آخر (من خصائص الملف أو البيانات الداخلية).',
    },
    'internal': {
        'marker_icon': 'ico-lock',
        'marker_text': 'هذا الجهاز فقط',
        'marker_title': 'تاريخ داخلي لنظام أندرويد، ليس داخل الملف ولا يظهر على أجهزة أخرى.',
    },
    'conditional': {
        'marker_icon': 'ico-card',
        'marker_text': 'حسب الكارت/النظام',
        'marker_title': 'قد يظهر على بعض الأنظمة أو بطاقات الذاكرة حسب نظام الملفات.',
    },
}
RECENT_DAYS = 180


def _mark_row(row, kind):
    info = _DATE_MARKERS.get(kind)
    if not info:
        return row
    row['portability'] = kind
    row.update(info)
    return row


def _parse_date_text(text):
    """Best-effort parse of the displayed date strings for the age check."""
    value = _safe_text(text)
    if not value:
        return None
    match = re.match(
        r'^(\d{4})(?:[-:/](\d{1,2})(?:[-:/](\d{1,2}))?)?'
        r'(?:[ T](\d{1,2}):(\d{2})(?::(\d{2}))?)?',
        value,
    )
    if not match:
        return None
    year, month, day, hour, minute, second = match.groups()
    try:
        return datetime.datetime(
            int(year), int(month or 1), int(day or 1),
            int(hour or 0), int(minute or 0), int(second or 0),
        )
    except ValueError:
        return None


def _safe_text(value, limit=180):
    if value is None:
        return ''
    if isinstance(value, bytes):
        value = value.decode('utf-8', errors='replace')
    text = str(value).strip().strip('\x00')
    text = re.sub(r'\s+', ' ', text).strip()
    if len(text) > limit:
        text = text[:limit - 1] + '…'
    return text


def _format_exif_date(value):
    text = _safe_text(value)
    if not text:
        return ''
    m = re.match(
        r'^(\d{4})[:\-](\d{2})[:\-](\d{2})(?:[ T](\d{2}):(\d{2})(?::(\d{2}))?)?',
        text,
    )
    if m:
        year, month, day, hour, minute, second = m.groups()
        if hour is None:
            return '{}-{}-{}'.format(year, month, day)
        return '{}-{}-{} {}:{}:{}'.format(
            year, month, day, hour, minute, second or '00')
    return text


def _format_iso_datetime(value):
    text = _safe_text(value)
    if not text:
        return ''
    text = text.replace('T', ' ')
    text = re.sub(r'\.\d+', '', text)
    text = text.rstrip('Z')
    text = re.sub(r'[+-]\d{2}:?\d{2}$', '', text).strip()
    return _format_exif_date(text)


def _format_time_span(seconds):
    try:
        total = int(round(float(seconds)))
    except (TypeError, ValueError):
        return ''
    if total <= 0:
        return ''
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return '{}:{:02d}:{:02d}'.format(hours, minutes, secs)
    return '{}:{:02d}'.format(minutes, secs)


def _format_bitrate(bits_per_second):
    try:
        value = float(bits_per_second)
    except (TypeError, ValueError):
        return ''
    if value <= 0:
        return ''
    return '{} kbps'.format(int(round(value / 1000.0)))


def _channels_label(channels, layout=''):
    try:
        count = int(channels)
    except (TypeError, ValueError):
        count = 0
    layout_text = _safe_text(layout).lower()
    names = {
        'mono': 'مونو',
        'stereo': 'ستيريو',
        '2.1': '2.1',
        '5.1': '5.1',
        '7.1': '7.1',
    }
    if layout_text in names:
        desc = names[layout_text]
    elif count == 1:
        desc = 'مونو'
    elif count == 2:
        desc = 'ستيريو'
    else:
        desc = layout_text
    if count > 0 and desc:
        return '{} ({})'.format(count, desc)
    if count > 0:
        return str(count)
    return desc


def _fps_label(raw):
    text = _safe_text(raw)
    if not text:
        return ''
    if '/' in text:
        num_text, den_text = text.split('/', 1)
        try:
            num = float(num_text)
            den = float(den_text)
        except ValueError:
            return ''
        if den <= 0 or num <= 0:
            return ''
        value = num / den
    else:
        try:
            value = float(text)
        except ValueError:
            return ''
    if value <= 0:
        return ''
    if abs(value - round(value)) < 0.01:
        return '{} fps'.format(int(round(value)))
    return '{:.2f} fps'.format(value)


def _type_label(path, is_dir, extension):
    if is_dir:
        return 'مجلد'
    if extension:
        label = extension.upper().lstrip('.')
        return 'ملف {}'.format(label)
    guessed, _encoding = mimetypes.guess_type(path)
    if guessed:
        return 'ملف {}'.format(guessed.split('/')[-1].upper())
    return 'ملف'


def _count_children(path):
    files = 0
    folders = 0
    try:
        with os.scandir(path) as entries:
            for entry in entries:
                try:
                    if entry.is_dir(follow_symlinks=False):
                        folders += 1
                    else:
                        files += 1
                except OSError:
                    files += 1
    except OSError:
        return None
    return files, folders


def _probe_media(path):
    ffprobe = shutil.which('ffprobe')
    if not ffprobe:
        return None
    try:
        proc = subprocess.run(
            [ffprobe, '-v', 'quiet', '-print_format', 'json',
             '-show_format', '-show_streams', path],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=8, check=False, text=True,
            encoding='utf-8', errors='replace',
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0 or not proc.stdout:
        return None
    try:
        data = json.loads(proc.stdout)
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def _tiff_first(value):
    if isinstance(value, (list, tuple)):
        return value[0] if value else None
    return value


def _tiff_text(value):
    if isinstance(value, (list, tuple)):
        value = value[0] if value else ''
    if isinstance(value, bytes):
        value = value.decode('utf-8', errors='replace')
    return _safe_text(value)


def _tiff_int(value, default=None):
    value = _tiff_first(value)
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _tiff_float(value):
    value = _tiff_first(value)
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _decode_user_comment(value):
    if isinstance(value, (list, tuple)):
        try:
            value = bytes(value)
        except (TypeError, ValueError):
            return _safe_text(value)
    if not isinstance(value, bytes):
        return _tiff_text(value)
    if value.startswith(b'UNICODE\x00'):
        body = value[8:]
        try:
            return _safe_text(body.decode('utf-16-be', errors='replace'))
        except UnicodeError:
            return ''
    for prefix in (b'ASCII\x00\x00\x00', b'JIS\x00\x00\x00\x00\x00'):
        if value.startswith(prefix):
            value = value[len(prefix):]
            break
    return _safe_text(value.decode('utf-8', errors='replace'))


def _decode_tiff_value(data, tiff_start, endian, typ, count, raw_val):
    if count <= 0 or count > 100000:
        return None
    info = _TIFF_TYPES.get(typ)
    if not info:
        return None
    size, fmt = info
    total = size * count
    if total <= 4:
        raw = raw_val[:total]
    else:
        try:
            pointer, = struct.unpack(endian + 'I', raw_val)
        except struct.error:
            return None
        start = tiff_start + pointer
        if start < 0 or start + total > len(data):
            return None
        raw = data[start:start + total]
    try:
        if typ == 2:
            return raw.split(b'\x00', 1)[0].decode('utf-8', errors='replace').strip()
        if typ == 7:
            return raw
        if typ in (5, 10):
            unit = 'I' if typ == 5 else 'i'
            values = []
            for index in range(count):
                num, den = struct.unpack_from(endian + unit * 2, raw, index * 8)
                values.append(float(num) / den if den else 0.0)
            return values if count > 1 else (values[0] if values else None)
        if typ == 2:
            return raw.decode('utf-8', errors='replace').split('\x00', 1)[0]
        unpacked = struct.unpack(endian + str(count) + fmt, raw)
        if count == 1:
            return unpacked[0]
        return list(unpacked)
    except (struct.error, UnicodeError, ZeroDivisionError):
        return None


def _read_tiff_ifd(data, tiff_start, offset, endian, out):
    if offset <= 0 or tiff_start + offset + 2 > len(data):
        return
    try:
        count, = struct.unpack_from(endian + 'H', data, tiff_start + offset)
    except struct.error:
        return
    count = min(int(count), 512)
    pos = tiff_start + offset + 2
    for _ in range(count):
        if pos + 12 > len(data):
            break
        try:
            tag, typ, item_count = struct.unpack_from(endian + 'HHI', data, pos)
        except struct.error:
            break
        raw_val = data[pos + 8:pos + 12]
        out[tag] = _decode_tiff_value(data, tiff_start, endian, typ,
                                      item_count, raw_val)
        pos += 12


def _gps_degrees(value):
    if isinstance(value, (list, tuple)):
        numbers = []
        for item in value:
            try:
                numbers.append(float(item))
            except (TypeError, ValueError):
                numbers.append(0.0)
        if not numbers:
            return None
        degrees = numbers[0]
        if len(numbers) > 1:
            degrees += numbers[1] / 60.0
        if len(numbers) > 2:
            degrees += numbers[2] / 3600.0
        return degrees
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _parse_tiff(data):
    if not isinstance(data, (bytes, bytearray)) or len(data) < 8:
        return {}
    if data[:2] == b'II':
        endian = '<'
    elif data[:2] == b'MM':
        endian = '>'
    else:
        return {}
    try:
        magic, ifd_offset = struct.unpack_from(endian + 'HI', data, 2)
    except struct.error:
        return {}
    if magic != 42:
        return {}
    ifd0 = {}
    _read_tiff_ifd(data, 0, ifd_offset, endian, ifd0)
    exif_ifd = {}
    exif_ptr = _tiff_int(ifd0.get(0x8769), 0)
    if exif_ptr:
        _read_tiff_ifd(data, 0, exif_ptr, endian, exif_ifd)
    gps_ifd = {}
    gps_ptr = _tiff_int(ifd0.get(0x8825), 0)
    if gps_ptr:
        _read_tiff_ifd(data, 0, gps_ptr, endian, gps_ifd)

    info = {}
    make = _tiff_text(ifd0.get(0x010F))
    model = _tiff_text(ifd0.get(0x0110))
    software = _tiff_text(ifd0.get(0x0131))
    artist = _tiff_text(ifd0.get(0x013B))
    copyright_text = _tiff_text(ifd0.get(0x8298))
    description = _tiff_text(ifd0.get(0x010E))
    if make:
        info['make'] = make
    if model:
        info['model'] = model
    if software:
        info['software'] = software
    if artist:
        info['artist'] = artist
    if copyright_text:
        info['copyright'] = copyright_text
    if description:
        info['description'] = description
    date_changed = _format_exif_date(
        _tiff_text(ifd0.get(0x0132)) or _tiff_text(exif_ifd.get(0x0132)))
    date_taken = _format_exif_date(
        _tiff_text(exif_ifd.get(0x9003)) or _tiff_text(exif_ifd.get(0x9004)))
    if date_taken:
        info['date_taken'] = date_taken
    elif date_changed:
        info['date_taken'] = date_changed
    if date_changed:
        info['date_changed'] = date_changed
    lens = _tiff_text(exif_ifd.get(0xA434))
    if lens:
        info['lens'] = lens
    owner = _tiff_text(exif_ifd.get(0xA430))
    if owner:
        info['owner'] = owner
    serial = _tiff_text(exif_ifd.get(0xA431))
    if serial:
        info['serial'] = serial
    user_comment = _decode_user_comment(exif_ifd.get(0x9286))
    if user_comment:
        info['user_comment'] = user_comment
    width = _tiff_int(exif_ifd.get(0xA002)) or _tiff_int(ifd0.get(0x0100))
    height = _tiff_int(exif_ifd.get(0xA003)) or _tiff_int(ifd0.get(0x0101))
    if width:
        info['width'] = width
    if height:
        info['height'] = height

    lat = _gps_degrees(gps_ifd.get(0x0002))
    lon = _gps_degrees(gps_ifd.get(0x0004))
    if lat is not None and lon is not None:
        lat_ref = _tiff_text(gps_ifd.get(0x0001)).upper()
        lon_ref = _tiff_text(gps_ifd.get(0x0003)).upper()
        if lat_ref.startswith('S'):
            lat = -abs(lat)
        if lon_ref.startswith('W'):
            lon = -abs(lon)
        info['gps_lat'] = lat
        info['gps_lon'] = lon
    altitude = _tiff_float(gps_ifd.get(0x0006))
    if altitude is not None:
        alt_ref = _tiff_int(gps_ifd.get(0x0005), 0)
        info['gps_alt'] = -abs(altitude) if alt_ref == 1 else altitude
    gps_date = _format_exif_date(_tiff_text(gps_ifd.get(0x001D)))
    gps_time = gps_ifd.get(0x0007)
    if gps_date:
        if isinstance(gps_time, (list, tuple)) and len(gps_time) >= 2:
            try:
                hour = int(gps_time[0])
                minute = int(gps_time[1])
                second = int(gps_time[2]) if len(gps_time) > 2 else 0
                gps_date = '{} {:02d}:{:02d}:{:02d}'.format(
                    gps_date, hour, minute, second)
            except (TypeError, ValueError):
                pass
        info['gps_date'] = gps_date
    return info


def _parse_tiff_bytes(data):
    if isinstance(data, (bytes, bytearray)) and data.startswith(b'Exif\x00\x00'):
        data = data[6:]
    if isinstance(data, (bytes, bytearray)) and data.startswith(b'Exif'):
        data = data[4:].lstrip(b'\x00')
    return _parse_tiff(bytes(data))


def _xmp_value(text, key):
    if not text:
        return ''
    patterns = (
        r'(?:[A-Za-z0-9_]+:)?' + re.escape(key) + r'\s*=\s*["\']([^"\']+)',
        r'<' + re.escape(key) + r'[^>]*>([^<]+)<',
    )
    for pattern in patterns:
        match = re.search(pattern, text)
        if match:
            return _safe_text(match.group(1))
    return ''


def _parse_xmp(text):
    info = {}
    if not text:
        return info
    software = _xmp_value(text, 'CreatorTool') or _xmp_value(text, 'creator')
    if software:
        info['software'] = software
    created = _xmp_value(text, 'CreateDate') or _xmp_value(text, 'CreationDate')
    if created:
        info['date_taken'] = _format_iso_datetime(created)
    artist = _xmp_value(text, 'Artist') or _xmp_value(text, 'creator')
    if artist:
        info.setdefault('artist', artist)
    copyright_text = _xmp_value(text, 'Copyright') or _xmp_value(text, 'rights')
    if copyright_text:
        info.setdefault('copyright', copyright_text)
    title = _xmp_value(text, 'title') or _xmp_value(text, 'Title')
    if title:
        info.setdefault('title', title)
    return info


def _parse_png_text(ctype, body, values):
    try:
        if ctype == 'tEXt':
            keyword, text = body.split(b'\x00', 1)
            values[keyword.decode('latin-1')] = text.decode('latin-1')
        elif ctype == 'zTXt':
            keyword, rest = body.split(b'\x00', 1)
            if len(rest) < 2:
                return
            decompressor = zlib.decompressobj()
            text = decompressor.decompress(rest[1:], 512 * 1024)
            values[keyword.decode('latin-1')] = text.decode('utf-8', 'replace')
        elif ctype == 'iTXt':
            keyword, rest = body.split(b'\x00', 1)
            if len(rest) < 2:
                return
            compressed = rest[0]
            rest = rest[2:]
            _lang, rest = rest.split(b'\x00', 1)
            _translated, text = rest.split(b'\x00', 1)
            if compressed:
                decompressor = zlib.decompressobj()
                text = decompressor.decompress(text, 512 * 1024)
            values[keyword.decode('latin-1')] = text.decode('utf-8', 'replace')
    except (ValueError, zlib.error, IndexError):
        return


def _parse_png(data):
    if not data.startswith(b'\x89PNG\r\n\x1a\n'):
        return {}
    info = {}
    values = {}
    pos = 8
    guard = 0
    while pos + 8 <= len(data) and guard < 256:
        try:
            length, = struct.unpack('>I', data[pos:pos + 4])
        except struct.error:
            break
        ctype_raw = data[pos + 4:pos + 8]
        ctype = ctype_raw.decode('latin-1')
        start = pos + 8
        if length > 8 * 1024 * 1024 or start + length > len(data):
            break
        body = data[start:start + length]
        if ctype == 'IHDR' and length >= 8:
            width, height = struct.unpack('>II', body[:8])
            info['width'] = width
            info['height'] = height
        elif ctype == 'eXIf':
            info.update(_parse_tiff_bytes(body))
        elif ctype in ('tEXt', 'zTXt', 'iTXt'):
            _parse_png_text(ctype, body, values)
        elif ctype == 'IEND':
            break
        pos = start + length + 4
        guard += 1
    lowered = {str(key).strip().lower(): value for key, value in values.items()}
    software = lowered.get('software') or lowered.get('creator')
    if software:
        info.setdefault('software', _safe_text(software))
    for key, target in (
        ('author', 'artist'), ('artist', 'artist'),
        ('copyright', 'copyright'), ('description', 'description'),
        ('comment', 'user_comment'), ('title', 'title'),
        ('creation time', 'date_taken'),
    ):
        value = lowered.get(key)
        if value and not info.get(target):
            if target == 'date_taken':
                info[target] = _format_iso_datetime(value)
            else:
                info[target] = _safe_text(value)
    xml_text = lowered.get('xml:com.adobe.xmp')
    if xml_text:
        xmp = _parse_xmp(xml_text)
        for key, value in xmp.items():
            if value and not info.get(key):
                info[key] = value
    return info


def _parse_webp(data):
    if data[:4] != b'RIFF' or data[8:12] != b'WEBP':
        return {}
    info = {}
    pos = 12
    guard = 0
    while pos + 8 <= len(data) and guard < 256:
        fourcc = data[pos:pos + 4]
        size, = struct.unpack('<I', data[pos + 4:pos + 8])
        start = pos + 8
        if start + size > len(data):
            break
        body = data[start:start + size]
        if fourcc == b'EXIF':
            info.update(_parse_tiff_bytes(body))
        elif fourcc == b'XMP ':
            for key, value in _parse_xmp(body.decode('utf-8', 'replace')).items():
                if value and not info.get(key):
                    info[key] = value
        elif fourcc == b'VP8X' and len(body) >= 10:
            info.setdefault('width', 1 + int.from_bytes(body[4:7], 'little'))
            info.setdefault('height', 1 + int.from_bytes(body[7:10], 'little'))
        pos = start + size + (size & 1)
        guard += 1
    return info


def _parse_jpeg(data):
    if data[:2] != b'\xff\xd8':
        return {}
    info = {}
    pos = 2
    guard = 0
    while pos + 4 <= len(data) and guard < 500:
        if data[pos] != 0xFF:
            pos += 1
            continue
        marker = data[pos + 1]
        if marker in (0xD8, 0xD9):
            pos += 2
            continue
        if marker == 0xDA:
            break
        if 0xD0 <= marker <= 0xD7:
            pos += 2
            continue
        if pos + 4 > len(data):
            break
        seglen, = struct.unpack('>H', data[pos + 2:pos + 4])
        if seglen < 2:
            break
        payload = data[pos + 4:pos + 2 + seglen]
        if marker == 0xE1:
            if payload.startswith(b'Exif\x00\x00'):
                info.update(_parse_tiff(payload[6:]))
            elif payload.startswith(b'http://ns.adobe.com/xap/1.0/\x00'):
                xmp_text = payload.split(b'\x00', 1)[1].decode('utf-8', 'replace')
                for key, value in _parse_xmp(xmp_text).items():
                    if value and not info.get(key):
                        info[key] = value
        elif marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7,
                        0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF) and len(payload) >= 5:
            height, width = struct.unpack('>HH', payload[1:5])
            info.setdefault('width', width)
            info.setdefault('height', height)
        pos += 2 + seglen
        guard += 1
    return info


def _read_image_metadata(path, extension):
    if extension not in IMAGE_EXTS and extension not in ('.tif', '.tiff'):
        return {}
    try:
        with open(path, 'rb') as handle:
            data = handle.read(8 * 1024 * 1024)
    except OSError:
        return {}
    try:
        if data.startswith(b'\xff\xd8'):
            return _parse_jpeg(data)
        if data.startswith(b'\x89PNG\r\n\x1a\n'):
            return _parse_png(data)
        if data[:4] == b'RIFF' and data[8:12] == b'WEBP':
            return _parse_webp(data)
        if data[:2] in (b'II', b'MM'):
            return _parse_tiff(data)
    except (ValueError, struct.error, IndexError):
        return {}
    return {}


def _combine_device(make, model):
    make = _safe_text(make)
    model = _safe_text(model)
    if make and model:
        if model.lower().startswith(make.lower()):
            return model
        return '{} {}'.format(make, model)
    return make or model


def _format_gps(lat, lon):
    if lat is None or lon is None:
        return ''
    try:
        lat_value = float(lat)
        lon_value = float(lon)
    except (TypeError, ValueError):
        return ''
    lat_hemi = 'N' if lat_value >= 0 else 'S'
    lon_hemi = 'E' if lon_value >= 0 else 'W'
    return '{:.6f}° {}, {:.6f}° {}'.format(
        abs(lat_value), lat_hemi, abs(lon_value), lon_hemi)


def _format_altitude(value):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return ''
    if abs(number - round(number)) < 0.05:
        return '{} م'.format(int(round(number)))
    return '{:.1f} م'.format(number)


def _merge_tags(probe):
    fmt = (probe or {}).get('format') or {}
    streams = (probe or {}).get('streams') or []
    audio = None
    video = None
    for stream in streams:
        if not isinstance(stream, dict):
            continue
        kind = stream.get('codec_type')
        if kind == 'audio' and audio is None:
            audio = stream
        elif kind == 'video' and video is None:
            disposition = stream.get('disposition') or {}
            if not disposition.get('attached_pic'):
                video = stream
    tags = {}
    for source in (fmt.get('tags') or {}, (audio or {}).get('tags') or {},
                   (video or {}).get('tags') or {}):
        if not isinstance(source, dict):
            continue
        for key, value in source.items():
            if value is None:
                continue
            lower = str(key).strip().lower()
            if lower and lower not in tags:
                tags[lower] = _safe_text(value)
    return fmt, audio, video, tags


def _extract_media(path, extension, probe, exif):
    technical = []
    tag_rows = []
    privacy_rows = []
    date_taken = ''
    date_label = 'تاريخ التصوير'
    has_gps = False
    has_device = False
    has_software = False
    has_personal = False

    def row(target, key, label, value, icon='ico-info', ltr=True, tone=''):
        text = _safe_text(value)
        if not text:
            return
        item = {
            'key': key,
            'label': label,
            'value': text,
            'icon': icon,
            'ltr': bool(ltr),
        }
        if tone:
            item['tone'] = tone
        target.append(item)

    fmt, audio, video, tags = _merge_tags(probe)
    is_image = extension in IMAGE_EXTS
    is_video = extension in VIDEO_EXTS or (video is not None and not is_image)
    is_audio = (extension in AUDIO_EXTS or (audio is not None and not is_image
                                            and not is_video))
    exif = exif or {}
    date_taken = _safe_text(exif.get('date_taken'))
    exif_date_changed = _safe_text(exif.get('date_changed'))
    if not is_image:
        date_label = 'تاريخ التسجيل'

    if audio is not None and not is_image:
        codec = _safe_text(audio.get('codec_name'))
        profile = _safe_text(audio.get('profile'))
        codec_label = codec.upper() if codec else ''
        if codec_label and profile:
            codec_label = '{} ({})'.format(codec_label, profile)
        if is_audio:
            row(technical, 'codec', 'الترميز', codec_label, 'ico-waveform', True)
        duration = audio.get('duration') or fmt.get('duration')
        if is_audio:
            row(technical, 'duration', 'المدة',
                _format_time_span(duration), 'ico-clock', True)
        bitrate = audio.get('bit_rate') or fmt.get('bit_rate')
        if is_audio:
            row(technical, 'bitrate', 'معدل البت',
                _format_bitrate(bitrate), 'ico-speed', True)
        sample_rate = audio.get('sample_rate')
        if is_audio:
            try:
                sr_label = '{} Hz'.format(int(float(sample_rate)))
            except (TypeError, ValueError):
                sr_label = ''
            row(technical, 'sample_rate', 'معدل العينات', sr_label,
                'ico-meter', True)
        channel_text = _channels_label(audio.get('channels'),
                                       audio.get('channel_layout'))
        if is_audio:
            row(technical, 'channels', 'القنوات', channel_text,
                'ico-headphones', False)
        bit_depth = audio.get('bits_per_raw_sample') or audio.get('bits_per_sample')
        try:
            bit_depth_num = int(bit_depth)
        except (TypeError, ValueError):
            bit_depth_num = 0
        if is_audio and bit_depth_num > 0:
            row(technical, 'bit_depth', 'عمق البت',
                '{} بت'.format(bit_depth_num), 'ico-waveform', True)
        if is_video:
            audio_bits = []
            if codec_label:
                audio_bits.append(codec_label)
            if channel_text:
                audio_bits.append(channel_text)
            if sample_rate:
                try:
                    audio_bits.append('{} Hz'.format(int(float(sample_rate))))
                except (TypeError, ValueError):
                    pass
            row(technical, 'audio_stream', 'الصوت', ' · '.join(audio_bits),
                'ico-headphones', False)

    if video is not None and not is_image:
        width = _tiff_int(video.get('width'), 0)
        height = _tiff_int(video.get('height'), 0)
        if width and height:
            row(technical, 'dimensions', 'الأبعاد',
                '{} × {}'.format(width, height), 'ico-image', True)
        fps = _fps_label(video.get('avg_frame_rate') or video.get('r_frame_rate'))
        row(technical, 'fps', 'معدل الإطارات', fps, 'ico-speed', True)
        vcodec = _safe_text(video.get('codec_name'))
        vprofile = _safe_text(video.get('profile'))
        if vcodec:
            value = vcodec.upper()
            if vprofile:
                value = '{} ({})'.format(value, vprofile)
            row(technical, 'video_codec', 'ترميز الفيديو', value,
                'ico-waveform', True)
        duration = video.get('duration') or fmt.get('duration')
        row(technical, 'duration', 'المدة',
            _format_time_span(duration), 'ico-clock', True)

    if is_image:
        width = exif.get('width') or (video or {}).get('width')
        height = exif.get('height') or (video or {}).get('height')
        try:
            width = int(width or 0)
            height = int(height or 0)
        except (TypeError, ValueError):
            width = height = 0
        if width and height:
            row(technical, 'dimensions', 'الأبعاد',
                '{} × {}'.format(width, height), 'ico-image', True)

    # Tags: one row per meaningful label, preferring known keys.
    seen_labels = set()
    for key, label, icon, ltr in _TAG_SPECS:
        value = tags.get(key)
        if not value or label in seen_labels:
            continue
        if key == 'date':
            value = _format_iso_datetime(value)
        elif key in ('comment', 'description'):
            value = _safe_text(value)
        if not value:
            continue
        seen_labels.add(label)
        has_personal = True
        row(tag_rows, 'tag_' + key, label, value, icon, ltr)
        if key in ('date', 'year'):
            _mark_row(tag_rows[-1], 'portable')

    title = _safe_text(tags.get('title') or exif.get('title'))
    if title and 'العنوان' not in seen_labels:
        seen_labels.add('العنوان')
        has_personal = True
        row(tag_rows, 'title', 'العنوان', title, 'ico-music', False)

    exif_artist = _safe_text(exif.get('artist'))
    if exif_artist and 'الفنان' not in seen_labels and 'المؤلف' not in seen_labels:
        seen_labels.add('الفنان')
        has_personal = True
        row(tag_rows, 'artist', 'الفنان / المصور', exif_artist,
            'ico-voice', False)

    exif_desc = _safe_text(exif.get('description') or exif.get('user_comment'))
    if exif_desc and 'الوصف' not in seen_labels and 'التعليق' not in seen_labels:
        seen_labels.add('الوصف')
        has_personal = True
        row(tag_rows, 'description', 'الوصف', exif_desc, 'ico-text', False)

    exif_copyright = _safe_text(exif.get('copyright'))
    if exif_copyright and 'حقوق النشر' not in seen_labels:
        seen_labels.add('حقوق النشر')
        has_personal = True
        row(tag_rows, 'copyright', 'حقوق النشر', exif_copyright,
            'ico-shield', False)

    # Origin / privacy information.
    gps_lat = exif.get('gps_lat')
    gps_lon = exif.get('gps_lon')
    location_text = _safe_text(tags.get('location')
                               or tags.get('com.apple.quicktime.location.iso6709'))
    gps_text = _format_gps(gps_lat, gps_lon) or location_text
    if gps_text:
        has_gps = True
    gps_alt = exif.get('gps_alt')

    software = ''
    for key in ('com.apple.quicktime.software', 'software', 'encoded_by',
                'encoder', 'com.android.version'):
        candidate = _safe_text(tags.get(key))
        if candidate:
            if key == 'com.android.version' and not candidate.lower().startswith('android'):
                candidate = 'Android ' + candidate
            software = candidate
            break
    if not software:
        software = _safe_text(exif.get('software'))
    if software:
        has_software = True

    device = _combine_device(
        tags.get('make') or tags.get('com.apple.quicktime.make') or exif.get('make'),
        tags.get('model') or tags.get('com.apple.quicktime.model') or exif.get('model'),
    )
    if device:
        has_device = True
    serial = _safe_text(tags.get('serial_number')
                        or tags.get('com.apple.quicktime.camera.identifier')
                        or exif.get('serial'))
    if serial:
        has_device = True
    lens = _safe_text(tags.get('lens_model') or exif.get('lens'))
    if lens:
        has_device = True
    owner = _safe_text(exif.get('owner'))
    if owner:
        has_personal = True

    creation_tag = _safe_text(
        tags.get('creation_time') or tags.get('com.apple.quicktime.creationdate'))
    if creation_tag:
        creation_clean = _format_iso_datetime(creation_tag)
        if creation_clean and not date_taken:
            date_taken = creation_clean
    if not date_taken and gps_lat is not None and exif.get('gps_date'):
        date_taken = _format_iso_datetime(exif.get('gps_date'))

    flags = []
    if has_gps:
        flags.append('موقع جغرافي')
    if has_device:
        flags.append('بيانات جهاز/كاميرا')
    if has_software:
        flags.append('برنامج')
    if has_personal:
        flags.append('وسوم شخصية')
    if flags:
        privacy_value = 'يحتوي على: ' + '، '.join(flags)
        privacy_tone = 'warn'
    else:
        privacy_value = 'لا توجد بيانات موقع أو جهاز ظاهرة'
        privacy_tone = 'ok'
    row(privacy_rows, 'privacy', 'الخصوصية', privacy_value,
        'ico-shield', False, privacy_tone)

    if gps_text:
        row(privacy_rows, 'gps', 'الموقع الجغرافي', gps_text,
            'ico-info', True, 'warn')
    if gps_alt is not None:
        row(privacy_rows, 'altitude', 'الارتفاع',
            _format_altitude(gps_alt), 'ico-meter', True)
    if device:
        row(privacy_rows, 'device', 'الجهاز', device, 'ico-device', True)
    if software:
        row(privacy_rows, 'software', 'البرنامج', software, 'ico-template', True)
    if lens:
        row(privacy_rows, 'lens', 'العدسة', lens, 'ico-image', True)
    if serial:
        row(privacy_rows, 'serial', 'الرقم التسلسلي', serial, 'ico-device', True)
    if owner:
        row(privacy_rows, 'owner', 'المالك', owner, 'ico-voice', False)

    return {
        'technical_rows': technical,
        'tag_rows': tag_rows,
        'privacy_rows': privacy_rows,
        'date_taken': date_taken,
        'date_label': date_label,
        'exif_date_changed': (exif_date_changed
                              if exif_date_changed and exif_date_changed != date_taken
                              else ''),
    }


def _build_result(root):
    path = os.path.abspath(str(root))
    try:
        info = os.stat(path)
    except OSError as exc:
        raise RuntimeError('تعذر قراءة بيانات المسار: {}'.format(exc))
    is_dir = stat_module.S_ISDIR(info.st_mode)
    name = os.path.basename(path.rstrip(os.sep)) or path
    parent = os.path.dirname(path.rstrip(os.sep)) or os.sep
    extension = '' if is_dir else os.path.splitext(name)[1].lower()

    # Show every date the OS exposes so the user can verify the spoof. Each row
    # carries an explicit marker: portable (visible on other devices), internal
    # (this Android system only) or conditional (depends on card/filesystem).
    dates = {
        'modified': _date_entry(info.st_mtime),
        'accessed': _date_entry(info.st_atime),
        'changed': _date_entry(info.st_ctime),
    }
    birthtime = getattr(info, 'st_birthtime', None)
    if birthtime:
        dates['created'] = _date_entry(birthtime)

    size = int(info.st_size or 0) if not is_dir else 0
    counts = _count_children(path) if is_dir else None
    media = {
        'technical_rows': [],
        'tag_rows': [],
        'privacy_rows': [],
        'date_taken': '',
        'date_label': 'تاريخ التصوير',
        'exif_date_changed': '',
    }
    if not is_dir:
        exif = _read_image_metadata(path, extension) if extension in IMAGE_EXTS else {}
        probe = _probe_media(path) if extension in MEDIA_EXTS else None
        media = _extract_media(path, extension, probe, exif)
        if media.get('date_taken'):
            date_text = media['date_taken']
            dates['taken'] = {
                'timestamp': 0.0,
                'text': date_text,
                'label': media.get('date_label') or 'تاريخ التصوير',
            }
        if media.get('exif_date_changed'):
            dates['exif_modified'] = {
                'timestamp': 0.0,
                'text': media['exif_date_changed'],
                'label': 'تاريخ التعديل (EXIF)',
            }

    rows = []

    def add_row(key, label, value, icon='', ltr=True, tone='', portability=''):
        if not _safe_text(value):
            return None
        item = {
            'key': key,
            'label': label,
            'value': _safe_text(value),
            'icon': icon,
            'ltr': bool(ltr),
        }
        if tone:
            item['tone'] = tone
        if portability:
            _mark_row(item, portability)
        rows.append(item)
        return item

    # Build the date rows first (without the summary), calculate portability,
    # then prepend the readiness row so it sits at the very top.
    date_rows = []

    def add_date_row(key, label, value, portability):
        item = add_row(key, label, value, 'ico-clock', True, '', portability)
        if item:
            date_rows.append(item)

    add_date_row('modified', 'آخر تعديل', dates['modified']['text'], 'portable')
    taken = dates.get('taken')
    if taken and taken.get('text'):
        add_date_row('taken', taken.get('label') or 'تاريخ التصوير',
                     taken['text'], 'portable')
    exif_mod = dates.get('exif_modified')
    if exif_mod and exif_mod.get('text'):
        add_date_row('exif_modified', exif_mod.get('label') or 'تاريخ التعديل (EXIF)',
                     exif_mod['text'], 'portable')
    add_date_row('accessed', 'آخر وصول', dates['accessed']['text'], 'portable')
    add_date_row('changed', 'آخر تغيير', dates['changed']['text'], 'internal')
    created = dates.get('created')
    if created and created.get('text'):
        add_date_row('created', 'تاريخ الإنشاء', created['text'], 'conditional')

    for section in ('technical_rows', 'tag_rows', 'privacy_rows'):
        for item in media.get(section) or []:
            rows.append(dict(item))
            if item.get('portability') in ('portable', 'conditional'):
                date_rows.append(rows[-1])

    add_row('type', 'النوع', _type_label(path, is_dir, extension),
            'ico-folder' if is_dir else 'ico-file', False)
    if is_dir:
        if counts is not None:
            files, folders = counts
            add_row('contents', 'المحتوى',
                    '{} ملف · {} مجلد'.format(files, folders),
                    'ico-folder', False)
    else:
        add_row('size', 'الحجم', _format_size(size), 'ico-info', False)

    # Portability check: only dates visible elsewhere count. ctime (internal)
    # is shown for verification but never treated as a transport date.
    now = datetime.datetime.now()
    threshold = now - datetime.timedelta(days=RECENT_DAYS)
    recent = []
    newest = None
    for item in date_rows:
        if item.get('portability') not in ('portable', 'conditional'):
            continue
        parsed = _parse_date_text(item.get('value'))
        if parsed is None:
            continue
        if newest is None or parsed > newest:
            newest = parsed
        if parsed >= threshold:
            recent.append(item)
    if recent:
        names = '، '.join([
            '{} ({})'.format(item['label'], item['value'])
            for item in recent[:2]
        ])
        if len(recent) > 2:
            names += '…'
        ready = False
        message = 'تنبيه: يوجد تاريخ حديث قد يظهر على جهاز آخر: ' + names
        summary_tone = 'warn'
        summary_icon = 'ico-alert'
    else:
        ready = True
        if newest is not None:
            message = 'جاهز للنقل — كل التواريخ الظاهرة للأجهزة الأخرى قديمة ({})'.format(
                newest.year)
        else:
            message = 'جاهز للنقل — لا توجد تواريخ خارجية حديثة'
        summary_tone = 'ok'
        summary_icon = 'ico-shield'
    summary_row = {
        'key': 'portability',
        'label': 'جاهزية النقل',
        'value': message,
        'icon': summary_icon,
        'ltr': False,
        'tone': summary_tone,
    }
    rows.insert(0, summary_row)

    # Opening files / ffprobe / scandir can bump atime on some mounts (and the
    # metadata viewer must never make a spoofed file look recently accessed).
    try:
        current = os.stat(path)
        if (current.st_atime_ns != info.st_atime_ns
                or current.st_mtime_ns != info.st_mtime_ns):
            os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns))
    except OSError:
        pass

    kind = 'folder' if is_dir else 'file'
    title = 'معلومات المجلد' if is_dir else 'معلومات الملف'
    portability = {
        'ready': ready,
        'recent': [
            {'key': item['key'], 'label': item['label'], 'value': item['value']}
            for item in recent
        ],
        'newest_external_year': newest.year if newest is not None else None,
        'message': message,
    }
    return {
        'kind': kind,
        'name': name,
        'path': path,
        'parent': parent,
        'extension': extension,
        'size': size,
        'size_text': _format_size(size) if not is_dir else '',
        'file_count': counts[0] if counts else 0,
        'folder_count': counts[1] if counts else 0,
        'dates': dates,
        'portability': portability,
        'media': {
            'date_taken': media.get('date_taken') or '',
            'rows': (media.get('technical_rows') or [])
                    + (media.get('tag_rows') or [])
                    + (media.get('privacy_rows') or []),
        },
        'rows': rows,
        'summary': {'title': title, 'rows': rows},
    }


def analyze(root):
    """Return metadata for one file or folder (dates first)."""
    return _build_result(root)


def run(root, options, progress):
    """Return the same metadata as a regular toolbox job result."""
    result = _build_result(root)
    progress.set_total(1)
    progress.increment(1, current=result.get('name') or '',
                       message='تمت قراءة البيانات')
    return result
