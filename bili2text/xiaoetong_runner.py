"""小鹅通单课执行；复用既有识别、导出和发布事务。"""
from __future__ import annotations

from functools import partial
import re
import threading
from uuid import uuid4

from .douyin_runner import process_one
from .inputs import media_identity
from .state import State
from .storage import project_lock
from .transcriber import Transcriber
from .xiaoetong_source import XiaoetongSourceError, fetch_source


def run_one(cfg, target, *, browser, force=False, stop_event=None, on_event=None, task_id=None, transcriber=None, login_help=False):
    """重跑同课复用完整缓存；新强制任务保留重做语义。"""
    if not isinstance(target, dict) or target != media_identity(target.get('id')) or target['platform'] != 'xiaoetong':
        raise ValueError('小鹅通单课身份或来源不一致')
    if not isinstance(browser, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,79}', browser):
        raise ValueError('小鹅通 BrowserSkill 浏览器实例无效')
    if type(force) is not bool:
        raise ValueError('强制重跑开关必须是布尔值')
    if type(login_help) is not bool:
        raise ValueError('登录帮助开关必须是布尔值')
    if task_id is not None and (not isinstance(task_id, str) or not re.fullmatch('[0-9a-f]{32}', task_id)):
        raise ValueError('小鹅通任务号无效')
    cfg.__post_init__()
    stop = stop_event or threading.Event()
    with project_lock(cfg.state_path):
        if stop.is_set():
            return dict(id=target['id'], platform='xiaoetong', status='stopped', reason='已停止，未开始处理', stopped=True)
        cfg.ensure_dirs()
        model = transcriber if transcriber is not None else Transcriber(model_size=cfg.asr_model, device=cfg.device, compute_type=cfg.compute_type,
            language=cfg.language, initial_prompt=cfg.initial_prompt, hf_endpoint=cfg.hf_endpoint,
            model_cache_dir=cfg.model_cache_dir, model_source=cfg.model_source)
        try:
            state = State(cfg.state_path)
            previous = state.get(target['id']) or {}
            # 同一任务已提交的稿件可继续；新的 force 任务仍完整重做。
            effective_force = force and not (task_id and previous.get('batch_id') == task_id)
            access_options = {'browser': browser}
            if login_help:
                access_options['login_help'] = True
            result = process_one(cfg, target, state, model, force=effective_force,
                batch_id=task_id or uuid4().hex, stop_event=stop, on_event=on_event,
                source_fetcher=partial(fetch_source, **access_options), stopped_error=XiaoetongSourceError)
        except XiaoetongSourceError as exc:
            if exc.category != 'stopped':
                raise
            return dict(id=target['id'], platform='xiaoetong', status='stopped', reason=str(exc), stopped=True)
        return dict(result, platform='xiaoetong', stopped=False)
