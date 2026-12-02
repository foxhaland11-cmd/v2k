"""共用数据结构。"""
from __future__ import annotations

from dataclasses import dataclass
import math


def video_parts(pages: list[dict]) -> list[dict]:
    """校验平台分 P 顺序、身份和时长，避免同一轨道误当成多个分 P。"""
    if not isinstance(pages, list) or not 1 <= len(pages) <= 10000:
        raise ValueError("视频分 P 列表为空或数量无效")
    parts, cids = [], set()
    for number, item in enumerate(pages, 1):
        if not isinstance(item, dict):
            raise ValueError("视频分 P 信息结构无效")
        page, cid = item.get("page", number), item.get("cid")
        title, duration = item.get("part", ""), item.get("duration", 0)
        title = "" if title is None else title
        duration = 0 if duration is None else duration
        if (type(page) is not int or page != number or type(cid) is not int or not 0 < cid < 10**16
                or cid in cids or not isinstance(title, str) or "\x00" in title
                or type(duration) not in (int, float) or not 0 <= duration <= 10**12 or not math.isfinite(duration)):
            raise ValueError(f"视频 P{number} 的序号、CID、标题或时长无效")
        parts.append({"page": number, "cid": cid, "part": title, "duration": duration})
        cids.add(cid)
    return parts


@dataclass
class Segment:
    """一句字幕/转写结果。"""

    start: float
    end: float
    text: str


@dataclass
class VideoRecord:
    """单个视频的处理结果，会持久化进 state.json。"""

    bvid: str
    title: str
    source: str            # subtitle:zh-CN / asr:medium
    chars: int
    created: int = 0
    duration: int = 0
