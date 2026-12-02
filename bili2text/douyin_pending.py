"""抖音最近批次；独立文件、完整目标快照，不恢复后台线程。"""
from __future__ import annotations

import copy
import json
import re
import threading
from uuid import uuid4

from .config import Config
from .douyin_access import DouyinAccess
from .inputs import _canonical, media_identity
from .pending import PendingStateError
from .storage import atomic_write, project_lock

_SETTINGS = ('prefer_subtitle', 'asr_model', 'device', 'compute_type', 'language',
             'initial_prompt', 'hf_endpoint', 'model_source', 'model_dir', 'data_dir', 'out_dir')
_FIELDS = {'version', 'batch_id', 'settings', 'force', 'targets', 'finished', 'failed', 'record_id'}
_io = threading.Lock()


def canonical_targets(targets):
    if not isinstance(targets, list) or not 1 <= len(targets) <= 100:
        raise ValueError('抖音批次需要 1 到 100 个已解析视频')
    result, seen = [], set()
    for target in targets:
        if not isinstance(target, dict):
            raise ValueError('抖音视频目标格式无效')
        identity = media_identity(target.get('id'))
        if identity['platform'] != 'douyin':
            raise ValueError('抖音批次不能包含其他平台')
        canonical = _canonical(target.get('entry_url') or identity['source_url'])
        if canonical['id'] != identity['id'] or any(k not in canonical or v != canonical[k] for k, v in target.items()):
            raise ValueError('抖音入口与身份不一致或包含未允许的字段')
        if canonical['id'] not in seen:
            result.append(canonical)
            seen.add(canonical['id'])
    return result


def validate_batch(batch):
    if not isinstance(batch, dict) or set(batch) != _FIELDS or type(batch['version']) is not int or batch['version'] != 1:
        raise ValueError('抖音待办结构无效')
    if not isinstance(batch['batch_id'], str) or not re.fullmatch(r'[0-9a-f]{32}', batch['batch_id']):
        raise ValueError('抖音待办标识无效')
    if batch['record_id'] is not None and (not isinstance(batch['record_id'], str) or not re.fullmatch(r'[0-9a-f]{32}', batch['record_id'])):
        raise ValueError('抖音历史关联无效')
    settings = batch['settings']
    if not isinstance(settings, dict) or set(settings) != set(_SETTINGS) or type(batch['force']) is not bool:
        raise ValueError('抖音待办设置无效')
    for name, value in settings.items():
        if name == 'prefer_subtitle':
            if type(value) is not bool:
                raise ValueError('抖音字幕设置无效')
        elif not isinstance(value, str) or len(value) > 16384:
            raise ValueError('抖音待办文本设置无效')
    Config(**settings)
    targets = canonical_targets(batch['targets'])
    if targets != batch['targets']:
        raise ValueError('抖音待办目标重复或未规范化')
    ids = {target['id'] for target in targets}
    for name in ('finished', 'failed'):
        values = batch[name]
        if (not isinstance(values, list) or len(values) > 100 or any(not isinstance(key, str) for key in values)
                or len(set(values)) != len(values) or not set(values) <= ids):
            raise ValueError('抖音待办进度无效')
    if not set(batch['failed']) <= set(batch['finished']):
        raise ValueError('抖音失败项不属于已处理范围')
    return batch


def _path(cfg):
    return cfg.state_path.with_name('pending-batch.douyin.json')


def _read(path):
    backup = path.with_name('pending-batch.douyin.backup.json')
    if path.is_symlink() or backup.is_symlink():
        raise PendingStateError('抖音待办及备份不能是符号链接')
    try:
        size = path.stat().st_size
    except FileNotFoundError:
        try:
            backup.stat()
        except FileNotFoundError:
            return None
        raise PendingStateError('抖音待办缺失但备份存在，请先显式恢复 pending-batch.douyin.backup.json')
    try:
        if size > 2 * 1024 * 1024:
            raise ValueError('文件过大')
        data = json.loads(path.read_text(encoding='utf-8'))
        return None if data == {'discarded': True} else validate_batch(data)
    except (ValueError, TypeError, UnicodeError) as exc:
        raise PendingStateError('抖音待办损坏，原文件与备份已保留，请核对后恢复') from exc


def load_pending(cfg):
    try:
        with _io:
            return _read(_path(cfg))
    except OSError as exc:
        raise PendingStateError('无法读取抖音待办，请检查文件占用和权限') from exc


def save_pending(cfg, batch):
    validate_batch(batch)
    text = json.dumps(batch, ensure_ascii=False, indent=2, allow_nan=False)
    if len(text.encode('utf-8')) > 2 * 1024 * 1024:
        raise PendingStateError('抖音待办文件超过大小限制')
    previous = None
    try:
        with project_lock(cfg.state_path), _io:
            path = _path(cfg)
            previous = _read(path)
            if previous is not None:
                atomic_write(path.with_name('pending-batch.douyin.backup.json'), path.read_bytes())
            atomic_write(path, text)
    except OSError as exc:
        raise PendingStateError('抖音待办保存失败；已保留上次进度，请检查磁盘和权限',
                                committed_batch=previous if previous and previous['batch_id'] == batch['batch_id'] else None) from exc


def discard_pending(cfg, batch_id):
    with project_lock(cfg.state_path), _io:
        path = _path(cfg)
        current = _read(path)
        if current and current['batch_id'] == batch_id:
            atomic_write(path.with_name('pending-batch.douyin.backup.json'), path.read_bytes())
            atomic_write(path, '{"discarded":true}')


def new_batch(cfg, targets, force=False, record_id=None):
    return validate_batch({'version': 1, 'batch_id': uuid4().hex,
        'settings': {name: getattr(cfg, name) for name in _SETTINGS}, 'force': force,
        'targets': canonical_targets(targets), 'finished': [], 'failed': [], 'record_id': record_id})


def prepare_batch(cfg, targets, force=False, record_id=None):
    with project_lock(cfg.state_path):
        DouyinAccess(cfg.state_path, cfg.request_sleep).check_allowed()
        previous = load_pending(cfg)
        if previous and (summary(previous)['pending_count'] or previous['failed']):
            raise PendingStateError('已有未结束的抖音批次，请继续待办或仅重试失败项')
        batch = new_batch(cfg, targets, force, record_id)
        save_pending(cfg, batch)
        return batch


def restore_config(cfg, batch):
    restored = copy.deepcopy(cfg)
    for name, value in validate_batch(batch)['settings'].items():
        setattr(restored, name, value)
    restored.__post_init__()
    return restored


def summary(batch):
    remaining = [] if batch is None else [target['id'] for target in batch['targets'] if target['id'] not in batch['finished']]
    return {'pending_count': len(remaining), 'pending_items': remaining,
        'failed_count': len(batch['failed']) if batch else 0, 'resumable': bool(remaining),
        'list_incomplete': False, 'scope_exhausted': False, 'scan_limit': None, 'mid': 0,
        'batch_id': batch['batch_id'] if batch else '', 'record_id': batch['record_id'] if batch else None}


def pending_summary(cfg):
    return summary(load_pending(cfg))
