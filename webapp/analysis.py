"""稿件库的批量整理、博主方法论和主题知识体系。"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from copy import copy, deepcopy
import threading
from typing import Literal
from uuid import uuid4

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict, Field, model_validator

from bili2text.analysis_pipeline import PIPELINE_VERSION, analyze_video, apply_method, enhance_prompt, merge_notes, video_notes
from bili2text.analysis_topics import TOPIC_PROTOCOL, classify_source, distill_topics, reconcile_topics
from bili2text.method_graph import METHOD_GRAPH_PROTOCOL, build_method_graph
from bili2text.analysis_evidence import QUOTE_PROTOCOL, apply_input
from bili2text import config
from bili2text.exporter import artifact_paths, has_pending_export, read_srt
from bili2text.inputs import media_identity
from bili2text.state import State, StateCorruptionError
from bili2text.storage import StateBusyError, project_lock
from bili2text.text_model import _Generator, distillation_generator, make_generator, research_generator
from bili2text.transcript_cleanup import prepare

from . import analysis_results, research_catalog, topic_outputs
from .analysis_skill import build_skill, skill_zip
from .config_service import load_config
from .library import list_articles
from .task_artifacts import validate_dir

router = APIRouter(prefix="/api/analysis")
RESEARCH_EVIDENCE_NODE = "research-evidence-v4"
CLEANUP_PIPELINE_VERSION = "prepared-evidence-v2"
DISTILLATION_WORKERS = 20
TOPIC_METHODOLOGY_PIPELINE = "topic-methodology-v2"
PREVIOUS_TOPIC_METHODOLOGY_PIPELINE = "topic-methodology-v1"
TOPIC_CLEANUP_PIPELINE = "topic-cleanup-v1"


def _new_pipeline(body):
    if body.kind == "cleanup":
        return TOPIC_CLEANUP_PIPELINE
    if body.kind == "methodology" and not body.research:
        return TOPIC_METHODOLOGY_PIPELINE
    return None


class AnalysisInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class AnalysisPaused(Exception):
    pass


class Prompt(AnalysisInput):
    prompt: str = Field(min_length=1, max_length=4000)


class Question(AnalysisInput):
    question: str = Field(min_length=1, max_length=4000)


class ResearchScope(AnalysisInput):
    person_id: str | None = Field(default=None, min_length=1, max_length=64)
    domain_id: str | None = Field(default=None, min_length=1, max_length=64)

    @model_validator(mode="after")
    def check_study(self):
        if not (self.person_id or self.domain_id):
            raise ValueError("请选择人物或领域")
        return self


class AnalysisJob(AnalysisInput):
    kind: Literal["cleanup", "methodology", "knowledge"]
    keys: list[str] = Field(default_factory=list)
    author: str = Field(default="", max_length=1000)
    topic: str = Field(default="", max_length=300)
    # Empty focus keeps pre-existing request and checkpoint fingerprints.
    focus: str = Field(default="", max_length=2000, exclude_if=lambda value: not value)
    prompt: str = Field(default="", max_length=4000)
    small_batches: bool = False
    artifact_dir: str = Field(default="", max_length=512)
    research: ResearchScope | None = None

    @model_validator(mode="after")
    def check_scope(self):
        if sum(map(bool, (self.keys, self.author, self.research))) != 1:
            raise ValueError("请选择一组稿件或一位博主")
        if self.kind == "cleanup" and self.artifact_dir:
            raise ValueError("批量整理不支持指定蒸馏产物目录")
        if self.kind == "cleanup" and not self.keys:
            raise ValueError("批量整理需要勾选稿件")
        if self.kind == "knowledge" or self.research is not None:
            if self.focus:
                raise ValueError("关注重点适用于文稿整理和常规方法论任务")
            if not self.topic:
                raise ValueError("请输入本次蒸馏的领域或主题")
        return self


def _select(cfg, body):
    rows = [a for a in list_articles(cfg) if a["analysis_eligible"]]
    if body.author:
        selected = [a for a in rows if a["analysis_author"] == body.author]
    else:
        by_key = {a["id"]: a for a in rows}
        if any(key not in by_key for key in body.keys):
            raise HTTPException(400, "所选稿件中有未完成转写或正文已缺失的视频，请刷新列表")
        selected = [by_key[key] for key in dict.fromkeys(body.keys)]
    if not selected:
        raise HTTPException(400, "该博主没有已完成转写的本地视频文稿")
    if body.kind == "methodology" and not body.author:
        authors = {a["analysis_author"] for a in selected}
        if len(authors) != 1 or "" in authors:
            raise HTTPException(400, "方法论所选文稿须来自同一个可识别的博主")
    return selected


def _study_selection(cfg, body):
    try:
        study = research_catalog.study_scope(cfg, **body.research.model_dump())
        scope = {k: study[k] for k in ("person", "domain")}
        selected = []
        for article in list_articles(cfg):
            research = study["sources"].get(article["id"])
            if not article["analysis_eligible"] or not research or not research["confirmed"]:
                continue
            row = {k: article[k] for k in ("id", "title", "up", "author_id", "published_date")}
            source = _read_video(cfg, row)
            metadata = {k: source[k] for k in ("key", "title", "up", "published_date")}
            cleanup_id = research.get("cleanup_id")
            if not cleanup_id:
                identity = [CLEANUP_PIPELINE_VERSION, cfg.distill_api_base, cfg.distill_model]
                cached = analysis_results.lookup_cleanup(cfg, _cleanup_version(identity, metadata, source))
                if not cached:
                    identity = [CLEANUP_PIPELINE_VERSION, cfg.quality_api_base, cfg.quality_model]
                    cached = analysis_results.lookup_cleanup(cfg, _cleanup_version(identity, metadata, source))
                cleanup_id = cached[0] if cached else None
            row.update(research=research, scope=scope, cleanup_id=cleanup_id,
                       source_digest=research_catalog.source_digest(source))
            selected.append(row)
        if not selected:
            raise ValueError("此研究范围没有可蒸馏的已确认稿件")
        return selected
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None


def _read_video(cfg, row):
    key = row["id"]
    with project_lock(cfg.state_path):
        rec = State(cfg.state_path).data.get(key) or {}
        if (rec.get("status") != "done" or has_pending_export(cfg.transcript_dir, key)
                or (rec.get("author_id") or None) != row["author_id"]
                or (rec.get("up") or "未知UP主") != row["up"]):
            raise ValueError("稿件状态或博主已变化，请刷新后重试")
        paths = artifact_paths(cfg.transcript_dir, key)
        segments = []
        if paths["srt"].is_file():
            try:
                segments = read_srt(paths["srt"], parts=rec.get("parts"))
            except ValueError:
                pass  # 旧稿的字幕可能不完整，仍可从原文提取无时间戳的证据。
        text = ""
        if not segments:
            for suffix in ("md", "txt"):
                if paths[suffix].is_file():
                    try:
                        text = paths[suffix].read_text(encoding="utf-8-sig").strip()
                    except UnicodeError:
                        continue
                    if text:
                        break
        if not (segments or text):
            raise ValueError("稿件没有可读取的正文或字幕")
        return dict(key=key, title=rec.get("title") or key, up=row["up"], published_date=row["published_date"],
                    segments=segments, text=text, parts=rec.get("parts") or [],
                    platform=media_identity(key)["platform"], author_id=row["author_id"])


def _cleanup_version(identity, metadata, source):
    return analysis_results.fingerprint([[*identity, metadata], source["text"],
                                         [(s.start, s.end, s.text) for s in source["segments"]]])


def _research_people(row, cleanup_id, bundle):
    confirmed = {}
    excluded = []
    digest = analysis_results.fingerprint(bundle)
    for person in row["research"]["people"]:
        label = {"id": person["id"], "name": person["name"]}
        for assignment in person["assignments"]:
            if assignment.get("stale"):
                continue
            if assignment["status"] != "本人发言":
                if assignment["cleanup_id"] == cleanup_id:
                    excluded.append((label, assignment["start"], assignment["end"]))
                continue
            if not assignment["cleanup_id"]:
                keys = ["*"]
            elif assignment["cleanup_id"] == cleanup_id:
                if assignment["cleanup_digest"] != digest:
                    raise ValueError("已确认归属的整理稿版本发生变化")
                keys = [str(i) for i in range(assignment["start"], assignment["end"] + 1)]
            else:
                continue
            for key in keys:
                if key in confirmed and confirmed[key] != label:
                    raise ValueError("一段发言存在互相冲突的已确认归属")
                confirmed[key] = label
    for label, start, end in excluded:
        for i in range(start, end + 1):
            key = str(i)
            if confirmed.get(key, confirmed.get("*")) == label:
                confirmed[key] = None
    return confirmed


def _error(exc):
    if isinstance(exc, (UnicodeError, OSError)):
        return "本地稿件或分析结果库读写失败，请检查文件编码、目录权限和磁盘空间"
    if isinstance(exc, (ValueError, StateBusyError, StateCorruptionError)):
        return str(exc)
    return "生成失败，请检查模型服务后重试"


class AnalysisWorker:
    def __init__(self):
        self.lock = threading.RLock()
        self.read_lock = threading.Lock()
        self.job = None

    def snapshot(self):
        with self.lock:
            return deepcopy(self.job)

    def update(self, cfg, **fields):
        with self.lock:
            self.job.update(fields)
            analysis_results.update_job(cfg, self.job)

    def start(self, cfg, body=None, resume_id=None):
        ready, outcome = threading.Event(), {}
        thread = threading.Thread(target=self._execute, args=(cfg, body, resume_id, ready, outcome), daemon=True)
        thread.start()
        ready.wait()
        if "error" in outcome:
            raise outcome["error"]
        return outcome["job"]

    def _execute(self, cfg, body, resume_id, ready, outcome):
        try:
            # 在运行线程内持有锁，区分已崩溃的任务与另一工作台进程仍在执行的任务。
            with project_lock(analysis_results.execution_lock_path(cfg)):
                analysis_results.interrupt_abandoned(cfg)
                if resume_id:
                    saved = analysis_results.job_inputs(cfg, resume_id)
                    if saved is None:
                        raise HTTPException(404, "没有这项可恢复的分析任务")
                    request, rows, status = saved
                    if status not in {"failed", "partial", "interrupted"}:
                        raise HTTPException(409, "只能续跑失败、中断或部分完成的任务")
                    if request.get("kind") == "summary":
                        raise HTTPException(409, "历史批量总结已停用，已保存的总结仍可查看。如需整理原稿，请新建批量整理。")
                    pipeline = request.pop("_pipeline", None)
                    saved_output_root = request.pop("_output_root", None)
                    if saved_output_root is not None:
                        cfg = copy(cfg)
                        cfg.out_dir = saved_output_root
                        if cfg.output_dir != config.ROOT.resolve() / saved_output_root:
                            raise HTTPException(422, "原蒸馏输出根目录已变更")
                    body = AnalysisJob.model_validate(request)
                else:
                    pipeline = _new_pipeline(body)
                    with project_lock(cfg.state_path):
                        rows = (_study_selection(cfg, body) if body.research else
                                [{k: row[k] for k in ("id", "title", "up", "author_id", "published_date")}
                                 for row in _select(cfg, body)])
                try:
                    body.artifact_dir = validate_dir(cfg, body.artifact_dir)
                except ValueError as exc:
                    raise HTTPException(422, str(exc)) from None
                prefix = "quality" if body.kind == "cleanup" else "distill"
                chat = _generator(cfg, prefix)
                if prefix == "distill":
                    chat = distillation_generator(chat, "draft")
                title = body.topic or (f"{rows[0]['up']} · 方法论" if body.kind == "methodology" else rows[0]["title"])
                job = dict(id=resume_id or uuid4().hex, status="running", total=len(rows), completed=0,
                           kind=body.kind, title=title, message="正在准备文稿",
                           segments=0, reused=0, result_ids=[], errors=[], artifact_dir=body.artifact_dir)
                if body.focus:
                    job["focus"] = body.focus
                if resume_id:
                    analysis_results.update_job(cfg, job, resume=True)
                else:
                    request = body.model_dump(exclude_none=True)
                    if pipeline is not None:
                        request["_pipeline"] = pipeline
                    if body.artifact_dir:
                        request["_output_root"] = cfg.output_dir.relative_to(config.ROOT.resolve()).as_posix()
                    analysis_results.create_job(cfg, request, rows, job)
                with self.lock:
                    self.job = job
                    outcome["job"] = deepcopy(job)
                ready.set()
                self.run(cfg, body, rows, chat, prefix, pipeline=pipeline)
        except StateBusyError as exc:
            outcome["error"] = HTTPException(409, str(exc))
        except Exception as exc:
            outcome["error"] = exc
        finally:
            ready.set()

    def _advance(self, cfg, *, segments=0, reused=0, **fields):
        with self.lock:
            self.update(cfg, segments=self.job["segments"] + segments,
                        reused=self.job["reused"] + reused, **fields)

    def _checkpoint(self, cfg, scope, segment_counts=None):
        def checkpoint(stage, identity, compute):
            self._check_stop(cfg)
            node_key = analysis_results.fingerprint([scope, stage, identity])
            value = analysis_results.node(cfg, self.job["id"], node_key)
            cached = value is not None
            if not cached:
                value = compute()
                analysis_results.store_node(cfg, self.job["id"], node_key, value)
            count = 0
            if stage in {"whole_segment", "topic_classification"}:
                count += 1
            elif self.job["kind"] == "cleanup" and stage == "cleanup_segment" and "groups" in value:
                count += len(value["groups"])
            elif stage == "video" and cached:
                count += value["segments"]
            if segment_counts is not None and count:
                segment_counts.append(count)
            self._advance(cfg, segments=count, reused=int(cached), stage=stage)
            self._check_stop(cfg)
            return value
        return checkpoint

    def _check_stop(self, cfg):
        if analysis_results.stopping(cfg, self.job["id"]):
            raise AnalysisPaused("已在检查点暂停，续跑时将复用已保存的步骤")

    def _prepared(self, cfg, chat, identity, source, metadata, prompt):
        scope = [*identity, metadata]
        source_version = _cleanup_version(identity, metadata, source)
        cached = analysis_results.lookup_cleanup(cfg, source_version, prompt)
        if cached is not None:
            _, bundle = cached
            count = len(bundle["groups"]) if prompt is not None else 0
            self._advance(cfg, stage="cleanup_cached", reused=1, segments=count)
            return cached
        text_prompt = prompt or ""
        bundle = prepare(chat, source, prompt=text_prompt, checkpoint=self._checkpoint(cfg, [scope, text_prompt]))
        result_id = analysis_results.save_cleanup(cfg, source_version, metadata, text_prompt, bundle,
                                                  explicit=prompt is not None)
        return result_id, bundle

    def _process_row(self, cfg, body, row, chat, identity, recipe, cleanup_recipe, topic_workflow=False):
        self._check_stop(cfg)
        if (body.kind != "cleanup" or topic_workflow) and isinstance(chat, _Generator):
            chat = copy(chat)
        with self.read_lock:
            source = _read_video(cfg, row)
        self._check_stop(cfg)
        metadata = {k: source[k] for k in ("key", "title", "up", "published_date")}
        if body.research:
            if row["source_digest"] != research_catalog.source_digest(source):
                raise ValueError("原稿已变化，请在研究归集中重新确认后提交")
            cleanup_id, bundle = self._checkpoint(cfg, cleanup_recipe)(
                "research_cleanup", [row["id"], row["source_digest"], row["cleanup_id"]],
                lambda: self._study_cleanup(cfg, chat, identity, source, metadata, row["cleanup_id"]))
            source["research_people"] = _research_people(row, cleanup_id, bundle)
            metadata.update({k: row["research"][k] for k in ("platform", "source_url")})
        else:
            prompt = body.prompt if body.kind == "cleanup" else None
            cleanup_id, bundle = self._prepared(cfg, chat, identity, source, metadata, prompt)
        if body.kind == "cleanup" and not topic_workflow:
            return cleanup_id

        if topic_workflow:
            version = [cleanup_id, metadata, source["platform"], source["author_id"]]
            checkpoint = self._checkpoint(cfg, [recipe, metadata])
            self.update(cfg, stage="topic_classification")
            classification = checkpoint(
                "topic_classification", version,
                lambda: classify_source(chat, source, topic=body.topic, prompt=body.prompt,
                                        prepared=bundle, focus=body.focus))
            return metadata, dict(key=source["key"], title=source["title"], cleanup_id=cleanup_id,
                                  content="", evidence=[]), version, classification

        segment_counts = []
        checkpoint = self._checkpoint(cfg, [recipe, metadata], segment_counts)
        version = [cleanup_id, QUOTE_PROTOCOL]
        if body.research:
            version.extend([source["research_people"], row["research"].get("source_group")])

        def extract():
            records = []
            content = analyze_video(chat, "knowledge" if body.research else body.kind, source,
                                    topic=body.topic, prepared=bundle, small_batches=body.small_batches,
                                    checkpoint=checkpoint, evidence_out=records)
            return dict(content=content, evidence=records, segments=sum(segment_counts))

        if body.research:
            cache_key = analysis_results.fingerprint([RESEARCH_EVIDENCE_NODE, identity, metadata,
                                                      body.topic, body.small_batches,
                                                      row["source_digest"], *version[:3]])
            video = analysis_results.node(cfg, RESEARCH_EVIDENCE_NODE, cache_key)
            if video is None:
                video = checkpoint("video", version, extract)
                analysis_results.store_node(cfg, RESEARCH_EVIDENCE_NODE, cache_key, video)
            else:
                self._check_stop(cfg)
                self._advance(cfg, segments=video["segments"], reused=1)
            for record in video["evidence"]:
                record["origin_id"] = row["research"].get("source_group")
                if body.research.person_id:
                    record["items"] = [item for item in record["items"]
                                       if item.get("person_id") == body.research.person_id]
            content = video_notes("knowledge", video["evidence"])
        else:
            video = checkpoint("video", version, extract)
            content = video["content"]
        saved = dict(key=metadata["key"], title=metadata["title"], content=content,
                     evidence=video["evidence"], cleanup_id=cleanup_id)
        if body.research:
            saved["source_digest"] = row["source_digest"]
        return metadata, saved, version, None

    def _finish_topics(self, cfg, body, chat, recipe, versions, classifications, *, enhanced):
        self.update(cfg, stage="topic_reconcile", message="正在归并所有稿件的主题")
        checkpoint = self._checkpoint(cfg, [recipe, versions])
        topics = checkpoint("topic_reconcile", None,
                            lambda: reconcile_topics(chat, body.topic, classifications,
                                                     checkpoint=checkpoint, focus=body.focus))
        if body.kind == "cleanup":
            details = [dict(id=group["id"], title=group["label"], summary=group["description"],
                            methods=[], evidence=[]) for group in topics]
            final = dict(content=f"已整理 {len(classifications)} 篇稿件、归并 {len(topics)} 个主题。",
                         coverage=dict(topic_details=details))
            return final, topics

        self.update(cfg, stage="topic_distillation", message="正在按归并的主题提炼方法论")

        def distill():
            coverage = {}
            content = distill_topics(chat, body.topic, classifications, topics,
                                     checkpoint=checkpoint, coverage_out=coverage, focus=body.focus, enhanced=enhanced)
            return dict(content=content, coverage=coverage)

        final = checkpoint("topic_distillation", topics, distill)
        if enhanced:
            self.update(cfg, stage="method_graph", message="正在归纳领域并连接跨主题方法")
            final["graph"] = checkpoint("method_graph", METHOD_GRAPH_PROTOCOL, lambda: build_method_graph(
                chat, final["coverage"]["topic_details"], checkpoint=checkpoint))
        return final, topics

    def run(self, cfg, body, rows, chat, prefix, *, pipeline=None):
        errors, result_ids = [], []
        identity = [CLEANUP_PIPELINE_VERSION, *(getattr(cfg, f"{prefix}_{field}") for field in ("api_base", "model"))]
        request = body.model_dump(exclude_none=True, exclude={"artifact_dir"})
        cleaning = body.kind == "cleanup"
        cleanup_recipe = analysis_results.fingerprint([*identity, request, "research-evidence-v3"]) if body.research else None
        topic_workflow = pipeline in {TOPIC_METHODOLOGY_PIPELINE, PREVIOUS_TOPIC_METHODOLOGY_PIPELINE,
                                      TOPIC_CLEANUP_PIPELINE}
        pipeline_version = [pipeline, TOPIC_PROTOCOL] if topic_workflow else PIPELINE_VERSION
        recipe = analysis_results.fingerprint([pipeline_version, *identity[1:], request])
        study = rows[0]["scope"] if body.research else None
        coverage = {}
        try:
            if cleaning and not topic_workflow:
                for index, row in enumerate(rows, 1):
                    self._check_stop(cfg)
                    self.update(cfg, message=f"正在准备整理稿 {index}/{len(rows)} · {row['title']}")
                    try:
                        result_ids.append(self._process_row(cfg, body, row, chat, identity, recipe, cleanup_recipe))
                    except AnalysisPaused:
                        raise
                    except Exception as exc:
                        errors.append(dict(key=row["id"], message=_error(exc)))
                    self.update(cfg, completed=index, errors=list(errors), result_ids=list(result_ids))
            else:
                operation = "按篇分类" if topic_workflow else "蒸馏"
                self.update(cfg, message=f"正在{operation} {len(rows)} 篇稿件")
                processed, failures = {}, {}
                paused = None
                with ThreadPoolExecutor(max_workers=min(DISTILLATION_WORKERS, len(rows))) as pool:
                    futures = {pool.submit(self._process_row, cfg, body, row, chat, identity, recipe, cleanup_recipe,
                                           topic_workflow): index
                               for index, row in enumerate(rows)}
                    for future in as_completed(futures):
                        if future.cancelled():
                            continue
                        index = futures[future]
                        try:
                            processed[index] = future.result()
                        except AnalysisPaused as exc:
                            if paused is None:
                                paused = exc
                                for pending in futures:
                                    pending.cancel()
                        except Exception as exc:
                            failures[index] = dict(key=rows[index]["id"], message=_error(exc))
                            errors = [failures[i] for i in sorted(failures)]
                        if cleaning:
                            result_ids = [processed[i][1]["cleanup_id"] for i in sorted(processed)]
                        self.update(cfg, completed=len(processed) + len(failures), errors=errors,
                                    result_ids=result_ids)
                if paused:
                    raise paused
                self._check_stop(cfg)
                if failures:
                    self.update(cfg, status="partial" if result_ids else "failed",
                                message=f"{len(failures)} 篇稿件失败，已保存其余 {len(processed)} 篇的断点")
                    return

                notes, saved_notes, versions, evidence, classifications = [], [], [], [], []
                for index in range(len(rows)):
                    metadata, saved, version, classification = processed[index]
                    if topic_workflow:
                        classifications.append(classification)
                    notes.append((metadata, saved["content"]))
                    saved_notes.append(saved)
                    versions.append(version)
                    evidence.extend(saved["evidence"])
                checkpoint = self._checkpoint(cfg, recipe)

                def finalize():
                    coverage = {}
                    links = [] if study else None
                    content = merge_notes(chat, body.kind, body.topic, notes, checkpoint=checkpoint,
                                          evidence=evidence, coverage_out=coverage, research=study, links_out=links)
                    return dict(content=content, coverage=coverage, links=links)

                if topic_workflow:
                    final, topics = self._finish_topics(cfg, body, chat, recipe, versions, classifications,
                                                        enhanced=pipeline == TOPIC_METHODOLOGY_PIPELINE)
                else:
                    self.update(cfg, message="正在归并各视频的证据")
                    final = checkpoint("final", versions, finalize)
                coverage = final["coverage"]
                if body.kind == "methodology" and not topic_workflow and "segments" in coverage:
                    try:
                        apply_input(final["content"])
                        coverage["applicable"] = True
                    except ValueError:
                        coverage["applicable"] = False
                if study:
                    title = f"{(study['person'] or study['domain'])['name']} · {body.topic}"
                elif cleaning:
                    title = body.topic or "批量文稿整理"
                elif body.author or body.kind == "methodology":
                    title = f"{rows[0]['up']} · {body.topic or '方法论'}"
                else:
                    title = body.topic
                result_ids.append(analysis_results.save(
                    cfg, kind=body.kind, title=title, topic=body.topic, focus=body.focus, prompt="",
                    sources=[meta for meta, _ in notes], content=final["content"], coverage=final["coverage"],
                    result_id=analysis_results.fingerprint([self.job["id"], recipe, versions]),
                    notes=saved_notes, job_id=self.job["id"],
                    topic_outputs=(classifications, topics) if topic_workflow else None,
                    graph=final.get("graph"),
                    **(dict(research=study, links=final["links"]) if study else {})))
                if body.artifact_dir:
                    extras = topic_outputs.artifact_documents(cfg, result_ids[-1]) if topic_workflow else ()
                    analysis_results.export_artifact(cfg, self.job["id"], body.artifact_dir, title, final["content"],
                                                     extras=extras)
            status = "done" if not errors else ("partial" if result_ids else "failed")
            message = f"已保存 {len(result_ids)} 份结果" + (f"，{len(errors)} 份文稿失败" if errors else "")
            review = False
            if coverage.get("segments") and coverage.get("evidence") == 0:
                review = True
                message += "。本次片段均未定位到相关证据，待核对"
            elif coverage.get("unreferenced") or coverage.get("unlinked_blocks") or coverage.get("rejected"):
                review = True
                message += "，请查看证据索引中的未引用依据或待核对条目"
            if body.kind == "methodology" and coverage.get("applicable") is False:
                review = True
                message += "。问答需要至少一条整理稿支持且能确认归属的规则"
            self.update(cfg, status=status, result_ids=list(result_ids), message=message, needs_review=bool(review),
                        artifact_url=(f'/api/analysis/jobs/{self.job["id"]}/artifact' if body.artifact_dir else None))
        except AnalysisPaused as exc:
            self.update(cfg, status="interrupted", errors=errors, result_ids=result_ids, message=str(exc))
        except Exception as exc:
            self.update(cfg, status="failed", errors=errors, result_ids=result_ids, message=_error(exc))

    def _study_cleanup(self, cfg, chat, identity, source, metadata, cleanup_id):
        if not cleanup_id:
            return self._prepared(cfg, chat, identity, source, metadata, None)
        cleanup = analysis_results.get(cfg, cleanup_id)
        if (not cleanup or cleanup["kind"] != "cleanup" or len(cleanup["sources"]) != 1
                or cleanup["sources"][0]["key"] != source["key"]):
            raise ValueError("所选整理稿版本已缺失或来源不符")
        return cleanup_id, {k: cleanup[k] for k in ("content", "groups")}


worker = AnalysisWorker()


def _generator(cfg, prefix="quality"):
    try:
        return make_generator(cfg, prefix)
    except ValueError as exc:
        label = "蒸馏模型" if prefix == "distill" else "文稿总结模型"
        raise HTTPException(400, f"{label}：{_error(exc)}") from None


@router.post("/enhance")
def enhance(body: Prompt):
    try:
        return {"prompt": enhance_prompt(_generator(load_config()), body.prompt)}
    except ValueError as exc:
        raise HTTPException(400, _error(exc)) from None


@router.post("/jobs", status_code=202)
def start_job(body: AnalysisJob):
    return worker.start(load_config(), body)


@router.get("/jobs")
def list_distillation_jobs(kind: Literal["methodology", "knowledge"],
                           limit: int = Query(30, ge=1, le=100),
                           before: int | None = Query(None, ge=1, le=2**53 - 1)):
    jobs, next_before = analysis_results.distillation_jobs(load_config(), kind, limit, before)
    return {"jobs": jobs, "next_before": next_before}


@router.get("/job")
def job_status():
    cfg = load_config()
    current, resumable = analysis_results.job_snapshots(cfg)
    if current:
        try:
            with project_lock(analysis_results.execution_lock_path(cfg)):
                if current["status"] == "running":
                    analysis_results.interrupt_abandoned(cfg)
                    current, resumable = analysis_results.job_snapshots(cfg)
        except StateBusyError:
            if current["status"] != "running":
                latest, available = analysis_results.job_snapshots(cfg)
                if latest:
                    current, resumable = latest, available
                if current["status"] != "running":
                    # A committed result may be visible before the worker releases its lock.
                    current = dict(current, status="running", settling=True)
                    resumable = [job for job in resumable if job["id"] != current["id"]]
    return {"job": current, "supports_cleanup": True, "supports_classification_focus": True, "evidence_protocol": QUOTE_PROTOCOL,
            "resumable": [{k: job[k] for k in ("id", "kind", "title", "status", "completed", "total")}
                          for job in resumable if job["kind"] != "summary"]}


@router.post("/jobs/{job_id}/resume", status_code=202)
def resume_job(job_id: str):
    return worker.start(load_config(), resume_id=job_id)


@router.post("/jobs/{job_id}/stop", status_code=202)
def stop_job(job_id: str):
    if not analysis_results.request_stop(load_config(), job_id):
        raise HTTPException(409, "没有正在运行的对应任务")
    return {"ok": True}


@router.get("/jobs/{job_id}")
def distillation_task_detail(job_id: str):
    job = analysis_results.distillation_job(load_config(), job_id)
    if job is None:
        raise HTTPException(404, "没有这项蒸馏任务")
    return job


@router.delete("/jobs/{job_id}")
def delete_distillation_task(job_id: str, delete_artifacts: bool = False):
    cfg = load_config()
    try:
        with project_lock(analysis_results.execution_lock_path(cfg)):
            analysis_results.interrupt_abandoned(cfg)
            deleted = analysis_results.delete_distillation_job(cfg, job_id, delete_artifacts)
    except StateBusyError as exc:
        raise HTTPException(409, str(exc)) from None
    if deleted is None:
        raise HTTPException(404, "没有这项蒸馏任务")
    return {"ok": True, **deleted}


@router.get("/jobs/{job_id}/artifact")
def download_distillation_artifact(job_id: str):
    artifact = analysis_results.read_artifact(load_config(), job_id)
    if artifact is None:
        raise HTTPException(404, "没有可下载的蒸馏产物")
    filename, data = artifact
    return Response(data, media_type="text/markdown",
                    headers={"Content-Disposition": f'attachment; filename="{filename}"'})


@router.get("/results")
def results():
    return {"results": analysis_results.list_results(load_config())}


@router.get("/results/{result_id}")
def result(result_id: str):
    cfg = load_config()
    item = analysis_results.get(cfg, result_id)
    if not item:
        raise HTTPException(404, "没有这份分析结果")
    if item.get("links"):
        research_catalog.annotate_sources(cfg, (item for link in item["links"] for item in link["evidence"]))
    return item


@router.get("/results/{result_id}/skill")
def result_skill(result_id: str):
    try:
        item = result(result_id)
        topics = (topic_outputs.skill_topics(load_config(), result_id)
                  if item.get("topic_view") and item["kind"] == "methodology" else None)
        return build_skill(item, topics=topics)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None


@router.get("/results/{result_id}/skill.zip")
def download_skill(result_id: str):
    skill = result_skill(result_id)
    return Response(skill_zip(skill), media_type="application/zip", headers={
        "Content-Disposition": f'attachment; filename="{skill["name"]}.zip"',
        "Cache-Control": "no-store",
    })


@router.post("/results/{result_id}/apply")
def apply(result_id: str, body: Question):
    item = result(result_id)
    if item["kind"] != "methodology":
        raise HTTPException(400, "请选择一份已保存的方法论")
    try:
        coverage = item.get("coverage", {})
        if coverage.get("applicable") is False:
            raise ValueError("该方法论缺少可用于问答的规则证据")
        is_research = "research" in item
        chat = _generator(load_config(), "distill")
        return {"answer": apply_method(research_generator(chat) if is_research else chat,
                                       coverage.get("apply_content", item["content"]), body.question, research=is_research)}
    except ValueError as exc:
        raise HTTPException(400, _error(exc)) from None
