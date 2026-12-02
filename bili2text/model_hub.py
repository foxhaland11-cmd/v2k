"""转写模型获取。

国内环境下 huggingface.co 不可达、hf-mirror 也时好时坏，
所以这里优先从 ModelScope 拉 CTranslate2 格式的模型到本地，
直接给 faster-whisper 传目录路径即可。

优先级：
    1. 传入的 name 本身就是存在的目录      -> 直接用
    2. 本地 models/<name> 已经完整          -> 直接用
    3. 从 ModelScope 下载（source=auto/modelscope）
    4. 回退，交给 faster-whisper 自己走 HF（source=hf）
"""
from __future__ import annotations

import json
from tempfile import NamedTemporaryFile
import urllib.parse
import urllib.request
from pathlib import Path

from .storage import StateBusyError, project_lock

MODELSCOPE_API = "https://modelscope.cn/api/v1/models"

# 模型短名 -> ModelScope 仓库
REPOS = {
    "tiny": "pengzhendong/faster-whisper-tiny",
    "base": "pengzhendong/faster-whisper-base",
    "small": "pengzhendong/faster-whisper-small",
    "medium": "pengzhendong/faster-whisper-medium",
    "large-v3": "pengzhendong/faster-whisper-large-v3",
}

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/126.0.0.0 Safari/537.36"

# faster-whisper 加载模型必须齐活的文件
_CORE = {"config.json", "model.bin", "tokenizer.json"}
# 远端清单只能指定本地固定的模型文件名。
_MODEL_FILES = _CORE | {"vocabulary.txt", "vocabulary.json", "preprocessor_config.json"}


def is_complete(model_dir: Path) -> bool:
    if not model_dir.is_dir():
        return False
    names = {p.name for p in model_dir.iterdir() if p.is_file()}
    if not _CORE.issubset(names):
        return False
    return "vocabulary.txt" in names or "vocabulary.json" in names


def _list_files(repo: str) -> list[dict]:
    url = f"{MODELSCOPE_API}/{repo}/repo/files?Revision=master&Recursive=true"
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=30) as resp:
        payload = json.load(resp)
    return payload["Data"]["Files"]


def _download(repo: str, rel_path: str, dest: Path, size: int, quiet: bool) -> None:
    url = (
        f"{MODELSCOPE_API}/{repo}/repo"
        f"?Revision=master&FilePath={urllib.parse.quote(rel_path)}"
    )
    dest.parent.mkdir(parents=True, exist_ok=True)
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    tmp = None
    try:
        with urllib.request.urlopen(req, timeout=60) as resp, NamedTemporaryFile(
            dir=dest.parent, suffix=".part", delete=False
        ) as fh:
            tmp = Path(fh.name)
            done = 0
            while True:
                chunk = resp.read(1024 * 512)
                if not chunk:
                    break
                fh.write(chunk)
                done += len(chunk)
                if not quiet and size:
                    pct = done * 100 / size
                    print(
                        f"\r    {rel_path}  {pct:5.1f}%  "
                        f"{done / 1048576:6.0f}/{size / 1048576:.0f} MB",
                        end="",
                        flush=True,
                    )
        if not quiet and size:
            print()
        if size and tmp.stat().st_size != size:
            raise IOError(f"{rel_path} 下载不完整（期望 {size} 字节）")
        tmp.replace(dest)
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)


def download_from_modelscope(name: str, target: Path, quiet: bool = False) -> None:
    repo = REPOS.get(name)
    if not repo:
        raise ValueError(
            f"ModelScope 没有预置 {name!r}，可用：{', '.join(REPOS)}；"
            "或者直接给 asr_model 填本地模型目录"
        )
    if not quiet:
        print(f"[model] 从 ModelScope 获取 {repo} -> {target}")

    for item in _list_files(repo):
        rel = item.get("Path") or ""
        if rel not in _MODEL_FILES:
            continue
        dest = target / rel
        size = int(item.get("Size") or 0)
        if dest.exists() and size and dest.stat().st_size == size:
            continue
        _download(repo, rel, dest, size, quiet)


def resolve_model(
    name: str,
    cache_dir: Path | None = None,
    source: str = "auto",
    quiet: bool = False,
    local_files_only: bool = False,
) -> str:
    """返回可以直接交给 WhisperModel 的路径或模型名。"""
    local = Path(name)
    if local.is_dir():
        return str(local)

    if source == "hf":
        return name

    if cache_dir and name in REPOS:
        root = Path(cache_dir).resolve()
        target = (root / name).resolve()
        if target == root or not target.is_relative_to(root):
            raise ValueError("转写模型缓存必须位于所选缓存目录内")
        if is_complete(target):
            return str(target)
        if local_files_only:
            if source == "modelscope":
                raise FileNotFoundError("ModelScope 模型尚未下载或缓存不完整")
            return name
        try:
            with project_lock(target):
                if not is_complete(target):
                    download_from_modelscope(name, target, quiet=quiet)
        except StateBusyError:
            raise
        except Exception as exc:
            if source == "modelscope":
                raise
            if not quiet:
                print(f"[model] ModelScope 获取失败（{exc}），回退到 HuggingFace")
            return name
        if is_complete(target):
            return str(target)
        if source == "modelscope":
            raise FileNotFoundError("ModelScope 模型缓存不完整")
        if not quiet:
            print("[model] ModelScope 下到的文件不完整，回退到 HuggingFace")

    return name
