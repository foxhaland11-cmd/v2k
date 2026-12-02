"""YouTube 普通单视频：原语字幕优先，否则下载并验证完整独立音轨。"""
from __future__ import annotations

import contextlib
import importlib.metadata
import json
import math
import multiprocessing
import os
from pathlib import Path
import re
import shutil
import tempfile
import threading
import time
import urllib.request
from urllib.parse import parse_qs, urlsplit

from yt_dlp import YoutubeDL
from yt_dlp.downloader.http import HttpFD
from yt_dlp.networking._urllib import UrllibRH
from yt_dlp.extractor.youtube import YoutubeIE
from yt_dlp.utils import determine_protocol

from .browser_list import _BrowserJob
from .config import validate_language, validate_secret
from .downloader import _PublicUrllibRH, _QuietLogger, _causes, _existing, _valid_audio
from .exporter import _validate_segments
from .inputs import media_identity
from .models import Segment
from .network import _url_parts, guard_socket_connections, validate_public_url

_LOCKED_YTDLP = '2026.10.21'
_SOURCE_SECONDS = 240
_TOTAL_SECONDS = 1800
_MAX_BYTES = 4 * 1024**3
_CAPTION_BYTES = 5 * 1024**2
_HOSTS = ('youtube.com', 'googlevideo.com', 'youtubei.googleapis.com', 'ytimg.com')


class YoutubeSourceError(ValueError):
    def __init__(self, message, *, category='source', http_status=None):
        super().__init__(message)
        self.category = category
        self.http_status = http_status


def _target(target):
    if not isinstance(target, dict):
        raise YoutubeSourceError('YouTube 目标格式无效')
    identity = media_identity(target.get('id'))
    if identity['platform'] != 'youtube' or target != identity:
        raise YoutubeSourceError('YouTube 目标与规范视频身份不一致')
    return identity


def _number(value, *, positive=False):
    return type(value) in (int, float) and math.isfinite(value) and (value > 0 if positive else value >= 0)


def _metadata(info, target):
    if not isinstance(info, dict) or info.get('id') != target['video_id']:
        raise YoutubeSourceError('平台响应不是当前 YouTube 视频', category='identity')
    if info.get('media_type') != 'video' or info.get('live_status') != 'not_live':
        raise YoutubeSourceError('当前只处理已确认的普通视频；Shorts、直播、回放及未知类型不支持', category='unsupported')
    duration = info.get('duration')
    if not _number(duration, positive=True) or duration > 86400:
        raise YoutubeSourceError('缺少有效完整时长，无法验证 YouTube 媒体', category='metadata')
    values = {}
    for key, value, limit in (('title', info.get('title') or target['video_id'], 10000),
                              ('up', info.get('channel') or info.get('uploader') or '', 1000),
                              ('author_id', info.get('channel_id') or '', 200)):
        if not isinstance(value, str) or len(value) > limit or any(ord(c) < 32 and c not in '\n\t' for c in value):
            raise YoutubeSourceError('YouTube 标题或作者信息格式无效', category='metadata')
        values[key] = value
    published = info.get('timestamp')
    if published is not None and (not _number(published) or published > 253402300799):
        raise YoutubeSourceError('YouTube 发布时间格式无效', category='metadata')
    return dict(target, **values, published_at=published, duration=duration, source='audio', segments=None, language='')


def _endpoint(url):
    parsed = _url_parts(url)
    if not any(parsed.hostname == host or parsed.hostname.endswith('.' + host) for host in _HOSTS):
        raise YoutubeSourceError('YouTube 请求域名不在允许范围', category='network')
    validate_public_url(url)
    return parsed


def _original_audio(info):
    audio_formats = [item for item in (info.get('formats') or [])
                     if isinstance(item, dict) and item.get('acodec') not in (None, 'none')]
    originals = [item for item in audio_formats if item.get('language_preference') == 10]
    if originals:
        languages = {item['language'] for item in originals if isinstance(item.get('language'), str) and item['language']}
        if len(languages) > 1:
            raise YoutubeSourceError('原始音轨语言存在歧义，未选择替代音轨', category='unsupported')
        original = next(iter(languages), None)
    else:
        original = info.get('language')
        if not isinstance(original, str) or not original:
            audio_languages = {item['language'] for item in audio_formats if isinstance(item.get('language'), str) and item['language']}
            if len(audio_languages) > 1:
                return originals, None
            languages = {code.removesuffix('-orig') for code in (info.get('automatic_captions') or {})
                         if isinstance(code, str) and code.endswith('-orig')}
            original = next(iter(languages)) if len(languages) == 1 else None
    return originals, original if isinstance(original, str) and original and not original.endswith('-desc') else None


def _caption_track(info, language):
    wanted = validate_language(language)
    if wanted == 'auto':
        _, original = _original_audio(info)
        # shortcut: 原始语言无法确认时不猜人工翻译字幕，由本地 ASR 自动识别。
        if not original:
            return None
        wanted = original.lower().split('-')[0]
    for kind in ('subtitles', 'automatic_captions'):
        if kind == 'automatic_captions':
            # yt-dlp 的 -orig 是字幕源语言，也可能来自配音音轨。
            _, original = _original_audio(info)
            if not original:
                return None
        tracks = info.get(kind) or {}
        if not isinstance(tracks, dict):
            raise YoutubeSourceError('YouTube 字幕清单无效', category='subtitle')
        candidates = []
        for code, formats in tracks.items():
            if not isinstance(code, str) or code == 'live_chat':
                continue
            normalized = code.removesuffix('-orig').lower()
            if wanted != 'auto' and normalized.split('-')[0] != wanted:
                continue
            if kind == 'automatic_captions' and normalized.split('-')[0] != original.lower().split('-')[0]:
                continue
            if not isinstance(formats, list):
                raise YoutubeSourceError('YouTube 字幕格式清单无效', category='subtitle')
            originals = []
            for item in formats:
                if not isinstance(item, dict) or not isinstance(item.get('url'), str):
                    raise YoutubeSourceError('YouTube 字幕轨无效', category='subtitle')
                parsed = _url_parts(item['url'])
                if 'tlang' not in parse_qs(parsed.query, keep_blank_values=True):
                    originals.append(item)
            if originals:
                chosen = next((item for item in originals if item.get('ext') == 'json3'), None)
                if chosen is None:
                    raise YoutubeSourceError('所选原语字幕缺少支持的 JSON3 格式', category='subtitle')
                candidates.append((not code.endswith('-orig'), normalized, code, chosen['url']))
        if candidates:
            _, normalized, code, url = sorted(candidates)[0]
            parsed = _endpoint(url)
            if (parsed.hostname not in ('youtube.com', 'www.youtube.com') or parsed.path != '/api/timedtext'
                    or parse_qs(parsed.query).get('v') != [info.get('id')]):
                raise YoutubeSourceError('YouTube 字幕端点无效', category='subtitle')
            return {'url': url, 'language': normalized, 'kind': 'manual' if kind == 'subtitles' else 'auto'}
    return None


def _captions(payload, duration):
    if len(payload) > _CAPTION_BYTES:
        raise YoutubeSourceError('YouTube 字幕超过 5MiB 上限', category='subtitle')
    try:
        document = json.loads(payload)
        events = document.get('events') if isinstance(document, dict) else None
        if not isinstance(events, list):
            raise ValueError
        result = []
        for event in events:
            if not isinstance(event, dict):
                raise ValueError
            if 'segs' not in event:
                continue  # JSON3 的窗口/布局事件没有文字。
            chunks = event['segs']
            if not isinstance(chunks, list) or any(not isinstance(s, dict) or not isinstance(s.get('utf8'), str) for s in chunks):
                raise ValueError
            text = ''.join(s['utf8'] for s in chunks).strip()
            if not text:
                continue
            start, length = event.get('tStartMs'), event.get('dDurationMs')
            if not _number(start) or not _number(length, positive=True):
                raise ValueError
            start, end = start / 1000, (start + length) / 1000
            if start >= duration or end > duration + 2:
                raise ValueError
            text = re.sub(r'\s+', ' ', text)
            if any(ord(c) < 32 for c in text):
                raise ValueError
            result.append(Segment(start, min(end, math.floor(duration * 1000) / 1000), text))
        _validate_segments(result)
        if all(s.text.casefold() in ('[music]', '[音乐]', '♪ music ♪', '♪ 音乐 ♪', '（音乐）') for s in result):
            raise ValueError
        return result
    except (ValueError, TypeError, UnicodeError, OverflowError, RecursionError):
        raise YoutubeSourceError('YouTube 字幕为空、格式或时间轴无效；未自动改用音频', category='subtitle') from None


class _EndpointGuard(urllib.request.BaseHandler):
    handler_order = 901

    def __init__(self, owner):
        self.owner = owner

    def https_request(self, request):
        if self.owner.blocked:
            raise self.owner.blocked
        _endpoint(request.full_url)
        with self.owner.request_lock:
            if self.owner.blocked:
                raise self.owner.blocked
            delay = self.owner.interval - (time.monotonic() - self.owner.last_request)
            if delay > 0:
                time.sleep(delay)
            self.owner.last_request = time.monotonic()
        return request

    http_request = https_request

    def https_response(self, request, response):
        if response.code == 416:
            self.owner.blocked = YoutubeSourceError('YouTube 音轨范围请求被拒绝，本次已停止', category='download', http_status=416)
            response.close()
            raise self.owner.blocked
        if response.code in (401, 403, 429):
            self.owner.blocked = YoutubeSourceError('YouTube 要求登录、访问授权或稍后重试；本次已停止',
                                                   category='access' if response.code != 429 else 'rate_limit', http_status=response.code)
            response.close()
            raise self.owner.blocked
        return response

    http_response = https_response


class _YoutubeUrllibRH(_PublicUrllibRH):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.blocked = None
        self.interval = 0.6
        self.last_request = 0
        self.request_lock = threading.Lock()
        self.last_range = None

    def _send(self, request):
        if self.blocked:
            raise self.blocked
        value = request.headers.get('Range')
        if value is not None:
            match = re.fullmatch(r'bytes=([0-9]+)-([0-9]+)', value)
            if not match or int(match[2]) < int(match[1]):
                raise YoutubeSourceError('YouTube 音轨范围格式无效', category='download')
            current = (request.url, int(match[1]))
            if self.last_range and current[0] == self.last_range[0] and current[1] <= self.last_range[1]:
                raise YoutubeSourceError('YouTube 音轨下载没有进展，本次已停止', category='download')
            self.last_range = current
        return UrllibRH._send(self, request)

    def _create_instance(self, *args, **kwargs):
        opener = super()._create_instance(*args, **kwargs)
        opener.add_handler(_EndpointGuard(self))
        return opener


class _LimitedAudioFile:
    def __init__(self, stream):
        self.stream = stream

    def __getattr__(self, name):
        return getattr(self.stream, name)

    def write(self, data):
        # HttpFD 的 max_filesize 只检查声明长度，实际写入仍需独立限制。
        if self.stream.tell() + len(data) > _MAX_BYTES:
            raise YoutubeSourceError('YouTube 音频超过 4GiB 上限', category='download')
        return self.stream.write(data)


class _YoutubeHttpFD(HttpFD):
    def sanitize_open(self, filename, open_mode):
        return _LimitedAudioFile(open(filename, 'xb' if open_mode == 'wb' else open_mode)), filename


def _audio(ydl, info, metadata, payload):
    key, duration = metadata['id'], metadata['duration']
    directory = Path(payload['audio_dir'])
    cached = _existing(directory, key, duration)
    if cached:
        return {'name': cached.name, 'cached': True}
    formats = info.get('formats')
    if not isinstance(formats, list):
        raise YoutubeSourceError('YouTube 音轨清单无效', category='download')
    candidates = [item for item in formats if isinstance(item, dict) and item.get('vcodec') == 'none'
                  and item.get('acodec') not in (None, 'none') and item.get('ext') in ('m4a', 'webm')
                  and isinstance(item.get('url'), str) and determine_protocol(item) == 'https']
    if not candidates:
        # shortcut: 仅接受完整 HTTPS 独立音轨，支持仅 HLS 视频时需增加完整性验证。
        raise YoutubeSourceError('没有可验证的 HTTPS 独立音轨；当前尚不支持仅 HLS 的视频', category='unsupported')
    # 在完整格式清单确认原语，不能因原轨仅有 HLS 而把剩余 HTTPS 配音当原轨。
    audio_formats = [item for item in formats if isinstance(item, dict) and item.get('acodec') not in (None, 'none')]
    originals, original = _original_audio(info)
    if originals:
        candidates = ([item for item in candidates if item.get('language') == original]
                      if original else [item for item in candidates if item.get('language_preference') == 10])
    elif any(item.get('language') for item in audio_formats):
        if not original:
            raise YoutubeSourceError('音轨的原始语言无法确认，未选择配音替代', category='unsupported')
        candidates = [item for item in candidates if item.get('language') == original]
    if not candidates:
        raise YoutubeSourceError('没有可确认的 HTTPS 原始语言音轨；未改用配音或 HLS', category='unsupported')
    selected = min(candidates, key=lambda item: item.get('abr') if _number(item.get('abr'), positive=True) else 10000)
    parsed = _endpoint(selected['url'])
    if not parsed.hostname.endswith('.googlevideo.com'):
        raise YoutubeSourceError('YouTube 音轨域名无效', category='download')
    path = Path(payload['staging']) / (key + '.' + selected['ext'])
    download = _YoutubeHttpFD(ydl, dict(ydl.params, retries=0, file_access_retries=0, continuedl=False,
                                       nopart=True, noprogress=True, max_filesize=_MAX_BYTES))
    success, _ = download.download(str(path), dict(selected, id=metadata['video_id'], title=metadata['title']))
    if not success:
        raise YoutubeSourceError('YouTube 音轨下载未完成，已有缓存保持不变', category='download')
    if not _valid_audio(path, expected_duration=duration):
        raise YoutubeSourceError('YouTube 音轨损坏或时长不完整，已有缓存保持不变', category='download')
    return {'name': path.name, 'cached': False}


def _extract(payload, connection):
    if importlib.metadata.version('yt-dlp') != _LOCKED_YTDLP or not shutil.which('node'):
        raise YoutubeSourceError('YouTube 取源需要已验证的 yt-dlp 版本和 Node 运行时', category='environment')
    options = {'quiet': True, 'no_warnings': True, 'logger': _QuietLogger(), 'cachedir': False,
               'proxy': payload['proxy'], 'socket_timeout': 20, 'retries': 0, 'fragment_retries': 0,
               'extractor_retries': 0, 'js_runtimes': {'node': {}}, 'remote_components': set(),
               'extract_flat': True, 'skip_download': True, 'noplaylist': True,
               'external_downloader': 'native', 'fixup': 'never', 'check_formats': False}
    with guard_socket_connections(payload['proxy']), YoutubeDL(options, auto_init=False) as ydl:
        previous = ydl.__dict__.pop('_request_director', None)
        if previous:
            previous.close()
        ydl._request_director = ydl.build_request_director([_YoutubeUrllibRH])
        ydl._request_director.handlers['Urllib'].interval = payload['interval']
        ydl.add_info_extractor(YoutubeIE(ydl))
        info = ydl.extract_info(payload['target']['source_url'], download=False, process=False)
        metadata = _metadata(info, payload['target'])
        track = _caption_track(info, payload['language']) if payload['prefer_subtitle'] else None
        if track:
            with ydl.urlopen(track['url']) as response:
                if response.status != 200:
                    raise YoutubeSourceError('YouTube 字幕请求未成功，未自动改用音频', category='subtitle')
                segments = _captions(response.read(_CAPTION_BYTES + 1), metadata['duration'])
            return dict(metadata, segments=segments, language=track['language'],
                        source='subtitle:' + track['language'], subtitle_kind=track['kind'])
        connection.send({'stage': 'download'})
        audio = _audio(ydl, info, metadata, payload)
        ydl.cookiejar.clear()
        return dict(metadata, audio=audio)


def _safe_error(exc):
    for cause in _causes(exc):
        if isinstance(cause, YoutubeSourceError):
            return {'error': str(cause), 'category': cause.category, 'http_status': cause.http_status}
    return {'error': 'YouTube 取源失败，请检查网络、访问权限或运行环境后手动重试', 'category': 'source', 'http_status': None}


def _worker(connection):
    with connection, open(os.devnull, 'w') as quiet, contextlib.redirect_stdout(quiet), contextlib.redirect_stderr(quiet):
        try:
            payload = connection.recv()
            connection.send({'result': _extract(payload, connection)})
        except Exception as exc:
            connection.send(_safe_error(exc))


def _run_worker(payload, stop, on_event):
    context = multiprocessing.get_context('spawn')
    parent, child = context.Pipe()
    process = context.Process(target=_worker, args=(child,), daemon=True)
    job = None
    started = time.monotonic()
    deadline = started + _SOURCE_SECONDS
    try:
        process.start()
        child.close()
        job = _BrowserJob(process.pid)
        parent.send(payload)
        while time.monotonic() < deadline:
            if stop.is_set():
                raise YoutubeSourceError('已停止 YouTube 取源，完整缓存保留', category='stopped')
            if parent.poll(.1):
                message = parent.recv()
                if 'error' in message:
                    raise YoutubeSourceError(message['error'], category=message['category'], http_status=message['http_status'])
                if message.get('stage') == 'download':
                    deadline = started + _TOTAL_SECONDS
                    if on_event:
                        on_event({'type': 'stage', 'stage': 'download', 'id': payload['target']['id'], 'platform': 'youtube'})
                    continue  # 子进程可能已退出，但后续成功消息仍在管道中。
                elif 'result' in message:
                    return message['result']
            if not process.is_alive():
                raise YoutubeSourceError('YouTube 取源进程意外退出，已有缓存保持不变')
        raise YoutubeSourceError('YouTube 取源或完整媒体校验超过时限', category='timeout')
    except (EOFError, BrokenPipeError):
        raise YoutubeSourceError('YouTube 取源进程意外退出，已有缓存保持不变') from None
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


def fetch_source(cfg, target, stop_event=None, on_event=None):
    target = _target(target)
    stop = stop_event or threading.Event()
    if stop.is_set():
        raise YoutubeSourceError('已停止 YouTube 取源', category='stopped')
    if os.name != 'nt':
        raise YoutubeSourceError('YouTube 取源的进程回收目前仅在 Windows 验证', category='environment')
    if cfg.youtube_cookie:
        raise YoutubeSourceError('当前 YouTube 取源仅支持匿名模式，请清空 YouTube Cookie 后重试', category='unsupported')
    proxy = validate_secret('youtube_proxy', cfg.youtube_proxy)
    language = validate_language(cfg.language)
    if not _number(cfg.request_sleep) or cfg.request_sleep > 10:
        raise YoutubeSourceError('YouTube 请求间隔必须是 0 到 10 秒的有限数字', category='config')
    cfg.ensure_dirs()
    for path in cfg.audio_dir.iterdir():
        if path.stem.casefold() == target['id'].casefold() and (path.stem != target['id'] or path.is_symlink()):
            raise YoutubeSourceError('YouTube 音频缓存存在大小写冲突或目录链接', category='cache')
    if on_event:
        on_event({'type': 'stage', 'stage': 'source', 'id': target['id'], 'platform': 'youtube'})
    with tempfile.TemporaryDirectory(dir=cfg.audio_dir, prefix='.' + target['id'] + '-') as staging:
        metadata = _run_worker({'target': target, 'proxy': proxy, 'language': language,
                               'prefer_subtitle': cfg.prefer_subtitle, 'interval': cfg.request_sleep, 'audio_dir': str(cfg.audio_dir),
                               'staging': staging}, stop, on_event)
        if stop.is_set():
            raise YoutubeSourceError('已停止 YouTube 取源，已有缓存保持不变', category='stopped')
        audio = metadata.pop('audio', None)
        if audio:
            name = audio['name']
            if name not in (target['id'] + '.webm', target['id'] + '.m4a'):
                raise YoutubeSourceError('YouTube 缓存结果路径无效', category='cache')
            destination = cfg.audio_dir / name
            source = destination if audio['cached'] else Path(staging) / name
            if source.is_symlink() or destination.is_symlink() or not source.is_file() or not source.stat().st_size:
                raise YoutubeSourceError('YouTube 缓存结果为空或路径无效', category='cache')
            if not audio['cached']:
                os.replace(source, destination)
            metadata['audio_path'] = destination
        return metadata
