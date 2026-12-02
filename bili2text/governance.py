"""项目共享的请求间隔、人工复验冷却和有界诊断；不保存网络地址或凭据。"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import timezone
from email.utils import parsedate_to_datetime
import json
import math
from pathlib import Path
import re
import time
from urllib.parse import urlsplit
from uuid import uuid4
import warnings

from .config import MAX_MID
from .storage import atomic_write, project_lock

_COOLDOWN = 300
_MAX_POLICY = 16384
_MAX_LOG = 256 * 1024
BLOCK_BODY_LIMIT = 16384
_FAILED_POLICIES: set[str] = set()
_ENDPOINTS = {
    "/x/web-interface/view": "metadata", "/x/player/wbi/v2": "subtitle_list",
    "/x/web-interface/nav": "nav", "/x/frontend/finger/spi": "finger",
    "/x/space/wbi/arc/search": "list", "/x/space/wbi/acc/info": "author",
    "/x/player/playurl": "playurl", "/x/player/wbi/playurl": "playurl",
}
_KINDS = {"login", "list", "author", "metadata", "subtitle", "subtitle_body", "download", "finger", "wbi", "short", "browser_list"}


def retry_after_seconds(value, now: float | None = None) -> float | None:
    """无效或过去的 HTTP 日期不缩短默认冷却。"""
    if not isinstance(value, str) or len(value) > 128:
        return None
    value = value.strip()
    if re.fullmatch(r"[0-9]{1,10}", value):
        return float(value)
    try:
        date = parsedate_to_datetime(value)
        if date.tzinfo is None:
            date = date.replace(tzinfo=timezone.utc)
        delay = date.timestamp() - (time.time() if now is None else now)
        return delay if math.isfinite(delay) and delay >= 0 else None
    except (TypeError, ValueError, OverflowError):
        return None


def error_category(http_status=None, business_code=None) -> str:
    if http_status == 429 or business_code == -799:
        return "rate_limit"
    if http_status == 412 or business_code == -352:
        return "blocked"
    if http_status == 401 or business_code == -101:
        return "authentication"
    if http_status == 403 or business_code in (-403, -10403):
        return "permission"
    if http_status == 404 or business_code == -404:
        return "not_found"
    if http_status == 407:
        return "proxy"
    if http_status in (408, 500, 502, 503, 504):
        return "temporary"
    return "platform" if business_code not in (None, 0) or (http_status or 0) >= 400 else "ok"


def sessdata_hint(http_status, business_code, *, configured=None, login_ok=None) -> str:
    if business_code == -101 or (http_status == 412 and login_ok is False):
        if configured is False:
            return "此请求未携带 SESSDATA。需要登录时请填写凭据后重新测试。"
        if configured is True:
            return "登录验证未通过，请更新 SESSDATA 后重新测试。"
        return "此请求未登录。已配置 SESSDATA 时请更新，尚未配置时请填写，然后重新测试。"
    if http_status == 412:
        if login_ok is True:
            return "刚才的登录验证已通过，暂不需要更新 SESSDATA。请等待风控冷却后复验。"
        if configured is False:
            return "当前未配置 SESSDATA。本次请求可能受到风控限制，请等待冷却后复验。"
        return "请求可能受到风控限制，仅凭 HTTP 412 无法确认 SESSDATA 是否失效。请等待冷却后复验。"
    return ""


def blocked_api_login(payload: bytes, *, nav=False) -> tuple[int | None, bool | None]:
    if len(payload) > BLOCK_BODY_LIMIT:
        return None, None
    try:
        body = json.loads(payload)
    except (ValueError, RecursionError):
        return None, None
    code = body.get("code") if isinstance(body, dict) else None
    if (nav and type(code) is int and code == 0 and isinstance(body.get("data"), dict)
            and body["data"].get("isLogin") is False):
        return 0, False
    return (code if type(code) is int and code in (-101, -352, -799) else None), None


def has_challenge(headers, body: bytes = b"", *, expected_json=False) -> bool:
    if headers.get("x-bili-gaia-vtoken"):
        return True
    sample = body[:65536]
    title = re.search(rb"<title[^>]*>(.*?)</title>", sample, re.I | re.S)
    if title and re.search("安全验证|访问验证|验证中心|人机验证|验证码", title[1].decode("utf-8", errors="replace")):
        return True
    return bool(expected_json and re.search(rb"geetest|bili[-_]gaia|\xe9\xaa\x8c\xe8\xaf\x81\xe7\xa0\x81", sample, re.I))


def browser_has_challenge(url, headers, body, *, expected_json, payload):
    detected = has_challenge(headers, body, expected_json=expected_json)
    if (not detected or not expected_json or url.partition("?")[0] != "https://api.bilibili.com/x/kv-frontend/namespace/data"
            or not isinstance(payload, dict) or type(payload.get("code")) is not int or payload["code"] != 0):
        return detected
    # 站点监控配置把 geetest.com 列为合法资源；只屏蔽该名单内的完整域名，保留其他挑战信号。
    try:
        value = payload["data"]["data"]["bilimirror.whitelist"]
        encoded = json.dumps(value, ensure_ascii=False).encode()
        settings = json.loads(value)
        resources = settings["white"]["resource"]
    except (KeyError, TypeError, ValueError, RecursionError):
        return True
    if not isinstance(resources, list) or "geetest.com" not in resources:
        return True
    count = resources.count("geetest.com")
    entry = br'\"geetest.com\"'
    if encoded.count(entry) != count or body.count(encoded) != 1:
        return True
    settings["white"]["resource"] = [host for host in resources if host != "geetest.com"]
    if "geetest.com" in json.dumps(settings, ensure_ascii=False):
        return True
    # 等长替换，沿用原始响应的检测窗口，并继续检查同一响应中的其他字段和响应头。
    masked = body.replace(encoded, encoded.replace(entry, br'\"example.com\"'), 1)
    return has_challenge(headers, masked, expected_json=True)


def _operation(kind: str, params: dict) -> dict:
    if kind not in _KINDS or not isinstance(params, dict):
        raise ValueError("请求操作类型无效")
    allowed = {
        "login": set(), "wbi": set(), "finger": set(),
        "list": {"mid", "pn", "ps"}, "browser_list": {"mid", "season_id"}, "author": {"mid"}, "metadata": {"bvid"},
        "subtitle": {"bvid", "cid", "language"}, "download": {"bvid", "part", "cid", "duration"}, "short": {"token"},
        "subtitle_body": {"bvid", "cid", "language"},
    }[kind]
    required = {"bvid"} if kind == "download" else allowed - {"language", "season_id"}
    if set(params) - allowed or required - set(params):
        raise ValueError("请求操作参数无效")
    if kind == "download" and (("part" in params) != ("cid" in params) or ("duration" in params and "part" not in params)):
        raise ValueError("分 P 下载必须同时提供序号和 CID")
    clean = {}
    for key, value in params.items():
        if key == "part":
            if type(value) is not int or not 1 <= value <= 10000:
                raise ValueError("请求操作分 P 序号无效")
        elif key == "duration":
            if type(value) not in (int, float) or not 0 < value <= 10**12:
                raise ValueError("请求操作分 P 时长无效")
        elif key in {"mid", "pn", "ps", "cid", "season_id"}:
            if (isinstance(value, bool) or not isinstance(value, int) or not 0 < value < 10**16
                    or key == "mid" and value > MAX_MID):
                raise ValueError("请求操作数字参数无效")
        elif key == "bvid":
            if not isinstance(value, str) or not re.fullmatch(r"BV[0-9A-Za-z]{10}", value):
                raise ValueError("请求操作 BV 无效")
        elif key == "language":
            if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z-]{1,24}", value):
                raise ValueError("请求操作语言无效")
        elif key == "token":
            if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", value):
                raise ValueError("短链标识无效")
        clean[key] = value
    return {"kind": kind, "params": clean}


class RequestBlocked(RuntimeError):
    def __init__(self, snapshot: dict, *, configured=None, login_ok=None):
        self.snapshot = dict(snapshot)
        self.category = snapshot.get("category", "blocked")
        self.http_status = snapshot.get("http_status")
        self.business_code = snapshot.get("business_code")
        self.retry_after = snapshot.get("retry_after")
        self.retry_at = snapshot.get("retry_at")
        self.operation = snapshot.get("operation")
        if configured is not None and self.http_status == 412:
            self.snapshot["reason"] = _pause_reason(self.snapshot, configured=configured, login_ok=login_ok)
        super().__init__(self.snapshot.get("reason") or "B站请求已暂停，请在允许时间后手动检查原失败操作")


class GovernanceStateError(ValueError):
    category = "local_state"


def _pause_reason(block, *, configured=None, login_ok=None):
    label = {"rate_limit": "平台限流", "temporary": "平台要求较长等待"}.get(block["category"], "平台拦截或疑似拦截")
    codes = []
    if block["http_status"] is not None:
        codes.append(f"HTTP {block['http_status']}")
    if block["business_code"] is not None:
        codes.append(f"业务码 {block['business_code']}")
    reason = label + (f"（{'，'.join(codes)}）" if codes else "") + "，已暂停 B站请求"
    hint = sessdata_hint(block["http_status"], block["business_code"], configured=configured,
                         login_ok=False if block.get("logged_out") else login_ok)
    if hint and block["operation"]["kind"] == "browser_list":
        hint = "请在独立 Edge 窗口核对登录状态；工作台保存的 SESSDATA 是否失效无法由浏览器拦截确认。"
    elif hint and block["operation"]["kind"] in {"subtitle_body", "short"}:
        hint = "此请求未携带工作台的 SESSDATA，无法确认它是否失效。请等待冷却后复验。"
    return reason + ("。" + hint if hint else "")


class RequestGovernor:
    def __init__(self, state_path: Path, interval: float = 0, run_id: str = ""):
        if isinstance(interval, bool) or not isinstance(interval, (int, float)) or not math.isfinite(interval) or interval < 0:
            raise ValueError("请求间隔必须是非负有限数")
        self.state_path = Path(state_path)
        self.path = self.state_path.parent / "request-policy.json"
        self._policy_key = str(self.path.absolute())
        self.log_path = self.state_path.parent / "request-diagnostics.jsonl"
        self.interval = float(interval)
        self.run_id = run_id if re.fullmatch(r"[A-Za-z0-9_-]{0,64}", run_id) else ""
        self._active = None
        self._probe = None
        self._waited = 0.0

    def _read(self) -> dict:
        if self._policy_key in _FAILED_POLICIES:
            raise GovernanceStateError("请求状态写入曾失败，本进程已停止联网；请核对状态与备份后重启")
        if self.path.is_symlink() or self.path.with_suffix(".backup.json").is_symlink():
            raise GovernanceStateError("请求状态及备份不能是符号链接，已停止联网")
        if not self.path.exists():
            if self.path.with_suffix(".backup.json").exists():
                raise GovernanceStateError("请求状态缺失，已停止联网；请核对 request-policy.backup.json")
            return {"version": 1, "last_wall": 0, "last_monotonic": 0, "cooldown": None}
        try:
            if self.path.is_symlink() or self.path.stat().st_size > _MAX_POLICY:
                raise ValueError
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if set(data) != {"version", "last_wall", "last_monotonic", "cooldown"} or data["version"] != 1:
                raise ValueError
            for key in ("last_wall", "last_monotonic"):
                if isinstance(data[key], bool) or not isinstance(data[key], (int, float)) or not math.isfinite(data[key]) or data[key] < 0:
                    raise ValueError
            item = data["cooldown"]
            if item is not None:
                if (not isinstance(item, dict) or set(item) - {"logged_out"} !=
                        {"retry_at", "retry_after", "category", "http_status", "business_code", "operation", "probe_id"}
                        or "logged_out" in item and item["logged_out"] is not True):
                    raise ValueError
                for key in ("retry_at", "retry_after"):
                    if isinstance(item[key], bool) or not isinstance(item[key], (int, float)) or not math.isfinite(item[key]) or item[key] < 0:
                        raise ValueError
                if item["category"] not in {"rate_limit", "blocked", "temporary"}:
                    raise ValueError
                for key in ("http_status", "business_code"):
                    if item[key] is not None and (isinstance(item[key], bool) or not isinstance(item[key], int)):
                        raise ValueError
                if not re.fullmatch(r"[a-f0-9]{0,32}", item["probe_id"]):
                    raise ValueError
                op = item["operation"]
                if set(op) != {"kind", "params"} or _operation(op["kind"], op["params"]) != op:
                    raise ValueError
            return data
        except (ValueError, TypeError, KeyError, OSError):
            raise GovernanceStateError("请求状态损坏，已停止联网；请核对 request-policy.json 及其备份") from None

    def _write(self, data):
        backup = self.path.with_suffix(".backup.json")
        if backup.is_symlink():
            raise GovernanceStateError("请求状态备份不能是符号链接")
        try:
            if self.path.exists():
                atomic_write(backup, self.path.read_bytes())
            atomic_write(self.path, json.dumps(data, ensure_ascii=False, separators=(",", ":")))
        except OSError:
            _FAILED_POLICIES.add(self._policy_key)
            try:
                # 零字节坏标记不需分配正文空间，避免重启后误读旧的“无冷却”状态。
                if not self.path.is_symlink():
                    self.path.write_bytes(b"")
            except OSError:
                pass
            raise GovernanceStateError("无法保存请求状态，已停止联网；请检查目录权限或磁盘空间") from None

    @staticmethod
    def _snapshot(data):
        block = data["cooldown"]
        if not block:
            return {"paused": False, "retry_at": None, "reason": "", "operation": None}
        kind, params = block["operation"]["kind"], block["operation"]["params"]
        operation_label = {"login": "检查登录", "list": "读取 UP 主清单", "author": "读取 UP 主信息",
                           "metadata": "读取视频信息", "subtitle": "获取字幕列表", "subtitle_body": "读取字幕正文",
                           "download": "下载音频", "finger": "初始化会话", "wbi": "获取请求签名",
                           "short": "解析 B站短链", "browser_list": "浏览器读取 UP 主投稿首页"}[kind]
        if "season_id" in params:
            operation_label = f"浏览器读取合集 {params['season_id']}"
        if "mid" in params:
            operation_label += f" · UID {params['mid']}"
        if kind == "list":
            operation_label += f" · 第 {params['pn']} 页（每页 {params['ps']} 条）"
        if "bvid" in params:
            operation_label += f" · {params['bvid']}"
        if "part" in params:
            operation_label += f" · P{params['part']}"
        if "language" in params:
            operation_label += f" · {params['language']}"
        return {"paused": True, **{k: v for k, v in block.items() if k != "probe_id"},
                "operation_label": operation_label,
                "reason": _pause_reason(block)}

    def snapshot(self):
        # 原子替换允许快照读旧版或新版，状态页无需等待节流持有的写锁。
        return self._snapshot(self._read())

    def cancel_cooldown(self):
        """只取消本地倒计时，仍须手动复验原操作后才能恢复请求。"""
        with project_lock(self.state_path), project_lock(self.path):
            data = self._read()
            block = data["cooldown"]
            if block and (block["retry_at"] or block["retry_after"] or block["probe_id"]):
                block.update(retry_at=0, retry_after=0, probe_id="")
                self._write(data)
            return self._snapshot(data)

    def _allowed(self, data, operation):
        block = data["cooldown"]
        if not block:
            return
        if self._probe and self._probe == block["probe_id"]:
            return
        if operation != block["operation"] or time.time() < block["retry_at"]:
            raise RequestBlocked(self._snapshot(data))

    def check_allowed(self, operation=None):
        with project_lock(self.path):
            self._allowed(self._read(), operation)

    @property
    def rechecking(self):
        return self._probe is not None

    @contextmanager
    def operation(self, kind: str, **params):
        operation = _operation(kind, params)
        if self._active is not None:
            yield
            return
        with project_lock(self.path):
            data = self._read()
            self._allowed(data, operation)
            if data["cooldown"]:
                self._probe = uuid4().hex
                data["cooldown"].update(probe_id=self._probe, retry_at=time.time() + _COOLDOWN)
                self._write(data)
        self._active = operation
        try:
            yield
        except BaseException:
            raise
        else:
            if self._probe:
                with project_lock(self.path):
                    data = self._read()
                    if data["cooldown"] and data["cooldown"]["probe_id"] == self._probe:
                        data["cooldown"] = None
                        self._write(data)
        finally:
            self._active = self._probe = None

    def before_request(self, url: str) -> float:
        # Windows/POSIX 的单调时钟跨进程共享；重启或时钟跳变时保守等待一个基础间隔。
        with project_lock(self.path):
            data = self._read()
            self._allowed(data, self._active)
            wall, mono = time.time(), time.monotonic()
            elapsed = mono - data["last_monotonic"]
            if data["last_wall"] and (elapsed < 0 or abs((wall - data["last_wall"]) - elapsed) > 60):
                elapsed = 0
            wait = max(0.0, self.interval - elapsed) if data["last_wall"] else 0
            if wait:
                time.sleep(wait)
            self._waited = wait
            data["last_wall"], data["last_monotonic"] = time.time(), time.monotonic()
            self._write(data)
            return data["last_monotonic"]

    def observe(self, url: str, status=None, business_code=None, retry_after=None, started=None, attempt=1, diagnostic=True, challenge=False, failure_category=None, login_ok=None):
        if failure_category not in (None, "parse", "network"):
            raise ValueError("请求诊断错误类型无效")
        category = "blocked" if challenge else failure_category or error_category(status, business_code)
        delay = retry_after_seconds(retry_after)
        block = category in {"rate_limit", "blocked"} or category == "temporary" and delay is not None and delay > 30
        cooldown_source = ("server" if delay is not None else "default") if block else None
        with project_lock(self.path):
            data = self._read()
            if block:
                if self._active is None:
                    raise ValueError("受控请求必须声明操作范围")
                delay = _COOLDOWN if delay is None else delay
                data["cooldown"] = {
                    "retry_at": time.time() + delay, "retry_after": delay, "category": category,
                    "http_status": status, "business_code": business_code,
                    "operation": self._active, "probe_id": "",
                }
                if status == 412 and login_ok is False:
                    data["cooldown"]["logged_out"] = True
                self._write(data)
            if diagnostic or block:
                self._diagnostic(url, status, business_code, category, delay, started, attempt, cooldown_source)
            if block:
                raise RequestBlocked(self._snapshot(data))

    def _diagnostic(self, url, status, code, category, delay, started, attempt, cooldown_source=None):
        op = self._active or {"kind": "", "params": {}}
        endpoint = _ENDPOINTS.get(urlsplit(url).path, "subtitle_body" if op["kind"] == "subtitle_body" else "media")
        row = {"time": time.time(), "run_id": self.run_id, "bvid": op["params"].get("bvid", ""),
               "interface": endpoint, "elapsed": max(0, time.monotonic() - started) if started is not None else 0,
               "http_status": status, "business_code": code, "attempt": attempt,
               "wait_seconds": self._waited, "retry_after": delay, "recheck": self.rechecking,
               "category": category, "paused": category in {"rate_limit", "blocked"}
               or category == "temporary" and delay is not None and delay > 30}
        if op["kind"] == "list":
            row.update(list_mid=op["params"]["mid"], list_page=op["params"]["pn"],
                       list_page_size=op["params"]["ps"])
        elif op["kind"] == "browser_list":
            row.update(transport="browser", browser_mid=op["params"]["mid"])
            if "season_id" in op["params"]:
                row["browser_season_id"] = op["params"]["season_id"]
            if endpoint == "media":
                row["interface"] = "browser_page" if urlsplit(url).hostname == "space.bilibili.com" else "browser_api"
        if cooldown_source:
            row["cooldown_source"] = cooldown_source
        try:
            if self.log_path.is_symlink():
                raise OSError
            content = self.log_path.read_bytes() if self.log_path.exists() and self.log_path.stat().st_size <= _MAX_LOG else b""
            lines = content.splitlines()[-499:] if len(content) <= _MAX_LOG else []
            line = json.dumps(row, separators=(",", ":")).encode("utf-8")
            while lines and sum(map(len, lines)) + len(line) + len(lines) > _MAX_LOG:
                lines.pop(0)
            atomic_write(self.log_path, b"\n".join([*lines, line]) + b"\n")
        except OSError:
            warnings.warn("请求诊断写入失败；请求治理与稿件保存仍继续", RuntimeWarning)
