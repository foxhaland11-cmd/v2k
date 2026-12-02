"""同目录原子替换和 CLI / Web 共用的项目写锁。"""
from __future__ import annotations

import os
import tempfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path


class StateBusyError(RuntimeError):
    pass


_locks: dict[str, threading.RLock] = {}
_registry_lock = threading.Lock()
_held = threading.local()


@contextmanager
def project_lock(path: Path):
    """非阻塞跨线程/进程锁；整个任务须在执行它的线程内持有，可同线程重入。"""
    path = Path(path).resolve()
    key = os.path.normcase(str(path))
    with _registry_lock:
        lock = _locks.setdefault(key, threading.RLock())
    if not lock.acquire(blocking=False):
        raise StateBusyError("项目已有写入任务，请等待任务结束后重试")
    handles = getattr(_held, "handles", None)
    if handles is None:
        handles = _held.handles = {}
    handle = None
    try:
        if key in handles:
            yield
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        lock_path = path.with_name(path.name + ".lock")
        if lock_path.is_symlink():
            raise ValueError("项目锁文件不能是符号链接")
        handle = open(lock_path, "a+b")
        if handle.tell() == 0:
            handle.write(b"\0")
            handle.flush()
        handle.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise StateBusyError("另一个进程正在写入此项目，请等待任务结束后重试") from exc
        handles[key] = handle
        try:
            yield
        finally:
            del handles[key]
            handle.seek(0)
            if os.name == "nt":
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    finally:
        if handle is not None:
            handle.close()
        lock.release()


def atomic_write(path: Path, content: str | bytes) -> None:
    """写入失败时保留旧文件；临时文件与目标位于同一文件系统。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = content.encode("utf-8") if isinstance(content, str) else content
    fd, name = tempfile.mkstemp(prefix=f".{path.stem}-", suffix=".tmp", dir=path.parent)
    temporary = Path(name)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        # Windows 读句柄可能短暂阻止重命名，只重试已落盘临时文件的替换。
        for attempt in range(6):
            try:
                os.replace(temporary, path)
                return
            except OSError as exc:
                if getattr(exc, "winerror", None) not in (5, 32, 33) or attempt == 5:
                    raise
                time.sleep(0.05 * 2**attempt)
    except BaseException as exc:
        try:
            temporary.unlink(missing_ok=True)
        except OSError as cleanup_error:
            exc.add_note(f"临时文件 {temporary.name} 未能清理：{cleanup_error}")
        raise
