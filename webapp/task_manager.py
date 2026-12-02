"""单任务后台线程、有界广播历史及独立 SSE 游标。"""
from __future__ import annotations

import contextlib
import copy
from functools import partial
import io
import sys
import threading
import time
from collections import deque
from uuid import uuid4

from bili2text import pipeline
from bili2text.browser_list import BrowserListStopped, browser_list_url, collect_browser_list
from bili2text.config import Config, SECRET_FIELDS
from bili2text.douyin_access import DouyinAccess, DouyinBlocked
from bili2text import douyin_pending, douyin_runner, youtube_runner, xiaoetong_runner
from bili2text.youtube_collection import collect as collect_youtube_collection
from bili2text.xiaoetong_collection import collect as collect_xiaoetong_collection
from bili2text.douyin_source import recheck_source
from bili2text.douyin_list import collect_douyin_list, recheck_collection
from bili2text.governance import RequestBlocked, RequestGovernor
from bili2text.pending import PendingStateError, load_pending, restore_config as restore_pending_config, summary as pending_summary
from bili2text.state import State
from bili2text.storage import StateBusyError, project_lock
from bili2text.xiaoetong_browser import BrowserError
from . import task_artifacts
from . import task_records, douyin_records, douyin_collections, youtube_tasks, youtube_collections, youtube_queue, xiaoetong_tasks, xiaoetong_collections, xiaoetong_queue

_QUEUE_LIMIT = 3000


class _QueueSink(io.TextIOBase):
    """只转发，不再累计 StringIO 或等待浏览器消费。"""

    def __init__(self, emit, cfg: Config | None = None, stream=None):
        self.emit = emit
        self.cfg = cfg
        self.stream = stream if stream is not None else sys.stdout
        self._owner = threading.current_thread()

    @property
    def encoding(self):
        return "utf-8"

    def write(self, text: str) -> int:
        if threading.current_thread() is not self._owner:
            return self.stream.write(text)
        length = len(text)
        if self.cfg:
            text = pipeline.redact(text, self.cfg)
        for start in range(0, len(text), 4096):
            self.emit({"type": "log", "text": text[start:start + 4096]})
        return length

    def flush(self) -> None:
        if threading.current_thread() is not self._owner:
            self.stream.flush()


class TaskManager:
    def __init__(self):
        self._lock = threading.RLock()
        self._condition = threading.Condition(self._lock)
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._events: deque = deque(maxlen=_QUEUE_LIMIT)
        self._event_id = 0
        self._first_event_id = 1
        self._last_cfg: Config | None = None
        self._last_params: dict = {}
        self.run_id = ""
        self.status = "idle"
        self.completed = 0
        self.message = ""
        self.stage = ""
        self.current_video = ""
        self.current_part = self.part_total = self.part_title = None
        self.whole_season_total = None
        self.wait_seconds = self.wait_until = None
        self.counts = {"success": 0, "failed": 0, "skipped": 0, "scanned": 0}
        self.failed_items: list[dict] = []
        self.timings: dict = {}
        self.started_at: float | None = None
        self.pending = pending_summary(None)
        self.pause = None
        self.browser_list = None
        self.douyin_collection = None
        self.xiaoetong_access = None
        self.xiaoetong_metadata = None

    @property
    def running(self) -> bool:
        with self._lock:
            return self.status in ("running", "stopping")

    @contextlib.contextmanager
    def idle_guard(self, state_path):
        with self._lock:
            if self.running:
                raise StateBusyError("任务运行中，请停止并等待结束后操作")
            with project_lock(state_path):
                yield

    def forget_record(self, record_id):
        if (self.browser_list or {}).get('record_id') == record_id:
            self.browser_list = None
        if self._last_params.get('task_record_id') == record_id:
            self._last_params = {}
            self.failed_items = []
            self.status = 'idle'

    def emit(self, event: dict) -> None:
        with self._condition:
            if event["type"] == "stage":
                self.stage = event["stage"]
                self.current_video = event.get("current_video", event.get("id", ""))
                self.current_part = event.get("current_part")
                self.part_total = event.get("part_total")
                self.part_title = event.get("part_title")
                self.wait_seconds = event.get("wait_seconds")
                self.wait_until = event.get("wait_until")
            elif event["type"] == "progress":
                self.counts = event["counts"].copy()
                self.failed_items = list(event["failed_items"])
                self.timings = event["timings"].copy()
            if event['type'] == 'access' and self._last_params.get('platform') == 'xiaoetong':
                self.xiaoetong_access = {key: copy.deepcopy(event['access'][key]) for key in
                    ('state', 'message', 'checked_at', 'target_id', 'browser') if key in event.get('access', {})}
                event = {'type': 'access', 'platform': 'xiaoetong', 'access': copy.deepcopy(self.xiaoetong_access)}
            if self._last_params.get('platform') == 'xiaoetong':
                collection_id = self._last_params.get('xiaoetong_collection_id')
                queue_id = self._last_params.get('xiaoetong_queue_id')
                if queue_id and event['type'] == 'access':
                    event = {'type': 'stage', 'stage': 'access', 'platform': 'xiaoetong'}
                event = dict(event, operation='queue' if queue_id else 'collection' if collection_id else 'access' if self._last_params.get('xiaoetong_access') else 'video',
                             record_id=None if collection_id or queue_id else self._last_params.get('xiaoetong_task_id'),
                             collection_id=collection_id, queue_id=queue_id)
            if self._last_params.get('platform') == 'youtube':
                collection_id = self._last_params.get('youtube_collection_id')
                queue_id = self._last_params.get('youtube_queue_id')
                event = dict(event, operation='queue' if queue_id else 'collection' if collection_id else 'video',
                             collection_id=collection_id, queue_id=queue_id)
            self._event_id += 1
            self._events.append(copy.deepcopy(dict(event, id=self._event_id, run_id=self.run_id,
                                                   platform=event.get('platform', self._last_params.get('platform', 'bilibili')))))
            self._condition.notify_all()

    def start(self, cfg: Config, run_params: dict) -> bool:
        ready, accepted = threading.Event(), {}
        with self._lock:
            if self.running:
                return False
            self._stop.clear()
            self._events.clear()
            self._first_event_id = self._event_id + 1
            self.run_id = uuid4().hex
            self.status = "running"
            self.completed = 0
            self.message = self.stage = self.current_video = ""
            self.current_part = self.part_total = self.part_title = None
            self.whole_season_total = None
            if run_params.get("browser_list"):
                self.stage = "browser_list"
                self.browser_list = {"url": run_params["browser_list"], "phase": "opening",
                                     "message": "准备打开独立 Edge 浏览器", "items": [],
                                     "limit_reached": False, "stopped": False, "pages": 0, "complete": False}
            if run_params.get('collection_url') or run_params.get('collection_record_id'):
                self.stage = 'douyin_collection'
            if run_params.get('youtube_collection_id'):
                self.stage = 'youtube_collection'
            if run_params.get('xiaoetong_queue_id'):
                self.stage = 'xiaoetong_queue'
            if run_params.get('xiaoetong_collection_id'):
                self.stage = 'xiaoetong_collection'
            self.wait_seconds = self.wait_until = None
            self.counts = {"success": 0, "failed": 0, "skipped": 0, "scanned": 0}
            self.failed_items = []
            self.timings = {}
            self.pending = pending_summary(None)
            self.pause = None
            self.xiaoetong_access = self.xiaoetong_metadata = None
            self.started_at = time.time()
            self._last_cfg = copy.deepcopy(cfg)
            self._last_params = copy.deepcopy(run_params)
            self._thread = threading.Thread(
                target=self._worker, args=(self._last_cfg, self._last_params, ready, accepted),
                daemon=True,
            )
            try:
                self._thread.start()
            except Exception:
                self.status = "error"
                self.started_at = None
                raise
        ready.wait()
        return accepted.get("value", False)

    def xiaoetong_active_id(self):
        with self._lock:
            return (self._last_params.get('xiaoetong_task_id')
                    if self.running and self._last_params.get('platform') == 'xiaoetong' else None)

    def xiaoetong_collection_active_id(self):
        with self._lock:
            return (self._last_params.get('xiaoetong_collection_id')
                    if self.running and self._last_params.get('platform') == 'xiaoetong' else None)

    def xiaoetong_queue_active_id(self):
        with self._lock:
            return (self._last_params.get('xiaoetong_queue_id')
                    if self.running and self._last_params.get('platform') == 'xiaoetong' else None)

    def youtube_active_id(self):
        with self._lock:
            return (self._last_params.get('youtube_task_id')
                    if self.running and self._last_params.get('platform') == 'youtube' else None)

    def youtube_collection_active_id(self):
        with self._lock:
            return (self._last_params.get('youtube_collection_id')
                    if self.running and self._last_params.get('platform') == 'youtube' else None)

    def youtube_queue_active_id(self):
        with self._lock:
            return (self._last_params.get('youtube_queue_id')
                    if self.running and self._last_params.get('platform') == 'youtube' else None)

    def retry_failed(self, cfg: Config | None = None, platform='bilibili') -> bool:
        if platform == 'douyin':
            with self._lock:
                if self.running or cfg is None:
                    return False
                queue = douyin_collections.queue_summary(cfg) if douyin_collections.has_unfinished(cfg) else None
                pending = queue or douyin_pending.summary(douyin_pending.load_pending(cfg))
                if not pending.get('active_failed_count', pending['failed_count']):
                    return False
            return self.start(cfg, {'platform': 'douyin', 'retry': True, 'collection_queue': bool(queue)})
        with self._lock:
            if self.running:
                return False
            current = cfg or self._last_cfg
            batch = None
            if current is not None:
                batch = load_pending(current)
            if batch is not None and batch["failed"]:
                retry_cfg, params = current, {"retry": True}
            else:
                if not self.failed_items or self._last_cfg is None or self._last_params.get('platform', 'bilibili') != 'bilibili':
                    return False
                retry_cfg = copy.deepcopy(self._last_cfg)
                if cfg is not None:
                    for field in (*SECRET_FIELDS, "request_sleep", "download_sleep",
                                  "quality_enabled", "quality_api_base", "quality_model",
                                  "quality_context_tokens", "quality_max_output_tokens"):
                        setattr(retry_cfg, field, getattr(cfg, field))
                params = dict(self._last_params, bvids=[item["bvid"] for item in self.failed_items],
                              limit=None)
        return self.start(retry_cfg, params)

    def resume(self, cfg: Config, platform='bilibili') -> bool:
        with self._lock:
            if platform == 'douyin':
                queue = douyin_collections.queue_summary(cfg) if douyin_collections.has_unfinished(cfg) else None
                pending = queue or douyin_pending.summary(douyin_pending.load_pending(cfg))
                if self.running or not pending['resumable']:
                    return False
                # start waits for the worker to acquire its locks after this guard is released.
                params = {'platform': 'douyin', 'resume': True, 'collection_queue': bool(queue)}
            else:
                params = {'resume': True}
            if platform == 'bilibili' and (self.running or not pending_summary(load_pending(cfg))["resumable"]):
                return False
        return self.start(cfg, params)

    def recheck(self, cfg: Config, platform='bilibili') -> bool:
        with self._lock:
            if self.running:
                return False
            if platform == 'douyin':
                access = DouyinAccess(cfg.state_path, cfg.request_sleep, recheck=True)
                state = access.snapshot()
                if not state['paused'] or not state['operation']:
                    return False
                access.set_operation(**state['operation'])
                access.check_allowed()
            else:
                governor = RequestGovernor(cfg.state_path, cfg.request_sleep)
                operation = governor.snapshot()["operation"]
                governor.check_allowed(operation)
        if platform == 'douyin':
            return self.start(cfg, {'platform': 'douyin', 'recheck': True})
        params = {"recheck": True}
        if operation and operation["kind"] == "browser_list":
            params["browser_list"] = browser_list_url(operation["params"])
        return self.start(cfg, params)

    def stop(self, platform=None) -> None:
        with self._lock:
            if platform is not None and self.running and platform != self._last_params.get('platform', 'bilibili'):
                raise StateBusyError('当前运行任务属于另一平台，请切换到对应页面操作')
            if (not self.running or self._stop.is_set()
                    or self._last_params.get("platform", 'bilibili') == 'bilibili'
                    and self._last_params.get("recheck") and not self._last_params.get("browser_list")):
                return
            self._stop.set()
            self.status = "stopping"
            message = ("已请求停止；请在人工帮助窗口取消或等待当前人工步骤结束，随后清理本次会话" if (
                           self._last_params.get("platform") == "xiaoetong" and self.xiaoetong_access
                           and self.xiaoetong_access.get('state') in {'login_required', 'verification_required'}) else
                       "正在停止目录采集；已保存清单保留" if self._last_params.get('xiaoetong_collection_id') else
                       "正在停止小鹅通任务；当前安全步骤结束后退出，完整媒体和成品保留" if self._last_params.get("platform") == "xiaoetong" else
                       "正在停止清单采集；已取得的条目会保留" if self.stage in {"douyin_collection", "youtube_collection"} else
                       "正在停止 YouTube 任务；当前安全步骤结束后退出，完整媒体和成品保留" if self._last_params.get('platform') == 'youtube' else
                       "正在停止抖音任务；已开始的语音识别将在当前安全步骤结束后退出，完整媒体和成品保留" if self._last_params.get('platform') == 'douyin' else
                       "正在停止页面获取并关闭本任务浏览器，保留已获取的 BV" if self.stage == "browser_list" else
                       "已取消任务间隔等待，不再开始下一视频" if self.stage == "wait" else
                       "已取消清单请求间隔等待，不再发起下一次清单请求" if self.stage == "list_wait" else
                       "收到停止请求，当前清单请求结束后退出" if self.stage == "list" else
                       "收到停止请求，已完成的分 P 会保留")
            if self._last_params.get("platform") == "xiaoetong":
                self.message = message
            self.emit({"type": "log", "text": f"\n[操作] {message}…\n"})
            self.emit({"type": "status", "status": "stopping"})

    def snapshot(self, cfg: Config | None = None, platform='bilibili') -> dict:
        with self._lock:
            result = {
                "run_id": self.run_id, "status": self.status, "running": self.running,
                'platform': self._last_params.get('platform', 'bilibili'), 'view_platform': platform,
                'running_platform': self._last_params.get('platform', 'bilibili') if self.running else None,
                "checking": self.running and bool(self._last_params.get("recheck")),
                "browser_collecting": self.running and bool(self._last_params.get("browser_list")),
                "browser_list": copy.deepcopy(self.browser_list),
                "check_succeeded": self.status == "idle" and bool(self._last_params.get("recheck")),
                "completed": self.completed, "message": self.message,
                "stage": self.stage, "current_video": self.current_video,
                "current_part": self.current_part, "part_total": self.part_total, "part_title": self.part_title,
                "whole_season_total": self.whole_season_total,
                "wait_seconds": self.wait_seconds, "wait_until": self.wait_until,
                "counts": self.counts.copy(), "failed_items": copy.deepcopy(self.failed_items),
                "timings": self.timings.copy(), "started_at": self.started_at,
                "logs": [event["text"] for event in self._events if event["type"] == "log"],
                "last_event_id": self._event_id,
                "truncated": bool(self._events and self._events[0]["id"] > self._first_event_id),
                **copy.deepcopy(self.pending), "pause": copy.deepcopy(self.pause),
            }
            if cfg is not None and platform == 'xiaoetong':
                records = xiaoetong_tasks.listing(cfg, self.xiaoetong_active_id())
                collections = xiaoetong_collections.listing(cfg, self.xiaoetong_collection_active_id())
                queues = xiaoetong_queue.listing(cfg, self.xiaoetong_queue_active_id())
                own = result['platform'] == 'xiaoetong'
                checking = own and bool(self._last_params.get('xiaoetong_access'))
                record_id = self._last_params.get('xiaoetong_task_id') if own else None
                collection_id = self._last_params.get('xiaoetong_collection_id') if own else None
                queue_id = self._last_params.get('xiaoetong_queue_id') if own else None
                latest = next((row for row in records if row['id'] == record_id), records[0] if records else None)
                collection = next((row for row in collections if row['id'] == collection_id), collections[0] if collections else None)
                queue = next((row for row in queues if row['id'] == queue_id), queues[0] if queues else None)
                queue_view = not checking and bool(queue_id or queue and not collection_id and not record_id and queue['updated_at'] >= max(
                    (row['updated_at'] for row in (latest, collection) if row), default=0))
                collection_view = not checking and not queue_view and bool(collection_id or collection and not record_id and (
                    latest is None or collection['updated_at'] >= latest['updated_at']))
                result.update(operation='queue' if queue_view else 'collection' if collection_view else 'access' if checking else 'video',
                              access=copy.deepcopy(self.xiaoetong_access) if own and not collection_view and not queue_view else None,
                              access_metadata=copy.deepcopy(self.xiaoetong_metadata) if own and not collection_view and not queue_view else None,
                              record_id=latest['id'] if latest and not checking and not collection_view and not queue_view else None,
                              queue_id=queue['id'] if queue_view and queue else None, xiaoetong_queue=queue,
                              collection_id=collection['id'] if collection_view and collection else None,
                              xiaoetong_collection=collection, collection_collecting=bool(self.xiaoetong_collection_active_id()),
                              browser_list=None, request_policy=None, pause=None,
                              checking=checking and self.running, browser_collecting=False,
                              pending_count=sum(row['resumable'] for row in records),
                              failed_count=sum(row['status'] == 'failed' for row in records),
                              resumable=any(row['resumable'] for row in records), pending_items=[], list_incomplete=False)
                if not self.running and (not own or result['status'] == 'idle'):
                    selected = queue if queue_view else collection if collection_view else latest
                    outcome = (latest['result'] or {}) if latest and not collection_view and not queue_view else {}
                    status = selected['status'] if selected else 'idle'
                    result.update(platform='xiaoetong', status=status,
                                  counts={key: int(outcome.get('status') == key) for key in ('success', 'failed', 'skipped')},
                                  logs=[], timings={}, failed_items=[], message=collection['message'] if collection_view else outcome.get('reason', ''),
                                  stage='', current_video='', check_succeeded=False, completed=int(status == 'done' and not collection_view))
                    result['counts']['scanned'] = collection['item_count'] if collection_view else int(bool(outcome))
                if collection_view and collection:
                    result.update(resumable=collection['resumable'], pending_count=0, failed_count=0,
                                  list_incomplete=not collection['listing_complete'])
                if queue_view and queue:
                    result.update(pending_count=queue['pending_count'], failed_count=queue['failed_count'],
                                  resumable=queue['resumable'], counts={'success':queue['success_count'],
                                  'failed':queue['failed_count'], 'skipped':queue['skipped_count'], 'scanned':queue['processed'] + queue['failed_count']},
                                  completed=queue['processed'])
                    current_queue_error = (own and queue_id == queue['id'] and self.run_id == queue['run_id']
                                           and result['status'] == 'error')
                    if not self.running and not current_queue_error:
                        result.update(status=queue['status'], message=queue['message'])
            elif cfg is not None and platform == 'youtube':
                records = youtube_tasks.listing(cfg, self.youtube_active_id())
                collections = youtube_collections.listing(cfg, self.youtube_collection_active_id())
                queues = youtube_queue.listing(cfg, self.youtube_queue_active_id())
                record_id = self._last_params.get('youtube_task_id') if result['platform'] == 'youtube' else None
                collection_id = self._last_params.get('youtube_collection_id') if result['platform'] == 'youtube' else None
                queue_id = self._last_params.get('youtube_queue_id') if result['platform'] == 'youtube' else None
                latest = next((row for row in records if row['id'] == record_id), records[0] if records else None)
                collection = next((row for row in collections if row['id'] == collection_id), collections[0] if collections else None)
                queue = next((row for row in queues if row['id'] == queue_id), queues[0] if queues else None)
                queue_view = bool(queue_id or queue and not collection_id and not record_id and queue['updated_at'] >= max(
                    (row['updated_at'] for row in (latest, collection) if row), default=0))
                collection_view = not queue_view and bool(collection_id or collection and not record_id and (
                    latest is None or collection['updated_at'] >= latest['updated_at']))
                result.update(operation='queue' if queue_view else 'collection' if collection_view else 'video',
                              queue_id=queue['id'] if queue_view and queue else None, youtube_queue=queue,
                              collection_id=collection['id'] if collection_view and collection else None,
                              youtube_collection=collection, collection_collecting=bool(self.youtube_collection_active_id()),
                              record_id=latest['id'] if latest and not collection_view and not queue_view else None, browser_list=None,
                              request_policy=None, pause=None, checking=False, browser_collecting=False,
                              pending_count=sum(row['resumable'] for row in records),
                              failed_count=sum(row['status'] == 'failed' for row in records),
                              resumable=any(row['resumable'] for row in records), pending_items=[], list_incomplete=False)
                if not self.running and (result['platform'] != platform or result['status'] == 'idle'):
                    selected = queue if queue_view else collection if collection_view else latest
                    status = selected['status'] if selected else 'idle'
                    outcome = (latest['result'] or {}) if latest and not collection_view and not queue_view else {}
                    result.update(platform='youtube', status=status, counts={key: int(outcome.get('status') == key) for key in ('success', 'failed', 'skipped')},
                                  logs=[], timings={}, failed_items=[], message=collection['message'] if collection_view else outcome.get('reason', ''),
                                  stage='', current_video='', check_succeeded=False, completed=int(status == 'done' and not collection_view))
                    result['counts']['scanned'] = collection['item_count'] if collection_view else int(bool(outcome))
                if queue_view and queue:
                    result.update(pending_count=queue['pending_count'], failed_count=queue['failed_count'],
                                  resumable=queue['resumable'], counts={'success': queue['success_count'],
                                  'failed': queue['failed_count'], 'skipped': queue['skipped_count'], 'scanned': queue['processed'] + queue['failed_count']},
                                  completed=queue['success_count'] + queue['skipped_count'])
                    if not self.running:
                        result.update(status=queue['status'], message=queue['message'])
            elif cfg is not None and platform == 'douyin':
                batch = douyin_pending.load_pending(cfg)
                result.update(douyin_pending.summary(batch))
                result['record_id'] = batch.get('record_id') if batch else None
                result['request_policy'] = DouyinAccess(cfg.state_path, cfg.request_sleep).snapshot()
                result['browser_list'] = None
                result['collection_collecting'] = self.running and result['running_platform'] == 'douyin' and bool(
                    self._last_params.get('collection_url') or self._last_params.get('collection_record_id'))
                result['douyin_collection'] = copy.deepcopy(self.douyin_collection) or douyin_collections.latest(cfg)
                if result['douyin_collection'] and not result['collection_collecting']:
                    source = douyin_collections.get(cfg, result['douyin_collection']['id'])
                    result['douyin_collection'] = douyin_collections.with_transcription_tasks(cfg, source)
                queue = douyin_collections.queue_summary(cfg)
                result['douyin_queue'] = queue
                if queue and douyin_collections.has_unfinished(cfg):
                    result.update({key: queue[key] for key in (
                        'pending_count', 'pending_items', 'failed_count', 'resumable', 'batch_id', 'record_id')})
                if not self.running:
                    if result['platform'] != platform:
                        result.update(status='idle', counts={'success': 0, 'failed': 0, 'skipped': 0, 'scanned': 0},
                                      logs=[], timings={}, failed_items=[], message='', pause=None, check_succeeded=False)
                    if batch:
                        latest = {item.get('id', item.get('bvid')): item for item in result['failed_items']}
                        failed = queue.get('failed_ids', batch['failed']) if queue and queue['has_unfinished'] else batch['failed']
                        result['failed_items'] = [latest.get(key, {'id': key, 'bvid': key, 'reason': '上次抖音批次失败，可单独重试', 'stage': ''}) for key in failed]
                    if result['request_policy']['paused']:
                        result.update(status='paused', pause=result['request_policy'])
                    elif result['status'] == 'idle':
                        result['status'] = 'pending' if result['pending_count'] else 'done_with_failures' if result['failed_count'] else 'idle'
            elif cfg is not None:
                if not self.running and result['platform'] != 'bilibili':
                    result.update(status='idle', counts={'success': 0, 'failed': 0, 'skipped': 0, 'scanned': 0},
                                  logs=[], timings={}, failed_items=[], message='', pause=None, check_succeeded=False)
                if result["browser_list"] is None:
                    result["browser_list"] = task_records.latest_browser(cfg)
                batch = load_pending(cfg)
                result.update(pending_summary(batch))
                if batch is not None and not result["list_incomplete"]:
                    result.update(batch_total_items=len(batch["targets"]),
                                  batch_completed_items=len(batch["finished"]) - len(batch["failed"]))
                if result["resumable"] or result["failed_count"]:
                    link = task_records.active(cfg, batch)
                    if link:
                        result["batch_record_id"] = link["id"]
                else:
                    link = None
                result["request_policy"] = RequestGovernor(cfg.state_path, cfg.request_sleep).snapshot()
                if batch is not None and not self.running:
                    latest = {item.get("bvid", item.get('id')): item for item in result['failed_items']}
                    result["failed_items"] = [latest.get(bvid, {"bvid": bvid,
                        "reason": "上次批次失败，可单独重试", "stage": ""}) for bvid in batch["failed"]]
                if result['status'] == "idle":
                    if link and link["batch_index"] == task_records.WHOLE_SEASON:
                        result["whole_season_total"] = len(link["targets"])
                    if result["request_policy"]["paused"]:
                        result["status"] = "paused"
                        result["pause"] = result["request_policy"]
                    elif result["list_incomplete"]:
                        result["status"] = "incomplete"
                    elif result["pending_count"]:
                        result["status"] = "pending"
                    elif result["failed_count"]:
                        result["status"] = "done_with_failures"
            return result

    def _browser_update(self, update):
        with self._lock:
            self.browser_list.update(copy.deepcopy(update))
            record = task_records.save_collection(self._last_cfg, self.browser_list, self._last_params.get("scope", "all"))
            self.browser_list["record_id"] = record["id"]
            self.emit({"type": "status", "status": self.status})

    def _worker(self, cfg: Config, run_params: dict, ready=None, accepted=None) -> None:
        if run_params.get('platform') == 'xiaoetong':
            if run_params.get('xiaoetong_queue_id'):
                return self._xiaoetong_queue_worker(cfg, run_params, ready, accepted)
            if run_params.get('xiaoetong_collection_id'):
                return self._xiaoetong_collection_worker(cfg, run_params, ready, accepted)
            if run_params.get('xiaoetong_access'):
                return self._xiaoetong_access_worker(cfg, run_params, ready, accepted)
            return self._xiaoetong_worker(cfg, run_params, ready, accepted)
        if run_params.get('platform') == 'youtube':
            if run_params.get('youtube_queue_id'):
                return self._youtube_queue_worker(cfg, run_params, ready, accepted)
            if run_params.get('youtube_collection_id'):
                return self._youtube_collection_worker(cfg, run_params, ready, accepted)
            return self._youtube_worker(cfg, run_params, ready, accepted)
        if run_params.get('platform') == 'douyin':
            return self._douyin_worker(cfg, run_params, ready, accepted)
        terminal_status = "error"
        record_link = None
        previous_active = None
        pending_batch = None
        try:
            with project_lock(cfg.state_path):
                if run_params.get("browser_list"):
                    record = task_records.save_collection(cfg, self.browser_list, run_params.get("scope", "all"))
                    self.browser_list["record_id"] = record["id"]
                elif not run_params.get("recheck"):
                    if run_params.get("resume") or run_params.get("retry"):
                        pending_batch = load_pending(cfg)
                        record_link = task_records.active(cfg, pending_batch)
                        previous_active = record_link
                        if record_link:
                            run_params['task_record_id'] = record_link['id']
                    else:
                        previous_active = task_records.begin(
                            cfg, run_params.get("task_record_id"), run_params.get("scope", "all"),
                            run_params.get("batch_index", 0), run_params.get("bvids") or [], self.run_id,
                            artifact_dir=run_params.get("artifact_dir"))
                        if run_params.get("task_record_id"):
                            record_link = {"id": run_params["task_record_id"], "scope": run_params.get("scope", "all"),
                                           "batch_index": run_params.get("batch_index", 0), "targets": run_params.get("bvids") or []}
                    if record_link and record_link["batch_index"] == task_records.WHOLE_SEASON:
                        with self._lock:
                            self.whole_season_total = len(record_link["targets"])
                if accepted is not None:
                    accepted["value"] = True
                if ready:
                    ready.set()
                stdout = _QueueSink(self.emit, cfg, sys.stdout)
                stderr = _QueueSink(self.emit, cfg, sys.stderr)
                with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                    if run_params.get("browser_list"):
                        governor = RequestGovernor(cfg.state_path, cfg.request_sleep, run_id=self.run_id)
                        if not run_params.get("recheck"):
                            governor.check_allowed()
                        result = collect_browser_list(cfg, run_params["browser_list"], stop_event=self._stop,
                                                      governor=governor, on_update=self._browser_update)
                        with self._lock:
                            phase = "done"
                            if result.get("stopped"):
                                phase = "stopped"
                            elif result.get("complete") is False:
                                phase = "incomplete"
                            self._browser_update(dict(result, phase=phase))
                            self.completed = len(State(cfg.state_path).completed())
                            self.pending = pending_summary(load_pending(cfg))
                            self.message = ("浏览器原操作检查通过；" if run_params.get("recheck") else "") + result["message"]
                            terminal_status = "idle" if run_params.get("recheck") else phase
                        return
                    if run_params.get("recheck"):
                        governor = RequestGovernor(cfg.state_path, cfg.request_sleep, run_id=self.run_id)
                        blocked = governor.snapshot()
                        with pipeline._stage("recheck", (blocked["operation"] or {}).get("params", {}).get("bvid", ""), self.timings, self.emit):
                            governor.check_allowed(blocked["operation"])
                            if blocked["paused"]:
                                client = pipeline.BiliClient(cfg.sessdata, cfg.bili_jct, buvid3=cfg.buvid3,
                                                             proxy=cfg.bilibili_proxy, governor=governor)
                                pipeline.recheck_requests(cfg, client, governor)
                        with self._lock:
                            self.completed = len(State(cfg.state_path).completed())
                            self.pending = pending_summary(load_pending(cfg))
                            self.message = "原失败操作检查通过，可以继续本批或开始新任务。" if blocked["paused"] else "当前没有请求暂停，可以开始新任务。"
                            terminal_status = "idle"
                        return
                    export_options = {}
                    if record_link:
                        saved = task_records.get(cfg, record_link['id'])
                        if directory := saved['run_options']['artifact_dir']:
                            artifact_cfg = restore_pending_config(cfg, pending_batch) if pending_batch else cfg
                            export_options['artifact_export'] = partial(task_artifacts.export_media, artifact_cfg, directory, saved['id'])
                    try:
                        result = pipeline.run(
                            cfg, bvids=run_params.get("bvids") or None,
                            limit=run_params.get("limit"), force=bool(run_params.get("force")),
                            stop_event=self._stop, quiet=True, on_event=self.emit,
                            resume=bool(run_params.get("resume")), retry=bool(run_params.get("retry")),
                            run_id=self.run_id, **export_options,
                        )
                    except PendingStateError as exc:
                        try:
                            task_records.finish(cfg, record_link, "error", self.run_id, exc.committed_batch,
                                                previous_active=previous_active)
                        except (ValueError, OSError, StateBusyError) as history_error:
                            raise PendingStateError(f"{exc} 历史任务的错误状态也未能保存。") from history_error
                        raise
                with self._lock:
                    self.counts = result["counts"]
                    self.failed_items = result["failed_items"]
                    self.timings = result["timings"]
                    self.completed = result["completed"]
                    self.pending = {key: result.get(key, value) for key, value in pending_summary(None).items()}
                    self.pause = result.get("pause")
                    self.message = result.get("message", "")
                    terminal_status = ("paused" if result.get("paused") else
                                       "stopped" if result["stopped"] or self._stop.is_set() else
                                       "error" if result.get("error") else
                                       "incomplete" if result.get("list_incomplete") else
                                       "pending" if result.get("pending_count") else
                                       "done_with_failures" if self.counts["failed"] or result.get("failed_count") else "done")
                task_records.finish(cfg, record_link, terminal_status, self.run_id, load_pending(cfg),
                                    previous_active=previous_active if record_link else None)
        except (Exception, SystemExit) as exc:
            with self._lock:
                if isinstance(exc, RequestBlocked):
                    terminal_status = "paused"
                    self.pause = exc.snapshot
                elif isinstance(exc, BrowserListStopped):
                    terminal_status = "stopped"
                self.message = pipeline.redact(str(exc), cfg)
                if run_params.get("browser_list"):
                    self.browser_list.update(phase=terminal_status, message=self.message,
                                             stopped=terminal_status == "stopped")
                    try:
                        task_records.save_collection(cfg, self.browser_list, run_params.get("scope", "all"))
                    except (ValueError, OSError):
                        self.message += "；任务记录保存失败，请保留当前 BV 列表并核对任务记录文件"
                self.emit({"type": "log", "text": f"[错误] {self.message}\n"})
        finally:
            with self._lock:
                self.status = terminal_status
                self.started_at = None
                self.current_video = ""
                self.current_part = self.part_total = self.part_title = None
                self.stage = "browser_list" if run_params.get("browser_list") else ""
                self.wait_seconds = self.wait_until = None
                self.emit({"type": "status", "status": self.status, "completed": self.completed,
                           "counts": self.counts.copy(), "failed_items": self.failed_items,
                           "message": self.message, **copy.deepcopy(self.pending),
                           "pause": copy.deepcopy(self.pause)})
            if ready:
                ready.set()

    def _xiaoetong_worker(self, cfg, params, ready=None, accepted=None):
        terminal, finishing = 'error', False
        try:
            with project_lock(cfg.state_path):
                record = xiaoetong_tasks.get(cfg, params['xiaoetong_task_id'])
                cfg = xiaoetong_tasks.restore_config(cfg, record)
                record = xiaoetong_tasks.begin(cfg, record['id'], self.run_id, browser=params.get('browser'))
                if accepted is not None:
                    accepted['value'] = True
                if ready:
                    ready.set()
                try:
                    with contextlib.redirect_stdout(_QueueSink(self.emit, cfg, sys.stdout)), contextlib.redirect_stderr(_QueueSink(self.emit, cfg, sys.stderr)):
                        result = xiaoetong_runner.run_one(cfg, record['target'], browser=record['run_options']['browser'],
                            login_help=True, force=record['run_options']['force'],
                            stop_event=self._stop, on_event=self.emit, task_id=record['id'])
                    status = result['status']
                    if status not in {'success', 'skipped', 'failed', 'stopped'}:
                        raise ValueError('未知小鹅通执行结果')
                    if status in {'success', 'skipped'} and record['run_options']['artifact_dir']:
                        task_artifacts.export_media(cfg, record['run_options']['artifact_dir'], record['id'], record['target']['id'])
                    access = self.xiaoetong_access or {}
                    if status == 'stopped' and access.get('state') in {'unavailable', 'expired'}:
                        status = 'failed'
                    terminal = 'done' if status in {'success', 'skipped'} else status
                    reason = (access.get('message') if status == 'failed' and access.get('state') in
                              {'unavailable', 'expired', 'login_required', 'verification_required'} else result.get('reason', ''))
                    outcome = dict(status=status, reason=pipeline.redact(reason or '', cfg)[:4096],
                                   stage=result.get('stage', '')[:4096])
                    with self._lock:
                        self.counts = {key: int(status == key) for key in ('success', 'failed', 'skipped')}
                        self.counts['scanned'] = int(status != 'stopped')
                        self.timings = result.get('timings', {}).copy()
                        self.failed_items = [dict(id=record['target']['id'], bvid=record['target']['id'], **outcome)] if status == 'failed' else []
                        self.completed = int(terminal == 'done')
                        self.message = outcome['reason'] or ('单课任务完成' if terminal == 'done' else '任务已停止，可从历史手动恢复')
                except (Exception, SystemExit) as exc:
                    terminal = 'error'
                    access = self.xiaoetong_access or {}
                    self.message = (access.get('message') if access.get('state') in {'unavailable', 'expired'} else
                                    '本次浏览器任务未能确认结束，请检查帮助窗口并确认清理后再操作。' if isinstance(exc, BrowserError)
                                    and str(exc) in {'session_cleanup_failed', 'help_cleanup_unverified'} else
                                    '小鹅通任务未能完成，请检查配置与本地文件后手动恢复')
                    outcome = dict(status='error', reason=self.message, stage=self.stage[:4096])
                finishing = True
                xiaoetong_tasks.finish(cfg, record['id'], self.run_id, terminal, outcome)
        except (Exception, SystemExit) as exc:
            terminal = 'error'
            self.message = ('小鹅通执行结果未能写入历史；已保存的稿件保留，请从历史手动恢复' if finishing else
                            str(exc) if isinstance(exc, (StateBusyError, task_records.TaskRecordError)) else
                            '小鹅通任务未能启动，已保存的任务保留，请检查配置后手动恢复')
        finally:
            with self._lock:
                self.status = terminal
                self.started_at = None
                self.current_video = self.stage = ''
                self.emit({'type': 'status', 'status': terminal, 'platform': 'xiaoetong',
                           'record_id': params.get('xiaoetong_task_id'), 'counts': self.counts.copy(),
                           'failed_items': self.failed_items, 'completed': self.completed, 'message': self.message})
            if ready:
                ready.set()

    def _xiaoetong_access_worker(self, cfg, params, ready=None, accepted=None):
        terminal = 'error'
        try:
            from bili2text.xiaoetong_session import probe
            with project_lock(cfg.state_path):
                options = params['xiaoetong_access']
                target = xiaoetong_tasks.parse_target(options['url'])
                if accepted is not None:
                    accepted['value'] = True
                if ready:
                    ready.set()
                self.emit({'type': 'stage', 'stage': 'access', 'current_video': target['id'], 'platform': 'xiaoetong'})
                result = probe(target['source_url'], options['browser'], stop_event=self._stop,
                               on_event=self.emit, login_help=options.get('login_help', False))
                if result.get('target') != target:
                    raise ValueError('课程验证结果身份不一致')
                access = {key: copy.deepcopy(result['access'][key]) for key in
                          ('state', 'message', 'checked_at', 'target_id', 'browser') if key in result.get('access', {})}
                metadata = {key: copy.deepcopy(result['metadata'][key]) for key in
                            ('title', 'duration') if key in result.get('metadata', {})}
                with self._lock:
                    self.xiaoetong_metadata = metadata
                    self.emit({'type': 'access', 'platform': 'xiaoetong', 'access': access})
                    self.message = access.get('message', '')
                    state = access.get('state')
                    terminal = ('stopped' if self._stop.is_set() and state in {'accessible', 'unverified', 'stopped'} else
                                'done' if state == 'accessible' else 'failed')
                    if terminal == 'stopped':
                        self.message = '课程验证已停止。'
                        self.xiaoetong_metadata = None
                        self.emit({'type': 'access', 'platform': 'xiaoetong',
                                   'access': dict(access, state='unverified', message=self.message)})
        except (Exception, SystemExit) as exc:
            access = self.xiaoetong_access or {}
            cleanup_failed = isinstance(exc, BrowserError) and str(exc) in {'session_cleanup_failed', 'help_cleanup_unverified'}
            stopped = (isinstance(exc, BrowserError) and str(exc) == 'stopped'
                       or getattr(exc, 'category', '') == 'stopped')
            negative = access.get('state') in {'unavailable', 'expired'}
            terminal = 'stopped' if stopped and not cleanup_failed and not negative else 'error'
            self.message = (access.get('message') if negative else
                            '本次浏览器任务未能确认结束，请检查帮助窗口并确认清理后再操作。' if cleanup_failed else
                            str(exc) if isinstance(exc, StateBusyError) else
                            '课程验证已停止，可重新验证' if terminal == 'stopped' else '课程验证未完成，请检查浏览器连接后重新验证')
            if cleanup_failed or terminal == 'stopped' or access.get('state') in {None, 'checking', 'unverified', 'accessible'}:
                self.emit({'type': 'access', 'platform': 'xiaoetong',
                           'access': dict(access, state='unverified' if terminal == 'stopped' else 'unavailable',
                                          message=self.message, checked_at=time.time())})
        finally:
            with self._lock:
                self.status = terminal
                self.started_at = None
                self.current_video = self.stage = ''
                self.emit({'type': 'status', 'status': terminal, 'platform': 'xiaoetong',
                           'message': self.message, 'access': copy.deepcopy(self.xiaoetong_access)})
            if ready:
                ready.set()

    def _youtube_worker(self, cfg, params, ready=None, accepted=None):
        terminal, finishing = 'error', False
        try:
            with project_lock(cfg.state_path):
                record = youtube_tasks.get(cfg, params['youtube_task_id'])
                cfg = youtube_tasks.restore_config(cfg, record)
                record = youtube_tasks.begin(cfg, record['id'], self.run_id)
                if accepted is not None:
                    accepted['value'] = True
                if ready:
                    ready.set()
                try:
                    with contextlib.redirect_stdout(_QueueSink(self.emit, cfg, sys.stdout)), contextlib.redirect_stderr(_QueueSink(self.emit, cfg, sys.stderr)):
                        result = youtube_runner.run_one(cfg, record['target'], force=record['run_options']['force'],
                            stop_event=self._stop, on_event=self.emit, task_id=record['id'])
                    status = result['status']
                    if status not in {'success', 'skipped', 'failed', 'stopped'}:
                        raise ValueError('未知 YouTube 执行结果')
                    if status in {'success', 'skipped'} and record['run_options']['artifact_dir']:
                        task_artifacts.export_media(cfg, record['run_options']['artifact_dir'], record['id'], record['target']['id'])
                    terminal = 'done' if status in {'success', 'skipped'} else status
                    outcome = dict(status=status, reason=pipeline.redact(result.get('reason', ''), cfg)[:4096],
                                   stage=result.get('stage', '')[:4096])
                    with self._lock:
                        self.counts = {key: int(status == key) for key in ('success', 'failed', 'skipped')}
                        self.counts['scanned'] = int(status != 'stopped')
                        self.timings = result.get('timings', {}).copy()
                        self.failed_items = [dict(id=record['target']['id'], bvid=record['target']['id'], **outcome)] if status == 'failed' else []
                        self.completed = int(terminal == 'done')
                        self.message = outcome['reason'] or ('单视频任务完成' if terminal == 'done' else '任务已停止，可从历史手动恢复')
                except (Exception, SystemExit):
                    terminal = 'error'
                    self.message = 'YouTube 任务未能完成，请检查配置与本地文件后手动恢复'
                    outcome = dict(status='error', reason=self.message, stage=self.stage[:4096])
                finishing = True
                youtube_tasks.finish(cfg, record['id'], self.run_id, terminal, outcome)
        except (Exception, SystemExit) as exc:
            terminal = 'error'
            self.message = ('YouTube 执行结果未能写入历史；已保存的稿件保留，请从历史手动恢复' if finishing else
                            str(exc) if isinstance(exc, (StateBusyError, task_records.TaskRecordError)) else
                            'YouTube 任务未能启动，已保存的任务保留，请检查配置后手动恢复')
        finally:
            with self._lock:
                self.status = terminal
                self.started_at = None
                self.current_video = self.stage = ''
                self.emit({'type': 'status', 'status': terminal, 'platform': 'youtube',
                           'record_id': params.get('youtube_task_id'), 'counts': self.counts.copy(),
                           'failed_items': self.failed_items, 'completed': self.completed, 'message': self.message})
            if ready:
                ready.set()

    def _youtube_queue_worker(self, cfg, params, ready=None, accepted=None):
        terminal = 'error'
        record_id = params['youtube_queue_id']
        try:
            with project_lock(cfg.state_path):
                youtube_queue.begin(cfg, record_id, self.run_id, retry=bool(params.get('queue_retry')))
                if accepted is not None:
                    accepted['value'] = True
                if ready:
                    ready.set()

                def emit(event):
                    summary = event.get('youtube_queue')
                    if summary:
                        with self._lock:
                            self.counts = {'success': summary['success_count'], 'failed': summary['failed_count'],
                                           'skipped': summary['skipped_count'], 'scanned': summary['processed'] + summary['failed_count']}
                            self.completed = summary['success_count'] + summary['skipped_count']
                            self.message = summary['message']
                    self.emit(event)

                with contextlib.redirect_stdout(_QueueSink(self.emit, cfg, sys.stdout)), contextlib.redirect_stderr(_QueueSink(self.emit, cfg, sys.stderr)):
                    record = youtube_queue.run_queue(cfg, record_id, self.run_id, retry=bool(params.get('queue_retry')),
                                                      stop_event=self._stop, on_event=emit)
                terminal = record['status']
                summary = youtube_queue.view(cfg, record, summary=True)
                self.message = summary['message']
                emit({'type': 'queue', 'platform': 'youtube', 'youtube_queue': summary})
        except (Exception, SystemExit) as exc:
            self.message = (str(exc) if isinstance(exc, (StateBusyError, task_records.TaskRecordError)) else
                            'YouTube 队列执行未能完成；已保存进度保留，请从历史手动继续')
        finally:
            with self._lock:
                self.status = terminal
                self.started_at = None
                self.current_video = self.stage = ''
                self.emit({'type': 'status', 'status': terminal, 'platform': 'youtube',
                           'counts': self.counts.copy(), 'message': self.message})
            if ready:
                ready.set()

    def _xiaoetong_queue_worker(self, cfg, params, ready=None, accepted=None):
        terminal = 'error'
        record_id = params['xiaoetong_queue_id']
        try:
            with project_lock(cfg.state_path):
                xiaoetong_queue.begin(cfg, record_id, self.run_id, retry=bool(params.get('queue_retry')), browser=params.get('browser'))
                if accepted is not None:
                    accepted['value'] = True
                if ready:
                    ready.set()

                def emit(event):
                    summary = event.get('xiaoetong_queue')
                    if summary:
                        with self._lock:
                            self.counts = {'success': summary['success_count'], 'failed': summary['failed_count'],
                                           'skipped': summary['skipped_count'], 'scanned': summary['processed'] + summary['failed_count']}
                            self.completed = summary['success_count'] + summary['skipped_count']
                            self.message = summary['message']
                    self.emit(event)

                with contextlib.redirect_stdout(_QueueSink(self.emit, cfg, sys.stdout)), contextlib.redirect_stderr(_QueueSink(self.emit, cfg, sys.stderr)):
                    record = xiaoetong_queue.run_queue(cfg, record_id, self.run_id, retry=bool(params.get('queue_retry')),
                                                      stop_event=self._stop, on_event=emit)
                terminal = record['status']
                summary = xiaoetong_queue.view(cfg, record, summary=True)
                self.message = summary['message']
                emit({'type': 'queue', 'platform': 'xiaoetong', 'xiaoetong_queue': summary})
        except (Exception, SystemExit) as exc:
            self.message = (str(exc) if isinstance(exc, (StateBusyError, task_records.TaskRecordError)) else
                            '小鹅通 队列执行未能完成；已保存进度保留，请从历史手动继续')
        finally:
            with self._lock:
                self.status = terminal
                self.started_at = None
                self.current_video = self.stage = ''
                self.emit({'type': 'status', 'status': terminal, 'platform': 'xiaoetong',
                           'counts': self.counts.copy(), 'message': self.message})
            if ready:
                ready.set()

    def _xiaoetong_collection_worker(self, cfg, params, ready=None, accepted=None):
        terminal = 'error'
        record_id = params['xiaoetong_collection_id']
        try:
            with project_lock(cfg.state_path):
                previous = xiaoetong_collections.payload(xiaoetong_collections.get(cfg, record_id))
                record = xiaoetong_collections.begin(cfg, record_id, self.run_id, browser=params.get('browser'))
                if accepted is not None:
                    accepted['value'] = True
                if ready:
                    ready.set()

                def save(update):
                    stored = xiaoetong_collections.update(cfg, record_id, self.run_id, update)
                    with self._lock:
                        self.stage = 'xiaoetong_collection'
                        self.message = stored['message']
                        self.counts['scanned'] = len(stored['order'])
                        self.emit({'type': 'status', 'status': self.status,
                                   'xiaoetong_collection': xiaoetong_collections.view(stored, record_id, summary=True)})

                try:
                    result = collect_xiaoetong_collection(record['source']['url'], record['browser'],
                        previous=previous, stop_event=self._stop, on_checkpoint=save)
                    terminal = 'done' if result['listing_complete'] else 'stopped' if result['stopped'] else 'partial'
                except (Exception, SystemExit) as exc:
                    result = xiaoetong_collections.payload(xiaoetong_collections.get(cfg, record_id))
                    cleanup_failed = isinstance(exc, BrowserError) and str(exc) == 'session_cleanup_failed'
                    terminal = 'stopped' if self._stop.is_set() and not cleanup_failed else 'error'
                    result.update(listing_complete=False, stopped=terminal == 'stopped',
                                  termination='session_cleanup_failed' if cleanup_failed else 'stopped' if terminal == 'stopped' else 'collection_error',
                                  message='目录任务清理未确认，已保存条目保留；请检查本次浏览器窗口。' if cleanup_failed else
                                          '目录采集已停止，已保存条目保留' if terminal == 'stopped' else
                                          '目录采集未能完成，已保存条目保留；请检查浏览器连接或本地文件后手动重新核对')
                record = xiaoetong_collections.update(cfg, record_id, self.run_id, result, status=terminal)
                self.message = record['message']
                self.counts['scanned'] = len(record['order'])
        except (Exception, SystemExit) as exc:
            terminal = 'error'
            self.message = (str(exc) if isinstance(exc, (StateBusyError, task_records.TaskRecordError)) else
                            '小鹅通目录进度未能保存；已保存条目保留，请检查本地文件后手动重新核对')
        finally:
            with self._lock:
                self.status = terminal
                self.started_at = None
                self.current_video = self.stage = ''
                self.emit({'type': 'status', 'status': terminal, 'platform': 'xiaoetong',
                           'counts': self.counts.copy(), 'message': self.message})
            if ready:
                ready.set()

    def _youtube_collection_worker(self, cfg, params, ready=None, accepted=None):
        terminal = 'error'
        record_id = params['youtube_collection_id']
        try:
            with project_lock(cfg.state_path):
                record = youtube_collections.begin(cfg, record_id, self.run_id)
                if accepted is not None:
                    accepted['value'] = True
                if ready:
                    ready.set()

                def save(update):
                    stored = youtube_collections.update(cfg, record_id, self.run_id, update)
                    with self._lock:
                        self.stage = 'youtube_collection'
                        self.message = stored['message']
                        self.counts['scanned'] = len(stored['items'])
                        self.emit({'type': 'status', 'status': self.status,
                                   'youtube_collection': youtube_collections.view(stored, record_id, summary=True)})

                try:
                    result = (youtube_collections.payload(record) if record['complete'] else
                              collect_youtube_collection(cfg, record['source']['url'],
                                  previous=youtube_collections.payload(record), stop_event=self._stop, on_update=save))
                    terminal = 'done' if result['complete'] else 'stopped' if result['stopped'] else 'error' if result['phase'] == 'error' else 'partial'
                except (Exception, SystemExit):
                    result = youtube_collections.payload(youtube_collections.get(cfg, record_id))
                    result.update(phase='error', complete=False, stopped=False,
                                  message='清单采集未能完成，已保存条目保留；请检查配置和本地文件后手动续采', termination='collection_error')
                record = youtube_collections.update(cfg, record_id, self.run_id, result, status=terminal)
                self.message = record['message']
        except (Exception, SystemExit) as exc:
            terminal = 'error'
            self.message = (str(exc) if isinstance(exc, (StateBusyError, task_records.TaskRecordError)) else
                            'YouTube 清单进度未能保存；已保存条目保留，请检查本地文件后手动续采')
        finally:
            with self._lock:
                self.status = terminal
                self.started_at = None
                self.current_video = self.stage = ''
                self.emit({'type': 'status', 'status': terminal, 'platform': 'youtube',
                           'counts': self.counts.copy(), 'message': self.message})
            if ready:
                ready.set()

    def _douyin_collection_update(self, update):
        record = douyin_collections.update(self._last_cfg, self.douyin_collection['id'], update)
        with self._lock:
            self.douyin_collection = record
            self.message = record['message']
            self.emit({'type': 'status', 'status': self.status})

    def _douyin_worker(self, cfg, params, ready=None, accepted=None):
        terminal = 'error'
        batch = None
        record = None
        collection_bound = False
        collecting = bool(params.get('collection_url') or params.get('collection_record_id'))
        queued = bool(params.get('collection_id') or params.get('collection_queue'))
        try:
            with project_lock(cfg.state_path):
                if not params.get('recheck'):
                    DouyinAccess(cfg.state_path, cfg.request_sleep).check_allowed()
                    if collecting:
                        record = (douyin_collections.get(cfg, params['collection_record_id'])
                                  if params.get('collection_record_id') else
                                  douyin_collections.create(cfg, params['collection_url']))
                        if record['complete']:
                            raise ValueError('该清单已完整，请新建采集以获取更新')
                        self.douyin_collection = record
                        collection_bound = True
                    elif queued:
                        if params.get('collection_id'):
                            douyin_collections.begin_queue(cfg, params['collection_id'], force=bool(params.get('force')),
                                artifact_dir=params.get('artifact_dir', ''))
                        elif not douyin_collections.has_unfinished(cfg):
                            raise ValueError('没有可恢复的抖音整批任务')
                    else:
                        if douyin_collections.has_unfinished(cfg):
                            raise ValueError('已有未完成的抖音整批任务，请继续或仅重试失败项')
                        if params.get('resume') or params.get('retry'):
                            batch = douyin_pending.load_pending(cfg)
                            if not batch:
                                raise ValueError('没有可恢复的抖音批次')
                        else:
                            batch = douyin_pending.prepare_batch(cfg, params.get('targets'),
                                force=bool(params.get('force')), record_id=params.get('task_record_id'))
                        if batch.get('record_id'):
                            params['task_record_id'] = batch['record_id']
                        douyin_records.finish(cfg, batch, 'running', self.run_id, artifact_dir=params.get('artifact_dir'))
                if accepted is not None:
                    accepted['value'] = True
                if ready:
                    ready.set()
                with contextlib.redirect_stdout(_QueueSink(self.emit, cfg, sys.stdout)), contextlib.redirect_stderr(_QueueSink(self.emit, cfg, sys.stderr)):
                    if collecting:
                        result = collect_douyin_list(cfg, record['url'], stop_event=self._stop,
                            on_update=self._douyin_collection_update, previous=record)
                        self._douyin_collection_update(result)
                        self.message = result['message']
                        terminal = ('stopped' if result['stopped'] or self._stop.is_set() else
                                    'done' if result['complete'] else 'incomplete')
                    elif params.get('recheck'):
                        self.emit({'type': 'stage', 'stage': 'recheck', 'current_video': ''})
                        operation = DouyinAccess(cfg.state_path, cfg.request_sleep).snapshot()['operation']
                        if operation and operation['kind'] == 'collection':
                            recheck_collection(cfg, stop_event=self._stop)
                        else:
                            recheck_source(cfg, self._stop, self.emit)
                        terminal = 'idle'
                        self.message = '抖音原操作复验通过；请手动继续或开始新任务。'
                    else:
                        if queued:
                            result = douyin_collections.run_queue(cfg, resume=bool(params.get('resume')),
                                retry=bool(params.get('retry')), stop_event=self._stop,
                                on_event=self.emit, run_id=self.run_id)
                        else:
                            export_options = {}
                            if batch.get('record_id'):
                                saved = douyin_records.get(cfg, batch['record_id'])
                                if directory := saved['run_options']['artifact_dir']:
                                    export_options['artifact_export'] = partial(task_artifacts.export_media,
                                        douyin_pending.restore_config(cfg, batch), directory, saved['id'])
                            result = douyin_runner.run(cfg, batch=None if params.get('resume') or params.get('retry') else batch,
                                resume=bool(params.get('resume')), retry=bool(params.get('retry')),
                                stop_event=self._stop, on_event=self.emit, run_id=self.run_id, **export_options)
                        with self._lock:
                            self.counts, self.failed_items, self.timings = result['counts'], result['failed_items'], result['timings']
                            self.completed = result['completed']
                            self.pause, self.message = result.get('pause'), result.get('message', '')
                            terminal = ('paused' if result.get('paused') else 'stopped' if result['stopped'] or self._stop.is_set()
                                        else 'error' if result.get('error') else 'pending' if result.get('pending_count')
                                        else 'done_with_failures' if result.get('failed_count') else 'done')
                    batch = douyin_pending.load_pending(cfg)
                    self.pending = douyin_pending.summary(batch)
                    if not params.get('recheck') and not collecting and not queued:
                        douyin_records.finish(cfg, batch, terminal, self.run_id)
        except (Exception, SystemExit) as exc:
            if isinstance(exc, DouyinBlocked):
                terminal, self.pause = 'paused', exc.snapshot
            elif self._stop.is_set():
                terminal = 'stopped'
            self.message = pipeline.redact(str(exc), cfg)
            if collection_bound:
                try:
                    saved = {k: self.douyin_collection[k] for k in (
                        'url', 'kind', 'source_id', 'items', 'pages', 'complete', 'stopped', 'message', 'cursor')}
                    if self.douyin_collection['kind'] == 'video_mix':
                        saved['resolved_mix_id'] = self.douyin_collection['resolved_mix_id']
                    saved.update(complete=False, stopped=terminal == 'stopped', message=self.message)
                    self._douyin_collection_update(saved)
                except (ValueError, OSError, StateBusyError):
                    self.message += '；清单保存失败，请检查原文件与备份'
            self.emit({'type': 'log', 'text': f'[错误] {self.message}\n'})
        finally:
            with self._lock:
                self.status, self.started_at, self.stage, self.current_video = terminal, None, '', ''
                self.emit({'type': 'status', 'status': terminal, 'message': self.message, 'counts': self.counts.copy()})
            if ready:
                ready.set()

    def read_events(self, after: int = 0, run_id: str | None = None, timeout: float = 0) -> dict:
        """每个客户端持有自己的 after；读取不会消费共享历史。"""
        with self._condition:
            if timeout and after == self._event_id and (not run_id or run_id == self.run_id):
                self._condition.wait_for(lambda: self._event_id > after or
                                         (run_id is not None and run_id != self.run_id), timeout)
            changed_run = run_id is not None and run_id != self.run_id
            first = self._events[0]["id"] if self._events else self._event_id + 1
            truncated = changed_run or after < first - 1 or after > self._event_id
            events = [event for event in self._events if truncated or event["id"] > after]
            return {"events": copy.deepcopy(events), "run_id": self.run_id,
                    "last_event_id": self._event_id, "truncated": truncated}
