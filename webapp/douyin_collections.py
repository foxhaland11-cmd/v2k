"""抖音来源清单与整清单队列；不改变单批待办的 v1 格式。"""
from __future__ import annotations

import copy
from dataclasses import replace
from functools import partial
import json
import math
import re
import threading
import time
from uuid import uuid4

from bili2text import douyin_pending as pending, douyin_runner
from bili2text.douyin_access import DouyinAccess
from bili2text.inputs import _canonical
from bili2text.exporter import artifacts_valid
from bili2text.pending import PendingStateError
from bili2text.pipeline import merge
from bili2text.state import State
from bili2text.storage import atomic_write, project_lock
from . import task_artifacts
from .task_records import TaskRecordError

_MAX_BYTES = 16 * 1024 * 1024
_MAX_ITEMS = 10000
_RESULT_FIELDS = {'url', 'kind', 'source_id', 'items', 'pages', 'complete', 'stopped', 'message', 'cursor'}
_RECORD_FIELDS = _RESULT_FIELDS | {'id', 'created_at', 'updated_at'}
_QUEUE_FIELDS = {'artifact_dir', 'deleting', 'version', 'id', 'collection_id', 'created_at', 'updated_at', 'targets', 'offset', 'batch', 'predecessor_id', 'repair'}


def _identifier(value):
    return isinstance(value, str) and re.fullmatch(r'[0-9a-f]{32}', value) is not None


def _timestamp(value):
    return type(value) in (int, float) and math.isfinite(value) and 0 < value < 10**12


def _path(cfg):
    return cfg.state_path.with_name('task-records.douyin-collections.json')


def _queue_path(cfg):
    return cfg.state_path.with_name('pending-collection.douyin.json')


def _record(record):
    from bili2text.douyin_list import parse_source
    if (not isinstance(record, dict) or set(record) - {'transcription_tasks'} != _RECORD_FIELDS
            | ({'resolved_mix_id'} if record.get('kind') == 'video_mix' else set())):
        raise ValueError('抖音清单结构无效')
    if not _identifier(record['id']) or not all(_timestamp(record[k]) for k in ('created_at', 'updated_at')):
        raise ValueError('抖音清单标识无效')
    tasks = record.get('transcription_tasks', [])
    if not isinstance(tasks, list) or len(tasks) > 500:
        raise ValueError('Invalid transcription history')
    ids = set()
    for task in tasks:
        if (not isinstance(task, dict) or set(task) != {'id', 'artifact_dir', 'out_dir', 'created_at'}
                or not _identifier(task['id']) or task['id'] in ids or not _timestamp(task['created_at'])
                or not isinstance(task['artifact_dir'], str) or len(task['artifact_dir']) > 512
                or not isinstance(task['out_dir'], str)):
            raise ValueError('Invalid transcription history entry')
        ids.add(task['id'])
    source = parse_source(record['url'])
    if any(record[k] != source[k] for k in ('url', 'kind', 'source_id')):
        raise ValueError('抖音清单来源不一致')
    if record['kind'] == 'video_mix':
        bound = record['resolved_mix_id']
        if (bound is None and record['complete'] or bound is not None and (not isinstance(bound, str)
                or re.fullmatch(r'[0-9]{1,32}', bound) is None)):
            raise ValueError('视频入口尚未绑定有效合集，不能确认完整清单')
    if (type(record['pages']) is not int or not 0 <= record['pages'] <= _MAX_ITEMS
            or type(record['complete']) is not bool or type(record['stopped']) is not bool
            or record['complete'] and record['stopped']
            or not isinstance(record['message'], str) or len(record['message']) > 2000):
        raise ValueError('抖音清单进度无效')
    cursor = record['cursor']
    if cursor is not None and not (type(cursor) is int and 0 <= cursor < 10**32
            or isinstance(cursor, str) and re.fullmatch(r'[0-9]{1,32}', cursor)):
        raise ValueError('抖音清单分页位置无效')
    items = record['items']
    if not isinstance(items, list) or len(items) > _MAX_ITEMS:
        raise ValueError('抖音清单超过 10000 条容量')
    seen = set()
    for item in items:
        if not isinstance(item, dict) or set(item) != {'id', 'video_id', 'source_url', 'title', 'author_id', 'published_at'}:
            raise ValueError('抖音清单条目无效')
        target = _canonical(item['source_url'])
        if (target['platform'] != 'douyin' or any(item[k] != target[k] for k in ('id', 'video_id', 'source_url'))
                or item['id'] in seen or not isinstance(item['title'], str) or len(item['title']) > 10000
                or item['author_id'] is not None and (not isinstance(item['author_id'], str)
                    or re.fullmatch(r'[0-9]{1,32}', item['author_id']) is None)
                or item['published_at'] is not None and (type(item['published_at']) is not int
                    or not 0 <= item['published_at'] < 10**12)):
            raise ValueError('抖音清单身份、元数据或顺序无效')
        seen.add(item['id'])
    if record['complete'] and record['pages'] == 0:
        raise ValueError('未读取分页不能标记完整')
    return record


def _records(data):
    if (not isinstance(data, dict) or set(data) != {'version', 'records'} or type(data['version']) is not int
            or data['version'] != 1 or not isinstance(data['records'], list) or len(data['records']) > 500):
        raise ValueError('抖音清单存储结构无效')
    ids = [_record(r)['id'] for r in data['records']]
    if len(ids) != len(set(ids)):
        raise ValueError('抖音清单标识重复')
    return data


def _queue(data):
    if data == {'discarded': True}:
        return None
    if isinstance(data, dict):
        data.setdefault('artifact_dir', '')
        data.setdefault('deleting', False)
        if type(data['deleting']) is not bool:
            raise ValueError('Invalid deletion status')
        if not isinstance(data['artifact_dir'], str) or len(data['artifact_dir']) > 512:
            raise ValueError('Invalid artifact directory')
    if (isinstance(data, dict) and type(data.get('version')) is int and data['version'] == 1
            and set(data) == _QUEUE_FIELDS - {'repair'}):
        data.update(version=2, repair=None)
    if (not isinstance(data, dict) or set(data) != _QUEUE_FIELDS or type(data['version']) is not int
            or data['version'] != 2 or not _identifier(data['id']) or not _identifier(data['collection_id'])
            or not all(_timestamp(data[k]) for k in ('created_at', 'updated_at'))
            or data['predecessor_id'] is not None and not _identifier(data['predecessor_id'])):
        raise ValueError('抖音整清单待办结构无效')
    targets = data['targets']
    if not isinstance(targets, list) or not 1 <= len(targets) <= _MAX_ITEMS:
        raise ValueError('抖音整清单目标数量无效')
    canonical = []
    for start in range(0, len(targets), 100):
        canonical.extend(pending.canonical_targets(targets[start:start + 100]))
    if canonical != targets or len({t['id'] for t in targets}) != len(targets):
        raise ValueError('抖音整清单目标重复或未规范化')
    offset = data['offset']
    if type(offset) is not int or not 0 <= offset < len(targets) or offset % 100:
        raise ValueError('抖音整清单批次位置无效')
    batch = pending.validate_batch(data['batch'])
    if batch['targets'] != targets[offset:offset + 100] or batch['record_id'] is not None:
        raise ValueError('抖音整清单批次关联无效')
    if batch['batch_id'] == data['predecessor_id']:
        raise ValueError('抖音整清单批次交接无效')
    repair = data['repair']
    if repair is not None:
        if (not isinstance(repair, dict) or set(repair) != {'batch', 'remaining', 'predecessor_id', 'restoring'}
                or not _identifier(repair['predecessor_id']) or type(repair['restoring']) is not bool):
            raise ValueError('抖音缺件修复记录无效')
        repairing = pending.validate_batch(repair['batch'])
        if (repairing['settings'] != batch['settings'] or repairing['force'] or repairing['record_id'] is not None
                or repairing['batch_id'] in (batch['batch_id'], repair['predecessor_id'])):
            raise ValueError('抖音缺件修复批次无效')
        remaining = repair['remaining']
        if not isinstance(remaining, list) or len(remaining) > _MAX_ITEMS:
            raise ValueError('抖音缺件修复范围无效')
        allowed = {t['id']: t for t in targets[:offset] + [t for t in batch['targets']
                    if t['id'] in batch['finished'] and t['id'] not in batch['failed']]}
        repair_targets = repairing['targets'] + remaining
        if (any(not isinstance(t, dict) or t.get('id') not in allowed or t != allowed[t['id']] for t in repair_targets)
                or len({t['id'] for t in repair_targets}) != len(repair_targets)
                or repair['restoring'] and (remaining or not _done(repairing))):
            raise ValueError('抖音缺件修复目标不属于已完成范围')
    return data


def _read(path, validate, default, error):
    backup = path.with_suffix('.backup.json')
    try:
        if path.is_symlink() or backup.is_symlink():
            raise ValueError
        if not path.exists():
            if backup.exists():
                raise ValueError
            return copy.deepcopy(default)
        if path.stat().st_size > _MAX_BYTES:
            raise ValueError
        return validate(json.loads(path.read_text(encoding='utf-8')))
    except (ValueError, TypeError, KeyError, OSError, OverflowError):
        raise error('抖音清单或整清单待办损坏或不可读，已停止覆盖；请核对原文件及备份') from None


def _write(path, value, validate, default, error):
    try:
        validate(value)
        payload = json.dumps(value, ensure_ascii=False, allow_nan=False)
        if len(payload.encode('utf-8')) > _MAX_BYTES:
            raise ValueError
        _read(path, validate, default, error)
        if path.exists():
            atomic_write(path.with_suffix('.backup.json'), path.read_bytes())
        atomic_write(path, payload)
    except (ValueError, TypeError, OSError, OverflowError):
        raise error('抖音清单或整清单待办保存失败或容量超限；上次进度与备份已保留') from None


def _load(cfg):
    return _read(_path(cfg), _records, {'version': 1, 'records': []}, TaskRecordError)


def create(cfg, url):
    from bili2text.douyin_list import parse_source
    source = parse_source(url)
    with project_lock(cfg.state_path):
        data = _load(cfg)
        now = time.time()
        record = dict(source, id=uuid4().hex, created_at=now, updated_at=now, items=[], pages=0,
                      complete=False, stopped=False, message='准备读取抖音清单', cursor='0')
        if source['kind'] == 'video_mix':
            record['resolved_mix_id'] = None
        data['records'].append(record)
        _write(_path(cfg), data, _records, {'version': 1, 'records': []}, TaskRecordError)
        return copy.deepcopy(record)


def update(cfg, record_id, result):
    if (not isinstance(result, dict) or set(result) != _RESULT_FIELDS
            | ({'resolved_mix_id'} if result.get('kind') == 'video_mix' else set())):
        raise TaskRecordError('抖音采集结果结构无效')
    with project_lock(cfg.state_path):
        data = _load(cfg)
        record = next((r for r in data['records'] if r['id'] == record_id), None)
        if record is None:
            raise TaskRecordError('抖音来源清单不存在')
        if any(record[k] != result[k] for k in ('url', 'kind', 'source_id')):
            raise TaskRecordError('不能更换已有抖音清单的来源')
        if (record['kind'] == 'video_mix' and record['resolved_mix_id'] is not None
                and result['resolved_mix_id'] != record['resolved_mix_id']):
            raise TaskRecordError('视频入口绑定的合集已变化，请新建采集；旧清单保留')
        record.update(copy.deepcopy(result), updated_at=time.time())
        _write(_path(cfg), data, _records, {'version': 1, 'records': []}, TaskRecordError)
        return copy.deepcopy(record)


def get(cfg, record_id):
    if not _identifier(record_id):
        raise TaskRecordError('抖音清单编号无效')
    for record in _load(cfg)['records']:
        if record['id'] == record_id:
            return copy.deepcopy(record)
    raise TaskRecordError('抖音来源清单不存在')


def with_transcription_tasks(cfg, record):
    queue = load_queue(cfg)
    tasks = list(record.get('transcription_tasks', []))
    if queue and queue['collection_id'] == record['id']:
        tasks = [task for task in tasks if task['id'] != queue['id']]
        tasks.append({key: queue[key] for key in ('id', 'artifact_dir', 'created_at')}
                     | {'out_dir': queue['batch']['settings']['out_dir']})
    return dict(record, transcription_tasks=tasks)


def listing(cfg):
    return [{k: copy.deepcopy(r[k]) for k in ('id', 'url', 'kind', 'source_id', 'pages', 'complete',
                'stopped', 'message', 'created_at', 'updated_at')} | {'item_count': len(r['items'])}
            for r in sorted(_load(cfg)['records'], key=lambda r: r['updated_at'], reverse=True)]


def latest(cfg):
    records = _load(cfg)['records']
    return copy.deepcopy(max(records, key=lambda r: r['updated_at'])) if records else None


def load_queue(cfg):
    return _read(_queue_path(cfg), _queue, None, PendingStateError)


def _save_queue(cfg, queue):
    queue['updated_at'] = time.time()
    _write(_queue_path(cfg), queue, _queue, None, PendingStateError)


def _done(batch):
    return len(batch['finished']) == len(batch['targets']) and not batch['failed']


def _queue_done(queue):
    return (queue['repair'] is None and queue['offset'] + len(queue['batch']['targets']) == len(queue['targets'])
            and _done(queue['batch']))


def _current(cfg, queue):
    repair = queue['repair']
    stored = repair['batch'] if repair else queue['batch']
    actual = pending.load_pending(cfg)
    if queue['deleting']:
        return copy.deepcopy(stored)
    if actual and actual['batch_id'] == stored['batch_id']:
        if any(actual[k] != stored[k] for k in ('settings', 'force', 'targets', 'record_id')):
            raise PendingStateError('抖音当前批次与整清单快照不一致，原待办保留')
        return actual
    if repair:
        if actual == queue['batch'] or (actual and actual['batch_id'] == repair['predecessor_id'] and _done(actual)):
            return copy.deepcopy(stored)
    elif _queue_done(queue):
        return copy.deepcopy(stored)
    elif ((actual is None and queue['predecessor_id'] is None)
            or actual and actual['batch_id'] == queue['predecessor_id'] and _done(actual)):
        return copy.deepcopy(stored)
    raise PendingStateError('抖音整清单待办与当前批次不一致，请核对后恢复；不会覆盖现有批次')


def queue_summary(cfg):
    queue = load_queue(cfg)
    if queue is None:
        return None
    try:
        current = _current(cfg, queue)
    except PendingStateError:
        # GET 不持有项目写锁，批次交接可能恰好发生在两次原子读取之间。
        newer = load_queue(cfg)
        if newer is None or newer == queue:
            raise
        queue = newer
        current = _current(cfg, queue)
    main = queue['batch'] if queue['repair'] else current
    remaining = [t['id'] for t in queue['targets'][queue['offset']:] if t['id'] not in main['finished']]
    failed = list(main['failed'])
    if queue['repair']:
        remaining = ([t['id'] for t in current['targets'] if t['id'] not in current['finished']]
                     + [t['id'] for t in queue['repair']['remaining']] + remaining)
        failed += current['failed']
    actionable = (main if queue['repair'] and _done(current) and not queue['repair']['remaining'] else current)
    total = len(queue['targets'])
    settling = bool(queue['repair'] and _done(current) and not queue['repair']['remaining']
                    or not queue['repair'] and not remaining and not failed and queue['batch'] != current)
    return {'collection_id': queue['collection_id'], 'id': queue['id'], 'artifact_dir': queue['artifact_dir'], 'total': total, 'processed': total - len(remaining),
            'repairing': queue['repair'] is not None, 'failed_count': len(failed), 'active_failed_count': len(actionable['failed']), 'status': 'done_with_failures' if failed else 'pending' if remaining or settling else 'done',
            'pending_count': len(remaining), 'resumable': bool(remaining or settling),
            'has_unfinished': bool(remaining or failed or settling or queue['deleting']), 'settling': settling,
            'pending_items': remaining, 'failed_ids': failed,
            'batch_id': current['batch_id'], 'record_id': None, 'list_incomplete': False, 'scope_exhausted': False,
            'scan_limit': None, 'mid': 0}


def has_unfinished(cfg):
    summary = queue_summary(cfg)
    return bool(summary and summary['has_unfinished'])


def begin_queue(cfg, record_id, force=False, artifact_dir=""):
    with project_lock(cfg.state_path):
        DouyinAccess(cfg.state_path, cfg.request_sleep).check_allowed()
        previous = pending.load_pending(cfg)
        if has_unfinished(cfg) or previous and not _done(previous):
            raise PendingStateError('已有未结束的抖音任务，请先继续或重试失败项')
        record = get(cfg, record_id)
        if not record['complete'] or not record['items']:
            raise TaskRecordError('只有已确认完整且非空的抖音清单可以启动整批转写')
        directory = task_artifacts.validate_dir(cfg, artifact_dir)
        targets = [_canonical(item['source_url']) for item in record['items']]
        archive = load_queue(cfg)
        if archive:
            data = _load(cfg)
            source = next(row for row in data['records'] if row['id'] == archive['collection_id'])
            tasks = source.setdefault('transcription_tasks', [])
            if not any(task['id'] == archive['id'] for task in tasks):
                tasks.append({key: archive[key] for key in ('id', 'artifact_dir', 'created_at')}
                             | {'out_dir': archive['batch']['settings']['out_dir']})
                _write(_path(cfg), data, _records, {'version': 1, 'records': []}, TaskRecordError)
        now = time.time()
        queue = {'artifact_dir': directory, 'version': 2, 'id': uuid4().hex, 'collection_id': record_id, 'created_at': now, 'updated_at': now,
                 'targets': targets, 'offset': 0, 'batch': pending.new_batch(cfg, targets[:100], force=force),
                 'predecessor_id': previous['batch_id'] if previous else None, 'repair': None}
        # 先保存稳定批次意图；崩溃后只补写这一批，不另建 ID 或覆盖其他未完成批次。
        _save_queue(cfg, queue)
        pending.save_pending(cfg, queue['batch'])
        return copy.deepcopy(queue)


def _install(cfg, queue):
    batch = _current(cfg, queue)
    actual = pending.load_pending(cfg)
    if actual is None or actual['batch_id'] != batch['batch_id']:
        if _queue_done(queue):
            raise PendingStateError('该抖音整清单已完成，请重新启动清单任务')
        pending.save_pending(cfg, batch)
    return batch


def _invalid_completed(cfg, queue, include_current=False):
    completed = State(cfg.state_path).completed()
    targets = queue['targets'][:queue['offset']]
    if include_current:
        targets += [t for t in queue['batch']['targets'] if t['id'] in queue['batch']['finished']
                    and t['id'] not in queue['batch']['failed']]
    return [t for t in targets if t['id'] not in completed
            or completed[t['id']].get('publication_pending') or completed[t['id']].get('needs_reprocess')
            or not artifacts_valid(cfg.transcript_dir, t['id'])]


def _begin_repair(cfg, queue, targets):
    queue['repair'] = {'batch': pending.new_batch(cfg, targets[:100]), 'remaining': targets[100:],
                       'predecessor_id': queue['batch']['batch_id'], 'restoring': False}
    _save_queue(cfg, queue)


def _restore_main(cfg, queue):
    repair = queue['repair']
    if not _done(repair['batch']) or repair['remaining']:
        raise PendingStateError('缺件修复尚未完成，不能恢复原批次')
    repair['restoring'] = True
    _save_queue(cfg, queue)
    actual = pending.load_pending(cfg)
    if actual and actual['batch_id'] == repair['batch']['batch_id'] and _done(actual):
        pending.save_pending(cfg, queue['batch'])
    elif actual != queue['batch']:
        raise PendingStateError('缺件修复与原批次不一致，两个快照均已保留')
    queue['repair'] = None
    _save_queue(cfg, queue)


def run_queue(cfg, *, resume=False, retry=False, stop_event=None, on_event=None, run_id=None):
    if resume and retry:
        raise ValueError('继续清单与失败重试必须分别执行')
    stop = stop_event or threading.Event()
    result = {'counts': {'success': 0, 'failed': 0, 'skipped': 0, 'scanned': 0}, 'failed_items': [],
              'timings': {}, 'completed': 0, 'stopped': False, 'paused': False, 'pause': None, 'message': ''}
    with project_lock(cfg.state_path):
        queue = load_queue(cfg)
        if queue is None:
            raise PendingStateError('没有可恢复的抖音整清单任务')
        if queue['deleting']:
            raise PendingStateError('请先完成整批转写任务的删除')
        if queue['repair']:
            repair_batch = _current(cfg, queue)
            if queue['repair']['restoring'] or _done(repair_batch) and not queue['repair']['remaining']:
                queue['repair']['batch'] = repair_batch
                _restore_main(cfg, queue)
        batch = _current(cfg, queue)
        if retry and not batch['failed']:
            raise PendingStateError('当前抖音整清单批次没有失败项')
        batch = _install(cfg, queue)
        run_cfg = pending.restore_config(cfg, queue['batch'])
        if not retry and queue['repair'] is None:
            queue['batch'] = batch
            damaged = _invalid_completed(run_cfg, queue)
            if damaged:
                _begin_repair(run_cfg, queue, damaged)
        while True:
            if stop.is_set():
                result['stopped'] = True
                break
            batch = _install(cfg, queue)
            repair = queue['repair']
            if repair and _done(batch):
                repair['batch'] = batch
                if repair['remaining']:
                    if retry:
                        break
                    repair.update(batch=pending.new_batch(run_cfg, repair['remaining'][:100]),
                                  predecessor_id=batch['batch_id'], remaining=repair['remaining'][100:])
                    _save_queue(cfg, queue)
                    continue
                _restore_main(cfg, queue)
                if retry:
                    break
                continue
            base_counts, base_timings = result['counts'].copy(), result['timings'].copy()
            def emit(event):
                if on_event:
                    if event['type'] == 'progress':
                        event = dict(event, counts={k: base_counts[k] + event['counts'].get(k, 0) for k in base_counts},
                                     timings={k: base_timings.get(k, 0) + event['timings'].get(k, 0)
                                              for k in base_timings.keys() | event['timings'].keys()})
                    on_event(event)
            export_options = {}
            if queue['artifact_dir']:
                export_options['artifact_export'] = partial(task_artifacts.export_media,
                                                            run_cfg, queue['artifact_dir'], queue['id'])
            part = douyin_runner.run(run_cfg, batch=None if retry else batch, retry=retry,
                                      stop_event=stop, on_event=emit, run_id=run_id, **export_options)
            for key in result['counts']:
                result['counts'][key] += part['counts'][key]
            for key, value in part['timings'].items():
                result['timings'][key] = result['timings'].get(key, 0) + value
            for key in ('failed_items', 'completed', 'stopped', 'paused', 'pause', 'message'):
                result[key] = part.get(key, result[key])
            batch = _current(cfg, queue)
            if repair:
                repair['batch'] = batch
            else:
                queue['batch'] = batch
            _save_queue(cfg, queue)
            if part.get('stopped') or part.get('paused') or part.get('error') or not _done(batch):
                break
            if repair:
                continue
            offset = queue['offset'] + len(batch['targets'])
            if offset == len(queue['targets']):
                damaged = _invalid_completed(run_cfg, queue, include_current=True)
                if damaged:
                    _begin_repair(run_cfg, queue, damaged)
                    if not retry:
                        continue
                break
            if retry:
                break
            queue.update(offset=offset, predecessor_id=batch['batch_id'],
                         batch=pending.new_batch(run_cfg, queue['targets'][offset:offset + 100], force=batch['force']))
            _save_queue(cfg, queue)
        progress = queue_summary(cfg)
        result.update(progress)
        result['pending_summary'] = progress
        if progress['status'] == 'done':
            merge(replace(run_cfg, out_dir=run_cfg.out_dir + '/douyin'), State(run_cfg.state_path), 'douyin',
                  keys=[target['id'] for target in queue['targets']])
        elif progress['failed_count'] and not result['message']:
            result['message'] = '本批存在失败项；请先仅重试失败项，再继续后续视频。'
        return result


def delete_task(cfg, collection_id, delete_artifacts, task_id=None):
    with project_lock(cfg.state_path):
        queue = load_queue(cfg)
        data = _load(cfg)
        source = next((row for row in data['records'] if row['id'] == collection_id), None)
        tasks = source.get('transcription_tasks', []) if source else []
        current = queue and queue['collection_id'] == collection_id and task_id in (None, queue['id'])
        if not current:
            task = next((row for row in reversed(tasks) if task_id in (None, row['id'])), None)
            if task is None:
                raise TaskRecordError('没有关联的抖音整批转写任务')
            removed = task_artifacts.cleanup(replace(cfg, out_dir=task['out_dir']), task['id'], delete_artifacts)
            tasks.remove(task)
            _write(_path(cfg), data, _records, {'version': 1, 'records': []}, TaskRecordError)
            return removed
        _current(cfg, queue)
        removed = task_artifacts.cleanup(pending.restore_config(cfg, queue['batch']), queue['id'], delete_artifacts)
        actual = pending.load_pending(cfg)
        linked = {queue['batch']['batch_id']}
        if queue['repair']:
            linked.add(queue['repair']['batch']['batch_id'])
        if actual and actual['batch_id'] in linked and not _done(actual):
            queue['deleting'] = True
            _save_queue(cfg, queue)
            pending.discard_pending(cfg, actual['batch_id'])
        archive = next((row for row in tasks if row['id'] == queue['id']), None)
        if archive:
            tasks.remove(archive)
            _write(_path(cfg), data, _records, {'version': 1, 'records': []}, TaskRecordError)
        _write(_queue_path(cfg), {'discarded': True}, _queue, None, PendingStateError)
        return removed
