"""File and folder metadata viewer for the sdmp3 Advanced Toolbox.

analyze(root)  synchronous metadata read
run(root, ...) same metadata as a job result (dates, type, size/contents)
"""

import datetime
import mimetypes
import os
import stat as stat_module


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
    rows = []

    def add_row(key, label, value, icon='', ltr=True):
        rows.append({
            'key': key,
            'label': label,
            'value': value,
            'icon': icon,
            'ltr': bool(ltr),
        })

    for key, label in (
        ('modified', 'آخر تعديل'),
        ('created', 'تاريخ الإنشاء'),
        ('accessed', 'آخر وصول'),
        ('changed', 'آخر تغيير'),
    ):
        entry = dates.get(key)
        if entry and entry.get('text'):
            add_row(key, label, entry['text'], 'ico-clock', True)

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

    kind = 'folder' if is_dir else 'file'
    title = 'معلومات المجلد' if is_dir else 'معلومات الملف'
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
