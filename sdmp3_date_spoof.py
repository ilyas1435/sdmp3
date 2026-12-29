"""Scrub embedded metadata dates so timestamp spoofing leaves no recent date.

Pure sibling module (stdlib only, Flask-free). ``scrub_metadata_dates(path, ts)``
rewrites known date fields in place with the same byte length so directory
entries, inodes and playback order are never disturbed.
"""

import datetime
import os
import re
import struct
import zlib

MAX_READ = 32 * 1024 * 1024

_DATE_RE = re.compile(
    rb'(?<!\d)(\d{4})([:\-/])(\d{1,2})\2(\d{1,2})'
    rb'(?:(?:T| )(\d{1,2}):(\d{2})(?::(\d{2}))?(?:\.\d+)?'
    rb'(?:Z|[+\-]\d{2}:?\d{2})?)?(?!\d)'
)
_YEAR_RE = re.compile(rb'(?<!\d)((?:19|20)\d{2})(?!\d)')
_PDF_DATE_RE = re.compile(
    rb'(/(?:CreationDate|ModDate|Date|CreationTime)\s*\(\s*D:)'
    rb'(\d{4})(\d{2})(\d{2})(\d{2})?(\d{2})?(\d{2})?'
)


def _spoof_dt(timestamp):
    try:
        return datetime.datetime.fromtimestamp(float(timestamp))
    except (TypeError, ValueError, OSError, OverflowError):
        return datetime.datetime(2023, 1, 1, 0, 0, 0)


def replace_date_bytes(raw, timestamp, bare_year=False):
    """Replace date-looking text in *raw* bytes, preserving exact byte length."""
    if not raw:
        return raw
    dt = _spoof_dt(timestamp)
    year = '{:04d}'.format(dt.year).encode('ascii')

    def repl(match):
        sep = match.group(2)
        date_part = b'%s%s%s%s%s' % (
            year, sep, '{:02d}'.format(dt.month).encode('ascii'),
            sep, '{:02d}'.format(dt.day).encode('ascii'))
        result = date_part
        original = match.group(0)
        if match.group(5) is not None:
            clock_sep = b'T' if b'T' in original[:len(match.group(0))] else b' '
            # Detect the actual separator between date and clock (T or space).
            date_orig_len = (len(match.group(1)) + len(sep) + len(match.group(3))
                             + len(sep) + len(match.group(4)))
            clock_sep = original[date_orig_len:date_orig_len + 1]
            time_orig_len = (1 + len(match.group(5)) + 1 + len(match.group(6))
                             + (1 + len(match.group(7)) if match.group(7) is not None else 0))
            suffix = original[date_orig_len + time_orig_len:]
            result += clock_sep
            result += ('{:02d}:{:02d}'.format(dt.hour, dt.minute)).encode('ascii')
            if match.group(7) is not None:
                result += ':{:02d}'.format(dt.second).encode('ascii')
            result += suffix
        if len(result) != len(original):
            return original
        return result

    result = _DATE_RE.sub(repl, raw)
    if bare_year:
        result = _YEAR_RE.sub(lambda m: year if len(year) == len(m.group(1)) else m.group(1), result)
    return result


def _replace_in_place(data, writes, start, end, timestamp, bare_year=False):
    """Patch a byte range of *data* and record writes relative to file start."""
    if start < 0 or end <= start or end > len(data):
        return False
    old = bytes(data[start:end])
    new = replace_date_bytes(old, timestamp, bare_year=bare_year)
    if new == old or len(new) != len(old):
        return False
    data[start:end] = new
    writes.append((start, new))
    return True


def _set_bytes(data, writes, pos, payload, base=0):
    if pos < 0 or pos + len(payload) > len(data):
        return False
    if bytes(data[pos:pos + len(payload)]) == payload:
        return False
    data[pos:pos + len(payload)] = payload
    writes.append((base + pos, payload))
    return True


def _set_year(data, writes, pos, timestamp):
    payload = '{:04d}'.format(_spoof_dt(timestamp).year).encode('ascii')
    return _set_bytes(data, writes, pos, payload)


# --------------------------------------------------------------------------
# TIFF / EXIF
# --------------------------------------------------------------------------

_TIFF_DATE_TAGS = {0x0132, 0x9003, 0x9004, 0x001D}


def _patch_tiff(data, writes, tiff_start, timestamp):
    """Patch EXIF/TIFF ASCII date tags. Returns number of changed values."""
    if tiff_start + 8 > len(data):
        return 0
    order = bytes(data[tiff_start:tiff_start + 2])
    if order == b'II':
        endian = '<'
    elif order == b'MM':
        endian = '>'
    else:
        return 0
    try:
        magic = struct.unpack_from(endian + 'H', data, tiff_start + 2)[0]
        if magic != 42:
            return 0
        first = struct.unpack_from(endian + 'I', data, tiff_start + 4)[0]
    except struct.error:
        return 0

    changed = 0
    seen = set()
    pending = [first]
    while pending:
        rel = pending.pop()
        if not rel or rel in seen or rel >= len(data) - tiff_start:
            continue
        seen.add(rel)
        base = tiff_start + rel
        if base + 2 > len(data):
            continue
        try:
            count = struct.unpack_from(endian + 'H', data, base)[0]
        except struct.error:
            continue
        if count > 4096 or base + 2 + count * 12 > len(data):
            continue
        for i in range(count):
            entry = base + 2 + i * 12
            try:
                tag, typ, cnt = struct.unpack_from(endian + 'HHI', data, entry)
                value_field = entry + 8
                if tag in (0x8769, 0x8825, 0xA005):
                    pointer = struct.unpack_from(endian + 'I', data, value_field)[0]
                    pending.append(pointer)
                    continue
                if tag not in _TIFF_DATE_TAGS and not (
                        0x9000 <= tag <= 0x9005 or tag == 0xA420):
                    continue
                if typ != 2 or cnt == 0 or cnt > 128:
                    continue
                if cnt <= 4:
                    vpos = value_field
                else:
                    vpos = tiff_start + struct.unpack_from(endian + 'I', data, value_field)[0]
                if vpos + cnt > len(data):
                    continue
                raw = bytes(data[vpos:vpos + cnt]).rstrip(b'\x00')
                new = replace_date_bytes(raw, timestamp, bare_year=True)
                if len(new) > cnt:
                    new = new[:cnt]
                if new == raw:
                    continue
                payload = new.ljust(cnt, b'\x00')
                if _set_bytes(data, writes, vpos, payload):
                    changed += 1
            except struct.error:
                continue
    return changed


def _patch_xmp(data, writes, start, end, timestamp):
    changed = False
    # Text chunk may contain null-separated XML; copy range, patch, compare.
    old = bytes(data[start:end])
    new = replace_date_bytes(old, timestamp, bare_year=False)
    if new != old and len(new) == len(old):
        data[start:end] = new
        writes.append((start, new))
        changed = True
    return changed


# --------------------------------------------------------------------------
# JPEG
# --------------------------------------------------------------------------

def _scrub_jpeg(data, writes, timestamp):
    pos = 2
    changed = 0
    xmp_header = b'http://ns.adobe.com/xap/1.0/\x00'
    while pos + 4 <= len(data):
        if data[pos] != 0xFF:
            break
        marker = data[pos + 1]
        if marker in (0xD8, 0xD9) or 0xD0 <= marker <= 0xD7:
            pos += 2
            continue
        if marker == 0xDA:
            break
        seg_len = struct.unpack_from('>H', data, pos + 2)[0]
        if seg_len < 2:
            break
        payload = pos + 4
        seg_end = pos + 2 + seg_len
        if seg_end > len(data):
            break
        if marker == 0xE1:
            if data[payload:payload + 6] == b'Exif\x00\x00':
                changed += _patch_tiff(data, writes, payload + 6, timestamp)
            elif data[payload:payload + len(xmp_header)] == xmp_header:
                if _patch_xmp(data, writes, payload + len(xmp_header), seg_end, timestamp):
                    changed += 1
        pos = seg_end
    return changed


# --------------------------------------------------------------------------
# PNG / WebP
# --------------------------------------------------------------------------

def _png_crc(data, writes, chunk_start, length, ctype_pos):
    crc = struct.pack('>I', zlib.crc32(bytes(data[ctype_pos:ctype_pos + length + 4])) & 0xFFFFFFFF)
    _set_bytes(data, writes, chunk_start + 8 + length, crc)


def _scrub_png(data, writes, timestamp):
    if data[:8] != b'\x89PNG\r\n\x1a\n':
        return 0
    pos = 8
    changed = 0
    dt = _spoof_dt(timestamp)
    while pos + 12 <= len(data):
        length = struct.unpack_from('>I', data, pos)[0]
        ctype = bytes(data[pos + 4:pos + 8])
        body = pos + 8
        end = body + length
        if end + 4 > len(data):
            break
        before = len(writes)
        if ctype == b'tIME' and length == 7:
            payload = struct.pack('>HBBBBB', dt.year, dt.month, dt.day, dt.hour, dt.minute, dt.second)
            _set_bytes(data, writes, body, payload)
            if len(writes) > before:
                _png_crc(data, writes, pos, length, pos + 4)
        elif ctype == b'eXIf':
            if _patch_tiff(data, writes, body, timestamp):
                changed += 1
                _png_crc(data, writes, pos, length, pos + 4)
        elif ctype == b'tEXt':
            sep = data.find(b'\x00', body, end)
            if sep != -1:
                if _replace_in_place(data, writes, sep + 1, end, timestamp, bare_year=False):
                    changed += 1
                    _png_crc(data, writes, pos, length, pos + 4)
        elif ctype == b'iTXt':
            sep = data.find(b'\x00', body, end)
            if sep != -1 and sep + 3 <= end:
                comp_flag = data[sep + 1]
                # keyword\0 comp_flag comp_method language\0 translated\0 text
                rest = sep + 3
                lang_end = data.find(b'\x00', rest, end)
                if comp_flag == 0 and lang_end != -1:
                    trans_end = data.find(b'\x00', lang_end + 1, end)
                    if trans_end != -1:
                        old = bytes(data[trans_end + 1:end])
                        new = replace_date_bytes(old, timestamp, bare_year=False)
                        if new != old and len(new) == len(old):
                            data[trans_end + 1:end] = new
                            writes.append((trans_end + 1, new))
                            changed += 1
                            _png_crc(data, writes, pos, length, pos + 4)
        pos = end + 4
    return changed


def _scrub_webp(data, writes, timestamp):
    if data[:4] != b'RIFF' or data[8:12] != b'WEBP':
        return 0
    pos = 12
    changed = 0
    while pos + 8 <= len(data):
        ctype = bytes(data[pos:pos + 4])
        size = struct.unpack_from('<I', data, pos + 4)[0]
        body = pos + 8
        end = body + size
        if end > len(data):
            break
        if ctype == b'EXIF':
            start = body + (6 if data[body:body + 6] == b'Exif\x00\x00' else 0)
            changed += _patch_tiff(data, writes, start, timestamp)
        elif ctype == b'XMP ':
            if _patch_xmp(data, writes, body, end, timestamp):
                changed += 1
        pos = end + (size & 1)
    return changed


def _scrub_tiff_file(data, writes, timestamp):
    return _patch_tiff(data, writes, 0, timestamp)


# --------------------------------------------------------------------------
# ID3 / MP3
# --------------------------------------------------------------------------

_ID3_DATE_IDS = {
    b'TDRC', b'TYER', b'TDAT', b'TIME', b'TORY', b'TDOR', b'TRDA',
    b'TDEN', b'TDTG', b'TDRL', b'TSST', b'TMOO', b'TDAT', b'TDA', b'TIM',
    b'TYE', b'TOR', b'TRD', b'TDR',
}
_ID3_TEXT_ENCODINGS = {0: 'latin-1', 1: 'utf-16', 2: 'utf-16-be', 3: 'utf-8'}


def _synchsafe(raw):
    return ((raw[0] & 0x7F) << 21) | ((raw[1] & 0x7F) << 14) | ((raw[2] & 0x7F) << 7) | (raw[3] & 0x7F)


def _patch_id3v2(data, writes, timestamp):
    if len(data) < 10 or data[:3] != b'ID3':
        return 0
    version = data[3]
    flags = data[5]
    size = _synchsafe(data[6:10])
    tag_end = min(len(data), 10 + size)
    if flags & 0x80:
        return 0  # unsynchronisation makes offsets unreliable
    pos = 10
    if flags & 0x40 and version >= 3:
        if pos + 4 > tag_end:
            return 0
        if version == 3:
            ext = struct.unpack_from('>I', data, pos)[0]
        else:
            ext = _synchsafe(data[pos:pos + 4])
        pos += 4 + max(0, ext - 4 if version == 4 else ext)
    changed = 0
    while pos < tag_end:
        if version == 2:
            if pos + 6 > tag_end:
                break
            fid = bytes(data[pos:pos + 3])
            if fid == b'\x00\x00\x00':
                break
            flen = (data[pos + 3] << 16) | (data[pos + 4] << 8) | data[pos + 5]
            header_len = 6
        else:
            if pos + 10 > tag_end:
                break
            fid = bytes(data[pos:pos + 4])
            if fid == b'\x00\x00\x00\x00':
                break
            if version == 4:
                flen = _synchsafe(data[pos + 4:pos + 8])
            else:
                flen = struct.unpack_from('>I', data, pos + 4)[0]
            header_len = 10
        body = pos + header_len
        end = body + flen
        if flen <= 0 or end > tag_end:
            break
        if fid in _ID3_DATE_IDS and flen >= 2:
            enc = data[body]
            codec = _ID3_TEXT_ENCODINGS.get(enc)
            if codec:
                raw = bytes(data[body + 1:end])
                try:
                    text = raw.decode(codec)
                    year_only = fid not in (b'TDRC', b'TDOR', b'TRDA', b'TDEN', b'TDTG', b'TDRL', b'TDR')
                    patched = replace_date_bytes(
                        text.encode('latin-1', errors='replace'), timestamp,
                        bare_year=True).decode('latin-1', errors='replace')
                    if year_only:
                        m = re.match(r'^(\d{4})(.*)$', text, re.S)
                        if m:
                            patched = '{:04d}{}'.format(_spoof_dt(timestamp).year, m.group(2))
                    elif not _DATE_RE.search(text.encode('latin-1', errors='replace')):
                        patched = text
                    new_raw = patched.encode(codec)
                except (UnicodeError, LookupError):
                    new_raw = raw
                if len(new_raw) == len(raw) and new_raw != raw:
                    data[body + 1:end] = new_raw
                    writes.append((body + 1, new_raw))
                    changed += 1
        pos = end
    return changed


def _scrub_mp3(data, writes, timestamp):
    changed = _patch_id3v2(data, writes, timestamp)
    if len(data) >= 128 and data[-128:-125] == b'TAG':
        pos = len(data) - 128 + 93
        if bytes(data[pos:pos + 4]).isdigit():
            if _set_year(data, writes, pos, timestamp):
                changed += 1
    return changed


# --------------------------------------------------------------------------
# FLAC / WAV
# --------------------------------------------------------------------------

_FLAC_DATE_KEYS = {
    b'DATE', b'YEAR', b'ORIGINALDATE', b'ORIGINALYEAR', b'RELEASEDATE',
    b'CREATIONDATE', b'TRACKTOTAL', b'RECORDINGDATE',
}
_FLAC_DATE_KEYS.discard(b'TRACKTOTAL')


def _scrub_flac(data, writes, timestamp):
    if data[:4] != b'fLaC':
        return 0
    pos = 4
    changed = 0
    while pos + 4 <= len(data):
        header = data[pos]
        last = bool(header & 0x80)
        btype = header & 0x7F
        length = (data[pos + 1] << 16) | (data[pos + 2] << 8) | data[pos + 3]
        body = pos + 4
        end = body + length
        if end > len(data):
            break
        if btype == 4 and length >= 8:
            try:
                p = body
                vlen = struct.unpack_from('<I', data, p)[0]
                p += 4 + vlen
                if p + 4 <= end:
                    count = struct.unpack_from('<I', data, p)[0]
                    p += 4
                    for _ in range(min(count, 1024)):
                        if p + 4 > end:
                            break
                        clen = struct.unpack_from('<I', data, p)[0]
                        p += 4
                        if p + clen > end:
                            break
                        comment = bytes(data[p:p + clen])
                        eq = comment.find(b'=')
                        if eq > 0 and comment[:eq].upper() in _FLAC_DATE_KEYS:
                            val = comment[eq + 1:]
                            new_val = replace_date_bytes(val, timestamp, bare_year=True)
                            if new_val != val and len(new_val) == len(val):
                                data[p + eq + 1:p + clen] = new_val
                                writes.append((p + eq + 1, new_val))
                                changed += 1
                        p += clen
            except (struct.error, IndexError):
                pass
        pos = end
        if last:
            break
    return changed


def _scrub_wav(data, writes, timestamp):
    if data[:4] != b'RIFF' or data[8:12] != b'WAVE':
        return 0
    pos = 12
    changed = 0
    while pos + 8 <= len(data):
        ctype = bytes(data[pos:pos + 4])
        size = struct.unpack_from('<I', data, pos + 4)[0]
        body = pos + 8
        end = min(len(data), body + size)
        if ctype == b'LIST' and body + 4 <= end and data[body:body + 4] == b'INFO':
            p = body + 4
            while p + 8 <= end:
                sid = bytes(data[p:p + 4])
                slen = struct.unpack_from('<I', data, p + 4)[0]
                sbody = p + 8
                send = min(end, sbody + slen)
                if sid in (b'ICRD', b'IDIT', b'ISFT', b'IENG'):
                    raw = bytes(data[sbody:send])
                    new = replace_date_bytes(raw, timestamp, bare_year=(sid in (b'ICRD',)))
                    if new != raw and len(new) == len(raw):
                        data[sbody:send] = new
                        writes.append((sbody, new))
                        changed += 1
                p = send + (slen & 1)
        elif ctype == b'id3 ' or ctype == b'ID3 ':
            changed += _patch_id3v2(data, writes, timestamp)
        elif ctype == b'bext' and size >= 602:
            for off in (body + 320, body + 330):
                if off + 10 <= end:
                    raw = bytes(data[off:off + 10])
                    new = replace_date_bytes(raw, timestamp)
                    if new != raw:
                        data[off:off + 10] = new
                        writes.append((off, new))
                        changed += 1
        pos = end + (size & 1)
    return changed


# --------------------------------------------------------------------------
# MP4 / M4A
# --------------------------------------------------------------------------

def _mp4_time_for(timestamp):
    return int(timestamp) + 2082844800


def _scrub_mp4(data, writes, timestamp):
    if len(data) < 8:
        return 0
    changed = 0
    epoch = _mp4_time_for(timestamp)
    containers = {b'moov', b'trak', b'mdia', b'minf', b'stbl', b'udta', b'edts', b'ilst'}
    time_atoms = {b'mvhd', b'tkhd', b'mdhd'}

    def walk(start, end, depth=0):
        nonlocal changed
        if depth > 12:
            return
        pos = start
        while pos + 8 <= end:
            try:
                size = struct.unpack_from('>I', data, pos)[0]
                atype = bytes(data[pos + 4:pos + 8])
            except struct.error:
                break
            header = 8
            if size == 1 and pos + 16 <= end:
                size = struct.unpack_from('>Q', data, pos + 8)[0]
                header = 16
            elif size == 0:
                size = end - pos
            if size < header or pos + size > end:
                break
            body = pos + header
            if atype in containers:
                if atype == b'ilst':
                    walk(body, pos + size, depth + 1)
                else:
                    walk(body, pos + size, depth + 1)
            elif atype == b'meta':
                # meta is usually a full box: 4 bytes version/flags before children.
                child = body + 4
                if child + 8 <= pos + size and bytes(data[child + 4:child + 8]).isalnum():
                    walk(child, pos + size, depth + 1)
                else:
                    walk(body, pos + size, depth + 1)
            elif atype == b'\xa9day':
                walk_other = pos + size
                # ©day contains a data atom: size(4) 'data'(4) type(4) locale(4) value
                q = body
                while q + 8 <= walk_other:
                    sub_size = struct.unpack_from('>I', data, q)[0]
                    sub_type = bytes(data[q + 4:q + 8])
                    if sub_size < 8 or q + sub_size > walk_other:
                        break
                    if sub_type == b'data' and sub_size > 16:
                        vstart = q + 16
                        vend = q + sub_size
                        old = bytes(data[vstart:vend])
                        new = replace_date_bytes(old, timestamp, bare_year=True)
                        if new != old and len(new) == len(old):
                            data[vstart:vend] = new
                            writes.append((vstart, new))
                            changed += 1
                    q += sub_size
            elif atype in time_atoms:
                if body + 8 <= pos + size:
                    version = data[body]
                    if version == 0:
                        off = body + 4
                        fmt = '>II'
                        count = 2
                    elif version == 1 and body + 20 <= pos + size:
                        off = body + 4
                        fmt = '>QQ'
                        count = 2
                    else:
                        off = 0
                        count = 0
                    if count:
                        vals = list(struct.unpack_from(fmt, data, off))
                        for idx, val in enumerate(vals):
                            if val == 0:
                                continue
                            new_val = epoch + idx * 60
                            if version == 0:
                                payload = struct.pack('>I', new_val & 0xFFFFFFFF)
                            else:
                                payload = struct.pack('>Q', new_val)
                            if _set_bytes(data, writes, off + idx * (4 if version == 0 else 8), payload):
                                changed += 1
            pos += size

    walk(0, len(data))
    return changed


# --------------------------------------------------------------------------
# PDF
# --------------------------------------------------------------------------

def _scrub_pdf(data, writes, timestamp):
    if not data.lstrip()[:5].startswith(b'%PDF'):
        return 0
    dt = _spoof_dt(timestamp)
    changed = 0

    def repl(match):
        nonlocal changed
        head = match.group(1)
        old = match.group(0)
        digits = (b'%04d%02d%02d%02d%02d%02d' % (
            dt.year, dt.month, dt.day, dt.hour, dt.minute, dt.second))
        original = b''.join(group or b'' for group in match.groups()[1:])
        new = head + digits[:len(original)] + old[len(head) + len(original):]
        if len(new) != len(old):
            return old
        changed += 1
        return new

    old = bytes(data)
    new = _PDF_DATE_RE.sub(repl, old)
    if new != old:
        # Re-scan differences; PDF is usually small enough to record whole span.
        # Record only changed slices to keep writes bounded.
        start = None
        for i in range(max(len(old), len(new))):
            a = old[i:i + 1]
            b = new[i:i + 1]
            if a != b:
                if start is None:
                    start = i
            elif start is not None:
                payload = new[start:i]
                data[start:i] = payload
                writes.append((start, payload))
                start = None
        if start is not None:
            payload = new[start:]
            data[start:] = payload
            writes.append((start, payload))
    if changed:
        # Also scrub XMP / other plain-text dates in the PDF head.
        _patch_xmp(data, writes, 0, len(data), timestamp)
    return changed


# --------------------------------------------------------------------------
# Dispatch / file API
# --------------------------------------------------------------------------

def _extension(path):
    return os.path.splitext(str(path))[1].lower()


def _detect(data, ext):
    if data[:2] == b'\xff\xd8':
        return 'jpeg'
    if data[:8] == b'\x89PNG\r\n\x1a\n':
        return 'png'
    if data[:4] == b'RIFF' and data[8:12] == b'WEBP':
        return 'webp'
    if data[:4] in (b'II*\x00', b'MM\x00*'):
        return 'tiff'
    if data[:3] == b'ID3' or ext == '.mp3':
        return 'mp3'
    if data[:4] == b'fLaC':
        return 'flac'
    if data[:4] == b'RIFF' and data[8:12] == b'WAVE':
        return 'wav'
    if ext in ('.mp4', '.m4a', '.m4b', '.m4v', '.mov', '.3gp', '.3g2'):
        return 'mp4'
    if ext == '.pdf' or data[:5] == b'%PDF-':
        return 'pdf'
    if ext in ('.jpg', '.jpeg'):
        return 'jpeg'
    if ext == '.png':
        return 'png'
    if ext == '.webp':
        return 'webp'
    if ext in ('.tif', '.tiff'):
        return 'tiff'
    if ext == '.flac':
        return 'flac'
    if ext == '.wav':
        return 'wav'
    return ''


_HANDLERS = {
    'jpeg': _scrub_jpeg,
    'png': _scrub_png,
    'webp': _scrub_webp,
    'tiff': _scrub_tiff_file,
    'mp3': _scrub_mp3,
    'flac': _scrub_flac,
    'wav': _scrub_wav,
    'mp4': _scrub_mp4,
    'pdf': _scrub_pdf,
}


def _flush_writes(path, writes):
    if not writes:
        return False
    merged = []
    for pos, payload in sorted(writes, key=lambda item: item[0]):
        if not payload:
            continue
        start = pos
        end = pos + len(payload)
        data = bytearray(payload)
        if merged and start <= merged[-1][0] + len(merged[-1][1]):
            prev_start, prev_data = merged[-1]
            prev_end = prev_start + len(prev_data)
            if end > prev_end:
                prev_data.extend(data[prev_end - start:])
            # Fully covered by previous write: skip.
            continue
        merged.append((start, bytearray(data)))
    with open(path, 'r+b') as handle:
        for pos, payload in merged:
            handle.seek(pos)
            handle.write(payload)
    return True


def scrub_metadata_dates(path, timestamp):
    """Scrub embedded metadata dates in *path* to *timestamp*, in place.

    Returns True when anything changed. Best-effort: unreadable or unsupported
    files are left untouched without raising.
    """
    try:
        if not path or os.path.islink(path) or not os.path.isfile(path):
            return False
        size = os.path.getsize(path)
        if size <= 0 or size > MAX_READ:
            return False
        ext = _extension(path)
        with open(path, 'rb') as handle:
            data = bytearray(handle.read())
        kind = _detect(data, ext)
        handler = _HANDLERS.get(kind)
        if not handler:
            return False
        writes = []
        changed = handler(data, writes, timestamp)
        if not changed:
            # Still apply generic XMP-ish date replacement only for known metadata containers.
            return False
        return _flush_writes(path, writes)
    except Exception:
        return False


def _self_test():
    import tempfile
    ts = datetime.datetime(2023, 5, 6, 7, 8, 9).timestamp()
    jpeg = bytearray(b'\xff\xd8\xff\xe1\x00\x22Exif\x00\x00II*\x00\x08\x00\x00\x00'
                     b'\x01\x00\x32\x01\x02\x00\x14\x00\x00\x00\x1a\x00\x00\x00'
                     b'\x00\x00\x00\x00\x202024:01:02 03:04:05\x00')
    # Keep the tiny fixture consistent: use a straightforward TIFF builder below.
    def build_jpeg():
        date = b'2024:01:02 03:04:05\x00'
        tiff = bytearray(b'II*\x00\x08\x00\x00\x00')
        tiff += struct.pack('<H', 1)
        tiff += struct.pack('<HHI', 0x0132, 2, len(date))
        tiff += struct.pack('<I', 8 + 2 + 12 + 4)
        tiff += struct.pack('<I', 0)
        tiff += date
        app1 = b'Exif\x00\x00' + bytes(tiff)
        return b'\xff\xd8\xff\xe1' + struct.pack('>H', len(app1) + 2) + app1 + b'\xff\xd9'

    payload = build_jpeg()
    with tempfile.NamedTemporaryFile(suffix='.jpg', delete=False) as fh:
        fh.write(payload)
        temp = fh.name
    try:
        assert scrub_metadata_dates(temp, ts), 'JPEG not scrubbed'
        with open(temp, 'rb') as fh:
            out = fh.read()
        assert len(out) == len(payload)
        assert b'2023:05:06 07:08:09' in out
        assert b'2024:' not in out
        assert replace_date_bytes(b'2024-01-02T03:04:05.123Z', ts) == b'2023-05-06T07:08:09.123Z'
        assert replace_date_bytes(b'2024', ts, bare_year=True) == b'2023'
        assert scrub_metadata_dates('/nonexistent/file.jpg', ts) is False
    finally:
        os.unlink(temp)
    print('sdmp3_date_spoof self-test: ok')


if __name__ == '__main__':
    _self_test()
