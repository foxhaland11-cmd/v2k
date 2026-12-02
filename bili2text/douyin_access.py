"""抖音独立请求暂停记录，不共享 B站业务码和凭据。"""
from __future__ import annotations

import json
import math
import re
from email.utils import parsedate_to_datetime
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

from .storage import atomic_write, project_lock


class DouyinBlocked(ValueError):
    def __init__(self, message, snapshot=None):
        super().__init__(message)
        self.snapshot = snapshot


class DouyinAccess:
    def __init__(self, state_path, interval=1.0, *, recheck=False):
        try:
            if type(interval) not in (int, float) or not math.isfinite(interval) or interval < 0:
                raise ValueError
        except (ValueError, OverflowError):
            raise ValueError('抖音请求间隔必须是非负有限数值') from None
        if type(recheck) is not bool:
            raise ValueError('抖音复验开关必须是布尔值')
        self.state_path = Path(state_path)
        self.path = self.state_path.with_name('request-policy.douyin.json')
        self.backup_path = self.path.with_name('request-policy.douyin.backup.json')
        self.interval = max(1.0, float(interval))
        self._lock = threading.Lock()
        self.operation = None
        self.rechecking = recheck

    def snapshot(self):
        return self._read()[0]

    def _read(self):
        try:
            if self.path.is_symlink() or self.backup_path.is_symlink():
                raise DouyinBlocked('抖音请求策略路径无效，已停止请求')
            try:
                size = self.path.stat().st_size
            except FileNotFoundError:
                try:
                    self.backup_path.stat()
                except FileNotFoundError:
                    return ({'version': 1, 'paused': False, 'reason': '', 'retry_at': None, 'operation': None,
                             'last_wall': 0, 'last_monotonic': 0}, None)
                raise DouyinBlocked('抖音请求策略主记录缺失，已停止请求；请检查备份并显式恢复主记录')
            if size > 16384:
                raise ValueError
            payload = self.path.read_bytes()
            value = json.loads(payload.decode('utf-8'))
            if (not isinstance(value, dict) or set(value) != {'version', 'paused', 'reason', 'retry_at', 'operation',
                                                            'last_wall', 'last_monotonic'}
                    or type(value['version']) is not int or value['version'] != 1
                    or type(value['paused']) is not bool or not isinstance(value['reason'], str)
                    or len(value['reason']) > 500
                    or value['retry_at'] is not None and (type(value['retry_at']) not in (int, float)
                        or not math.isfinite(value['retry_at']) or not 0 <= value['retry_at'] < 10**12)):
                raise ValueError
            for name in ('last_wall', 'last_monotonic'):
                if type(value[name]) not in (int, float) or not math.isfinite(value[name]) or value[name] < 0:
                    raise ValueError
            if value['operation'] is not None:
                self._validate_operation(value['operation'])
            return value, payload
        except DouyinBlocked:
            raise
        except (OSError, ValueError, TypeError, OverflowError):
            raise DouyinBlocked('抖音请求策略无法读取或已损坏，已停止请求；请检查原记录及备份后显式恢复') from None

    def _save(self, state):
        _, previous = self._read()
        payload = json.dumps(state, ensure_ascii=False, allow_nan=False)
        try:
            if previous is not None:
                atomic_write(self.backup_path, previous)
            atomic_write(self.path, payload)
        except OSError:
            raise DouyinBlocked('抖音请求策略或备份保存失败，已停止请求；请检查存储后重试') from None

    def check_allowed(self):
        self._allowed(self.snapshot())

    def _allowed(self, state):
        if state['paused'] and not (self.rechecking and self.operation is not None
                                   and self.operation == state['operation'] and (state['retry_at'] or 0) <= time.time()):
            raise DouyinBlocked(state['reason'] or '抖音访问已暂停，请人工检查后复验', state)

    @staticmethod
    def _validate_operation(operation):
        if not isinstance(operation, dict) or set(operation) != {'kind', 'entry_url'} or operation['kind'] not in ('source', 'short', 'collection'):
            raise ValueError('抖音原操作记录无效')
        url = operation['entry_url']
        if not isinstance(url, str) or len(url) > 2048 or any(c in url for c in ('#', '@', '\\')) or (isinstance(url, str) and '?' in url and operation['kind'] != 'collection'):
            raise ValueError('抖音原操作链接无效')
        p = urlsplit(url)
        if operation['kind'] == 'short':
            valid = p.scheme == 'https' and p.netloc == 'v.douyin.com' and re.fullmatch(r'/[A-Za-z0-9_-]{1,64}/?', p.path)
        elif operation['kind'] == 'collection':
            from .douyin_list import parse_source
            try:
                valid = parse_source(url)['url'] == url
            except ValueError:
                valid = False
        else:
            from .inputs import _canonical
            try:
                target = _canonical(url)
                valid = target['platform'] == 'douyin' and target['entry_url'] == url.rstrip('/')
            except ValueError:
                valid = False
        if not valid:
            raise ValueError('抖音原操作链接无效')
        return dict(operation)

    def set_operation(self, kind, entry_url):
        self.operation = self._validate_operation({'kind': kind, 'entry_url': entry_url})

    def before_request(self, url=None):
        with self._lock:
            with project_lock(self.path):
                state = self.snapshot()
                self._allowed(state)
                wall, mono = time.time(), time.monotonic()
                elapsed = mono - state['last_monotonic']
                if state['last_wall'] and abs((wall - state['last_wall']) - elapsed) > 60:
                    elapsed = 0
                delay = max(0, self.interval - elapsed) if state['last_wall'] else 0
                # 先预约跨进程时间槽，等待时释放写锁，让验证/限流可以立即保存暂停。
                state['last_wall'], state['last_monotonic'] = wall + delay, mono + delay
                if not all(math.isfinite(state[name]) for name in ('last_wall', 'last_monotonic')):
                    raise ValueError('抖音请求间隔超出可等待范围')
                self._save(state)
            if delay:
                time.sleep(delay)
            self.check_allowed()
        return time.monotonic()

    def pause(self, reason, retry_after=None):
        if not isinstance(reason, str) or not reason or len(reason) > 500:
            raise ValueError('抖音暂停原因无效')
        delay = 300
        if isinstance(retry_after, str) and retry_after.isascii() and retry_after.isdecimal():
            delay = 86400 if len(retry_after) > 5 else min(86400, int(retry_after))
        elif isinstance(retry_after, str) and len(retry_after) <= 100:
            try:
                delay = parsedate_to_datetime(retry_after).timestamp() - time.time()
            except (ValueError, TypeError, OverflowError):
                pass
        with project_lock(self.path):
            state = self.snapshot()
            state.update(paused=True, reason=reason, retry_at=time.time() + min(86400, max(0, delay)),
                         operation=self.operation)
            self._save(state)
        raise DouyinBlocked(reason, state)

    def cancel_cooldown(self):
        with project_lock(self.path):
            state = self.snapshot()
            if state['paused']:
                state['retry_at'] = 0
                self._save(state)
            return state

    def complete_recheck(self, original):
        with project_lock(self.path):
            state = self.snapshot()
            fields = ('version', 'paused', 'reason', 'retry_at', 'operation')
            if (not self.rechecking or not original['paused'] or self.operation is None
                    or any(state[key] != original[key] for key in fields) or self.operation != original['operation']):
                raise DouyinBlocked('抖音暂停状态已变化，请重新检查')
            state.update(paused=False, reason='', retry_at=None, operation=None)
            self._save(state)
            return state

    def observe(self, url=None, *, status=None, challenge=False, retry_after=None, **unused):
        if challenge or status in (412, 429):
            self.pause('抖音要求验证或限制访问，请在正常平台页面处理后手动复验', retry_after)
