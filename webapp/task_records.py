"""本地任务记录：保留采集清单和批次进度，不复制凭据或改写全局配置。"""
from __future__ import annotations

import copy
from dataclasses import fields
import json
import math
from pathlib import Path
import re
import time
from uuid import uuid4

from pydantic import ValidationError

from bili2text.browser_list import parse_page_url
from bili2text.config import Config, DISTILL_FIELDS, SECRET_FIELDS
from bili2text.storage import atomic_write, project_lock
from . import task_artifacts
from .schemas import TaskRecordIn

_CONFIG_FIELDS = {field.name for field in fields(Config)} - set(SECRET_FIELDS) - DISTILL_FIELDS - {
    "quality_context_tokens", "quality_max_output_tokens"}
_OPTIONS = ("artifact_dir", "mid", "limit", "model", "force", "no_subtitle", "language")
_MAX_BYTES = 16 * 1024 * 1024
WHOLE_SEASON = -1


class TaskRecordError(ValueError):
    pass


def _path(cfg):
    return cfg.state_path.with_name("task-records.json")


def _record(data):
    if not isinstance(data, dict) or set(data) != {
        "id", "created_at", "updated_at", "config", "browser_list", "scope", "batch_index",
        "inputs", "run_options", "batches",
    }:
        raise ValueError
    if isinstance(record_options := data["run_options"], dict):
        record_options.setdefault("artifact_dir", "")
    for key in ("created_at", "updated_at"):
        value = data[key]
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
            raise ValueError
    if set(data["config"]) != _CONFIG_FIELDS:
        raise ValueError
    Config(**data["config"], quality_api_key="validation-only" if data["config"].get("quality_enabled") else "")
    parsed = TaskRecordIn.model_validate({key: data[key] for key in
                                        ("id", "browser_list", "scope", "batch_index", "inputs", "run_options")}, strict=True)
    if not parsed.id or set(data["run_options"]) != set(_OPTIONS):
        raise ValueError
    browser = data["browser_list"]
    if browser:
        if browser["url"]:
            parse_page_url(browser["url"])
        bvids = [item["bvid"] for item in browser["items"]]
        if len(set(bvids)) != len(bvids):
            raise ValueError
    if not isinstance(data["batches"], dict) or len(data["batches"]) > 201:
        raise ValueError
    for key, value in data["batches"].items():
        if key != f"all:{WHOLE_SEASON}" and not re.fullmatch(r"(?:all|charge):(?:[0-9]|[1-9][0-9])", key):
            raise ValueError
        if (not isinstance(value, dict) or set(value) != {"status", "updated_at", "run_id"}
                or value["status"] not in {"running", "done", "pending", "stopped", "error", "paused", "incomplete", "done_with_failures"}
                or not isinstance(value["updated_at"], (int, float)) or not math.isfinite(value["updated_at"])
                or not isinstance(value["run_id"], str) or not re.fullmatch(r"[0-9a-f]{32}", value["run_id"])):
            raise ValueError
    return data


def load(cfg):
    path = _path(cfg)
    backup = path.with_suffix(".backup.json")
    try:
        if path.is_symlink() or backup.is_symlink():
            raise ValueError
        if not path.exists():
            if backup.exists():
                raise ValueError
            return {"version": 1, "records": [], "active": None}
        if path.stat().st_size > _MAX_BYTES:
            raise ValueError
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or set(data) != {"version", "records", "active"} or data["version"] != 1:
            raise ValueError
        if not isinstance(data["records"], list) or len(data["records"]) > 500:
            raise ValueError
        ids = [_record(record)["id"] for record in data["records"]]
        if len(ids) != len(set(ids)):
            raise ValueError
        active = data["active"]
        if active is not None:
            if (not isinstance(active, dict) or set(active) != {"id", "scope", "batch_index", "targets"}
                    or active["id"] not in ids or active["scope"] not in {"all", "charge"}
                    or type(active["batch_index"]) is not int or not WHOLE_SEASON <= active["batch_index"] < 100
                    or (active["batch_index"] == WHOLE_SEASON and active["scope"] != "all")
                    or not isinstance(active["targets"], list) or len(active["targets"]) > 10000
                    or any(not isinstance(bvid, str) or not re.fullmatch(r"BV[0-9A-Za-z]{10}", bvid) for bvid in active["targets"])):
                raise ValueError
        return data
    except (ValueError, TypeError, KeyError, OSError, ValidationError):
        raise TaskRecordError("任务记录损坏或不可读，已停止覆盖；请核对 task-records.json 及 task-records.backup.json") from None


def _write(cfg, data):
    path = _path(cfg)
    payload = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    if len(data["records"]) > 500 or len(payload.encode("utf-8")) > _MAX_BYTES:
        raise TaskRecordError("任务记录已达本地容量上限，原记录保留；请先备份任务记录文件")
    if path.exists():
        atomic_write(path.with_suffix(".backup.json"), path.read_bytes())
    atomic_write(path, payload)


def get(cfg, record_id):
    for record in load(cfg)["records"]:
        if record["id"] == record_id:
            return copy.deepcopy(record)
    raise TaskRecordError("没有这个任务号，请刷新历史任务列表")


def items(record, scope=None):
    videos = (record.get("browser_list") or {}).get("items", [])
    return [video for video in videos if (scope or record["scope"]) != "charge" or video.get("charge_only")]


def whole_season_targets(record):
    browser = record.get("browser_list")
    if (not browser or not browser["url"] or not browser["complete"] or browser["stopped"]
            or "season_id" not in parse_page_url(browser["url"])):
        return []
    targets = [video["bvid"] for video in browser["items"]]
    return targets if len({bvid.casefold() for bvid in targets}) == len(targets) else []


def summarize(record):
    videos = items(record)
    browser = record["browser_list"]
    count = len(videos) if browser else sum(sum(bool(line.strip()) for line in record["inputs"][key].splitlines()) for key in ("bvids", "urls"))
    uid = record["run_options"].get("mid") or record["config"]["mid"]
    if browser and browser.get("url"):
        page = parse_page_url(browser["url"])
        source = f"UP {page['mid']}"
        if "season_id" in page:
            source += f" · 合集 {page['season_id']}"
    elif count:
        source = next((line.strip() for line in record["inputs"]["bvids"].splitlines() if line.strip()), "视频清单")
    else:
        source = f"UP {uid}" if uid else "待填目标"
    total = math.ceil(count / 100) if count else 1
    completed = [index for index in range(total) if record["batches"].get(f"{record['scope']}:{index}", {}).get("status") == "done"]
    return {key: copy.deepcopy(record[key]) for key in ("id", "created_at", "updated_at", "scope", "batch_index", "config")} | {
        "item_count": count, "total_batches": total, "completed_batches": completed,
        "platform": "bilibili", "source_label": source, "list_complete": bool(browser["complete"]) if browser else bool(count),
    }


def listing(cfg):
    return [summarize(record) for record in sorted(load(cfg)["records"], key=lambda record: record["updated_at"], reverse=True)]


def save(cfg, body: TaskRecordIn):
    directory = task_artifacts.validate_dir(cfg, body.run_options.artifact_dir)
    body = body.model_copy(update={"run_options": body.run_options.model_copy(update={"artifact_dir": directory})})
    with project_lock(cfg.state_path):
        data = load(cfg)
        previous = next((record for record in data["records"] if record["id"] == body.id), None)
        if body.id and previous is None:
            raise TaskRecordError("没有这个任务号，请刷新历史任务列表")
        if previous:
            record = copy.deepcopy(previous)
        else:
            record = {"id": uuid4().hex, "created_at": time.time(), "config": {
                key: getattr(cfg, key) for key in _CONFIG_FIELDS}, "batches": {}}
        record.update(updated_at=time.time(), scope=body.scope, batch_index=body.batch_index,
                      inputs=body.inputs.model_dump(),
                      run_options={key: getattr(body.run_options, key) for key in _OPTIONS})
        if body.browser_list is not None:
            record["browser_list"] = body.browser_list.model_dump()
        elif not previous:
            record["browser_list"] = None
        _record(record)
        if previous:
            data["records"][data["records"].index(previous)] = record
        else:
            data["records"].append(record)
        _write(cfg, data)
        return copy.deepcopy(record)


def save_collection(cfg, browser_list, scope="all"):
    previous = get(cfg, browser_list["record_id"]) if browser_list.get("record_id") else None
    snapshot = {key: browser_list[key] for key in ("url", "items", "pages", "complete", "stopped") if key in browser_list}
    snapshot["items"] = [{key: value for key, value in item.items() if key in {"bvid", "title", "charge_only"}}
                         for item in snapshot.get("items", [])]
    body = TaskRecordIn(id=previous["id"] if previous else None, browser_list=snapshot,
                        scope=previous["scope"] if previous else scope,
                        batch_index=previous["batch_index"] if previous else 0,
                        inputs=previous["inputs"] if previous else {},
                        run_options=previous["run_options"] if previous else {})
    return save(cfg, body)


def latest_browser(cfg):
    for record in sorted(load(cfg)["records"], key=lambda record: record["updated_at"], reverse=True):
        if record["browser_list"]:
            browser = copy.deepcopy(record["browser_list"])
            phase = "done" if browser["complete"] else ("stopped" if browser["stopped"] else "incomplete")
            browser.update(record_id=record["id"], phase=phase,
                           message="已恢复保存的 BV 清单；未重新采集")
            return browser
    return None


def restore_config(cfg, record):
    restored = copy.deepcopy(cfg)
    for key, value in record["config"].items():
        setattr(restored, key, value)
    restored.__post_init__()
    return restored


def begin(cfg, record_id, scope, batch_index, targets, run_id, artifact_dir=None):
    with project_lock(cfg.state_path):
        data = load(cfg)
        previous_active = data["active"]
        data["active"] = None
        if record_id:
            record = next(record for record in data["records"] if record["id"] == record_id)
            if batch_index == WHOLE_SEASON:
                if not targets or targets != whole_season_targets(record):
                    raise TaskRecordError("已保存合集的范围发生变化，请刷新后重新开始")
            else:
                record.update(scope=scope, batch_index=batch_index)
            if artifact_dir is not None:
                record["run_options"]["artifact_dir"] = artifact_dir
            record["updated_at"] = time.time()
            record["batches"][f"{scope}:{batch_index}"] = {"status": "running", "run_id": run_id, "updated_at": time.time()}
            data["active"] = {"id": record_id, "scope": scope, "batch_index": batch_index, "targets": targets}
        if _path(cfg).exists() or record_id:
            _write(cfg, data)
        return previous_active


def active(cfg, pending):
    data = load(cfg)
    link = data["active"]
    if not link or not pending or link["targets"] != pending["targets"]:
        return None
    if link["batch_index"] == WHOLE_SEASON:
        record = next(record for record in data["records"] if record["id"] == link["id"])
        if link["targets"] != whole_season_targets(record):
            return None
    return link


def finish(cfg, link, status, run_id, pending=None, *, previous_active=None):
    if not link and not previous_active:
        return
    with project_lock(cfg.state_path):
        data = load(cfg)
        if status == "error" and pending is None:
            data["active"] = previous_active
        if not link:
            _write(cfg, data)
            return
        record = next(record for record in data["records"] if record["id"] == link["id"])
        entry = {"status": status, "run_id": run_id, "updated_at": time.time()}
        record["batches"][f"{link['scope']}:{link['batch_index']}"] = entry
        mid = record["run_options"].get("mid") or record["config"]["mid"]
        if pending and not record["browser_list"] and mid and not link["targets"]:
            record["browser_list"] = {"url": f"https://space.bilibili.com/{mid}/video",
                                      "items": [{"bvid": bvid, "title": "", "charge_only": False} for bvid in pending["targets"]],
                                      "pages": pending["scan_pages"], "complete": not pending["list_incomplete"], "stopped": pending["list_incomplete"]}
        record["updated_at"] = time.time()
        if link["batch_index"] == WHOLE_SEASON:
            if not pending or pending["targets"] != link["targets"]:
                pending = None
                data["active"] = previous_active
            elif status == "done" and link["targets"] == whole_season_targets(record):
                for index in range(math.ceil(len(link["targets"]) / 100)):
                    record["batches"][f"all:{index}"] = entry
        elif status == "done":
            videos = items(record, link["scope"])
            total = math.ceil(len(videos) / 100)
            next_index = min(link["batch_index"] + 1, max(0, total - 1))
            if next_index != link["batch_index"] and videos:
                record["inputs"] = {"bvids": "\n".join(item["bvid"] for item in videos[next_index * 100:(next_index + 1) * 100]), "urls": ""}
                record["run_options"]["mid"] = None
            record["batch_index"] = next_index
        if pending:
            data["active"] = dict(link, targets=pending["targets"])
        _write(cfg, data)


def delete(cfg, record_id, delete_artifacts):
    with project_lock(cfg.state_path):
        data = load(cfg)
        record = next((row for row in data['records'] if row['id'] == record_id), None)
        if record is None:
            raise TaskRecordError('任务不存在，请刷新历史列表')
        removed = task_artifacts.cleanup(restore_config(cfg, record), record_id, delete_artifacts)
        if data['active'] and data['active']['id'] == record_id:
            from bili2text.pending import discard_pending, load_pending
            batch = load_pending(cfg)
            if batch and active(cfg, batch):
                discard_pending(cfg, batch['batch_id'])
            data['active'] = None
        data['records'].remove(record)
        _write(cfg, data)
        return removed
