"""Extensible plugin toolbox engine (Flask-free, testable standalone).

Each plugin is a pair inside tools/:
  <tool_id>.json  metadata, UI field schema and saved user presets
  <tool_id>.py    backend module exposing analyze(root) and run(root, options, progress)

The engine discovers plugins, validates/coerces presets, runs one background job
through a shared ThreadPoolExecutor and exposes a thread-safe progress snapshot
for GET /api/tool-progress.
"""

import atexit
import copy
import importlib.util
import json
import math
import os
import re
import tempfile
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

TOOLS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'tools')
_TOOL_ID_RE = re.compile(r'^[a-z0-9][a-z0-9_]*$')
_FIELD_TYPES = ('select', 'range', 'number', 'boolean', 'text', 'textarea')


class ToolError(Exception):
    """A readable toolbox error (shown to the user as-is)."""


class ToolBusyError(ToolError):
    """Another toolbox job is already running."""


class ToolNotFoundError(ToolError):
    """Unknown or malformed plugin id."""


def _resolve_dir(tools_dir):
    return os.path.abspath(tools_dir) if tools_dir else TOOLS_DIR


def _check_id(tool_id):
    if not isinstance(tool_id, str) or not _TOOL_ID_RE.fullmatch(tool_id):
        raise ToolNotFoundError('أداة غير معروفة')
    return tool_id


def _normalize_options(raw_options):
    normalized = []
    if isinstance(raw_options, list):
        for option in raw_options:
            if isinstance(option, dict) and 'value' in option:
                normalized.append({
                    'value': option['value'],
                    'label': str(option.get('label', option['value'])),
                })
            else:
                normalized.append({'value': option, 'label': str(option)})
    return normalized


def _is_int_value(value):
    return isinstance(value, int) and not isinstance(value, bool)


def _infer_number_kind(field):
    default = field.get('default')
    if isinstance(default, float):
        return float
    if _is_int_value(default):
        return int
    step = field.get('step')
    if isinstance(step, float) and not step.is_integer():
        return float
    return int


def _coerce_value(field, value, strict=True, fallback=None):
    ftype = field.get('type')
    label = field.get('label') or field.get('key') or ''
    if ftype == 'select':
        for option in field.get('options') or []:
            candidate = option['value']
            if value == candidate or str(value) == str(candidate):
                return candidate
        if not strict:
            return fallback
        raise ToolError('قيمة غير صالحة للحقل: {}'.format(label))
    if ftype in ('range', 'number'):
        try:
            number = float(value)
        except (TypeError, ValueError):
            if not strict:
                return fallback
            raise ToolError('قيمة رقمية غير صالحة للحقل: {}'.format(label))
        if not math.isfinite(number):
            if not strict:
                return fallback
            raise ToolError('قيمة رقمية غير صالحة للحقل: {}'.format(label))
        low, high = field.get('min'), field.get('max')
        if low is not None and number < low:
            if strict:
                raise ToolError('القيمة أصغر من الحد الأدنى في: {}'.format(label))
            number = float(low)
        if high is not None and number > high:
            if strict:
                raise ToolError('القيمة أكبر من الحد الأقصى في: {}'.format(label))
            number = float(high)
        if _infer_number_kind(field) is int:
            return int(round(number))
        return round(float(number), 4)
    if ftype == 'boolean':
        if isinstance(value, bool):
            return value
        if isinstance(value, (int, float)):
            return bool(value)
        if isinstance(value, str):
            lowered = value.strip().lower()
            if lowered in ('true', '1', 'on', 'yes'):
                return True
            if lowered in ('false', '0', 'off', 'no', ''):
                return False
        if not strict:
            return fallback
        raise ToolError('قيمة منطقية غير صالحة للحقل: {}'.format(label))
    text = '' if value is None else str(value)
    return text


def _normalize_field(raw, index):
    if not isinstance(raw, dict):
        raise ToolError('حقل غير صالح في الأداة (رقم {})'.format(index + 1))
    key = raw.get('key')
    if not isinstance(key, str) or not key.strip():
        raise ToolError('حقل بلا مفتاح في الأداة')
    ftype = raw.get('type') or 'text'
    if ftype not in _FIELD_TYPES:
        raise ToolError('نوع حقل غير مدعوم: {}'.format(ftype))
    field = {
        'key': key,
        'label': str(raw.get('label') or key),
        'type': ftype,
    }
    if raw.get('help'):
        field['help'] = str(raw['help'])
    if raw.get('icon'):
        field['icon'] = str(raw['icon'])
    if raw.get('unit'):
        field['unit'] = str(raw['unit'])
    if ftype == 'select':
        field['options'] = _normalize_options(raw.get('options'))
        if not field['options']:
            raise ToolError('قائمة خيارات فارغة للحقل: {}'.format(field['label']))
    if ftype in ('range', 'number'):
        for prop in ('min', 'max', 'step'):
            if raw.get(prop) is not None:
                field[prop] = raw[prop]
    if ftype in ('text', 'textarea') and raw.get('placeholder'):
        field['placeholder'] = str(raw['placeholder'])
    default = raw.get('default')
    if default is None:
        if ftype == 'select':
            default = field['options'][0]['value']
        elif ftype in ('range', 'number'):
            default = field.get('min', 0)
        elif ftype == 'boolean':
            default = False
        else:
            default = ''
    field['default'] = _coerce_value(field, default, strict=False, fallback=default)
    return field


def _raw_bundle_paths(tool_id, tools_dir):
    tdir = _resolve_dir(tools_dir)
    json_path = os.path.join(tdir, tool_id + '.json')
    py_path = os.path.join(tdir, tool_id + '.py')
    return json_path, py_path


def _read_bundle(tool_id, tools_dir):
    _check_id(tool_id)
    json_path, py_path = _raw_bundle_paths(tool_id, tools_dir)
    if not os.path.isfile(json_path) or not os.path.isfile(py_path):
        raise ToolNotFoundError('الأداة غير موجودة')
    try:
        with open(json_path, encoding='utf-8') as handle:
            raw = json.load(handle)
    except (OSError, ValueError) as exc:
        raise ToolError('تعذر قراءة تعريف الأداة: {}'.format(exc))
    if not isinstance(raw, dict):
        raise ToolError('تعريف الأداة غير صالح')
    for key in ('name', 'icon', 'description', 'category'):
        if not isinstance(raw.get(key), str) or not raw[key].strip():
            raise ToolError('تعريف الأداة ناقص: {}'.format(key))
    raw_fields = raw.get('fields')
    if not isinstance(raw_fields, list):
        raise ToolError('تعريف الأداة بلا حقول')
    fields = [_normalize_field(item, i) for i, item in enumerate(raw_fields)]
    saved = raw.get('presets') if isinstance(raw.get('presets'), dict) else {}
    presets = {}
    for field in fields:
        key = field['key']
        if key in saved:
            presets[key] = _coerce_value(field, saved[key], strict=False,
                                         fallback=field['default'])
        else:
            presets[key] = field['default']
    schema = {
        'id': tool_id,
        'name': raw['name'].strip(),
        'icon': raw['icon'].strip(),
        'description': raw['description'].strip(),
        'category': raw['category'].strip(),
        'fields': fields,
        'presets': presets,
        'ui': raw.get('ui') if isinstance(raw.get('ui'), dict) else {},
    }
    return schema, raw, json_path, py_path


def list_tools(tools_dir=None):
    """Return summaries for every valid plugin, sorted by category then name."""
    tdir = _resolve_dir(tools_dir)
    summaries = []
    try:
        names = sorted(os.listdir(tdir))
    except OSError:
        return summaries
    for name in names:
        if not name.endswith('.json'):
            continue
        tool_id = name[:-5]
        if not _TOOL_ID_RE.fullmatch(tool_id):
            continue
        try:
            schema, _raw, _jp, _pp = _read_bundle(tool_id, tdir)
        except ToolError:
            continue
        summaries.append({
            'id': schema['id'],
            'name': schema['name'],
            'icon': schema['icon'],
            'description': schema['description'],
            'category': schema['category'],
        })
    summaries.sort(key=lambda item: (item['category'].casefold(), item['name'].casefold()))
    return summaries


def load_tool_schema(tool_id, tools_dir=None):
    schema, _raw, _jp, _pp = _read_bundle(tool_id, tools_dir)
    return schema


def coerce_options(schema, raw_options, strict=True):
    """Merge user values over saved presets; coerce according to field types."""
    raw = raw_options if isinstance(raw_options, dict) else {}
    effective = schema.get('presets') or {}
    result = {}
    for field in schema.get('fields') or []:
        key = field['key']
        if key in raw:
            result[key] = _coerce_value(field, raw[key], strict=strict)
        elif key in effective:
            result[key] = _coerce_value(field, effective[key], strict=False,
                                        fallback=field['default'])
        else:
            result[key] = field['default']
    return result


def save_presets(tool_id, options, tools_dir=None):
    """Persist the coerced options back into tools/<id>.json atomically."""
    schema, raw, json_path, _pp = _read_bundle(tool_id, tools_dir)
    coerced = coerce_options(schema, options, strict=True)
    raw['presets'] = coerced
    directory = os.path.dirname(json_path)
    with _PRESET_LOCK:
        fd, tmp_path = tempfile.mkstemp(prefix='.' + tool_id + '.', suffix='.tmp',
                                        dir=directory)
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as handle:
                json.dump(raw, handle, ensure_ascii=False, indent=2)
                handle.write('\n')
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_path, json_path)
        except Exception:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            raise
    return coerced


def _load_module(tool_id, py_path):
    module_name = 'sdmp3_tool_{}_{}'.format(tool_id, uuid.uuid4().hex[:10])
    spec = importlib.util.spec_from_file_location(module_name, py_path)
    if spec is None or spec.loader is None:
        raise ToolError('تعذر تحميل الأداة')
    module = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(module)
    except Exception as exc:
        raise ToolError('خطأ أثناء تحميل الأداة: {}'.format(exc))
    return module


def _validate_root(root):
    if not isinstance(root, str) or not root.strip():
        raise ToolError('لم يتم تحديد مجلد أو ملف')
    path = os.path.abspath(root.strip())
    if path == '/':
        raise ToolError('لا يمكن تشغيل الأدوات على جذر النظام')
    if not os.path.exists(path):
        raise ToolError('المسار غير موجود: {}'.format(root))
    if not (os.path.isdir(path) or os.path.isfile(path)):
        raise ToolError('المسار ليس مجلداً أو ملفاً: {}'.format(root))
    return path


def _require_module_functions(module):
    analyze = getattr(module, 'analyze', None)
    run = getattr(module, 'run', None)
    if not callable(analyze) or not callable(run):
        raise ToolError('الأداة يجب أن توفر analyze() و run()')


def analyze_tool(tool_id, root, tools_dir=None):
    """Run a plugin's synchronous pre-flight analysis on a folder."""
    schema, _raw, _json_path, py_path = _read_bundle(tool_id, tools_dir)
    target = _validate_root(root)
    module = _load_module(tool_id, py_path)
    _require_module_functions(module)
    try:
        result = module.analyze(target)
    except ToolError:
        raise
    except Exception as exc:
        raise ToolError(str(exc) or 'فشل تحليل المجلد')
    if not isinstance(result, dict):
        raise ToolError('نتيجة التحليل غير صالحة')
    result.setdefault('tool_id', schema['id'])
    return result


# ---- shared job runner + global progress ---------------------------------

_TOOL_WORKERS = max(1, os.cpu_count() or 1)
_EXECUTOR = None
_EXECUTOR_LOCK = threading.Lock()
_STATE_LOCK = threading.RLock()
_PRESET_LOCK = threading.RLock()
_CANCEL_EVENTS = {}

_STATE = {
    'active': False,
    'job_id': '',
    'tool_id': '',
    'status': 'idle',
    'completed': 0,
    'total': 0,
    'partial': 0.0,
    'percent': 0,
    'current': '',
    'message': '',
    'root': '',
    'options': {},
    'result': None,
    'error': '',
    'started': 0,
    'finished': 0,
    'elapsed': 0,
}


def _get_executor():
    global _EXECUTOR
    with _EXECUTOR_LOCK:
        if _EXECUTOR is None:
            _EXECUTOR = ThreadPoolExecutor(
                max_workers=_TOOL_WORKERS,
                thread_name_prefix='sdmp3-tool',
            )
        return _EXECUTOR


def _shutdown_tools():
    with _STATE_LOCK:
        for event in _CANCEL_EVENTS.values():
            event.set()
    with _EXECUTOR_LOCK:
        executor = _EXECUTOR
    if executor is not None:
        try:
            executor.shutdown(wait=False, cancel_futures=True)
        except Exception:
            pass


atexit.register(_shutdown_tools)


class ToolProgress:
    """Thread-safe hand-off object given to plugin run()."""

    def __init__(self, job_id, cancel_event):
        self.job_id = job_id
        self._cancel_event = cancel_event
        self.lock = threading.Lock()
        self.completed = 0
        self.total = 0
        self.items = {}

    def cancelled(self):
        return self._cancel_event.is_set()

    def _partial_locked(self):
        total = 0.0
        for fraction in self.items.values():
            try:
                value = float(fraction)
            except (TypeError, ValueError):
                continue
            if value > 0:
                total += min(1.0, value)
        return total

    def _publish(self, current=None, message=None):
        with self.lock:
            completed = self.completed
            total = self.total
            partial = round(self._partial_locked(), 4)
        with _STATE_LOCK:
            if _STATE.get('job_id') != self.job_id:
                return
            _STATE['completed'] = completed
            _STATE['total'] = total
            _STATE['partial'] = partial
            if current is not None:
                _STATE['current'] = str(current)
            if message is not None:
                _STATE['message'] = str(message)
            _refresh_percent_locked()

    def set_total(self, total):
        with self.lock:
            self.total = max(0, int(total or 0))
        self._publish()

    def update(self, completed=None, total=None, current=None, message=None):
        with self.lock:
            if total is not None:
                self.total = max(0, int(total))
            if completed is not None:
                self.completed = max(0, int(completed))
        self._publish(current=current, message=message)

    def increment(self, amount=1, current=None, message=None):
        with self.lock:
            self.completed += int(amount)
        self._publish(current=current, message=message)

    def item_progress(self, key, fraction, current=None, message=None):
        """Report a 0..1 fraction for one in-flight item (used by parallel plugins)."""
        key = str(key)
        try:
            value = max(0.0, min(1.0, float(fraction)))
        except (TypeError, ValueError):
            value = 0.0
        with self.lock:
            self.items[key] = value
        self._publish(current=current, message=message)

    def complete_item(self, key, current=None, message=None):
        """Mark one tracked item finished and count it exactly once."""
        key = str(key)
        with self.lock:
            self.completed += 1
            self.items.pop(key, None)
        self._publish(current=current, message=message)

    def clear_item(self, key, current=None, message=None):
        """Forget an in-flight item without counting it (e.g. cancelled)."""
        key = str(key)
        with self.lock:
            self.items.pop(key, None)
        self._publish(current=current, message=message)


def _refresh_percent_locked():
    total = int(_STATE.get('total') or 0)
    completed = int(_STATE.get('completed') or 0)
    if total > 0:
        partial = min(float(total), float(_STATE.get('partial') or 0))
        effective = min(float(total), completed + partial)
        _STATE['percent'] = round((effective * 100.0) / total, 1)
    else:
        _STATE['percent'] = 0


def _snapshot_locked():
    snap = copy.deepcopy(_STATE)
    if snap.get('active') and snap.get('started'):
        snap['elapsed'] = round(max(0.0, time.time() - snap['started']), 2)
    elif snap.get('started') and snap.get('finished'):
        snap['elapsed'] = round(max(0.0, snap['finished'] - snap['started']), 2)
    if snap.get('status') == 'done' and snap.get('total', 0) > 0:
        snap['percent'] = 100.0
    return snap


def get_tool_progress():
    with _STATE_LOCK:
        return _snapshot_locked()


def start_tool_job(tool_id, root, options=None, tools_dir=None):
    """Validate and queue a plugin run; returns the initial progress snapshot."""
    schema, _raw, _json_path, py_path = _read_bundle(tool_id, tools_dir)
    target = _validate_root(root)
    coerced = coerce_options(schema, options, strict=True)
    module = _load_module(tool_id, py_path)
    _require_module_functions(module)

    with _STATE_LOCK:
        if _STATE.get('active'):
            raise ToolBusyError('توجد أداة أخرى قيد التشغيل حالياً')
        job_id = uuid.uuid4().hex[:12]
        cancel_event = threading.Event()
        _CANCEL_EVENTS[job_id] = cancel_event
        _STATE.clear()
        _STATE.update({
            'active': True,
            'job_id': job_id,
            'tool_id': schema['id'],
            'status': 'running',
            'completed': 0,
            'total': 0,
            'partial': 0.0,
            'percent': 0,
            'current': '',
            'message': 'جاري بدء التشغيل…',
            'root': target,
            'options': copy.deepcopy(coerced),
            'result': None,
            'error': '',
            'started': time.time(),
            'finished': 0,
            'elapsed': 0,
        })
        snapshot = _snapshot_locked()

    # Execution saves the chosen options as the next run's presets. A read-only
    # checkout must not block the tool itself, so persistence failures are logged.
    try:
        save_presets(tool_id, coerced, tools_dir)
    except Exception as exc:
        print('  toolbox: could not save presets for {}: {}'.format(tool_id, exc),
              flush=True)

    def _job():
        progress = ToolProgress(job_id, cancel_event)
        try:
            result = module.run(target, coerced, progress)
            with _STATE_LOCK:
                if _STATE.get('job_id') == job_id:
                    _STATE['result'] = result if isinstance(result, dict) else {'result': result}
                    if cancel_event.is_set():
                        _STATE['status'] = 'cancelled'
                        _STATE['message'] = 'تم إلغاء التشغيل'
                    else:
                        _STATE['status'] = 'done'
                        _STATE['message'] = 'اكتمل التشغيل'
                    _refresh_percent_locked()
        except Exception as exc:
            with _STATE_LOCK:
                if _STATE.get('job_id') == job_id:
                    if cancel_event.is_set():
                        _STATE['status'] = 'cancelled'
                        _STATE['message'] = 'تم إلغاء التشغيل'
                    else:
                        _STATE['status'] = 'error'
                        _STATE['error'] = str(exc) or exc.__class__.__name__
                        _STATE['message'] = 'فشل التشغيل'
        finally:
            with _STATE_LOCK:
                if _STATE.get('job_id') == job_id:
                    _STATE['active'] = False
                    _STATE['finished'] = time.time()
                    _STATE['elapsed'] = round(
                        max(0.0, _STATE['finished'] - _STATE['started']), 2)
            _CANCEL_EVENTS.pop(job_id, None)

    try:
        _get_executor().submit(_job)
    except Exception as exc:
        with _STATE_LOCK:
            _STATE['active'] = False
            _STATE['status'] = 'error'
            _STATE['error'] = str(exc)
            _STATE['finished'] = time.time()
        _CANCEL_EVENTS.pop(job_id, None)
        raise ToolError('تعذر بدء التشغيل: {}'.format(exc))
    return snapshot


def cancel_tool_job(job_id=None):
    with _STATE_LOCK:
        if not _STATE.get('active'):
            return _snapshot_locked()
        if job_id and job_id != _STATE.get('job_id'):
            return _snapshot_locked()
        event = _CANCEL_EVENTS.get(_STATE.get('job_id'))
        if event is not None:
            event.set()
            _STATE['message'] = 'جاري إلغاء التشغيل…'
        return _snapshot_locked()


def reset_tool_state():
    """Clear the last finished job (used by tests); refuses while active."""
    with _STATE_LOCK:
        if _STATE.get('active'):
            raise ToolBusyError('لا يمكن التصفير أثناء التشغيل')
        _STATE.clear()
        _STATE.update({
            'active': False, 'job_id': '', 'tool_id': '', 'status': 'idle',
            'completed': 0, 'total': 0, 'partial': 0.0, 'percent': 0, 'current': '',
            'message': '', 'root': '', 'options': {}, 'result': None,
            'error': '', 'started': 0, 'finished': 0, 'elapsed': 0,
        })
        return _snapshot_locked()


def _self_test():
    import shutil
    assert _TOOL_WORKERS >= 1
    summaries = list_tools()
    assert any(item['id'] == 'audio_compressor' for item in summaries), summaries
    schema = load_tool_schema('audio_compressor')
    assert schema['name'] == 'ضاغط ملفات MP3 الجماعي'
    assert schema['icon'] == '🎵'
    assert schema['category'] == 'صوتيات'
    assert schema['presets']['bitrate'] in (16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128)
    coerced = coerce_options(schema, {'bitrate': 32, 'speed': 1.5, 'channels': 1})
    assert coerced['bitrate'] == 32 and coerced['speed'] == 1.5 and coerced['channels'] == 1
    try:
        coerce_options(schema, {'bitrate': 999}, strict=True)
        raise AssertionError('out-of-range bitrate should fail')
    except ToolError:
        pass

    with tempfile.TemporaryDirectory() as tmp:
        tools_copy = os.path.join(tmp, 'tools')
        os.makedirs(tools_copy)
        for name in ('audio_compressor.json', 'audio_compressor.py'):
            shutil.copy2(os.path.join(TOOLS_DIR, name), os.path.join(tools_copy, name))
        save_presets('audio_compressor', {'bitrate': 48, 'speed': 1.25}, tools_dir=tools_copy)
        with open(os.path.join(tools_copy, 'audio_compressor.json'), encoding='utf-8') as fh:
            saved = json.load(fh)
        assert saved['presets']['bitrate'] == 48
        assert saved['presets']['speed'] == 1.25
        assert saved['name'] == 'ضاغط ملفات MP3 الجماعي'

        job_path = os.path.join(tools_copy, 'dummy_runner.py')
        job_json = os.path.join(tools_copy, 'dummy_runner.json')
        with open(job_path, 'w', encoding='utf-8') as fh:
            fh.write(
                'def analyze(root):\n'
                '    return {"total": 3}\n'
                'def run(root, options, progress):\n'
                '    progress.set_total(3)\n'
                '    for i in range(3):\n'
                '        progress.increment(1, current="ملف %d" % (i + 1))\n'
                '    return {"done": 3}\n'
            )
        with open(job_json, 'w', encoding='utf-8') as fh:
            json.dump({
                'name': 'Dummy Runner', 'icon': '🧪', 'description': 'test',
                'category': 'Test',
                'fields': [{'key': 'value', 'label': 'Value', 'type': 'number',
                            'min': 0, 'max': 10, 'default': 2}],
                'presets': {'value': 4},
            }, fh)
        folder = os.path.join(tmp, 'folder')
        os.makedirs(folder)
        assert analyze_tool('dummy_runner', folder, tools_dir=tools_copy)['total'] == 3
        reset_tool_state()
        start_tool_job('dummy_runner', folder, {'value': 7}, tools_dir=tools_copy)
        deadline = time.time() + 5
        while time.time() < deadline:
            snap = get_tool_progress()
            if not snap['active']:
                break
            time.sleep(0.02)
        snap = get_tool_progress()
        assert snap['status'] == 'done', snap
        assert snap['completed'] == 3 and snap['total'] == 3 and snap['percent'] == 100.0
        assert snap['result'] == {'done': 3}
        assert snap['options']['value'] == 7
        with open(job_json, encoding='utf-8') as fh:
            assert json.load(fh)['presets']['value'] == 7
        reset_tool_state()
    print('sdmp3_tools self-test: ok')


if __name__ == '__main__':
    _self_test()
