"""断点续跑状态：原子保存、显式恢复和跨入口写入保护。"""
from __future__ import annotations

import copy
import json
import math
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .inputs import media_identity, reject_case_collision, validate_media_key
from .storage import atomic_write, project_lock


class StateCorruptionError(ValueError):
    pass


def _validate(data: Any) -> dict[str, dict[str, Any]]:
    if not isinstance(data, dict):
        raise ValueError("顶层必须是记录对象")
    seen = []
    for key, record in data.items():
        validate_media_key(key)
        reject_case_collision(key, seen)
        seen.append(key)
        if not isinstance(record, dict):
            raise ValueError("视频标识或记录结构无效")
        identity = media_identity(key)
        for field in ("id", "platform", "video_id", "source_url"):
            if field in record and record[field] != identity[field]:
                raise ValueError(f"{key} 的 {field} 与视频标识不一致")
        if not isinstance(record.get("status"), str) or record["status"] not in {"done", "failed", "pending", "processing"}:
            raise ValueError(f"{key} 的状态无效")
        for field in ("title", "source", "reason", "up", "summary", "publication_path"):
            if field in record and not isinstance(record[field], str):
                raise ValueError(f"{key} 的 {field} 必须是文本")
        for field in ("needs_reprocess", "publication_pending"):
            if field in record and not isinstance(record[field], bool):
                raise ValueError(f"{key} 的 {field} 必须是布尔值")
        if "parts" in record:
            parts = record["parts"]
            if identity["platform"] != "bilibili" or not isinstance(parts, list) or not 1 <= len(parts) <= 10000:
                raise ValueError(f"{key} 的分 P 信息无效")
            cids, offset = set(), 0
            for number, part in enumerate(parts, 1):
                if (not isinstance(part, dict)
                        or set(part) != {"page", "cid", "title", "duration", "offset", "source", "language"}
                        or type(part["page"]) is not int or part["page"] != number
                        or type(part["cid"]) is not int or not 0 < part["cid"] < 10**16 or part["cid"] in cids
                        or any(not isinstance(part[field], str) for field in ("title", "source", "language"))
                        or type(part["duration"]) not in (int, float) or not 0 < part["duration"] <= 10**12
                        or type(part["offset"]) not in (int, float) or part["offset"] != offset / 1000):
                    raise ValueError(f"{key} 的 P{number} 身份或时间轴无效")
                cids.add(part["cid"])
                offset += round(part["duration"] * 1000)
        quality = record.get("quality")
        if quality is not None:
            if not isinstance(quality, dict) or not isinstance(quality.get("status"), str) or quality["status"] not in {"match", "mismatch", "uncertain", "error", "disabled"}:
                raise ValueError(f"{key} 的内容校验状态无效")
            if any(not isinstance(quality.get(field), str) for field in ("summary", "reason", "model")):
                raise ValueError(f"{key} 的内容校验说明无效")
        if record.get("language") is not None and not isinstance(record["language"], str):
            raise ValueError(f"{key} 的 language 必须是文本或未知")
        if record.get("author_id") is not None and (isinstance(record["author_id"], bool) or not isinstance(record["author_id"], (str, int))):
            raise ValueError(f"{key} 的 author_id 必须是文本、整数或未知")
        for field in ("chars", "created", "published_at"):
            value = record.get(field, 0)
            if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
                raise ValueError(f"{key} 的 {field} 必须是非负数字")
            try:
                if not math.isfinite(value):
                    raise ValueError("数字不是有限值")
                if field in {"created", "published_at"}:
                    datetime.fromtimestamp(value, timezone(timedelta(hours=8)))
            except (ValueError, OverflowError, OSError) as exc:
                raise ValueError(f"{key} 的 {field} 超出可用范围") from exc
        duration = record.get("duration", 0)
        if not isinstance(duration, (str, int, float)) or isinstance(duration, bool):
            raise ValueError(f"{key} 的 duration 格式无效")
        if isinstance(duration, (int, float)) and (duration < 0 or duration > 1e12 or not math.isfinite(duration)):
            raise ValueError(f"{key} 的 duration 超出可用范围")
    return data


def _read(path: Path) -> dict[str, dict[str, Any]]:
    return _validate(json.loads(path.read_text(encoding="utf-8")))


class State:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.data: dict[str, dict[str, Any]] = {}
        self._snapshot: dict[str, dict[str, Any]] = {}
        self._refresh()

    @property
    def backup_path(self) -> Path:
        return self.path.with_name(self.path.stem + ".backup" + self.path.suffix)

    def _load(self) -> dict[str, dict[str, Any]]:
        if self.path.is_symlink() or self.backup_path.is_symlink():
            raise StateCorruptionError("状态文件或备份不能是符号链接")
        if not self.path.exists():
            if self.backup_path.exists():
                raise StateCorruptionError("状态文件缺失但备份存在；请显式恢复，不能将项目视为空")
            return {}
        try:
            return _read(self.path)
        except (ValueError, UnicodeError) as exc:
            try:
                _read(self.backup_path)
                hint = f"有效备份位于 {self.backup_path}；可用 State.recover(path) 显式恢复"
            except (ValueError, OSError, UnicodeError):
                hint = "备份缺失或也已损坏，请从项目备份恢复"
            raise StateCorruptionError(f"状态文件损坏：{exc}。{hint}") from exc

    def _refresh(self) -> None:
        self.data = self._load()
        self._snapshot = copy.deepcopy(self.data)

    def get(self, key: str) -> dict[str, Any] | None:
        validate_media_key(key)
        self._refresh()
        reject_case_collision(key, self.data)
        return copy.deepcopy(self.data.get(key))

    def done(self, key: str) -> bool:
        rec = self.get(key)
        return bool(rec) and rec.get("status") == "done"

    def completed(self) -> dict[str, dict[str, Any]]:
        self._refresh()
        return {k: copy.deepcopy(v) for k, v in self.data.items() if v.get("status") == "done"}

    def mark(self, key: str, **fields: Any) -> dict[str, Any]:
        validate_media_key(key)
        with project_lock(self.path):
            self._refresh()
            reject_case_collision(key, self.data)
            record = self.data.setdefault(key, {})
            record.update(fields)
            if fields.get("status") == "done":
                record.pop("reason", None)
                record.pop("last_failure", None)
                record.pop("failed_stage", None)
            self.save()
            return copy.deepcopy(record)

    def delete(self, key: str) -> bool:
        validate_media_key(key)
        with project_lock(self.path):
            self._refresh()
            reject_case_collision(key, self.data)
            if key not in self.data:
                return False
            del self.data[key]
            self.save()
            return True

    def save(self) -> None:
        with project_lock(self.path):
            current = self._load()
            if current != self._snapshot:
                raise ValueError("状态已被其他入口更新，请使用 mark/delete 重新读取后修改")
            _validate(self.data)
            text = json.dumps(self.data, ensure_ascii=False, indent=2, allow_nan=False)
            if self.path.exists():
                atomic_write(self.backup_path, self.path.read_bytes())
            atomic_write(self.path, text)
            self._snapshot = copy.deepcopy(self.data)

    @classmethod
    def recover(cls, path: Path) -> "State":
        """显式恢复有效备份，同时另存损坏的原文件以便追查。"""
        path = Path(path)
        backup = path.with_name(path.stem + ".backup" + path.suffix)
        with project_lock(path):
            if path.is_symlink() or backup.is_symlink():
                raise StateCorruptionError("状态文件或备份不能是符号链接")
            try:
                recovered = _read(backup)
            except (ValueError, OSError, UnicodeError) as exc:
                raise StateCorruptionError("无法恢复：状态备份缺失或损坏") from exc
            if path.exists():
                preserved = path.with_name(f"{path.stem}.corrupt-{time.time_ns()}{path.suffix}")
                atomic_write(preserved, path.read_bytes())
            atomic_write(path, json.dumps(recovered, ensure_ascii=False, indent=2, allow_nan=False))
            return cls(path)
