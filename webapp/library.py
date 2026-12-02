"""稿件库：把已完成产物汇总成可分类、可排序、可阅读的列表。

数据来源是 state.json（标题/时间/来源/字数/UP主）+ transcripts 目录里的文件。
排序与分组交给前端（中文排序用浏览器的 Intl.Collator 最准确），
这里只负责把干净的数据给出去。
"""
from __future__ import annotations

import re
from datetime import datetime
from pathlib import Path

from bili2text.config import Config
from bili2text.exporter import artifact_paths, format_publish_time, has_pending_export, recover_pending_export, published_article_path
from bili2text.inputs import media_identity, validate_media_key
from bili2text.part_checkpoints import part_checkpoint_paths
from bili2text.state import State
from bili2text.storage import atomic_write, project_lock

BV_RE = re.compile(r"^BV[0-9A-Za-z]{10}$")

DURATION_RE = re.compile(r"^(?:(\d+):)?(\d+):(\d+)$")


def _fmt_length(raw) -> int:
    """把 B站接口的 "MM:SS" / "HH:MM:SS" 转成总秒数。"""
    if isinstance(raw, (int, float)) and raw > 0:
        return int(raw)
    m = DURATION_RE.match(str(raw or ""))
    if not m:
        return 0
    h, mm, ss = m.groups()
    return int(h or 0) * 3600 + int(mm) * 60 + int(ss)


def _parts_metadata(identity: dict, record: dict) -> dict:
    parts = record.get("parts") or []
    return {
        "parts": [dict(part, source_url=f"{identity['source_url']}?p={part['page']}") for part in parts],
        "legacy_first_part": identity["platform"] == "bilibili" and not parts,
    }


def list_articles(cfg: Config | None = None) -> list[dict]:
    cfg = cfg or Config.load()
    state = State(cfg.state_path)
    out: list[dict] = []
    for bvid, rec in state.data.items():
        identity = media_identity(bvid)
        created = rec.get("created") or 0
        published = rec.get("published_at", created) if identity["platform"] != "grok" else 0
        files = _existing_files(cfg, bvid)
        if rec.get("status") != "done" and not any(files.values()):
            continue
        out.append(
            {
                **identity,
                **({"bvid": bvid} if identity["platform"] == "bilibili" else {}),
                "author_id": rec.get("author_id") or None,
                "language": rec.get("language") or None,
                "title": rec.get("title") or bvid,
                "up": rec.get("up") or "未知UP主",
                "source": rec.get("source") or "",
                "chars": int(rec.get("chars") or 0),
                "created": created,
                "published_at": published,
                "published_date": format_publish_time(published) if identity["platform"] != "grok" else "",
                "duration": _fmt_length(rec.get("duration")),
                "date": datetime.fromtimestamp(created).strftime("%Y-%m-%d %H:%M")
                if created
                else "",
                "files": files,
                "missing_files": [suffix for suffix, exists in files.items() if not exists and not (suffix == "srt" and identity["platform"] == "grok")],
                "status": rec.get("status"),
                "rerun_failed": bool(rec.get("last_failure")),
                "pending_export": has_pending_export(cfg.transcript_dir, bvid),
                "summary": rec.get("summary") or "",
                "quality": rec.get("quality") or {},
                "publication_path": rec.get("publication_path") or "",
                **_parts_metadata(identity, rec),
            }
        )
    out.sort(key=lambda x: -((x["created"] if x["platform"] == "grok" else x["published_at"]) or 0))
    _analysis_groups(out)
    return out


def _analysis_groups(articles: list[dict]) -> None:
    """旧稿常只有昵称。只有在同平台能唯一对应账号时才并入该账号。"""
    known = {}
    for row in articles:
        if row["author_id"] and row["up"] != "未知UP主":
            known.setdefault((row["platform"], row["up"]), set()).add(str(row["author_id"]))
    for row in articles:
        row["analysis_eligible"] = (row["status"] == "done" and not row["pending_export"]
                                    and row["platform"] != "grok" and any(row["files"].values()))
        row["analysis_author"] = ""
        platform, name = row["platform"], row["up"]
        ids = known.get((platform, name), set())
        uid = row["author_id"]
        if not uid and len(ids) == 1:
            uid = next(iter(ids))
        if uid:
            group = f"{platform}:id:{uid}"
        elif not ids and name != "未知UP主":
            group = f"{platform}:name:{name}"
        else:
            group = ""
        row["library_author"] = group or f"{platform}:unconfirmed:{name}"
        if row["analysis_eligible"]:
            row["analysis_author"] = group


def _existing_files(cfg: Config, bvid: str) -> dict[str, bool]:
    return {suffix: path.is_file() and path.stat().st_size > 0 for suffix, path in artifact_paths(cfg.transcript_dir, bvid).items()}


def get_article(cfg: Config | None, bvid: str) -> dict | None:
    """返回仍然存在的正文，并明确缺失格式。"""
    try:
        validate_media_key(bvid)
    except ValueError:
        return None
    cfg = cfg or Config.load()
    record = State(cfg.state_path).get(bvid) or {}
    identity = media_identity(bvid)
    published = record.get("published_at", record.get("created") or 0) if identity["platform"] != "grok" else 0
    paths = artifact_paths(cfg.transcript_dir, bvid)
    files = _existing_files(cfg, bvid)
    if not any(files.values()):
        return None
    return {
        **identity,
        **({"bvid": bvid} if identity["platform"] == "bilibili" else {}),
        "author_id": record.get("author_id") or None,
        "language": record.get("language") or None,
        "published_at": published,
        "published_date": format_publish_time(published) if identity["platform"] != "grok" else "",
        "summary": record.get("summary") or "",
        "quality": record.get("quality") or {},
        "publication_path": record.get("publication_path") or "",
        "rerun_failed": bool(record.get("last_failure")),
        **_parts_metadata(identity, record),
        **{suffix: path.read_text(encoding="utf-8") if files[suffix] else "" for suffix, path in paths.items()},
        "files": files,
        "missing_files": [suffix for suffix, exists in files.items() if not exists and not (suffix == "srt" and identity["platform"] == "grok")],
    }


def delete_article(cfg: Config, bvid: str) -> list[str]:
    """先验证所有路径与状态，删除失败则恢复已移除正文。"""
    with project_lock(cfg.state_path):
        state = State(cfg.state_path)
        state.get(bvid)
        recover_pending_export(cfg.transcript_dir, bvid, state=state)
        paths = artifact_paths(cfg.transcript_dir, bvid)
        record = state.get(bvid) or {}
        publication = published_article_path(cfg.output_dir, bvid, record.get("publication_path"))
        if publication is not None:
            paths["publication"] = publication
        if media_identity(bvid)["platform"] == "bilibili":
            paths.update({path.name: path for path in part_checkpoint_paths(cfg.transcript_dir, bvid)})
        originals = {path: path.read_bytes() for path in paths.values() if path.is_file()}
        removed = []
        try:
            for path in originals:
                path.unlink()
                removed.append(path)
            state.delete(bvid)
        except BaseException:
            for path in removed:
                atomic_write(path, originals[path])
            raise
        return [path.name for path in removed]
