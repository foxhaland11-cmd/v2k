"""只保存最近一次人工批次的已知目标和设置，不恢复后台线程。"""
from __future__ import annotations

import copy
import json
import threading
from uuid import uuid4

from .bili_api import validate_bvid
from .config import Config, MAX_MID
from .storage import atomic_write, project_lock

_SETTINGS = ("mid", "prefer_subtitle", "batch_size", "asr_model", "device", "compute_type",
             "language", "initial_prompt", "hf_endpoint", "model_source", "model_dir", "data_dir", "out_dir")
_FIELDS = {"version", "batch_id", "mode", "settings", "limit", "force", "targets", "finished",
           "failed", "list_incomplete", "scan_pages", "boundary", "boundary_changed"}
_MAX_TARGETS = 10000
# 状态页与任务线程只在短暂的待办文件读写期间互斥。
_pending_io = threading.Lock()


class PendingStateError(ValueError):
    def __init__(self, message, *, committed_batch=None):
        super().__init__(message)
        self.committed_batch = committed_batch


def _path(cfg):
    return cfg.state_path.with_name("pending-batch.json")


def _validate(data):
    if not isinstance(data, dict) or set(data) != _FIELDS or data.get("version") != 1:
        raise ValueError("待办记录结构无效")
    if not isinstance(data["batch_id"], str) or len(data["batch_id"]) != 32 or any(c not in "0123456789abcdef" for c in data["batch_id"]):
        raise ValueError("待办批次标识无效")
    if data["mode"] not in ("explicit", "up") or not isinstance(data["settings"], dict) or set(data["settings"]) != set(_SETTINGS):
        raise ValueError("待办设置无效")
    settings = data["settings"]
    for key, value in settings.items():
        if key in ("mid", "batch_size"):
            if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= MAX_MID or (key == "batch_size" and not 1 <= value <= 100):
                raise ValueError("待办目标或分页设置无效")
        elif key == "prefer_subtitle":
            if not isinstance(value, bool):
                raise ValueError("待办字幕设置无效")
        elif not isinstance(value, str) or len(value) > 16384:
            raise ValueError("待办文本设置无效")
    Config(**settings)
    if data["mode"] == "up" and not settings["mid"]:
        raise ValueError("待办缺少原 UP 主")
    if data["limit"] is not None and (isinstance(data["limit"], bool) or not isinstance(data["limit"], int) or data["limit"] < 1):
        raise ValueError("待办扫描上限无效")
    for key in ("force", "list_incomplete", "boundary_changed"):
        if not isinstance(data[key], bool):
            raise ValueError("待办状态无效")
    if isinstance(data["scan_pages"], bool) or not isinstance(data["scan_pages"], int) or data["scan_pages"] < 0:
        raise ValueError("待办清单进度无效")
    for key in ("targets", "finished", "failed", "boundary"):
        values = data[key]
        if not isinstance(values, list) or len(values) > _MAX_TARGETS or len(set(values)) != len(values):
            raise ValueError("待办目标数量或格式无效")
        for bvid in values:
            validate_bvid(bvid)
    if not set(data["finished"]) <= set(data["targets"]) or not set(data["failed"]) <= set(data["finished"]):
        raise ValueError("待办已处理范围无效")
    if data["limit"] is not None and len(data["targets"]) > data["limit"]:
        raise ValueError("待办超过原扫描范围")
    return data


def load_pending(cfg: Config) -> dict | None:
    path = _path(cfg)
    try:
        with _pending_io:
            return _read_pending(path)
    except PermissionError as exc:
        raise PendingStateError(
            f"无法读取待办文件 {path.name}。请关闭占用它的程序，并检查文件和项目目录的读取权限后重试。"
        ) from exc


def _read_pending(path):
    backup = path.with_name("pending-batch.backup.json")
    if path.is_symlink() or backup.is_symlink():
        raise PendingStateError("待办文件或备份不能是符号链接")
    try:
        size = path.stat().st_size
    except FileNotFoundError:
        try:
            backup.stat()
        except FileNotFoundError:
            return None
        raise PendingStateError("待办文件缺失但备份存在，请先显式恢复 pending-batch.backup.json")
    try:
        if size > 2 * 1024 * 1024:
            raise ValueError("待办文件过大")
        data = json.loads(path.read_text(encoding='utf-8'))
        return None if data == {'discarded': True} else _validate(data)
    except (ValueError, TypeError, UnicodeError) as exc:
        raise PendingStateError("待办文件损坏，已停止恢复；请检查 pending-batch.backup.json 或项目备份") from exc


def save_pending(cfg: Config, batch: dict) -> None:
    _validate(batch)
    payload = json.dumps(batch, ensure_ascii=False, indent=2)
    if len(payload.encode("utf-8")) > 2 * 1024 * 1024:
        raise ValueError("待办文件过大，请缩小本批扫描范围")
    path = _path(cfg)
    target = path
    previous = None
    try:
        with project_lock(cfg.state_path), _pending_io:
            previous = _read_pending(path)
            if previous is not None:
                original = path.read_bytes()
                target = path.with_name("pending-batch.backup.json")
                atomic_write(target, original)
            target = path
            atomic_write(target, payload)
    except PermissionError as exc:
        code = getattr(exc, "winerror", None)
        detail = f"（WinError {code}）" if code is not None else ""
        raise PendingStateError(
            f"保存待办进度失败{detail}，未能提交本次更新。请关闭占用 {target.name} 的程序，"
            "检查文件的只读属性和项目目录的修改权限。排除问题后，核对运行台的待办并继续。",
            committed_batch=previous if previous and previous["batch_id"] == batch["batch_id"] else None,
        ) from exc


def discard_pending(cfg, batch_id):
    with project_lock(cfg.state_path), _pending_io:
        path = _path(cfg)
        current = _read_pending(path)
        if current and current['batch_id'] == batch_id:
            atomic_write(path.with_name('pending-batch.backup.json'), path.read_bytes())
            atomic_write(path, '{"discarded":true}')


def new_batch(cfg: Config, bvids, limit, force) -> dict:
    targets = list(dict.fromkeys(bvids or []))
    if limit is not None:
        targets = targets[:limit]
    batch = {"version": 1, "batch_id": uuid4().hex, "mode": "explicit" if bvids else "up",
             "settings": {key: getattr(cfg, key) for key in _SETTINGS}, "limit": limit,
             "force": bool(force), "targets": targets, "finished": [], "failed": [],
             "list_incomplete": not bool(bvids), "scan_pages": 0, "boundary": [],
             "boundary_changed": False}
    return _validate(batch)


def restore_config(cfg: Config, batch: dict) -> Config:
    restored = copy.deepcopy(cfg)
    for key, value in _validate(batch)["settings"].items():
        if key != "batch_size":
            setattr(restored, key, value)
    restored.__post_init__()
    return restored


def summary(batch: dict | None) -> dict:
    if batch is None:
        return {"pending_count": 0, "pending_items": [], "failed_count": 0,
                "list_incomplete": False, "resumable": False, "scope_exhausted": False,
                "scan_limit": None, "batch_id": "", "mid": 0}
    finished = set(batch["finished"])
    remaining = [bvid for bvid in batch["targets"] if bvid not in finished]
    exhausted = batch["limit"] is not None and len(batch["targets"]) >= batch["limit"]
    return {"pending_count": len(remaining), "pending_items": remaining, "failed_count": len(batch["failed"]),
            "list_incomplete": batch["list_incomplete"],
            "resumable": bool(remaining or (batch["list_incomplete"] and not exhausted)),
            "scope_exhausted": exhausted, "scan_limit": batch["limit"],
            "batch_id": batch["batch_id"], "mid": batch["settings"]["mid"] if batch["mode"] == "up" else 0}


def pending_summary(cfg: Config) -> dict:
    return summary(load_pending(cfg))
