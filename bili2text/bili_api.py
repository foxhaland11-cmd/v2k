"""B站接口封装。登录要求、访问限制与字幕可用性以平台实际响应为准。"""
from __future__ import annotations

import hashlib
from contextlib import nullcontext
from functools import wraps
import json
import math
import random
import re
import threading
import time
import urllib.parse
from typing import Iterator

import requests

from .network import NetworkError, public_session
from .models import video_parts
from .governance import RequestBlocked, blocked_api_login, error_category, has_challenge, retry_after_seconds, sessdata_hint

API = "https://api.bilibili.com"
BV_RE = re.compile(r"BV[0-9A-Za-z]{10}")
_RECHECKED_PAGE = None
_RECHECKED_PAGE_LOCK = threading.Lock()


def validate_bvid(bvid: str) -> str:
    if not isinstance(bvid, str) or not BV_RE.fullmatch(bvid):
        raise ValueError("非法的 BV 号")
    return bvid

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)

# wbi 混淆表，来自 B站前端实现
MIXIN_KEY_ENC_TAB = [
    46, 47, 18, 2, 53, 8, 23, 32, 15, 50, 10, 31, 58, 3, 45, 35, 27, 43, 5, 49,
    33, 9, 42, 19, 29, 28, 14, 39, 12, 38, 41, 13, 37, 48, 7, 16, 24, 55, 40,
    61, 26, 17, 0, 1, 60, 51, 30, 4, 22, 25, 54, 21, 56, 59, 6, 63, 57, 62, 11,
    36, 20, 34, 44, 52,
]


class BiliApiError(RuntimeError):
    def __init__(self, code: int, message: str, payload=None, *, http_status=None, retry_after=None, category=None,
                 configured=None, login_ok=None):
        self.code = code
        self.message = message
        self.payload = payload
        self.http_status = http_status if http_status is not None else code if 100 <= code <= 599 else None
        self.business_code = code if code < 0 else None
        self.category = category or error_category(self.http_status, self.business_code)
        self.retry_after = retry_after_seconds(retry_after)
        self.retryable = self.category == "temporary"
        hint = ""
        session_hint = sessdata_hint(self.http_status, self.business_code, configured=configured, login_ok=login_ok)
        if session_hint:
            hint = "。" + session_hint
        elif code in (-403, 401, 403):
            hint = "，请检查登录状态及该视频的访问权限"
        elif code in (412, -352):
            hint = "，本批请求应暂停，稍后手动复验原操作"
        elif code in (429, -799):
            hint = "，本批请求应暂停，遵守等待指令后手动复验"
        elif code == -404:
            hint = "，视频不存在或已被删除"
        status = f"（HTTP {self.http_status}）" if code < 0 and (self.http_status or 0) >= 400 else ""
        super().__init__(f"B站接口返回 {code}{status}：{message}{hint}")


def _mixin_key(orig: str) -> str:
    return "".join(orig[i] for i in MIXIN_KEY_ENC_TAB)[:32]


def _governed(kind, *fields):
    def decorate(method):
        @wraps(method)
        def call(self, *args, **kwargs):
            params = {name: args[index] if index < len(args) else kwargs[name]
                      for index, name in enumerate(fields)}
            with self._operation(kind, **params):
                return method(self, *args, **kwargs)
        return call
    return decorate


class BiliClient:
    def __init__(self, sessdata: str = "", bili_jct: str = "", stop_event=None, buvid3: str = "", proxy: str = "", *, governor=None):
        # stop_event: threading.Event，设置后重试等待立即中断，防止"停不下来"
        self.stop_event = stop_event
        self._proxy = proxy
        self.governor = governor
        self._signing = None
        self.session = public_session(proxy=proxy, governor=governor, before_send=self._resign, defer_diagnostics=True)
        self.session.headers.update(
            {
                "User-Agent": UA,
                "Referer": "https://www.bilibili.com/",
                "Origin": "https://www.bilibili.com",
                "Accept": "application/json, text/plain, */*",
                "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
            }
        )
        if sessdata:
            self.session.cookies.set("SESSDATA", sessdata, domain=".bilibili.com")
        if bili_jct:
            self.session.cookies.set("bili_jct", bili_jct, domain=".bilibili.com")
        if buvid3:
            self.session.cookies.set("buvid3", buvid3, domain=".bilibili.com")
        self._wbi_keys: tuple[str, str] | None = None
        self._buvid_ready = bool(buvid3)
        self._nav_data = None
        self._nav_time = 0
        self._subtitle_context = None
        self._subtitle_tracks = []
        self._list_scope = hashlib.sha256(json.dumps([
            str(governor.state_path.resolve()) if governor else "", sessdata, bili_jct, buvid3, proxy,
        ]).encode()).hexdigest()

    def _operation(self, kind, **params):
        return self.governor.operation(kind, **params) if self.governor else nullcontext()

    def _resign(self, request):
        if self._signing is not None:
            url, params = self._signing
            if request.url.split("?", 1)[0] == url:
                request.prepare_url(url, self._sign(params))

    # ---------- 内部 ----------
    @staticmethod
    def _unwrap(data: dict) -> dict:
        code = data.get("code", 0)
        if isinstance(code, bool) or not isinstance(code, int):
            raise BiliApiError(-1, "接口业务码格式无效")
        if code != 0:
            raise BiliApiError(code, str(data.get("message", "")), data.get("data"))
        payload = data.get("data")
        if payload is not None and not isinstance(payload, dict):
            raise BiliApiError(-1, "接口数据结构无效")
        return payload or {}

    def _get_json(
        self, url: str, params: dict | None = None, timeout: int = 20,
        *, session: requests.Session | None = None, signed=False, attempt=1, headers=None,
    ) -> dict:
        """统一发请求，把风控页面翻译成人话而不是抛 JSON 解析错误。"""
        if self.stop_event is not None and self.stop_event.is_set():
            raise BiliApiError(-1, "收到停止请求")
        if signed:
            self.wbi_keys
        if self.governor:
            self.governor.attempt = attempt
        self._signing = (url, params) if signed else None
        try:
            r = (session or self.session).get(url, params=params, timeout=timeout, headers=headers)
        except RequestBlocked as exc:
            if exc.http_status == 412 and session is None:
                login_ok = None
                if self._nav_data and time.monotonic() - self._nav_time < 60:
                    login_ok = self._nav_data.get("isLogin")
                raise RequestBlocked(exc.snapshot, configured=self.has_login(), login_ok=login_ok) from None
            raise
        except requests.Timeout:
            raise BiliApiError(408, "请求超时，请检查网络") from None
        except requests.exceptions.ProxyError:
            raise BiliApiError(407, "代理连接或认证失败，请检查本平台代理") from None
        except NetworkError as exc:
            raise BiliApiError(-1, f"平台网络请求被拒绝或失败：{exc}") from None
        except requests.RequestException:
            raise BiliApiError(-1, "网络请求失败，请检查网络或代理设置") from None
        finally:
            self._signing = None
        started = getattr(r, "_governor_started", None)
        ctype = r.headers.get("content-type", "")
        challenge = has_challenge(r.headers, r.content if "html" in ctype else b"", expected_json=True)
        if challenge and r.status_code != 412:
            if self.governor:
                self.governor.observe(url, status=r.status_code, challenge=True,
                                      retry_after=r.headers.get("Retry-After"), started=started, attempt=attempt)
            raise BiliApiError(r.status_code, "接口返回了验证页面", category="blocked")
        if r.status_code >= 400:
            code = r.status_code
            business_code = login_ok = None
            if r.status_code == 412 and "json" in ctype:
                target = urllib.parse.urlsplit(getattr(r, "url", None) or url)
                if target.hostname == "api.bilibili.com":
                    business_code, login_ok = blocked_api_login(r.content, nav=target.path == "/x/web-interface/nav")
            elif "json" in ctype:
                try:
                    error_body = r.json()
                except ValueError:
                    error_body = None
                candidate = error_body.get("code") if isinstance(error_body, dict) else None
                if type(candidate) is int and candidate in (-101, -352, -799):
                    business_code = candidate
            if business_code and business_code < 0:
                code = business_code
            # 模拟会话也经过相同判定；真实适配器已在最早响应边界停止拦截。
            if self.governor:
                self.governor.observe(url, status=r.status_code, business_code=business_code, login_ok=login_ok,
                                      retry_after=r.headers.get("Retry-After"),
                                      started=started, attempt=attempt)
            raise BiliApiError(code, "HTTP 请求失败", http_status=r.status_code,
                               retry_after=r.headers.get("Retry-After"), configured=self.has_login() and session is None,
                               login_ok=login_ok)
        if "json" not in ctype:
            if self.governor:
                self.governor.observe(url, status=r.status_code, started=started, attempt=attempt, failure_category="parse")
            raise BiliApiError(
                r.status_code, "接口未返回 JSON 内容", category="parse",
            )
        try:
            body = r.json()
            if not isinstance(body, dict):
                raise ValueError("JSON object required")
        except ValueError:
            if self.governor:
                self.governor.observe(url, status=r.status_code, started=started, attempt=attempt, failure_category="parse")
            raise BiliApiError(r.status_code, "返回内容不是合法 JSON", category="parse") from None
        code = body.get("code", 0)
        if isinstance(code, bool) or not isinstance(code, int):
            if self.governor:
                self.governor.observe(url, status=r.status_code, started=started, attempt=attempt, failure_category="parse")
            raise BiliApiError(-1, "接口业务码格式无效", category="parse")
        if self.governor:
            self.governor.observe(url, status=r.status_code, business_code=code,
                                  retry_after=r.headers.get("Retry-After"),
                                  started=started, attempt=attempt)
        if code != 0:
            raise BiliApiError(code, "接口拒绝了此请求", http_status=r.status_code,
                               retry_after=r.headers.get("Retry-After"), configured=self.has_login() and session is None)
        return body

    def _wait(self, seconds: float) -> None:
        """等待期间响应停止信号。"""
        if self.stop_event is None:
            time.sleep(seconds)
            return
        if self.stop_event.wait(seconds):
            raise BiliApiError(-1, "收到停止请求，取消等待")

    def _request_with_retry(
        self, url: str, params: dict, *, signed=False, headers=None
    ) -> dict:
        """仅暂时网络故障自动重试一次，拦截不重试。"""
        for attempt in range(2):
            try:
                body = self._get_json(url, params=params, signed=signed, attempt=attempt + 1, headers=headers)
                self._unwrap(body)
                return body
            except BiliApiError as exc:
                if not exc.retryable or attempt == 1 or (exc.retry_after or 0) > 30:
                    raise
                print(
                    f"[warn] 可恢复的接口错误（{exc.code}），5 秒后重试"
                    "（1/1）。重试完仍失败将直接放弃本次请求。"
                )
                self._wait(max(5.0, exc.retry_after or 0))

    @_governed("finger")
    def _ensure_buvid(self) -> None:
        """沿用平台返回的会话标识；普通失败可忽略，拦截必须传播。"""
        if self._buvid_ready:
            return
        try:
            payload = self._unwrap(self._get_json(f"{API}/x/frontend/finger/spi", timeout=10))
            if self.governor and self.governor.rechecking and not (payload.get("b_3") or payload.get("b_4")):
                raise BiliApiError(-1, "会话标识接口未返回有效结果，未解除暂停")
            if payload.get("b_3"):
                self.session.cookies.set("buvid3", payload["b_3"], domain=".bilibili.com")
            if payload.get("b_4"):
                self.session.cookies.set("buvid4", payload["b_4"], domain=".bilibili.com")
            self._buvid_ready = True
        except RequestBlocked:
            raise
        except BiliApiError as exc:
            if exc.category in {"rate_limit", "blocked", "authentication"} or self.governor and self.governor.rechecking:
                raise

    @property
    @_governed("wbi")
    def wbi_keys(self) -> tuple[str, str]:
        if self._wbi_keys is None:
            self._ensure_buvid()
            data = self._nav()
            if self.has_login() and data.get("isLogin") is False:
                raise BiliApiError(-101, "签名接口返回未登录", configured=True)
            wbi_img = data.get("wbi_img") or {}
            if not isinstance(wbi_img, dict):
                raise BiliApiError(-1, "wbi 签名密钥结构无效", category="parse")
            img_url = wbi_img.get("img_url") or ""
            sub_url = wbi_img.get("sub_url") or ""
            if not all(isinstance(url, str) and url for url in (img_url, sub_url)):
                raise BiliApiError(-1, "拿不到 wbi 签名密钥，检查网络连通性")
            img_key = img_url.rsplit("/", 1)[-1].split(".")[0]
            sub_key = sub_url.rsplit("/", 1)[-1].split(".")[0]
            self._wbi_keys = (img_key, sub_key)
        return self._wbi_keys

    def _nav(self):
        if self._nav_data is None or time.monotonic() - self._nav_time >= 60:
            self._nav_data = self._unwrap(self._get_json(f"{API}/x/web-interface/nav", timeout=15))
            self._nav_time = time.monotonic()
        return self._nav_data

    def _sign(self, params: dict) -> dict:
        img_key, sub_key = self.wbi_keys
        mixin = _mixin_key(img_key + sub_key)
        params = dict(params)
        params["wts"] = round(time.time())
        # wbi 规则：值里去掉 !'()* 这几个字符，键按字典序排序
        cleaned = {
            k: "".join(c for c in str(v) if c not in "!'()*")
            for k, v in sorted(params.items())
        }
        query = urllib.parse.urlencode(cleaned)
        cleaned["w_rid"] = hashlib.md5((query + mixin).encode()).hexdigest()
        return cleaned

    def has_login(self) -> bool:
        return bool(self.session.cookies.get("SESSDATA", domain=".bilibili.com", path="/"))

    @_governed("login")
    def check_login(self) -> dict:
        """真实验证登录态，不以本地 Cookie 存在代替验证。"""
        data = self._nav()
        if data.get("isLogin") is not True:
            self._nav_data = None
            if data.get("isLogin") is False:
                raise BiliApiError(-101, "登录接口返回未登录", configured=self.has_login())
            raise BiliApiError(-1, "登录接口未返回有效的登录状态", category="parse")
        return {"mid": data.get("mid"), "uname": data.get("uname") or ""}

    # ---------- 清单 ----------
    def iter_user_videos(
        self, mid: int, page_size: int = 50, sleep: float = 0.6,
        max_pages: int | None = None, on_page=None, on_wait=None,
    ) -> Iterator[dict]:
        """按投稿时间倒序翻页拿到 UP 主全部视频。需要登录态。

        max_pages 可限制扫描页数。
        on_page 每拉完一页回调一次，参数为该页 page 信息（含总条数 count），
        供上层保存已发现目标及清单进度。
        """
        if isinstance(page_size, bool) or not isinstance(page_size, int) or not 1 <= page_size <= 50:
            raise ValueError("清单每页条数必须在 1–50 之间")
        pn = 1
        received = 0
        while True:
            if max_pages is not None and pn > max_pages:
                break
            if self.stop_event is not None and self.stop_event.is_set():
                raise BiliApiError(-1, "收到停止请求")
            if self.governor:
                self.governor.check_allowed()
            data = self._take_rechecked_page(mid, pn, page_size)
            if data is None:
                seconds = max(sleep, random.uniform(30, 120))
                print(f"  > 清单第 {pn} 页请求前等待 {seconds:.1f} 秒；等待期间可停止")
                if on_wait:
                    on_wait(seconds)
                try:
                    self._wait(seconds)
                finally:
                    if on_wait:
                        on_wait(None)
                data = self._list_page(mid, pn, page_size)
            else:
                print(f"  > 复用刚检查成功的清单第 {pn} 页，不重复请求")
            page_info = data.get("page") or {}
            total = page_info.get("count", 0)
            if isinstance(total, bool) or not isinstance(total, int) or total < 0:
                raise BiliApiError(-1, "投稿总数无效")
            vlist = ((data.get("list") or {}).get("vlist")) or []
            if not isinstance(vlist, list) or any(not isinstance(v, dict) for v in vlist):
                raise BiliApiError(-1, "投稿清单结构无效")
            bvids = [validate_bvid(v.get("bvid")) for v in vlist]
            received += len(bvids)
            complete = not vlist or bool(total and received >= total)
            if on_page is not None:
                on_page(dict(page_info, bvids=bvids, pn=pn, page_size=page_size,
                             list_complete=complete))
            if not vlist:
                break
            for v in vlist:
                yield {
                    "bvid": v.get("bvid") or "",
                    "aid": v.get("aid"),
                    "title": v.get("title") or "",
                    "created": v.get("created") or 0,
                    "length": v.get("length") or "0:00",
                }
            if complete:
                break
            pn += 1

    def _take_rechecked_page(self, mid, pn, page_size):
        global _RECHECKED_PAGE
        with _RECHECKED_PAGE_LOCK:
            cached = _RECHECKED_PAGE
            if cached is None:
                return None
            if (cached["scope"] != self._list_scope or time.monotonic() >= cached["expires"]
                    or cached["params"][0] != mid or cached["params"][2] != page_size):
                _RECHECKED_PAGE = None
                return None
            if cached["params"][1] == pn:
                _RECHECKED_PAGE = None
                return cached["data"]
        return None

    def _list_page(self, mid, pn, page_size):
        with self._operation("list", mid=mid, pn=pn, ps=page_size):
            params = {"mid": mid, "ps": page_size, "pn": pn, "order": "pubdate",
                      "platform": "web", "web_location": 1550101}
            return self._unwrap(self._request_with_retry(
                f"{API}/x/space/wbi/arc/search", params=params, signed=True,
                headers={"Origin": "https://space.bilibili.com",
                         "Referer": f"https://space.bilibili.com/{mid}/video"}))

    @_governed("author", "mid")
    def get_user_name(self, mid: int) -> str:
        try:
            data = self._get_json(
                f"{API}/x/space/wbi/acc/info",
                params={"mid": mid, "platform": "web", "web_location": 1550101},
                timeout=15, signed=True,
            )
            name = self._unwrap(data).get("name")
            if self.governor and self.governor.rechecking and (not isinstance(name, str) or not name.strip()):
                raise BiliApiError(-1, "作者信息接口未返回有效结果，未解除暂停")
            return name or f"mid{mid}"
        except BiliApiError as exc:
            if exc.category in {"blocked", "rate_limit", "authentication"} or self.governor and self.governor.rechecking:
                raise
            return f"mid{mid}"

    # ---------- 视频信息 ----------
    @_governed("metadata", "bvid")
    def get_video_info(self, bvid: str) -> dict:
        """一次拿全标题、发布时间和分P列表，避免重复请求。不需要登录。"""
        validate_bvid(bvid)
        data = self._unwrap(
            self._request_with_retry(f"{API}/x/web-interface/view", params={"bvid": bvid})
        )
        if "bvid" in data and data["bvid"] != bvid:
            raise BiliApiError(-1, "视频接口返回的 BV 与请求不一致，已拒绝使用")
        pages = data.get("pages") or []
        if pages:
            try:
                pages = video_parts(pages)
            except ValueError as exc:
                raise BiliApiError(-1, str(exc), category="parse") from exc
        if pages and "cid" in data and data["cid"] != pages[0]["cid"]:
            raise BiliApiError(-1, "视频接口返回的首 P CID 不一致，已拒绝使用")
        owner = data.get("owner")
        if owner is not None and not isinstance(owner, dict):
            raise BiliApiError(-1, "视频作者信息结构无效", category="parse")
        owner = owner or {}
        return {
            "bvid": data.get("bvid") or bvid,
            "title": data.get("title") or bvid,
            "created": data.get("pubdate") or 0,
            "duration": data.get("duration") or 0,
            "owner_id": owner.get("mid") or 0,
            "owner_name": owner.get("name") or "",
            "pages": pages,
        }

    # ---------- 分P ----------
    def get_pages(self, bvid: str) -> list[dict]:
        return self.get_video_info(bvid)["pages"]

    # ---------- 字幕 ----------
    @_governed("subtitle", "bvid", "cid")
    def list_subtitles(self, bvid: str, cid: int) -> list[dict]:
        """返回该分 P 可选字幕轨；与已锁定 yt-dlp 的字幕请求协议保持一致。"""
        validate_bvid(bvid)
        if isinstance(cid, bool) or not isinstance(cid, int) or cid <= 0:
            raise ValueError("字幕请求的 CID 必须为正整数")
        self._subtitle_context = {"bvid": bvid, "cid": cid}
        self._subtitle_tracks = []
        data = self._unwrap(
            self._request_with_retry(f"{API}/x/player/wbi/v2", params={"bvid": bvid, "cid": cid})
        )
        if any(field in data and data[field] != expected for field, expected in (("bvid", bvid), ("cid", cid))):
            raise BiliApiError(-1, "字幕接口返回的 BV/CID 与请求不一致，已拒绝使用")
        subtitle = data.get("subtitle")
        if subtitle is None:
            return []
        if not isinstance(subtitle, dict):
            raise BiliApiError(-1, "字幕列表结构无效")
        tracks = subtitle.get("subtitles")
        if tracks is None:
            return []
        if not isinstance(tracks, list) or any(
            not isinstance(track, dict) or not isinstance(track.get("lan"), str) or not track["lan"]
            or not isinstance(track.get("subtitle_url"), str) for track in tracks
        ):
            raise BiliApiError(-1, "字幕轨缺少有效语言或地址字段")
        self._subtitle_tracks = tracks
        return tracks

    @staticmethod
    def pick_chinese(subtitles: list[dict]) -> dict | None:
        """优先人工上传的简体，其次 B站 AI 字幕。"""
        if not subtitles:
            return None
        for lan in ("zh-Hans", "zh-CN"):
            for s in subtitles:
                if s.get("lan") == lan:
                    return s
        for s in subtitles:
            lan = str(s.get("lan") or "")
            if lan.startswith("zh") or "ai-zh" in lan:
                return s
        return None

    @staticmethod
    def pick_subtitle(subtitles: list[dict], language: str = "zh") -> dict | None:
        if language == "zh":
            return BiliClient.pick_chinese(subtitles)
        candidates = [s for s in subtitles if language == "auto" or
                      str(s.get("lan", "")).removeprefix("ai-").split("-")[0] == language]
        return next((s for s in candidates if not str(s.get("lan", "")).startswith("ai-")),
                    candidates[0] if candidates else None)

    def fetch_subtitle_body(self, subtitle_url: str) -> list[dict]:
        if self.governor and not self._subtitle_context:
            raise ValueError("读取字幕正文前必须先取得该视频的字幕列表")
        params = dict(self._subtitle_context or {})
        chosen = next((track for track in self._subtitle_tracks if track["subtitle_url"] == subtitle_url), None)
        if chosen:
            params["language"] = chosen["lan"]
        context = self._operation("subtitle_body", **params) if self._subtitle_context else nullcontext()
        with context:
            return self._fetch_subtitle_body(subtitle_url)

    def _fetch_subtitle_body(self, subtitle_url: str) -> list[dict]:
        """把 subtitle_url 指向的 JSON 取下来，规整成 [{from,to,content}]。"""
        if not isinstance(subtitle_url, str) or not subtitle_url.strip():
            raise BiliApiError(-1, "字幕轨地址缺失或尚不可用，请稍后重试")
        url = subtitle_url
        if url.startswith("//"):
            url = "https:" + url
        elif url.startswith("http://"):
            url = "https://" + url[len("http://"):]
        # 字幕 CDN 只使用同平台代理，不继承 API 的登录 Cookie。
        with public_session(proxy=self._proxy, governor=self.governor, defer_diagnostics=True) as anonymous:
            anonymous.headers.update({"User-Agent": UA, "Referer": "https://www.bilibili.com/"})
            body = self._get_json(url, session=anonymous).get("body")
        if not isinstance(body, list):
            raise BiliApiError(-1, "字幕文件缺少合法正文列表")
        out = []
        previous = -1.0
        for item in body:
            if not isinstance(item, dict) or not all(key in item for key in ("from", "to", "content")):
                raise BiliApiError(-1, "字幕片段格式无效")
            if not isinstance(item["content"], str):
                raise BiliApiError(-1, "字幕片段正文必须是文本")
            start, end = item["from"], item["to"]
            if any(isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value)
                   for value in (start, end)) or start < 0 or start < previous or end <= start:
                raise BiliApiError(-1, "字幕片段时间轴无效")
            previous = start
            text = item["content"].strip()
            if not text:
                continue
            out.append(
                {
                    "from": float(start),
                    "to": float(end),
                    "content": text,
                }
            )
        return out

    def recheck_blocked(self) -> bool:
        """仅供用户手动恢复入口调用；重放原操作，不能用登录通过代替字幕通过。"""
        if not self.governor:
            return True
        snap = self.governor.snapshot()
        if not snap["paused"]:
            return True
        operation = snap["operation"]
        self.governor.check_allowed(operation)
        kind, params = operation["kind"], operation["params"]
        if kind in {"download", "short", "browser_list"}:
            return False
        global _RECHECKED_PAGE
        with _RECHECKED_PAGE_LOCK:
            _RECHECKED_PAGE = None
        with self.governor.operation(kind, **params):
            if kind == "login":
                self._nav_data = None
                self.check_login()
            elif kind == "list":
                data = self._list_page(params["mid"], params["pn"], params["ps"])
                videos = (data.get("list") or {}).get("vlist")
                if not isinstance(videos, list) or any(not isinstance(video, dict) for video in videos):
                    raise BiliApiError(-1, "投稿清单未返回有效结果，未解除暂停")
                for video in videos:
                    validate_bvid(video.get("bvid"))
                total = (data.get("page") or {}).get("count")
                if isinstance(total, bool) or not isinstance(total, int) or total < 0:
                    raise BiliApiError(-1, "投稿总数无效，未解除暂停")
            elif kind == "author":
                self.get_user_name(params["mid"])
            elif kind == "metadata":
                if not self.get_video_info(params["bvid"])["pages"]:
                    raise BiliApiError(-1, "视频信息未包含分 P，未解除暂停")
            elif kind in {"subtitle", "subtitle_body"}:
                tracks = self.list_subtitles(params["bvid"], params["cid"])
                if kind == "subtitle_body":
                    chosen = (next((track for track in tracks if track["lan"] == params["language"]), None)
                              if params.get("language") else self.pick_subtitle(tracks, "auto"))
                    if not chosen:
                        raise BiliApiError(-1, "原失败字幕轨尚不可用，未解除暂停")
                    if not self.fetch_subtitle_body(chosen["subtitle_url"]):
                        raise BiliApiError(-1, "原字幕轨正文为空，未解除暂停")
            elif kind == "finger":
                self._buvid_ready = False
                self._ensure_buvid()
            elif kind == "wbi":
                self._wbi_keys = self._nav_data = None
                self.wbi_keys
        if kind == "list" and params["pn"] == 1:
            # shortcut: 仅复用首屏60秒；复用后续页前需校验投稿变动造成的页边界漂移。
            with _RECHECKED_PAGE_LOCK:
                _RECHECKED_PAGE = {"scope": self._list_scope,
                    "params": (params["mid"], params["pn"], params["ps"]),
                    "expires": time.monotonic() + 60, "data": data}
        return True
