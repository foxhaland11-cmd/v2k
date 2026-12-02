"""产物输出：SRT 字幕 + 纯文本 + 汇总 Markdown。"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable

from .inputs import media_identity, reject_case_collision, validate_media_key
from .models import Segment
from .state import State, _validate
from .storage import atomic_write

_INVALID = re.compile(r'[\\/:*?"<>|\x00-\x1f]')
_TIMELINE = re.compile(r"(\d{2,}):([0-5]\d):([0-5]\d),(\d{3}) --> (\d{2,}):([0-5]\d):([0-5]\d),(\d{3})")


def format_publish_time(value) -> str:
    if value is None:
        return "未知（未获取）"
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
        raise ValueError("视频发布时间必须是非负 Unix 时间戳")
    if value == 0:
        return "未知（未获取）"
    try:
        if not math.isfinite(value):
            raise ValueError
        return datetime.fromtimestamp(value, timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S UTC+08:00")
    except (ValueError, OverflowError, OSError):
        raise ValueError("视频发布时间超出可用范围") from None


def safe_name(text: str, limit: int = 60) -> str:
    text = _INVALID.sub("_", text or "").strip().rstrip(". ")
    text = re.sub(r"\s+", " ", text)
    text = text[:limit].rstrip(". ") or "untitled"
    if text.split(".")[0].upper() in {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}:
        text = "_" + text
    return text


def _fmt_ts(seconds: float) -> str:
    milliseconds = round(max(0.0, seconds) * 1000)
    seconds, ms = divmod(milliseconds, 1000)
    minutes, s = divmod(seconds, 60)
    h, m = divmod(minutes, 60)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def _validate_segments(segments: Iterable[Segment]) -> list[Segment]:
    result = list(segments)
    previous = -1.0
    for seg in result:
        if not all(isinstance(t, (int, float)) and math.isfinite(t) for t in (seg.start, seg.end)):
            raise ValueError("字幕时间必须是有限数字")
        if seg.start < 0 or seg.start < previous or round(seg.end * 1000) <= round(seg.start * 1000):
            raise ValueError("字幕时间轴无效或顺序错误")
        if not isinstance(seg.text, str) or not seg.text.strip() or re.search(r"\n\s*\n", seg.text) or "\x00" in seg.text:
            raise ValueError("字幕内容为空或含无效分隔")
        previous = seg.start
    if not result:
        raise ValueError("字幕内容为空")
    return result


def write_srt(segments: Iterable[Segment], path: Path) -> None:
    atomic_write(path, _srt_text(_validate_segments(segments)))


def _srt_text(segments: Iterable[Segment]) -> str:
    lines: list[str] = []
    for i, seg in enumerate(segments, 1):
        lines.append(str(i))
        lines.append(f"{_fmt_ts(seg.start)} --> {_fmt_ts(seg.end)}")
        lines.append(seg.text)
        lines.append("")
    return "\n".join(lines)


def write_segments(segments: Iterable[Segment], md_dir: Path) -> Path:
    """输出带时间戳的稿子，每 5 分钟加一个小节标题方便定位。"""
    atomic_write(md_dir, _markdown_text(_validate_segments(segments)))
    return md_dir


def _markdown_text(segments: Iterable[Segment], *, part_time: bool = False) -> str:
    lines: list[str] = []
    last_mark = -1
    for seg in segments:
        minute = int(seg.start // 300)
        if minute != last_mark:
            last_mark = minute
            stamp = _fmt_ts(seg.start)
            lines.append(f"\n**[{stamp.split(',')[0] if part_time else stamp[:5]}]**\n")
        lines.append(seg.text)
    return "\n".join(lines).strip() + "\n"


def to_plain_text(segments: Iterable[Segment]) -> str:
    """中文直接拼接，英文相邻片段保留词边界。"""
    text = ""
    for segment in segments:
        part = segment.text.strip()
        if text and part and re.search(r"[A-Za-z0-9.,!?;:'\")\]]$", text) and re.match(r"[A-Za-z0-9\"'(\[]", part):
            text += " "
        text += part
    return text


def read_srt(path: Path, *, parts: list[dict] | None = None) -> list[Segment]:
    """严格读取本项目可复用的 SRT；不根据无时间轴正文猜测字幕。"""
    raw = path.read_text(encoding="utf-8-sig").strip()
    segments = []
    for index, block in enumerate(re.split(r"\n\s*\n", raw), 1):
        lines = block.splitlines()
        if len(lines) < 3 or lines[0].strip() != str(index):
            raise ValueError("SRT 序号或段落格式无效")
        match = _TIMELINE.fullmatch(lines[1].strip())
        if not match:
            raise ValueError("SRT 时间戳无效")
        h, m, s, ms, eh, em, es, ems = map(int, match.groups())
        segments.append(Segment(h * 3600 + m * 60 + s + ms / 1000, eh * 3600 + em * 60 + es + ems / 1000, "\n".join(lines[2:])))
    segments = _validate_segments(segments)
    if parts:
        _split_parts(segments, parts)
    return segments


def _split_parts(segments: list[Segment], parts: list[dict]) -> list[list[Segment]]:
    """Map a standard combined SRT back to its ordered P-local timelines."""
    groups, index = [], 0
    for part in parts:
        offset = round(part["offset"] * 1000)
        boundary = offset + round(part["duration"] * 1000)
        local = []
        while index < len(segments):
            segment = segments[index]
            start, end = round(segment.start * 1000), round(segment.end * 1000)
            if start >= boundary:
                break
            if start < offset or end > boundary:
                raise ValueError("字幕时间超出所属分 P 的范围")
            local.append(Segment((start - offset) / 1000, (end - offset) / 1000, segment.text))
            index += 1
        if not local:
            raise ValueError(f"P{part['page']} 缺少字幕正文")
        groups.append(local)
    if index != len(segments):
        raise ValueError("字幕包含超出分 P 范围的内容")
    return groups


def _text_payloads(segments: list[Segment], parts: list[dict] | None) -> dict[str, str]:
    groups = _split_parts(segments, parts) if parts else [segments]
    if len(groups) == 1:
        return {"md": _markdown_text(segments), "txt": to_plain_text(segments)}
    markdown, plain = [], []
    for part, local in zip(parts, groups):
        title = " ".join(part["title"].split())
        heading = f"P{part['page']}" + (f" · {title}" if title else "")
        markdown.append(f"### {heading}\n\n{_markdown_text(local, part_time=True).rstrip()}")
        plain.append(f"{heading}\n\n{to_plain_text(local)}")
    return {"md": "\n\n".join(markdown) + "\n", "txt": "\n\n".join(plain)}


def artifact_paths(directory: Path, bvid: str) -> dict[str, Path]:
    validate_media_key(bvid)
    base = Path(directory).resolve()
    if base.exists():
        keys = (entry.name[1:-8] if entry.name.startswith(".") and entry.name.lower().endswith(".pending") else entry.stem
                for entry in base.iterdir())
        reject_case_collision(bvid, keys)
    paths = {suffix: base / f"{bvid}.{suffix}" for suffix in ("srt", "md", "txt")}
    for path in paths.values():
        if path.is_symlink() or not path.resolve().is_relative_to(base):
            raise ValueError("稿件路径越界或为符号链接")
        if path.exists() and not path.is_file():
            raise ValueError("稿件路径不是普通文件")
    return paths


def _transaction_path(directory: Path, bvid: str) -> Path:
    artifact_paths(directory, bvid)
    path = Path(directory).resolve() / f".{bvid}.pending"
    if path.is_symlink() or not path.resolve().is_relative_to(Path(directory).resolve()):
        raise ValueError("稿件恢复路径越界")
    if path.exists() and not path.is_dir():
        raise ValueError("稿件恢复路径不是目录")
    return path


def _clean_transaction(folder: Path) -> None:
    for path in folder.iterdir():
        if path.is_symlink() or not path.is_file():
            raise ValueError("稿件恢复目录含未知项目")
        path.unlink()
    folder.rmdir()


def has_pending_export(directory: Path, bvid: str) -> bool:
    return _transaction_path(directory, bvid).exists()


def recover_pending_export(directory: Path, bvid: str, *, state: State | None = None) -> None:
    """持有项目锁时恢复未提交稿件，防止删除后旧事务复活稿件。"""
    if state is not None:
        state.get(bvid)
    folder = _transaction_path(directory, bvid)
    if not folder.exists():
        return
    allowed = {"manifest.json", *(suffix + ending for suffix in ("srt", "md", "txt") for ending in (".old", ".new"))}
    for path in folder.iterdir():
        if path.is_symlink() or not path.is_file() or (path.name not in allowed and not (path.name.startswith(".") and path.suffix == ".tmp")):
            raise ValueError("稿件恢复目录含未知项目，已保留以便检查")
    manifest = folder / "manifest.json"
    if manifest.exists():
        data = json.loads(manifest.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or data.get("phase") not in ("prepared", "files_ready", "committed") or not isinstance(data.get("originals"), list) or any(not isinstance(s, str) or s not in {"srt", "md", "txt"} for s in data["originals"]):
            raise ValueError("稿件恢复记录损坏；保留恢复目录以便修复")
        if data["phase"] == "prepared":
            paths = artifact_paths(directory, bvid)
            originals = {suffix: (folder / (suffix + ".old")).read_bytes() for suffix in data["originals"]}
            for suffix, path in paths.items():
                if suffix in originals:
                    atomic_write(path, originals[suffix])
                else:
                    path.unlink(missing_ok=True)
            atomic_write(manifest, json.dumps({"phase": "committed", "originals": data["originals"]}))
        elif data["phase"] == "files_ready":
            if state is None:
                raise ValueError("稿件等待状态提交；请通过项目任务恢复，已保留新稿和旧稿备份")
            record = data.get("record")
            if not isinstance(record, dict) or record.get("status") not in {"done", "pending"} or "key" in record:
                raise ValueError("稿件待提交状态记录损坏，已保留恢复目录")
            paths = artifact_paths(directory, bvid)
            if media_identity(bvid)["platform"] != "grok":
                if record.get("parts"):
                    _validate({bvid: record})
                read_srt(paths["srt"], parts=record.get("parts"))
            if not all(_valid_text(paths[suffix]) for suffix in ("md", "txt")) or record.get("chars") != len(paths["txt"].read_text(encoding="utf-8")):
                raise ValueError("待提交稿件缺失或变化，已保留新旧文件以便恢复")
            state.mark(bvid, **record)
            atomic_write(manifest, json.dumps({"phase": "committed", "originals": data["originals"]}))
    _clean_transaction(folder)


def _valid_text(path: Path) -> bool:
    try:
        return path.is_file() and bool(path.read_text(encoding="utf-8").strip())
    except (UnicodeError, OSError):
        return False


def artifacts_valid(directory: Path, bvid: str, *, parts: list[dict] | None = None) -> bool:
    paths = artifact_paths(directory, bvid)
    if has_pending_export(directory, bvid):
        return False
    if media_identity(bvid)["platform"] != "grok":
        try:
            read_srt(paths["srt"], parts=parts)
        except (ValueError, OSError, UnicodeError):
            return False
    return _valid_text(paths["md"]) and _valid_text(paths["txt"])


def write_artifacts(
    segments: Iterable[Segment], directory: Path, bvid: str,
    *, state: State | None = None, record: dict | None = None,
) -> str:
    """持有项目锁的调用方提交三格式；中途失败或重启后可回滚旧稿。"""
    segments = _validate_segments(segments)
    payloads = _text_payloads(segments, (record or {}).get("parts"))
    _write_payloads({"srt": _srt_text(segments), **payloads}, directory, bvid, state=state, record=record)
    return payloads["txt"]


def write_text_artifacts(text: str, directory: Path, key: str, *, state: State, record: dict) -> None:
    """无时间轴附件只提交原文，不伪造 SRT。"""
    if media_identity(key)["platform"] != "grok" or not text.strip() or "\x00" in text:
        raise ValueError("外部稿件标识或正文无效")
    _write_payloads({"md": text, "txt": text}, directory, key, state=state, record=record)


def _write_payloads(payloads: dict[str, str], directory: Path, bvid: str, *, state: State | None, record: dict | None) -> None:
    paths = artifact_paths(directory, bvid)
    if (state is None) != (record is None):
        raise ValueError("提交稿件状态时必须同时提供 State 和记录字段")
    committed_record = dict(record, status=record.get("status", "done"), chars=len(payloads["txt"])) if record is not None else None
    if committed_record is not None:
        if committed_record["status"] not in {"done", "pending"}:
            raise ValueError("稿件提交状态必须是完成或待处理")
        _validate({bvid: committed_record})
        json.dumps(committed_record, allow_nan=False)
        state.get(bvid)
    recover_pending_export(directory, bvid, state=state)
    folder = _transaction_path(directory, bvid)
    folder.mkdir(parents=True)
    originals = []
    awaiting_state = False
    try:
        for suffix, path in paths.items():
            if path.exists():
                atomic_write(folder / (suffix + ".old"), path.read_bytes())
                originals.append(suffix)
            if suffix in payloads:
                atomic_write(folder / (suffix + ".new"), payloads[suffix])
        if "srt" in payloads:
            read_srt(folder / "srt.new")
        manifest = folder / "manifest.json"
        atomic_write(manifest, json.dumps({"phase": "prepared", "originals": originals}))
        for suffix in payloads:
            os.replace(folder / (suffix + ".new"), paths[suffix])
        if "srt" in payloads:
            read_srt(paths["srt"])
        if not all(_valid_text(paths[suffix]) for suffix in ("md", "txt")):
            raise ValueError("稿件导出校验失败")
        if state is not None:
            awaiting_state = True
            atomic_write(manifest, json.dumps({"phase": "files_ready", "originals": originals, "record": committed_record}, ensure_ascii=False, allow_nan=False))
            state.mark(bvid, **committed_record)
        atomic_write(manifest, json.dumps({"phase": "committed", "originals": originals}))
    except BaseException:
        if not awaiting_state:
            recover_pending_export(directory, bvid, state=state)
        raise
    _clean_transaction(folder)


def recover_artifacts(directory: Path, bvid: str, *, state: State | None = None) -> str | None:
    recover_pending_export(directory, bvid, state=state)
    paths = artifact_paths(directory, bvid)
    record = (state.get(bvid) or {}) if state is not None else {}
    try:
        segments = read_srt(paths["srt"])
        payloads = _text_payloads(segments, record.get("parts"))
    except (ValueError, OSError, UnicodeError):
        return None
    for suffix, text in payloads.items():
        if not _valid_text(paths[suffix]):
            atomic_write(paths[suffix], text)
    return paths["txt"].read_text(encoding="utf-8")


def _publication_root(directory: Path) -> Path:
    base = Path(directory).absolute()
    if any(path.is_symlink() or path.is_junction() for path in (base, *base.parents)):
        raise ValueError("文稿输出目录不能是符号链接或目录链接")
    if base.exists() and not base.is_dir():
        raise ValueError("文稿输出路径不是目录")
    return base.resolve()


def _publication_owner(path: Path) -> str:
    if path.is_symlink() or path.is_junction() or (path.exists() and not path.is_file()):
        raise ValueError("文稿文件不能是链接或非普通文件")
    if not path.exists():
        return ""
    try:
        with path.open(encoding="utf-8-sig") as stream:
            return stream.readline(200).strip()
    except UnicodeError:
        return ""


def published_article_path(directory: Path, key: str, relative_path: str | None) -> Path | None:
    """只读验证已记录的单篇文稿，供删除事务统一备份和回滚。"""
    validate_media_key(key)
    if not relative_path:
        return None
    if not isinstance(relative_path, str) or "\\" in relative_path:
        raise ValueError("文稿记录路径无效")
    parts = relative_path.split("/")
    if (len(parts) != 2 or any(not part or part in {".", ".."} or _INVALID.search(part)
                               or safe_name(part, len(part)) != part
                               or part.rstrip(". ") != part for part in parts)
            or not parts[1].endswith(".md")):
        raise ValueError("文稿记录必须是作者目录内的 Markdown 相对路径")
    base = _publication_root(directory)
    path = base.joinpath(*parts)
    if path.parent.is_symlink() or path.parent.is_junction() or not path.resolve().is_relative_to(base):
        raise ValueError("文稿路径越界或为目录链接")
    owner = _publication_owner(path)
    if not path.exists():
        return None
    if owner != f"<!-- bili2text-article:{key} -->":
        raise ValueError("文稿文件不属于当前视频，已保留原文件")
    return path


def publish_article(
    directory: Path, key: str, record: dict, markdown: str, *, previous_path: str | None = None,
) -> Path:
    """持有项目锁后导出可再生单篇稿；先原子写新稿，再清理同视频旧标题。"""
    identity = media_identity(key)
    if record.get("status", "done") != "done":
        raise ValueError("待处理稿件不能发布为完成文稿")
    _validate({key: dict(record, status="done")})
    if not isinstance(markdown, str) or not markdown.strip() or "\x00" in markdown:
        raise ValueError("文稿正文为空或无效")
    summary = record.get("summary") or "尚未生成简介"
    if not isinstance(summary, str) or "\x00" in summary:
        raise ValueError("文稿简介无效")
    quality = record.get("quality") or {}
    if not isinstance(quality, dict) or quality.get("status") not in {None, "match", "disabled"}:
        raise ValueError("文稿尚未通过内容校验，不能发布为完成文稿")
    verdict = {None: "未校验", "match": "内容与标题一致", "disabled": "未启用自动校验"}[quality.get("status")]
    reason = quality.get("reason") or ""
    if not isinstance(reason, str) or "\x00" in reason:
        raise ValueError("文稿校验说明无效")
    base = _publication_root(directory)
    previous = published_article_path(base, key, previous_path)
    author = record.get("up") or "未知作者"
    author_id = str(record.get("author_id") or "")
    suffix = ""
    if author_id:
        token = author_id if re.fullmatch(r"[0-9]{1,20}", author_id) else hashlib.sha256(author_id.encode()).hexdigest()[:16]
        suffix = f" [{identity['platform']}-{token}]"
    folder = base / (safe_name(author, 40) + suffix)
    if base.exists() and suffix:
        matches = [path for path in base.iterdir() if path.name.endswith(suffix)]
        if len(matches) > 1:
            raise ValueError("同一作者存在多个输出目录，请先核对目录")
        if matches:
            folder = matches[0]
    if folder.is_symlink() or folder.is_junction() or not folder.resolve().is_relative_to(base):
        raise ValueError("作者目录越界或为目录链接")
    folder.mkdir(parents=True, exist_ok=True)
    marker = f"<!-- bili2text-article:{key} -->"
    owned = [path for path in folder.glob("*.md") if not path.is_symlink() and not path.is_junction()
             and path.is_file() and _publication_owner(path) == marker]
    if previous and previous not in owned:
        owned.append(previous)
    title = record.get("title") or key
    path = folder / f"{safe_name(title, 80)}.md"
    if path.exists() and _publication_owner(path) != marker:
        path = folder / f"{safe_name(title, 80)} [{key}].md"
    owner = _publication_owner(path)
    if path.exists() and owner != marker:
        raise ValueError("标题及视频编号对应的文件已被占用，已保留原文件")
    date_label = "导入时间" if identity["platform"] == "grok" else "视频发布时间"
    timestamp = record.get("created") if identity["platform"] == "grok" else record.get("published_at", record.get("created"))
    content = [marker, f"# {' '.join(title.split())}", "", f"- 作者：{' '.join(author.split())}",
               f"- 视频：{key}", f"- 来源：{identity['source_url']}",
               f"- {date_label}：{format_publish_time(timestamp)}", "", "## 简介", "", summary.strip(),
               "", "## 校验结论", "", verdict + (f"：{reason}" if reason else ""),
               "", "## 正文", "", markdown.strip(), ""]
    atomic_write(path, "\n".join(content))
    for old in owned:
        if old != path:
            if published_article_path(base, key, old.relative_to(base).as_posix()):
                old.unlink()
    return path


def delete_published_article(directory: Path, key: str, relative_path: str | None) -> None:
    path = published_article_path(directory, key, relative_path)
    if path is not None:
        path.unlink()


def build_markdown(
    records: list[dict], title: str, source_label_map: dict[str, Path]
) -> str:
    """把所有视频汇总成一份可读的 Markdown。"""
    records = sorted(records, key=lambda r: r.get("published_at", r.get("created")) or 0, reverse=True)
    total_chars = sum(int(r.get("chars") or 0) for r in records)
    sub_count = sum(1 for r in records if str(r.get("source", "")).startswith("subtitle"))
    import_count = sum(1 for r in records if r.get("source") == "grok-import")
    mixed_count = sum(1 for r in records if r.get("source") == "mixed")
    asr_count = len(records) - sub_count - import_count - mixed_count

    head = [
        f"# {title} 视频文字稿",
        "",
        f"- 生成时间：{datetime.now():%Y-%m-%d %H:%M}",
        f"- 视频数量：{len(records)}",
        f"- 总字数：约 {total_chars:,}",
        f"- 来源：字幕 {sub_count} 个 / 本地转写 {asr_count} 个"
        + (f" / 字幕与本地转写 {mixed_count} 个" if mixed_count else "")
        + (f" / 附件导入 {import_count} 个" if import_count else ""),
        "",
        "---",
        "",
    ]

    body: list[str] = []
    for idx, rec in enumerate(records, 1):
        bvid = rec.get("id") or rec.get("bvid") or ""
        identity = media_identity(bvid)
        imported = identity["platform"] == "grok"
        timestamp = rec.get("created") if imported else rec.get("published_at", rec.get("created"))
        date = ("导入时间：" if imported else "视频发布时间：") + format_publish_time(timestamp)
        body += [
            f"## {idx}. {rec.get('title') or bvid}",
            "",
            (f"> [{bvid}]({identity['source_url']})" if identity["source_url"] else f"> {bvid}") + f" · {date} · "
            f"{rec.get('source', '')} · 约 {rec.get('chars', 0):,} 字",
            "",
        ]
        txt_path = source_label_map.get(bvid)
        if txt_path and txt_path.exists():
            body.append(txt_path.read_text(encoding="utf-8").strip())
        body += ["", "---", ""]

    return "\n".join(head + body)
