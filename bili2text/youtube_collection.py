"""Bounded anonymous YouTube source lists; page checkpoints precede the next request."""
from __future__ import annotations

import contextlib
import copy
import importlib.metadata
import multiprocessing
import os
import re
import shutil
import threading
import time
from urllib.parse import parse_qs, urlsplit

from yt_dlp import YoutubeDL
from yt_dlp.extractor.youtube import YoutubeIE, YoutubeTabIE

from .browser_list import _BrowserJob
from .config import validate_secret
from .downloader import _QuietLogger
from .inputs import media_identity, reject_case_collision
from .network import guard_socket_connections
from .youtube_source import YoutubeSourceError, _LOCKED_YTDLP, _YoutubeUrllibRH, _number, _safe_error

PAGE_STEP, ITEM_STEP, MAX_PAGES, MAX_ITEMS = 8, 500, 80, 5000
CLASSIFY_LIMIT = 20
_SECONDS = 240
_ID = re.compile(r'[A-Za-z0-9_-]{11}')
_CHANNEL = re.compile(r'UC[A-Za-z0-9_-]{22}')


def parse_source(url):
    if not isinstance(url, str) or not 1 <= len(url) <= 2048 or any(ord(c) < 33 for c in url):
        raise ValueError('请填写一个完整的 YouTube 频道或播放列表链接')
    parts = urlsplit(url)
    if parts.scheme != 'https' or parts.netloc not in {'www.youtube.com', 'youtube.com'} or parts.fragment:
        raise ValueError('来源仅支持 HTTPS YouTube 频道或播放列表')
    query = parse_qs(parts.query, keep_blank_values=True)
    path = parts.path.rstrip('/')
    channel = re.fullmatch(r'/(?:@([A-Za-z0-9_.-]+)|channel/(UC[A-Za-z0-9_-]{22}))(?:/videos)?', path)
    if channel and not parts.query:
        key = '@' + channel[1] if channel[1] else channel[2]
        base = '/' + key if channel[1] else '/channel/' + key
        return {'kind': 'channel', 'url': 'https://www.youtube.com' + base + '/videos', 'key': key}
    if (path == '/playlist' and set(query) == {'list'} and len(query['list']) == 1
            and re.fullmatch(r'(?:PL|UU|OLAK5uy_)[A-Za-z0-9_-]{10,120}', query['list'][0])):
        key = query['list'][0]
        return {'kind': 'playlist', 'url': 'https://www.youtube.com/playlist?list=' + key, 'key': key}
    raise ValueError('仅支持频道普通视频 /videos 和固定播放列表；不支持 Shorts、直播标签或动态混合列表')


def initial(url):
    return dict(source=parse_source(url), source_id='', title='', items=[], pages=0, page_limit=0,
                item_limit=0, gaps=0, missing_count=0, listing_complete=False, classification_complete=False,
                complete=False, phase='partial', message='尚未采集', stopped=False, termination='not_started')


def _flags(result):
    result['classification_complete'] = bool(result['items']) and all(row['classification'] != 'unknown' for row in result['items'])
    result['complete'] = result['listing_complete'] and result['classification_complete'] and not result['gaps'] and not result['missing_count'] and not result['stopped']


def _evidence(value):
    tokens, videos = set(), 0
    stack = [value]
    while stack:
        item = stack.pop()
        if isinstance(item, dict):
            for key, data in item.items():
                if key in {'continuationCommand', 'nextContinuationData'} and isinstance(data, dict):
                    token = data.get('token') or data.get('continuation')
                    if isinstance(token, str) and token:
                        tokens.add(token)
                if key in {'videoRenderer', 'gridVideoRenderer', 'playlistVideoRenderer'} and isinstance(data, dict):
                    videos += 1
                if key == 'lockupViewModel' and isinstance(data, dict) and data.get('contentType') == 'LOCKUP_CONTENT_TYPE_VIDEO':
                    videos += 1
                stack.append(data)
        elif isinstance(item, list):
            stack.extend(item)
    return tokens, videos


class _Partial(Exception):
    pass


class _Scan:
    def __init__(self, result, checkpoint):
        self.result, self.checkpoint = result, checkpoint
        self.tokens, self.requested, self.seen = set(), set(), set()
        self.expected = self.received = self.entries = 0
        self.gaps = 0
        self.reason = ''
        self.flushed = True
        self.by_id = {row['id']: row for row in result['items']}
        self.old = set(self.by_id)

    def observe(self, body):
        self.result['pages'] += 1
        self.tokens, self.expected = _evidence(body)
        self.received = 0
        self.flushed = False
        if not self.expected:
            self.reason = 'empty_or_unknown_response'

    def entry(self, entry):
        self.entries += 1
        self.received += 1
        ident = entry.get('id') if isinstance(entry, dict) else None
        if not isinstance(ident, str) or not _ID.fullmatch(ident):
            self.gaps += 1
            return
        target = media_identity('youtube_' + ident)
        reject_case_collision(target['id'], self.by_id)
        self.seen.add(target['id'])
        title = str(entry.get('title') or '')[:512]
        if target['id'] not in self.by_id:
            if len(self.by_id) >= MAX_ITEMS:
                raise _Partial('item_limit')
            row = dict(target, title=title, classification='unknown', reason='unchecked')
            self.result['items'].append(row)
            self.by_id[target['id']] = row
        elif title:
            self.by_id[target['id']]['title'] = title

    def flush(self, full=True):
        if self.flushed:
            return
        if full:
            self.gaps += max(0, self.expected - self.received)
        self.gaps = min(MAX_ITEMS, self.gaps)
        self.result['gaps'] = self.gaps
        _flags(self.result)
        self.checkpoint(self.result)
        self.flushed = True

    def request(self, token):
        self.flush()
        if self.reason:
            raise _Partial(self.reason)
        if self.entries >= self.result['item_limit']:
            raise _Partial('item_limit')
        if token in self.requested:
            raise _Partial('continuation_loop')
        if self.result['pages'] >= self.result['page_limit']:
            raise _Partial('page_limit')
        self.requested.add(token)

    def finish(self, exhausted, reason=''):
        self.flush(full=exhausted)
        reason = reason or self.reason
        if not reason and self.tokens:
            reason = 'continuation_loop' if self.tokens & self.requested else 'unconfirmed_termination'
        if not reason:
            reason = 'natural_end' if exhausted and self.expected and self.result['pages'] else 'item_limit'
        self.result['missing_count'] = len(self.old - self.seen) if exhausted else 0
        if reason == 'natural_end' and self.result['missing_count']:
            reason = 'missing_previous_items'
        if reason == 'natural_end' and self.gaps:
            reason = 'unavailable_entries'
        self.result['listing_complete'] = reason == 'natural_end'
        self.result['termination'] = reason
        self.result['phase'] = 'partial'
        self.result['message'] = '已确认来源末页' if self.result['listing_complete'] else '来源清单尚未完整：' + reason
        _flags(self.result)
        self.checkpoint(self.result)


class _ObservedTab(YoutubeTabIE):
    @classmethod
    def ie_key(cls):
        return 'YoutubeTab'

    def _entries(self, tab, *args, **kwargs):
        source = self.audit.result['source']
        if source['kind'] == 'channel':
            tab_id, _ = self._extract_tab_id_and_name(tab, source['url'])
            if not tab.get('selected') or tab_id != 'videos':
                raise YoutubeSourceError('频道选中标签不是普通视频，旧清单已保留', category='identity')
        self.audit.observe(tab.get('content', {}))
        yield from super()._entries(tab, *args, **kwargs)

    def _extract_response(self, *args, **kwargs):
        token = (kwargs.get('query') or {}).get('continuation')
        if token:
            self.audit.request(token)
        result = super()._extract_response(*args, **kwargs)
        if token:
            data = result.get('continuationContents') if result else None
            if result and not data:
                data = [action.get('appendContinuationItemsAction', {}).get('continuationItems')
                        for key in ('onResponseReceivedActions', 'onResponseReceivedEndpoints')
                        for action in result.get(key, [])]
            self.audit.observe(data)
        return result


def _bind(result, info):
    source = result['source']
    ident = info.get('channel_id') or info.get('id') if source['kind'] == 'channel' else info.get('id')
    valid = isinstance(ident, str) and (_CHANNEL.fullmatch(ident) if source['kind'] == 'channel' else ident == source['key'])
    if not valid or result['source_id'] and result['source_id'] != ident:
        raise YoutubeSourceError('YouTube 清单来源身份不一致，旧清单已保留', category='identity')
    if source['kind'] == 'channel':
        page = urlsplit(info.get('webpage_url') or '')
        if page.hostname not in {'www.youtube.com', 'youtube.com'} or not page.path.rstrip('/').endswith('/videos'):
            raise YoutubeSourceError('频道结果不是普通视频标签，未使用频道根页或 uploads 替代', category='identity')
        if source['key'].startswith('UC') and source['key'] != ident:
            raise YoutubeSourceError('频道身份与请求不符', category='identity')
    result['source_id'] = ident
    result['title'] = str(info.get('title') or '')[:512]


def _classify(ydl, result, checkpoint):
    candidates = [row for row in result['items'] if row['classification'] == 'unknown']
    candidates.sort(key=lambda row: row['reason'] != 'unchecked')
    result['phase'] = 'classifying'
    for row in candidates[:CLASSIFY_LIMIT]:
        failed = False
        try:
            info = ydl.extract_info(row['source_url'], download=False, process=False)
            if not isinstance(info, dict) or info.get('id') != row['video_id']:
                raise YoutubeSourceError('视频身份与清单不一致', category='identity')
            if result['source']['kind'] == 'channel' and info.get('channel_id') != result['source_id']:
                raise YoutubeSourceError('视频所属频道与清单不一致', category='identity')
            if info.get('media_type') == 'video' and info.get('live_status') == 'not_live':
                row.update(classification='ordinary', reason='video_not_live')
            elif info.get('media_type') in {'short', 'livestream'} or info.get('live_status') in {'is_live', 'is_upcoming', 'was_live', 'post_live'}:
                row.update(classification='excluded', reason='short_or_live')
            else:
                row['reason'] = 'unknown_type'
        except Exception:
            row['reason'] = 'metadata_error'
            failed = True
        _flags(result)
        result['message'] = '正在核对普通视频类型'
        checkpoint(result)
        if failed:
            result['termination'] = 'classification_error'
            break
    _flags(result)
    result['phase'] = 'done' if result['complete'] else 'partial'
    if result['complete']:
        result.update(termination='natural_end', message='来源清单和逐条类型已核对完整')
    elif result['listing_complete'] and result['termination'] != 'classification_error':
        result.update(termination='classification_limit', message='来源末页已确认，尚有条目待核对；可手动继续')
    elif result['termination'] == 'classification_error':
        result['message'] = '条目元信息读取失败，已停止本轮请求；未核对条目与清单均保留'
    checkpoint(result)


def _execute(payload, checkpoint):
    if importlib.metadata.version('yt-dlp') != _LOCKED_YTDLP or not shutil.which('node'):
        raise YoutubeSourceError('YouTube 清单需要已验证的 yt-dlp 和 Node', category='environment')
    result = payload['previous']
    options = dict(quiet=True, no_warnings=True, logger=_QuietLogger(), cachedir=False, proxy=payload['proxy'],
                   socket_timeout=20, retries=0, fragment_retries=0, extractor_retries=0,
                   js_runtimes={'node': {}}, remote_components=set(), extract_flat=True, lazy_playlist=True,
                   skip_download=True, noplaylist=False, external_downloader='native', fixup='never', check_formats=False)
    with guard_socket_connections(payload['proxy']), YoutubeDL(options, auto_init=False) as ydl:
        old = ydl.__dict__.pop('_request_director', None)
        if old:
            old.close()
        ydl._request_director = ydl.build_request_director([_YoutubeUrllibRH])
        ydl._request_director.handlers['Urllib'].interval = payload['interval']
        ydl.add_info_extractor(YoutubeIE(ydl))
        tab = _ObservedTab(ydl)
        ydl.add_info_extractor(tab)
        if not result['listing_complete']:
            result.update(page_limit=min(MAX_PAGES, result['page_limit'] + PAGE_STEP),
                          item_limit=min(MAX_ITEMS, result['item_limit'] + ITEM_STEP), pages=0,
                          gaps=0, missing_count=0, phase='scanning', stopped=False, complete=False,
                          termination='scanning', message='正在采集普通视频来源清单')
            scan = tab.audit = _Scan(result, checkpoint)
            info = ydl.extract_info(result['source']['url'], download=False, process=False)
            if not isinstance(info, dict) or info.get('_type') != 'playlist':
                raise YoutubeSourceError('来源没有返回可核验的视频清单', category='identity')
            _bind(result, info)
            checkpoint(result)
            exhausted, reason = False, ''
            try:
                entries = iter(info.get('entries') or ())
                while True:
                    # A known last page may end exactly at the cap; request() forbids another page.
                    at_limit = scan.entries >= result['item_limit']
                    if at_limit and (scan.tokens or not scan.expected or scan.received != scan.expected):
                        break
                    try:
                        entry = next(entries)
                    except StopIteration:
                        exhausted = True
                        break
                    if at_limit:
                        break
                    scan.entry(entry)
            except _Partial as exc:
                reason = str(exc)
            scan.finish(exhausted, reason)
        # Do not continue network requests after source listing failure/limits.
        if result['listing_complete']:
            _classify(ydl, result, checkpoint)
        return result


def _worker(connection):
    with connection, open(os.devnull, 'w') as quiet, contextlib.redirect_stdout(quiet), contextlib.redirect_stderr(quiet):
        try:
            payload = connection.recv()
            def checkpoint(result):
                connection.send({'update': result})
                if connection.recv() != 'saved':
                    raise YoutubeSourceError('清单保存未确认，已停止请求', category='storage')
            connection.send({'result': _execute(payload, checkpoint)})
        except Exception as exc:
            connection.send(_safe_error(exc))


def collect(cfg, url, previous=None, stop_event=None, on_update=None):
    source = parse_source(url)
    result = copy.deepcopy(previous) if previous is not None else initial(url)
    if result['source'] != source:
        raise ValueError('续采来源与原清单不一致')
    stop = stop_event or threading.Event()
    def save():
        _flags(result)
        if on_update:
            on_update(copy.deepcopy(result))
    if os.name != 'nt':
        raise YoutubeSourceError('YouTube 清单进程回收当前仅验证 Windows', category='environment')
    if cfg.youtube_cookie:
        raise YoutubeSourceError('当前 YouTube 清单仅支持匿名模式', category='unsupported')
    proxy = validate_secret('youtube_proxy', cfg.youtube_proxy)
    if not _number(cfg.request_sleep) or cfg.request_sleep > 10:
        raise YoutubeSourceError('YouTube 请求间隔应为 0 到 10 秒', category='config')
    result['stopped'] = False
    if stop.is_set():
        result.update(phase='stopped', stopped=True, message='已停止，未发起来源请求', termination='stopped')
        save()
        return result
    context = multiprocessing.get_context('spawn')
    parent, child = context.Pipe()
    process = context.Process(target=_worker, args=(child,), daemon=True)
    job = None
    try:
        process.start()
        child.close()
        job = _BrowserJob(process.pid)
        parent.send({'previous': result, 'proxy': proxy, 'interval': cfg.request_sleep})
        deadline = time.monotonic() + _SECONDS
        while time.monotonic() < deadline:
            if stop.is_set():
                result.update(phase='stopped', stopped=True, message='已停止采集，已保存的清单和类型核对保留', termination='stopped')
                save()
                return result
            if parent.poll(.1):
                message = parent.recv()
                if 'update' in message:
                    result = message['update']
                    save()
                    parent.send('saved')
                    continue
                if 'result' in message:
                    return message['result']
                if 'error' in message:
                    result.update(phase='error', message=message['error'], termination=message['category'])
                    save()
                    return result
            if not process.is_alive():
                raise YoutubeSourceError('YouTube 清单进程退出，已保存进度保留', category='source')
        raise YoutubeSourceError('本轮采集达到时限，已保存进度保留，可手动继续', category='timeout')
    except (EOFError, BrokenPipeError, YoutubeSourceError) as exc:
        error = _safe_error(exc)
        result.update(phase='error', message=error['error'], termination=error['category'])
        save()
        return result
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
