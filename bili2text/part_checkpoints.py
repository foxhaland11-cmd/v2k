"""每个已转写分 P 的临时进度，在整篇稿件提交前可跨重启复用。"""
from __future__ import annotations

from dataclasses import asdict
import json
from pathlib import Path

from .bili_api import validate_bvid
from .exporter import _validate_segments
from .models import Segment
from .storage import atomic_write


def _checked(path: Path) -> Path:
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise OSError("分 P 检查点必须是本地普通文件")
    return path


def part_checkpoint_paths(directory: Path, bvid: str) -> list[Path]:
    prefix = f".{validate_bvid(bvid)}.cid"
    paths = []
    for path in directory.glob(f"{prefix}*.part.json", case_sensitive=False):
        if not path.name.startswith(prefix) or not path.name.endswith(".part.json"):
            raise ValueError("分 P 检查点标识存在大小写冲突")
        if path.name[len(prefix):].removesuffix(".part.json").isdigit():
            paths.append(_checked(path))
    return paths


def _part_path(directory: Path, bvid: str, cid: int) -> Path:
    path = directory / f".{bvid}.cid{cid}.part.json"
    if any(item.name != path.name for item in directory.glob(path.name, case_sensitive=False)):
        raise OSError("分 P 检查点标识存在大小写冲突")
    return _checked(path)


def load_part(directory: Path, bvid: str, cid: int, key: list, duration: float):
    path = _part_path(directory, bvid, cid)
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    if (not isinstance(record, dict) or record.get("key") != key or record.get("duration") != duration
            or not all(isinstance(record.get(field), str) for field in ("source", "language"))):
        return None
    segments = _validate_segments(Segment(**segment) for segment in record["segments"])
    return segments, record["source"], record["language"]


def save_part(directory: Path, bvid: str, cid: int, key: list, duration: float, result) -> None:
    path = _part_path(directory, bvid, cid)
    segments, source, language = result
    atomic_write(path, json.dumps({"key": key, "duration": duration, "source": source, "language": language,
                                  "segments": [asdict(segment) for segment in segments]},
                                 ensure_ascii=False, allow_nan=False))
