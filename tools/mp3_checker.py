"""MP3 integrity checker for the sdmp3 Advanced Toolbox.

analyze(root)  counts MP3 files quickly
run(root, ...) walks the file(s) frame by frame and reports damaged files
delete_files(root, files) deletes damaged MP3 files after re-checking them
"""

import os
import stat as stat_module

_CHUNK = 2 * 1024 * 1024
_FIND_CHUNK = 64 * 1024
_FAST_FIRST = 64 * 1024
_FAST_TAIL = 128 * 1024
_FAST_MID = 16 * 1024
_FAST_FULL_LIMIT = 512 * 1024
_BITRATES = {
    (3, 1): [0, 32, 64, 96, 128, 160, 192, 224, 256, 288, 320, 352, 384, 416, 448],
    (3, 2): [0, 32, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320, 384],
    (3, 3): [0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320],
    (2, 1): [0, 32, 48, 56, 64, 80, 96, 112, 128, 144, 160, 176, 192, 224, 256],
    (2, 2): [0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160],
    (2, 3): [0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160],
    (0, 1): [0, 32, 48, 56, 64, 80, 96, 112, 128, 144, 160, 176, 192, 224, 256],
    (0, 2): [0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160],
    (0, 3): [0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160],
}
_SAMPLE_RATES = {
    3: [44100, 48000, 32000],
    2: [22050, 24000, 16000],
    0: [11025, 12000, 8000],
}


def _format_size(num):
    value = max(0.0, float(num or 0))
    if value < 1024:
        return '{} بايت'.format(int(round(value)))
    if value < 1048576:
        return '{:.0f} ك.ب'.format(value / 1024.0)
    if value < 1073741824:
        return '{:.1f} م.ب'.format(value / 1048576.0)
    return '{:.2f} ج.ب'.format(value / 1073741824.0)


def parse_frame_header(header):
    """Return MPEG audio frame info, or None for an invalid header."""
    if len(header) < 4:
        return None
    return _parse_frame_at(header, 0)


def _parse_frame_at(buf, offset):
    """Same parser as parse_frame_header but reads 4 bytes in place (no slice)."""
    b0, b1, b2, b3 = buf[offset], buf[offset + 1], buf[offset + 2], buf[offset + 3]
    if b0 != 0xFF or (b1 & 0xE0) != 0xE0:
        return None
    version = (b1 >> 3) & 0x03
    layer_bits = (b1 >> 1) & 0x03
    if version == 1 or layer_bits == 0:
        return None
    layer = 4 - layer_bits  # 1=L1, 2=L2, 3=L3
    bitrate_idx = (b2 >> 4) & 0x0F
    sample_idx = (b2 >> 2) & 0x03
    if bitrate_idx in (0, 15) or sample_idx == 3:
        return None
    if (b3 & 0x03) == 2:  # reserved emphasis
        return None
    bitrate = _BITRATES[(version, layer)][bitrate_idx] * 1000
    sample_rate = _SAMPLE_RATES[version][sample_idx]
    padding = (b2 >> 1) & 0x01
    if layer == 1:
        frame_len = (12 * bitrate // sample_rate + padding) * 4
    elif layer == 3 and version != 3:
        frame_len = 72 * bitrate // sample_rate + padding
    else:
        frame_len = 144 * bitrate // sample_rate + padding
    if frame_len < 24:
        return None
    return {
        'version': version,
        'layer': layer,
        'bitrate': bitrate,
        'sample_rate': sample_rate,
        'frame_len': frame_len,
        'channels': 1 if ((b3 >> 6) & 0x03) == 3 else 2,
    }


def _trim_end_tags(fh, size):
    """Return the end offset of MPEG audio, excluding ID3v1/APE tags."""
    end = size
    if end >= 128:
        fh.seek(end - 128)
        if fh.read(3) == b'TAG':
            end -= 128
    if end >= 32:
        fh.seek(end - 32)
        footer = fh.read(32)
        if footer[:8] == b'APETAGEX':
            tag_size = int.from_bytes(footer[12:16], 'little')
            start = end - tag_size
            if start >= 32:
                fh.seek(start - 32)
                if fh.read(8) == b'APETAGEX':
                    start -= 32
            if 0 <= start < end:
                end = start
    return end


def _find_first_frame(fh, start, end):
    if end - start < 4:
        return None
    fh.seek(start)
    window = fh.read(min(_FIND_CHUNK, end - start))
    base = start
    while True:
        limit = len(window)
        pos = 0
        while pos + 4 <= limit:
            if window[pos] == 0xFF:
                info = _parse_frame_at(window, pos)
                if info:
                    nxt = pos + info['frame_len']
                    if nxt == len(window) and base + nxt < end:
                        need = min(len(window), nxt + 4)
                        fh.seek(base)
                        window = fh.read(need) if need <= _FIND_CHUNK else window
                    if nxt + 4 <= len(window):
                        info2 = _parse_frame_at(window, nxt)
                        if (info2 and info2['version'] == info['version'] and
                                info2['layer'] == info['layer'] and
                                info2['sample_rate'] == info['sample_rate']):
                            return base + pos, info
                    elif base + nxt >= end and base + nxt == end:
                        return base + pos, info
            pos += 1
        if base + len(window) >= end:
            return None
        base += max(1, len(window) - 3)
        fh.seek(base)
        more = fh.read(min(_FIND_CHUNK, end - base))
        if not more:
            return None
        window = window[-3:] + more


def _same_props(info, first_info):
    return (info['version'] == first_info['version'] and
            info['layer'] == first_info['layer'] and
            info['sample_rate'] == first_info['sample_rate'])


def _walk_partial(fh, start, stop, end, first_info):
    """Validate a contiguous frame chain from start until cursor >= stop."""
    cursor = start
    frames = 0
    fh.seek(cursor)
    window = b''
    base = cursor
    while cursor < stop:
        off = cursor - base
        if off + 4 > len(window):
            if cursor + 4 > end:
                return False, 'truncated', 'إطار MP3 الأخير مقطوع', frames
            fh.seek(cursor)
            window = fh.read(min(_CHUNK, end - cursor))
            base = cursor
            off = 0
            if len(window) < 4:
                return False, 'truncated', 'إطار MP3 الأخير مقطوع', frames
        info = _parse_frame_at(window, off)
        if not info:
            return False, 'bad_frame', 'ترويسة إطار MP3 غير صالحة عند {}'.format(frames + 1), frames
        if not _same_props(info, first_info):
            return False, 'inconsistent', 'خصائص الإطارات غير متسقة', frames
        flen = info['frame_len']
        if cursor + flen > end:
            return False, 'truncated', 'إطار MP3 الأخير مقطوع', frames
        frames += 1
        cursor += flen
        if off + flen > len(window) and cursor < end:
            base = cursor
            window = b''
    return True, '', '', frames


def _tail_chain_ok(fh, start, end, first_info):
    """The MP3 must end exactly on a valid frame boundary."""
    win_start = max(start, end - _FAST_TAIL)
    fh.seek(win_start)
    data = fh.read(end - win_start)
    n = len(data)
    attempts = 0
    pos = 0
    while pos + 8 <= n:
        if data[pos] == 0xFF:
            info = _parse_frame_at(data, pos)
            if info and _same_props(info, first_info):
                cur = pos
                ok = True
                while cur < n:
                    if cur + 4 > n:
                        ok = False
                        break
                    inf = _parse_frame_at(data, cur)
                    if not inf or not _same_props(inf, first_info):
                        ok = False
                        break
                    flen = inf['frame_len']
                    if cur + flen > n:
                        ok = False
                        break
                    cur += flen
                if ok and cur == n:
                    return True
                attempts += 1
                if attempts > 64:
                    return False
        pos += 1
    return False


def _middle_sample_ok(fh, start, end, first_info):
    span = end - start
    for frac in (0.34, 0.67):
        pos = start + int(span * frac)
        fh.seek(pos)
        chunk = fh.read(min(_FAST_MID, end - pos))
        if len(chunk) < 8:
            continue
        found = False
        for off in range(0, len(chunk) - 8):
            if chunk[off] != 0xFF:
                continue
            info = _parse_frame_at(chunk, off)
            if not info or not _same_props(info, first_info):
                continue
            nxt = off + info['frame_len']
            if nxt + 4 <= len(chunk):
                info2 = _parse_frame_at(chunk, nxt)
                if info2 and _same_props(info2, first_info):
                    found = True
                    break
        if not found:
            return False
    return True


def check_mp3(path, deep=True):
    """Return (ok, reason_code, reason_text, frame_count).

    deep=False checks the start, middle samples and exact end boundary in O(1)
    reads; deep=True walks every frame in the file.
    """
    try:
        st = os.stat(path)
    except OSError:
        return False, 'unreadable', 'تعذر قراءة الملف', 0
    if not stat_module.S_ISREG(st.st_mode):
        return False, 'not_file', 'ليس ملفاً عادياً', 0
    size = int(st.st_size or 0)
    if size <= 0:
        return False, 'empty', 'الملف فارغ', 0
    try:
        fh = open(path, 'rb')
    except OSError:
        return False, 'unreadable', 'تعذر فتح الملف', 0
    try:
        start = 0
        # Skip one or more ID3v2 tags at the beginning.
        while True:
            fh.seek(start)
            head = fh.read(10)
            if len(head) < 10 or head[:3] != b'ID3':
                break
            if any(b & 0x80 for b in head[6:10]):
                return False, 'bad_id3', 'ترويسة ID3 غير صالحة', 0
            tag_size = ((head[6] & 0x7F) << 21 | (head[7] & 0x7F) << 14 |
                        (head[8] & 0x7F) << 7 | (head[9] & 0x7F))
            total = 10 + tag_size
            if head[3] == 4 and (head[5] & 0x10):
                total += 10
            if start + total > size:
                return False, 'bad_id3', 'ترويسة ID3 تتجاوز حجم الملف', 0
            start += total
            if start >= size:
                return False, 'no_audio', 'الملف يحتوي على وسوم فقط بلا صوت', 0

        end = _trim_end_tags(fh, size)
        if end - start < 4:
            return False, 'no_frame', 'لا يوجد إطار MP3 صالح', 0

        found = _find_first_frame(fh, start, end)
        if not found:
            return False, 'no_frame', 'لم يتم العثور على إطار MP3 صالح', 0
        first_pos, first_info = found
        if first_pos != start:
            # Allow only tiny leading padding/junk; large junk = damaged.
            leading = first_pos - start
            if leading > 4096:
                return False, 'junk', 'بيانات غير صالحة قبل بداية الصوت', 0

        if not deep and (end - start) > _FAST_FULL_LIMIT:
            first_stop = min(end, first_pos + _FAST_FIRST)
            ok, code, reason, frames = _walk_partial(
                fh, first_pos, first_stop, end, first_info)
            if not ok:
                return False, code, reason, frames
            if not _tail_chain_ok(fh, first_pos, end, first_info):
                # Distinguish a cut last frame from garbage in the tail.
                return False, 'truncated', 'إطار MP3 الأخير مقطوع', frames
            if not _middle_sample_ok(fh, first_pos, end, first_info):
                return False, 'bad_frame', 'تلف في منتصف الملف', frames
            return True, '', '', frames

        cursor = first_pos
        frames = 0
        # Buffered sequential reader: one read syscall per 2 MB.
        fh.seek(cursor)
        window = b''
        base = cursor
        while cursor < end:
            off = cursor - base
            if off + 4 > len(window):
                if cursor + 4 > end:
                    # Few trailing bytes after the last complete frame.
                    remaining = end - cursor
                    if remaining <= 3:
                        break
                    return False, 'trailing', 'بيانات زائدة بعد آخر إطار', frames
                fh.seek(cursor)
                window = fh.read(min(_CHUNK, end - cursor))
                base = cursor
                off = 0
                if len(window) < 4:
                    return False, 'truncated', 'إطار MP3 الأخير مقطوع', frames
            info = _parse_frame_at(window, off)
            if not info:
                return False, 'bad_frame', 'ترويسة إطار MP3 غير صالحة عند {}'.format(frames + 1), frames
            if (info['version'] != first_info['version'] or
                    info['layer'] != first_info['layer'] or
                    info['sample_rate'] != first_info['sample_rate']):
                return False, 'inconsistent', 'خصائص الإطارات غير متسقة', frames
            flen = info['frame_len']
            if cursor + flen > end:
                return False, 'truncated', 'إطار MP3 الأخير مقطوع', frames
            frames += 1
            cursor += flen
            if off + flen > len(window) and cursor < end:
                # Refill window starting at cursor on next iteration.
                base = cursor
                window = b''
        if frames <= 0:
            return False, 'no_frame', 'لم يتم العثور على إطار MP3 صالح', 0
        if cursor < end:
            fh.seek(cursor)
            tail = fh.read(end - cursor)
            if len(tail) > 3 and any(b != 0 for b in tail):
                return False, 'trailing', 'بيانات زائدة بعد آخر إطار', frames
        return True, '', '', frames
    except OSError:
        return False, 'unreadable', 'تعذر قراءة الملف', 0
    finally:
        try:
            fh.close()
        except OSError:
            pass


def _list_mp3_files(root, recursive=True):
    if os.path.isfile(root):
        if root.lower().endswith('.mp3') and not os.path.islink(root):
            return [root]
        return []
    files = []
    if recursive:
        for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
            dirnames[:] = sorted(
                d for d in dirnames
                if not os.path.islink(os.path.join(dirpath, d)))
            for name in sorted(filenames):
                if name.lower().endswith('.mp3'):
                    full = os.path.join(dirpath, name)
                    if not os.path.islink(full):
                        files.append(full)
    else:
        try:
            with os.scandir(root) as entries:
                for entry in entries:
                    if (entry.name.lower().endswith('.mp3') and
                            entry.is_file(follow_symlinks=False)):
                        files.append(entry.path)
        except OSError:
            pass
        files.sort()
    return files


def analyze(root):
    path = os.path.abspath(str(root))
    if not os.path.exists(path):
        raise RuntimeError('المسار غير موجود')
    if os.path.isfile(path) and not path.lower().endswith('.mp3'):
        raise RuntimeError('اختر ملف MP3 أو مجلداً يحتوي على ملفات MP3.')
    count = len(_list_mp3_files(path, recursive=True))
    rows = [
        {'key': 'files', 'label': 'ملفات MP3', 'value': '{} ملف'.format(count),
         'icon': 'ico-music', 'ltr': False},
        {'key': 'path', 'label': 'المجلد', 'value': path,
         'icon': 'ico-folder', 'ltr': True},
    ]
    return {
        'kind': 'mp3_check',
        'root': path,
        'mp3_count': count,
        'rows': rows,
        'summary': {'title': 'فحص ملفات MP3', 'rows': rows},
        'note': 'اضغط «فحص الملفات» للتحقق من سلامة الملفات.',
    }


def run(root, options, progress):
    path = os.path.abspath(str(root))
    if not os.path.exists(path):
        raise RuntimeError('المسار غير موجود')
    if os.path.isfile(path) and not path.lower().endswith('.mp3'):
        raise RuntimeError('اختر ملف MP3 أو مجلداً يحتوي على ملفات MP3.')
    options = options or {}
    recursive = bool(options.get('recursive', True))
    files = _list_mp3_files(path, recursive=recursive)
    total = len(files)
    progress.set_total(total)
    if total == 0:
        rows = [{'key': 'checked', 'label': 'تم فحص', 'value': '0 ملف',
                 'icon': 'ico-music', 'ltr': False}]
        return {
            'tool_id': 'mp3_checker',
            'root': path,
            'checked': 0,
            'healthy': 0,
            'damaged_count': 0,
            'damaged': [],
            'summary': {'title': 'فحص ملفات MP3', 'rows': rows,
                        'note': 'لم يتم العثور على ملفات MP3 في هذا المسار.'},
            'note': 'لم يتم العثور على ملفات MP3 في هذا المسار.',
        }

    deep = bool(options.get('deep', False))
    damaged = []
    healthy = 0
    checked = 0
    for index, full in enumerate(files):
        if progress.cancelled():
            raise RuntimeError('تم إلغاء الفحص')
        rel = os.path.relpath(full, path if os.path.isdir(path) else os.path.dirname(path))
        name = os.path.basename(full)
        progress.update(current=rel, message='جاري فحص {} من {}'.format(index + 1, total))
        try:
            st = os.stat(full)
            size = int(st.st_size or 0)
        except OSError:
            size = 0
        ok, code, reason, frames = check_mp3(full, deep=deep)
        checked += 1
        if ok:
            healthy += 1
        else:
            damaged.append({
                'path': full,
                'name': name,
                'rel': rel,
                'size': size,
                'size_text': _format_size(size),
                'reason': reason,
                'code': code,
                'frames': frames,
            })
        progress.increment(1, current=rel,
                           message='جاري فحص {} من {}'.format(index + 1, total))

    damaged_count = len(damaged)
    mode_hint = 'فحص عميق لكل الإطارات' if deep else 'فحص سريع (البداية والمنتصف والنهاية)'
    if damaged_count:
        note = 'وجد {} ملف تالف — {}. راجعه بالأسفل ويمكنك حذفه نهائياً بزر «حذف التالف».'.format(damaged_count, mode_hint)
        damage_tone = 'warn'
        damage_icon = 'ico-alert'
    else:
        note = 'جميع ملفات MP3 سليمة — {}.'.format(mode_hint)
        damage_tone = 'ok'
        damage_icon = 'ico-check'
    rows = [
        {'key': 'checked', 'label': 'تم فحص', 'value': '{} ملف'.format(checked),
         'icon': 'ico-music', 'ltr': False, 'tone': 'ok'},
        {'key': 'damaged', 'label': 'ملفات تالفة', 'value': str(damaged_count),
         'icon': damage_icon, 'tone': damage_tone, 'ltr': False},
        {'key': 'healthy', 'label': 'ملفات سليمة', 'value': str(healthy),
         'icon': 'ico-check', 'tone': 'ok', 'ltr': False},
    ]
    return {
        'tool_id': 'mp3_checker',
        'root': path,
        'checked': checked,
        'healthy': healthy,
        'damaged_count': damaged_count,
        'damaged': damaged,
        'summary': {'title': 'فحص ملفات MP3', 'rows': rows, 'note': note},
        'note': note,
    }


def delete_files(root, files):
    root_path = os.path.abspath(str(root))
    if not os.path.exists(root_path):
        raise RuntimeError('المسار غير موجود')
    if isinstance(files, str):
        files = [files]
    if not isinstance(files, list):
        raise RuntimeError('قائمة الملفات غير صالحة')
    root_abs = os.path.abspath(root_path)
    root_real = os.path.realpath(root_path)
    is_single = os.path.isfile(root_path)
    deleted = []
    failed = []
    for raw in files[:5000]:
        if not isinstance(raw, str) or not raw.strip():
            continue
        candidate = raw if os.path.isabs(raw) else os.path.join(root_abs, raw)
        full = os.path.abspath(candidate)
        if is_single:
            inside = full == root_abs
        else:
            inside = full.startswith(root_abs + os.sep)
        real = os.path.realpath(full)
        if is_single:
            real_inside = real == root_real
        else:
            real_inside = real.startswith(root_real + os.sep)
        if not inside or not real_inside:
            failed.append({'path': raw, 'reason': 'المسار خارج المجلد المحدد'})
            continue
        if os.path.islink(full) or not os.path.isfile(full):
            failed.append({'path': full, 'reason': 'ليس ملفاً عادياً'})
            continue
        if not full.lower().endswith('.mp3'):
            failed.append({'path': full, 'reason': 'ليس ملف MP3'})
            continue
        ok, _code, _reason, _frames = check_mp3(full, deep=True)
        if ok:
            failed.append({'path': full, 'reason': 'الملف سليم — لم يُحذف'})
            continue
        try:
            try:
                os.unlink(full)
            except PermissionError:
                os.chmod(full, 0o777)
                os.unlink(full)
            deleted.append(full)
        except OSError as exc:
            failed.append({'path': full, 'reason': 'تعذر الحذف: {}'.format(exc)})
    return {
        'success': len(failed) == 0,
        'deleted': deleted,
        'deleted_count': len(deleted),
        'failed': failed,
        'checked': len(files),
    }
