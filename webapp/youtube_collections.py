"""YouTube 来源清单；分页与分类保存，尚不创建转写队列。"""
from __future__ import annotations

import copy
import json
import math
import re
import time
from uuid import uuid4

from bili2text.youtube_collection import initial, parse_source
from bili2text.inputs import media_identity, reject_case_collision
from bili2text.storage import atomic_write, project_lock
from .task_records import TaskRecordError
from .youtube_tasks import _object

_RESULT_FIELDS = {'source', 'source_id', 'title', 'items', 'pages', 'page_limit', 'item_limit',
                  'gaps', 'missing_count', 'listing_complete', 'classification_complete', 'complete',
                  'phase', 'message', 'stopped', 'termination'}
_STATUSES = {'saved', 'running', 'partial', 'done', 'stopped', 'error'}
_MAX_BYTES = 16 * 1024 * 1024
_MAX_RECORDS = 500


def _path(cfg):
    return cfg.state_path.with_name('task-records.youtube-collections.json')


def _id(value):
    return isinstance(value, str) and re.fullmatch('[0-9a-f]{32}', value) is not None


def _snapshot(value):
    if not isinstance(value, dict) or set(value) != _RESULT_FIELDS:
        raise ValueError('清单快照结构无效')
    source = value['source']
    if not isinstance(source, dict) or source != parse_source(source.get('url')):
        raise ValueError('清单来源不一致')
    source_id = value['source_id']
    if not isinstance(source_id, str) or source_id and (
            source['kind'] == 'channel' and not re.fullmatch(r'UC[A-Za-z0-9_-]{22}', source_id)
            or source['kind'] == 'playlist' and source_id != source['key']):
        raise ValueError('清单来源身份无效')
    for key, bound in (('title', 5000), ('message', 4096), ('termination', 256)):
        if not isinstance(value[key], str) or len(value[key]) > bound:
            raise ValueError('清单文字超过边界')
    for key, minimum, maximum in (('pages', 0, 80), ('page_limit', 0, 80), ('item_limit', 0, 5000),
                                  ('gaps', 0, 5000), ('missing_count', 0, 5000)):
        if type(value[key]) is not int or not minimum <= value[key] <= maximum:
            raise ValueError('清单分页或数量无效')
    if value['pages'] > value['page_limit']:
        raise ValueError('清单页数超过预算')
    if value['phase'] not in {'scanning', 'classifying', 'partial', 'done', 'stopped', 'error'}:
        raise ValueError('清单阶段无效')
    if any(type(value[key]) is not bool for key in ('listing_complete', 'classification_complete', 'complete', 'stopped')):
        raise ValueError('清单完整标记无效')
    items = value['items']
    if not isinstance(items, list) or len(items) > 5000 or value['missing_count'] > len(items):
        raise ValueError('清单条目超过边界')
    seen = set()
    for item in items:
        if not isinstance(item, dict) or set(item) != {'id', 'platform', 'video_id', 'source_url', 'title', 'classification', 'reason'}:
            raise ValueError('清单条目结构无效')
        target = media_identity(item['id'])
        if target['platform'] != 'youtube' or any(item[key] != target[key] for key in target) or item['id'] in seen:
            raise ValueError('清单视频身份重复或不一致')
        reject_case_collision(item['id'], seen)
        seen.add(item['id'])
        if (item['classification'] not in {'ordinary', 'excluded', 'unknown'}
                or not isinstance(item['title'], str) or len(item['title']) > 5000
                or not isinstance(item['reason'], str) or len(item['reason']) > 256):
            raise ValueError('清单视频分类无效')
    if value['listing_complete'] and (not source_id or not items or not value['pages'] or value['gaps'] or value['missing_count']):
        raise ValueError('有缺口的清单不能标记列举完整')
    if value['classification_complete'] and (not items or any(item['classification'] == 'unknown' for item in items)):
        raise ValueError('未知条目不能标记分类完整')
    if value['complete'] and (not value['listing_complete'] or not value['classification_complete'] or value['stopped']):
        raise ValueError('未核验清单不能标记完整')
    return value


def _record(record):
    if not isinstance(record, dict) or set(record) != _RESULT_FIELDS | {'id', 'created_at', 'updated_at', 'status', 'run_id'}:
        raise ValueError
    _snapshot(payload(record))
    if not _id(record['id']) or record['status'] not in _STATUSES or not isinstance(record['run_id'], str):
        raise ValueError
    if (record['status'] == 'saved' and record['run_id']) or (record['status'] != 'saved' and not _id(record['run_id'])):
        raise ValueError
    for key in ('created_at', 'updated_at'):
        if type(record[key]) not in (int, float) or not math.isfinite(record[key]) or not 0 < record[key] < 10**12:
            raise ValueError
    if record['updated_at'] < record['created_at'] or record['status'] == 'done' and not record['complete']:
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
        raise TaskRecordError('YouTube 来源清单损坏或不可读，已停止覆盖；请检查 task-records.youtube-collections.json 及备份') from None


def _write(cfg, data):
    _validate(data)
    raw = json.dumps(data, ensure_ascii=False, allow_nan=False)
    if len(raw.encode('utf-8')) > _MAX_BYTES:
        raise TaskRecordError('YouTube 来源清单已达容量上限，原记录保留')
    path = _path(cfg)
    if path.exists():
        atomic_write(path.with_suffix('.backup.json'), path.read_bytes())
    atomic_write(path, raw)


def get(cfg, record_id):
    for record in load(cfg)['records']:
        if record['id'] == record_id:
            return copy.deepcopy(record)
    raise TaskRecordError('没有这个 YouTube 来源清单，请刷新历史列表')


def view(record, active_id=None, *, summary=False):
    result = copy.deepcopy(record)
    if result['status'] == 'running' and result['id'] != active_id:
        result['status'] = 'interrupted'
    result.update(url=result['source']['url'], kind=result['source']['kind'], item_count=len(result['items']),
                  resumable=result['status'] not in {'running', 'done'})
    for kind in ('ordinary', 'excluded', 'unknown'):
        result[kind+'_count'] = sum(item['classification'] == kind for item in result['items'])
    if summary:
        result.pop('items')
    return result


def listing(cfg, active_id=None):
    return [view(record, active_id, summary=True) for record in sorted(load(cfg)['records'], key=lambda row: row['updated_at'], reverse=True)]


def create(cfg, url):
    source = initial(url)
    with project_lock(cfg.state_path):
        data = load(cfg)
        if len(data['records']) >= _MAX_RECORDS:
            raise TaskRecordError('YouTube 来源清单已达 500 条上限，原记录保留')
        now = time.time()
        record = dict(source, id=uuid4().hex, created_at=now, updated_at=now, status='saved', run_id='')
        data['records'].append(record)
        _write(cfg, data)
        return copy.deepcopy(record)


def begin(cfg, record_id, run_id):
    with project_lock(cfg.state_path):
        data = load(cfg)
        record = next((row for row in data['records'] if row['id'] == record_id), None)
        if record is None or record['status'] == 'done':
            raise TaskRecordError('该来源清单不存在或已完整，请新建采集以刷新来源')
        record.update(status='running', run_id=run_id, updated_at=time.time())
        _write(cfg, data)
        return copy.deepcopy(record)


def update(cfg, record_id, run_id, result, *, status='running'):
    _snapshot(result)
    with project_lock(cfg.state_path):
        data = load(cfg)
        record = next((row for row in data['records'] if row['id'] == record_id), None)
        if record is None or record['run_id'] != run_id or record['status'] != 'running':
            raise TaskRecordError('YouTube 来源清单运行归属改变，已保留原记录')
        if record['source'] != result['source'] or record['source_id'] and record['source_id'] != result['source_id']:
            raise TaskRecordError('不能更换已保存清单的来源身份')
        if [item['id'] for item in result['items'][:len(record['items'])]] != [item['id'] for item in record['items']]:
            raise TaskRecordError('不能丢弃或重排已保存清单条目')
        if any(old['classification'] != 'unknown' and old['classification'] != new['classification']
               for old, new in zip(record['items'], result['items'])):
            raise TaskRecordError('不能回退已核验条目分类')
        record.update(copy.deepcopy(result), status=status, updated_at=time.time())
        _write(cfg, data)
        return copy.deepcopy(record)
