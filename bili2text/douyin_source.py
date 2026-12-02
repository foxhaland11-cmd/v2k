"""从正常抖音页面读取当前作品，再校验该作品完整音轨。"""
from __future__ import annotations

import asyncio
import contextlib
from http.cookies import SimpleCookie
import json
import math
import multiprocessing
import os
from pathlib import Path
import tempfile
import threading
import time
from types import SimpleNamespace
from urllib.parse import parse_qs, urljoin, urlsplit

from .browser_list import _BrowserJob
from .config import project_directory
from .douyin_access import DouyinAccess, DouyinBlocked
from .downloader import _valid_audio
from .inputs import _DOUYIN, _canonical, media_identity
from .network import _check_addresses, _resolve, _url_parts, public_session

_PAGE_HOSTS = {'www.douyin.com', 'douyin.com', 'www.iesdouyin.com', 'jingxuan.douyin.com'}
_CAPTURE_SECONDS = 390
# shortcut: 下载及完整解码限时 30 分钟，支持更长作品前需重新校准。
_MEDIA_SECONDS = 1800
# 只允许本轮官方页面实际加载的站点；未知资源关闭，新增入口时再核验。
_BROWSER_HOSTS = _PAGE_HOSTS | {
    'lf-douyin-pc-web.douyinstatic.com', 'lf-douyin-pc-web-back.douyinstatic.com',
    'lf3-cdn-tos.bytegoofy.com', 'lf-security.bytegoofy.com', 'lf3-static.bytednsdoc.com',
    'lf-c-flwb.bytetos.com', 'lf-cdn-tos.bytescm.com', 'lf-static.applogcdn.com',
    'lf-rc1.yhgfb-cn-static.com', 'lf-rc2.yhgfb-cn-static.com', 'lf-ucenter-web.yhgfb-cn-static.com',
    'lf-zt.douyin.com', 'fonts.bytedance.com', 'mssdk.bytedance.com', 'live.douyin.com',
    'p-pc-weboff.byteimg.com', 'p3-pc-sign.douyinpic.com', 'p9-pc-sign.douyinpic.com',
    'p3-pc.douyinpic.com', 'sf1-cdn-tos.douyinstatic.com', 'vcs.zijieapi.com',
    'tnc0-aliec2.zijieapi.com', 'mcs.zijieapi.com', 'mon.zijieapi.com', 'privacy.zijieapi.com',
    'lf3-short.ibytedapm.com',
}


class DouyinSourceError(ValueError):
    def __init__(self, message, *, category='source'):
        super().__init__(message)
        self.category = category


def _target(target):
    if not isinstance(target, dict):
        raise DouyinSourceError('抖音目标格式无效')
    identity = media_identity(target.get('id'))
    if identity['platform'] != 'douyin':
        raise DouyinSourceError('抖音取源不能处理其他平台')
    entry = target.get('entry_url') or identity['source_url']
    p = _url_parts(entry, _PAGE_HOSTS)
    canonical = _canonical(entry)
    if canonical['id'] != identity['id'] or p.query or p.fragment:
        raise DouyinSourceError('取源入口与作品身份不一致')
    return canonical


def _detail(detail, target):
    if not isinstance(detail, dict) or detail.get('aweme_id') != target['video_id']:
        raise DouyinSourceError('平台响应不是当前作品，已停止取源')
    video = detail.get('video')
    if not isinstance(video, dict) or detail.get('images'):
        raise DouyinSourceError('该作品不是支持的视频')
    duration = video.get('duration')
    if type(duration) not in (int, float) or not math.isfinite(duration) or not 0 < duration <= 86400000:
        raise DouyinSourceError('缺少有效完整时长，无法验证媒体完整性')
    author = detail.get('author') or {}
    if not isinstance(author, dict):
        raise DouyinSourceError('抖音作者信息格式无效')
    published = detail.get('create_time')
    metadata = dict(target, title=str(detail.get('desc') or '')[:10000], up=str(author.get('nickname') or '')[:1000],
                    author_id=str(author.get('uid')) if author.get('uid') else None,
                    published_at=published if type(published) is int and published > 0 else None,
                    duration=duration / 1000, segments=None, source='audio')
    # video 下的音轨绑定当前作品，music.play_url 只是配乐，不能使用。
    candidates = []
    audio = video.get('bit_rate_audio') or []
    if not isinstance(audio, list):
        raise DouyinSourceError('抖音音轨信息格式无效')
    for item in audio:
        meta = item.get('audio_meta') if isinstance(item, dict) else None
        if isinstance(meta, dict) and meta.get('media_type') == 'audio':
            urls = meta.get('url_list')
            if isinstance(urls, dict):
                candidates.extend((u, '.m4a') for k in ('main_url', 'backup_url') if isinstance(u := urls.get(k), str))
    if not candidates:
        address = video.get('play_addr_h264') or video.get('play_addr') or {}
        urls = address.get('url_list', []) if isinstance(address, dict) else []
        if isinstance(urls, list):
            candidates.extend((u, '.mp4') for u in urls if isinstance(u, str))
    for url, suffix in candidates:
        parsed = _url_parts(url)
        if parsed.hostname.endswith('.douyinvod.com'):
            return metadata, url, suffix
    raise DouyinSourceError('当前作品没有可安全下载的完整音轨或视频容器')


async def _guard_redirects(page, allowed_hosts, stop, failure):
    # Playwright route 不再次拦截服务端跳转，在响应交给浏览器前逐跳检查 Location。
    from playwright.async_api import Error
    cdp = await page.context.new_cdp_session(page)
    main_frame = (await cdp.send('Page.getFrameTree'))['frameTree']['frame']['id']
    canceled = set()
    def loading_failed(event):
        if event.get('canceled') is True and event.get('errorText') == 'net::ERR_ABORTED':
            canceled.add(event['requestId'])
    cdp.on('Network.loadingFailed', loading_failed)
    await cdp.send('Network.enable')
    jobs = []
    async def paused(event):
        method, args = 'Fetch.continueRequest', {'requestId':event['requestId']}
        essential = True
        try:
            origin = urlsplit(event['request']['url'])
            essential = (event.get('resourceType') == 'Document' and event.get('frameId') == main_frame
                         or origin.hostname == 'www.douyin.com' and origin.path == '/aweme/v1/web/aweme/detail/')
            if stop.is_set() or failure:
                raise ValueError
            if event.get('responseStatusCode') in (301, 302, 303, 307, 308):
                locations = [h['value'] for h in event.get('responseHeaders', []) if h['name'].lower() == 'location']
                if len(locations) != 1:
                    raise ValueError
                _url_parts(urljoin(event['request']['url'], locations[0]), allowed_hosts)
        except (ValueError, KeyError, TypeError):
            if essential and not stop.is_set() and not failure:
                failure.append(DouyinSourceError('抖音页面发生不允许的重定向，已停止取源'))
            method, args['errorReason'] = 'Fetch.failRequest', 'BlockedByClient'
        try:
            await cdp.send(method, args)
        except Exception as exc:
            # 浏览器已明确取消的请求没有可继续的响应，失效 ID 不代表守卫失效。
            if (event.get('networkId') in canceled and isinstance(exc, Error)
                    and str(exc) == 'CDPSession.send: Protocol error (Fetch.continueRequest): Invalid InterceptionId.'):
                return
            if not stop.is_set() and not failure:
                failure.append(DouyinSourceError('抖音重定向检查中断，已关闭页面'))
            with contextlib.suppress(Exception):
                await page.close()
    cdp.on('Fetch.requestPaused', lambda event: jobs.append(asyncio.create_task(paused(event))))
    await cdp.send('Fetch.enable', {'patterns':[{'urlPattern':'*','requestStage':'Response'}]})
    return cdp, jobs


async def _browser(cfg, target, stop):
    from playwright.async_api import async_playwright
    access = DouyinAccess(cfg.state_path, cfg.request_sleep, recheck=cfg.recheck)
    access.set_operation('source', target['entry_url'])
    access.check_allowed()
    hosts = {}
    for host in sorted(_BROWSER_HOSTS):
        if stop.is_set():
            raise DouyinSourceError('已停止打开抖音页面', category='stopped')
        try:
            hosts[host] = _check_addresses(await asyncio.to_thread(_resolve, host, 443))[0][4][0]
        except ValueError:
            if host == urlsplit(target['entry_url']).hostname:
                raise DouyinSourceError('无法安全解析抖音入口') from None
    rules = [f'MAP {h} [{ip}]' if ':' in ip else f'MAP {h} {ip}' for h, ip in hosts.items()]
    rules.append('MAP * ~NOTFOUND')
    failure, found, jobs = [], [], []
    async def route(request_route):
        request = request_route.request
        try:
            if stop.is_set() or failure:
                return await request_route.abort()
            parsed = _url_parts(request.url, hosts)
            if request.resource_type in ('media', 'websocket'):
                return await request_route.abort()
            access.check_allowed()
            if request.resource_type == 'document' or parsed.path == '/aweme/v1/web/aweme/detail/':
                await asyncio.to_thread(access.before_request, request.url)
            await request_route.continue_()
        except ValueError as exc:
            if isinstance(exc, DouyinBlocked): failure.append(exc)
            await request_route.abort()
    async def response(response):
        phase = '状态'
        try:
            parsed = urlsplit(response.url)
            access.observe(status=response.status, retry_after=response.headers.get('retry-after'))
            if parsed.hostname == 'www.douyin.com' and parsed.path == '/aweme/v1/web/aweme/detail/':
                requested = parse_qs(parsed.query, keep_blank_values=True).get('aweme_id', [])
                # 页面同时请求推荐作品，明确属于其他作品的详情不能终止当前取源。
                if len(requested) == 1 and _DOUYIN.fullmatch(requested[0]) and requested[0] != target['video_id']:
                    return
                if response.status != 200:
                    raise DouyinSourceError(f'抖音未返回可读取的视频详情（HTTP {response.status}）', category='permission' if response.status == 403 else 'source')
                if int(response.headers.get('content-length','0')) > 8*1024*1024:
                    raise DouyinSourceError('抖音详情响应超限')
                phase = '正文'
                body = await response.body()
                if len(body) > 8*1024*1024: raise DouyinSourceError('抖音详情响应超限')
                phase = '数据'
                data = json.loads(body)
                if not isinstance(data, dict):
                    raise DouyinSourceError('抖音详情响应格式无效')
                detail = data.get('aweme_detail')
                if isinstance(detail, dict) and detail.get('aweme_id') == target['video_id']:
                    found.append(_detail(detail, target))
        except (ValueError, TypeError) as exc:
            failure.append(exc if isinstance(exc, (DouyinBlocked, DouyinSourceError)) else DouyinSourceError('抖音详情响应格式无效'))
        except Exception as exc:
            if not stop.is_set():
                # 原始异常可能带签名链接或凭据，只返回固定阶段、异常类和状态码。
                failure.append(DouyinSourceError(f'抖音详情读取未完成（{phase} / {type(exc).__name__} / HTTP {response.status}）'))
    async with async_playwright() as p:
        context = await p.chromium.launch_persistent_context(cfg.profile, channel='msedge', headless=False,
            timeout=10000, chromium_sandbox=True, service_workers='block', accept_downloads=False, offline=True,
            args=['--no-proxy-server','--disable-quic','--disable-background-networking','--disable-component-update',
                  '--disable-sync','--host-resolver-rules='+', '.join(rules)])
        redirect_cdp, redirect_jobs = None, []
        try:
            old_pages = list(context.pages)
            page = await context.new_page()
            for old in old_pages: await old.close()
            redirect_cdp, redirect_jobs = await _guard_redirects(page, hosts, stop, failure)
            await context.route('**/*', route)
            await context.route_web_socket('**/*', lambda ws: asyncio.create_task(ws.close()))
            context.on('page', lambda popup: asyncio.create_task(popup.close()))
            context.on('response', lambda r: jobs.append(asyncio.create_task(response(r))))
            if cfg.douyin_cookie:
                cookies = SimpleCookie(cfg.douyin_cookie)
                await context.add_cookies([{'name': k,'value':v.value,'domain':'.douyin.com','path':'/',
                                           'secure':True,'sameSite':'Lax'} for k,v in cookies.items()])
            await context.set_offline(False)
            with contextlib.suppress(Exception):
                await page.goto(target['entry_url'], wait_until='domcontentloaded', timeout=30000)
            deadline = time.monotonic()+150
            while time.monotonic() < deadline:
                if stop.is_set(): raise DouyinSourceError('已停止读取抖音页面', category='stopped')
                if failure: raise failure[0]
                for selector in ('#captcha_container','.captcha_verify_container','iframe[src*="captcha"]'):
                    locator = page.locator(selector)
                    if await locator.count() and await locator.first.is_visible():
                        access.observe(challenge=True)
                if found: return found[0]
                await asyncio.sleep(.25)
            raise DouyinSourceError('未取得当前作品完整媒体；请在抖音专属窗口检查登录或访问权限', category='access')
        finally:
            for job in jobs + redirect_jobs: job.cancel()
            await asyncio.gather(*jobs, *redirect_jobs, return_exceptions=True)
            await context.close()
            if redirect_cdp:
                with contextlib.suppress(Exception):
                    await redirect_cdp.detach()


def _worker(connection, stop):
    with connection, open(os.devnull,'w') as quiet, contextlib.redirect_stdout(quiet), contextlib.redirect_stderr(quiet):
        payload = {'kind':'source'}
        try:
            payload = connection.recv()
            result = (asyncio.run(_browser(SimpleNamespace(**payload['cfg']), payload['target'], stop))
                      if payload['kind'] == 'source' else _media(payload, stop))
            connection.send({'result':result})
        except DouyinBlocked as exc:
            connection.send({'blocked': str(exc), 'snapshot':exc.snapshot})
        except DouyinSourceError as exc:
            connection.send({'error':str(exc),'category':exc.category})
        except Exception:
            connection.send({'error':'抖音取源或媒体校验异常，未取得可验证的完整媒体','category':payload['kind']})


def _run_worker(payload, stop, seconds):
    ctx = multiprocessing.get_context('spawn')
    parent, child = ctx.Pipe()
    child_stop = ctx.Event()
    process = ctx.Process(target=_worker, args=(child,child_stop), daemon=True)
    job = None
    try:
        process.start()
        child.close()
        job = _BrowserJob(process.pid)
        parent.send(payload)
        deadline=time.monotonic()+seconds
        while time.monotonic()<deadline:
            if stop.is_set():
                child_stop.set()
                raise DouyinSourceError('已停止抖音取源，专属进程已回收',category='stopped')
            if parent.poll(.1):
                result=parent.recv()
                if 'blocked' in result: raise DouyinBlocked(result['blocked'], result['snapshot'])
                if 'error' in result: raise DouyinSourceError(result['error'],category=result['category'])
                return result['result']
            if not process.is_alive(): raise DouyinSourceError('抖音取源进程意外退出')
        raise DouyinSourceError('抖音取源或媒体校验超过时限，专属进程已回收',category='timeout')
    except (EOFError, BrokenPipeError):
        raise DouyinSourceError('抖音取源进程意外退出，已有缓存保持不变') from None
    finally:
        child_stop.set()
        parent.close()
        child.close()
        try:
            if job: job.close()
        finally:
            if process.pid is not None:
                if process.is_alive(): process.terminate()
                process.join(3)
                if process.is_alive():
                    process.kill()
                    process.join(3)
                process.close()


def _capture(cfg, target, stop, recheck=False):
    if os.name != 'nt': raise DouyinSourceError('抖音取源当前需要 Windows Edge')
    if cfg.douyin_proxy:
        raise DouyinSourceError('抖音浏览器取源当前仅支持直连；不会自动忽略已配置代理', category='proxy')
    profile = project_directory('.local/browser-douyin')
    profile.mkdir(parents=True, exist_ok=True)
    return _run_worker({'kind':'source','target':target,'cfg':{
        'state_path':str(cfg.state_path),'request_sleep':cfg.request_sleep,'profile':str(profile),
        'douyin_cookie':cfg.douyin_cookie,'recheck':recheck}}, stop, _CAPTURE_SECONDS)


def _media(payload, stop):
    access = DouyinAccess(payload['state_path'], payload['interval'], recheck=payload['recheck'])
    access.set_operation('source', payload['entry_url'])
    access.check_allowed()
    path, temporary = Path(payload['path']), Path(payload['temporary'])
    if path.is_symlink() or temporary.is_symlink():
        raise DouyinSourceError('音频缓存不能是目录链接')
    if _valid_audio(path, payload['duration']):
        return {'cached':True}
    parsed = _url_parts(payload['url'])
    if not parsed.hostname.endswith('.douyinvod.com'):
        raise DouyinSourceError('媒体来源域名无效')
    with public_session('', {parsed.hostname}, governor=access) as session:
        with session.get(payload['url'], headers={'Referer':'https://www.douyin.com/'},
                         stream=True, allow_redirects=False, timeout=30) as response:
            if response.status_code != 200:
                raise DouyinSourceError('抖音媒体地址不可用，请重新取源',category='download')
            size = 0
            with temporary.open('wb') as stream:
                for chunk in response.iter_content(65536):
                    if stop.is_set(): raise DouyinSourceError('已停止下载，未完整缓存已丢弃',category='stopped')
                    size += len(chunk)
                    if size > 4*1024**3: raise DouyinSourceError('抖音媒体超过本机单文件 4GiB 上限')
                    stream.write(chunk)
    if not _valid_audio(temporary, payload['duration']):
        raise DouyinSourceError('音轨损坏或时长不完整，未作为成功内容')
    return {'cached':False}


def _store_audio(cfg, target, metadata, url, suffix, stop, recheck):
    path = cfg.audio_dir / (target['id'] + suffix)
    if suffix not in ('.m4a', '.mp4') or path.is_symlink():
        raise DouyinSourceError('音频缓存路径无效')
    with tempfile.TemporaryDirectory(dir=cfg.audio_dir, prefix='.' + target['id'] + '-') as staging:
        temporary = Path(staging) / path.name
        result = _run_worker({'kind':'media', 'state_path':str(cfg.state_path), 'interval':cfg.request_sleep,
            'recheck':recheck, 'entry_url':target['entry_url'], 'path':str(path), 'temporary':str(temporary),
            'duration':metadata['duration'], 'url':url}, stop, _MEDIA_SECONDS)
        source = path if result['cached'] else temporary
        if source.is_symlink() or path.is_symlink() or not source.is_file() or not source.stat().st_size:
            raise DouyinSourceError('抖音媒体结果为空或路径无效')
        if stop.is_set(): raise DouyinSourceError('已停止保存抖音媒体，已有缓存保持不变',category='stopped')
        if not result['cached']:
            temporary.replace(path)
    return path


def fetch_source(cfg, target, stop_event=None, on_event=None, *, _recheck=False):
    target = _target(target)
    stop = stop_event or threading.Event()
    access = DouyinAccess(cfg.state_path, cfg.request_sleep, recheck=_recheck)
    access.set_operation('source',target['entry_url'])
    access.check_allowed()
    if stop.is_set(): raise DouyinSourceError('已停止抖音取源',category='stopped')
    if on_event: on_event({'type':'stage','stage':'source','id':target['id'],'platform':'douyin'})
    metadata, url, suffix = _capture(cfg,target,stop,_recheck)
    cfg.ensure_dirs()
    if on_event: on_event({'type':'stage','stage':'download','id':target['id'],'platform':'douyin'})
    path = _store_audio(cfg,target,metadata,url,suffix,stop,_recheck)
    return dict(metadata,audio_path=path)


def recheck_source(cfg, stop_event=None, on_event=None):
    access = DouyinAccess(cfg.state_path, cfg.request_sleep, recheck=True)
    original = access.snapshot()
    operation = original['operation']
    if not original['paused'] or operation is None:
        raise DouyinSourceError('没有可复验的抖音原操作')
    access.set_operation(operation['kind'], operation['entry_url'])
    access.check_allowed()
    if operation['kind'] == 'short':
        from .inputs import resolve_short_url
        resolve_short_url(operation['entry_url'], cfg.douyin_proxy, douyin_access=access)
    else:
        fetch_source(cfg, _canonical(operation['entry_url']), stop_event, on_event, _recheck=True)
    return access.complete_recheck(original)
