"""Reorder files and folders physically (natural ascending) for FAT playback.

The folder tree is processed bottom-up. A folder whose directory entries are
already in natural order is skipped without copying. An unsorted folder copies
only its direct files into a hidden sibling staging folder, verifies them,
then swaps the folder with a new one whose entries are renamed into place in
natural order. Subfolders are moved by rename, never rewritten.
"""

import os
import shutil
import stat as stat_module
import time
import uuid

from sdmp3_tools import ToolError

TMP_PREFIX = '.sdmp3_order_'


def _fmt_bytes(value):
    value = max(0, int(value or 0))
    if value < 1024:
        return '{} بايت'.format(value)
    if value < 1024 * 1024:
        return '{:.1f} ك.ب'.format(value / 1024.0)
    if value < 1024 * 1024 * 1024:
        return '{:.1f} م.ب'.format(value / 1024.0 / 1024.0)
    return '{:.2f} ج.ب'.format(value / 1024.0 / 1024.0 / 1024.0)


def _validate_directory(root):
    if not isinstance(root, str) or not root.strip():
        raise ToolError('لم يتم تحديد مجلد')
    path = os.path.abspath(root.strip())
    if not os.path.isdir(path):
        raise ToolError('هذه الأداة تعمل على المجلدات فقط')
    if os.path.islink(path):
        raise ToolError('لا يمكن ترتيب مجلد اختصار (رابط رمزي)')
    return path


def _protect_root(path):
    """Refuse system/app paths; allow a volume root to sort its children only."""
    try:
        import project as app
    except Exception:
        return path, True
    volume_root = False
    try:
        volume_root = bool(app._is_storage_root(path))
    except Exception:
        volume_root = False
    if volume_root:
        return path, False
    try:
        reason = app.protected_target_reason(path)
    except Exception:
        reason = None
    if reason:
        raise ToolError(reason)
    try:
        reason = app.android_private_reason(path)
    except Exception:
        reason = None
    if reason:
        raise ToolError(reason)
    return path, True


def _protected_dir_reason(path):
    """Protected Android volumes/folders that must never be reordered."""
    try:
        real = os.path.realpath(path)
    except Exception:
        real = str(path)
    parts = [part for part in real.replace('\\', '/').split('/') if part]
    for index in range(len(parts) - 1):
        if (parts[index].lower() == 'android'
                and parts[index + 1].lower() in ('data', 'obb')):
            return 'مجلد خاص بتطبيقات أندرويد (Android/{})'.format(
                parts[index + 1])
    try:
        import project as app
    except Exception:
        return ''
    try:
        reason = app.android_private_reason(path)
        if reason:
            return reason
    except Exception:
        pass
    try:
        reason = app.protected_target_reason(path)
        if reason:
            return reason
    except Exception:
        pass
    return ''


def _scan(root, root_can_replace=True):
    """Collect folders bottom-up with their original metadata and order."""
    import project as app
    folders = []
    warnings = []

    def natural(name):
        return app.natural_sort_key(name)

    def walk(path, can_replace, is_root=False):
        try:
            entries = list(os.scandir(path))
        except OSError as exc:
            if is_root:
                raise ToolError('تعذر قراءة المجلد: {} ({})'.format(path, exc))
            warnings.append('تم تخطي مجلد غير مقروء: {}'.format(path))
            return False
        try:
            dir_stat = os.stat(path, follow_symlinks=False)
        except OSError as exc:
            if is_root:
                raise ToolError('تعذر قراءة بيانات المجلد: {} ({})'.format(path, exc))
            warnings.append('تم تخطي مجلد غير مقروء: {}'.format(path))
            return False
        original = []
        direct_files = []
        child_dirs = []
        special = []
        for entry in entries:
            name = entry.name
            full = os.path.join(path, name)
            try:
                if entry.is_symlink():
                    special.append(name)
                    continue
                st = entry.stat(follow_symlinks=False)
            except OSError:
                special.append(name)
                warnings.append('تم تخطي عنصر غير مقروء: {}'.format(full))
                continue
            mode = st.st_mode
            if stat_module.S_ISDIR(mode):
                protected = _protected_dir_reason(full)
                if protected:
                    special.append(name)
                    warnings.append('تم تخطي مجلد محمي: {} ({})'.format(
                        full, protected))
                    continue
                original.append(name)
                child_dirs.append(name)
            elif stat_module.S_ISREG(mode):
                original.append(name)
                direct_files.append((name, st.st_size, st.st_atime_ns, st.st_mtime_ns,
                                     stat_module.S_IMODE(mode)))
            else:
                special.append(name)
        kept_dirs = []
        for name in child_dirs:
            if walk(os.path.join(path, name), True):
                kept_dirs.append(name)
            else:
                special.append(name)
                if name in original:
                    original.remove(name)
        child_dirs = kept_dirs
        sorted_names = sorted(original, key=natural)
        needs = not special and original != sorted_names
        if special:
            warnings.append('تم تخطي مجلد يحتوي عناصر خاصة أو محمية: {}'.format(path))
        folders.append({
            'path': path,
            'can_replace': bool(can_replace),
            'original': original,
            'sorted': sorted_names,
            'names': set(original),
            'dirs': set(child_dirs),
            'files': {item[0]: item for item in direct_files},
            'special': special,
            'needs_sort': needs,
            'direct_bytes': sum(item[1] for item in direct_files),
            'dir_atime_ns': dir_stat.st_atime_ns,
            'dir_mtime_ns': dir_stat.st_mtime_ns,
            'dir_mode': stat_module.S_IMODE(dir_stat.st_mode),
        })
        return True

    walk(root, root_can_replace, is_root=True)
    return folders, warnings


def _summary_stats(folders):
    total = len(folders)
    unsorted = sum(1 for f in folders
                   if f['needs_sort'] and f['can_replace'])
    skipped = sum(1 for f in folders
                  if not f['needs_sort'] and not f['special'])
    special = sum(1 for f in folders if f['special'])
    files = sum(len(f['files']) for f in folders
                if f['needs_sort'] and f['can_replace'])
    size = sum(f['direct_bytes'] for f in folders
               if f['needs_sort'] and f['can_replace'])
    return total, unsorted, skipped, special, files, size


def analyze(root):
    path = _validate_directory(root)
    path, can_replace = _protect_root(path)
    folders, warnings = _scan(path, can_replace)
    if not can_replace:
        warnings.append('جذر التخزين نفسه لا يُستبدل؛ ستُرتّب المجلدات الداخلية فقط: {}'.format(path))
    total, unsorted, skipped, special, files, size = _summary_stats(folders)
    rows = [
        {'label': 'المجلد', 'value': path, 'icon': 'ico-folder', 'ltr': False},
        {'label': 'إجمالي المجلدات', 'value': str(total), 'icon': 'ico-folder', 'tone': ''},
        {'label': 'تحتاج ترتيب', 'value': str(unsorted), 'icon': 'ico-arrow-down',
         'tone': 'ok' if unsorted == 0 else ''},
        {'label': 'مرتبة مسبقاً', 'value': str(skipped), 'icon': 'ico-check'},
        {'label': 'ملفات مباشرة في المجلدات غير المرتبة', 'value': str(files),
         'icon': 'ico-file'},
        {'label': 'حجم النسخ المطلوب (مؤقت)', 'value': _fmt_bytes(size),
         'icon': 'ico-sd'},
    ]
    if special:
        rows.append({'label': 'مجلدات متخطاة (روابط/عناصر خاصة)',
                     'value': str(special), 'icon': 'ico-alert', 'tone': 'warn'})
    return {
        'kind': 'folder',
        'folder_count': total,
        'unsorted_folders': unsorted,
        'sorted_folders': skipped,
        'files_to_copy': files,
        'bytes_to_copy': size,
        'warnings': warnings,
        'rows': rows,
    }


def _unique_name(parent, tag):
    for _ in range(20):
        name = '{}{}_{}'.format(TMP_PREFIX, tag, uuid.uuid4().hex[:8])
        path = os.path.join(parent, name)
        if not os.path.exists(path):
            return path
    raise ToolError('تعذر إنشاء اسم مؤقت فريد في المجلد')


def _rollback(path, backup, moved_dirs, plan):
    """Best-effort restore of the original folder after a failed commit."""
    if not os.path.isdir(backup):
        return backup
    if os.path.isdir(path):
        for name in list(moved_dirs):
            src = os.path.join(path, name)
            dst = os.path.join(backup, name)
            if os.path.isdir(src) and not os.path.exists(dst):
                try:
                    os.rename(src, dst)
                except OSError:
                    pass
        for name in plan['files']:
            fpath = os.path.join(path, name)
            if os.path.isfile(fpath) or os.path.islink(fpath):
                try:
                    os.unlink(fpath)
                except OSError:
                    pass
        try:
            os.rmdir(path)
        except OSError:
            pass
    if not os.path.exists(path):
        try:
            os.rename(backup, path)
            return ''
        except OSError:
            pass
    return backup


def _reorder_folder(plan, progress, cancel_check, stats, warnings):
    import project as app
    path = plan['path']
    parent = os.path.dirname(path.rstrip('/')) or '/'
    original_names = plan['original']
    sorted_names = plan['sorted']
    entry_map = {}
    for name in original_names:
        if name in plan['files']:
            entry_map[name] = ('file', plan['files'][name])
        else:
            entry_map[name] = ('dir', None)
    total_bytes = int(plan['direct_bytes'] or 0)
    try:
        free = shutil.disk_usage(parent).free
    except OSError:
        free = None
    if total_bytes and free is not None and free < total_bytes + 65536:
        raise ToolError('مساحة غير كافية في الوجهة: يلزم {} مؤقتاً لتثبيت ترتيب {}'
                        .format(_fmt_bytes(total_bytes), path))
    staging = _unique_name(parent, 'tmp')
    backup = _unique_name(parent, 'bak')
    new_created = False
    backup_created = False
    moved_dirs = set()
    copied = 0
    copied_bytes = 0
    done = False
    try:
        os.mkdir(staging)
        # Copy only the direct files, in natural order, into sibling staging.
        cumulative = 0
        for name in sorted_names:
            kind, meta = entry_map[name]
            if kind != 'file':
                continue
            if cancel_check():
                raise app.TransferCancelled()
            fname, size, atime_ns, mtime_ns, mode = meta
            src = os.path.join(path, fname)
            dst = os.path.join(staging, fname)
            base_bytes = cumulative

            def on_bytes(chunk, _base=base_bytes, _size=total_bytes, _name=fname):
                nonlocal cum
                cum = _base + int(chunk or 0)
                if _size > 0:
                    progress.item_progress('file', min(cum / float(_size), 1.0),
                                           current=_name,
                                           message='نسخ {}'.format(_name))

            def cancel():
                return bool(cancel_check())

            cum = base_bytes
            project = app
            project.run_with_retries(
                project.copy_file_sequential, src, dst,
                _cancel_check=cancel, cancel_check=cancel, on_bytes=on_bytes)
            try:
                if os.path.getsize(dst) != size:
                    raise ToolError('حجم الملف بعد النسخ لا يطابق الأصل: {}'.format(fname))
            except OSError as exc:
                raise ToolError('تعذر التحقق من الملف: {} ({})'.format(fname, exc))
            try:
                os.utime(dst, ns=(atime_ns, mtime_ns))
            except OSError:
                warnings.append('تعذر الحفاظ على وقت الملف: {}'.format(fname))
            cumulative = base_bytes + int(size or 0)
            if total_bytes > 0:
                progress.item_progress('file', min(cumulative / float(total_bytes), 0.999),
                                       current=fname, message='نسخ {}'.format(fname))
            copied += 1
            copied_bytes += int(size or 0)
        if cancel_check():
            raise app.TransferCancelled()
        # Commit: metadata-only swap of directory entries.
        os.rename(path, backup)
        backup_created = True
        try:
            os.mkdir(path)
            new_created = True
            try:
                os.chmod(path, plan['dir_mode'])
            except OSError:
                pass
        except Exception:
            if new_created:
                pass
            if os.path.isdir(backup) and not os.path.exists(path):
                try:
                    os.rename(backup, path)
                    backup_created = False
                except OSError:
                    pass
            raise
        for name in sorted_names:
            kind, _meta = entry_map[name]
            if kind == 'dir':
                src = os.path.join(backup, name)
                dst = os.path.join(path, name)
                os.rename(src, dst)
                moved_dirs.add(name)
            else:
                src = os.path.join(staging, name)
                dst = os.path.join(path, name)
                os.rename(src, dst)
        # All entries are in the new folder; restore folder timestamps.
        try:
            os.utime(path, ns=(plan['dir_atime_ns'], plan['dir_mtime_ns']))
        except OSError:
            warnings.append('تعذر الحفاظ على وقت المجلد: {}'.format(path))
        done = True
        # Cleanup of the now-empty staging is safe after commit.
        try:
            os.rmdir(staging)
            staging = ''
        except OSError:
            warnings.append('تعذر حذف مجلد العمل المؤقت: {}'.format(staging))
        # Remove original direct files and the old (now directory-only) backup.
        try:
            for name in original_names:
                if name in plan['files']:
                    fpath = os.path.join(backup, name)
                    if os.path.lexists(fpath):
                        os.unlink(fpath)
            os.rmdir(backup)
            backup = ''
        except OSError:
            warnings.append('تعذر تنظيف المجلد المؤقت القديم: {}'.format(backup))
            backup = ''
    except app.TransferCancelled:
        if backup_created and not done:
            backup = _rollback(path, backup, moved_dirs, plan)
        raise
    except Exception:
        if backup_created and not done:
            backup = _rollback(path, backup, moved_dirs, plan)
            if backup:
                warnings.append('تعذر استرجاع المجلد كاملاً؛ النسخة الأصلية في: {}'.format(backup))
        raise
    finally:
        if staging and os.path.isdir(staging):
            shutil.rmtree(staging, ignore_errors=True)
        # Never delete backup if rollback could not restore it: it holds data.
    stats['folders'] += 1
    stats['files'] += copied
    stats['bytes'] += copied_bytes
    progress.clear_item('file')


def run(root, options, progress):
    path = _validate_directory(root)
    path, can_replace = _protect_root(path)
    try:
        import project as app
    except Exception:
        app = None
    if app is not None:
        busy = app.busy_worker_reason('هناك عملية نسخ أو حذف قيد التشغيل — انتظر انتهاءها ثم أعد المحاولة')
        if busy:
            raise ToolError(busy)
    folders, warnings = _scan(path, can_replace)
    if not can_replace:
        warnings.append('جذر التخزين نفسه لا يُستبدل؛ ستُرتّب المجلدات الداخلية فقط: {}'.format(path))
    total, _unsorted, _skipped, _special, _files, _size = _summary_stats(folders)
    progress.set_total(total)
    stats = {'folders': 0, 'files': 0, 'bytes': 0}
    natural = app.natural_sort_key if app is not None else None
    for plan in folders:
        if progress.cancelled():
            if app is not None:
                raise app.TransferCancelled()
            raise ToolError('تم إلغاء الترتيب')
        current = plan['path']
        can_replace = plan['can_replace'] if current == path else True
        if not can_replace:
            progress.complete_item('folder', current=os.path.basename(current),
                                   message='مرتب مسبقاً')
            continue
        if plan['special']:
            progress.complete_item('folder', current=os.path.basename(current),
                                   message='تم التخطي')
            continue
        # Children were replaced first; a replacement moves that child's entry
        # in its parent, so check the parent's current order right now instead
        # of trusting the pre-scan order.
        try:
            live = [entry.name for entry in os.scandir(current)
                    if entry.name in plan['names']]
        except OSError:
            warnings.append('تم تخطي مجلد اختفى أو تعذرت قراءته أثناء الترتيب: {}'.format(current))
            progress.complete_item('folder', current=os.path.basename(current),
                                   message='تم التخطي')
            continue
        sorted_live = sorted(live, key=natural)
        needs = live != sorted_live
        if needs:
            plan['original'] = live
            plan['sorted'] = sorted_live
            _reorder_folder(plan, progress, progress.cancelled, stats, warnings)
            progress.complete_item('folder', current=os.path.basename(current),
                                   message='أُعيد ترتيب {}'.format(os.path.basename(current)))
        else:
            progress.complete_item('folder', current=os.path.basename(current),
                                   message='مرتب مسبقاً')
    # Child replacements change a parent's mtime. Put every scanned folder's
    # original timestamps back (bottom-up), including folders skipped as sorted.
    for plan in folders:
        if plan['path'] == path and not can_replace:
            continue
        try:
            os.utime(plan['path'], ns=(plan['dir_atime_ns'], plan['dir_mtime_ns']))
        except OSError:
            pass
    if app is not None and stats['folders']:
        progress.update(completed=progress.completed, total=total,
                        current='', message='تثبيت البيانات على الكارت…')
        try:
            app.flush_destination(path)
        except Exception:
            warnings.append('تعذر تثبيت البيانات على الكارت بالكامل')
    rows = [
        {'label': 'المجلد', 'value': path, 'icon': 'ico-folder', 'ltr': False},
        {'label': 'المجلدات المفحوصة', 'value': str(total), 'icon': 'ico-folder'},
        {'label': 'أُعيد ترتيبها', 'value': str(stats['folders']), 'icon': 'ico-arrow-down',
         'tone': 'ok' if stats['folders'] else ''},
        {'label': 'مرتبة مسبقاً', 'value': str(total - stats['folders']), 'icon': 'ico-check'},
        {'label': 'ملفات أُعيد كتابتها مؤقتاً', 'value': str(stats['files']), 'icon': 'ico-file'},
        {'label': 'حجم الكتابة المؤقتة', 'value': _fmt_bytes(stats['bytes']), 'icon': 'ico-sd'},
    ]
    if warnings:
        for row_text in warnings[:4]:
            rows.append({'label': 'ملاحظة', 'value': row_text,
                         'icon': 'ico-alert', 'tone': 'warn', 'ltr': False})
        if len(warnings) > 4:
            rows.append({'label': 'ملاحظات أخرى', 'value': str(len(warnings) - 4),
                         'icon': 'ico-alert', 'tone': 'warn'})
    result = {
        'root': path,
        'folders_scanned': total,
        'folders_reordered': stats['folders'],
        'files_copied': stats['files'],
        'bytes_copied': stats['bytes'],
        'failed': len(warnings),
        'warnings': warnings,
        'summary': {
            'title': 'تم ترتيب الملفات' if not warnings else 'اكتمل الترتيب مع ملاحظات',
            'rows': rows,
            'note': 'كل المجلدات كانت مرتبة مسبقاً — لم يُنسخ أي ملف.' if not stats['folders'] and not warnings else '',
        },
    }
    return result
