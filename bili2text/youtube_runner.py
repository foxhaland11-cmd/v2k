"""YouTube 单视频执行；复用现有单视频事务，不创建批次待办。"""
from __future__ import annotations

import re
import threading
from uuid import uuid4

from .douyin_runner import process_one
from .inputs import media_identity
from .state import State
from .storage import project_lock
from .transcriber import Transcriber
from .youtube_source import YoutubeSourceError, fetch_source


def run_one(cfg, target, *, force=False, stop_event=None, on_event=None, task_id=None, transcriber=None):
    """重跑同一链接复用有效成品或完整音轨，已有平台待办保持原样。"""
    if not isinstance(target, dict) or target != media_identity(target.get('id')) or target['platform'] != 'youtube':
        raise ValueError('YouTube 单视频身份或来源不一致')
    if type(force) is not bool:
        raise ValueError('强制重跑开关必须是布尔值')
    if task_id is not None and (not isinstance(task_id, str) or not re.fullmatch('[0-9a-f]{32}', task_id)):
        raise ValueError('YouTube 任务号无效')
    cfg.__post_init__()
    stop = stop_event or threading.Event()
    with project_lock(cfg.state_path):
        if stop.is_set():
            return dict(id=target['id'], platform='youtube', status='stopped', reason='已停止，未开始处理', stopped=True)
        cfg.ensure_dirs()
        model = transcriber if transcriber is not None else Transcriber(model_size=cfg.asr_model, device=cfg.device, compute_type=cfg.compute_type,
            language=cfg.language, initial_prompt=cfg.initial_prompt, hf_endpoint=cfg.hf_endpoint,
            model_cache_dir=cfg.model_cache_dir, model_source=cfg.model_source)
        try:
            state = State(cfg.state_path)
            previous = state.get(target['id']) or {}
            # 同一持久任务已提交的待校验稿可继续；新建 force 任务仍完整重做。
            effective_force = force and not (task_id and previous.get('batch_id') == task_id)
            result = process_one(cfg, target, state, model, force=effective_force,
                batch_id=task_id or uuid4().hex, stop_event=stop, on_event=on_event,
                source_fetcher=fetch_source, stopped_error=YoutubeSourceError)
        except YoutubeSourceError as exc:
            if exc.category != 'stopped':
                raise
            return dict(id=target['id'], platform='youtube', status='stopped', reason=str(exc), stopped=True)
        return dict(result, platform='youtube', stopped=False)
