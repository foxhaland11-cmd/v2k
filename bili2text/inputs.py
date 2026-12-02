"""有界视频输入与跨平台身份；不会把播放列表或作者页扩展成任务。"""
from __future__ import annotations

import multiprocessing
from pathlib import Path
import re
import time
from urllib.parse import parse_qs, urljoin, urlsplit

from .governance import RequestBlocked
from .douyin_access import DouyinAccess, DouyinBlocked
from .network import NetworkError, _proxy_parts, _url_parts, public_session, validate_public_url

MAX_INPUTS = 100
MAX_INPUT_LENGTH = 2048
MAX_INPUT_BYTES = 32 * 1024
_BV = re.compile(r"BV[0-9A-Za-z]{10}")
_YOUTUBE = re.compile(r"[A-Za-z0-9_-]{11}")
_DOUYIN = re.compile(r"[0-9]{1,32}")
_XIAOETONG_SHOP = r"app[a-z0-9]{1,60}"
_XIAOETONG = re.compile(rf"({_XIAOETONG_SHOP})_(l_[0-9a-f]{{24}})")
_XIAOETONG_HOST = re.compile(rf"({_XIAOETONG_SHOP})\.h5\.xiaoeknow\.com")
_SHORT_HOSTS = {"b23.tv", "v.douyin.com"}
_BILI_HOSTS = {"bilibili.com", "www.bilibili.com", "m.bilibili.com"}
_YOUTUBE_HOSTS = {"youtube.com", "www.youtube.com", "m.youtube.com", "youtu.be"}
_DOUYIN_HOSTS = {"douyin.com", "www.douyin.com", "www.iesdouyin.com", "jingxuan.douyin.com"}
_HOSTS = _SHORT_HOSTS | _BILI_HOSTS | _YOUTUBE_HOSTS | _DOUYIN_HOSTS


def media_identity(key: str) -> dict:
    if not isinstance(key, str):
        raise ValueError("媒体标识必须是文本")
    if _BV.fullmatch(key):
        platform, video_id, url = "bilibili", key, f"https://www.bilibili.com/video/{key}"
    elif key.startswith("youtube_") and _YOUTUBE.fullmatch(key[8:]):
        platform, video_id = "youtube", key[8:]
        url = f"https://www.youtube.com/watch?v={video_id}"
    elif key.startswith("douyin_") and _DOUYIN.fullmatch(key[7:]):
        platform, video_id = "douyin", key[7:]
        url = f"https://www.douyin.com/video/{video_id}"
    elif key.startswith("xiaoetong_") and (match := _XIAOETONG.fullmatch(key[10:])):
        platform, video_id = "xiaoetong", match[2]
        url = f"https://{match[1]}.h5.xiaoeknow.com/v4/course/alive/{video_id}"
    elif re.fullmatch(r"grok_[0-9a-f]{64}", key):
        platform, video_id, url = "grok", key[5:], ""
    else:
        raise ValueError("非法媒体标识")
    return {"id": key, "platform": platform, "video_id": video_id, "source_url": url}


def validate_media_key(key: str) -> str:
    return media_identity(key)["id"]


safe_media_key = validate_media_key


def reject_case_collision(key: str, existing_keys) -> None:
    validate_media_key(key)
    if any(other != key and other.casefold() == key.casefold() for other in existing_keys):
        raise ValueError("媒体标识与已有稿件仅大小写不同，Windows 路径会冲突，已拒绝写入")


def _input_parts(url: str):
    parsed = _url_parts(url)
    if parsed.hostname not in _HOSTS and not _XIAOETONG_HOST.fullmatch(parsed.hostname):
        raise NetworkError("链接域名不在允许的平台范围内")
    return parsed


def _canonical(url: str) -> dict:
    parsed = _input_parts(url)
    host, path = parsed.hostname, parsed.path.rstrip("/")
    query = parse_qs(parsed.query, keep_blank_values=True)
    if host in _BILI_HOSTS:
        if "p" in query and (len(query["p"]) != 1 or not re.fullmatch(r"[1-9][0-9]*", query["p"][0])):
            raise ValueError("分 P 参数 p 必须是一个正整数，转写范围为整个视频")
        match = re.fullmatch(r"/video/(BV[0-9A-Za-z]{10})", path)
        if match:
            return media_identity(match[1])
    elif host in _YOUTUBE_HOSTS:
        video_id = ""
        if host == "youtu.be":
            video_id = path[1:]
        elif path == "/watch" and len(query.get("v", [])) == 1:
            video_id = query["v"][0]
        elif path.startswith("/shorts/"):
            video_id = path[len("/shorts/"):]
        if _YOUTUBE.fullmatch(video_id):
            return media_identity("youtube_" + video_id)
    elif host in _DOUYIN_HOSTS:
        selected = host == "jingxuan.douyin.com"
        pattern = r"/m/video/([0-9]{1,32})" if selected else r"/(?:video|share/video)/([0-9]{1,32})"
        match = re.fullmatch(pattern, path)
        if match:
            return dict(media_identity("douyin_" + match[1]),
                        entry_url=f"https://{host}{path}", entry_type="jingxuan" if selected else "douyin")
    elif shop := _XIAOETONG_HOST.fullmatch(host):
        match = re.fullmatch(r"/v4/course/alive/(l_[0-9a-f]{24})", parsed.path)
        if match:
            expected = {"app_id": shop[1], "resource_id": match[1], "type": "2", "resource_type": "4"}
            if parsed.fragment or any(name.casefold() in expected and (name not in expected or values != [expected[name]])
                                      for name, values in query.items()):
                raise ValueError("小鹅通课时参数与链接身份不一致")
            return media_identity(f"xiaoetong_{shop[1]}_{match[1]}")
    raise ValueError("只接受单个视频链接，不支持作者页、播放列表、直播或图集")


def _resolve_short(url: str, proxy: str, governor=None) -> str:
    current = url
    deadline = time.monotonic() + 12
    allowed = _BILI_HOSTS | {"b23.tv"} if urlsplit(url).hostname == "b23.tv" else _DOUYIN_HOSTS | {"v.douyin.com"}
    options = {"governor": governor, "defer_diagnostics": True} if governor is not None else {}
    with public_session(proxy, allowed, **options) as session:
        for _ in range(6):
            validate_public_url(current, allowed)
            if urlsplit(current).hostname not in _SHORT_HOSTS:
                _canonical(current)
                return current
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise NetworkError("短链解析超过总时限")
            with session.get(current, allow_redirects=False, stream=True, timeout=remaining) as response:
                if governor is not None and not (response.status_code in (301, 302, 303, 307, 308) and response.headers.get("Location")):
                    from .governance import has_challenge
                    sample = bytearray()
                    if "html" in response.headers.get("Content-Type", ""):
                        for chunk in response.iter_content(1024):
                            sample.extend(chunk)
                            if len(sample) >= 65536:
                                break
                    governor.observe(current, status=response.status_code,
                                     retry_after=response.headers.get("Retry-After"),
                                     started=getattr(response, "_governor_started", None),
                                     challenge=has_challenge(response.headers, bytes(sample)))
                if response.status_code not in (301, 302, 303, 307, 308) or not response.headers.get("Location"):
                    raise NetworkError("短链未返回有效的视频跳转")
                current = urljoin(current, response.headers["Location"])
        raise NetworkError("短链跳转次数超过限制")


def _short_worker(connection):
    try:
        url, proxy, policy = connection.recv()
        if policy and policy.get("platform") == "douyin":
            access = DouyinAccess(Path(policy["state_path"]), interval=policy["interval"],
                                  recheck=policy["recheck"])
            access.set_operation("short", policy["entry_url"])
            access.check_allowed()
            resolved = _resolve_short(url, proxy, access)
        elif policy:
            from .governance import RequestGovernor
            governor = RequestGovernor(Path(policy["state_path"]), interval=policy["interval"], run_id=policy["run_id"])
            with governor.operation("short", token=urlsplit(url).path.strip("/")):
                resolved = _resolve_short(url, proxy, governor)
        else:
            resolved = _resolve_short(url, proxy)
        connection.send({"url": resolved})
    except RequestBlocked as exc:
        connection.send({"blocked": exc.snapshot})
    except DouyinBlocked as exc:
        connection.send({"douyin_blocked": str(exc), "snapshot": exc.snapshot})
    except RuntimeError:
        connection.send({"error": "短链解析失败，请检查网络和平台跳转后重试"})
    except (ValueError, OSError):
        connection.send({"error": "短链解析失败：地址、网络或平台跳转不符合要求"})
    finally:
        connection.close()


def resolve_short_url(url: str, proxy: str = "", timeout: float = 15, *, governor=None, douyin_access=None) -> str:
    _url_parts(url, _SHORT_HOSTS)
    _proxy_parts(proxy)
    policy = None
    if governor is not None and urlsplit(url).hostname == "b23.tv":
        token = urlsplit(url).path.strip("/")
        if not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", token):
            raise ValueError("B站短链格式无效")
        governor.check_allowed({"kind": "short", "params": {"token": token}})
        policy = {"state_path": str(governor.state_path), "interval": governor.interval, "run_id": governor.run_id}
    elif douyin_access is not None and urlsplit(url).hostname == "v.douyin.com":
        token = urlsplit(url).path.strip("/")
        if not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", token):
            raise ValueError("抖音短链格式无效")
        entry_url = "https://v.douyin.com/" + token + "/"
        douyin_access.set_operation("short", entry_url)
        douyin_access.check_allowed()
        policy = {"platform": "douyin", "state_path": str(douyin_access.state_path),
                  "interval": douyin_access.interval, "recheck": douyin_access.rechecking, "entry_url": entry_url}
    deadline = time.monotonic() + timeout
    ctx = multiprocessing.get_context("spawn")
    parent, child = ctx.Pipe()
    process = ctx.Process(target=_short_worker, args=(child,), daemon=True)
    try:
        process.start()
        child.close()
        parent.send((url, proxy, policy))
        if not parent.poll(max(0, deadline - time.monotonic())):
            raise NetworkError("短链解析超过总时限")
        result = parent.recv()
        if "blocked" in result:
            raise RequestBlocked(result["blocked"])
        if "douyin_blocked" in result:
            raise DouyinBlocked(result["douyin_blocked"], result.get("snapshot"))
        if "error" in result:
            raise NetworkError(result["error"])
        _canonical(result["url"])
        return result["url"]
    except (EOFError, OSError):
        raise NetworkError("短链解析进程未能完成") from None
    finally:
        parent.close()
        child.close()
        if process.pid:
            if process.is_alive():
                process.terminate()
            process.join(2)
            if process.is_alive():
                process.kill()
                process.join()
            process.close()


def parse_inputs(entries, resolve_short: bool = True, proxies=None, *, governor=None, douyin_access=None) -> dict:
    if isinstance(entries, str):
        if len(entries) > MAX_INPUT_BYTES:
            raise ValueError("每次最多 100 条输入，总长度不能超过 32 KiB")
        entries = entries.splitlines()
    if not isinstance(entries, (list, tuple)) or any(not isinstance(item, str) for item in entries):
        raise ValueError("视频输入必须是文本列表或每行一个的文本")
    try:
        total_bytes = sum(len(item.encode("utf-8")) for item in entries)
    except UnicodeEncodeError:
        raise ValueError("输入含非法文本编码") from None
    if len(entries) > MAX_INPUTS or total_bytes > MAX_INPUT_BYTES:
        raise ValueError("每次最多 100 条输入，总长度不能超过 32 KiB")
    result = {"accepted": [], "duplicates": [], "rejected": []}
    seen = set()
    deadline = time.monotonic() + 20
    for index, raw in enumerate(entries):
        if not raw.strip():
            continue
        try:
            if len(raw) > MAX_INPUT_LENGTH or re.search(r"[\x00-\x1f\x7f]", raw):
                raise ValueError("单条输入超过 2048 字符或含控制字符")
            value = raw.strip()
            if _BV.fullmatch(value):
                identity = media_identity(value)
            else:
                urls = re.findall(r"https?://[^\s<>\"“”]+", value)
                if len(urls) != 1:
                    raise ValueError("每行应为一个 BV 号、视频链接或只含一个抖音链接的分享文本")
                url = urls[0].rstrip("，。；！、）)]}")
                parsed = _input_parts(url)
                if value != url and parsed.hostname not in (_DOUYIN_HOSTS | {"v.douyin.com"}):
                    raise ValueError("只有抖音输入支持包含一个链接的分享文本")
                if parsed.hostname in _SHORT_HOSTS:
                    if not resolve_short:
                        raise ValueError("短链需要联网解析后才能确认视频身份")
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise NetworkError("本次短链解析超过总时限")
                    platform = "bilibili" if parsed.hostname == "b23.tv" else "douyin"
                    proxy = (proxies or {}).get(platform, "")
                    options = {"governor": governor} if platform == "bilibili" and governor is not None else {}
                    if platform == "douyin" and douyin_access is not None:
                        options = {"douyin_access": douyin_access}
                    url = resolve_short_url(url, proxy, timeout=min(15, remaining), **options)
                identity = _canonical(url)
            if identity["platform"] == "bilibili":
                identity["scope"] = "all_parts"
            if identity["id"] in seen:
                result["duplicates"].append(identity)
            else:
                reject_case_collision(identity["id"], seen)
                seen.add(identity["id"])
                result["accepted"].append(identity)
        except ValueError as exc:
            result["rejected"].append({"input": f"第 {index + 1} 项", "reason": str(exc)})
    return result
