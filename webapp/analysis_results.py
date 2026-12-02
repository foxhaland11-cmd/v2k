"""本地分析结果独立于转写状态。每个结果连同来源和逐视频笔记一起提交。"""
from __future__ import annotations

from contextlib import closing, contextmanager
from copy import copy
import hashlib
import json
import os
import sqlite3
import stat
import time
from pathlib import Path, PurePath
from uuid import uuid4

from bili2text import config
from bili2text.config import Config, project_directory
from bili2text.storage import StateBusyError
from webapp import research_links
from webapp.task_artifacts import new_artifact, output_root, validate_dir


def _path(cfg: Config):
    path = project_directory(cfg.data_dir) / "analysis.sqlite3"
    paths = (path.with_name(path.name + suffix) for suffix in ("", "-journal", "-wal", "-shm"))
    for candidate in paths:
        try:
            info = candidate.lstat()
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(info.st_mode) or (
            getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        ):
            raise ValueError("分析结果库不能是符号链接")
    return path


@contextmanager
def _database(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with closing(sqlite3.connect(path)) as db, db:
            db.execute('PRAGMA foreign_keys=ON')
            db.execute("CREATE TABLE IF NOT EXISTS results (id TEXT PRIMARY KEY, metadata TEXT NOT NULL, detail TEXT NOT NULL)")
            db.execute("""CREATE TABLE IF NOT EXISTS analysis_jobs (
                id TEXT PRIMARY KEY, request TEXT NOT NULL, sources TEXT NOT NULL,
                status TEXT NOT NULL, snapshot TEXT NOT NULL, updated REAL NOT NULL, stop_requested INTEGER NOT NULL DEFAULT 0)""")
            db.execute("""CREATE TABLE IF NOT EXISTS analysis_nodes (
                job_id TEXT NOT NULL, node_key TEXT NOT NULL, value TEXT NOT NULL, digest TEXT NOT NULL,
                PRIMARY KEY(job_id, node_key))""")
            db.execute("""CREATE TABLE IF NOT EXISTS transcript_cleanups (
                source_version TEXT NOT NULL, prompt TEXT NOT NULL, result_id TEXT NOT NULL,
                selected_at REAL NOT NULL, digest TEXT NOT NULL, PRIMARY KEY(source_version, prompt))""")
            db.execute("""CREATE TABLE IF NOT EXISTS distillation_results (
                job_id TEXT NOT NULL, result_id TEXT PRIMARY KEY)""")
            db.execute("""CREATE TABLE IF NOT EXISTS distillation_files (
                job_id TEXT NOT NULL, root TEXT NOT NULL, directory TEXT NOT NULL, filename TEXT PRIMARY KEY,
                signature TEXT NOT NULL)""")
            yield db
    except sqlite3.Error as exc:
        raise OSError("分析结果库无法读写，原文件已保留") from exc


def _insert_result(db, result_id, kind, title, topic, sources, detail, *,
                   topic_view=False, graph_available=False, focus=""):
    metadata = dict(id=result_id, created_at=time.time(), kind=kind, title=title, topic=topic, sources=sources)
    if focus:
        metadata["focus"] = focus
    if topic_view:
        metadata['topic_view'] = True
        metadata['applicable'] = bool(detail.get('coverage', {}).get('applicable'))
        if graph_available:
            metadata['graph_available'] = True
    payload = json.dumps(detail, ensure_ascii=False)
    cursor = db.execute("INSERT INTO results VALUES (?, ?, ?) ON CONFLICT(id) DO NOTHING",
                        (result_id, json.dumps(metadata, ensure_ascii=False), payload))
    return payload, cursor.rowcount == 1


def save(cfg, *, kind, title, topic, sources, prompt, notes, content, result_id=None, coverage=None,
         research=None, links=None, job_id=None, topic_outputs=None, graph=None, focus=""):
    result_id = result_id or uuid4().hex
    detail = dict(prompt=prompt, notes=notes, content=content)
    if coverage is not None:
        detail["coverage"] = {k: v for k, v in coverage.items() if k != 'topic_details'}
    if research is not None:
        detail["research"] = research
    if links is not None:
        detail["links"] = research_links.prepare(notes, sources, links, research, fingerprint)
    with _database(_path(cfg)) as db:
        _, inserted = _insert_result(db, result_id, kind, title, topic, sources, detail,
                                     topic_view=topic_outputs is not None, graph_available=graph is not None, focus=focus)
        if inserted and topic_outputs is not None:
            from .topic_outputs import store
            store(db, result_id, *topic_outputs, coverage['topic_details'], graph=graph)
        if inserted and job_id:
            db.execute("INSERT INTO distillation_results VALUES (?, ?)", (job_id, result_id))
        if inserted and detail.get("links"):
            research_links.store(db, result_id, detail["links"])
    return result_id


def lookup_cleanup(cfg, source_version, prompt=None):
    """显式整理按提示精确复用；蒸馏优先用最近一次手动选用的兼容整理稿。"""
    query = """SELECT c.result_id, c.digest, r.detail FROM transcript_cleanups c
               JOIN results r ON r.id=c.result_id WHERE c.source_version=?"""
    args = [source_version]
    if prompt is not None:
        query += " AND c.prompt=?"
        args.append(prompt)
    with _database(_path(cfg)) as db:
        for result_id, digest, detail in db.execute(query + " ORDER BY c.selected_at DESC, c.rowid DESC", args):
            if not isinstance(detail, str) or hashlib.sha256(detail.encode()).hexdigest() != digest:
                # 只丢弃复用索引，原先保存的结果保留供排查。
                db.execute("DELETE FROM transcript_cleanups WHERE result_id=?", (result_id,))
                continue
            saved = json.loads(detail)
            if prompt is not None:
                db.execute("UPDATE transcript_cleanups SET selected_at=? WHERE result_id=?", (time.time(), result_id))
            return result_id, {k: saved[k] for k in ("content", "groups")}
    return None


def save_cleanup(cfg, source_version, metadata, prompt, bundle, *, explicit):
    result_id = uuid4().hex
    detail = {"prompt": prompt, "notes": [], "content": bundle["content"], "groups": bundle["groups"]}
    with _database(_path(cfg)) as db:
        payload, _ = _insert_result(db, result_id, "cleanup", metadata["title"], "", [metadata], detail)
        digest = hashlib.sha256(payload.encode()).hexdigest()
        db.execute("""INSERT INTO transcript_cleanups VALUES (?, ?, ?, ?, ?)
                      ON CONFLICT(source_version,prompt) DO UPDATE SET result_id=excluded.result_id,
                      selected_at=excluded.selected_at, digest=excluded.digest""",
                   (source_version, prompt, result_id, time.time() if explicit else 0, digest))
    return result_id


def list_results(cfg):
    path = _path(cfg)
    if not path.exists():
        return []
    with _database(path) as db:
        return [json.loads(row[0]) for row in db.execute("SELECT metadata FROM results ORDER BY rowid DESC")]


def get(cfg, result_id):
    path = _path(cfg)
    if not path.exists():
        return None
    with _database(path) as db:
        row = db.execute("SELECT metadata, detail FROM results WHERE id = ?", (result_id,)).fetchone()
    return (json.loads(row[0]) | json.loads(row[1])) if row else None


def result_links(cfg, result_id):
    result = get(cfg, result_id)
    return dict(result_id=result_id, links=result.get("links", [])) if result else None


def evidence_links(cfg, evidence_id):
    path = _path(cfg)
    if not path.exists():
        return None
    with _database(path) as db:
        return research_links.reverse(db, evidence_id)


def claim_links(cfg, claim_id):
    path = _path(cfg)
    if not path.exists():
        return None
    with _database(path) as db:
        return research_links.reverse(db, claim_id, by_claim=True)


def fingerprint(value):
    payload = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    return hashlib.sha256(payload.encode()).hexdigest()


def execution_lock_path(cfg):
    path = cfg.state_path.with_name("analysis-worker")
    if path.is_symlink():
        raise ValueError("分析执行锁不能是符号链接")
    return path


def create_job(cfg, request, rows, state):
    with _database(_path(cfg)) as db:
        db.execute("INSERT INTO analysis_jobs (id,request,sources,status,snapshot,updated) VALUES (?, ?, ?, ?, ?, ?)",
                   (state["id"], json.dumps(request, ensure_ascii=False), json.dumps(rows, ensure_ascii=False),
                    state["status"], json.dumps(state, ensure_ascii=False), time.time()))


def update_job(cfg, state, *, resume=False):
    with _database(_path(cfg)) as db:
        db.execute("UPDATE analysis_jobs SET status=?, snapshot=?, updated=? WHERE id=?",
                   (state["status"], json.dumps(state, ensure_ascii=False), time.time(), state["id"]))
        if resume:
            db.execute("UPDATE analysis_jobs SET stop_requested=0 WHERE id=?", (state["id"],))


def job_inputs(cfg, job_id):
    if not _path(cfg).exists():
        return None
    with _database(_path(cfg)) as db:
        row = db.execute("SELECT request, sources, status FROM analysis_jobs WHERE id=?", (job_id,)).fetchone()
    return (json.loads(row[0]), json.loads(row[1]), row[2]) if row else None


def job_snapshots(cfg):
    if not _path(cfg).exists():
        return None, []
    with _database(_path(cfg)) as db:
        row = db.execute("SELECT snapshot,stop_requested FROM analysis_jobs ORDER BY updated DESC LIMIT 1").fetchone()
        resumable = [json.loads(r[0]) for r in db.execute(
            "SELECT snapshot FROM analysis_jobs WHERE status IN ('interrupted','partial','failed') ORDER BY updated DESC")]
    current = json.loads(row[0]) if row else None
    if current and current["status"] == "running" and row[1]:
        current["stopping"] = True
    return current, resumable


def _distillation_summary(job_id, kind, status, snapshot, updated):
    return dict(id=job_id, kind=kind, status=status, updated_at=updated,
                artifact_dir=snapshot.get("artifact_dir", ""),
                artifact_url=snapshot.get("artifact_url"),
                title=snapshot["title"], completed=snapshot["completed"], total=snapshot["total"],
                message=snapshot.get("message", ""),
                result_id=next(iter(snapshot.get("result_ids", [])), None))


def distillation_jobs(cfg, kind, limit, before):
    if not _path(cfg).exists():
        return [], None
    window = "AND rowid < ?" if before is not None else ""
    params = (kind, limit + 1) if before is None else (kind, before, limit + 1)
    with _database(_path(cfg)) as db:
        rows = db.execute(f"""SELECT rowid, id, status, snapshot, updated FROM analysis_jobs
                              WHERE json_extract(request, '$.kind') = ? {window}
                              ORDER BY rowid DESC LIMIT ?""", params).fetchall()
    jobs = [_distillation_summary(job_id, kind, status, json.loads(payload), updated)
            for _, job_id, status, payload, updated in rows[:limit]]
    return jobs, rows[limit - 1][0] if len(rows) > limit else None


def distillation_job(cfg, job_id):
    path = _path(cfg)
    if not path.exists():
        return None
    with _database(path) as db:
        row = db.execute("""SELECT status, snapshot, updated, sources, stop_requested,
                                  json_extract(request, '$.kind'), json_extract(request, '$.author'), request
                           FROM analysis_jobs WHERE id = ? AND json_extract(request, '$.kind')
                           IN ('methodology', 'knowledge')""", (job_id,)).fetchone()
    if row is None:
        return None
    status, payload, updated, source_payload, stop_requested, kind, author, request = row
    snapshot = json.loads(payload)
    sources = [{key: source.get(key) for key in ("id", "title", "up")} for source in json.loads(source_payload)]
    errors = [{key: error.get(key) for key in ("key", "message")} for error in snapshot.get("errors", [])]
    detail = dict(_distillation_summary(job_id, kind, status, snapshot, updated),
                  scope="author" if author else "selected", sources=sources, errors=errors,
                  segments=snapshot.get("segments", 0), reused=snapshot.get("reused", 0), stage=snapshot.get("stage", ""),
                  stopping=bool(stop_requested and status == "running"))
    request = json.loads(request)
    if request.get("focus"):
        detail["focus"] = request["focus"]
    research = request.get("research")
    if research is not None:
        detail["research"] = research
    return detail


def _artifact_path(cfg, root, directory, filename):
    if PurePath(filename).name != filename:
        raise ValueError("蒸馏产物文件名无效")
    target_cfg = copy(cfg)
    target_cfg.out_dir = str(Path(root).relative_to(config.ROOT.resolve()))
    if str(output_root(target_cfg)) != root:
        raise ValueError("蒸馏产物目录已变更")
    return Path(root) / validate_dir(target_cfg, directory) / filename


def _file_signature(info, data):
    return json.dumps([info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns,
                       hashlib.sha256(data).hexdigest()])


def _owned_file(cfg, record):
    root, directory, filename, signature = record
    try:
        path = _artifact_path(cfg, root, directory, filename)
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            return None
        with path.open("rb") as handle:
            opened = os.fstat(handle.fileno())
            if opened != info:
                return None
            data = handle.read()
        if _file_signature(path.lstat(), data) == signature:
            return path, data
    except (FileNotFoundError, ValueError):
        return None
    return None


def export_artifact(cfg, job_id, directory, title, content, *, extras=()):
    _export_document(cfg, job_id, directory, f"distillation-{job_id}-", title, content)
    for key, label, text, *formats in extras:
        if not key or any(char not in "abcdefghijklmnopqrstuvwxyz0123456789-" for char in key):
            raise ValueError("专题文稿产物标识无效")
        if formats and formats not in (["srt"], ["html"]):
            raise ValueError("专题文稿产物格式无效")
        extension = formats[0] if formats else "md"
        _export_document(cfg, job_id, directory, f"distillation-{key}-{job_id}-", label, text,
                         extension=extension)


def _export_document(cfg, job_id, directory, prefix, title, content, *, extension="md"):
    if extension == "md":
        content = f"# {title}\n\n{content.rstrip()}\n"
    data = content.encode("utf-8")
    root = str(output_root(cfg))
    with _database(_path(cfg)) as db:
        records = db.execute(
            "SELECT root,directory,filename,signature FROM distillation_files WHERE job_id=? ORDER BY rowid DESC",
            (job_id,)).fetchall()
        for record in records:
            if (record[:2] == (root, directory) and record[2].startswith(prefix)
                    and record[2].endswith(f".{extension}")
                    and (owned := _owned_file(cfg, record)) and owned[1] == data):
                return
        filename = f"{prefix}{uuid4().hex[:8]}.{extension}"
        path = _artifact_path(cfg, root, directory, filename)
        path.parent.mkdir(parents=True, exist_ok=True)
        path = _artifact_path(cfg, root, directory, filename)
        with new_artifact(path, data) as info, db:
            db.execute("INSERT INTO distillation_files VALUES (?, ?, ?, ?, ?)",
                       (job_id, root, directory, filename, _file_signature(info, data)))


def read_artifact(cfg, job_id):
    if not _path(cfg).exists():
        return None
    with _database(_path(cfg)) as db:
        record = db.execute(
            """SELECT root,directory,filename,signature FROM distillation_files
               WHERE job_id=? AND filename GLOB ? ORDER BY rowid DESC LIMIT 1""",
            (job_id, f"distillation-{job_id}-*.md")).fetchone()
    if record and (owned := _owned_file(cfg, record)):
        return owned[0].name, owned[1]


def delete_distillation_job(cfg, job_id, delete_artifacts):
    if not _path(cfg).exists():
        return None
    with _database(_path(cfg)) as db:
        row = db.execute("""SELECT snapshot, json_extract(request, '$.kind') FROM analysis_jobs
                            WHERE id=? AND json_extract(request, '$.kind') IN ('methodology','knowledge')""",
                         (job_id,)).fetchone()
        if row is None:
            return None
        removed = dict(deleted_results=0, deleted_files=0, skipped_files=0)
        if delete_artifacts:
            blocked = 0
            files = db.execute("SELECT root,directory,filename,signature FROM distillation_files WHERE job_id=?",
                               (job_id,)).fetchall()
            for record in files:
                try:
                    owned = _owned_file(cfg, record)
                    if owned:
                        owned[0].unlink()
                        removed["deleted_files"] += 1
                    else:
                        removed["skipped_files"] += 1
                except OSError:
                    blocked += 1
                    continue
                db.execute("DELETE FROM distillation_files WHERE job_id=? AND filename=?", (job_id, record[2]))
            if blocked:
                db.commit()
                raise StateBusyError(f"已删除 {removed['deleted_files']} 个产物，另有 {blocked} 个产物无法访问或删除；任务已保留，可重试")
            candidates = set(json.loads(row[0]).get("result_ids", []))
            candidates.update(r[0] for r in db.execute(
                "SELECT result_id FROM distillation_results WHERE job_id=?", (job_id,)))
            for result_id in candidates:
                shared = db.execute("""SELECT 1 FROM analysis_jobs j, json_each(j.snapshot, '$.result_ids') r
                                      WHERE j.id<>? AND r.value=?
                                      UNION ALL SELECT 1 FROM distillation_results WHERE job_id<>? AND result_id=?
                                      UNION ALL SELECT 1 FROM transcript_cleanups WHERE result_id=?""",
                                    (job_id, result_id, job_id, result_id, result_id)).fetchone()
                if shared:
                    continue
                deleted = db.execute("DELETE FROM results WHERE id=? AND json_extract(metadata, '$.kind')=?",
                                     (result_id, row[1])).rowcount
                if deleted and db.execute(
                        "SELECT 1 FROM sqlite_master WHERE name='research_references'").fetchone():
                    db.execute("DELETE FROM research_references WHERE result_id=?", (result_id,))
                removed["deleted_results"] += deleted
        db.execute("DELETE FROM distillation_files WHERE job_id=?", (job_id,))
        db.execute("DELETE FROM distillation_results WHERE job_id=?", (job_id,))
        db.execute("DELETE FROM analysis_nodes WHERE job_id=?", (job_id,))
        db.execute("DELETE FROM analysis_jobs WHERE id=?", (job_id,))
        return removed


def interrupt_abandoned(cfg):
    if not _path(cfg).exists():
        return
    with _database(_path(cfg)) as db:
        for row in db.execute("SELECT snapshot FROM analysis_jobs WHERE status='running'").fetchall():
            state = json.loads(row[0])
            state.update(status="interrupted", message="上次分析中断，已保存的步骤可继续使用")
            db.execute("UPDATE analysis_jobs SET status=?, snapshot=? WHERE id=?",
                       (state["status"], json.dumps(state, ensure_ascii=False), state["id"]))


def node(cfg, job_id, node_key):
    with _database(_path(cfg)) as db:
        row = db.execute("SELECT value, digest FROM analysis_nodes WHERE job_id=? AND node_key=?",
                         (job_id, node_key)).fetchone()
        if row is None:
            return None
        if isinstance(row[0], str) and hashlib.sha256(row[0].encode()).hexdigest() == row[1]:
            try:
                return json.loads(row[0])
            except ValueError:
                pass
        # 单个节点损坏只使该步骤失效。SQLite 本身读写失败则终止并保留数据库。
        db.execute("DELETE FROM analysis_nodes WHERE job_id=? AND node_key=?", (job_id, node_key))
        return None


def request_stop(cfg, job_id):
    if not _path(cfg).exists():
        return False
    with _database(_path(cfg)) as db:
        return db.execute("UPDATE analysis_jobs SET stop_requested=1 WHERE id=? AND status='running'",
                          (job_id,)).rowcount == 1


def stopping(cfg, job_id):
    with _database(_path(cfg)) as db:
        row = db.execute("SELECT stop_requested FROM analysis_jobs WHERE id=?", (job_id,)).fetchone()
    return bool(row and row[0])


def store_node(cfg, job_id, node_key, value):
    payload = json.dumps(value, ensure_ascii=False, allow_nan=False)
    with _database(_path(cfg)) as db:
        db.execute("INSERT INTO analysis_nodes VALUES (?, ?, ?, ?)",
                   (job_id, node_key, payload, hashlib.sha256(payload.encode()).hexdigest()))
