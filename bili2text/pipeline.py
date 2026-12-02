"""按分 P 转写、按视频提交的字幕优先管线。"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import random
import threading
import time
from pathlib import Path
from urllib.parse import quote
from uuid import uuid4

from .bili_api import BiliClient, validate_bvid
from .browser_list import BrowserListStopped, browser_list_url, collect_browser_list
from .config import Config, secret_values
from .downloader import download_audio
from .exporter import (
    artifact_paths, artifacts_valid, build_markdown, has_pending_export,
    recover_artifacts, recover_pending_export, safe_name, write_artifacts,
    publish_article, read_srt, to_plain_text, _validate_segments,
)
from .models import Segment, video_parts
from .governance import RequestBlocked, RequestGovernor
from .inputs import resolve_short_url
from .part_checkpoints import load_part, part_checkpoint_paths, save_part
from .pending import PendingStateError, load_pending, new_batch, restore_config, save_pending, summary
from .state import State
from .storage import atomic_write, project_lock
from .transcriber import Transcriber
from .quality import QualityError, review_transcript


def log(msg: str) -> None:
    print(msg, flush=True)


def redact(text: str, cfg: Config) -> str:
    for secret in secret_values(cfg):
        if secret:
            for value in (secret, quote(secret, safe="")):
                text = text.replace(value, "[已隐藏]")
    return text


@contextmanager
def _stage(name: str, bvid: str, timings: dict, on_event, **details):
    if on_event:
        on_event({"type": "stage", "stage": name, "current_video": bvid, **details})
    started = time.perf_counter()
    try:
        yield
    finally:
        timings[name] = timings.get(name, 0) + time.perf_counter() - started


def _grab_subtitle(client: BiliClient, bvid: str, cid: int, language: str = "zh") -> tuple[list[Segment], str] | None:
    subs = client.list_subtitles(bvid, cid)
    chosen = BiliClient.pick_subtitle(subs, language)
    if not chosen:
        return None
    body = client.fetch_subtitle_body(chosen["subtitle_url"])
    if not body:
        raise ValueError("字幕轨内容为空，请检查字幕接口后重试")
    return ([Segment(b["from"], b["to"], b["content"]) for b in body],
            str(chosen.get("lan") or "unknown"))


def _wait_for_video(stop_event, on_event, bvid):
    if stop_event is not None and stop_event.is_set():
        raise KeyboardInterrupt
    seconds = random.uniform(30, 120)
    if on_event:
        on_event({"type": "stage", "stage": "wait", "current_video": bvid,
                  "wait_seconds": seconds, "wait_until": time.time() + seconds})
    log(f"  > 下一视频联网前随机等待 {seconds:.1f} 秒：{bvid}；等待期间可立即停止")
    if stop_event is None:
        time.sleep(seconds)
    elif stop_event.wait(seconds):
        raise KeyboardInterrupt


def process_one(
    cfg: Config, client: BiliClient, video: dict, state: State,
    transcriber: Transcriber, force: bool = False, up_name: str = "", on_event=None,
    governor=None, batch_id: str = "", stop_event: threading.Event | None = None,
) -> bool:
    """保留原布尔返回值；准确的成功/跳过/失败通过结构化事件传递。"""
    bvid = validate_bvid(video["bvid"])
    artifact_paths(cfg.transcript_dir, bvid)
    title = video.get("title") or bvid
    timings: dict[str, float] = {}
    stage = "check"
    progress = {}

    def finish(status: str, reason: str = "", *, requeue: bool = False) -> bool:
        if on_event:
            on_event({"type": "item", "bvid": bvid, "status": status,
                      "reason": reason, "stage": stage, "timings": timings.copy(), "requeue": requeue,
                      **progress})
        return status == "success"

    def publish(record):
        path = publish_article(cfg.output_dir, bvid, record,
                               artifact_paths(cfg.transcript_dir, bvid)["md"].read_text(encoding="utf-8"),
                               previous_path=record.get("publication_path"))
        state.mark(bvid, status="done", publication_path=path.relative_to(cfg.output_dir).as_posix(),
                   publication_pending=False, needs_reprocess=False,
                   published_at=record.get("published_at", record.get("created") or 0))

    def read_or_transcribe(part, multipart):
        nonlocal stage
        duration = part["duration"]
        if cfg.prefer_subtitle:
            stage = "subtitle"
            with _stage(stage, bvid, timings, on_event, **progress):
                got = _grab_subtitle(client, bvid, part["cid"], cfg.language)
            if got:
                segments, lan = got
                segments = _validate_segments(segments)
                if duration and any(segment.end > duration + 2 for segment in segments):
                    raise ValueError("字幕时间轴超过该分 P 时长，可能选错字幕轨；请核对或明确选择跳过字幕重试")
                # shortcut: 仅识别明确的纯音乐标注，遇到新的无语音标注格式再扩展。
                if all(segment.text.casefold().strip() in {"♪ 音乐 ♪", "[音乐]", "（音乐）", "[music]", "♪ music ♪"} for segment in segments):
                    raise ValueError("字幕仅含音乐标注，没有可用语音正文；请核对或明确选择跳过字幕重试")
                log(f"    命中字幕轨 {lan}，{len(segments)} 句，省掉转写")
                return segments, f"subtitle:{lan}", lan.removeprefix("ai-")
        stage = "download"
        with _stage(stage, bvid, timings, on_event, **progress):
            audio = download_audio(
                bvid, cfg.audio_dir, cfg.sessdata, cfg.download_sleep, force=False,
                expected_duration=duration or None, bili_jct=cfg.bili_jct,
                buvid3=cfg.buvid3, proxy=cfg.bilibili_proxy,
                **({"part": part["page"], "cid": part["cid"]} if multipart else {}),
                **({"governor": governor} if governor is not None else {}),
            )
        stage = "model"
        with _stage(stage, bvid, timings, on_event, **progress):
            _ = transcriber.model
        stage = "transcribe"
        log(f"    音频就绪 {audio.name}，开始转写…")
        with _stage(stage, bvid, timings, on_event, **progress):
            segments = _validate_segments(transcriber.transcribe(audio))
        return segments, f"asr:{cfg.asr_model}", transcriber.detected_language or ""

    def complete(segments, record):
        nonlocal stage
        record.setdefault("published_at", record.get("created") or 0)
        quality = {"status": "disabled", "reason": "未启用云端内容校验", "model": "", "summary": record.get("summary", "")}
        if cfg.quality_enabled:
            stage = "quality"
            with _stage(stage, bvid, timings, on_event):
                try:
                    quality = review_transcript(cfg, title, to_plain_text(segments))
                except QualityError as exc:
                    quality = {"status": "error", "reason": redact(str(exc), cfg),
                               "model": cfg.quality_model, "summary": getattr(exc, "summary", "")}
        accepted = quality["status"] in {"match", "disabled"}
        record.update(summary=quality["summary"], quality=quality, needs_reprocess=not accepted and quality["status"] == "mismatch")
        if record["needs_reprocess"]:
            record["reprocess_id"] = uuid4().hex
        if not accepted and previous and previous.get("status") == "done" and valid:
            # 强制重跑的异常候选不得覆盖已提交的好稿。
            state.mark(bvid, needs_reprocess=True, reprocess_id=record.get("reprocess_id", ""), last_failure={"reason": quality["reason"], "stage": "quality",
                       "summary": quality["summary"], "quality": quality})
        else:
            stage = "export"
            record["status"] = "done" if accepted else "pending"
            record["reason"] = "" if accepted else quality["reason"]
            with _stage(stage, bvid, timings, on_event):
                text = write_artifacts(segments, cfg.transcript_dir, bvid, state=state, record=record)
                if accepted:
                    publish(state.get(bvid))
            if accepted:
                try:
                    for path in part_checkpoint_paths(cfg.transcript_dir, bvid):
                        path.unlink(missing_ok=True)
                except (ValueError, OSError):
                    log("    稿件已提交，旧分 P 检查点暂未清理")
                log(f"    完成 {len(text):,} 字 -> {state.get(bvid)['publication_path']}")
                return finish("success")
        stage = "quality"
        reason = f"内容不匹配，已返回未处理队列：{quality['reason']}" if quality["status"] == "mismatch" else f"内容校验未通过确认，已保留稿件待复核：{quality['reason']}"
        log(f"    ! {reason}")
        return finish("failed", reason, requeue=True)

    with project_lock(cfg.state_path):
        previous, valid = None, False
        try:
            pending = has_pending_export(cfg.transcript_dir, bvid)
            if pending:
                stage = "repair"
                with _stage(stage, bvid, timings, on_event):
                    recover_pending_export(cfg.transcript_dir, bvid, state=state)
            previous = state.get(bvid)
            verified = (previous or {}).get("parts")
            valid = artifacts_valid(cfg.transcript_dir, bvid, parts=verified)
            needs_reprocess = bool(previous and previous.get("needs_reprocess"))
            if verified and previous.get("status") == "done" and valid and not needs_reprocess and (not force or (batch_id and previous.get("batch_id") == batch_id)):
                stage = "export"
                publish(previous)
                if pending:
                    log(f"  > 已恢复稿件与状态提交：{title}")
                    return finish("success")
                log(f"  - 跳过（已完成）：{title}")
                return finish("skipped")
            if verified and not force and previous.get("status") == "pending" and valid and not needs_reprocess:
                title = previous.get("title") or title
                return complete(read_srt(artifact_paths(cfg.transcript_dir, bvid)["srt"]), dict(previous))
            if not force and not valid and not needs_reprocess:
                stage = "repair"
                with _stage(stage, bvid, timings, on_event):
                    repaired = recover_artifacts(cfg.transcript_dir, bvid, state=state)
                if verified and repaired is not None:
                    record = dict(previous or {}, title=(previous or {}).get("title") or title,
                                  processed_at=datetime.now(timezone.utc).isoformat(), timings=timings)
                    title = record["title"]
                    return complete(read_srt(artifact_paths(cfg.transcript_dir, bvid)["srt"]), record)

            log(f"  > {title}  [{bvid}]")
            stage = "wait"
            started = time.perf_counter()
            _wait_for_video(stop_event, on_event, bvid)
            timings[stage] = time.perf_counter() - started
            stage = "metadata"
            with _stage(stage, bvid, timings, on_event):
                info = client.get_video_info(bvid)
            title = info.get("title") or title
            pages = video_parts(info.get("pages"))
            multipart = len(pages) > 1
            legacy = None
            if not verified and not force and not needs_reprocess:
                try:
                    old = read_srt(artifact_paths(cfg.transcript_dir, bvid)["srt"])
                except (FileNotFoundError, ValueError, UnicodeError):
                    pass
                else:
                    duration = pages[0]["duration"]
                    old_duration = (previous or {}).get("duration")
                    if (not duration or max(segment.end for segment in old) <= duration + 2) and (
                        not duration or not isinstance(old_duration, (int, float)) or not old_duration or abs(old_duration - duration) <= 2
                    ):
                        legacy = old, (previous or {}).get("source", "recovered"), (previous or {}).get("language") or ""
            segments: list[Segment] = []
            parts, offset = [], 0
            checkpoint_key = [cfg.prefer_subtitle, cfg.language, cfg.asr_model, cfg.device, cfg.compute_type,
                              cfg.initial_prompt, cfg.model_dir, cfg.model_source, cfg.hf_endpoint,
                              (batch_id or uuid4().hex) if force else "", (previous or {}).get("reprocess_id", "")]
            for part in pages:
                number, cid, duration = part["page"], part["cid"], part["duration"]
                if multipart and stop_event is not None and stop_event.is_set():
                    raise KeyboardInterrupt
                stage = "part"
                if multipart:
                    progress = {"current_part": number, "part_total": len(pages), "part_title": part["part"]}
                    if on_event:
                        on_event({"type": "stage", "stage": stage, "current_video": bvid, **progress})
                result = legacy if number == 1 else None
                if multipart and result is None:
                    try:
                        result = load_part(cfg.transcript_dir, bvid, cid, checkpoint_key, duration)
                    except (ValueError, TypeError, KeyError, UnicodeError):
                        log(f"    P{number} 的检查点不可用，将重新处理")
                if result is not None:
                    log(f"    复用 P{number} 已有稿件")
                else:
                    result = read_or_transcribe(part, multipart)
                    if multipart:
                        stage = "part"
                        save_part(cfg.transcript_dir, bvid, cid, checkpoint_key, duration, result)
                local, source, language = result
                span = round(max(duration, max(segment.end for segment in local)) * 1000)
                parts.append(dict(page=number, cid=cid, title=part["part"], duration=span / 1000,
                                  offset=offset / 1000, source=source, language=language))
                segments.extend(Segment((round(segment.start * 1000) + offset) / 1000,
                                        (round(segment.end * 1000) + offset) / 1000, segment.text) for segment in local)
                offset += span
            progress = {}
            stage = "export"
            if not multipart and legacy and previous and previous.get("status") == "done" and valid:
                publish(state.mark(bvid, parts=parts))
                return finish("skipped")
            sources = {part["source"] for part in parts}
            languages = {part["language"] for part in parts}
            source_types = {source.split(":", 1)[0] for source in sources}
            record = dict(
                title=title, source=sources.pop() if len(sources) == 1 else (
                    source_types.pop() + ":multiple" if len(source_types) == 1 else "mixed"
                ),
                created=info.get("created") or 0, published_at=info.get("created") or 0,
                duration=offset / 1000, parts=parts,
                language=languages.pop() if len(languages) == 1 else "",
                up=info.get("owner_name") or up_name, author_id=info.get("owner_id") or "",
                platform="bilibili", video_id=bvid, source_url=f"https://www.bilibili.com/video/{bvid}",
                processed_at=datetime.now(timezone.utc).isoformat(),
                asr={"model": cfg.asr_model, "device": cfg.device,
                     "compute_type": cfg.compute_type, "language": cfg.language} if any(part["source"].startswith("asr:") for part in parts) else {},
                timings=timings,
            )
            if batch_id:
                record["batch_id"] = batch_id
            return complete(segments, record)
        except Exception as exc:
            reason = redact(str(exc), cfg)
            if progress:
                reason = f"P{progress['current_part']}/{progress['part_total']}：{reason}"
            current = state.get(bvid)
            if stage == "export" and current and current.get("status") == "done" and artifacts_valid(cfg.transcript_dir, bvid, parts=current.get("parts")):
                state.mark(bvid, publication_pending=True, last_failure={"reason": reason, "stage": stage})
                return finish("failed", reason, requeue=True)
            if not has_pending_export(cfg.transcript_dir, bvid):
                if previous and previous.get("status") == "done" and valid:
                    state.mark(bvid, last_failure={"reason": reason, "stage": stage})
                else:
                    state.mark(bvid, status="failed", title=title, reason=reason,
                               failed_stage=stage, timings=timings)
            log(f"    ! {stage} 失败：{reason}")
            finished = finish("failed", reason)
            if isinstance(exc, RequestBlocked) or getattr(exc, "category", None) == "local_state":
                raise
            return finished


def merge(cfg: Config, state: State, up_name: str = "", keys: list[str] | None = None) -> Path | None:
    """keys=None 是显式全库汇总；作者显示名仅作标题，不用于推断归属。"""
    with project_lock(cfg.state_path):
        selected = set(keys) if keys is not None else None
        records, paths = [], {}
        for bvid, rec in state.completed().items():
            if selected is not None and bvid not in selected:
                continue
            if has_pending_export(cfg.transcript_dir, bvid):
                log(f"跳过尚未提交的稿件：{bvid}")
                continue
            md_path = artifact_paths(cfg.transcript_dir, bvid)["md"]
            if not md_path.is_file() or not md_path.read_text(encoding="utf-8").strip():
                continue
            records.append(dict(rec, id=bvid))
            paths[bvid] = md_path
        if not records:
            log("所选范围没有可汇总稿件")
            return None
        title = up_name or "bilibili"
        out_path = cfg.output_dir / f"{safe_name(title)}.md"
        out_path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write(out_path, build_markdown(records, title, paths))
        log(f"汇总完成：{out_path} （{len(records)} 个视频）")
        return out_path


def recheck_requests(cfg: Config, client: BiliClient, governor: RequestGovernor, *, stop_event=None) -> None:
    blocked = governor.snapshot()
    if not blocked["paused"]:
        return
    operation = blocked["operation"]
    governor.check_allowed(operation)
    if operation["kind"] == "browser_list":
        collect_browser_list(cfg, browser_list_url(operation["params"]),
                             stop_event=stop_event if stop_event is not None else client.stop_event, governor=governor,
                             on_update=lambda update: log(update.get("message", "")))
        return
    if client.recheck_blocked():
        return
    if operation["kind"] == "download":
        params = operation["params"]
        part = {"part": params["part"], "cid": params["cid"], "expected_duration": params.get("duration")} if "part" in params else {}
        download_audio(params["bvid"], cfg.audio_dir, cfg.sessdata,
                       cfg.download_sleep, force=True, bili_jct=cfg.bili_jct,
                       buvid3=cfg.buvid3, proxy=cfg.bilibili_proxy, governor=governor, **part)
    elif operation["kind"] == "short":
        resolve_short_url("https://b23.tv/" + operation["params"]["token"],
                          cfg.bilibili_proxy, governor=governor)
    else:
        raise RequestBlocked(blocked)


def run(
    cfg: Config, bvids: list[str] | None = None, limit: int | None = None,
    force: bool = False, stop_event: threading.Event | None = None,
    quiet: bool = False, up_name: str = "", on_event=None,
    *, resume: bool = False, retry: bool = False, run_id: str = "", artifact_export=None,
) -> dict:
    if limit is not None and limit < 1:
        raise ValueError("limit 必须大于 0")
    if (resume and retry) or ((resume or retry) and bvids):
        raise ValueError("继续待办、重试失败和新目标必须分别执行")
    for bvid in bvids or []:
        validate_bvid(bvid)
    result = {"counts": {"success": 0, "failed": 0, "skipped": 0, "scanned": 0},
              "failed_items": [], "stopped": False, "completed": 0, "timings": {},
              "paused": False, "pause": None, "message": ""}

    def emit(event):
        if event["type"] == "item":
            result["counts"][event["status"]] += 1
            if event["status"] == "failed":
                result["failed_items"].append({key: event[key] for key in (
                    "bvid", "reason", "stage", "current_part", "part_total", "part_title"
                ) if key in event})
            for name, seconds in event["timings"].items():
                result["timings"][name] = result["timings"].get(name, 0) + seconds
        if on_event:
            on_event(event)
            if event["type"] == "item":
                on_event({"type": "progress", "counts": result["counts"].copy(),
                          "failed_items": list(result["failed_items"]), "timings": result["timings"].copy()})

    with project_lock(cfg.state_path):
        previous_batch = load_pending(cfg)
        if resume or retry:
            if previous_batch is None:
                raise ValueError("没有已保存的批次可继续")
            batch_record = previous_batch
            cfg = restore_config(cfg, batch_record)
            force, limit = batch_record["force"], batch_record["limit"]
        else:
            if not bvids and not cfg.mid:
                raise ValueError("请填写 UP 主 UID，或指定视频 BV 号")
            batch_record = new_batch(cfg, bvids, limit, force)
        governor = RequestGovernor(cfg.state_path, cfg.request_sleep, run_id=run_id)
        if not (resume or retry):
            try:
                governor.check_allowed()
            except RequestBlocked as exc:
                result.update(paused=True, pause=exc.snapshot, message=redact(str(exc), cfg),
                              completed=len(State(cfg.state_path).completed()))
                result.update(summary(previous_batch))
                return result
        save_pending(cfg, batch_record)
        cfg.ensure_dirs()
        state = State(cfg.state_path)
        if (resume or retry) and batch_record["finished"]:
            complete_records = state.completed()
            failed = set(batch_record["failed"])
            verified = [bvid for bvid in batch_record["finished"]
                        if bvid in failed or complete_records.get(bvid, {}).get("parts")]
            if verified != batch_record["finished"]:
                batch_record["finished"] = verified
                save_pending(cfg, batch_record)
        if stop_event is not None and stop_event.is_set():
            result["stopped"] = True
            result["completed"] = len(state.completed())
            result.update(summary(batch_record))
            return result
        client = BiliClient(cfg.sessdata, cfg.bili_jct, buvid3=cfg.buvid3, proxy=cfg.bilibili_proxy, governor=governor)
        targets: list[str] = []
        known = set(batch_record["targets"])
        processed = set(batch_record["finished"])

        def save_page(page):
            page_bvids = page.get("bvids", [])
            if page.get("pn") == 1:
                if batch_record["boundary"] and page_bvids != batch_record["boundary"]:
                    batch_record["boundary_changed"] = True
                batch_record["boundary"] = list(page_bvids)
            for bvid in page_bvids:
                validate_bvid(bvid)
                if bvid not in known and (limit is None or len(known) < limit):
                    known.add(bvid)
                    batch_record["targets"].append(bvid)
            batch_record["scan_pages"] = max(batch_record["scan_pages"], page.get("pn", 0))
            if page.get("list_complete") and (limit is None or page.get("count", 0) <= len(known)):
                batch_record["list_incomplete"] = False
            save_pending(cfg, batch_record)
            log(f"  > 清单第 {page.get('pn', 0)} 页已保存，已收集 {len(known)} 个目标")

        def collect_list():
            if stop_event is not None and stop_event.is_set():
                raise KeyboardInterrupt
            if retry:
                return
            if not batch_record["list_incomplete"] or (limit is not None and len(known) >= limit):
                return
            def list_wait(seconds):
                emit({"type": "stage", "stage": "list_wait" if seconds is not None else "list",
                      "current_video": "", "wait_seconds": seconds,
                      "wait_until": time.time() + seconds if seconds is not None else None})
            # 页边界可能因投稿增删改变；重新从头低频扫描，已保存目标不重复转写。
            for video in client.iter_user_videos(cfg.mid, page_size=max(1, cfg.batch_size),
                                                 sleep=cfg.request_sleep, on_page=save_page, on_wait=list_wait):
                if stop_event is not None and stop_event.is_set():
                    raise KeyboardInterrupt
                bvid = validate_bvid(video["bvid"])
                if bvid not in known:
                    if limit is not None and len(known) >= limit:
                        return
                    known.add(bvid)
                    batch_record["targets"].append(bvid)
                    save_pending(cfg, batch_record)
                if limit is not None and len(known) >= limit:
                    return
            batch_record["list_incomplete"] = False
            save_pending(cfg, batch_record)

        transcriber = Transcriber(
            model_size=cfg.asr_model, device=cfg.device, compute_type=cfg.compute_type,
            language=cfg.language, initial_prompt=cfg.initial_prompt, hf_endpoint=cfg.hf_endpoint,
            model_cache_dir=cfg.model_cache_dir, model_source=cfg.model_source, quiet=quiet,
        )
        try:
            blocked = governor.snapshot()
            if blocked["paused"] and (resume or retry):
                with _stage("recheck", blocked["operation"]["params"].get("bvid", ""), result["timings"], emit):
                    recheck_requests(cfg, client, governor, stop_event=stop_event)
            else:
                governor.check_allowed()
            if batch_record["mode"] == "up" and not up_name:
                # 作者名是显示信息；重启续跑不依赖重新请求作者接口。
                up_name = f"mid{cfg.mid}"
            if not retry and batch_record["mode"] == "up":
                with _stage("list", "", result["timings"], emit):
                    previous_stop = getattr(client, "stop_event", None)
                    client.stop_event = stop_event
                    try:
                        collect_list()
                    except RequestBlocked:
                        raise
                    except Exception:
                        if stop_event is not None and stop_event.is_set():
                            raise KeyboardInterrupt from None
                        raise
                    finally:
                        client.stop_event = previous_stop
            selected = list(batch_record["failed"]) if retry else [bvid for bvid in batch_record["targets"] if bvid not in processed]
            for bvid in selected:
                if stop_event is not None and stop_event.is_set():
                    result["stopped"] = True
                    break
                result["counts"]["scanned"] += 1
                log(f"[{result['counts']['scanned']}]")

                def item_event(event):
                    if event["type"] == "item":
                        if artifact_export and event["status"] in {"success", "skipped"}:
                            try:
                                artifact_export(bvid)
                            except Exception as exc:
                                event = dict(event, status="failed", stage="task_artifacts", reason=redact(str(exc), cfg))
                        targets.append(bvid)
                        if event.get("requeue"):
                            processed.discard(bvid)
                            if bvid in batch_record["finished"]:
                                batch_record["finished"].remove(bvid)
                            if bvid in batch_record["failed"]:
                                batch_record["failed"].remove(bvid)
                        elif bvid not in processed:
                            processed.add(bvid)
                            batch_record["finished"].append(bvid)
                        if event["status"] == "failed" and not event.get("requeue"):
                            if bvid not in batch_record["failed"]:
                                batch_record["failed"].append(bvid)
                        elif bvid in batch_record["failed"]:
                            batch_record["failed"].remove(bvid)
                    emit(event)

                try:
                    process_one(cfg, client, {"bvid": bvid}, state, transcriber, force=force,
                                up_name=up_name, on_event=item_event, governor=governor,
                                batch_id=batch_record["batch_id"], stop_event=stop_event)
                finally:
                    save_pending(cfg, batch_record)
        except RequestBlocked as exc:
            result["paused"], result["pause"] = True, exc.snapshot
            result["message"] = redact(str(exc), cfg)
            log(f"请求已暂停：{result['message']}")
        except KeyboardInterrupt:
            result["stopped"] = True
            log("收到中断，已保存完成进度。")
        except BrowserListStopped as exc:
            result["stopped"] = True
            result["message"] = redact(str(exc), cfg)
            log(result["message"])
        except PendingStateError:
            raise  # 待办未提交，保留上次进度，不再用内存中的批次重复写入。
        except Exception as exc:
            # 清单错误不得丢掉本轮已完成计数，未知清单仍保持未取完。
            result["message"] = redact(str(exc), cfg)
            result["error"] = True
            log(f"本轮结束：{result['message']}")
        if stop_event is not None and stop_event.is_set():
            result["stopped"] = True
        result["completed"] = len(state.completed())
        result.update(summary(batch_record))
        save_pending(cfg, batch_record)
        counts = result["counts"]
        log(f"本轮扫描 {counts['scanned']}，成功 {counts['success']}，失败 {counts['failed']}，跳过 {counts['skipped']}；累计完成 {result['completed']}")
        if targets:
            with _stage("merge", "", result["timings"], emit):
                merge(cfg, state, up_name, keys=targets)
        return result
