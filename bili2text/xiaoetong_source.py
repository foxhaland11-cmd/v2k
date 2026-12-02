"""已结束小鹅通回放：正常浏览器课时绑定、完整 HLS 校验与原子缓存。"""
from __future__ import annotations

import contextlib
import multiprocessing
import os
from pathlib import Path
import tempfile
import threading
import time

from .browser_list import _BrowserJob
from .downloader import _existing, _MEDIA_FORMATS
from .inputs import media_identity
from . import xiaoetong_browser as browser_client
from .xiaoetong_session import read_metadata


class XiaoetongSourceError(ValueError):
    def __init__(self, message, *, category='source'):
        super().__init__(message)
        self.category = category


def _media_worker(connection):
    from .xiaoetong_media import download
    with connection, open(os.devnull, 'w') as quiet, contextlib.redirect_stdout(quiet), contextlib.redirect_stderr(quiet):
        try:
            payload = connection.recv()
            metadata = payload['metadata']
            cached = _existing(Path(payload['audio_dir']), payload['key'], metadata['duration'])
            if cached:
                connection.send({'audio': {'name': cached.name, 'cached': True}})
                return
            path = Path(payload['staging']) / (payload['key'] + '.ts')
            deadline = time.monotonic() + 1800

            def check():
                if time.monotonic() >= deadline:
                    raise TimeoutError

            download(metadata['media_url'], payload['referer'], metadata['duration'], path, check_stop=check)
            connection.send({'audio': {'name': path.name, 'cached': False}})
        except Exception:
            connection.send({'error': '小鹅通完整媒体取得或校验失败，已有缓存保持不变'})


def _run_media(payload, stop):
    context = multiprocessing.get_context('spawn')
    parent, child = context.Pipe()
    process = context.Process(target=_media_worker, args=(child,), daemon=True)
    job = None
    deadline = time.monotonic() + 1800
    try:
        process.start()
        child.close()
        job = _BrowserJob(process.pid)
        parent.send(payload)
        while time.monotonic() < deadline:
            if stop.is_set():
                raise XiaoetongSourceError('已停止小鹅通取源，已有完整缓存保留', category='stopped')
            if parent.poll(.1):
                result = parent.recv()
                if 'error' in result:
                    raise XiaoetongSourceError(result['error'], category='media')
                return result['audio']
            if not process.is_alive():
                raise XiaoetongSourceError('小鹅通媒体进程意外退出，已有缓存保持不变')
        raise XiaoetongSourceError('小鹅通完整媒体校验超过时限', category='timeout')
    except (EOFError, BrokenPipeError):
        raise XiaoetongSourceError('小鹅通媒体进程意外退出，已有缓存保持不变') from None
    finally:
        parent.close()
        child.close()
        try:
            if job:
                job.close()
        finally:
            if process.pid is not None:
                if process.is_alive():
                    process.terminate()
                process.join(3)
                if process.is_alive():
                    process.kill()
                    process.join(3)
                process.close()


def fetch_source(cfg, target, *, browser, stop_event=None, on_event=None, login_help=False):
    if not isinstance(target, dict) or target != media_identity(target.get('id')) or target['platform'] != 'xiaoetong':
        raise XiaoetongSourceError('小鹅通目标与规范课时身份不一致', category='identity')
    browser_client.identifier(browser)
    stop = stop_event or threading.Event()
    if stop.is_set():
        raise XiaoetongSourceError('已停止小鹅通取源', category='stopped')
    if os.name != 'nt':
        raise XiaoetongSourceError('小鹅通取源目前仅在 Windows 验证', category='environment')
    cfg.ensure_dirs()
    for path in cfg.audio_dir.iterdir():
        if path.stem.casefold() == target['id'].casefold() and (path.stem != target['id'] or path.is_symlink()):
            raise XiaoetongSourceError('小鹅通音频缓存存在大小写冲突或目录链接', category='cache')
    if on_event:
        on_event({'type': 'stage', 'stage': 'source', 'id': target['id'], 'platform': 'xiaoetong'})
    try:
        metadata = read_metadata(target, browser, stop, on_event, login_help=login_help)
    except browser_client.BrowserError as exc:
        if str(exc) == 'stopped':
            raise XiaoetongSourceError('已停止小鹅通取源', category='stopped') from None
        raise XiaoetongSourceError('小鹅通浏览器取源未通过校验：' + str(exc), category='browser') from None
    with tempfile.TemporaryDirectory(dir=cfg.audio_dir, prefix='.' + target['id'] + '-') as staging:
        if on_event:
            on_event({'type': 'stage', 'stage': 'download', 'id': target['id'], 'platform': 'xiaoetong'})
        audio = _run_media({'metadata': metadata, 'referer': target['source_url'], 'key': target['id'],
                            'audio_dir': str(cfg.audio_dir), 'staging': staging}, stop)
        if stop.is_set():
            raise XiaoetongSourceError('已停止小鹅通取源，已有缓存保持不变', category='stopped')
        name = audio.get('name')
        if not isinstance(name, str) or name not in {target['id'] + extension for extension in _MEDIA_FORMATS}:
            raise XiaoetongSourceError('小鹅通缓存结果路径无效', category='cache')
        destination = cfg.audio_dir / name
        source = destination if audio.get('cached') is True else Path(staging) / name
        if source.is_symlink() or destination.is_symlink() or not source.is_file() or not source.stat().st_size:
            raise XiaoetongSourceError('小鹅通缓存结果为空或路径无效', category='cache')
        if audio.get('cached') is not True:
            if name != target['id'] + '.ts':
                raise XiaoetongSourceError('小鹅通缓存结果格式无效', category='cache')
            os.replace(source, destination)
        return dict(target, title=metadata['title'], duration=metadata['duration'], up='', author_id=None,
                    published_at=0, source='audio', segments=None, language='', audio_path=destination)
