"""把 Grok Bot 的文本附件归档进稿件库；只读来源文件。"""
from __future__ import annotations

import hashlib
from pathlib import Path
import re
import time

from .config import Config
from .exporter import artifact_paths, recover_pending_export, write_text_artifacts
from .state import State, StateCorruptionError
from .storage import project_lock

MAX_FILES = 100
MAX_FILE_BYTES = 2 * 1024 * 1024
MAX_BATCH_BYTES = 10 * 1024 * 1024
EXTENSIONS = {".txt", ".md", ".markdown"}


def import_attachments(cfg: Config, files: list[dict]) -> dict:
    if not 1 <= len(files) <= MAX_FILES:
        raise ValueError("每批请选择 1–100 个附件")
    if sum(len(item["text"].encode("utf-8")) for item in files) > MAX_BATCH_BYTES:
        raise ValueError("每批附件正文合计最多 10 MiB")
    result = {"counts": {"imported": 0, "skipped": 0, "failed": 0}, "items": []}
    with project_lock(cfg.state_path):
        state = State(cfg.state_path)
        for item in files:
            name, text = item["name"], item["text"]
            entry = {"name": name}
            try:
                if (not isinstance(name, str) or not 1 <= len(name) <= 255
                        or re.search(r'[\\/:\x00-\x1f]', name)
                        or Path(name).suffix.lower() not in EXTENSIONS):
                    raise ValueError("只接受名称有效的 TXT、MD 或 Markdown 附件")
                if len(text.encode("utf-8")) > MAX_FILE_BYTES:
                    raise ValueError("单个附件最多 2 MiB")
                text = text.removeprefix("\ufeff").replace("\r\n", "\n").replace("\r", "\n").rstrip("\n") + "\n"
                if not text.strip() or re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", text):
                    raise ValueError("正文为空或含二进制控制字符，请导出 UTF-8 文本")
                # shortcut: 按规范化全文去重，正文变化会新增稿件；有稳定上游 ID 时再接增量更新。
                key = "grok_" + hashlib.sha256(text.encode("utf-8")).hexdigest()
                entry["id"] = key
                recover_pending_export(cfg.transcript_dir, key, state=state)
                paths = artifact_paths(cfg.transcript_dir, key)
                if state.done(key) and all(path.is_file() and path.read_text(encoding="utf-8") == text
                                           for suffix, path in paths.items() if suffix != "srt"):
                    entry["status"] = "skipped"
                else:
                    old = state.get(key) or {}
                    write_text_artifacts(text, cfg.transcript_dir, key, state=state, record={
                        "title": old.get("title") or Path(name).stem,
                        "up": "Grok Bot", "source": "grok-import",
                        "created": old.get("created") or time.time(),
                    })
                    entry["status"] = "imported"
            except StateCorruptionError:
                raise
            except (ValueError, UnicodeError) as exc:
                entry.update(status="failed", reason=str(exc) if not isinstance(exc, UnicodeError) else "附件必须是有效的 UTF-8 文本")
            except OSError:
                entry.update(status="failed", reason="本地文件操作失败，请检查磁盘空间、权限并保留恢复目录后重试")
            result["counts"][entry["status"]] += 1
            result["items"].append(entry)
    return result


def import_folder(cfg: Config, folder: Path) -> dict:
    """扫描指定目录的直接子文件；适合计划任务反复调用，不移动或删除附件。"""
    folder = Path(folder).resolve(strict=True)
    if not folder.is_dir():
        raise ValueError("附件目录不存在或不是目录")
    result = {"counts": {"imported": 0, "skipped": 0, "failed": 0}, "items": []}
    with project_lock(cfg.state_path):
        State(cfg.state_path)
        # shortcut: 仅扫描已写完的附件；接实时写入源时需增加完成标记。
        for path in sorted(folder.iterdir()):
            if path.suffix.lower() not in EXTENSIONS or path.is_dir():
                continue
            try:
                if path.is_symlink() or path.is_junction():
                    raise ValueError("附件不能是符号链接或目录联接")
                with path.open("rb") as stream:
                    content = stream.read(MAX_FILE_BYTES + 1)
                if len(content) > MAX_FILE_BYTES:
                    raise ValueError("单个附件最多 2 MiB")
                batch = import_attachments(cfg, [{"name": path.name, "text": content.decode("utf-8-sig")}])
            except StateCorruptionError:
                raise
            except (OSError, ValueError, UnicodeError) as exc:
                reason = "附件必须是有效的 UTF-8 文本" if isinstance(exc, UnicodeError) else (
                    "无法读取附件，请检查文件权限" if isinstance(exc, OSError) else str(exc))
                batch = {"counts": {"imported": 0, "skipped": 0, "failed": 1},
                         "items": [{"name": path.name, "status": "failed", "reason": reason}]}
            for status, count in batch["counts"].items():
                result["counts"][status] += count
            result["items"].extend(batch["items"])
    return result
