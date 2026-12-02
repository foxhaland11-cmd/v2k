"""FastAPI 应用：配置 / 任务 / 稿件库 / 静态页面。

设计约定：
- 只绑定 127.0.0.1（SESSDATA 只在本地回路传输）；
- 所有写配置的请求都过 pydantic 校验；
- 任务日志走 SSE（Server-Sent Events）实时推送。
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Literal

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.sse import EventSourceResponse, ServerSentEvent
from fastapi.staticfiles import StaticFiles
from requests import RequestException
from pydantic import ValidationError
from starlette.middleware.trustedhost import TrustedHostMiddleware

from bili2text import PRODUCT_NAME, __version__
from bili2text.bili_api import BiliApiError, BiliClient
from bili2text.browser_list import BrowserListError, parse_page_url
from bili2text.config import CONFIG_PATH, Config
from bili2text.douyin_access import DouyinAccess, DouyinBlocked
from bili2text.douyin_list import parse_source
from bili2text.governance import GovernanceStateError, RequestBlocked, RequestGovernor, sessdata_hint
from bili2text.pending import PendingStateError
from bili2text.network import NetworkError, public_session
from bili2text.quality import probe_quality_model, probe_text_model
from bili2text.text_model import ModelError, make_generator, read_model_capabilities
from bili2text.model_hub import is_complete
from bili2text.inputs import parse_inputs, validate_media_key
from bili2text.importer import import_attachments
from bili2text.state import State, StateCorruptionError
from bili2text.storage import StateBusyError

from .config_service import load_config, model_key_host_error, model_test_values, public_config, save_config, secret_updates
from .library import delete_article, get_article, list_articles
from .schemas import (ConfigIn, ConfigTestIn, RunIn, ImportIn, BrowserListIn, TaskRecordIn,
                      DouyinCollectionIn, DouyinCollectionRunIn, YoutubePreviewIn, YoutubeTaskIn, YoutubeResumeIn, YoutubeCollectionIn, YoutubeQueueIn,
                      XiaoetongPreviewIn, XiaoetongAccessIn, XiaoetongTaskIn, XiaoetongResumeIn, XiaoetongCollectionIn, XiaoetongQueueIn)
from .task_manager import TaskManager
from . import task_artifacts
from . import task_records, douyin_records, douyin_collections, youtube_tasks, youtube_collections, youtube_queue, xiaoetong_tasks, xiaoetong_collections, xiaoetong_queue
from .analysis import router as analysis_router
from .topic_outputs import router as topic_outputs_router
from .research import router as research_router

STATIC = Path(__file__).resolve().parent / "static"

app = FastAPI(title=PRODUCT_NAME, version=__version__)
app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"])
app.include_router(analysis_router)
app.include_router(topic_outputs_router)
app.include_router(research_router)
manager = TaskManager()
_login_cache: dict = {}


@app.middleware("http")
async def same_origin_writes(request: Request, call_next):
    origin = request.headers.get("origin")
    if request.method not in {"GET", "HEAD", "OPTIONS"} and origin and origin != str(request.base_url).rstrip("/"):
        return JSONResponse(status_code=403, content={"detail": "拒绝来自其他网站的写入请求"})
    return await call_next(request)


@app.exception_handler(RequestValidationError)
async def validation_error(request: Request, exc: RequestValidationError):
    # Pydantic 的 input/ctx 可能含密码，响应只给字段位置和原因。
    errors = [{"loc": e["loc"], "msg": e["msg"], "type": e["type"]} for e in exc.errors()]
    return JSONResponse(status_code=422, content={"detail": errors})


@app.exception_handler(StateBusyError)
async def state_busy(request: Request, exc: StateBusyError):
    return JSONResponse(status_code=409, content={"detail": str(exc)})


@app.exception_handler(RequestBlocked)
@app.exception_handler(DouyinBlocked)
async def request_blocked(request: Request, exc: RequestBlocked):
    return JSONResponse(status_code=423, content={"detail": str(exc), "request_policy": exc.snapshot})


@app.exception_handler(StateCorruptionError)
async def corrupt_state(request: Request, exc: StateCorruptionError):
    return JSONResponse(status_code=409, content={"detail": str(exc)})


@app.exception_handler(GovernanceStateError)
@app.exception_handler(PendingStateError)
@app.exception_handler(task_records.TaskRecordError)
async def corrupt_request_state(request: Request, exc: ValueError):
    return JSONResponse(status_code=409, content={"detail": str(exc)})


@app.exception_handler(OSError)
async def file_error(request: Request, exc: OSError):
    return JSONResponse(status_code=500, content={"detail": "本地文件操作失败，请检查目录权限、磁盘空间和备份。"})


@app.exception_handler(ValueError)
async def invalid_local_data(request: Request, exc: ValueError):
    return JSONResponse(status_code=400, content={"detail": "配置或文件内容无效，请检查目录和数据格式。"})


# ---------------------------------------------------------------- 工具
def _has_gpu() -> bool:
    try:
        result = subprocess.run(
            ["nvidia-smi"], capture_output=True, timeout=5, check=False
        )
        return result.returncode == 0
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return False


# ---------------------------------------------------------------- 页面
@app.get("/")
def index() -> FileResponse:
    return FileResponse(str(STATIC / "index.html"))


app.mount("/static", StaticFiles(directory=str(STATIC)), name="static")


# ---------------------------------------------------------------- 配置
@app.get("/api/config")
def config_get() -> dict:
    cfg = load_config()
    data = public_config(cfg)
    data["config_path"] = str(CONFIG_PATH)
    data["backup_path"] = str(CONFIG_PATH.with_name("config.backup.json"))
    return data


@app.post("/api/config")
def config_post(body: ConfigIn) -> dict:
    with manager.idle_guard(load_config().state_path):
        data = save_config(body)
        _login_cache.clear()
    return {"ok": True, "config": public_config(data), "path": str(CONFIG_PATH)}


@app.post("/api/config/test")
def config_test(body: ConfigTestIn, target: Literal["bilibili", "douyin", "youtube", "xiaoetong",
                                             "quality", "summary", "model", "distill"] | None = None,
                prepare_model: bool = False) -> dict:
    """验证指定分区；未指定时保留旧客户端的组合检查。"""
    cfg = load_config()
    with manager.idle_guard(cfg.state_path):
        if target in (None, "bilibili"):
            return _test_config(cfg, body, target=target)
        if target == "quality":
            return {"quality_check": _test_quality_config(cfg, body, manual=True)}
        if target == "model":
            return {"model_check": _test_asr_config(cfg, body, prepare=prepare_model)}
        if target in ("summary", "distill"):
            prefix = "quality" if target == "summary" else "distill"
            return {"model_check": _test_text_config(cfg, body, prefix)}
        if target == "douyin":
            return {"connection_check": _test_douyin_config(cfg, body)}
        if target == "youtube":
            return {"connection_check": _test_youtube_config(cfg, body)}
        from bili2text.xiaoetong_session import list_browsers
        connection = list_browsers()
        if any(browser["connected"] for browser in connection["browsers"]):
            return {"connection_check": {"status": "ok", "message": "BrowserSkill 已连接。课程访问权限请在课时任务中验证。"}}
        return {"connection_check": {"status": "failed", "message": "未检测到可用的 BrowserSkill 浏览器。请检查本地服务和 Edge 扩展。"}}


@app.post("/api/config/models")
def config_models(body: ConfigIn, target: Literal["quality", "distill"] = "quality") -> dict:
    """只读取当前表单对应的模型能力，不保存配置或发送稿件。"""
    cfg = load_config()
    values = model_test_values(cfg, body, target)
    base = values[f"{target}_api_base"]
    key_error = model_key_host_error(cfg, body, base, target)
    if key_error:
        raise RequestValidationError([{"loc": ("body", f"{target}_api_key"), "msg": key_error, "type": "value_error"}])
    try:
        return {"models": read_model_capabilities(base, values[f"{target}_api_key"], values[f"{target}_model"])}
    except ModelError as exc:
        raise HTTPException(400, str(exc)) from None


def _test_text_config(cfg: Config, body: ConfigIn, prefix: str) -> dict:
    values = model_test_values(cfg, body, prefix)
    checks = []
    result = {"model": values[f"{prefix}_model"].strip(), "checks": checks}
    error = model_key_host_error(cfg, body, values[f"{prefix}_api_base"], prefix)
    if error:
        return dict(result, status="failed", message=error)
    try:
        chat = make_generator(Config(**values), prefix)
        probe_text_model(chat, distill=prefix == "distill", checks=checks)
    except ValueError as exc:
        return dict(result, status="failed", message=str(exc))
    return dict(result, status="ok", message="合成样例通过蒸馏提炼" if prefix == "distill" else "合成样例通过简介生成和标题校验")


def _test_asr_config(cfg: Config, body: ConfigIn, *, prepare=False) -> dict:
    fields = ("asr_model", "device", "compute_type", "language", "initial_prompt", "model_dir", "model_source")
    values = {field: getattr(body if field in body.model_fields_set else cfg, field) for field in fields}
    result = {"model": values["asr_model"], "device": values["device"], "compute_type": values["compute_type"]}
    try:
        asr = ConfigIn(**values)
        from huggingface_hub.errors import LocalEntryNotFoundError
        from bili2text.transcriber import Transcriber
        import numpy as np

        transcriber = Transcriber(model_size=asr.asr_model, device=asr.device, compute_type=asr.compute_type,
                                  language=asr.language, initial_prompt=asr.initial_prompt, hf_endpoint=cfg.hf_endpoint,
                                  model_cache_dir=Config(model_dir=asr.model_dir).model_cache_dir,
                                  model_source=asr.model_source, local_files_only=not prepare, quiet=True)
        try:
            segments, _ = transcriber.model.transcribe(np.zeros(16000, dtype=np.float32),
                                                        language=None if asr.language == "auto" else asr.language,
                                                        initial_prompt=transcriber.initial_prompt, beam_size=1)
            list(segments)
        except (FileNotFoundError, LocalEntryNotFoundError):
            if not prepare:
                return dict(result, status="failed", message="未找到可用的本地模型。请使用「下载并验证」或选择已有目录。")
            return dict(result, status="failed", message="模型未下载完整。请检查网络，或更换下载源后重试。")
    except StateBusyError:
        return dict(result, status="failed", message="模型正在由另一个任务准备。请等待完成后重新验证。")
    except (ImportError, OSError, RuntimeError, ValueError):
        message = ("模型准备失败。请检查网络、磁盘空间、下载源及设备设置后重试。"
                   if prepare else "本地模型加载或推理失败，请检查模型文件、运行设备和量化设置。")
        return dict(result, status="failed", message=message)
    return dict(result, status="ok", message="本地模型已加载并通过短音频推理。")


def _test_quality_config(cfg: Config, body: ConfigIn, *, manual=False) -> dict:
    quality = {field: getattr(body if field in body.model_fields_set else cfg, field)
               for field in ("quality_enabled", "quality_api_base", "quality_model")}
    enabled = manual or quality["quality_enabled"]
    key_error = model_key_host_error(cfg, body, quality["quality_api_base"]) if enabled else ""
    if key_error:
        return {"status": "failed", "message": key_error}
    return probe_quality_model(enabled=enabled, base=quality["quality_api_base"],
                               model=quality["quality_model"], key=secret_updates(cfg, body)["quality_api_key"])


def _test_douyin_config(cfg: Config, body: ConfigIn) -> dict:
    secrets = secret_updates(cfg, body)
    if secrets["douyin_proxy"]:
        return {"status": "failed", "message": "检测到抖音代理。转写与目录采集需要直连，请清除代理并保存。"}
    policy = DouyinAccess(cfg.state_path, cfg.request_sleep).snapshot()
    if policy["paused"]:
        return {"status": "failed", "message": "抖音访问已暂停。请前往抖音任务处理验证后复验。"}
    edge_paths = (Path(directory) / "Microsoft/Edge/Application/msedge.exe"
                  for name in ("ProgramFiles(x86)", "ProgramFiles", "LOCALAPPDATA") if (directory := os.environ.get(name)))
    if os.name != "nt" or not (shutil.which("msedge.exe") or any(path.is_file() for path in edge_paths)):
        return {"status": "failed", "message": "未检测到 Windows Edge，请安装后再试。"}
    return {"status": "ok", "message": "本机 Edge 和直连配置通过检查。登录、Cookie 和作品权限请在抖音任务的浏览器中验证。"}


def _test_youtube_config(cfg: Config, body: ConfigIn) -> dict:
    secrets = secret_updates(cfg, body)
    if secrets["youtube_cookie"]:
        return {"status": "failed", "message": "仍有旧 YouTube Cookie，请勾选清除后保存。"}
    try:
        with public_session(secrets["youtube_proxy"], allowed_hosts={"www.youtube.com"}) as session:
            with session.get("https://www.youtube.com/robots.txt", timeout=(5, 8), stream=True, allow_redirects=False) as response:
                if response.status_code == 200:
                    return {"status": "ok", "message": "YouTube 公共连接成功。视频和字幕可用性请在任务中验证。"}
                return {"status": "failed", "message": f"YouTube 连接返回 HTTP {response.status_code}，请检查网络或代理。"}
    except (NetworkError, RequestException):
        return {"status": "failed", "message": "无法连接 YouTube，请检查直连网络或 HTTP 代理。"}


def _test_config(cfg: Config, body: ConfigTestIn, *, target=None) -> dict:
    governor = RequestGovernor(cfg.state_path, interval=cfg.request_sleep)
    policy = governor.snapshot()
    secrets = secret_updates(cfg, body)
    quality = ({field: getattr(body if field in body.model_fields_set else cfg, field)
                for field in ("quality_enabled", "quality_api_base", "quality_model")} if target is None else {})
    key_error = model_key_host_error(cfg, body, quality["quality_api_base"]) if quality.get("quality_enabled") else ""
    relevant = secrets if target is None else {key: secrets[key] for key in ("sessdata", "bili_jct", "buvid3", "bilibili_proxy")}
    fingerprint = hashlib.sha256(json.dumps(
        [str(cfg.state_path), target, body.test_bvid, relevant, quality, key_error, policy],
        sort_keys=True, ensure_ascii=False,
    ).encode("utf-8")).hexdigest()
    if _login_cache.get("key") == fingerprint and time.monotonic() < _login_cache["expires"]:
        return dict(_login_cache["result"], cached=True)
    _login_cache.clear()
    if policy["paused"]:
        message = "上次请求触发暂停。" + policy["reason"] + " 请在运行台检查是否恢复。"
        login = {"status": "failed" if target else "skipped", "message": message}
        video = {"status": "skipped", "message": message}
    else:
        login, video = _test_bili_access(governor, secrets, body.test_bvid)
    result = {"configured": bool(secrets["sessdata"]), "login": login["status"] == "ok",
              "list_ok": None, "message": login["message"], "login_check": login,
              "video_check": video, "cached": False, "checked_at": time.time()}
    if target is None:
        result["quality_check"] = _test_quality_config(cfg, body)
    # 冷却状态改变时不能在手动恢复后复用刚被拦截的结果。
    if policy == governor.snapshot():
        _login_cache.update(key=fingerprint, result=result, expires=time.monotonic() + 60)
    return result


def _test_bili_access(governor: RequestGovernor, secrets: dict, bvid: str | None) -> tuple[dict, dict]:
    sessdata = secrets["sessdata"]
    client = BiliClient(sessdata, secrets["bili_jct"], buvid3=secrets["buvid3"],
                        proxy=secrets["bilibili_proxy"], governor=governor)
    login = {"status": "skipped", "message": "未配置 SESSDATA，未测试登录。"}
    login_ok = None
    if sessdata:
        try:
            client.check_login()
            login_ok = True
            login = {"status": "ok", "message": "登录接口验证成功。"}
        except (BiliApiError, RequestBlocked) as exc:
            if exc.business_code == -101:
                login_ok = False
            login = {"status": "failed", "message": _config_bili_error(exc, True, login_ok)}
            if isinstance(exc, RequestBlocked) or exc.category in ("blocked", "rate_limit"):
                return login, {"status": "skipped", "message": "登录请求受限，已停止后续 B站请求。"}

    if not bvid:
        return login, {"status": "skipped", "message": "未填写测试 BV 号，未验证视频信息。"}
    try:
        info = client.get_video_info(bvid)
        if info["pages"]:
            video = {"status": "ok", "message": f"已取得 {bvid} 的视频信息。"}
        else:
            video = {"status": "failed", "message": f"{bvid} 未返回有效的视频分 P 信息。"}
    except (BiliApiError, RequestBlocked) as exc:
        video = {"status": "failed", "message": f"{bvid} · " + _config_bili_error(exc, bool(sessdata), login_ok)}
    return login, video


def _config_bili_error(exc: BiliApiError | RequestBlocked, configured: bool, login_ok: bool | None) -> str:
    if isinstance(exc, RequestBlocked) and exc.snapshot.get("logged_out"):
        login_ok = False
    codes = []
    if exc.http_status:
        codes.append(f"HTTP {exc.http_status}")
    if exc.business_code is not None:
        codes.append(f"业务码 {exc.business_code}")
    hint = sessdata_hint(exc.http_status, exc.business_code, configured=configured, login_ok=login_ok)
    if not hint:
        hint = {"not_found": "视频不存在或已删除。", "permission": "请核对账号对此视频的访问权限。",
                "authentication": "请检查登录状态及账号权限。", "blocked": "请求受到拦截，请等待冷却后在运行台检查是否恢复。",
                "rate_limit": "请等待限流冷却后在运行台检查是否恢复。",
                "proxy": "请检查 B站代理设置。"}.get(exc.category, "请检查网络、代理和接口响应。")
    return "请求失败" + (f"（{'，'.join(codes)}）" if codes else "") + "。" + hint


@app.get("/api/meta")
def meta() -> dict:
    cfg = load_config()
    models: dict[str, bool] = {}
    if cfg.model_cache_dir.is_dir():
        for d in sorted(cfg.model_cache_dir.iterdir()):
            if d.is_dir():
                models[d.name] = is_complete(d)
    return {
        "gpu": _has_gpu(),
        "python": sys.version.split()[0],
        "models": models,
        "completed": len(State(cfg.state_path).completed()),
        "state_path": str(cfg.state_path),
    }


# ---------------------------------------------------------------- 任务
@app.get("/api/task-records")
def task_record_list(platform: Literal['bilibili', 'douyin'] = 'bilibili') -> dict:
    records = douyin_records if platform == 'douyin' else task_records
    return {"records": records.listing(load_config())}


@app.get("/api/task-records/{record_id}")
def task_record_get(record_id: str, platform: Literal['bilibili', 'douyin'] = 'bilibili') -> dict:
    records = douyin_records if platform == 'douyin' else task_records
    return records.get(load_config(), record_id)


@app.delete("/api/task-records/{record_id}")
def task_record_delete(record_id: str, platform: Literal['bilibili', 'douyin'] = 'bilibili',
                       delete_artifacts: bool = False) -> dict:
    cfg = load_config()
    with manager.idle_guard(cfg.state_path):
        records = douyin_records if platform == 'douyin' else task_records
        removed = records.delete(cfg, record_id, delete_artifacts)
        manager.forget_record(record_id)
        return {"ok": True, "removed_artifacts": removed}


@app.post("/api/task-records")
def task_record_save(body: TaskRecordIn, platform: Literal['bilibili', 'douyin'] = 'bilibili') -> dict:
    cfg = load_config()
    with manager.idle_guard(cfg.state_path):
        records = douyin_records if platform == 'douyin' else task_records
        if platform == 'bilibili' and body.run_options.platform != 'bilibili':
            raise HTTPException(400, '历史平台与请求参数不一致')
        return {"record": records.save(cfg, body)}


@app.get("/api/tasks")
def task_status(platform: Literal['bilibili', 'douyin', 'youtube', 'xiaoetong'] = 'bilibili') -> dict:
    return manager.snapshot(load_config(), platform)


@app.post('/api/xiaoetong/preview')
def xiaoetong_preview(body: XiaoetongPreviewIn) -> dict:
    try:
        return {'target': xiaoetong_tasks.parse_target(body.url)}
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None


@app.get('/api/xiaoetong/browsers')
def xiaoetong_browsers() -> dict:
    from bili2text.xiaoetong_session import list_browsers
    return list_browsers()


@app.post('/api/xiaoetong/access')
def xiaoetong_access(body: XiaoetongAccessIn) -> dict:
    try:
        target = xiaoetong_tasks.parse_target(body.url)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    cfg = load_config()
    params = body.model_dump()
    params['url'] = target['source_url']
    if not manager.start(cfg, {'platform': 'xiaoetong', 'xiaoetong_access': params}):
        raise HTTPException(409, manager.message or '已有任务运行，请稍后验证课程')
    return {'ok': True, 'snapshot': manager.snapshot(cfg, 'xiaoetong')}


@app.get('/api/xiaoetong/tasks')
def xiaoetong_task_list() -> dict:
    return {'records': xiaoetong_tasks.listing(load_config(), manager.xiaoetong_active_id())}


@app.get('/api/xiaoetong/tasks/{record_id}')
def xiaoetong_task_get(record_id: str) -> dict:
    return {'record': xiaoetong_tasks.view(xiaoetong_tasks.get(load_config(), record_id), manager.xiaoetong_active_id())}


@app.delete('/api/xiaoetong/tasks/{record_id}')
def xiaoetong_task_delete(record_id: str, delete_artifacts: bool = False) -> dict:
    cfg = load_config()
    with manager.idle_guard(cfg.state_path):
        return {"ok": True, "removed_artifacts": xiaoetong_tasks.delete(cfg, record_id, delete_artifacts)}


@app.post('/api/xiaoetong/tasks')
def xiaoetong_task_create(body: XiaoetongTaskIn) -> dict:
    cfg = load_config()
    with manager.idle_guard(cfg.state_path):
        record = xiaoetong_tasks.create(cfg, body)
    if not manager.start(cfg, {'platform': 'xiaoetong', 'xiaoetong_task_id': record['id']}):
        raise HTTPException(409, manager.message or '已有任务运行；本任务已保存，可从历史手动恢复')
    return {'ok': True, 'record': xiaoetong_tasks.view(xiaoetong_tasks.get(cfg, record['id']), manager.xiaoetong_active_id())}


@app.post('/api/xiaoetong/tasks/{record_id}/resume')
def xiaoetong_task_resume(record_id: str, body: XiaoetongResumeIn = XiaoetongResumeIn()) -> dict:
    cfg = load_config()
    with manager.idle_guard(cfg.state_path):
        record = xiaoetong_tasks.get(cfg, record_id)
        if record['status'] == 'done':
            raise HTTPException(409, '该任务已完成；如需再次强制转写，请新建任务')
    params = {'platform': 'xiaoetong', 'xiaoetong_task_id': record_id}
    if body.browser is not None:
        params['browser'] = body.browser
    if not manager.start(cfg, params):
        raise HTTPException(409, manager.message or '已有任务运行，请稍后从历史手动恢复')
    return {'ok': True, 'record': xiaoetong_tasks.view(xiaoetong_tasks.get(cfg, record_id), manager.xiaoetong_active_id())}


@app.get('/api/xiaoetong/collections')
def xiaoetong_collection_list() -> dict:
    return {'records': xiaoetong_collections.listing(load_config(), manager.xiaoetong_collection_active_id())}


@app.get('/api/xiaoetong/collections/{record_id}')
def xiaoetong_collection_get(record_id: str) -> dict:
    return {'record': xiaoetong_collections.view(xiaoetong_collections.get(load_config(), record_id), manager.xiaoetong_collection_active_id())}


@app.post('/api/xiaoetong/collections')
def xiaoetong_collection_create(body: XiaoetongCollectionIn) -> dict:
    try:
        source = xiaoetong_collections.parse_source(body.url)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    cfg = load_config()
    with manager.idle_guard(cfg.state_path):
        record = xiaoetong_collections.create(cfg, source['url'], body.browser)
    if not manager.start(cfg, {'platform': 'xiaoetong', 'xiaoetong_collection_id': record['id']}):
        raise HTTPException(409, manager.message or '已有任务运行；目录已保存，可从历史手动重新核对')
    return {'ok': True, 'record': xiaoetong_collections.view(xiaoetong_collections.get(cfg, record['id']), manager.xiaoetong_collection_active_id())}


@app.post('/api/xiaoetong/collections/{record_id}/resume')
def xiaoetong_collection_resume(record_id: str, body: XiaoetongResumeIn = XiaoetongResumeIn()) -> dict:
    cfg = load_config()
    with manager.idle_guard(cfg.state_path):
        xiaoetong_collections.get(cfg, record_id)
    params = {'platform': 'xiaoetong', 'xiaoetong_collection_id': record_id}
    if body.browser is not None:
        params['browser'] = body.browser
    if not manager.start(cfg, params):
        raise HTTPException(409, manager.message or '已有任务运行，请稍后从历史手动重新核对')
    return {'ok': True, 'record': xiaoetong_collections.view(xiaoetong_collections.get(cfg, record_id), manager.xiaoetong_collection_active_id())}


@app.post('/api/youtube/preview')
def youtube_preview(body: YoutubePreviewIn) -> dict:
    try:
        return {'target': youtube_tasks.parse_target(body.url)}
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None


@app.get('/api/youtube/tasks')
def youtube_task_list() -> dict:
    return {'records': youtube_tasks.listing(load_config(), manager.youtube_active_id())}


@app.get('/api/youtube/tasks/{record_id}')
def youtube_task_get(record_id: str) -> dict:
    return {'record': youtube_tasks.view(youtube_tasks.get(load_config(), record_id), manager.youtube_active_id())}


@app.delete('/api/youtube/tasks/{record_id}')
def youtube_task_delete(record_id: str, delete_artifacts: bool = False) -> dict:
    cfg = load_config()
    with manager.idle_guard(cfg.state_path):
        return {"ok": True, "removed_artifacts": youtube_tasks.delete(cfg, record_id, delete_artifacts)}


@app.post('/api/youtube/tasks')
def youtube_task_create(body: YoutubeTaskIn) -> dict:
    cfg = load_config()
    with manager.idle_guard(cfg.state_path):
        record = youtube_tasks.create(cfg, body)
    if not manager.start(cfg, {'platform': 'youtube', 'youtube_task_id': record['id']}):
        raise HTTPException(409, manager.message or '已有任务运行；本任务已保存，可从历史手动恢复')
    return {'ok': True, 'record': youtube_tasks.view(youtube_tasks.get(cfg, record['id']), manager.youtube_active_id())}


@app.post('/api/youtube/tasks/{record_id}/resume')
def youtube_task_resume(record_id: str, body: YoutubeResumeIn = YoutubeResumeIn()) -> dict:
    cfg = load_config()
    with manager.idle_guard(cfg.state_path):
        record = youtube_tasks.get(cfg, record_id)
        if record['status'] == 'done':
            raise HTTPException(409, '该任务已完成；如需再次强制转写，请新建任务')
    if not manager.start(cfg, {'platform': 'youtube', 'youtube_task_id': record_id}):
        raise HTTPException(409, manager.message or '已有任务运行，请稍后从历史手动恢复')
    return {'ok': True, 'record': youtube_tasks.view(youtube_tasks.get(cfg, record_id), manager.youtube_active_id())}


@app.get('/api/youtube/collections')
def youtube_collection_list() -> dict:
    return {'records': youtube_collections.listing(load_config(), manager.youtube_collection_active_id())}


@app.get('/api/youtube/collections/{record_id}')
def youtube_collection_get(record_id: str) -> dict:
    return {'record': youtube_collections.view(youtube_collections.get(load_config(), record_id), manager.youtube_collection_active_id())}


@app.post('/api/youtube/collections')
def youtube_collection_create(body: YoutubeCollectionIn) -> dict:
    try:
        source = youtube_collections.parse_source(body.url)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    cfg = load_config()
    with manager.idle_guard(cfg.state_path):
        record = youtube_collections.create(cfg, source['url'])
    if not manager.start(cfg, {'platform': 'youtube', 'youtube_collection_id': record['id']}):
        raise HTTPException(409, manager.message or '已有任务运行；清单已保存，可从历史继续采集')
    return {'ok': True, 'record': youtube_collections.view(youtube_collections.get(cfg, record['id']), manager.youtube_collection_active_id())}


@app.post('/api/youtube/collections/{record_id}/resume')
def youtube_collection_resume(record_id: str, body: YoutubeResumeIn = YoutubeResumeIn()) -> dict:
    cfg = load_config()
    with manager.idle_guard(cfg.state_path):
        record = youtube_collections.get(cfg, record_id)
        if record['status'] == 'done':
            raise HTTPException(409, '清单已完整；如需刷新，请新建采集')
    if not manager.start(cfg, {'platform': 'youtube', 'youtube_collection_id': record_id}):
        raise HTTPException(409, manager.message or '已有任务运行，请稍后继续采集')
    return {'ok': True, 'record': youtube_collections.view(youtube_collections.get(cfg, record_id), manager.youtube_collection_active_id())}


@app.post('/api/youtube/collections/{record_id}/start')
def youtube_queue_create(record_id: str, body: YoutubeQueueIn) -> dict:
    cfg = load_config()
    with manager.idle_guard(cfg.state_path):
        record = youtube_queue.create(cfg, record_id, body.model_dump())
    if not manager.start(cfg, {'platform': 'youtube', 'youtube_queue_id': record['id']}):
        raise HTTPException(409, manager.message or '已有任务运行；队列已保存，可从历史继续')
    return {'ok': True, 'record': youtube_queue.view(cfg, youtube_queue.get(cfg, record['id']), manager.youtube_queue_active_id())}


@app.post('/api/xiaoetong/queues')
def xiaoetong_queue_create(body: XiaoetongQueueIn) -> dict:
    cfg = load_config()
    try:
        with manager.idle_guard(cfg.state_path):
            record = xiaoetong_queue.create(cfg, body.model_dump())
    except ValueError as exc:
        if isinstance(exc, task_records.TaskRecordError):
            raise
        raise HTTPException(400, str(exc)) from None
    if not manager.start(cfg, {'platform': 'xiaoetong', 'xiaoetong_queue_id': record['id']}):
        raise HTTPException(409, manager.message or '已有任务运行；队列已保存，请从历史手动继续')
    return {'ok': True, 'record': xiaoetong_queue.view(cfg, xiaoetong_queue.get(cfg, record['id']), manager.xiaoetong_queue_active_id())}


@app.get('/api/xiaoetong/queues')
def xiaoetong_queue_list() -> dict:
    return {'records': xiaoetong_queue.listing(load_config(), manager.xiaoetong_queue_active_id())}


@app.get('/api/xiaoetong/queues/{record_id}')
def xiaoetong_queue_get(record_id: str) -> dict:
    cfg = load_config()
    return {'record': xiaoetong_queue.view(cfg, xiaoetong_queue.get(cfg, record_id), manager.xiaoetong_queue_active_id())}


def _xiaoetong_queue_continue(record_id, retry, browser):
    cfg = load_config()
    with manager.idle_guard(cfg.state_path):
        record = xiaoetong_queue.view(cfg, xiaoetong_queue.get(cfg, record_id))
        if not record['retryable' if retry else 'resumable']:
            raise HTTPException(409, '没有可重试的失败项' if retry else '该队列不可继续；有失败项时请先单独重试')
    if not manager.start(cfg, {'platform': 'xiaoetong', 'xiaoetong_queue_id': record_id, 'queue_retry': retry, 'browser': browser}):
        raise HTTPException(409, manager.message or '已有任务运行，请稍后继续')
    return {'ok': True, 'record': xiaoetong_queue.view(cfg, xiaoetong_queue.get(cfg, record_id), manager.xiaoetong_queue_active_id())}


@app.post('/api/xiaoetong/queues/{record_id}/resume')
def xiaoetong_queue_resume(record_id: str, body: XiaoetongResumeIn = XiaoetongResumeIn()) -> dict:
    return _xiaoetong_queue_continue(record_id, False, body.browser)


@app.post('/api/xiaoetong/queues/{record_id}/retry')
def xiaoetong_queue_retry(record_id: str, body: XiaoetongResumeIn = XiaoetongResumeIn()) -> dict:
    return _xiaoetong_queue_continue(record_id, True, body.browser)


@app.post('/api/xiaoetong/queues/{record_id}/abandon')
def xiaoetong_queue_abandon(record_id: str, body: YoutubeResumeIn = YoutubeResumeIn()) -> dict:
    cfg = load_config()
    with manager.idle_guard(cfg.state_path):
        record = xiaoetong_queue.abandon(cfg, record_id)
        return {'ok': True, 'record': xiaoetong_queue.view(cfg, record)}


@app.get('/api/youtube/queues')
def youtube_queue_list() -> dict:
    return {'records': youtube_queue.listing(load_config(), manager.youtube_queue_active_id())}


@app.get('/api/youtube/queues/{record_id}')
def youtube_queue_get(record_id: str) -> dict:
    cfg = load_config()
    return {'record': youtube_queue.view(cfg, youtube_queue.get(cfg, record_id), manager.youtube_queue_active_id())}


def _youtube_queue_continue(record_id, retry):
    cfg = load_config()
    with manager.idle_guard(cfg.state_path):
        record = youtube_queue.view(cfg, youtube_queue.get(cfg, record_id))
        if not record['retryable' if retry else 'resumable']:
            raise HTTPException(409, '没有可重试的失败项' if retry else '该队列不可继续；有失败项时请先单独重试')
    if not manager.start(cfg, {'platform': 'youtube', 'youtube_queue_id': record_id, 'queue_retry': retry}):
        raise HTTPException(409, manager.message or '已有任务运行，请稍后继续')
    return {'ok': True, 'record': youtube_queue.view(cfg, youtube_queue.get(cfg, record_id), manager.youtube_queue_active_id())}


@app.post('/api/youtube/queues/{record_id}/resume')
def youtube_queue_resume(record_id: str, body: YoutubeResumeIn = YoutubeResumeIn()) -> dict:
    return _youtube_queue_continue(record_id, False)


@app.post('/api/youtube/queues/{record_id}/retry')
def youtube_queue_retry(record_id: str, body: YoutubeResumeIn = YoutubeResumeIn()) -> dict:
    return _youtube_queue_continue(record_id, True)


@app.post('/api/youtube/queues/{record_id}/abandon')
def youtube_queue_abandon(record_id: str, body: YoutubeResumeIn = YoutubeResumeIn()) -> dict:
    cfg = load_config()
    with manager.idle_guard(cfg.state_path):
        record = youtube_queue.abandon(cfg, record_id)
        return {'ok': True, 'record': youtube_queue.view(cfg, record)}


@app.delete("/api/youtube/queues/{record_id}")
def youtube_queue_delete(record_id: str, delete_artifacts: bool = False) -> dict:
    cfg = load_config()
    with manager.idle_guard(cfg.state_path):
        return youtube_queue.delete(cfg, record_id, delete_artifacts)


@app.delete("/api/xiaoetong/queues/{record_id}")
def xiaoetong_queue_delete(record_id: str, delete_artifacts: bool = False) -> dict:
    cfg = load_config()
    with manager.idle_guard(cfg.state_path):
        return xiaoetong_queue.delete(cfg, record_id, delete_artifacts)


@app.get("/api/douyin/collections")
def douyin_collection_list() -> dict:
    return {"records": douyin_collections.listing(load_config())}


@app.get("/api/douyin/collections/{record_id}")
def douyin_collection_get(record_id: str) -> dict:
    cfg = load_config()
    return douyin_collections.with_transcription_tasks(cfg, douyin_collections.get(cfg, record_id))


@app.post("/api/douyin/collections")
def douyin_collection_collect(body: DouyinCollectionIn) -> dict:
    cfg = load_config()
    with manager.idle_guard(cfg.state_path):
        DouyinAccess(cfg.state_path, cfg.request_sleep).check_allowed()
        if body.record_id:
            record = douyin_collections.get(cfg, body.record_id)
            if record['complete']:
                raise HTTPException(400, '该清单已采集完整；如需更新，请按来源链接新建采集')
            params = {'collection_record_id': record['id']}
        else:
            params = {'collection_url': parse_source(body.url)['url']}
    if not manager.start(cfg, dict(params, platform='douyin')):
        raise HTTPException(409, manager.message or '已有任务运行，请结束后采集')
    return {'ok': True}


@app.delete("/api/douyin/collections/{record_id}/task")
def douyin_collection_task_delete(record_id: str, delete_artifacts: bool = False,
                                  task_id: str | None = None) -> dict:
    cfg = load_config()
    with manager.idle_guard(cfg.state_path):
        removed = douyin_collections.delete_task(cfg, record_id, delete_artifacts, task_id)
        return {"ok": True, "removed_artifacts": removed}


@app.post("/api/douyin/collections/{record_id}/start")
def douyin_collection_start(record_id: str, body: DouyinCollectionRunIn) -> dict:
    cfg = load_config()
    with manager.idle_guard(cfg.state_path):
        record = douyin_collections.get(cfg, record_id)
        if not record['complete'] or not record['items']:
            raise HTTPException(400, '整批转写需要已确认完整且非空的清单')
        if body.model:
            cfg.asr_model = body.model
        if body.language:
            cfg.language = body.language
        if body.no_subtitle:
            cfg.prefer_subtitle = False
        directory = task_artifacts.validate_dir(cfg, body.artifact_dir)
    if not manager.start(cfg, {'platform': 'douyin', 'collection_id': record_id, 'force': body.force,
                               'artifact_dir': directory}):
        raise HTTPException(409, manager.message or '已有未完成任务，请先继续或重试')
    return {'ok': True}


@app.post("/api/tasks/start")
def task_start(body: RunIn) -> dict:
    params = body.model_dump()
    cfg = load_config()
    params['artifact_dir'] = (task_artifacts.validate_dir(cfg, body.artifact_dir)
                              if 'artifact_dir' in body.model_fields_set else None)
    if body.platform == 'douyin':
        with manager.idle_guard(cfg.state_path):
            if douyin_collections.has_unfinished(cfg):
                raise HTTPException(409, '已有未完成的抖音整批任务，请继续或仅重试失败项')
            record = douyin_records.get(cfg, body.task_record_id) if body.task_record_id else None
            if record:
                cfg = douyin_records.restore_config(cfg, record)
            DouyinAccess(cfg.state_path, cfg.request_sleep).check_allowed()
            urls = body.urls or (record['inputs']['urls'].splitlines() if record else [])
            preview = parse_inputs(urls, proxies={'douyin': cfg.douyin_proxy},
                                   douyin_access=DouyinAccess(cfg.state_path, cfg.request_sleep))
            if (preview['rejected'] or not preview['accepted']
                    or any(item['platform'] != 'douyin' for item in preview['accepted'])):
                raise HTTPException(400, '抖音任务包含无效或其他平台输入，请先预览并修正')
            if record and [item['entry_url'] for item in preview['accepted']] != record['inputs']['urls'].splitlines():
                raise HTTPException(400, '输入与抖音历史不一致，请另存新任务')
            options = dict(record['run_options']) if record else {}
            options.update(body.model_dump(exclude_unset=True))
            if options.get('model'):
                cfg.asr_model = options['model']
            if options.get('language'):
                cfg.language = options['language']
            if options.get('no_subtitle'):
                cfg.prefer_subtitle = False
            if not record and params['artifact_dir']:
                record = douyin_records.save(cfg, TaskRecordIn(
                    inputs={'urls': '\n'.join(item['entry_url'] for item in preview['accepted'])}, run_options=body))
                params['task_record_id'] = record['id']
            params.update(targets=preview['accepted'], force=bool(options.get('force')), urls=[])
        if not manager.start(cfg, params):
            raise HTTPException(409, manager.message or '已有任务运行，或抖音待办尚未完成')
        return {'ok': True}
    record = task_records.get(cfg, body.task_record_id) if body.task_record_id else None
    if record is not None:
        cfg = task_records.restore_config(cfg, record)
    RequestGovernor(cfg.state_path, interval=cfg.request_sleep).check_allowed()
    if body.whole_season:
        if (not record or body.bvids or body.urls or body.mid is not None or body.limit is not None
                or body.scope != "all" or body.batch_index):
            raise HTTPException(400, "整合集转写需要已保存的合集，不可同时指定其他目标、范围或批次")
        targets = task_records.whole_season_targets(record)
        if not targets:
            raise HTTPException(400, "请先采集并保存完整的合集清单")
        params.update(bvids=targets, batch_index=task_records.WHOLE_SEASON)
    elif (body.bvids or body.urls) and body.mid:
        raise HTTPException(400, "视频列表与本次 UID 不能同时指定，请选择一种目标")
    elif body.bvids or body.urls:
        preview = task_preview(body)
        if preview["rejected"]:
            raise HTTPException(400, "输入包含拒绝项，请先预览并修正：" + preview["rejected"][0]["reason"])
        if any(item["platform"] != "bilibili" for item in preview["accepted"]):
            raise HTTPException(400, "B站页面只能执行 B站任务；抖音请使用独立抖音页面，YouTube 请使用独立 YouTube 页面。")
        params["bvids"] = [item["id"] for item in preview["accepted"]]
        params["urls"] = []
    if record is not None and record.get("browser_list") and not body.whole_season:
        videos = task_records.items(record, body.scope)
        expected = [item["bvid"] for item in videos[body.batch_index * 100:(body.batch_index + 1) * 100]]
        if not expected or not set(expected).issubset(params["bvids"]):
            raise HTTPException(400, "当前输入与任务记录所选批次不一致，请重新导入该批次，或另存为新任务")
    if params.get("model"):
        cfg.asr_model = params["model"]
    if params.get("no_subtitle"):
        cfg.prefer_subtitle = False
    if params.get("mid"):
        cfg.mid = params["mid"]
    if body.language:
        cfg.language = body.language

    # 本次 UID 留空时回退已保存配置，合并后判断。
    if not params.get("bvids") and not cfg.mid:
        raise HTTPException(
            400,
            "没有目标：请在配置页保存 UP主 UID，或在运行台填写 UID / BV 号 / 视频链接。",
        )
    # 任务前再校验一次凭证，早失败早报错
    if not params.get("bvids") and not cfg.sessdata:
        raise HTTPException(
            400,
            "要按 UP主 抓取必须配 SESSDATA（清单接口需要登录态）。"
            "不配凭证的话只能用 BV 号模式。",
        )

    if not record and params['artifact_dir']:
        with manager.idle_guard(cfg.state_path):
            record = task_records.save(cfg, TaskRecordIn(
                inputs={'bvids': '\n'.join(params['bvids']), 'urls': '\n'.join(params['urls'])}, run_options=body))
            params['task_record_id'] = record['id']
    if not manager.start(cfg, params):
        raise HTTPException(409, "已有任务在运行，先等它结束或点停止")
    return {"ok": True}


@app.post("/api/tasks/preview")
def task_preview(body: RunIn) -> dict:
    if (body.bvids or body.urls) and body.mid:
        raise HTTPException(400, "视频列表与本次 UID 不能同时指定，请选择一种目标")
    cfg = load_config()
    with manager.idle_guard(cfg.state_path):
        result = parse_inputs([*body.bvids, *body.urls], proxies={
            "bilibili": cfg.bilibili_proxy, "youtube": cfg.youtube_proxy, "douyin": cfg.douyin_proxy,
        }, governor=RequestGovernor(cfg.state_path, interval=cfg.request_sleep),
            douyin_access=DouyinAccess(cfg.state_path, interval=cfg.request_sleep))
        if body.platform == 'douyin':
            other = [item for item in result['accepted'] if item['platform'] != 'douyin']
            result['accepted'] = [item for item in result['accepted'] if item['platform'] == 'douyin']
            result['duplicates'] = [item for item in result['duplicates'] if item['platform'] == 'douyin']
            result['rejected'].extend({'input': '其他平台条目', 'reason': '抖音页面只接受普通抖音或精选单视频'} for _ in other)
        return result


@app.post("/api/tasks/browser-list")
def task_browser_list(body: BrowserListIn) -> dict:
    try:
        source = parse_page_url(body.url)
    except BrowserListError as exc:
        raise HTTPException(400, str(exc)) from None
    cfg = load_config()
    RequestGovernor(cfg.state_path, interval=cfg.request_sleep).check_allowed()
    if not manager.start(cfg, {"browser_list": source["url"], "scope": body.scope}):
        raise HTTPException(409, "已有任务在运行，请等待结束后获取 BV")
    return {"ok": True}


@app.post("/api/tasks/retry")
def task_retry(platform: Literal['bilibili', 'douyin'] = 'bilibili') -> dict:
    if not manager.retry_failed(load_config(), platform):
        raise HTTPException(409, "当前正在运行，或没有可重试的失败项")
    return {"ok": True}


@app.post("/api/tasks/resume")
def task_resume(platform: Literal['bilibili', 'douyin'] = 'bilibili') -> dict:
    if not manager.resume(load_config(), platform):
        raise HTTPException(409, "当前正在运行，或没有可继续的未处理项")
    return {"ok": True}


@app.post("/api/tasks/recheck")
def task_recheck(platform: Literal['bilibili', 'douyin'] = 'bilibili') -> dict:
    if not manager.recheck(load_config(), platform):
        raise HTTPException(409, "当前正在运行，请等待结束后检查")
    return {"ok": True}


@app.post("/api/tasks/cancel-cooldown")
def task_cancel_cooldown(platform: Literal['bilibili', 'douyin'] = 'bilibili') -> dict:
    cfg = load_config()
    with manager.idle_guard(cfg.state_path):
        policy = (DouyinAccess(cfg.state_path, cfg.request_sleep).cancel_cooldown() if platform == 'douyin'
                  else RequestGovernor(cfg.state_path, interval=cfg.request_sleep).cancel_cooldown())
        manager.emit({"type": "status", "status": manager.status, 'platform': platform})
    return {"ok": True, "request_policy": policy}


@app.post("/api/tasks/stop")
def task_stop(platform: Literal['bilibili', 'douyin', 'youtube', 'xiaoetong'] = 'bilibili') -> dict:
    manager.stop(platform)
    return {"ok": True}


@app.get("/api/tasks/events", response_class=EventSourceResponse)
async def task_events(request: Request, after: int = Query(0, ge=0), run_id: str | None = None,
                      platform: Literal['bilibili', 'douyin', 'youtube', 'xiaoetong'] = 'bilibili'):
    """每个页面独立读取有界历史，终态仍可通过快照恢复。"""
    cursor = request.headers.get("last-event-id", "")
    if cursor:
        try:
            run_id, raw_id = cursor.rsplit(":", 1)
            after = int(raw_id)
            if after < 0:
                raise ValueError
        except ValueError:
            after, run_id = 0, None
    while not await request.is_disconnected():
        batch = await asyncio.to_thread(manager.read_events, after, run_id, 1.0)
        if batch["truncated"] or (run_id and run_id != batch["run_id"]):
            snap = await asyncio.to_thread(manager.snapshot, load_config(), platform)
            run_id, after = snap["run_id"], snap["last_event_id"]
            yield ServerSentEvent(data={"type": "snapshot", "snapshot": snap, "truncated": batch["truncated"]}, id=f"{run_id}:{after}")
            continue
        run_id = batch["run_id"]
        for event in batch["events"]:
            after = event["id"]
            yield ServerSentEvent(data=event, id=f"{run_id}:{after}")


# ---------------------------------------------------------------- 稿件库
@app.post("/api/library/import")
async def library_import(request: Request) -> dict:
    payload = bytearray()
    async for chunk in request.stream():
        payload.extend(chunk)
        if len(payload) > 24 * 1024 * 1024:
            raise HTTPException(413, "附件请求过大；每批正文合计最多 10 MiB")
    try:
        data = ImportIn.model_validate_json(payload)
    except ValidationError as exc:
        raise RequestValidationError(exc.errors()) from None

    def commit():
        cfg = load_config()
        with manager.idle_guard(cfg.state_path):
            return import_attachments(cfg, [item.model_dump() for item in data.files])

    return await asyncio.to_thread(commit)


@app.get("/api/library")
def library_list() -> dict:
    articles = list_articles()
    ups = sorted({a["up"] for a in articles})
    return {"articles": articles, "ups": ups}


@app.get("/api/library/{bvid}")
def library_article(bvid: str) -> dict:
    art = get_article(load_config(), bvid)
    if art is None:
        raise HTTPException(404, "没有这个视频的转写产物")
    return art


@app.delete("/api/library/{bvid}")
def library_delete(bvid: str) -> dict:
    """删除一篇稿件：转写产物（srt/md/txt）+ 状态记录。音频缓存保留。"""
    try:
        validate_media_key(bvid)
    except ValueError:
        raise HTTPException(400, "非法的视频标识") from None
    cfg = load_config()
    with manager.idle_guard(cfg.state_path):
        removed = delete_article(cfg, bvid)
    return {"ok": True, "removed": removed, "summaries_stale": True, "message": "已删除稿件；已有汇总是历史副本，需要按原范围重新生成。"}
