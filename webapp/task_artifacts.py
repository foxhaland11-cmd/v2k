"""在共享稿件库之外按任务导出副本，并记录文件归属。"""
import hashlib
import os
from ntpath import isreserved
from pathlib import Path
import re
import sqlite3
import stat
from contextlib import closing, contextmanager, suppress
from tempfile import mkdtemp

from bili2text import config
from bili2text.exporter import artifact_paths
from bili2text.inputs import validate_media_key
from bili2text.storage import StateBusyError, project_lock


def _is_link(path):
    return path.is_symlink() or path.is_junction()


def output_root(cfg):
    root = config.ROOT.resolve()
    lexical = root / Path(*cfg.out_dir.strip().replace("\\", "/").split("/"))
    resolved = cfg.output_dir
    for path in (lexical, *lexical.parents):
        if path == root:
            break
        if _is_link(path) or path.exists() and not path.is_dir():
            raise ValueError("输出目录不能经过链接或普通文件")
    return resolved


def validate_dir(cfg, value):
    if value is None or value == "":
        return ""
    if not isinstance(value, str) or len(value) > 512:
        raise ValueError("产物目录无效")
    parts = value.strip().replace("\\", "/").split("/")
    if any(not p or p.rstrip(". ") != p or p.startswith(".") or
           any(c in '<>:"|?*' or ord(c) < 32 for c in p) or
           isreserved(p) for p in parts):
        raise ValueError("请填写输出目录内的相对子目录")
    current = output_root(cfg)
    for part in parts:
        current = current / part
        if _is_link(current) or current.resolve() != current or current.exists() and not current.is_dir():
            raise ValueError("产物目录不能经过链接或普通文件")
    return "/".join(parts)


def _database(cfg):
    path = cfg.state_path.with_name("task-artifacts.sqlite3")
    paths = (path.with_name(path.name + suffix) for suffix in ("", "-journal", "-wal", "-shm"))
    if any(_is_link(item) or item.resolve() != item or item.exists() and not item.is_file() for item in paths):
        raise ValueError("产物清单不能使用链接")
    db = sqlite3.connect(path)
    db.execute("""CREATE TABLE IF NOT EXISTS copies
        (owner TEXT, folder TEXT, filename TEXT, digest TEXT, identity TEXT,
         PRIMARY KEY(owner, folder, filename))""")
    return db


def _identity(stat):
    return f"{stat.st_dev}/{stat.st_ino}/{stat.st_mtime_ns}/{stat.st_size}"


@contextmanager
def new_artifact(path, data):
    created = None
    try:
        with path.open("xb") as handle:
            created = os.fstat(handle.fileno())
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        info = path.lstat()
        if not os.path.samestat(info, created) or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("新产物文件已变更")
        yield info
    except BaseException as exc:
        try:
            with suppress(FileNotFoundError):
                if created is not None and os.path.samestat(path.lstat(), created):
                    path.unlink()
        except OSError as cleanup_error:
            exc.add_note(f"未能清理新产物 {path.name}：{cleanup_error}")
        raise


def _replace_copy(db, dest, data, key, digest, original):
    folder = Path(mkdtemp(prefix=".artifact-", dir=dest.parent))
    backup = folder / "original"
    staged = folder / "staged"
    try:
        with new_artifact(staged, data) as info:
            try:
                with db:
                    db.execute("INSERT OR REPLACE INTO copies VALUES (?,?,?,?,?)", (*key, digest, _identity(info)))
                    current = dest.lstat()
                    if current.st_nlink != 1 or _identity(current) != original:
                        raise ValueError("已有产物文件已变更")
                    os.replace(dest, backup)
                    os.replace(staged, dest)
            except BaseException as exc:
                if backup.exists():
                    try:
                        if not dest.exists() or os.path.samestat(dest.lstat(), info):
                            os.replace(backup, dest)
                    except OSError as restore_error:
                        exc.add_note(f"原产物保留在 {backup}：{restore_error}")
                raise
        backup.unlink()
    finally:
        if not backup.exists():
            folder.rmdir()


def export_media(cfg, artifact_dir, record_id, media_id):
    if not artifact_dir:
        return
    if not re.fullmatch("[0-9a-f]{32}", record_id):
        raise ValueError("任务标识无效")
    with project_lock(cfg.state_path), closing(_database(cfg)) as db:
        folder = validate_dir(cfg, artifact_dir) + "/" + record_id
        target = output_root(cfg) / folder
        if _is_link(target) or target.resolve() != target:
            raise ValueError("任务目录不能是链接")
        target.mkdir(parents=True, exist_ok=True)
        for source in artifact_paths(cfg.transcript_dir, media_id).values():
            dest = target / source.name
            if _is_link(dest) or dest.resolve() != dest:
                raise ValueError("产物文件不能是链接")
            data = source.read_bytes()
            digest = hashlib.sha256(data).hexdigest()
            key = (record_id, folder, source.name)
            previous = db.execute("SELECT digest, identity FROM copies WHERE owner=? AND folder=? AND filename=?", key).fetchone()
            if not dest.exists():
                with new_artifact(dest, data) as info, db:
                    db.execute("INSERT OR REPLACE INTO copies VALUES (?,?,?,?,?)", (*key, digest, _identity(info)))
            else:
                info = dest.stat()
                actual = (hashlib.sha256(dest.read_bytes()).hexdigest(), _identity(info))
                if info.st_nlink != 1 or actual != previous:
                    raise ValueError("产物目录中已有同名文件，已保留原件")
                if actual[0] == digest:
                    continue
                _replace_copy(db, dest, data, key, digest, actual[1])


def cleanup(cfg, record_id, delete_artifacts):
    removed = blocked = 0
    with project_lock(cfg.state_path), closing(_database(cfg)) as db, db:
        rows = db.execute("SELECT folder, filename, digest, identity FROM copies WHERE owner=?", (record_id,)).fetchall()
        for folder, filename, digest, identity in rows:
            if not delete_artifacts:
                break
            if not re.fullmatch("[0-9a-f]{32}", record_id) or folder.split("/")[-1] != record_id:
                raise ValueError("任务产物清单无效")
            try:
                validate_dir(cfg, folder.rsplit('/', 1)[0])
            except ValueError:
                continue
            except OSError:
                blocked += 1
                continue
            name = Path(filename)
            if name.name != filename or name.suffix not in (".md", ".srt", ".txt"):
                raise ValueError("任务产物文件名无效")
            validate_media_key(name.stem)
            path = output_root(cfg) / folder / filename
            try:
                if (not _is_link(path.parent) and not _is_link(path) and path.resolve() == path and path.is_file()
                        and path.stat().st_nlink == 1 and _identity(path.stat()) == identity
                        and hashlib.sha256(path.read_bytes()).hexdigest() == digest and _identity(path.lstat()) == identity):
                    path.unlink()
                    removed += 1
            except OSError:
                blocked += 1
                continue
            db.execute("DELETE FROM copies WHERE owner=? AND folder=? AND filename=?", (record_id, folder, filename))
        if not blocked:
            db.execute("DELETE FROM copies WHERE owner=?", (record_id,))
    if blocked:
        raise StateBusyError(f"已删除 {removed} 个产物，另有 {blocked} 个产物无法访问或删除；任务已保留，可重试")
    return removed
