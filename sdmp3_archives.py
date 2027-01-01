"""Bounded, cancellable ZIP-in-ZIP traversal; no destination writes.

Only nested archive containers need seekable temporary storage. Final files
remain streams from their archive, so they are written to the card just once.
"""
import shutil
import tempfile
import zipfile
import zlib
from contextlib import contextmanager

NESTED_ZIP_MAX_DEPTH = 12
ZIP_MAX_MEMBERS = 200000
ZIP_SPOOL_MEMORY = 4 * 1024 * 1024
ZIP_TEMP_RESERVE = 32 * 1024 * 1024
ZIP_READ_BLOCK = 1024 * 1024


class ZipArchiveError(RuntimeError):
    """An archive that cannot be expanded safely (user-facing message)."""


_FAT_FORBIDDEN = frozenset('<>:"/\\|?*')


def destination_component(name):
    """Return a FAT32/exFAT-safe path component without touching the source.

    Android's internal storage accepts names ending in a dot or a space, but a
    real card (or a Windows reader) rejects them with EINVAL. Strip the trailing
    dots/spaces FAT silently eats and replace characters FAT refuses. Never
    return an empty name, because an empty segment would collapse the path.
    """
    text = ''.join('_' if ch in _FAT_FORBIDDEN or ord(ch) < 32 else ch
                   for ch in str(name))
    text = text.rstrip(' .')
    if not text or text in ('.', '..'):
        text = '_'
    return text


def _canonical_name(name):
    parts = [part for part in name.replace('\\', '/').split('/') if part not in ('', '.')]
    if not parts or any(part == '..' or ':' in part or '\x00' in part for part in parts):
        raise ZipArchiveError('مسار غير آمن داخل الأرشيف: ' + name)
    parts = [destination_component(part) for part in parts]
    return '/'.join(parts)


def _members(zf, member_infos):
    """Validate transformed names before any part of this archive is written."""
    members = []
    claims = {}
    for name, info in member_infos(zf):
        name = _canonical_name(name)
        nested = name.lower().endswith('.zip')
        target = name[:-4] if nested and name[:-4].split('/')[-1] else name
        parts = target.split('/')
        for index in range(1, len(parts)):
            parent = '/'.join(parts[:index]).casefold()
            if claims.get(parent) in ('file', 'archive'):
                raise ZipArchiveError('تعارض أسماء داخل الأرشيف: ' + target)
            claims[parent] = 'directory'
        key = target.casefold()
        if key in claims:
            raise ZipArchiveError('تعارض أسماء داخل الأرشيف: ' + target)
        claims[key] = 'archive' if nested else 'file'
        members.append((name, target, info, nested))
    return members


@contextmanager
def _nested_archive(parent, info, check_cancel, on_progress):
    # A nested ZIP must be seekable. Reading ZipExtFile backwards repeatedly
    # decompresses it again; spooling avoids that quadratic cost on Android.
    with tempfile.SpooledTemporaryFile(max_size=ZIP_SPOOL_MEMORY, mode='w+b') as spool:
        written = 0
        with parent.open(info, 'r') as reader:
            while True:
                check_cancel()
                block = reader.read(ZIP_READ_BLOCK)
                if not block:
                    break
                try:
                    if written + len(block) > ZIP_SPOOL_MEMORY:
                        free = shutil.disk_usage(tempfile.gettempdir()).free
                        # Rollover also writes the bytes already held in RAM.
                        required = len(block) + (written if written <= ZIP_SPOOL_MEMORY else 0)
                        if free < required + ZIP_TEMP_RESERVE:
                            raise ZipArchiveError(
                                'المساحة المؤقتة في الهاتف غير كافية لفتح الأرشيف الداخلي «{}»'
                                .format(info.filename))
                    spool.write(block)
                except OSError as exc:
                    raise ZipArchiveError(
                        'تعذر تجهيز الأرشيف الداخلي في مساحة الهاتف المؤقتة «{}»: {}'
                        .format(info.filename, exc)) from exc
                written += len(block)
                if on_progress:
                    on_progress()
        spool.seek(0)
        with zipfile.ZipFile(spool, 'r') as nested:
            yield nested


def iter_zip_files(zf, member_infos, check_cancel=lambda: None,
                   on_progress=None, on_directory=None, _depth=0,
                   _prefix='', _budget=None):
    """Yield (relative final filename, owning open ZipFile, ZipInfo).

    Close the generator on early exit (contextlib.closing) to release temporary
    files immediately. Callback exceptions, including cancellation, propagate.
    """
    budget = _budget if _budget is not None else [0]
    members = _members(zf, member_infos)
    budget[0] += len(members)
    if budget[0] > ZIP_MAX_MEMBERS:
        raise ZipArchiveError('عدد عناصر الأرشيفات المتداخلة أكبر من الحد الآمن')
    for name, target, info, nested in members:
        check_cancel()
        if on_progress:
            on_progress()
        relative = _prefix + target
        if not nested:
            yield relative, zf, info
            continue
        if _depth >= NESTED_ZIP_MAX_DEPTH:
            raise ZipArchiveError(
                'تجاوز الأرشيف حد التداخل الآمن ({} مستوى): {}'
                .format(NESTED_ZIP_MAX_DEPTH, relative))
        try:
            with _nested_archive(zf, info, check_cancel, on_progress) as inner:
                if on_directory:
                    on_directory(relative)
                yield from iter_zip_files(
                    inner, member_infos, check_cancel, on_progress, on_directory,
                    _depth + 1, relative + '/', budget)
        except (zipfile.BadZipFile, NotImplementedError, RuntimeError,
                EOFError, zlib.error) as exc:
            if isinstance(exc, ZipArchiveError):
                raise
            raise ZipArchiveError(
                'تعذر فك الأرشيف الداخلي «{}»: {}'.format(
                    _prefix + name, exc)) from exc
