"""B站媒体下载：独立进程硬超时、完整解码校验及受控网络请求。"""
from __future__ import annotations

import contextlib
import hashlib
import http.client
import io
import json
import math
import multiprocessing
import os
import tempfile
import time
import urllib.request
import urllib.response
import warnings
from http.cookiejar import Cookie
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import av
from yt_dlp import YoutubeDL
from yt_dlp.networking._urllib import RedirectHandler, UrllibRH
from yt_dlp.networking.exceptions import (
    HTTPError as YtdlpHTTPError, ProxyError, RequestError as YtdlpRequestError,
)

from .bili_api import validate_bvid
from .config import validate_secret
from .governance import (BLOCK_BODY_LIMIT, RequestBlocked, RequestGovernor, blocked_api_login,
                         error_category, has_challenge, retry_after_seconds, sessdata_hint)
from .network import NetworkError, guard_socket_connections, validate_public_url

VIDEO_URL = "https://www.bilibili.com/video/{bvid}"
_DOWNLOAD_SECONDS = 600
_FORMAT = "ba[ext=m4a]/ba/b"
_CONTAINER_NOTICE = "没有独立音轨，改为下载含音轨的视频容器；会增加网络流量和磁盘占用，直接解码音轨，不转码。"
_MEDIA_FORMATS = {
    ".m4a": "mov", ".mp4": "mov", ".webm": "matroska", ".mkv": "matroska",
    ".wav": "wav", ".mp3": "mp3", ".aac": "aac", ".ogg": "ogg", ".opus": "ogg",
    ".flv": "flv", ".ts": "mpegts",
}


class DownloadError(RuntimeError):
    def __init__(self, message, *, category="download", http_status=None,
                 business_code=None, retry_after=None):
        super().__init__(message)
        self.category = category
        self.http_status = http_status
        self.business_code = business_code
        self.retry_after = retry_after


def _causes(exc):
    pending, seen = [exc], set()
    while pending and len(seen) < 24:
        item = pending.pop()
        if not isinstance(item, BaseException) or id(item) in seen:
            continue
        seen.add(id(item))
        yield item
        pending.extend((item.__cause__, item.__context__, getattr(item, "cause", None)))
        info = getattr(item, "exc_info", None)
        if isinstance(info, tuple) and len(info) > 1:
            pending.append(info[1])
        pending.extend(getattr(item, "unexpected_errors", ()))


def _valid_audio(path: Path, expected_duration: float | None = None) -> bool:
    if path.suffix.lower() not in _MEDIA_FORMATS or not path.is_file() or not path.stat().st_size:
        return False
    try:
        # 固定本地容器解码器，避免伪媒体触发播放列表中的网络或其他本地文件读取。
        with av.open(str(path), format=_MEDIA_FORMATS[path.suffix.lower()],
                     metadata_errors="ignore", options={"protocol_whitelist": "file"}) as media:
            if not media.streams.audio:
                return False
            stream = media.streams.audio[0]
            declared = (float(stream.duration * stream.time_base) if stream.duration and stream.time_base
                        else media.duration / av.time_base if media.duration else None)
            decoded = 0.0
            for frame in media.decode(audio=0):
                if frame.sample_rate <= 0 or getattr(frame, "is_corrupt", False):
                    return False
                decoded += frame.samples / frame.sample_rate
            if not math.isfinite(decoded) or decoded <= 0:
                return False
            if declared and (not math.isfinite(declared) or abs(decoded - declared) > max(0.1, min(2.0, declared * 0.02))):
                return False
            if not declared and expected_duration is None:
                return False
            if expected_duration is not None:
                tolerance = min(expected_duration * 0.1, max(1.0, min(2.0, expected_duration * 0.02)))
                if abs(decoded - expected_duration) > tolerance:
                    return False
            return True
    except (av.FFmpegError, OSError, ValueError, OverflowError):
        return False


def _existing(out_dir: Path, bvid: str, expected_duration: float | None = None) -> Path | None:
    candidates = []
    for path in out_dir.glob(f"{bvid}.*"):
        if path.stem != bvid:
            if path.stem.casefold() == bvid.casefold():
                raise DownloadError("音频缓存标识存在大小写冲突，请先处理冲突文件")
            continue
        if path.is_symlink() or not path.resolve().is_relative_to(out_dir.resolve()):
            raise DownloadError("音频缓存路径不能链接到其他位置")
        if path.suffix.lower() in _MEDIA_FORMATS and path.is_file():
            candidates.append(path)
    # shortcut: 旧缓存清理失败时按修改时间选最新，需保留跨机时间戳时再增加显式索引。
    for path in sorted(candidates, key=lambda item: item.stat().st_mtime_ns, reverse=True):
        if _valid_audio(path, expected_duration):
            return path
    return None


class _QuietLogger:
    def debug(self, message):
        pass  # 第三方输出可能含 Cookie 或签名 URL，不转发给任务日志。

    warning = error = debug


class _PublicURLHandler(urllib.request.BaseHandler):
    # 在 yt-dlp 解压之后、HTTP 错误/重定向处理之前检查响应。
    handler_order = 900

    def __init__(self, governor=None, owner=None):
        self.governor = governor
        self.owner = owner
        self.login_verified_at = None

    def http_request(self, request):
        url = request.full_url
        if url.startswith("http://"):
            url = "https://" + url[len("http://"):]
            request.full_url = url
        validate_public_url(url, allowed_ports=(443, 4483))
        parsed = urlsplit(url)
        params = dict(parse_qsl(parsed.query, keep_blank_values=True))
        cid = getattr(self.owner, "cid", None)
        if cid is not None and parsed.hostname == "api.bilibili.com" and (
            parsed.path.endswith("/playurl") or parsed.path == "/x/player/wbi/v2"
        ) and params.get("cid") != str(cid):
            raise DownloadError("下载器返回的分 P CID 与原清单不一致，请重试视频", category="parse")
        if self.governor is not None:
            request._governance_started = self.governor.before_request(url)
            if self.owner is not None:
                self.owner.started = request._governance_started
                self.owner.observed = False
            if parsed.hostname == "api.bilibili.com" and "w_rid" in params:
                from yt_dlp.extractor.bilibili import BilibiliBaseIE
                key = BilibiliBaseIE._wbi_key_cache.get("key")
                if not key:
                    raise DownloadError("下载签名密钥缺失，请重试原视频", category="parse")
                params.pop("w_rid", None)
                params["wts"] = str(round(time.time()))
                query = urlencode(sorted(params.items()))
                params["w_rid"] = hashlib.md5((query + key).encode()).hexdigest()
                request.full_url = urlunsplit(parsed._replace(query=urlencode(params)))
        return request

    https_request = http_request

    def http_response(self, request, response):
        parsed = urlsplit(request.full_url)
        saved_login = any(part.strip().startswith("SESSDATA=")
                          for part in request.get_header("Cookie", "").split(";"))
        nav = parsed.hostname == "api.bilibili.com" and parsed.path == "/x/web-interface/nav"
        if self.governor is None and not (saved_login and parsed.hostname == "api.bilibili.com"):
            return response
        code = None
        login_ok = None
        challenge = has_challenge(response.headers)
        host = parsed.hostname
        ctype = response.headers.get("Content-Type", "").lower()
        is_json = host == "api.bilibili.com" and "json" in ctype
        is_html = "html" in ctype
        try:
            if response.code == 412 and self.governor is not None:
                if is_json:
                    try:
                        code, login_ok = blocked_api_login(response.read(BLOCK_BODY_LIMIT + 1), nav=nav)
                    except (OSError, EOFError, http.client.HTTPException):
                        pass
            elif not challenge and (is_json or is_html):
                payload = response.read(2 * 1024 * 1024 + 1)
                if len(payload) > 2 * 1024 * 1024:
                    raise DownloadError("下载元信息超过安全大小限制", category="parse")
                replacement = urllib.response.addinfourl(io.BytesIO(payload), response.headers,
                                                        response.url, response.code)
                replacement.msg = getattr(response, "msg", "")
                response.close()
                response = replacement
                if is_json:
                    try:
                        body = json.loads(payload)
                        candidate = body.get("code") if isinstance(body, dict) else None
                        if isinstance(candidate, int) and not isinstance(candidate, bool):
                            code = candidate
                            data = body.get("data")
                            if nav and code == 0 and isinstance(data, dict) and type(data.get("isLogin")) is bool:
                                login_ok = data["isLogin"]
                    except (ValueError, UnicodeError):
                        pass
                else:
                    challenge = has_challenge(response.headers, payload, expected_json=host == "api.bilibili.com")
            if self.governor is not None:
                self.governor.observe(
                    request.full_url, status=response.code, business_code=code,
                    challenge=challenge,
                    retry_after=response.headers.get("Retry-After"),
                    started=getattr(request, "_governance_started", None), login_ok=login_ok,
                    attempt=getattr(self.owner, "attempt", 1),
                )
            if self.owner is not None:
                self.owner.observed = True
            if nav and saved_login:
                self.login_verified_at = time.monotonic() if login_ok is True else None
            if (code == -101 and (saved_login or not nav)) or (saved_login and login_ok is False):
                raise DownloadError(
                    sessdata_hint(response.code, -101, configured=saved_login),
                    category="authentication", http_status=response.code, business_code=code,
                )
            if self.governor is not None and code not in (None, 0) and not nav:
                interface = "播放地址" if parsed.path.endswith("/playurl") else "下载"
                raise DownloadError(
                    f"B站{interface}接口返回 HTTP {response.code}、业务码 {code}。请用同一账号检查原视频能否完整播放。",
                    category=error_category(response.code, code), http_status=response.code, business_code=code,
                )
            return response
        except RequestBlocked as exc:
            response.close()
            if exc.http_status == 412 and host == "api.bilibili.com":
                recent = self.login_verified_at is not None and time.monotonic() - self.login_verified_at < 60
                raise RequestBlocked(exc.snapshot, configured=saved_login,
                                     login_ok=True if recent and saved_login else None) from None
            raise
        except Exception:
            response.close()
            raise

    https_response = http_response


class _PublicUrllibRH(UrllibRH):
    _SUPPORTED_URL_SCHEMES = ("http", "https")
    RH_KEY = "Urllib"
    governor = None
    attempt = 1

    def _create_instance(self, *args, **kwargs):
        opener = super()._create_instance(*args, **kwargs)
        opener.add_handler(_PublicURLHandler(self.governor, self))
        opener.add_handler(_PublicRedirectHandler())
        return opener

    def _send(self, request):
        for self.attempt in (1, 2):
            self.started = None
            self.observed = False
            try:
                return super()._send(request)
            except RequestBlocked as exc:
                raise YtdlpRequestError(cause=exc) from exc
            except Exception as exc:
                causes = list(_causes(exc))
                blocked = next((item for item in causes if isinstance(item, RequestBlocked)), None)
                if blocked is not None:
                    raise YtdlpRequestError(cause=blocked) from blocked
                transient = next((item for item in causes if isinstance(item, YtdlpHTTPError)
                                  and item.status in (408, 500, 502, 503, 504)), None)
                timed_out = any(isinstance(item, TimeoutError) for item in causes)
                if self.governor is not None and self.started is not None and not self.observed:
                    status = 408 if timed_out else 407 if any(isinstance(item, ProxyError) for item in causes) else None
                    category = "parse" if any(isinstance(item, DownloadError) and item.category == "parse" for item in causes) else "network"
                    self.governor.observe(request.url, status=status, started=self.started,
                                          attempt=self.attempt, failure_category=category)
                if self.attempt == 2 or (transient is None and not timed_out):
                    raise
                delay = retry_after_seconds(transient.response.headers.get("Retry-After")) if transient is not None else None
                if transient is not None:
                    transient.close()
                time.sleep(max(5, delay or 0))


class _PublicRedirectHandler(RedirectHandler):
    handler_order = 499
    max_redirections = 5

    def redirect_request(self, request, response, code, message, headers, url):
        if url.startswith("http://"):
            url = "https://" + url[len("http://"):]
        try:
            validate_public_url(url, allowed_ports=(443, 4483))
        except NetworkError:
            if response is not None:
                response.close()
            raise
        return super().redirect_request(request, response, code, message, headers, url)


def _failure_reason(exc: Exception) -> str:
    for cause in _causes(exc):
        if isinstance(cause, (DownloadError, NetworkError)):
            return str(cause)
    text = str(exc).lower()
    for terms, reason in (
        (("407", "proxy", "代理"), "代理连接或认证失败，请检查本平台代理设置"),
        (("412",), sessdata_hint(412, None)),
        (("429", "-352", "too many requests"), "被平台风控或限流，请稍后再试"),
        (("401", "403", "login", "sign in", "permission", "cookie", "会员", "充电"), "请检查登录状态和视频访问权限"),
        (("timeout", "timed out", "超过"), "下载超时，请检查网络后重试"),
        (("requested format", "no video formats", "no formats"), "没有可下载的音轨或含音轨视频格式"),
        (("404", "not found", "removed"), "视频不存在或已下架"),
        (("unable to extract", "unsupported url"), "下载器无法解析视频，请检查版本兼容性"),
    ):
        if any(term in text for term in terms):
            return reason
    return "下载器失败，请检查网络和视频可访问性"


def _failure_fields(exc):
    for cause in _causes(exc):
        if isinstance(cause, DownloadError):
            return {name: getattr(cause, name) for name in
                    ("category", "http_status", "business_code", "retry_after")}
        if isinstance(cause, YtdlpHTTPError):
            status = cause.status
            fields = {"category": error_category(status), "http_status": status}
            delay = retry_after_seconds(cause.response.headers.get("Retry-After"))
            if delay is not None:
                fields["retry_after"] = delay
            return fields
        if isinstance(cause, ProxyError):
            return {"category": "proxy"}
        if isinstance(cause, TimeoutError):
            return {"category": "temporary"}
    return {"category": "download"}


def _download_to_staging(
    bvid: str, staging: Path, credentials: dict, sleep: float, notice, *, metadata_only: bool = False,
    governor=None,
) -> dict | None:
    part, cid = credentials.get("part"), credentials.get("cid")
    stem = f"{bvid}.cid{cid}" if part else bvid
    url = VIDEO_URL.format(bvid=bvid) + (f"?p={part}" if part else "")
    proxy = credentials["proxy"]
    if proxy and not proxy.lower().startswith("http://"):
        raise DownloadError("当前媒体下载只支持显式 HTTP 代理，请使用 http:// 代理地址")
    options = {
        "format": _FORMAT, "noplaylist": True,
        "quiet": True, "no_warnings": True, "noprogress": True,
        "logger": _QuietLogger(), "cachedir": False,
        "retries": 0, "fragment_retries": 0, "extractor_retries": 0,
        "socket_timeout": 30, "sleep_interval_requests": 0 if governor is not None else max(0, sleep),
        "outtmpl": str(staging / f"{stem}.%(ext)s"),
        "http_headers": {"Referer": "https://www.bilibili.com/"},
        "proxy": proxy, "external_downloader": "native",
        "skip_unavailable_fragments": False, "fixup": "never",
        "allowed_extractors": ["bilibili$"],
    }
    with guard_socket_connections(proxy=proxy), YoutubeDL(options) as ydl:
        previous = ydl.__dict__.pop("_request_director", None)
        if previous is not None:
            previous.close()
        handler = type("GovernedUrllibRH", (_PublicUrllibRH,), {"governor": governor, "cid": cid})
        ydl._request_director = ydl.build_request_director([handler])
        select = ydl.build_format_selector(_FORMAT)

        def select_format(context):
            for fmt in select(context):
                if fmt.get("protocol") not in ("http", "https", "http_dash_segments") or fmt.get("is_live"):
                    raise DownloadError("媒体传输格式暂不支持安全下载，未调用外部下载器")
                if fmt.get("vcodec") != "none":
                    notice()
                yield fmt

        ydl.format_selector = select_format
        for name, value in (("SESSDATA", credentials["sessdata"]),
                            ("bili_jct", credentials["bili_jct"]), ("buvid3", credentials["buvid3"])):
            if value:
                ydl.cookiejar.set_cookie(Cookie(
                    version=0, name=name, value=value, port=None, port_specified=False,
                    domain=".bilibili.com", domain_specified=True, domain_initial_dot=True,
                    path="/", path_specified=True, secure=True, expires=None,
                    discard=True, comment=None, comment_url=None, rest={},
                ))
        try:
            if metadata_only:
                info = ydl.extract_info(url, download=False)
                return {"formats": len(info.get("formats") or []), "duration": info.get("duration")}
            if part:
                info = ydl.extract_info(url, download=False, process=False)
                if not info or info.get("id") != f"{bvid}_p{part}" or info.get("_type", "video") != "video":
                    raise DownloadError("下载器未返回指定分 P 的单条音轨，已停止下载", category="parse")
                ydl.process_ie_result(info, download=True)
            elif ydl.download([url]):
                raise DownloadError("下载器未成功完成")
        finally:
            ydl.cookiejar.clear()


def _download_worker(connection, bvid, out_dir, staging, sleep, force, expected_duration):
    with connection, open(os.devnull, "w", encoding="utf-8") as quiet, warnings.catch_warnings():
        def warning(message, category, filename, lineno, file=None, line=None):
            if category is RuntimeWarning and str(message) == "请求诊断写入失败；请求治理与稿件保存仍继续":
                connection.send({"type": "diagnostic_warning"})
        warnings.showwarning = warning
        with contextlib.redirect_stdout(quiet), contextlib.redirect_stderr(quiet):
            governor = None
            try:
                credentials = connection.recv()
                part, cid = credentials.get("part"), credentials.get("cid")
                stem = f"{bvid}.cid{cid}" if part else bvid
                if not force:
                    cached = _existing(Path(out_dir), stem, expected_duration)
                    if cached:
                        connection.send({"type": "done", "name": cached.name, "cached": True})
                        return
                policy = credentials.get("governance")
                governor = (RequestGovernor(Path(policy["state_path"]), max(policy["interval"], sleep),
                                            run_id=policy["run_id"]) if policy else None)
                details = {"part": part, "cid": cid} if part else {}
                if part and expected_duration is not None:
                    details["duration"] = expected_duration
                operation = governor.operation("download", bvid=bvid, **details) if governor else contextlib.nullcontext()
                with operation:
                    _download_to_staging(
                        bvid, Path(staging), credentials, sleep,
                        lambda: connection.send({"type": "container"}), governor=governor,
                    )
                    result = _existing(Path(staging), stem, expected_duration)
                    if result is None:
                        raise DownloadError("下载文件缺少可完整解码的音轨，或音轨时长不完整", category="format")
                connection.send({"type": "done", "name": result.name, "cached": False})
            except Exception as exc:
                blocked = next((item for item in _causes(exc) if isinstance(item, RequestBlocked)), None)
                if blocked is None and governor is not None:
                    try:
                        snapshot = governor.snapshot()
                    except (ValueError, OSError):
                        connection.send({"type": "error", "reason": "请求状态损坏或不可读，已停止下载；请核对请求状态及备份",
                                         "category": "local_state"})
                        return
                    if snapshot["paused"]:
                        blocked = RequestBlocked(dict(snapshot,
                            reason=f"本次下载失败：{_failure_reason(exc)}；{snapshot['reason']}"))
                if blocked is not None:
                    connection.send({"type": "blocked", "snapshot": blocked.snapshot})
                else:
                    connection.send({"type": "error", "reason": _failure_reason(exc), **_failure_fields(exc)})


def download_audio(
    bvid: str, out_dir: Path, sessdata: str = "", sleep: float = 1.0, force: bool = False,
    *, expected_duration: float | None = None, bili_jct: str = "", buvid3: str = "", proxy: str = "",
    governor=None, part: int | None = None, cid: int | None = None,
) -> Path:
    validate_bvid(bvid)
    if (part is not None or cid is not None) and (
        type(part) is not int or not 1 <= part <= 10000 or type(cid) is not int or not 0 < cid < 10**16
    ):
        raise ValueError("分 P 下载必须提供有效的序号和 CID")
    stem = f"{bvid}.cid{cid}" if part else bvid
    if expected_duration is not None and (
        isinstance(expected_duration, bool) or not isinstance(expected_duration, (int, float))
        or not math.isfinite(expected_duration) or expected_duration <= 0
    ):
        raise ValueError("期望音频时长必须是正数")
    if isinstance(sleep, bool) or not isinstance(sleep, (int, float)) or not math.isfinite(sleep) or sleep < 0:
        raise ValueError("下载请求间隔必须是非负数")
    credentials = {"sessdata": validate_secret("sessdata", sessdata),
                   "bili_jct": validate_secret("bili_jct", bili_jct),
                   "buvid3": validate_secret("buvid3", buvid3),
                   "proxy": validate_secret("bilibili_proxy", proxy)}
    if part:
        credentials.update(part=part, cid=cid)
    if governor is not None:
        credentials["governance"] = {"state_path": str(governor.state_path),
                                     "interval": governor.interval, "run_id": governor.run_id}
    out_dir = Path(out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + _DOWNLOAD_SECONDS
    context = multiprocessing.get_context("spawn")
    with tempfile.TemporaryDirectory(dir=out_dir, prefix=f".{stem}-") as staging:
        parent, child = context.Pipe()
        process = context.Process(
            target=_download_worker,
            args=(child, bvid, str(out_dir), staging, sleep, force, expected_duration),
            daemon=True,
        )
        try:
            process.start()
            child.close()
            parent.send(credentials)
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise DownloadError("下载整体时限已到，已终止下载进程")
                if not parent.poll(min(remaining, 0.2)):
                    if not process.is_alive():
                        raise DownloadError("下载进程意外退出，已有缓存保持不变")
                    continue
                message = parent.recv()
                if message["type"] == "container":
                    print(_CONTAINER_NOTICE, flush=True)
                elif message["type"] == "diagnostic_warning":
                    print("请求诊断写入失败；请求治理与稿件保存仍继续。", flush=True)
                elif message["type"] == "error":
                    fields = {name: message[name] for name in
                              ("category", "http_status", "business_code", "retry_after") if name in message}
                    raise DownloadError(f"下载 {bvid} 失败：{message['reason']}", **fields)
                elif message["type"] == "blocked":
                    raise RequestBlocked(message["snapshot"])
                elif message["type"] == "done":
                    break
            process.join(max(0, deadline - time.monotonic()))
            if process.is_alive():
                raise DownloadError("下载整体时限已到，已终止下载进程")
            source = (out_dir if message["cached"] else Path(staging)) / message["name"]
            if source.name != message["name"] or source.stem != stem or source.suffix.lower() not in _MEDIA_FORMATS:
                raise DownloadError("下载结果文件名无效")
            target = out_dir / source.name
            if source.is_symlink() or target.is_symlink() or not source.is_file() or not source.stat().st_size:
                raise DownloadError("下载结果为空或文件路径无效")
            if not message["cached"]:
                for existing in out_dir.glob(f"{stem}.*"):
                    if existing.stem.casefold() == stem.casefold() and existing.stem != stem:
                        raise DownloadError("音频缓存标识存在大小写冲突，请先处理冲突文件")
                os.replace(source, target)
                for obsolete in out_dir.glob(f"{stem}.*"):
                    if obsolete != target and obsolete.stem == stem and obsolete.suffix.lower() in _MEDIA_FORMATS:
                        try:
                            obsolete.unlink()
                        except OSError:
                            print("新音频已保存；旧缓存副本暂未清理，下次优先使用较新的有效缓存。", flush=True)
            return target
        except (EOFError, BrokenPipeError):
            raise DownloadError("下载进程意外退出，已有缓存保持不变") from None
        finally:
            parent.close()
            child.close()
            if process.pid is not None:
                if process.is_alive():
                    process.terminate()
                process.join(3)
                if process.is_alive():
                    process.kill()
                    process.join(3)
                process.close()
