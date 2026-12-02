"""抖音历史单独保存，活动任务关联以原子待办中的 record_id 为准。"""
from __future__ import annotations

import copy
import json
import math
import re
import time
from uuid import uuid4

from bili2text.config import Config
from bili2text.douyin_access import DouyinAccess
from bili2text.inputs import parse_inputs
from bili2text.storage import atomic_write, project_lock
from . import task_artifacts
from .schemas import RunIn, TaskRecordIn
from .task_records import TaskRecordError, _CONFIG_FIELDS, restore_config

_OPTIONS = ("artifact_dir", 'platform', 'model', 'language', 'force', 'no_subtitle')
_STATUSES = {'saved', 'running', 'done', 'pending', 'stopped', 'error', 'paused', 'done_with_failures'}


def _path(cfg):
    return cfg.state_path.with_name('task-records.douyin.json')


def _validate(record):
    if not isinstance(record, dict) or set(record) != {'id', 'platform', 'created_at', 'updated_at',
            'config', 'inputs', 'run_options', 'status', 'run_id'}:
        raise ValueError
    if record['platform'] != 'douyin' or not re.fullmatch('[0-9a-f]{32}', record['id']):
        raise ValueError
    if record['status'] not in _STATUSES or record['run_id'] and not re.fullmatch('[0-9a-f]{32}', record['run_id']):
        raise ValueError
    if isinstance(record_options := record["run_options"], dict):
        record_options.setdefault("artifact_dir", "")
    for key in ('created_at', 'updated_at'):
        if type(record[key]) not in (int, float) or not math.isfinite(record[key]) or record[key] <= 0:
            raise ValueError
    if set(record['config']) != _CONFIG_FIELDS or set(record['run_options']) != set(_OPTIONS):
        raise ValueError
    Config(**record['config'], quality_api_key='validation-only' if record['config'].get('quality_enabled') else '')
    if not isinstance(record['inputs'], dict) or record['inputs'].get('bvids') or set(record['inputs']) != {'urls', 'bvids'}:
        raise ValueError
    options = RunIn.model_validate(record['run_options'], strict=True)
    if options.platform != 'douyin':
        raise ValueError
    preview = parse_inputs(record['inputs']['urls'], resolve_short=False)
    if preview['rejected'] or preview['duplicates'] or not preview['accepted']:
        raise ValueError
    if any(target['platform'] != 'douyin' for target in preview['accepted']):
        raise ValueError
    if record['inputs']['urls'] != '\n'.join(target['entry_url'] for target in preview['accepted']):
        raise ValueError
    return record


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
        if path.stat().st_size > 16 * 1024 * 1024:
            raise ValueError
        data = json.loads(path.read_text(encoding='utf-8'))
        if (not isinstance(data, dict) or set(data) != {'version', 'records'}
                or type(data['version']) is not int or data['version'] != 1
                or not isinstance(data['records'], list) or len(data['records']) > 500):
            raise ValueError
        ids = [_validate(record)['id'] for record in data['records']]
        if len(ids) != len(set(ids)):
            raise ValueError
        return data
    except (ValueError, TypeError, KeyError, OSError):
        raise TaskRecordError('抖音历史记录损坏或不可读，已停止覆盖；请检查 task-records.douyin.json 及其备份') from None


def _write(cfg, data):
    path = _path(cfg)
    for record in data['records']:
        _validate(record)
    payload = json.dumps(data, ensure_ascii=False)
    if len(data['records']) > 500 or len(payload.encode('utf-8')) > 16 * 1024 * 1024:
        raise TaskRecordError('抖音历史记录已达容量上限，原记录保留')
    if path.exists():
        atomic_write(path.with_suffix('.backup.json'), path.read_bytes())
    atomic_write(path, payload)


def get(cfg, record_id):
    for record in load(cfg)['records']:
        if record['id'] == record_id:
            return copy.deepcopy(record)
    raise TaskRecordError('没有这个抖音任务号，请刷新历史列表')


def listing(cfg):
    from bili2text.douyin_pending import load_pending, summary
    batch = load_pending(cfg)
    result = []
    for record in sorted(load(cfg)['records'], key=lambda item: item['updated_at'], reverse=True):
        status = record['status']
        if batch and batch.get('record_id') == record['id']:
            pending = summary(batch)
            if pending['pending_count']:
                status = 'pending'
            elif pending['failed_count']:
                status = 'done_with_failures'
        count = len(record['inputs']['urls'].splitlines())
        result.append({key: copy.deepcopy(record[key]) for key in ('id', 'platform', 'created_at', 'updated_at', 'config')} | {
            'scope': 'all', 'batch_index': 0, 'item_count': count, 'total_batches': 1,
            'completed_batches': [0] if status == 'done' else [], 'source_label': f'抖音 · {count} 个视频',
            'list_complete': True, 'status': status})
    return result


def save(cfg, body: TaskRecordIn):
    directory = task_artifacts.validate_dir(cfg, body.run_options.artifact_dir)
    body = body.model_copy(update={"run_options": body.run_options.model_copy(update={"artifact_dir": directory})})
    from bili2text.douyin_pending import load_pending, summary
    if body.browser_list or body.scope != 'all' or body.batch_index or body.inputs.bvids:
        raise TaskRecordError('抖音历史只接受单视频链接或分享文本')
    options = body.run_options.model_dump()
    options['platform'] = 'douyin'
    options = RunIn.model_validate(options)
    with project_lock(cfg.state_path):
        data = load(cfg)
        previous = next((record for record in data['records'] if record['id'] == body.id), None)
        if body.id and previous is None:
            raise TaskRecordError('没有这个抖音任务号，请刷新历史列表')
        batch = load_pending(cfg)
        if body.id and batch and batch.get('record_id') == body.id and (summary(batch)['pending_count'] or summary(batch)['failed_count']):
            raise TaskRecordError('该抖音历史仍关联未完成批次，请继续原批次或另存新任务')
        preview = parse_inputs(body.inputs.urls, proxies={'douyin': cfg.douyin_proxy},
                               douyin_access=DouyinAccess(cfg.state_path, cfg.request_sleep))
        if preview['rejected'] or not preview['accepted'] or any(t['platform'] != 'douyin' for t in preview['accepted']):
            raise TaskRecordError('抖音历史包含无效输入，请先预览并修正')
        now = time.time()
        record = {'id': body.id or uuid4().hex, 'platform': 'douyin',
                  'created_at': previous['created_at'] if previous else now, 'updated_at': now,
                  'config': copy.deepcopy(previous['config']) if previous else {key: getattr(cfg, key) for key in _CONFIG_FIELDS},
                  'inputs': {'bvids': '', 'urls': '\n'.join(t['entry_url'] for t in preview['accepted'])},
                  'run_options': {key: getattr(options, key) for key in _OPTIONS}, 'status': 'saved', 'run_id': ''}
        if previous:
            data['records'][data['records'].index(previous)] = record
        else:
            data['records'].append(record)
        _write(cfg, data)
        return copy.deepcopy(record)


def finish(cfg, batch, status, run_id, artifact_dir=None):
    if not batch or not batch.get('record_id'):
        return
    with project_lock(cfg.state_path):
        data = load(cfg)
        record = next((record for record in data['records'] if record['id'] == batch['record_id']), None)
        if record is None:
            raise TaskRecordError('待办关联的抖音历史缺失，原待办已保留')
        if artifact_dir is not None:
            record['run_options']['artifact_dir'] = artifact_dir
        record.update(status=status, run_id=run_id, updated_at=time.time())
        _write(cfg, data)


def delete(cfg, record_id, delete_artifacts):
    with project_lock(cfg.state_path):
        data = load(cfg)
        record = next((row for row in data['records'] if row['id'] == record_id), None)
        if record is None:
            raise TaskRecordError('任务不存在，请刷新历史列表')
        from bili2text.douyin_pending import discard_pending, load_pending, save_pending, summary
        batch = load_pending(cfg)
        removed = task_artifacts.cleanup(restore_config(cfg, record), record_id, delete_artifacts)
        if batch and batch['record_id'] == record_id:
            progress = summary(batch)
            if progress['resumable'] or progress['failed_count']:
                discard_pending(cfg, batch['batch_id'])
            else:
                batch['record_id'] = None
                save_pending(cfg, batch)
        data['records'].remove(record)
        _write(cfg, data)
        return removed
