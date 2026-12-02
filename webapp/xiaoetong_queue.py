"""小鹅通 冻结清单串行队列；一个原子文件保存历史和逐视频检查点。"""
from __future__ import annotations

import copy
import hashlib
import json
import math
import re
import threading
import time
from uuid import uuid4

from bili2text.config import Config
from bili2text.exporter import artifacts_valid, published_article_path
from bili2text.inputs import media_identity, reject_case_collision
from bili2text.state import State
from bili2text.storage import atomic_write, project_lock
from bili2text import xiaoetong_runner
from . import xiaoetong_collections, xiaoetong_tasks
from . import task_artifacts
from .schemas import ConfigIn, XiaoetongTaskIn, XiaoetongQueueIn
from .task_records import TaskRecordError, restore_config
from bili2text.xiaoetong_collection import validate_snapshot

_MAX_BYTES = 16 * 1024 * 1024
_MAX_RECORDS = 500
_BATCH = 100
_SUCCESS = {'success', 'skipped'}
_UNFINISHED = {'saved', 'running', 'pending', 'failed', 'stopped', 'error'}
_STATUSES = _UNFINISHED | {'done', 'abandoned'}


def _path(cfg):
    return cfg.state_path.with_name('task-records.xiaoetong-queues.json')


def _id(value):
    return isinstance(value, str) and re.fullmatch('[0-9a-f]{32}', value) is not None


def _excluded(source, selected):
    by_id = {row['id']: row for row in source['items']}
    observed, selected = set(source['order']), set(selected)
    order = source['order'] + [row['id'] for row in source['items'] if row['id'] not in observed]
    return [dict(id=key, title=by_id[key]['title'], classification=by_id[key]['classification'],
                 reason='not_observed' if key not in observed else
                        'not_selected' if by_id[key]['classification'] == 'ended_replay_candidate' else by_id[key]['classification'])
            for key in order if key not in selected]


def _validate_scope(record):
    source = record['source_snapshot']
    if type(record['listing_complete']) is not bool:
        raise ValueError
    if record['scope'] == 'manual':
        if (source is not None or record['collection_id'] is not None or record['listing_complete']
                or record['excluded_items'] != [] or record['excluded_count'] != 0
                or record['source_total'] != len(record['items'])):
            raise ValueError
        return
    if record['scope'] != 'selection' or not _id(record['collection_id']):
        raise ValueError
    validate_snapshot(source)
    if record['listing_complete'] != source['listing_complete'] or record['source_total'] != len(source['items']):
        raise ValueError
    by_id = {row['id']: row for row in source['items']}
    selected = []
    for row in record['items']:
        key = row['video_id']
        if key not in source['order']:
            raise ValueError
        candidate = by_id[key]
        if (candidate['classification'] != 'ended_replay_candidate' or row['source_url'] != candidate['source_url']
                or row['title'] != candidate['title']):
            raise ValueError
        selected.append(key)
    if record['excluded_items'] != _excluded(source, selected) or record['excluded_count'] != len(record['excluded_items']):
        raise ValueError


def _validate(record):
    if not isinstance(record, dict) or set(record) != {
            'id','collection_id','source_snapshot','scope','listing_complete','excluded_items','title','source_total','excluded_count','config','run_options',
            'items','created_at','updated_at','status','run_id','message'}:
        raise ValueError
    if not _id(record['id']) or record['collection_id'] is not None and not _id(record['collection_id']) or record['status'] not in _STATUSES:
        raise ValueError
    if not isinstance(record['run_id'], str) or (record['run_id'] and not _id(record['run_id'])):
        raise ValueError
    if (record['status'] == 'saved' and record['run_id'] or record['status'] not in {'saved', 'abandoned'} and not record['run_id']):
        raise ValueError
    for key in ('created_at', 'updated_at'):
        if type(record[key]) not in (int,float) or not math.isfinite(record[key]) or not 0 < record[key] < 10**12:
            raise ValueError
    if record['updated_at'] < record['created_at']:
        raise ValueError
    if any(not isinstance(record[k],str) or len(record[k])>4096 for k in ('title','message')):
        raise ValueError
    if not isinstance(record['config'],dict) or set(record['config']) != xiaoetong_tasks._CONFIG:
        raise ValueError
    Config(**record['config']); ConfigIn.model_validate(record['config'], strict=True)
    if any(not isinstance(record['config'][k],str) or len(record['config'][k])>4096 for k in ('initial_prompt','hf_endpoint')):
        raise ValueError
    items=record['items']
    if not isinstance(items,list) or not 1<=len(items)<=5000:
        raise ValueError
    options=record['run_options']
    if isinstance(options, dict):
        options.setdefault('artifact_dir', '')
    if not isinstance(options,dict) or set(options)!=xiaoetong_tasks._OPTIONS:
        raise ValueError
    checked=XiaoetongTaskIn.model_validate(dict(url=items[0]['source_url'],**options),strict=True)
    if checked.model_dump(exclude={'url'}) != options:
        raise ValueError
    if (options['model'] and options['model']!=record['config']['asr_model'] or options['language'] and options['language']!=record['config']['language']
            or record['config']['prefer_subtitle'] is not False):
        raise ValueError
    if (type(record['source_total']) is not int or type(record['excluded_count']) is not int
            or not 0<=record['excluded_count']<record['source_total']<=5000
            or record['source_total']!=len(items)+record['excluded_count']):
        raise ValueError
    seen=set()
    for row in items:
        if not isinstance(row,dict) or set(row)!={'id','platform','video_id','source_url','title','status','reason','stage','repair'}:
            raise ValueError
        target=media_identity(row['id'])
        if target['platform']!='xiaoetong' or any(row[k]!=v for k,v in target.items()) or row['id'] in seen:
            raise ValueError
        reject_case_collision(row['id'],seen);seen.add(row['id'])
        if type(row['repair']) is not bool or row['status'] not in {'pending','success','skipped','failed'} or any(not isinstance(row[k],str) or len(row[k])>4096 for k in ('title','reason','stage')):
            raise ValueError
    _validate_scope(record)
    if record['status']=='done' and any(row['status'] not in _SUCCESS for row in items):
        raise ValueError
    if record['status']=='failed' and not any(row['status']=='failed' for row in items):
        raise ValueError
    return record


def _validate_data(data):
    if not isinstance(data,dict) or set(data)!={'version','records'} or type(data['version']) is not int or data['version']!=1 or not isinstance(data['records'],list) or len(data['records'])>_MAX_RECORDS:
        raise ValueError
    seen=set()
    for record in data['records']:
        _validate(record)
        if record['id'] in seen:raise ValueError
        seen.add(record['id'])
    if sum(record['status'] in _UNFINISHED for record in data['records'])>1:
        raise ValueError
    return data


def load(cfg):
    path=_path(cfg);backup=path.with_suffix('.backup.json')
    try:
        if path.is_symlink() or backup.is_symlink():raise ValueError
        if not path.exists():
            if backup.exists():raise ValueError
            return {'version':1,'records':[]}
        if path.stat().st_size>_MAX_BYTES:raise ValueError
        return _validate_data(json.loads(path.read_text('utf-8'),object_pairs_hook=xiaoetong_tasks._object))
    except (ValueError,TypeError,KeyError,AttributeError,OSError,OverflowError):
        raise TaskRecordError('小鹅通队列记录损坏或不可读，已停止覆盖；请核对 task-records.xiaoetong-queues.json 及备份') from None


def _write(cfg,data):
    _validate_data(data)
    payload=json.dumps(data,ensure_ascii=False,allow_nan=False)
    if len(payload.encode('utf-8'))>_MAX_BYTES:
        raise TaskRecordError('小鹅通队列历史已达容量上限，原记录保留')
    path=_path(cfg)
    if path.exists():atomic_write(path.with_suffix('.backup.json'),path.read_bytes())
    atomic_write(path,payload)


def get(cfg,queue_id):
    for record in load(cfg)['records']:
        if record['id']==queue_id:return copy.deepcopy(record)
    raise TaskRecordError('没有这个小鹅通队列，请刷新历史')


def _put(cfg,record):
    with project_lock(cfg.state_path):
        data=load(cfg)
        for index,old in enumerate(data['records']):
            if old['id']==record['id']:
                if old['run_id']!=record['run_id'] or old['status']!='running':
                    raise TaskRecordError('小鹅通队列运行归属已变化，原记录保留')
                if (any(old[key] != record[key] for key in ('collection_id','source_snapshot','scope','listing_complete',
                        'excluded_items','excluded_count','source_total','title','config','run_options','created_at'))
                        or [{key:row[key] for key in ('id','platform','video_id','source_url','title')} for row in old['items']]
                        != [{key:row[key] for key in ('id','platform','video_id','source_url','title')} for row in record['items']]):
                    raise TaskRecordError('不能改写队列冻结目标或设置，原记录保留')
                record['updated_at']=time.time();data['records'][index]=copy.deepcopy(record)
                _write(cfg,data);return
        raise TaskRecordError('小鹅通队列记录不存在')


def _valid(cfg,item,state):
    row=state.get(item['id']) or {}
    try:
        return bool(row.get('status')=='done' and not row.get('needs_reprocess') and not row.get('publication_pending')
                    and artifacts_valid(cfg.transcript_dir,item['id'])
                    and published_article_path(cfg.output_dir,item['id'],row.get('publication_path')))
    except (ValueError, OSError):
        return False



def _damaged(cfg,record):
    selected=[row for row in record['items'] if row['status'] in _SUCCESS]
    if not selected:return set()
    restored=restore_config(cfg,record)
    state=State(restored.state_path).completed()
    return {row['id'] for row in selected if not _valid(restored,row,state)}


def view(cfg,record,active_id=None,*,summary=False):
    result=copy.deepcopy(record)
    damaged=set() if record['status']=='running' and record['id']==active_id else _damaged(cfg,record)
    for row in result['items']:
        if row['id'] in damaged:
            row.update(status='pending',repair=True,reason='成品缺失或损坏，待修复',stage='check')
        elif row['status'] in _SUCCESS:
            row['repair']=False
    statuses=[('pending' if row['id'] in damaged else row['status']) for row in record['items']]
    total=len(statuses);pending=statuses.count('pending');failed=statuses.count('failed')
    if result['status']=='running' and result['id']!=active_id:result['status']='interrupted'
    if result['status']=='done' and damaged:result['status']='incomplete'
    remaining=next((i for i,s in enumerate(statuses) if s not in _SUCCESS),total-1)
    result.update(total=total,processed=total-pending-failed,pending_count=pending,failed_count=failed,
                  repair_count=len(damaged),success_count=statuses.count('success'),skipped_count=statuses.count('skipped'),
                  batch_index=remaining//_BATCH+1,batch_total=(total+_BATCH-1)//_BATCH,
                  resumable=result['status']!='running' and not failed and bool(pending or result['status']!='done'),
                  retryable=result['status']!='running' and bool(failed),has_unfinished=record['status'] in _UNFINISHED,
                  abandonable=result['status'] not in {'running','done','incomplete','abandoned'},
                  url=record['source_snapshot']['source']['url'] if record['source_snapshot'] else '')
    if summary:
        for key in ('items','config','source_snapshot','excluded_items'): result.pop(key)
    return result


def listing(cfg,active_id=None):
    return [view(cfg,r,active_id,summary=True) for r in sorted(load(cfg)['records'],key=lambda row:row['updated_at'],reverse=True)]


def has_unfinished(cfg,exclude_id=None):
    return any(r['status'] in _UNFINISHED and r['id']!=exclude_id for r in load(cfg)['records'])


def create(cfg, options):
    checked = XiaoetongQueueIn.model_validate(options, strict=True)
    with project_lock(cfg.state_path):
        data = load(cfg)
        if any(row['status'] in _UNFINISHED for row in data['records']):
            raise TaskRecordError('已有未结束的小鹅通队列，请先继续、仅重试失败项，或结束并保留记录')
        if len(data['records']) >= _MAX_RECORDS:
            raise TaskRecordError('小鹅通队列历史已达 500 条上限，旧记录保留')
        targets, excluded, source = [], [], None
        if checked.collection_id:
            saved = xiaoetong_collections.get(cfg, checked.collection_id)
            source = xiaoetong_collections.payload(saved)
            by_id = {row['id']: row for row in source['items']}
            for key in checked.selected_ids:
                if key not in source['order'] or by_id[key]['classification'] != 'ended_replay_candidate':
                    raise TaskRecordError('只能选择本轮目录中已结束回放候选；未知、不支持和本轮未见项不可加入')
                candidate = by_id[key]
                targets.append(dict(xiaoetong_tasks.parse_target(candidate['source_url']), title=candidate['title']))
            excluded = _excluded(source, checked.selected_ids)
        else:
            seen = set()
            for url in checked.urls:
                target = xiaoetong_tasks.parse_target(url)
                reject_case_collision(target['id'], seen)
                if target['id'] not in seen:
                    seen.add(target['id'])
                    targets.append(dict(target, title=target['video_id']))
        checked.artifact_dir = task_artifacts.validate_dir(cfg, checked.artifact_dir)
        frozen = copy.deepcopy(cfg)
        if checked.model: frozen.asr_model = checked.model
        if checked.language: frozen.language = checked.language
        frozen.prefer_subtitle = False
        frozen.__post_init__()
        now = time.time()
        record = dict(id=uuid4().hex, collection_id=checked.collection_id, source_snapshot=source,
                      scope='selection' if source else 'manual', listing_complete=source['listing_complete'] if source else False,
                      title=source['title'] if source else '手动选择课时', source_total=len(source['items']) if source else len(targets),
                      excluded_items=excluded, excluded_count=len(excluded),
                      config={key:getattr(frozen,key) for key in xiaoetong_tasks._CONFIG},
                      run_options=checked.model_dump(include=xiaoetong_tasks._OPTIONS),
                      items=[dict(target,status='pending',reason='',stage='',repair=False) for target in targets],
                      created_at=now,updated_at=now,status='saved',run_id='',message='本次选定课时已冻结，逐课取源时验证完整观看权限')
        data['records'].append(record)
        _write(cfg,data)
        return copy.deepcopy(record)



def abandon(cfg,queue_id):
    with project_lock(cfg.state_path):
        data=load(cfg)
        record=next((r for r in data['records'] if r['id']==queue_id),None)
        if record is None:raise TaskRecordError('没有这个小鹅通队列')
        if record['status']=='done':raise TaskRecordError('已完成队列无需结束，原记录保留')
        if record['status']!='abandoned':
            record.update(status='abandoned',updated_at=time.time(),message='已结束，可恢复')
            _write(cfg,data)
        return copy.deepcopy(record)


def begin(cfg,queue_id,run_id,*,retry=False,browser=None):
    with project_lock(cfg.state_path):
        if not _id(run_id) or type(retry) is not bool:raise ValueError('队列运行参数无效')
        if has_unfinished(cfg,exclude_id=queue_id):raise TaskRecordError('另一个 小鹅通队列尚未结束，请先继续、仅重试失败项，或结束并保留记录')
        data=load(cfg);record=next((r for r in data['records'] if r['id']==queue_id),None)
        if record is None:raise TaskRecordError('没有这个小鹅通队列')
        failed=any(row['status']=='failed' for row in record['items'])
        if retry and not failed:raise TaskRecordError('队列没有失败项')
        if not retry and failed:raise TaskRecordError('队列仍有失败项，请先仅重试失败项，再继续未处理视频')
        damaged=_damaged(cfg,record)
        if record['status']=='done' and not damaged:raise TaskRecordError('该队列成品完整；如需重新转写，请从清单新建队列')
        for row in record['items']:
            if row['id'] in damaged:row.update(status='pending',reason='repair',stage='check',repair=True)
        if browser is not None:
            checked=XiaoetongTaskIn.model_validate(dict(url=record['items'][0]['source_url'],**dict(record['run_options'],browser=browser)),strict=True)
            record['run_options']['browser']=checked.browser
        record.update(status='running',run_id=run_id,updated_at=time.time(),message='正在重试失败项' if retry else '正在串行转写')
        _write(cfg,data);return copy.deepcopy(record)


def run_queue(cfg,queue_id,run_id,*,retry=False,stop_event=None,on_event=None):
    stop=stop_event or threading.Event()
    with project_lock(cfg.state_path):
        record=get(cfg,queue_id)
        if record['status']!='running' or record['run_id']!=run_id:raise TaskRecordError('队列尚未正确启动')
        run_cfg=restore_config(cfg,record);run_cfg.ensure_dirs()
        model=xiaoetong_runner.Transcriber(model_size=run_cfg.asr_model,device=run_cfg.device,compute_type=run_cfg.compute_type,
            language=run_cfg.language,initial_prompt=run_cfg.initial_prompt,hf_endpoint=run_cfg.hf_endpoint,
            model_cache_dir=run_cfg.model_cache_dir,model_source=run_cfg.model_source)
        selected=[i for i,row in enumerate(record['items']) if row['status']==('failed' if retry else 'pending')]
        def emit():
            if on_event:on_event({'type':'queue','platform':'xiaoetong','xiaoetong_queue':view(cfg,record,queue_id,summary=True)})
        emit()
        halted=False
        for offset in range(0,len(selected),_BATCH):
            for index in selected[offset:offset+_BATCH]:
                if stop.is_set():halted=True;break
                row=record['items'][index]
                transaction=hashlib.sha256((record['id']+row['id']).encode()).hexdigest()[:32]
                try:
                    result=xiaoetong_runner.run_one(run_cfg,media_identity(row['id']),force=record['run_options']['force'] and not row['repair'],
                        task_id=transaction,transcriber=model,stop_event=stop,on_event=on_event,
                        browser=record['run_options']['browser'],login_help=True)
                except Exception:
                    result={'status':'failed','reason':'视频处理异常，已停止队列；请检查配置或本地文件后重试','stage':'execute'}
                if result.get('stopped') or result.get('status')=='stopped':halted=True;break
                status=result.get('status')
                if status not in _SUCCESS|{'failed'}:raise TaskRecordError('视频执行结果无效，已保存的队列保持不变')
                if status in _SUCCESS and not _valid(run_cfg,row,State(run_cfg.state_path)):
                    status='failed';result=dict(reason='成品或发布结果未完整落盘，请重试该视频',stage='export')
                if status in _SUCCESS and record['run_options'].get('artifact_dir'):
                    try:
                        task_artifacts.export_media(run_cfg, record['run_options']['artifact_dir'], record['id'], row['id'])
                    except (ValueError, OSError) as exc:
                        status = 'failed'
                        result = dict(reason=str(exc), stage='export')
                row.update(status=status,reason=result.get('reason',''),stage=result.get('stage',''))
                _put(cfg,record);emit()
                if status=='failed':halted=True;break
            if halted:break
        damaged=_damaged(cfg,record)
        for row in record['items']:
            if row['id'] in damaged:row.update(status='pending',reason='repair',stage='check',repair=True)
        failed=any(row['status']=='failed' for row in record['items']);pending=any(row['status']=='pending' for row in record['items'])
        record['status']='failed' if failed else 'stopped' if stop.is_set() or halted else 'pending' if pending else 'done'
        record['message']=('出现失败，队列已停止；请仅重试失败项' if failed else '队列已停止，完整媒体与成品保留' if record['status']=='stopped'
                           else '本轮失败项已处理；请手动继续剩余视频或修复缺件' if pending else '队列本次选定课时成品已完整（不代表整套课程）')
        _put(cfg,record);emit();return copy.deepcopy(record)


def delete(cfg, queue_id, delete_artifacts):
    with project_lock(cfg.state_path):
        data = load(cfg)
        record = next((r for r in data['records'] if r['id'] == queue_id), None)
        if record is None:
            raise TaskRecordError('没有这个队列')
        removed = task_artifacts.cleanup(restore_config(cfg, record), queue_id, delete_artifacts)
        data['records'].remove(record)
        _write(cfg, data)
        return {'ok': True, 'removed_artifacts': removed}
