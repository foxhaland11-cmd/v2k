"""抖音串行转写；复用识别和事务导出，恢复粒度为视频。"""
from __future__ import annotations

from datetime import datetime, timezone
from dataclasses import replace
import math
import threading
import time

from .douyin_access import DouyinAccess, DouyinBlocked
from .douyin_pending import load_pending, prepare_batch, restore_config, save_pending, summary, validate_batch
from .douyin_source import DouyinSourceError, fetch_source
from .exporter import (artifact_paths, artifacts_valid, has_pending_export, publish_article,
                       read_srt, recover_pending_export, to_plain_text, write_artifacts, _validate_segments)
from .pending import PendingStateError
from .pipeline import _stage, merge, redact
from .quality import QualityError, review_transcript
from .state import State
from .storage import project_lock
from .transcriber import Transcriber


def _publish(cfg, key, record, state):
    path = publish_article(cfg.output_dir, key, record,
        artifact_paths(cfg.transcript_dir, key)['md'].read_text(encoding='utf-8'),
        previous_path=record.get('publication_path'))
    state.mark(key, status='done', publication_path=path.relative_to(cfg.output_dir).as_posix(),
               publication_pending=False, needs_reprocess=False)


def process_one(cfg, target, state, transcriber, *, force=False, batch_id='', stop_event=None, on_event=None,
                source_fetcher=None, stopped_error=DouyinSourceError):
    key = target['id']
    stop = stop_event or threading.Event()
    timings, stage, previous, valid = {}, 'check', None, False

    def emit(event):
        if on_event:
            on_event(dict(event, platform=target['platform'], current_video=event.get('current_video', key)))

    def finish(status, reason='', requeue=False):
        event = {'type': 'item', 'bvid': key, 'id': key, 'status': status, 'reason': reason,
                 'stage': stage, 'timings': timings.copy(), 'requeue': requeue}
        emit(event)
        return event

    try:
        artifact_paths(cfg.transcript_dir, key)
        if has_pending_export(cfg.transcript_dir, key):
            recover_pending_export(cfg.transcript_dir, key, state=state)
        previous = state.get(key)
        valid = artifacts_valid(cfg.transcript_dir, key)
        if (previous and previous['status'] == 'done' and valid and not previous.get('needs_reprocess')
                and (not force or previous.get('batch_id') == batch_id)):
            stage = 'export'
            _publish(cfg, key, previous, state)
            return finish('skipped')
        if stop.is_set():
            raise stopped_error('已停止，当前视频保留待处理', category='stopped')
        if previous and previous['status'] == 'pending' and valid and not force and not previous.get('needs_reprocess'):
            record = dict(previous)
            segments = read_srt(artifact_paths(cfg.transcript_dir, key)['srt'])
        else:
            stage = 'source'
            with _stage(stage, key, timings, emit):
                metadata = (source_fetcher or fetch_source)(cfg, target, stop_event=stop, on_event=emit)
            if stop.is_set():
                raise stopped_error('已停止，完整音频缓存保留供下次使用', category='stopped')
            segments = metadata.get('segments')
            source = metadata.get('source') or 'audio'
            language = metadata.get('language') or ''
            if segments is None:
                stage = 'model'
                with _stage(stage, key, timings, emit):
                    _ = transcriber.model
                if stop.is_set():
                    raise stopped_error('已停止，完整音频缓存保留供下次使用', category='stopped')
                stage = 'transcribe'
                with _stage(stage, key, timings, emit,
                            message='本机识别中；停止将在当前识别安全结束后生效，已完成音频会保留'):
                    segments = transcriber.transcribe(metadata['audio_path'])
                source = 'asr:' + cfg.asr_model
                language = transcriber.detected_language or ''
            if stop.is_set():
                raise stopped_error('识别已安全结束并停止；当前视频未导出，完整音频可复用', category='stopped')
            record = dict(target, title=metadata.get('title') or key, up=metadata.get('up') or '',
                author_id=metadata.get('author_id'), published_at=metadata.get('published_at') or 0,
                duration=metadata['duration'], source=source, language=language,
                processed_at=datetime.now(timezone.utc).isoformat(), batch_id=batch_id,
                asr={'model':cfg.asr_model, 'device':cfg.device, 'compute_type':cfg.compute_type,
                     'language':cfg.language} if source.startswith('asr:') else {})
        segments = _validate_segments(segments)
        duration = record['duration']
        if any(segment.start >= duration or segment.end > duration + 2 for segment in segments):
            raise ValueError('文字时间轴超过完整媒体时长，已拒绝导出')
        # SRT 按毫秒取整，尾部修正须向下取整以保持在媒体范围内。
        end_limit = math.floor(duration * 1000) / 1000
        segments = _validate_segments(replace(segment, end=min(segment.end, end_limit))
                                      for segment in segments)
        quality = {'status':'disabled', 'reason':'未启用云端内容校验', 'model':'', 'summary':record.get('summary','')}
        if cfg.quality_enabled:
            stage = 'quality'
            with _stage(stage, key, timings, emit):
                try:
                    quality = review_transcript(cfg, record['title'], to_plain_text(segments))
                except QualityError as exc:
                    quality = {'status':'error', 'reason':redact(str(exc),cfg),
                               'model':cfg.quality_model, 'summary':getattr(exc,'summary','')}
        if stop.is_set():
            raise stopped_error('已停止，当前视频保留待处理', category='stopped')
        accepted = quality['status'] in ('match','disabled')
        record.update(status='done' if accepted else 'pending', quality=quality, summary=quality['summary'],
                      needs_reprocess=quality['status'] == 'mismatch', reason=quality['reason'], timings=timings)
        if not accepted and previous and previous['status'] == 'done' and valid:
            state.mark(key, needs_reprocess=True, last_failure={'stage':'quality','reason':quality['reason'],'quality':quality})
        else:
            stage = 'export'
            with _stage(stage, key, timings, emit):
                write_artifacts(segments, cfg.transcript_dir, key, state=state, record=record)
                if accepted:
                    _publish(cfg, key, state.get(key), state)
        return finish('success' if accepted else 'failed', '' if accepted else quality['reason'])
    except DouyinBlocked:
        raise
    except Exception as exc:
        if getattr(exc, 'category', None) == 'stopped':
            raise
        reason = redact(str(exc), cfg)
        current = state.get(key)
        if stage == 'export' and current and current['status'] == 'done' and artifacts_valid(cfg.transcript_dir,key):
            state.mark(key, publication_pending=True, last_failure={'reason':reason,'stage':stage})
        elif not has_pending_export(cfg.transcript_dir,key):
            if previous and previous['status'] == 'done' and valid:
                state.mark(key, last_failure={'reason':reason,'stage':stage})
            else:
                state.mark(key, **dict(target, status='failed', title=(previous or {}).get('title') or key,
                                     reason=reason, failed_stage=stage, timings=timings))
        return finish('failed', reason)


def run(cfg, targets=None, *, batch=None, force=False, resume=False, retry=False, record_id=None,
        stop_event=None, on_event=None, run_id=None, artifact_export=None):
    if resume and retry or (resume or retry) and (targets is not None or batch is not None):
        raise ValueError('抖音新批次、继续和失败重试必须分别执行')
    stop = stop_event or threading.Event()
    result = {'counts': {'success':0,'failed':0,'skipped':0,'scanned':0}, 'failed_items':[],
              'timings':{}, 'completed':0, 'stopped':False, 'paused':False, 'pause':None, 'message':''}

    def emit(event):
        if event['type'] == 'item':
            if artifact_export and event['status'] in {'success', 'skipped'}:
                try:
                    artifact_export(event['bvid'])
                except Exception as exc:
                    event.update(status='failed', stage='task_artifacts', reason=redact(str(exc), cfg))
            result['counts'][event['status']] += 1
            if event['status'] == 'failed':
                result['failed_items'].append({k:event[k] for k in ('id','bvid','reason','stage')})
            for name, seconds in event['timings'].items():
                result['timings'][name] = result['timings'].get(name,0) + seconds
        if on_event:
            on_event(dict(event, platform='douyin'))
            if event['type'] == 'item':
                on_event({'type':'progress','platform':'douyin','counts':result['counts'].copy(),
                          'failed_items':list(result['failed_items']),'timings':result['timings'].copy()})

    with project_lock(cfg.state_path):
        if resume or retry:
            batch = load_pending(cfg)
            if batch is None:
                raise ValueError('没有可恢复的抖音批次')
        elif batch is None:
            batch = prepare_batch(cfg, targets, force, record_id)
        else:
            validate_batch(batch)
            if load_pending(cfg) != batch:
                raise PendingStateError('抖音待办已变化，请刷新后继续')
        cfg = restore_config(cfg, batch)
        cfg.ensure_dirs()
        state = State(cfg.state_path)
        transcriber = Transcriber(model_size=cfg.asr_model, device=cfg.device, compute_type=cfg.compute_type,
            language=cfg.language, initial_prompt=cfg.initial_prompt, hf_endpoint=cfg.hf_endpoint,
            model_cache_dir=cfg.model_cache_dir, model_source=cfg.model_source)
        if not retry:
            kept = [key for key in batch['finished'] if key in batch['failed'] or
                    (state.done(key) and artifacts_valid(cfg.transcript_dir,key) and not state.get(key).get('publication_pending'))]
            if kept != batch['finished']:
                batch['finished'] = kept
                save_pending(cfg, batch)
        selected = [target for target in batch['targets'] if target['id'] in batch['failed']] if retry else [
            target for target in batch['targets'] if target['id'] not in batch['finished']]
        try:
            DouyinAccess(cfg.state_path,cfg.request_sleep).check_allowed()
            for target in selected:
                if stop.is_set():
                    result['stopped'] = True
                    break
                key = target['id']
                result['counts']['scanned'] += 1
                event = process_one(cfg,target,state,transcriber,force=batch['force'],
                                    batch_id=batch['batch_id'],stop_event=stop,on_event=emit)
                if key not in batch['finished']:
                    batch['finished'].append(key)
                if event['status'] == 'failed' and key not in batch['failed']:
                    batch['failed'].append(key)
                elif event['status'] != 'failed' and key in batch['failed']:
                    batch['failed'].remove(key)
                save_pending(cfg,batch)
        except DouyinBlocked as exc:
            result.update(paused=True,pause=exc.snapshot,message=redact(str(exc),cfg))
        except DouyinSourceError as exc:
            if exc.category != 'stopped':
                raise
            result.update(stopped=True,message=str(exc))
        result['stopped'] = result['stopped'] or stop.is_set()
        result['completed'] = sum(key.startswith('douyin_') for key in state.completed())
        result.update(summary(batch))
        result['pending_summary'] = summary(batch)
        if result['counts']['success'] or result['counts']['skipped']:
            with _stage('merge','',result['timings'],emit):
                merge(replace(cfg, out_dir=cfg.out_dir + '/douyin'),state,'douyin',
                      keys=[target['id'] for target in batch['targets']])
        return result
