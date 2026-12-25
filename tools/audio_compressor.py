"""Batch MP3 Audio Compressor plugin for the sdmp3 Advanced Toolbox.

analyze(root)             pre-flight totals + one sample file specs per folder
run(root, options, prog)  parallel ffmpeg transcode with safe atomic replace
"""

import json
import os
import shutil
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

FFMPEG = 'ffmpeg'
FFPROBE = 'ffprobe'

_SAMPLE_FIELDS = ('duration', 'bitrate', 'sample_rate', 'channels')


def _collect_mp3(root):
    files = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames.sort(key=str.casefold)
        for name in sorted(filenames, key=str.casefold):
            if name.lower().endswith('.mp3'):
                files.append(os.path.join(dirpath, name))
    return files


def _to_float(value):
    try:
        number = float(value)
        return number if number > 0 else 0.0
    except (TypeError, ValueError):
        return 0.0


def _to_int(value):
    try:
        return max(0, int(float(value)))
    except (TypeError, ValueError):
        return 0


def _probe(path, size=0):
    info = {'duration': 0.0, 'bitrate': 0, 'sample_rate': 0, 'channels': 0,
            'error': ''}
    if not shutil.which(FFPROBE):
        info['error'] = 'ffprobe غير متوفر'
        return info
    cmd = [
        FFPROBE, '-v', 'error', '-select_streams', 'a:0',
        '-show_entries',
        'stream=bit_rate,sample_rate,channels,duration:format=bit_rate,duration',
        '-of', 'json', path,
    ]
    try:
        proc = subprocess.run(
            cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True, encoding='utf-8', errors='replace',
            timeout=60,
        )
    except Exception as exc:
        info['error'] = str(exc) or 'ffprobe فشل'
        return info
    if proc.returncode != 0:
        info['error'] = 'ffprobe فشل'
        return info
    try:
        data = json.loads(proc.stdout or '{}')
    except ValueError:
        info['error'] = 'قراءة بيانات الصوت فشلت'
        return info
    streams = data.get('streams') or []
    stream = streams[0] if streams else {}
    fmt = data.get('format') or {}
    duration = _to_float(fmt.get('duration')) or _to_float(stream.get('duration'))
    bitrate = _to_int(stream.get('bit_rate')) or _to_int(fmt.get('bit_rate'))
    if duration <= 0 and bitrate > 0 and size > 0:
        duration = (size * 8.0) / bitrate
    info['duration'] = duration
    info['bitrate'] = bitrate
    info['sample_rate'] = _to_int(stream.get('sample_rate'))
    info['channels'] = _to_int(stream.get('channels'))
    return info


def analyze(root):
    """Return totals and one probe sample per subfolder (plus root)."""
    files = []
    total_size = 0
    for path in _collect_mp3(root):
        try:
            size = os.path.getsize(path)
        except OSError:
            continue
        files.append((path, size))
        total_size += size

    has_ffprobe = bool(shutil.which(FFPROBE))
    probes = {}
    warnings = []
    if files and has_ffprobe:
        workers = max(1, min(8, os.cpu_count() or 1))
        with ThreadPoolExecutor(max_workers=workers,
                                thread_name_prefix='mp3-probe') as pool:
            future_by_path = {
                pool.submit(_probe, path, size): path for path, size in files
            }
            for future in as_completed(future_by_path):
                path = future_by_path[future]
                try:
                    probes[path] = future.result()
                except Exception as exc:
                    probes[path] = {'duration': 0.0, 'bitrate': 0,
                                    'sample_rate': 0, 'channels': 0,
                                    'error': str(exc)}
        for info in probes.values():
            if info.get('error') and len(warnings) < 5:
                warnings.append(info['error'])
    elif files and not has_ffprobe:
        warnings.append('ffprobe غير متوفر — المدة والمواصفات غير متاحة')

    total_duration = sum(info.get('duration', 0.0) for info in probes.values())

    root_abs = os.path.abspath(root)
    first_by_folder = {}
    for path, _size in files:
        first_by_folder.setdefault(os.path.dirname(path), path)

    sample_folders = []
    if files:
        sample_folders.append(root_abs)
    subfolders = [folder for folder in first_by_folder if folder != root_abs]
    subfolders.sort(key=lambda folder: (
        os.path.relpath(folder, root_abs).count(os.sep),
        os.path.relpath(folder, root_abs).casefold(),
    ))
    sample_folders.extend(subfolders)

    samples = []
    for folder in sample_folders:
        sample_path = first_by_folder.get(folder)
        if sample_path is None:
            sample_path = files[0][0]
        info = probes.get(sample_path) or {'bitrate': 0, 'sample_rate': 0,
                                           'channels': 0}
        rel_folder = '' if folder == root_abs else os.path.relpath(folder, root_abs)
        samples.append({
            'folder': rel_folder,
            'file': os.path.basename(sample_path),
            'bitrate': info.get('bitrate', 0),
            'sample_rate': info.get('sample_rate', 0),
            'channels': info.get('channels', 0),
        })

    return {
        'root': root_abs,
        'total_files': len(files),
        'total_size': total_size,
        'total_size_mb': round(total_size / 1048576.0, 2),
        'total_duration': round(total_duration, 2),
        'samples': samples,
        'ffmpeg': bool(shutil.which(FFMPEG)),
        'ffprobe': has_ffprobe,
        'warnings': warnings,
    }


def _build_command(src, tmp_path, settings):
    cmd = [
        FFMPEG, '-hide_banner', '-loglevel', 'error', '-nostdin', '-y',
        '-i', src, '-vn', '-map_metadata', '0',
        '-c:a', 'libmp3lame',
        '-b:a', '{}k'.format(settings['bitrate']),
        '-ar', str(settings['sample_rate']),
        '-ac', str(settings['channels']),
        '-compression_level', str(settings['quality']),
    ]
    if abs(settings['speed'] - 1.0) > 1e-9:
        cmd.extend(['-filter:a', 'atempo={:.4f}'.format(settings['speed'])])
    cmd.extend(['-f', 'mp3', tmp_path])
    return cmd


def _safe_remove(path):
    try:
        os.unlink(path)
    except OSError:
        pass


def _compress_one(src, final, tmp_path, settings, progress):
    if progress.cancelled():
        return {'skipped': True, 'path': src}
    before = 0
    try:
        before = os.path.getsize(src)
        parent = os.path.dirname(final)
        if parent:
            os.makedirs(parent, exist_ok=True)
        cmd = _build_command(src, tmp_path, settings)
        proc = subprocess.Popen(
            cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE, text=True, encoding='utf-8', errors='replace',
        )
        cancelled = False
        while proc.poll() is None:
            if progress.cancelled():
                cancelled = True
                proc.terminate()
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
                break
            time.sleep(0.12)
        stderr = ''
        if proc.stderr is not None:
            try:
                stderr = proc.stderr.read() or ''
            finally:
                proc.stderr.close()
        if cancelled:
            _safe_remove(tmp_path)
            return {'skipped': True, 'path': src}
        if proc.returncode != 0:
            lines = [line.strip() for line in stderr.splitlines() if line.strip()]
            detail = lines[-1] if lines else ''
            raise RuntimeError(
                'ffmpeg فشل (رمز {}){}'.format(
                    proc.returncode, ': ' + detail if detail else ''))
        if not os.path.isfile(tmp_path) or os.path.getsize(tmp_path) <= 0:
            raise RuntimeError('الناتج فارغ أو غير موجود')
        os.replace(tmp_path, final)
        after = os.path.getsize(final)
        progress.increment(1, current=os.path.basename(src))
        return {'ok': True, 'path': src, 'before': before, 'after': after}
    except Exception as exc:
        _safe_remove(tmp_path)
        progress.increment(1, current=os.path.basename(src))
        return {'ok': False, 'path': src, 'error': str(exc), 'before': before}


def run(root, options, progress):
    """Compress every MP3 under root; atomically replace or mirror into _comp."""
    options = options if isinstance(options, dict) else {}
    bitrate = int(options.get('bitrate', 64))
    sample_rate = int(options.get('sample_rate', 44100))
    channels = int(options.get('channels', 2))
    quality = int(options.get('quality', 4))
    speed = float(options.get('speed', 1.0))
    mode = str(options.get('output_mode', 'overwrite'))

    if mode not in ('overwrite', 'comp'):
        raise ValueError('وضع الإخراج غير صالح')
    if channels not in (1, 2):
        raise ValueError('عدد القنوات يجب أن يكون 1 أو 2')
    if not (16 <= bitrate <= 128):
        raise ValueError('معدل البت يجب أن يكون بين 16 و 128 kbps')
    if sample_rate not in (8000, 16000, 22050, 44100):
        raise ValueError('تردد العينات غير مدعوم')
    if not (0 <= quality <= 9):
        raise ValueError('جودة الضغط يجب أن تكون بين 0 و 9')
    if not (1.0 <= speed <= 2.0):
        raise ValueError('السرعة يجب أن تكون بين 1.0 و 2.0')
    if not shutil.which(FFMPEG):
        raise RuntimeError('ffmpeg غير مثبت — لا يمكن ضغط الصوت')

    root_abs = os.path.abspath(root)
    files = _collect_mp3(root_abs)
    total = len(files)
    progress.set_total(total)
    if total == 0:
        raise RuntimeError('لا توجد ملفات MP3 داخل المجلد المحدد')

    output_root = ''
    if mode == 'comp':
        cleaned = root_abs.rstrip(os.sep) or os.sep
        base = os.path.basename(cleaned)
        if not base:
            raise ValueError('اسم المجلد غير صالح')
        parent = os.path.dirname(cleaned) or os.sep
        output_root = os.path.join(parent, base + '_comp')
        os.makedirs(output_root, exist_ok=True)

    settings = {
        'bitrate': bitrate,
        'sample_rate': sample_rate,
        'channels': channels,
        'quality': quality,
        'speed': speed,
    }

    processed = 0
    succeeded = 0
    failures = []
    bytes_before = 0
    bytes_after = 0

    workers = max(1, os.cpu_count() or 1)
    with ThreadPoolExecutor(max_workers=workers,
                            thread_name_prefix='mp3-compress') as pool:
        futures = {}
        for src in files:
            if progress.cancelled():
                break
            rel = os.path.relpath(src, root_abs)
            final = os.path.join(output_root, rel) if mode == 'comp' else src
            tmp_path = final + '.tmp.mp3'
            futures[pool.submit(_compress_one, src, final, tmp_path,
                                settings, progress)] = src
        for future in as_completed(futures):
            if future.cancelled():
                continue
            try:
                result = future.result()
            except Exception as exc:
                result = {'ok': False, 'path': futures[future],
                          'error': str(exc), 'before': 0}
            if result.get('skipped'):
                continue
            processed += 1
            before = int(result.get('before') or 0)
            bytes_before += before
            if result.get('ok'):
                succeeded += 1
                bytes_after += int(result.get('after') or 0)
            else:
                bytes_after += before
                failures.append({
                    'path': result.get('path') or '',
                    'error': result.get('error') or 'خطأ غير معروف',
                })
            if progress.cancelled():
                for pending in futures:
                    pending.cancel()

    saved_bytes = bytes_before - bytes_after
    saved_percent = round((saved_bytes * 100.0) / bytes_before, 2) if bytes_before else 0.0
    return {
        'root': root_abs,
        'mode': mode,
        'output_dir': output_root,
        'total': total,
        'processed': processed,
        'succeeded': succeeded,
        'failed': len(failures),
        'cancelled': progress.cancelled(),
        'bytes_before': bytes_before,
        'bytes_after': bytes_after,
        'saved_bytes': saved_bytes,
        'saved_percent': saved_percent,
        'failed_details': failures[:100],
    }
