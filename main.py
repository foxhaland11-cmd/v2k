"""批量把 B站 UP 主的视频转成文字稿。

用法示例：
    python main.py list  --mid 123456              # 只看清单
    python main.py run   --mid 123456 --limit 5    # 跑前 5 个
    python main.py run   --bvid BV1xxxxxx BV1yyyyyy # 跑指定视频
    python main.py merge --name 某某某              # 只重新汇总
"""
from __future__ import annotations

import argparse
import json
import signal
import threading
from itertools import islice
import sys
from pathlib import Path

from bili2text import PRODUCT_NAME, __version__
from bili2text.bili_api import BiliApiError, BiliClient
from bili2text.config import CONFIG_PATH, MAX_MID, Config, validate_language
from bili2text.douyin_access import DouyinAccess
from bili2text.governance import RequestBlocked, RequestGovernor
from bili2text.inputs import parse_inputs, media_identity, _canonical
from bili2text.importer import import_folder
from bili2text.pipeline import log, merge, run
from bili2text.state import State
from bili2text.storage import StateBusyError, project_lock

try:  # Windows 终端默认 GBK，中文输出会炸
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
except Exception:
    pass


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="main.py", description=f"{PRODUCT_NAME} 批量视频转写"
    )
    p.add_argument("--version", action="version", version=f"{PRODUCT_NAME} {__version__}")
    p.add_argument("--config", type=Path, default=CONFIG_PATH, help="配置文件路径")
    sub = p.add_subparsers(dest="cmd", required=True)

    sp = sub.add_parser("list", help="只列出投稿清单，不下载不转写")
    sp.add_argument("--mid", type=int, help="UP 主 UID")
    sp.add_argument("--limit", type=int, default=20)

    sp = sub.add_parser("run", help="跑全流程：清单 -> 字幕 -> 音频 -> 转写 -> 汇总")
    sp.add_argument("--mid", type=int, help="UP 主 UID")
    sp.add_argument("--bvid", nargs="*", help="跑指定视频的全部分 P（可多个）")
    sp.add_argument("--url", nargs="+", help="视频 HTTPS 链接或单条分享文本（可多个），B站视频处理全部分 P")
    sp.add_argument("--preview", action="store_true", help="仅预览视频列表的接受、重复和拒绝项")
    sp.add_argument("--language", help="本次语言：auto / zh / en 等受支持语言代码，保持原文")
    sp.add_argument("--limit", type=int, help="只处理前 N 个")
    sp.add_argument("--force", action="store_true", help="忽略已完成记录，强制重跑")
    sp.add_argument("--no-subtitle", action="store_true", help="跳过字幕，直接本地转写")
    sp.add_argument("--model", help="覆盖转写模型，如 tiny/base/small/medium/large-v3")
    sp.add_argument("--device", help="覆盖设备：cpu / cuda")
    sp.add_argument("--compute-type", help="覆盖精度：int8 / int8_float16 / float16")
    continuation = sp.add_mutually_exclusive_group()
    continuation.add_argument("--resume", action="store_true", help="继续保存批次的未处理项，保留原范围及识别设置")
    continuation.add_argument("--retry", action="store_true", help="仅重试保存批次的失败项，使用当前凭据和请求间隔")

    sp = sub.add_parser("youtube", help="转写一个 YouTube 普通视频；字幕优先，重跑同一链接恢复")
    sp.add_argument("--url", required=True, help="单个 YouTube HTTPS 视频链接，不展开频道或播放列表")
    sp.add_argument("--language", help="原文语言：auto / zh / en 等；不使用自动翻译字幕")
    sp.add_argument("--no-subtitle", action="store_true", help="明确跳过字幕并使用本机 ASR")
    sp.add_argument("--force", action="store_true", help="重做已有成品；失败时保留原稿")
    sp.add_argument("--model", help="本次 ASR 模型")
    sp.add_argument("--device", help="本次设备：cpu / cuda")
    sp.add_argument("--compute-type", help="本次精度：int8 / int8_float16 / float16")

    sp = sub.add_parser("xiaoetong", help="转写一个小鹅通已结束回放；使用已登录浏览器并在本机识别")
    sp.add_argument("--url", required=True, help="单个小鹅通已结束回放课时的 HTTPS 链接")
    sp.add_argument("--browser", required=True, help="已登录的 BrowserSkill 浏览器实例 ID")
    sp.add_argument("--language", help="原文语言：auto / zh / en 等")
    sp.add_argument("--force", action="store_true", help="重做已有成品；失败时保留原稿")
    sp.add_argument("--model", help="本次 ASR 模型")
    sp.add_argument("--device", help="本次设备：cpu / cuda")
    sp.add_argument("--compute-type", help="本次精度：int8 / int8_float16 / float16")

    sp = sub.add_parser("merge", help="只用已有产物重新汇总 Markdown，默认全库")
    sp.add_argument("--mid", type=int, help="只汇总已记录此作者稳定 ID 的 B站视频")
    sp.add_argument("--bvid", "--id", nargs="+", help="只汇总这些视频键；旧 BV 键兼容")
    sp.add_argument("--name", default="", help="UP 主名称，用作文件名")

    sp = sub.add_parser("import", help="导入目录中的 Grok Bot TXT/Markdown 附件，相同正文自动跳过")
    sp.add_argument("--folder", type=Path, required=True, help="附件目录；只扫描直接子文件，不修改原附件")

    return p


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    if getattr(args, "mid", None) is not None and not 0 <= args.mid <= MAX_MID:
        parser.error(f"--mid 必须是 0 到 {MAX_MID} 之间的整数")
    if getattr(args, "resume", False) or getattr(args, "retry", False):
        if any(getattr(args, name, None) for name in (
            "mid", "bvid", "url", "preview", "language", "limit", "force", "no_subtitle",
            "model", "device", "compute_type",
        )):
            parser.error("--resume / --retry 使用原批次设置，不能同时指定新目标或覆盖参数")
    if getattr(args, "limit", None) is not None and args.limit < 1:
        parser.error("--limit 必须大于 0")
    if (getattr(args, "bvid", None) or getattr(args, "url", None)) and getattr(args, "mid", None):
        parser.error("--mid 与视频列表不能同时指定")
    cfg = Config.load(args.config)

    if args.cmd == "import":
        result = import_folder(cfg, args.folder)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 1 if result["counts"]["failed"] else 0

    if getattr(args, "mid", None):
        cfg.mid = args.mid
    if getattr(args, "no_subtitle", False):
        cfg.prefer_subtitle = False
    if getattr(args, "language", None):
        cfg.language = validate_language(args.language)
    for attr, key in (
        ("model", "asr_model"),
        ("device", "device"),
        ("compute_type", "compute_type"),
    ):
        val = getattr(args, attr, None)
        if val:
            setattr(cfg, key, val)

    if args.cmd == "youtube":
        from bili2text.youtube_runner import run_one
        target = _canonical(args.url)
        if target["platform"] != "youtube":
            raise ValueError("youtube 命令仅接受一个 YouTube 视频链接")
        stop = threading.Event()
        previous_handler = signal.signal(signal.SIGINT, lambda *_: stop.set())
        try:
            result = run_one(cfg, target, force=args.force, stop_event=stop,
                on_event=lambda event: log("[YouTube] " + event["stage"]) if event.get("type") == "stage" else None)
        finally:
            signal.signal(signal.SIGINT, previous_handler)
        log(json.dumps(result, ensure_ascii=False, indent=2))
        return 130 if result["stopped"] else 1 if result["status"] == "failed" else 0

    if args.cmd == "xiaoetong":
        from bili2text.xiaoetong_runner import run_one
        target = _canonical(args.url)
        if target["platform"] != "xiaoetong":
            raise ValueError("xiaoetong 命令仅接受一个小鹅通回放课时链接")
        cfg.prefer_subtitle = False
        stop = threading.Event()
        previous_handler = signal.signal(signal.SIGINT, lambda *_: stop.set())
        try:
            result = run_one(cfg, target, browser=args.browser, force=args.force, stop_event=stop,
                on_event=lambda event: log("[小鹅通] " + event["stage"]) if event.get("type") == "stage" else None)
        finally:
            signal.signal(signal.SIGINT, previous_handler)
        log(json.dumps(result, ensure_ascii=False, indent=2))
        return 130 if result["stopped"] else 1 if result["status"] == "failed" else 0

    if args.cmd == "list":
        if not cfg.mid:
            log("请用 --mid 指定 UP 主 UID")
            return 1
        with project_lock(cfg.state_path):
            governor = RequestGovernor(cfg.state_path, interval=cfg.request_sleep)
            operation = governor.snapshot().get("operation") or {}
            recheck = operation.get("kind") == "list" and operation.get("params", {}).get("mid") == cfg.mid
            governor.check_allowed(operation if recheck else None)
            client = BiliClient(cfg.sessdata, cfg.bili_jct, buvid3=cfg.buvid3,
                                proxy=cfg.bilibili_proxy, governor=governor)
            if recheck:
                client.recheck_blocked()
            videos = list(islice(client.iter_user_videos(cfg.mid, page_size=cfg.batch_size, sleep=cfg.request_sleep), args.limit))
        log(f"本次列出 {len(videos)} 个视频（最多 {args.limit} 个）：")
        for v in videos:
            log(f"  {v['bvid']}  {v['length']:>7}  {v['title']}")
        return 0

    if args.cmd == "run":
        if args.bvid or args.url or args.preview:
            with project_lock(cfg.state_path):
                preview = parse_inputs([*(args.bvid or []), *(args.url or [])], proxies={
                    "bilibili": cfg.bilibili_proxy, "youtube": cfg.youtube_proxy, "douyin": cfg.douyin_proxy,
                }, governor=RequestGovernor(cfg.state_path, interval=cfg.request_sleep),
                    douyin_access=DouyinAccess(cfg.state_path, interval=cfg.request_sleep))
            if args.preview:
                log(json.dumps(preview, ensure_ascii=False, indent=2))
                return 1 if preview["rejected"] else 0
            if preview["rejected"]:
                raise ValueError("输入有拒绝项，请用 --preview 检查：" + preview["rejected"][0]["reason"])
            if any(item["platform"] != "bilibili" for item in preview["accepted"]):
                raise ValueError("本批仅 B站可转写；YouTube 和抖音当前支持输入预览，完整链路将在后续批次接入")
            args.bvid = [item["id"] for item in preview["accepted"]]
        result = run(cfg, bvids=args.bvid, limit=args.limit, force=args.force,
                     resume=args.resume, retry=args.retry)
        return (130 if result["stopped"] else 3 if result.get("paused") or result.get("list_incomplete") or result.get("pending_count")
                else 1 if result["counts"]["failed"] or result.get("failed_count") or result.get("error") else 0)

    if args.cmd == "merge":
        with project_lock(cfg.state_path):
            state = State(cfg.state_path)
            keys = args.bvid
            if args.mid:
                keys = [key for key, rec in state.completed().items()
                        if media_identity(key)["platform"] == "bilibili" and str(rec.get("author_id")) == str(args.mid)]
            merge(cfg, state, args.name, keys=keys)
        return 0

    return 1


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (BiliApiError, RequestBlocked, StateBusyError, ValueError, OSError) as exc:
        print(f"\n[错误] {exc}")
        raise SystemExit(2)
    except KeyboardInterrupt:
        print("\n已中断。进度已保存，重跑即可从断点继续。")
        raise SystemExit(130)
