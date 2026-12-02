"""小鹅通目录检查点；与单课转写历史和 State 独立。"""
from __future__ import annotations

import copy
import json
import math
import re
import time
from uuid import uuid4

from bili2text.xiaoetong_collection import begin_scan, initial, parse_source, summary as summarize, validate_snapshot
from bili2text.storage import atomic_write, project_lock
from .task_records import TaskRecordError
from .youtube_tasks import _object

_RESULT_FIELDS = {'source', 'title', 'items', 'order', 'previous_items', 'previous_order', 'pages',
                  'total', 'listing_complete', 'stopped', 'termination', 'message'}
_META_FIELDS = {'id', 'created_at', 'updated_at', 'status', 'run_id', 'browser'}
_STATUSES = {'saved', 'running', 'partial', 'done', 'stopped', 'error'}
_MAX_BYTES = 16 * 1024 * 1024
_MAX_RECORDS = 500


def _path(cfg):
    return cfg.state_path.with_name('task-records.xiaoetong-collections.json')


def _id(value):
    return isinstance(value, str) and re.fullmatch('[0-9a-f]{32}', value) is not None


def _record(record):
    if not isinstance(record, dict) or set(record) != _RESULT_FIELDS | _META_FIELDS:
        raise ValueError
    validate_snapshot(payload(record))
    if not _id(record['id']) or record['status'] not in _STATUSES or not isinstance(record['run_id'], str):
        raise ValueError
    if (record['status'] == 'saved' and record['run_id']) or (record['status'] != 'saved' and not _id(record['run_id'])):
        raise ValueError
    if not isinstance(record['browser'], str) or not re.fullmatch('[A-Za-z0-9][A-Za-z0-9_-]{0,79}', record['browser']):
        raise ValueError
    for key in ('created_at', 'updated_at'):
        if type(record[key]) not in (int, float) or not math.isfinite(record[key]) or not 0 < record[key] < 10**12:
            raise ValueError
    if record['updated_at'] < record['created_at'] or record['status'] == 'done' and not record['listing_complete']:
        raise ValueError
    if record['status'] == 'stopped' and not record['stopped']:
        raise ValueError
    return record


def payload(record):
    return {key: copy.deepcopy(record[key]) for key in _RESULT_FIELDS}


def _validate(data):
    if (not isinstance(data, dict) or set(data) != {'version', 'records'} or type(data['version']) is not int
            or data['version'] != 1 or not isinstance(data['records'], list) or len(data['records']) > _MAX_RECORDS):
        raise ValueError
    ids = [_record(record)['id'] for record in data['records']]
    if len(ids) != len(set(ids)):
        raise ValueError
    return data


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
        return _validate(json.loads(path.read_text(encoding='utf-8'), object_pairs_hook=_object))
    except (ValueError, TypeError, KeyError, OSError, OverflowError):
        raise TaskRecordError('小鹅通目录清单损坏或不可读，已停止覆盖；请检查 task-records.xiaoetong-collections.json 及备份') from None


def _write(cfg, data):
    _validate(data)
    raw = json.dumps(data, ensure_ascii=False, allow_nan=False)
    if len(raw.encode('utf-8')) > _MAX_BYTES:
        raise TaskRecordError('小鹅通目录清单已达容量上限，原记录保留')
    path = _path(cfg)
    if path.exists():
        atomic_write(path.with_suffix('.backup.json'), path.read_bytes())
    atomic_write(path, raw)


def get(cfg, record_id):
    for record in load(cfg)['records']:
        if record['id'] == record_id:
            return copy.deepcopy(record)
    raise TaskRecordError('没有这个小鹅通目录清单，请刷新历史列表')


def view(record, active_id=None, *, summary=False):
    result = ({key: copy.deepcopy(value) for key, value in record.items()
               if key not in {'items', 'order', 'previous_items', 'previous_order'}} if summary else copy.deepcopy(record))
    result.update(summarize(payload(record)))
    if result['status'] == 'running' and result['id'] != active_id:
        result['status'] = 'interrupted'
    result.update(url=record['source']['url'], kind=record['source']['kind'], resumable=result['status'] != 'running')
    return result


def listing(cfg, active_id=None):
    return [view(record, active_id, summary=True) for record in sorted(load(cfg)['records'], key=lambda row: row['updated_at'], reverse=True)]


def create(cfg, url, browser):
    source = initial(url)
    with project_lock(cfg.state_path):
        data = load(cfg)
        if len(data['records']) >= _MAX_RECORDS:
            raise TaskRecordError('小鹅通目录清单已达 500 条上限，原记录保留')
        now = time.time()
        record = dict(source, id=uuid4().hex, created_at=now, updated_at=now, status='saved', run_id='', browser=browser)
        data['records'].append(record)
        _write(cfg, data)
        return copy.deepcopy(record)


def begin(cfg, record_id, run_id, *, browser=None):
    with project_lock(cfg.state_path):
        data = load(cfg)
        record = next((row for row in data['records'] if row['id'] == record_id), None)
        if record is None:
            raise TaskRecordError('该小鹅通目录清单不存在，请刷新历史列表')
        record.update(begin_scan(payload(record)), status='running', run_id=run_id, updated_at=time.time())
        if browser is not None:
            record['browser'] = browser
        _write(cfg, data)
        return copy.deepcopy(record)


def update(cfg, record_id, run_id, result, *, status='running'):
    validate_snapshot(result)
    with project_lock(cfg.state_path):
        data = load(cfg)
        record = next((row for row in data['records'] if row['id'] == record_id), None)
        if record is None or record['run_id'] != run_id or record['status'] != 'running':
            raise TaskRecordError('小鹅通目录清单运行归属改变，已保留原记录')
        if record['source'] != result['source']:
            raise TaskRecordError('不能更换已保存清单的来源身份')
        if not {item['id'] for item in record['items']} <= {item['id'] for item in result['items']}:
            raise TaskRecordError('不能丢弃已保存的目录条目')
        if any(record[key] != result[key] for key in ('previous_items', 'previous_order')):
            raise TaskRecordError('不能改写本轮目录核对的上轮基线')
        record.update(copy.deepcopy(result), status=status, updated_at=time.time())
        _write(cfg, data)
        return copy.deepcopy(record)
