"""小鹅通单课历史与恢复；一个记录就是一个冻结执行意图。"""
from __future__ import annotations

import copy
import json
import math
import re
import time
from uuid import uuid4

from bili2text.config import Config
from bili2text.inputs import media_identity, parse_inputs, reject_case_collision
from bili2text.storage import atomic_write, project_lock
from . import task_artifacts
from .schemas import ConfigIn, XiaoetongTaskIn
from .task_records import TaskRecordError, restore_config

_CONFIG = {"prefer_subtitle", "asr_model", "device", "compute_type", "language", "initial_prompt",
           "hf_endpoint", "model_source", "model_dir", "data_dir", "out_dir"}
_OPTIONS = {"artifact_dir", "browser", "model", "language", "force"}
_STATUSES = {"saved", "running", "done", "stopped", "error", "failed"}
_MAX_BYTES = 16 * 1024 * 1024
_MAX_RECORDS = 500


def _path(cfg):
    return cfg.state_path.with_name('task-records.xiaoetong.json')


def parse_target(url):
    preview = parse_inputs([url], resolve_short=False)
    if preview['rejected'] or len(preview['accepted']) != 1 or preview['accepted'][0]['platform'] != 'xiaoetong':
        raise ValueError('请填写一个小鹅通已结束回放课时链接，不支持目录或其他平台')
    return preview['accepted'][0]


def _validate(record):
    if not isinstance(record, dict) or set(record) != {
            'id', 'platform', 'created_at', 'updated_at', 'target', 'config', 'run_options', 'status', 'run_id', 'result'}:
        raise ValueError
    if record['platform'] != 'xiaoetong' or not isinstance(record['id'], str) or not re.fullmatch('[0-9a-f]{32}', record['id']):
        raise ValueError
    if record['status'] not in _STATUSES or not isinstance(record['run_id'], str):
        raise ValueError
    if record['run_id'] and not re.fullmatch('[0-9a-f]{32}', record['run_id']):
        raise ValueError
    if (record['status'] != 'saved' and not record['run_id']) or (record['status'] == 'saved' and record['run_id']):
        raise ValueError
    for key in ('created_at', 'updated_at'):
        if type(record[key]) not in (int, float) or not math.isfinite(record[key]) or record[key] <= 0:
            raise ValueError
    if record['updated_at'] < record['created_at']:
        raise ValueError
    target = record['target']
    if not isinstance(target, dict) or target != media_identity(target.get('id')) or target['platform'] != 'xiaoetong':
        raise ValueError
    config, options = record['config'], record['run_options']
    if isinstance(options, dict):
        options.setdefault('artifact_dir', '')
    if not isinstance(config, dict) or set(config) != _CONFIG or not isinstance(options, dict) or set(options) != _OPTIONS:
        raise ValueError
    Config(**config)
    ConfigIn.model_validate(config, strict=True)
    if any(not isinstance(config[key], str) or len(config[key]) > 4096 for key in ('initial_prompt', 'hf_endpoint')):
        raise ValueError
    checked = XiaoetongTaskIn.model_validate(dict(url=target['source_url'], **options), strict=True)
    if checked.model_dump(exclude={'url'}) != options:
        raise ValueError
    if options['model'] and options['model'] != config['asr_model'] or options['language'] and options['language'] != config['language']:
        raise ValueError
    if config['prefer_subtitle'] is not False:
        raise ValueError
    result = record['result']
    if result is not None:
        if not isinstance(result, dict) or set(result) != {'status', 'reason', 'stage'}:
            raise ValueError
        if result['status'] not in {'success', 'skipped', 'failed', 'stopped', 'error'}:
            raise ValueError
        if any(not isinstance(result[key], str) or len(result[key]) > 4096 for key in ('reason', 'stage')):
            raise ValueError
    expected = {'done': {'success', 'skipped'}, 'failed': {'failed'}, 'stopped': {'stopped'}, 'error': {'error'}}
    if record['status'] in expected:
        if result is None or result['status'] not in expected[record['status']]:
            raise ValueError
    elif result is not None:
        raise ValueError
    return record


def _validate_data(data):
    if (not isinstance(data, dict) or set(data) != {'version', 'records'}
            or type(data['version']) is not int or data['version'] != 1
            or not isinstance(data['records'], list) or len(data['records']) > _MAX_RECORDS):
        raise ValueError
    seen, targets = set(), set()
    for record in data['records']:
        _validate(record)
        if record['id'] in seen:
            raise ValueError
        seen.add(record['id'])
        reject_case_collision(record['target']['id'], targets)
        targets.add(record['target']['id'])
    return data


def _object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError
        result[key] = value
    return result


def load(cfg):
    path = _path(cfg)
    backup = path.with_suffix('.backup.json')
    try:
        if path.is_symlink() or backup.is_symlink():
            raise ValueError
        if not path.exists():
            if backup.exists():
                raise ValueError
            return {'version': 1, 'records': []}
        if path.stat().st_size > _MAX_BYTES:
            raise ValueError
        return _validate_data(json.loads(path.read_text(encoding='utf-8'), object_pairs_hook=_object))
    except (ValueError, TypeError, KeyError, OSError, OverflowError):
        raise TaskRecordError('小鹅通历史记录损坏或不可读，已停止覆盖；请检查 task-records.xiaoetong.json 及其备份') from None


def _write(cfg, data):
    _validate_data(data)
    payload = json.dumps(data, ensure_ascii=False, allow_nan=False)
    if len(payload.encode('utf-8')) > _MAX_BYTES:
        raise TaskRecordError('小鹅通历史记录已达容量上限，原记录保留')
    path = _path(cfg)
    if path.exists():
        atomic_write(path.with_suffix('.backup.json'), path.read_bytes())
    atomic_write(path, payload)


def get(cfg, record_id):
    for record in load(cfg)['records']:
        if record['id'] == record_id:
            return copy.deepcopy(record)
    raise TaskRecordError('没有这个 小鹅通任务号，请刷新历史列表')


def view(record, active_id=None):
    result = copy.deepcopy(record)
    if result['status'] == 'running' and result['id'] != active_id:
        result['status'] = 'interrupted'
    result['resumable'] = result['status'] in {'saved', 'interrupted', 'stopped', 'error', 'failed'}
    return result


def listing(cfg, active_id=None):
    return [{key: value for key, value in view(record, active_id).items() if key != 'config'}
            for record in sorted(load(cfg)['records'], key=lambda row: row['updated_at'], reverse=True)]


def create(cfg, body):
    target = parse_target(body.url)
    body = body.model_copy(update={'artifact_dir': task_artifacts.validate_dir(cfg, body.artifact_dir)})
    frozen = copy.deepcopy(cfg)
    if body.model:
        frozen.asr_model = body.model
    if body.language:
        frozen.language = body.language
    frozen.prefer_subtitle = False
    frozen.__post_init__()
    with project_lock(cfg.state_path):
        data = load(cfg)
        if len(data['records']) >= _MAX_RECORDS:
            raise TaskRecordError('小鹅通历史记录已达 500 条上限，原记录保留')
        reject_case_collision(target['id'], [record['target']['id'] for record in data['records']])
        now = time.time()
        record = dict(id=uuid4().hex, platform='xiaoetong', created_at=now, updated_at=now, target=target,
                      config={key: getattr(frozen, key) for key in _CONFIG},
                      run_options=body.model_dump(exclude={'url'}), status='saved', run_id='', result=None)
        data['records'].append(record)
        _write(cfg, data)
        return copy.deepcopy(record)


def begin(cfg, record_id, run_id, browser=None):
    with project_lock(cfg.state_path):
        data = load(cfg)
        record = next((row for row in data['records'] if row['id'] == record_id), None)
        if record is None or record['status'] == 'done':
            raise TaskRecordError('该 小鹅通任务不存在或已经完成，请刷新历史列表')
        if browser is not None:
            record['run_options']['browser'] = browser
        record.update(status='running', run_id=run_id, updated_at=time.time(), result=None)
        _write(cfg, data)
        return copy.deepcopy(record)


def finish(cfg, record_id, run_id, status, result):
    with project_lock(cfg.state_path):
        data = load(cfg)
        record = next((row for row in data['records'] if row['id'] == record_id), None)
        if record is None or record['run_id'] != run_id or record['status'] != 'running':
            raise TaskRecordError('小鹅通任务运行归属发生变化，已保留原记录')
        record.update(status=status, result=copy.deepcopy(result), updated_at=time.time())
        _write(cfg, data)
        return copy.deepcopy(record)


def delete(cfg, record_id, delete_artifacts):
    with project_lock(cfg.state_path):
        data = load(cfg)
        record = next((row for row in data['records'] if row['id'] == record_id), None)
        if record is None:
            raise TaskRecordError('任务不存在，请刷新历史列表')
        removed = task_artifacts.cleanup(restore_config(cfg, record), record_id, delete_artifacts)
        data['records'].remove(record)
        _write(cfg, data)
        return removed
