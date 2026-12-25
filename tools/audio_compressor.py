"""Batch Audio -> MP3 Compressor plugin for the sdmp3 Advanced Toolbox.

analyze(root)             pre-flight totals + one sample file specs per folder
run(root, options, prog)  parallel ffmpeg transcode with safe atomic replace

MP3 inputs can be safely overwritten in place. Other ffmpeg-decodable audio
formats are converted to MP3 siblings, never overwritten with MP3 bytes.
"""

import json
import os
import shutil
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

FFMPEG = 'ffmpeg'
FFPROBE = 'ffprobe'

_SAMPLE_FIELDS = ('duration', 'bitrate', 'sample_rate', 'channels')

# Common ffmpeg-decodable audio containers. ZIP archives are handled one level
# up by sdmp3_tools before the plugin sees an extracted folder.
AUDIO_EXTENSIONS = frozenset({
    '.mp3', '.mp2', '.mpga', '.wav', '.wave', '.m4a', '.m4b', '.aac',
    '.flac', '.ogg', '.oga', '.opus', '.wma', '.aif', '.aiff', '.aifc',
    '.amr', '.ac3', '.mka', '.ape', '.wv', '.caf', '.au', '.snd', '.dts',
    '.3gp', '.3g2',
})


def _is_audio_file(path):
    return os.path.splitext(str(path))[1].lower() in AUDIO_EXTENSIONS


def _is_mp3_file(path):
    return str(path).lower().endswith('.mp3')


def _collect_audio(root):
    if os.path.isfile(root):
        return [root] if _is_audio_file(root) else []
    files = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames.sort(key=str.casefold)
        for name in sorted(filenames, key=str.casefold):
            if _is_audio_file(name):
                files.append(os.path.join(dirpath, name))
    return files


def _unique_output_path(candidate, claimed, avoid_existing=False):
    base, ext = os.path.splitext(candidate)
    attempt = candidate
    index = 1
    while attempt in claimed or (avoid_existing and os.path.exists(attempt)):
        attempt = '{}_{}{}'.format(base, index, ext)
        index += 1
    return attempt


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


def _probe_duration(path):
    """Fast duration lookup so ffmpeg progress can be expressed as a fraction."""
    if not shutil.which(FFPROBE):
        return 0.0
    cmd = [
        FFPROBE, '-v', 'error', '-show_entries', 'format=duration',
        '-of', 'default=noprint_wrappers=1:nokey=1', path,
    ]
    try:
        proc = subprocess.run(
            cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, text=True, encoding='utf-8',
            errors='replace', timeout=30,
        )
        return _to_float((proc.stdout or '').strip())
    except Exception:
        return 0.0


def _format_size(num):
    value = max(0.0, float(num or 0))
    if value < 1024:
        return '{} بايت'.format(int(round(value)))
    if value < 1048576:
        return '{:.0f} ك.ب'.format(value / 1024.0)
    if value < 1073741824:
        return '{:.1f} م.ب'.format(value / 1048576.0)
    return '{:.2f} ج.ب'.format(value / 1073741824.0)


def analyze(root):
    """Return totals and one probe sample per subfolder (plus root)."""
    files = []
    total_size = 0
    mp3_files = 0
    for path in _collect_audio(root):
        try:
            size = os.path.getsize(path)
        except OSError:
            continue
        files.append((path, size))
        total_size += size
        if _is_mp3_file(path):
            mp3_files += 1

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
    base_dir = root_abs if os.path.isdir(root_abs) else (os.path.dirname(root_abs) or os.sep)
    first_by_folder = {}
    for path, _size in files:
        first_by_folder.setdefault(os.path.dirname(path), path)

    sample_folders = []
    if files:
        sample_folders.append(base_dir)
    subfolders = [folder for folder in first_by_folder if folder != base_dir]
    subfolders.sort(key=lambda folder: (
        os.path.relpath(folder, base_dir).count(os.sep),
        os.path.relpath(folder, base_dir).casefold(),
    ))
    sample_folders.extend(subfolders)

    samples = []
    for folder in sample_folders:
        sample_path = first_by_folder.get(folder)
        if sample_path is None:
            sample_path = files[0][0]
        info = probes.get(sample_path) or {'bitrate': 0, 'sample_rate': 0,
                                           'channels': 0}
        rel_folder = '' if folder == base_dir else os.path.relpath(folder, base_dir)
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
        'mp3_files': mp3_files,
        'non_mp3_files': len(files) - mp3_files,
        'total_size': total_size,
        'total_size_mb': round(total_size / 1048576.0, 2),
        'total_duration': round(total_duration, 2),
        'samples': samples,
        'ffmpeg': bool(shutil.which(FFMPEG)),
        'ffprobe': has_ffprobe,
        'warnings': warnings,
    }


def _nearest_mp3_bitrate(bitrate, sample_rate):
    """LAME only accepts standard CBR steps; VBR/odd source averages round to one."""
    if sample_rate and sample_rate < 16000:
        valid = (8, 16, 24, 32, 40, 48, 56, 64)
    elif sample_rate and sample_rate < 32000:
        valid = (8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160)
    else:
        valid = (32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320)
    target = int(bitrate)
    if target <= 0:
        return 0
    return min(valid, key=lambda value: (abs(value - target), value))


def _resolve_settings(settings, probe):
    """Resolve 'original' (0 / -1) choices from the probed source file."""
    bitrate = int(settings.get('bitrate') or 0)
    sample_rate = int(settings.get('sample_rate') or 0)
    channels = int(settings.get('channels') or 0)
    quality = int(settings.get('quality', 4))
    if quality < 0:
        quality = 4
    if sample_rate <= 0:
        sample_rate = int(probe.get('sample_rate') or 0)
    if bitrate <= 0:
        original = int(round((probe.get('bitrate') or 0) / 1000.0))
        bitrate = original if original > 0 else 0
    if bitrate > 0:
        bitrate = _nearest_mp3_bitrate(bitrate, sample_rate)
    if channels <= 0:
        channels = int(probe.get('channels') or 0)
    return {
        'bitrate': bitrate,
        'sample_rate': sample_rate,
        'channels': channels,
        'quality': quality,
        'speed': float(settings.get('speed', 1.0) or 1.0),
    }


def _build_command(src, tmp_path, settings):
    cmd = [
        FFMPEG, '-hide_banner', '-loglevel', 'error', '-nostdin', '-y',
        '-progress', 'pipe:1', '-nostats',
        '-i', src, '-vn', '-map_metadata', '0',
        '-c:a', 'libmp3lame',
    ]
    if int(settings.get('bitrate') or 0) > 0:
        cmd.extend(['-b:a', '{}k'.format(int(settings['bitrate']))])
    if int(settings.get('sample_rate') or 0) > 0:
        cmd.extend(['-ar', str(int(settings['sample_rate']))])
    if int(settings.get('channels') or 0) > 0:
        cmd.extend(['-ac', str(int(settings['channels']))])
    cmd.extend(['-compression_level', str(int(settings.get('quality', 4)))])
    if abs(float(settings.get('speed', 1.0)) - 1.0) > 1e-9:
        cmd.extend(['-filter:a', 'atempo={:.4f}'.format(float(settings['speed']))])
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
    key = src
    progress.item_progress(key, 0.0)
    try:
        before = os.path.getsize(src)
        parent = os.path.dirname(final)
        if parent:
            os.makedirs(parent, exist_ok=True)
        probe = _probe(src, before)
        source_duration = probe.get('duration', 0.0)
        file_settings = _resolve_settings(settings, probe)
        output_duration = source_duration / file_settings['speed'] if source_duration > 0 else 0.0
        cmd = _build_command(src, tmp_path, file_settings)
        proc = subprocess.Popen(
            cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True, encoding='utf-8', errors='replace',
        )
        latest = {'out_time': 0.0}

        def read_progress():
            try:
                for raw_line in proc.stdout:
                    line = raw_line.strip()
                    if line.startswith('out_time_us=') or line.startswith('out_time_ms='):
                        try:
                            seconds = float(line.split('=', 1)[1]) / 1000000.0
                        except ValueError:
                            continue
                        if seconds > latest['out_time']:
                            latest['out_time'] = seconds
            except Exception:
                pass
            finally:
                try:
                    proc.stdout.close()
                except Exception:
                    pass

        reader = threading.Thread(target=read_progress, daemon=True)
        reader.start()
        cancelled = False
        last_fraction = -1.0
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
            if output_duration > 0:
                fraction = min(0.995, max(0.0, latest['out_time'] / output_duration))
                if fraction - last_fraction >= 0.015 or (fraction >= 0.995 and last_fraction < 0.995):
                    last_fraction = fraction
                    progress.item_progress(key, fraction)
            time.sleep(0.12)
        reader.join(timeout=1.0)
        stderr = ''
        if proc.stderr is not None:
            try:
                stderr = proc.stderr.read() or ''
            finally:
                proc.stderr.close()
        if cancelled:
            _safe_remove(tmp_path)
            progress.clear_item(key)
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
        progress.complete_item(key)
        return {'ok': True, 'path': src, 'before': before, 'after': after}
    except Exception as exc:
        _safe_remove(tmp_path)
        progress.complete_item(key)
        return {'ok': False, 'path': src, 'error': str(exc), 'before': before}


def run(root, options, progress):
    """Compress every supported audio file under root into MP3."""
    options = options if isinstance(options, dict) else {}
    bitrate = int(options.get('bitrate') or 0)
    sample_rate = int(options.get('sample_rate') or 0)
    channels = int(options.get('channels') or 0)
    quality = int(options.get('quality') if options.get('quality') is not None else -1)
    speed = float(options.get('speed', 1.0))
    mode = str(options.get('output_mode', 'overwrite'))

    if mode not in ('overwrite', 'comp'):
        raise ValueError('وضع الإخراج غير صالح')
    if channels not in (0, 1, 2):
        raise ValueError('عدد القنوات يجب أن يكون كما الأصل أو 1 أو 2')
    if bitrate != 0 and not (16 <= bitrate <= 320):
        raise ValueError('معدل البت يجب أن يكون كما الأصل أو بين 16 و 320 kbps')
    if sample_rate not in (0, 8000, 16000, 22050, 44100):
        raise ValueError('تردد العينات غير مدعوم')
    if not (quality == -1 or 0 <= quality <= 9):
        raise ValueError('جودة الضغط يجب أن تكون افتراضية أو بين 0 و 9')
    if not (1.0 <= speed <= 2.0):
        raise ValueError('السرعة يجب أن تكون بين 1.0 و 2.0')
    if not shutil.which(FFMPEG):
        raise RuntimeError('ffmpeg غير مثبت — لا يمكن ضغط الصوت')

    root_abs = os.path.abspath(root)
    is_single_file = os.path.isfile(root_abs)
    files = _collect_audio(root_abs)
    total = len(files)
    progress.set_total(total)
    if total == 0:
        raise RuntimeError('لا توجد ملفات صوتية مدعومة داخل المجلد المحدد')

    output_root = ''
    output_file = ''
    if mode == 'comp':
        if is_single_file:
            stem = os.path.splitext(os.path.basename(root_abs))[0] or 'compressed'
            parent = os.path.dirname(root_abs) or os.sep
            output_file = os.path.join(parent, stem + '_comp.mp3')
        else:
            cleaned = root_abs.rstrip(os.sep) or os.sep
            base = os.path.basename(cleaned)
            if not base:
                raise ValueError('اسم المجلد غير صالح')
            parent = os.path.dirname(cleaned) or os.sep
            output_root = os.path.join(parent, base + '_comp')
            os.makedirs(output_root, exist_ok=True)

    # Build the destination plan before starting ffmpeg. Native MP3 targets win
    # their own names; converted non-MP3 files claim sibling .mp3 names and get
    # a numeric suffix only when that would collide.
    plans = []
    claimed = set()
    if mode == 'overwrite':
        for src in files:
            if _is_mp3_file(src):
                claimed.add(src)
        for src in files:
            if _is_mp3_file(src):
                final = src
            else:
                candidate = os.path.splitext(src)[0] + '.mp3'
                final = _unique_output_path(candidate, claimed, avoid_existing=True)
                claimed.add(final)
            plans.append((src, final))
        if is_single_file and plans[0][1] != root_abs:
            output_file = plans[0][1]
    else:
        if is_single_file:
            plans.append((root_abs, output_file))
        else:
            for src in files:
                if _is_mp3_file(src):
                    claimed.add(os.path.relpath(src, root_abs))
            for src in files:
                rel = os.path.relpath(src, root_abs)
                if _is_mp3_file(src):
                    final = os.path.join(output_root, rel)
                else:
                    candidate = os.path.join(output_root,
                                             os.path.splitext(rel)[0] + '.mp3')
                    final = _unique_output_path(candidate, claimed)
                    claimed.add(final)
                plans.append((src, final))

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
        for src, final in plans:
            if progress.cancelled():
                break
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
    cancelled_now = progress.cancelled()
    if cancelled_now:
        title = 'تم إلغاء الضغط'
    elif failures:
        title = 'تم الضغط — نجح {} وفشل {}'.format(succeeded, len(failures))
    else:
        title = 'تم ضغط {} ملف بنجاح'.format(succeeded)
    summary_rows = []
    if failures and not cancelled_now:
        summary_rows.append({'label': 'النتيجة',
                             'value': 'نجح {} • فشل {}'.format(succeeded, len(failures))})
    elif cancelled_now:
        summary_rows.append({'label': 'تمت المعالجة',
                             'value': '{} من {}'.format(processed, total)})
    if bytes_before > 0:
        is_saving = saved_bytes >= 0
        summary_rows.append({
            'label': 'التوفير' if is_saving else 'الزيادة',
            'value': '{} ({:.1f}%)'.format(_format_size(abs(saved_bytes)), abs(saved_percent)),
        })
    if output_root:
        summary_rows.append({'label': 'مجلد الإخراج', 'value': output_root})
    elif output_file:
        summary_rows.append({'label': 'ملف الإخراج', 'value': output_file})
    summary = {'title': title, 'rows': summary_rows}
    if failures:
        summary['note'] = 'فشل: ' + ' | '.join(
            '{} — {}'.format(os.path.basename(item.get('path') or ''),
                             item.get('error') or 'خطأ غير معروف')
            for item in failures[:3]
        )
    return {
        'root': root_abs,
        'mode': mode,
        'output_dir': output_root,
        'output_file': output_file,
        'total': total,
        'processed': processed,
        'succeeded': succeeded,
        'failed': len(failures),
        'cancelled': cancelled_now,
        'bytes_before': bytes_before,
        'bytes_after': bytes_after,
        'saved_bytes': saved_bytes,
        'saved_percent': saved_percent,
        'failed_details': failures[:100],
        'summary': summary,
    }
