"""用独立 Edge 会话逐页读取 UP 投稿或指定合集，不直接调用清单接口。"""
from __future__ import annotations

import json
import asyncio
import contextlib
import ctypes
from ctypes import wintypes
import multiprocessing
import os
import ipaddress
from pathlib import Path
import re
import threading
import time
from types import SimpleNamespace
from urllib.parse import parse_qsl, urlsplit

from .config import MAX_MID
from .governance import GovernanceStateError, RequestBlocked, RequestGovernor, _FAILED_POLICIES, browser_has_challenge, has_challenge
from .network import NetworkError, _check_addresses, _resolve, _url_parts


class BrowserListError(ValueError):
    pass


class BrowserListStopped(BrowserListError):
    pass


_HOSTS = frozenset({
    "space.bilibili.com", "www.bilibili.com", "api.bilibili.com",
    "passport.bilibili.com", "api.vc.bilibili.com", "api.live.bilibili.com",
    "data.bilibili.com",
    "s1.hdslb.com", "s2.hdslb.com", "s3.hdslb.com",
    "i0.hdslb.com", "i1.hdslb.com", "i2.hdslb.com",
})
_BV = re.compile(r"BV[0-9A-Za-z]{10}")
_PAGE_TIMEOUT = 180
_PROCESS_TIMEOUT = 390
_CLOSE_TIMEOUT = 5
_DOM = """(action) => {
  const seasonKeys = action?.seasonKeys;
  const allowed = seasonKeys && new Set(seasonKeys);
  const videoId = a => /^\\/video\\/(BV[0-9A-Za-z]{10})\\/?$/.exec(a.pathname)?.[1];
  const root = allowed ? (document.querySelector('main.space-main') || document.querySelector('main') || document.body) :
    document.querySelector('main.space-main.route_uploadVideo .video .video-list') ||
    document.querySelector('#submit-video-list') ||
    document.querySelector('.upload-video .video-list') ||
    document.querySelector('.upload-video');
  if (!root) return {items: [], empty: false, ready: document.readyState !== 'loading'};
  const anchors = [...root.querySelectorAll('a[href]')].filter(a => !allowed || allowed.has(videoId(a)));
  // shortcut: 只识别已知充电徽标或明确文字标签，新标识结构出现时补充选择器。
  const items = anchors.slice(0, 2000).map(a => {
    const card = a.closest('.bili-video-card, .upload-video-card, .small-item, .video-card') || a.closest('.bili-cover-card');
    const title = card && card.querySelector('.bili-video-card__title');
    const badges = card ? [...card.querySelectorAll('[class*="badge"], [class*="tag"], [class*="charge"], [class*="exclusive"]')] : [];
    const charge = !!(card && card.querySelector('.bili-cover-card__tag.charge-tag')) || badges.some(b => !b.matches('a, [class*="title"]') && /^(充电专属|充电专享)$/.test((b.getAttribute('aria-label') || b.getAttribute('alt') || b.textContent || '').trim()));
    return {url: a.href, title: (title?.getAttribute('title') || title?.textContent || a.getAttribute('title') || a.textContent || '').trim().slice(0, 300), charge_only: charge};
  });
  const scope = allowed ? root : root.closest('main.space-main.route_uploadVideo, #page-video, .upload-video') || root.parentElement;
  const visible = e => !!(e && e.getClientRects().length);
  const pagers = [...(scope?.querySelectorAll('.vui_pagenation, .be-pager, .pagination, [role="navigation"][aria-label*="分页"]') || [])];
  const belonging = allowed && pagers.filter(p => {
    if (!visible(p)) return false;
    for (let section = p.parentElement; section && root.contains(section); section = section.parentElement) {
      const ids = [...section.querySelectorAll('a[href]')].map(videoId).filter(Boolean);
      if (ids.length) return ids.some(id => allowed.has(id));
    }
    return false;
  });
  const pager = allowed ? (belonging.length === 1 ? belonging[0] : null) : pagers[0];
  const next = pager && [...pager.querySelectorAll('button, a, li, [role="button"]')].find(e => visible(e) &&
    (e.matches('.be-pager-next') || /^(下一页|下一頁|Next)$/i.test((e.getAttribute('aria-label') || e.textContent || '').trim())));
  const disabled = next && (next.disabled || next.getAttribute('aria-disabled') === 'true' || /(^|[ _-])disabled($|[ _-])/.test(next.className));
  const currentNode = pager && pager.querySelector('[aria-current="page"], .be-pager-item-active');
  const current = currentNode && /^\\d+$/.test(currentNode.textContent.trim()) ? Number(currentNode.textContent.trim()) : 0;
  const totalMatch = pager && (pager.textContent || '').match(/共\\s*(\\d+)\\s*页/);
  const total = totalMatch ? Number(totalMatch[1]) : Math.max(0, ...[...(pager?.querySelectorAll('.vui_pagenation--btn-num') || [])].map(e => /^\\d+$/.test(e.textContent.trim()) ? Number(e.textContent.trim()) : 0));
  const pagination = !next ? 'unknown' : !disabled ? 'next' : current > 0 && total > 0
    ? (current === total ? 'last' : current < total ? 'waiting' : 'unknown') : 'unknown';
  if (action && action.advance) {
    const ids = [...new Set(items.map(i => {try {const u=new URL(i.url); return ['www.bilibili.com','m.bilibili.com'].includes(u.hostname) && /^\\/video\\/(BV[0-9A-Za-z]{10})\\/?$/.exec(u.pathname)?.[1];} catch {return null;}}).filter(Boolean))];
    if (pagination !== 'next' || (allowed ? !ids.length || (current && current !== action.page) :
        JSON.stringify(ids) !== JSON.stringify(action.expected))) return {advanced: false};
    next.click();
    return {advanced: true};
  }
  const empty = root.querySelector('.be-empty, .empty-hint, .empty-state, .bili-empty, .empty');
  return {items, empty: !!empty && /暂无视频|暂无投稿|还没有投稿|还没有发布/.test(empty.textContent),
    ready: document.readyState !== 'loading', pagination, truncated: anchors.length > 2000};
}"""


def browser_list_url(params):
    base = f"https://space.bilibili.com/{params['mid']}"
    if "season_id" in params:
        return f"{base}/lists/{params['season_id']}?type=season"
    return base + "/video"


def parse_page_url(url, *, allow_pagination=False):
    if not isinstance(url, str) or len(url) > 2048:
        raise BrowserListError("请输入 B站 UP 投稿首页或合集详情链接（最多2048字符）")
    try:
        parts = _url_parts(url.strip(), {"space.bilibili.com"})
        match = re.fullmatch(r"/([1-9][0-9]{0,15})(?:/(?:video|upload/video|lists/([1-9][0-9]{0,15})))?/?", parts.path)
        if not match:
            raise BrowserListError("请使用 UP 主投稿首页或具体合集详情链接（/lists/合集编号?type=season）")
        params = {"mid": int(match[1])}
        if params["mid"] > MAX_MID:
            raise BrowserListError(f"UID 不能超过 {MAX_MID}")
        query = parse_qsl(parts.query, keep_blank_values=True, strict_parsing=True)
        if match[2]:
            if [v for k, v in query if k == "type"] != ["season"]:
                raise BrowserListError("合集链接须包含 type=season，请从具体合集详情页复制链接")
            params["season_id"] = int(match[2])
        for key, value in query:
            if key == "type" and match[2]:
                continue
            if key in {"spm_id_from", "from", "from_spmid", "vd_source"}:
                continue
            if key in {"pn", "page"} and (value == "1" or allow_pagination and re.fullmatch(r"[1-9][0-9]{0,8}", value)):
                continue
            raise BrowserListError("采集从首页开始，请移除分页、排序或筛选参数后重试")
        if parts.fragment:
            raise BrowserListError("采集从投稿首页开始，请移除链接中的定位或筛选片段")
        return {**params, "url": browser_list_url(params)}
    except NetworkError:
        raise BrowserListError("请输入使用 HTTPS 的 space.bilibili.com 投稿首页或合集详情链接") from None
    except ValueError as exc:
        if isinstance(exc, BrowserListError):
            raise
        raise BrowserListError("投稿首页链接参数无效") from None


def _items(raw):
    result, seen = [], {}
    for item in raw[:2000]:
        if not isinstance(item, dict):
            continue
        try:
            parts = _url_parts(item.get("url"), {"www.bilibili.com", "m.bilibili.com"})
        except (ValueError, TypeError):
            continue
        match = re.fullmatch(r"/video/(BV[0-9A-Za-z]{10})/?", parts.path)
        if not match:
            continue
        if match[1] in seen:
            if item.get('charge_only') is True:
                seen[match[1]]['charge_only'] = True
            continue
        title = item.get("title")
        record = {"bvid": match[1], "title": title.strip()[:300] if isinstance(title, str) else "",
                  "charge_only": item.get("charge_only") is True}
        result.append(record)
        seen[match[1]] = record
    return result


def _season_page(payload, query, target):
    """只接受当前合集页面自己加载的、页号和条数均吻合的一页清单。"""
    if not isinstance(payload, dict) or not isinstance(payload.get("page"), dict):
        raise BrowserListError("合集响应缺少分页信息，无法确认完整性")
    meta = payload.get("meta") or {}
    if not isinstance(meta, dict) or any(k in meta and str(meta[k]) != str(target[k]) for k in ("mid", "season_id")):
        raise BrowserListError("响应中的合集或博主与输入链接不符，已停止")
    page = payload["page"]
    number, size, total = page.get("page_num"), page.get("page_size"), page.get("total")
    videos = payload.get("archives")
    if (type(number) is not int or number < 1 or str(number) != query.get("page_num", "1")
            or type(size) is not int or not 1 <= size <= 2000 or type(total) is not int or total < 0
            or not isinstance(videos, list) or (number > 1 and (number - 1) * size >= total)
            or len(videos) != min(size, total - (number - 1) * size)):
        raise BrowserListError("合集分页数量或页号异常，无法确认完整清单")
    result = []
    for video in videos:
        if not isinstance(video, dict) or not isinstance(video.get("bvid"), str) or not _BV.fullmatch(video["bvid"]):
            raise BrowserListError("合集内有无法识别的 BV，未确认完整清单")
        result.append({"bvid": video["bvid"],
                       "title": video["title"].strip()[:300] if isinstance(video.get("title"), str) else "",
                       "charge_only": False})
    return number, {"items": result, "size": size, "total": total, "reverse": query.get("sort_reverse", "false"),
                    "last": number * size >= total}


def _pinned_hosts(stop_event):
    hosts = {}
    for host in sorted(_HOSTS):
        if stop_event.is_set():
            raise BrowserListStopped("已停止打开浏览器")
        try:
            addresses = _check_addresses(_resolve(host, 443))
            hosts[host] = addresses[0][4][0]
        except NetworkError:
            if host == "space.bilibili.com":
                raise BrowserListError("无法将投稿页面解析为安全的公网地址") from None
    return hosts


def _profile(root: Path):
    root = root.resolve()
    profile = root / ".local" / "browser-bv"
    if (any(p.is_symlink() or p.is_junction() for p in (profile.parent, profile))
            or not profile.resolve().is_relative_to(root)):
        raise BrowserListError("浏览器会话目录不能指向项目外部或使用目录链接")
    profile.mkdir(parents=True, exist_ok=True)
    return profile


class _BrowserJob:
    """专属 Windows Job：父进程关闭句柄时回收采集进程及全部后代。"""
    def __init__(self, pid):
        class BasicLimits(ctypes.Structure):
            _fields_ = [("process_time", ctypes.c_longlong), ("job_time", ctypes.c_longlong),
                        ("flags", wintypes.DWORD), ("min_working_set", ctypes.c_size_t),
                        ("max_working_set", ctypes.c_size_t), ("active_processes", wintypes.DWORD),
                        ("affinity", ctypes.c_size_t), ("priority", wintypes.DWORD),
                        ("scheduling", wintypes.DWORD)]

        class Limits(ctypes.Structure):
            _fields_ = [("basic", BasicLimits), ("io", ctypes.c_ulonglong * 6),
                        ("process_memory", ctypes.c_size_t), ("job_memory", ctypes.c_size_t),
                        ("peak_process_memory", ctypes.c_size_t), ("peak_job_memory", ctypes.c_size_t)]

        self.kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        self.kernel.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
        self.kernel.CreateJobObjectW.restype = wintypes.HANDLE
        self.kernel.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
        self.kernel.SetInformationJobObject.restype = wintypes.BOOL
        self.kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        self.kernel.OpenProcess.restype = wintypes.HANDLE
        self.kernel.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        self.kernel.AssignProcessToJobObject.restype = wintypes.BOOL
        self.kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        self.kernel.CloseHandle.restype = wintypes.BOOL
        self.handle = self.kernel.CreateJobObjectW(None, None)
        process = None
        try:
            limits = Limits()
            limits.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            if not self.handle or not self.kernel.SetInformationJobObject(self.handle, 9, ctypes.byref(limits), ctypes.sizeof(limits)):
                raise OSError
            process = self.kernel.OpenProcess(0x100 | 0x1, False, pid)
            if not process or not self.kernel.AssignProcessToJobObject(self.handle, process):
                raise OSError
        except OSError:
            self.close()
            raise BrowserListError("无法建立浏览器进程隔离，已取消采集，未启动浏览器") from None
        finally:
            if process:
                self.kernel.CloseHandle(process)

    def close(self):
        if self.handle:
            handle, self.handle = self.handle, None
            if not self.kernel.CloseHandle(handle):
                raise BrowserListError("无法回收浏览器进程隔离句柄")


def _browser_worker(connection, stop_event):
    with connection, open(os.devnull, "w", encoding="utf-8") as quiet:
        with contextlib.redirect_stdout(quiet), contextlib.redirect_stderr(quiet):
            try:
                payload = connection.recv()
                cfg = SimpleNamespace(state_path=Path(payload["state_path"]), sessdata=payload["sessdata"],
                                      bili_jct=payload["bili_jct"], bilibili_proxy=payload["proxy"])
                governor = RequestGovernor(cfg.state_path, run_id=payload["run_id"])

                def forward(data):
                    if data.get("local_state_error"):
                        connection.send({"type": "local_state", "message": data["message"]})
                    else:
                        connection.send({"type": "update", "data": data})

                result = _collect_browser_list(cfg, payload["url"], stop_event=stop_event, governor=governor,
                                               on_update=forward)
                connection.send({"type": "done", "result": result})
            except GovernanceStateError as exc:
                connection.send({"type": "local_state", "message": str(exc)})
            except RequestBlocked as exc:
                connection.send({"type": "blocked", "snapshot": exc.snapshot})
            except BrowserListStopped as exc:
                connection.send({"type": "stopped", "message": str(exc)})
            except BrowserListError as exc:
                connection.send({"type": "error", "message": str(exc)})
            except Exception:
                connection.send({"type": "error", "message": "浏览器采集进程异常，已保留已发现的结果"})


def collect_browser_list(cfg, url, *, stop_event, governor, on_update):
    target = parse_page_url(url)
    governor.check_allowed({"kind": "browser_list", "params": {k: v for k, v in target.items() if k != "url"}})
    if os.name != "nt":
        raise BrowserListError("浏览器采集当前只支持 Windows 的隔离 Edge 进程")
    if cfg.bilibili_proxy:
        raise BrowserListError("浏览器采集首版只支持直连；请先清除并保存 B站代理配置，不会自动更换出口")
    stop_event = stop_event if stop_event is not None else threading.Event()
    context = multiprocessing.get_context("spawn")
    parent, child = context.Pipe()
    child_stop = context.Event()
    process = context.Process(target=_browser_worker, args=(child, child_stop), daemon=True)
    job = None
    last_message = "浏览器未能在限定时间内结束"
    deadline = time.monotonic() + _PROCESS_TIMEOUT
    completed_pages = 0
    close_deadline = None
    try:
        if stop_event.is_set():
            raise BrowserListStopped("已停止浏览器采集")
        process.start()
        child.close()
        job = _BrowserJob(process.pid)
        parent.send({"url": target["url"], "state_path": str(cfg.state_path),
                     "sessdata": cfg.sessdata, "bili_jct": cfg.bili_jct, "proxy": cfg.bilibili_proxy,
                     "run_id": governor.run_id})
        while True:
            if stop_event.is_set() and not child_stop.is_set():
                child_stop.set()
                close_deadline = time.monotonic() + _CLOSE_TIMEOUT
            remaining = min(deadline, close_deadline if close_deadline is not None else deadline) - time.monotonic()
            if remaining <= 0:
                if child_stop.is_set():
                    raise BrowserListStopped("已停止浏览器采集，未正常关闭的专属进程已回收；已发现的 BV 保留")
                snapshot = governor.snapshot()
                if snapshot["paused"]:
                    raise RequestBlocked(dict(snapshot, reason=f"{last_message}；专属浏览器关闭超时，已回收进程；{snapshot['reason']}"))
                raise BrowserListError(f"{last_message}；已达到浏览器关闭/运行时限，专属进程已回收")
            if not parent.poll(min(remaining, 0.1)):
                if not process.is_alive():
                    raise BrowserListError("浏览器采集进程意外退出，已发现的 BV 保留")
                continue
            message = parent.recv()
            if message["type"] == "update":
                data = message["data"]
                last_message = data["message"]
                if data["phase"] == "opening":
                    deadline = min(deadline, time.monotonic() + _PAGE_TIMEOUT + 20)
                elif data["phase"] == "closing" and close_deadline is None:
                    close_deadline = time.monotonic() + _CLOSE_TIMEOUT
                pages = data.get("pages", 0)
                if isinstance(pages, int) and not isinstance(pages, bool) and pages > completed_pages:
                    completed_pages = pages
                    deadline = time.monotonic() + _PAGE_TIMEOUT + 20
                on_update(data)
            elif message["type"] == "blocked":
                raise RequestBlocked(message["snapshot"])
            elif message["type"] == "local_state":
                _FAILED_POLICIES.add(governor._policy_key)
                raise GovernanceStateError(message["message"])
            elif message["type"] == "stopped":
                raise BrowserListStopped(message["message"])
            elif message["type"] == "error":
                raise BrowserListError(message["message"])
            elif message["type"] == "done":
                return message["result"]
    except (EOFError, BrokenPipeError):
        raise BrowserListError("浏览器采集进程意外退出，已发现的 BV 保留") from None
    finally:
        parent.close()
        child.close()
        if job is not None:
            job.close()
        if process.pid is not None:
            process.join(3)
            if process.is_alive():
                process.kill()
                process.join(3)
            if process.is_alive():
                raise BrowserListError("浏览器子进程未能回收，请检查系统权限后重启工作台")
            process.close()


def _collect_browser_list(cfg, url, *, stop_event, governor, on_update):
    return asyncio.run(_collect_browser_list_async(cfg, url, stop_event=stop_event,
                                                 governor=governor, on_update=on_update))


async def _collect_browser_list_async(cfg, url, *, stop_event, governor, on_update):
    stop_event = stop_event if stop_event is not None else threading.Event()
    target = parse_page_url(url)
    season = "season_id" in target
    list_name = "合集" if season else "投稿"
    operation = {"kind": "browser_list", "params": {k: v for k, v in target.items() if k != "url"}}
    governor.check_allowed(operation)
    if cfg.bilibili_proxy:
        raise BrowserListError("浏览器采集首版只支持直连；请先清除并保存 B站代理配置，不会自动更换出口")
    items = []
    pages, complete = 0, False

    def update(phase, message):
        on_update({"phase": phase, "message": message, "items": list(items), "pages": pages, "complete": complete})

    def check_stop():
        if stop_event.is_set():
            raise BrowserListStopped("已停止浏览器采集，已发现的 BV 保留供预览")

    with governor.operation("browser_list", **operation["params"]):
        check_stop()
        hosts = _pinned_hosts(stop_event)
        profile = _profile(cfg.state_path.parent)
        try:
            from playwright.async_api import Error as PlaywrightError, TimeoutError as PlaywrightTimeout, async_playwright
        except ImportError:
            raise BrowserListError("浏览器组件未安装，请按项目锁定依赖安装 Playwright 后重启") from None
        rules = [f"MAP {host} {'[' + ip + ']' if ':' in ip else ip}" for host, ip in hosts.items()]
        rules.append("MAP * ~NOTFOUND")
        failures, starts, pending_lists = [], {}, set()
        body_jobs = set()
        empty_list = False
        last_page_keys = None
        season_pages = {}
        navigation_committed = False
        closing = False

        def fail(exc):
            if not failures:
                failures.append(exc)
                if not isinstance(exc, GovernanceStateError):
                    on_update({"phase": "closing", "message": str(exc), "items": list(items)})
            if isinstance(exc, GovernanceStateError):
                on_update({"phase": "closing", "message": str(exc), "items": list(items), "local_state_error": True})

        def target_list(request):
            parts = urlsplit(request.url)
            pairs = parse_qsl(parts.query, keep_blank_values=True)
            query = dict(pairs)
            if parts.hostname != "api.bilibili.com" or query.get("mid") != str(target["mid"]):
                return False
            if season:
                return (parts.path == "/x/polymer/web-space/seasons_archives_list" and len(pairs) == len(query)
                        and query.get("season_id") == str(target["season_id"]))
            return parts.path == "/x/space/wbi/arc/search"

        async def route_request(route):
            request = route.request
            try:
                check_stop()
                if failures or closing:
                    await route.abort()
                    return
                parts = _url_parts(request.url)
                if request.is_navigation_request() and request.frame == page.main_frame:
                    if (parts.hostname != "space.bilibili.com" or
                            parse_page_url(request.url, allow_pagination=True)["url"] != target["url"]):
                        raise BrowserListError("采集页面离开了目标投稿或合集范围，已停止")
                if parts.hostname not in hosts:
                    try:
                        address = ipaddress.ip_address(parts.hostname)
                    except ValueError:
                        address = None
                    if (address is not None and not address.is_global) or parts.hostname == "localhost":
                        raise NetworkError("拒绝非公网资源")
                    if parts.hostname in _HOSTS or target_list(request):
                        raise NetworkError("必要资源未解析为安全公网地址")
                    await route.abort()
                    return
                if parts.hostname == "data.bilibili.com" and parts.path == "/v2/log/web":
                    await route.abort()
                    return
                if request.resource_type in {"media", "font"}:
                    await route.abort()
                    return
                check_stop()
                if request.resource_type in {"document", "xhr", "fetch"}:
                    governor.check_allowed(operation)
                    starts[request] = time.monotonic()
                    if target_list(request):
                        pending_lists.add(request)
                await route.continue_()
            except (ValueError, RequestBlocked) as exc:
                if isinstance(exc, NetworkError):
                    host = urlsplit(request.url).hostname or "未知"
                    exc = BrowserListError(f"页面需要未允许或不安全的资源域名：{host}，已停止采集")
                fail(exc)
                await route.abort()
            except Exception:
                if not closing:
                    fail(BrowserListError("浏览器资源拦截或发送失败，已停止采集"))

        def on_response(response):
            nonlocal navigation_committed
            if closing:
                return
            try:
                governor.observe(response.url, status=response.status,
                                 retry_after=response.headers.get("retry-after"),
                                 started=starts.get(response.request), diagnostic=False,
                                 challenge=has_challenge(response.headers))
                request = response.request
                if request.is_navigation_request() and request.frame == page.main_frame:
                    if response.status == 200 and parse_page_url(response.url, allow_pagination=True)["url"] == target["url"]:
                        navigation_committed = True
                    elif response.status >= 400:
                        raise BrowserListError(f"投稿页面返回 HTTP {response.status}，未完成采集")
                if request.resource_type in {"document", "xhr", "fetch"} and not closing:
                    job = asyncio.create_task(read_body(response, starts.get(request)))
                    body_jobs.add(job)
                    job.add_done_callback(body_jobs.discard)
                starts.pop(request, None)
            except (ValueError, RequestBlocked) as exc:
                fail(exc)
            except Exception:
                if not closing:
                    fail(BrowserListError("浏览器响应头检查失败，已停止采集"))

        async def read_body(response, started):
            nonlocal empty_list, last_page_keys
            request = response.request
            try:
                body = await response.body()
                if len(body) > 2 * 1024 * 1024:
                    raise BrowserListError("页面数据过大，已停止采集")
                expected_json = "json" in response.headers.get("content-type", "")
                code = None
                if expected_json:
                    try:
                        data = json.loads(body)
                    except (ValueError, UnicodeDecodeError):
                        data = None
                    if (isinstance(data, dict) and isinstance(data.get("code"), int)
                            and not isinstance(data["code"], bool)):
                        code = data["code"]
                governor.observe(response.url, status=response.status, business_code=code,
                                 retry_after=response.headers.get("retry-after"),
                                 started=started,
                                 challenge=browser_has_challenge(response.url, response.headers, body,
                                                                 expected_json=expected_json, payload=data if expected_json else None))
                if not target_list(request):
                    return
                if response.status != 200 or code != 0:
                    if code == -101:
                        raise BrowserListError("独立 Edge 会话未登录，请在采集窗口重新登录。工作台的 SESSDATA 需在配置页单独测试。")
                    raise BrowserListError(f"{list_name}列表未正常返回，请在浏览器中检查登录或访问权限后重试")
                if season:
                    number, info = _season_page(data.get("data"), dict(parse_qsl(urlsplit(request.url).query)), target)
                    first = next(iter(season_pages.values()), None)
                    if first and (any(first[k] != info[k] for k in ("size", "total", "reverse"))
                                  or number in season_pages and season_pages[number] != info):
                        raise BrowserListError("采集过程中合集成员、排序或分页发生变化，请重新采集")
                    season_pages[number] = info
                else:
                    payload = data.get("data")
                    page_data = payload.get("page") if isinstance(payload, dict) else None
                    listing = payload.get("list") if isinstance(payload, dict) else None
                    count = page_data.get("count") if isinstance(page_data, dict) else None
                    videos = listing.get("vlist") if isinstance(listing, dict) else None
                    if (not isinstance(count, int) or isinstance(count, bool) or count < 0
                            or not isinstance(videos, list) or bool(videos) != bool(count)
                            or any(not isinstance(video, dict) or not isinstance(video.get("bvid"), str)
                                   or not _BV.fullmatch(video["bvid"]) for video in videos)):
                        raise BrowserListError("投稿列表结构异常，无法确认页面已正常加载")
                    empty_list = count == 0
                    number = dict(parse_qsl(urlsplit(request.url).query)).get("pn", "1")
                    size = page_data.get("ps")
                    if (count == len(videos) and number == "1") or (
                            re.fullmatch(r"[1-9][0-9]{0,8}", number) and isinstance(size, int)
                            and not isinstance(size, bool) and size > 0 and len(videos) <= size
                            and int(number) * size >= count):
                        last_page_keys = {video["bvid"] for video in videos}
            except (ValueError, RequestBlocked) as exc:
                fail(exc)
            except Exception:
                if not closing:
                    fail(BrowserListError("浏览器响应正文读取失败，未完成风险检查；请检查页面后重试"))
            finally:
                pending_lists.discard(request)

        def on_failed(request):
            starts.pop(request, None)
            if request in pending_lists:
                pending_lists.discard(request)
                fail(BrowserListError("投稿列表请求未完成，已停止采集；请检查浏览器网络状态"))

        update("opening", "正在打开独立 Edge 会话；需要时请在该窗口登录，最多等待180秒")
        try:
            async with async_playwright() as playwright:
                context = await playwright.chromium.launch_persistent_context(
                    str(profile), channel="msedge", headless=False, timeout=10000, chromium_sandbox=True,
                    service_workers="block", accept_downloads=False, offline=True,
                    args=["--no-proxy-server", "--disable-quic", "--disable-background-networking",
                          "--disable-component-update", "--disable-sync", "--host-resolver-rules=" + ", ".join(rules)],
                )
                dom_job = None
                try:
                    restored = list(context.pages)
                    page = await context.new_page()
                    for extra in restored:
                        await extra.close()
                    await context.route("**/*", route_request)
                    await context.route_web_socket("**/*", lambda route: asyncio.create_task(route.close()))
                    context.on("page", lambda popup: asyncio.create_task(popup.close()))
                    context.on("response", on_response)
                    context.on("requestfailed", on_failed)
                    page.on("download", lambda download: asyncio.create_task(download.cancel()))
                    context.set_default_timeout(5000)
                    if cfg.sessdata and not any(cookie["name"] == "SESSDATA" for cookie in
                                               await context.cookies(["https://www.bilibili.com"])):
                        await context.add_cookies([
                            {"name": name, "value": value, "domain": ".bilibili.com", "path": "/",
                             "secure": True, "httpOnly": name == "SESSDATA", "sameSite": "Lax"}
                            for name, value in (("SESSDATA", cfg.sessdata), ("bili_jct", cfg.bili_jct)) if value
                        ])
                    check_stop()
                    await context.set_offline(False)
                    deadline = time.monotonic() + _PAGE_TIMEOUT
                    try:
                        await page.goto(target["url"], wait_until="commit", timeout=2500)
                    except PlaywrightTimeout:
                        pass
                    stable_since = None
                    observed, previous_page, confirmed = None, None, set()
                    update("waiting", f"正在等待{list_name}首页加载；如需登录请在 Edge 窗口完成，加载后自动逐页读取")
                    while time.monotonic() < deadline:
                        check_stop()
                        if failures:
                            raise failures[0]
                        if page.is_closed():
                            raise BrowserListStopped("采集浏览器已关闭，已发现的 BV 保留供预览")
                        page_info = season_pages.get(pages + 1)
                        if dom_job is None and navigation_committed and page.url != "about:blank":
                            if parse_page_url(page.url, allow_pagination=True)["url"] != target["url"]:
                                raise BrowserListError("浏览器不在指定的投稿或合集页，已停止采集")
                            if not season:
                                dom_job = asyncio.create_task(page.evaluate(_DOM))
                            elif page_info is not None:
                                keys = [row["bvid"] for row in page_info["items"]]
                                dom_job = asyncio.create_task(page.evaluate(_DOM, {"seasonKeys": keys}))
                        if dom_job is not None and dom_job.done():
                            dom = dom_job.result()
                            dom_job = None
                            if dom.get("truncated") is True:
                                raise BrowserListError("当前页链接数量超出安全读取范围，未确认采集完整；已保留之前的 BV")
                            found = _items(dom.get("items", []))
                            if season:
                                # 合集响应决定成员与顺序；页面只补充明确的充电徽标和翻页控件。
                                charged = {row["bvid"] for row in found if row["charge_only"]}
                                found = [dict(row, charge_only=row["bvid"] in charged) for row in page_info["items"]]
                                if page_info["last"]:
                                    dom["pagination"] = "last"
                                elif dom.get("pagination") == "last":
                                    dom["pagination"] = "unknown"
                            fingerprint = tuple(item["bvid"] for item in found)
                            existing = {item["bvid"]: item for item in items}
                            if not season and previous_page is not None:
                                if not fingerprint or fingerprint == previous_page:
                                    await asyncio.sleep(0.25)
                                    continue
                                if fingerprint in confirmed:
                                    raise BrowserListError("翻页后返回已读取的重复页，已停止并保留结果；未确认全部投稿")
                                if not any(key not in existing for key in fingerprint):
                                    raise BrowserListError("翻页后没有新增 BV，已停止并保留结果；未确认全部投稿")
                                previous_page = None
                            if fingerprint != observed:
                                observed = fingerprint
                                stable_since = time.monotonic()
                            changed = False
                            for item in found:
                                if item["bvid"] not in existing:
                                    items.append(item)
                                    existing[item["bvid"]] = item
                                    changed = True
                                elif item["charge_only"] and not existing[item["bvid"]]["charge_only"]:
                                    existing[item["bvid"]]["charge_only"] = True
                                    changed = True
                            if changed:
                                update("collecting", f"累计读取 {len(items)} 条视频，正在确认第 {pages + 1} 页")
                            if (fingerprint and dom.get("ready") is True and not pending_lists and not starts
                                    and not body_jobs
                                    and dom.get("pagination") != "waiting"
                                    and stable_since is not None and time.monotonic() - stable_since >= 2):
                                if not season and fingerprint in confirmed:
                                    raise BrowserListError("投稿分页发生循环，已停止并保留结果；未确认全部投稿")
                                pages += 1
                                confirmed.add(fingerprint)
                                pagination = dom.get("pagination", "unknown")
                                if pagination == "last" or (pagination == "unknown" and set(fingerprint) == last_page_keys):
                                    complete = True
                                    break
                                if pagination != "next":
                                    break
                                check_stop()
                                governor.check_allowed(operation)
                                action = {"advance": True, "expected": list(fingerprint)}
                                if season:
                                    action.update(seasonKeys=list(fingerprint), page=pages)
                                advanced = await page.evaluate(_DOM, action)
                                if failures:
                                    raise failures[0]
                                if advanced.get("advanced") is not True:
                                    raise BrowserListError("下一页控件或投稿内容发生变化，已停止并保留结果；请重试")
                                previous_page = fingerprint
                                observed, stable_since = None, None
                                deadline = time.monotonic() + _PAGE_TIMEOUT
                                update("paging", f"已确认 {pages} 页、{len(items)} 条 BV，正在读取下一页")
                            if (not items and dom.get("ready") is True and not pending_lists and not starts
                                    and not body_jobs
                                    and (page_info["total"] == 0 if season else empty_list or dom.get("empty") is True)):
                                pages, complete = 1, True
                                break
                        await asyncio.sleep(0.25)
                    else:
                        if items:
                            raise BrowserListError(f"已读取 {len(items)} 条 BV，但180秒内未完成新页内容、页面请求与风险确认；已保留结果，未确认全部{list_name}")
                        raise BrowserListError(f"180秒内未找到可确认的{list_name}列表；请检查登录状态或页面结构后重试")
                    if failures:
                        raise failures[0]
                    check_stop()
                except BaseException as exc:
                    if isinstance(exc, GovernanceStateError):
                        fail(exc)
                    reason = failures[0] if failures else exc
                    message = str(reason) if isinstance(reason, (BrowserListError, RequestBlocked, GovernanceStateError)) else "浏览器页面读取失败"
                    update("closing", f"{message}；正在关闭专属浏览器")
                    raise
                else:
                    update("closing", "采集已完成，正在关闭专属浏览器")
                finally:
                    closing = True
                    jobs = [job for job in (dom_job, *body_jobs) if job is not None]
                    for job in jobs:
                        job.cancel()
                    await asyncio.gather(*jobs, return_exceptions=True)
                    await context.close()
        except PlaywrightError:
            if failures:
                raise failures[0]
            check_stop()
            if "page" in locals() and page.is_closed():
                raise BrowserListStopped("采集浏览器已关闭，已发现的 BV 保留供预览") from None
            raise BrowserListError("浏览器启动、页面加载或读取失败；请确认已安装 Edge、会话未被占用后重试") from None
        if failures:
            raise failures[0]
        message = (f"已确认 {pages} 页末页，共 {len(items)} 条{list_name}视频" if complete and items else
                   f"已确认目标{list_name}列表为空" if complete else
                   f"已读取 {pages} 页、{len(items)} 条视频；未识别下一页或末页，不代表完整{list_name}清单")
        update("collecting", message)
        return {"url": target["url"], "items": items, "limit_reached": False,
                "pages": pages, "complete": complete, "stopped": False, "message": message}
