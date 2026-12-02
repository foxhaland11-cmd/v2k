"""在正常 Edge 页面逐页确认抖音主页或合集，不直接请求清单接口。"""
from __future__ import annotations

import asyncio
import contextlib
import copy
from http.cookies import SimpleCookie
import json
import multiprocessing
import os
import re
import threading
import time
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

from .browser_list import _BrowserJob
from .config import project_directory
from .douyin_access import DouyinAccess, DouyinBlocked
from .douyin_source import DouyinSourceError, _BROWSER_HOSTS, _guard_redirects
from .inputs import _DOUYIN, media_identity
from .network import _check_addresses, _resolve, _url_parts

MAX_ITEMS = 10000
_PAGE_SECONDS = 180
_PROCESS_SECONDS = 3600
_BODY_LIMIT = 8 * 1024 * 1024
_AUTHOR = re.compile(r"[A-Za-z0-9_-]{1,200}")
_ENDPOINTS = {'author': '/aweme/v1/web/aweme/post/', 'mix': '/aweme/v1/web/mix/aweme/'}


class DouyinListError(ValueError):
    """固定错误提示，不携带平台响应、签名链接或凭据。"""


def parse_source(url):
    if not isinstance(url, str) or len(url) > 2048:
        raise DouyinListError('请输入抖音博主主页或指定合集的 HTTPS 链接')
    p = _url_parts(url.strip(), {'www.douyin.com', 'douyin.com'})
    path = p.path.rstrip('/')
    match = re.fullmatch(r'/user/([A-Za-z0-9_-]{1,200})', path)
    kind = 'author'
    if not match:
        match = re.fullmatch(r'/collection/([0-9]{1,32})(?:/[1-9][0-9]{0,5})?', path)
        kind = 'mix'
    if not match or p.fragment:
        raise DouyinListError('仅支持抖音 /user/ 博主主页或 /collection/ 指定合集')
    query = parse_qs(p.query, keep_blank_values=True)
    if kind == 'author' and 'modal_id' in query:
        modal = query['modal_id']
        if len(modal) != 1 or not _DOUYIN.fullmatch(modal[0]):
            raise DouyinListError('抖音合集弹窗必须包含唯一有效的 modal_id')
        return {'kind': 'video_mix', 'source_id': modal[0],
                'url': 'https://www.douyin.com/user/' + match[1] + '?modal_id=' + modal[0]}
    path = '/user/' + match[1] if kind == 'author' else '/collection/' + match[1] + '/1'
    return {'kind': kind, 'source_id': match[1], 'url': 'https://www.douyin.com' + path}


def _cursor(value):
    if type(value) is int and 0 <= value < 10**32:
        return str(value)
    if isinstance(value, str) and re.fullmatch(r'[0-9]{1,32}', value):
        return str(int(value))
    raise DouyinListError('抖音清单分页游标无效，未确认完整清单')


def _request_cursor(url, target):
    p = _url_parts(url, {'www.douyin.com'})
    if p.path != _ENDPOINTS[target['kind']]:
        return None
    q = parse_qs(p.query, keep_blank_values=True)
    field = 'sec_user_id' if target['kind'] == 'author' else 'mix_id'
    identities = q.get(field, [])
    pattern = _AUTHOR if target['kind'] == 'author' else _DOUYIN
    if len(identities) != 1 or not pattern.fullmatch(identities[0]):
        raise DouyinListError('抖音清单请求未明确当前博主或合集身份')
    if identities[0] != target['source_id']:
        return None
    cursors = q.get('max_cursor' if target['kind'] == 'author' else 'cursor', [])
    if len(cursors) != 1:
        raise DouyinListError('抖音清单请求缺少唯一分页游标')
    return _cursor(cursors[0])


def _page(data, target):
    if not isinstance(data, dict) or type(data.get('status_code')) is not int or data['status_code'] != 0:
        raise DouyinListError('抖音未返回有效清单；请在正常页面检查访问权限')
    more = data.get('has_more')
    if type(more) not in (int, bool) or more not in (0, 1):
        raise DouyinListError('抖音清单没有明确末页标志，未确认完整清单')
    cursor = _cursor(data.get('max_cursor' if target['kind'] == 'author' else 'cursor'))
    raw = data.get('aweme_list')
    if not isinstance(raw, list) or len(raw) > MAX_ITEMS:
        raise DouyinListError('抖音清单条目格式或数量无效')
    items, ids, omitted = [], [], 0
    for row in raw:
        if not isinstance(row, dict) or not isinstance(row.get('aweme_id'), str) or not _DOUYIN.fullmatch(row['aweme_id']):
            raise DouyinListError('抖音清单含无法识别的作品，未确认完整清单')
        identity = media_identity('douyin_' + row['aweme_id'])
        author = row.get('author')
        if not isinstance(author, dict) or not isinstance(author.get('uid'), str) or not _DOUYIN.fullmatch(author['uid']):
            raise DouyinListError('抖音清单作品缺少作者身份')
        if target['kind'] == 'author' and author.get('sec_uid') != target['source_id']:
            raise DouyinListError('抖音清单作品不属于当前博主，已停止采集')
        mix = row.get('mix_info')
        if target['kind'] == 'mix' and mix is not None and (
                not isinstance(mix, dict) or mix.get('mix_id') != target['source_id']):
            raise DouyinListError('抖音清单作品的合集身份不符，已停止采集')
        ids.append(identity['id'])
        if row.get('images'):
            omitted += 1
            continue
        if not isinstance(row.get('video'), dict):
            raise DouyinListError('抖音清单含无法确认的视频类型，已保留部分清单')
        title = row.get('desc') or ''
        published = row.get('create_time')
        if not isinstance(title, str) or (published is not None and (type(published) is not int or not 0 <= published < 10**12)):
            raise DouyinListError('抖音清单作品元数据格式无效')
        items.append({'id': identity['id'], 'video_id': identity['video_id'],
                      'source_url': identity['source_url'],
                      'title': ''.join(c for c in title[:1000] if ord(c) >= 32 and ord(c) != 127),
                      'author_id': author['uid'], 'published_at': published})
    if len(ids) != len(set(ids)):
        raise DouyinListError('抖音单页含重复作品，未确认完整清单')
    if more and not ids:
        raise DouyinListError('抖音返回空的非末页，未确认完整清单')
    return {'items': items, 'ids': ids, 'cursor': cursor, 'last': not more, 'omitted': omitted}


def _detail(data, target, previous_mix_id=None):
    if not isinstance(data, dict) or type(data.get('status_code')) is not int or data['status_code'] != 0:
        raise DouyinListError('抖音弹窗未返回有效作品详情')
    detail = data.get('aweme_detail')
    if not isinstance(detail, dict) or detail.get('aweme_id') != target['source_id']:
        raise DouyinListError('抖音弹窗作品详情身份不符')
    author = detail.get('author')
    sec_uid = urlsplit(target['url']).path.split('/')[-1]
    if not isinstance(author, dict) or author.get('sec_uid') != sec_uid:
        raise DouyinListError('抖音弹窗作品不属于入口博主')
    mix = detail.get('mix_info')
    if not isinstance(mix, dict) or not isinstance(mix.get('mix_id'), str) or not _DOUYIN.fullmatch(mix['mix_id']):
        raise DouyinListError('当前作品没有可验证的所属合集')
    if previous_mix_id is not None and previous_mix_id != mix['mix_id']:
        raise DouyinListError('锚点作品所属合集已变化；已保留旧清单，请新建采集')
    name = mix.get('mix_name')
    if not isinstance(name, str) or not name or len(name) > 200:
        raise DouyinListError('当前合集缺少可验证的页面名称')
    total = (mix.get('statis') or {}).get('updated_to_episode')
    if type(total) is not int or not 1 <= total <= MAX_ITEMS:
        raise DouyinListError('当前合集缺少有效总集数，不能确认完整范围')
    return {'kind': 'mix', 'source_id': mix['mix_id'], 'url': target['url'],
            'name': name, 'author_sec_uid': sec_uid, 'total': total}


def _mix_page(data, page, resolved):
    episodes = {}
    for row in data['aweme_list']:
        mix = row.get('mix_info')
        if not isinstance(mix, dict) or mix.get('mix_id') != resolved['source_id']:
            continue
        statis = mix.get('statis') or {}
        episode, total = statis.get('current_episode'), statis.get('updated_to_episode')
        if (type(episode) is not int or not 1 <= episode <= resolved['total']
                or type(total) is not int or total != resolved['total'] or row.get('images')):
            raise DouyinListError('合集集数范围或作品类型无法验证；已保留部分清单')
        episodes['douyin_' + row['aweme_id']] = episode
    selected = [item for item in page['items'] if item['id'] in episodes]
    if len(episodes) != len(set(episodes.values())) or len(selected) != len(episodes):
        raise DouyinListError('合集当前页集号重复或视频缺失，不能确认完整清单')
    return dict(page, items=selected, ids=list(episodes), scope_ids=page['ids'], episodes=episodes)


def _previous(target, previous):
    result = dict(target, items=[], pages=0, complete=False, stopped=False,
                  message='准备从首页逐页确认清单', cursor='0')
    if target['kind'] == 'video_mix':
        result['resolved_mix_id'] = None
    if previous is None:
        return result
    if not isinstance(previous, dict) or any(previous.get(k) != target[k] for k in ('url', 'kind', 'source_id')):
        raise DouyinListError('续采记录与目标主页或合集不一致')
    if target['kind'] == 'video_mix':
        if 'resolved_mix_id' not in previous or previous['resolved_mix_id'] is not None and (
                not isinstance(previous['resolved_mix_id'], str) or not _DOUYIN.fullmatch(previous['resolved_mix_id'])):
            raise DouyinListError('续采弹窗记录的合集绑定无效')
        result['resolved_mix_id'] = previous['resolved_mix_id']
    items = previous.get('items')
    if not isinstance(items, list) or len(items) > MAX_ITEMS:
        raise DouyinListError('续采记录的作品清单无效')
    seen = set()
    for item in items:
        if not isinstance(item, dict) or set(item) != {'id','video_id','source_url','title','author_id','published_at'}:
            raise DouyinListError('续采记录的作品字段无效')
        identity = media_identity(item['id'])
        if identity['platform'] != 'douyin' or any(item[k] != identity[k] for k in ('video_id','source_url')):
            raise DouyinListError('续采记录的作品身份无效')
        if (identity['id'] in seen or not isinstance(item['title'], str) or len(item['title']) > 1000
                or not isinstance(item['author_id'], str) or not _DOUYIN.fullmatch(item['author_id'])
                or item['published_at'] is not None and (type(item['published_at']) is not int or not 0 <= item['published_at'] < 10**12)):
            raise DouyinListError('续采记录的作品元数据无效')
        seen.add(identity['id'])
    result['items'] = copy.deepcopy(items)
    result['message'] = '从首页重新扫描并去重；旧清单尚未重新确认，不代表完整'
    return result


class _Pages:
    def __init__(self, target, previous=None):
        self.result = _previous(target, previous)
        self.old = self.result['items']
        self.items, self.seen, self.cursors, self.fingerprints = [], set(), set(), set()
        self.scope_seen = set()
        self.expected, self.omitted, self.changed = '0', 0, False

    def accept(self, request_cursor, page):
        if self.result['complete'] or self.changed or request_cursor != self.expected or request_cursor in self.cursors:
            raise DouyinListError('抖音清单分页不连续或重复，未确认完整清单')
        fingerprint = tuple(page.get('scope_ids', page['ids']))
        if fingerprint and (fingerprint in self.fingerprints or not set(fingerprint) - self.scope_seen):
            raise DouyinListError('抖音清单分页循环，已保留结果；未确认完整清单')
        new_scope = self.scope_seen | set(fingerprint)
        if len(new_scope) > MAX_ITEMS:
            raise DouyinListError('抖音来源扫描超过 10000 条上限，未确认完整清单')
        if not page['last'] and (page['cursor'] == request_cursor or page['cursor'] in self.cursors):
            raise DouyinListError('抖音清单游标没有前进，已保留结果')
        fresh = [item for item in page['items'] if item['id'] not in self.seen]
        new_seen = self.seen | set(page['ids'])
        ordered = self.items + fresh
        remaining = [item for item in self.old if item['id'] not in new_seen]
        if len(ordered) + len(remaining) > MAX_ITEMS:
            raise DouyinListError('抖音清单超过 10000 条存储上限，未确认完整清单')
        self.changed = bool(page['last'] and remaining)
        self.items, self.seen, self.scope_seen = ordered, new_seen, new_scope
        self.cursors.add(request_cursor)
        self.fingerprints.add(fingerprint)
        self.expected = page['cursor']
        self.omitted += page['omitted']
        self.result.update(items=copy.deepcopy(ordered + remaining), pages=self.result['pages'] + 1,
                           complete=page['last'] and not self.changed, cursor=page['cursor'],
                           message=('本轮未重新发现部分旧作品，清单发生变化；已保留新旧条目，请新建采集' if self.changed
                                    else '已确认本次可访问视频清单末页' if page['last'] else '已确认当前页，完整清单尚未完成')
                           + (f'；排除 {self.omitted} 条图文作品' if self.omitted else ''))
        return copy.deepcopy(self.result)


async def _wait_login(page, access, stop, failures, result, on_update):
    result.update(complete=False, message='请在专属 Edge 窗口正常登录；最多等待三分钟，已确认清单保留')
    on_update(copy.deepcopy(result))
    deadline = time.monotonic() + _PAGE_SECONDS
    while time.monotonic() < deadline:
        if stop.is_set():
            return dict(result, stopped=True, message='已停止等待登录；已确认清单保留')
        if failures:
            raise failures[0]
        for selector in ('#captcha_container','.captcha_verify_container','iframe[src*="captcha"]'):
            locator = page.locator(selector)
            if await locator.count() and await locator.first.is_visible():
                access.observe(challenge=True)
        gated = page.get_by_text('登录后查看更多作品', exact=True)
        if not await gated.count() or not await gated.first.is_visible():
            return dict(result, message='登录提示已关闭；请手动继续，系统将从首页重新确认清单')
        await asyncio.sleep(.2)
    access.pause('等待登录超时；请在专属会话正常登录后手动复验')


async def _browser(cfg, target, stop, previous, on_update):
    from playwright.async_api import async_playwright
    access = DouyinAccess(cfg.state_path, cfg.request_sleep, recheck=cfg.recheck)
    access.set_operation('collection', target['url'])
    access.check_allowed()
    pages = _Pages(target, previous)
    hosts = {}
    for host in sorted(_BROWSER_HOSTS):
        if stop.is_set():
            pages.result.update(stopped=True, message='已停止采集；已确认清单保留')
            return pages.result
        try:
            hosts[host] = _check_addresses(await asyncio.to_thread(_resolve, host, 443))[0][4][0]
        except ValueError:
            if host == 'www.douyin.com':
                raise DouyinListError('无法安全解析抖音主页或合集')
    rules = [f'MAP {host} [{ip}]' if ':' in ip else f'MAP {host} {ip}' for host, ip in hosts.items()]
    rules.append('MAP * ~NOTFOUND')
    failures, received, jobs = [], [], []
    navigation = target
    scan_target = None if target['kind'] == 'video_mix' else target
    anchor_author = parse_source(target['url'].split('?')[0]) if target['kind'] == 'video_mix' else None
    resolved, generation, request_epochs, episodes = None, 0, {}, {}
    async def route(request_route):
        request = request_route.request
        try:
            if stop.is_set() or failures:
                return await request_route.abort()
            p = _url_parts(request.url, hosts)
            if request.resource_type in ('media', 'websocket'):
                return await request_route.abort()
            access.check_allowed()
            if request.resource_type == 'document':
                if parse_source(request.url) != navigation:
                    raise DouyinListError('采集页面离开了目标博主或合集')
                # Windows 原子替换策略文件时，避免本进程其他请求并发读取。
                access.before_request(request.url)
            elif p.hostname == 'www.douyin.com' and p.path in (*_ENDPOINTS.values(), '/aweme/v1/web/aweme/detail/'):
                request_epochs[request] = generation
                access.before_request(request.url)
            await request_route.continue_()
        except ValueError as exc:
            if isinstance(exc, (DouyinBlocked, DouyinListError)):
                failures.append(exc)
            with contextlib.suppress(Exception):
                await request_route.abort()
        except Exception as exc:
            failures.append(DouyinListError(f'抖音清单请求调度失败（{type(exc).__name__}）'))
            with contextlib.suppress(Exception):
                await request_route.abort()

    async def response(response):
        nonlocal resolved
        epoch = request_epochs.pop(getattr(response, 'request', None), generation)
        try:
            access.observe(status=response.status, retry_after=response.headers.get('retry-after'))
            p = urlsplit(response.url)
            if p.hostname != 'www.douyin.com' or epoch != generation:
                return
            binding = target['kind'] == 'video_mix' and scan_target is None
            detail_response = binding and p.path == '/aweme/v1/web/aweme/detail/'
            post_anchor = binding and p.path == _ENDPOINTS['author']
            if detail_response:
                identity = parse_qs(p.query, keep_blank_values=True).get('aweme_id', [])
                if len(identity) != 1 or not _DOUYIN.fullmatch(identity[0]):
                    raise DouyinListError('抖音弹窗详情请求缺少唯一作品身份')
                if identity[0] != target['source_id']:
                    return
            elif post_anchor:
                if _request_cursor(response.url, anchor_author) is None:
                    return
            elif scan_target is None or p.path != _ENDPOINTS[scan_target['kind']]:
                return
            else:
                cursor = _request_cursor(response.url, scan_target)
                if cursor is None:
                    return
            if response.status != 200:
                raise DouyinListError(f'抖音清单读取失败（HTTP {response.status}）')
            if int(response.headers.get('content-length','0')) > _BODY_LIMIT:
                raise DouyinListError('抖音清单响应超限')
            body = await response.body()
            if len(body) > _BODY_LIMIT:
                raise DouyinListError('抖音清单响应超限')
            if epoch != generation:
                return
            data = json.loads(body)
            if detail_response or post_anchor:
                if post_anchor:
                    _page(data, anchor_author)
                    anchors = [row for row in data['aweme_list'] if row['aweme_id'] == target['source_id']]
                    if not anchors:
                        return
                    data = {'status_code': data['status_code'], 'aweme_detail': anchors[0]}
                bound = pages.result['resolved_mix_id'] or (resolved['source_id'] if resolved else None)
                resolved = _detail(data, target, bound)
            else:
                part = _page(data, scan_target)
                received.append((cursor, _mix_page(data, part, resolved) if resolved else part))
        except (DouyinBlocked, DouyinListError) as exc:
            failures.append(exc)
        except Exception as exc:
            if not stop.is_set():
                failures.append(DouyinListError(f'抖音清单响应无法验证（{type(exc).__name__}）'))

    async with async_playwright() as p:
        context = await p.chromium.launch_persistent_context(cfg.profile, channel='msedge', headless=False,
            timeout=10000, chromium_sandbox=True, service_workers='block', accept_downloads=False, offline=True,
            args=['--no-proxy-server','--disable-quic','--disable-background-networking','--disable-component-update',
                  '--disable-sync','--host-resolver-rules=' + ', '.join(rules)])
        redirect_cdp, redirect_jobs = None, []
        try:
            old_pages = list(context.pages)
            page = await context.new_page()
            for old in old_pages:
                await old.close()
            redirect_cdp, redirect_jobs = await _guard_redirects(page, hosts, stop, failures)
            await context.route('**/*', route)
            await context.route_web_socket('**/*', lambda ws: asyncio.create_task(ws.close()))
            context.on('page', lambda popup: asyncio.create_task(popup.close()))
            context.on('response', lambda r: jobs.append(asyncio.create_task(response(r))))
            if cfg.douyin_cookie:
                cookies = SimpleCookie(cfg.douyin_cookie)
                await context.add_cookies([{'name':k,'value':v.value,'domain':'.douyin.com','path':'/',
                                           'secure':True,'sameSite':'Lax'} for k,v in cookies.items()])
            await context.set_offline(False)
            with contextlib.suppress(Exception):
                await page.goto(target['url'], wait_until='domcontentloaded', timeout=30000)
            deadline, next_scroll = time.monotonic() + _PAGE_SECONDS, 0
            while time.monotonic() < deadline:
                if stop.is_set():
                    pages.result.update(complete=False, stopped=True, message='已停止采集；已确认清单保留')
                    return pages.result
                if failures:
                    raise failures[0]
                if page.url != 'about:blank' and parse_source(page.url) != navigation:
                    raise DouyinListError('采集页面离开了目标博主或合集')
                for selector in ('#captcha_container','.captcha_verify_container','iframe[src*="captcha"]'):
                    locator = page.locator(selector)
                    if await locator.count() and await locator.first.is_visible():
                        access.observe(challenge=True)
                if resolved is not None and scan_target is None:
                    pages.result['resolved_mix_id'] = resolved['source_id']
                    pages.result['message'] = '已验证所属合集；从博主首页确认完整集数范围'
                    on_update(copy.deepcopy(pages.result))
                    # shortcut: 单作者合集须从主页重扫，跨作者或缺集时不宣称完整。
                    navigation = parse_source(target['url'].split('?')[0])
                    scan_target = navigation
                    generation += 1
                    received.clear()
                    with contextlib.suppress(Exception):
                        await page.goto(navigation['url'], wait_until='domcontentloaded', timeout=30000)
                    deadline = time.monotonic() + _PAGE_SECONDS
                    continue
                if received:
                    cursor, data = received.pop(0)
                    if resolved:
                        candidate = dict(episodes)
                        for key, episode in data['episodes'].items():
                            if key in candidate and candidate[key] != episode:
                                raise DouyinListError('合集作品集号发生变化；请新建采集')
                            candidate[key] = episode
                        if len(candidate) != len(set(candidate.values())):
                            raise DouyinListError('合集含重复集号，不能确认完整清单')
                    result = pages.accept(cursor, data)
                    if resolved:
                        episodes = candidate
                        result['items'].sort(key=lambda item: episodes.get(item['id'], MAX_ITEMS + 1))
                        if data['last'] and set(episodes.values()) != set(range(1, resolved['total'] + 1)):
                            result.update(complete=False, message='作者主页已到末页，但合集缺集；已保留部分清单')
                        elif result['complete']:
                            result['message'] = '已确认作者末页及合集从第1集到末集的完整连续范围'
                        pages.result = copy.deepcopy(result)
                    gated = page.get_by_text('登录后查看更多作品', exact=True)
                    if await gated.count() and await gated.first.is_visible():
                        return await _wait_login(page, access, stop, failures, result, on_update)
                    if cfg.recheck:
                        result.update(complete=False, message='原采集入口第一页复验通过；请手动继续完整采集')
                        return result
                    on_update(result)
                    deadline = time.monotonic() + _PAGE_SECONDS
                    if data['last'] or pages.changed:
                        return result
                gated = page.get_by_text('登录后查看更多作品', exact=True)
                if await gated.count() and await gated.first.is_visible():
                    return await _wait_login(page, access, stop, failures, pages.result, on_update)
                if pages.result['pages'] and time.monotonic() >= next_scroll:
                    # 正常页面滚动触发下一页，不构造或重放平台接口请求。
                    await page.evaluate("""() => {
                        window.scrollTo(0, document.documentElement.scrollHeight);
                        for (const node of document.querySelectorAll('main, [role="main"], div')) {
                            const style = getComputedStyle(node);
                            if (/auto|scroll/.test(style.overflowY) && node.scrollHeight > node.clientHeight + 40
                                && node.clientHeight > 100) node.scrollTop = node.scrollHeight;
                        }
                    }""")
                    next_scroll = time.monotonic() + 2
                await asyncio.sleep(.2)
            raise DouyinListError('页面未在限定时间内返回下一页；已保留清单，不能确认全部视频')
        finally:
            for job in jobs + redirect_jobs:
                job.cancel()
            await asyncio.gather(*jobs, *redirect_jobs, return_exceptions=True)
            await context.close()
            if redirect_cdp:
                with contextlib.suppress(Exception):
                    await redirect_cdp.detach()


def _worker(connection, stop):
    with connection, open(os.devnull, 'w') as quiet, contextlib.redirect_stdout(quiet), contextlib.redirect_stderr(quiet):
        try:
            payload = connection.recv()
            def update(result):
                connection.send({'update':result})
                if connection.recv() != 'saved':
                    raise DouyinListError('清单检查点未保存，已停止翻页')
            result = asyncio.run(_browser(SimpleNamespace(**payload['cfg']), payload['target'], stop,
                                          payload['previous'], update))
            connection.send({'result': result})
        except DouyinBlocked as exc:
            connection.send({'blocked':str(exc), 'snapshot':exc.snapshot})
        except DouyinListError as exc:
            connection.send({'error':str(exc)})
        except Exception as exc:
            message = f'抖音清单采集未完成（{type(exc).__name__}）'
            if isinstance(exc, DouyinSourceError):
                reason = str(exc)
                if reason in ('抖音页面发生不允许的重定向，已停止取源', '抖音重定向检查中断，已关闭页面'):
                    message = reason
            with contextlib.suppress(OSError):
                connection.send({'error':message})


def collect_douyin_list(cfg, url, stop_event=None, on_update=None, previous=None, recheck=False):
    target = parse_source(url)
    last = _previous(target, previous)
    access = DouyinAccess(cfg.state_path, cfg.request_sleep, recheck=recheck)
    access.set_operation('collection', target['url'])
    access.check_allowed()
    if cfg.douyin_proxy:
        raise DouyinListError('抖音浏览器采集仅支持直连；不会忽略已配置代理')
    if os.name != 'nt':
        raise DouyinListError('抖音清单采集当前需要 Windows Edge')
    stop = stop_event or threading.Event()
    if stop.is_set():
        return dict(last, stopped=True, message='已停止采集')
    profile = project_directory('.local/browser-douyin')
    profile.mkdir(parents=True, exist_ok=True)
    context = multiprocessing.get_context('spawn')
    parent, child = context.Pipe()
    child_stop = context.Event()
    process = context.Process(target=_worker, args=(child, child_stop), daemon=True)
    job = None
    try:
        process.start()
        child.close()
        job = _BrowserJob(process.pid)
        parent.send({'target':target,'previous':previous,'cfg':{'state_path':str(cfg.state_path),
            'request_sleep':cfg.request_sleep,'profile':str(profile),'douyin_cookie':cfg.douyin_cookie,'recheck':recheck}})
        deadline, close_deadline = time.monotonic() + _PROCESS_SECONDS, None
        while time.monotonic() < deadline:
            if stop.is_set() and close_deadline is None:
                child_stop.set()
                close_deadline = time.monotonic() + 5
            if close_deadline is not None and time.monotonic() >= close_deadline:
                return dict(last, complete=False, stopped=True, message='已停止采集并回收专属进程；已确认清单保留')
            if parent.poll(.1):
                message = parent.recv()
                if 'update' in message:
                    candidate = message['update']
                    _previous(target, candidate)
                    if on_update:
                        on_update(copy.deepcopy(candidate))
                    last = candidate
                    parent.send('saved')
                elif 'blocked' in message:
                    raise DouyinBlocked(message['blocked'], message['snapshot'])
                elif 'error' in message:
                    return dict(last, complete=False, message=message['error'])
                elif 'result' in message:
                    result = message['result']
                    _previous(target, result)
                    return result
                else:
                    raise DouyinListError('抖音采集进程返回无效消息')
            elif not process.is_alive():
                return dict(last, complete=False, message='抖音采集进程意外退出；已确认清单保留')
        return dict(last, complete=False, message='采集达到本轮一小时上限；请手动继续，未确认完整清单')
    except (EOFError, BrokenPipeError):
        return dict(last, complete=False, message='抖音采集进程连接中断；已确认清单保留')
    finally:
        child_stop.set()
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


def recheck_collection(cfg, stop_event=None, on_update=None):
    access = DouyinAccess(cfg.state_path, cfg.request_sleep, recheck=True)
    original = access.snapshot()
    operation = original['operation']
    if not original['paused'] or operation is None or operation['kind'] != 'collection':
        raise DouyinListError('没有可复验的抖音采集操作')
    access.set_operation('collection', operation['entry_url'])
    access.check_allowed()
    result = collect_douyin_list(cfg, operation['entry_url'], stop_event=stop_event, recheck=True)
    if result['stopped'] or result['pages'] != 1 or result['message'] != '原采集入口第一页复验通过；请手动继续完整采集':
        raise DouyinListError('原采集操作尚未通过复验；仍保持暂停')
    if on_update:
        on_update(result)
    return access.complete_recheck(original)
