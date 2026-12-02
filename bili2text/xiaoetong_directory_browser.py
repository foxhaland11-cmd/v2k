"""Observe the verified flat column in an owned BrowserSkill session."""
from __future__ import annotations

import copy
import json
import time
from urllib.parse import parse_qs

from . import xiaoetong_browser as b
from . import xiaoetong_collection as c

ENDPOINT = '/xe.course.business_go.column.items.get/2.0.0'
SECONDS = 240


def _object(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise b.BrowserError('duplicate_json_key')
        value[key] = item
    return value


def _capture(value, session, run, tab, source):
    capture = value.get('run', {})
    output = value.get('output', {})
    if (value.get('session_id') != session or capture.get('session_id') != session
            or capture.get('id') != run or capture.get('tab_id') != tab
            or capture.get('url') != source['url'] or capture.get('dropped_requests') != 0
            or capture.get('storage', {}).get('dropped', 0) != 0 or capture.get('active_rules') != 0
            or output.get('truncated') is not False or output.get('omitted') != []):
        raise b.BrowserError('directory_capture_incomplete')


def _body(value, field):
    body = value.get(field, {})
    text = body.get('text')
    if (body.get('state') != 'available' or not isinstance(text, str) or len(text) > 16384
            or body.get('offset') != 0 or body.get('chars') != len(text)
            or body.get('next_offset') is not None or body.get('redacted') is not False):
        raise b.BrowserError('directory_body_incomplete')
    return text


def _response(request, response, session, run, tab, source, frame, loader, index):
    for value in (request, response):
        _capture(value, session, run, tab, source)
        req = value.get('request', {})
        if (req.get('run_id') != run or req.get('truncated') is not False
                or req.get('integrity', {}).get('url') != 'complete'
                or req.get('integrity', {}).get('metadata') != 'complete'
                or req.get('url') != 'https://' + source['shop_id'] + '.h5.xiaoeknow.com' + ENDPOINT
                or req.get('method') != 'POST' or req.get('resource_type') != 'XHR'
                or req.get('state') != 'complete' or type(req.get('status')) is not int or req['status'] != 200
                or req.get('intervention') or req.get('replay_from')
                or req.get('frame_id') != frame or not isinstance(req.get('loader_id'), str)
                or not req['loader_id'] or loader and req['loader_id'] != loader):
            raise b.BrowserError('directory_response_mismatch')
    req, res = request['request'], response['request']
    if any(req.get(key) != res.get(key) for key in
           ('id', 'run_id', 'sequence', 'started_at', 'finished_at', 'frame_id', 'loader_id')):
        raise b.BrowserError('directory_response_mismatch')
    form = parse_qs(_body(req, 'request_body'), keep_blank_values=True, strict_parsing=True, max_num_fields=10)
    if form != {'bizData[column_id]': [source['column_id']], 'bizData[page_index]': [str(index)],
                'bizData[page_size]': ['8'], 'bizData[sort]': ['desc']}:
        raise b.BrowserError('directory_page_sequence')
    payload = json.loads(_body(res, 'response_body'), object_pairs_hook=_object)
    if not isinstance(payload, dict) or type(payload.get('code')) is not int or payload['code'] != 0:
        raise b.BrowserError('directory_access_denied')
    data = payload.get('data')
    if not isinstance(data, dict) or set(data) != {'list', 'total'}:
        raise b.BrowserError('unsupported_directory_structure')
    return data, req['loader_id']


def _dom(value, tab, source, title=''):
    if (value.get('tab_id') != tab or value.get('page_url') != source['url']
            or value.get('frame_url') != source['url'] or value.get('scope') != 'current_dom'
            or value.get('truncated') is not False or not isinstance(value.get('frame_id'), str)
            or not value['frame_id'] or not isinstance(value.get('title'), str)
            or title and value['title'] != title or not isinstance(value.get('items'), list)):
        raise b.BrowserError('directory_page_mismatch')
    titles, refs = [], set()
    for item in value['items']:
        ref = item.get('ref', '')
        fields = item.get('values', {})
        if (item.get('redacted') != [] or set(fields) != {'text'} or not isinstance(fields['text'], str)
                or not ref.startswith('@e') or not ref[2:].isdigit() or ref in refs):
            raise b.BrowserError('directory_dom_incomplete')
        refs.add(ref)
        titles.append(fields['text'].strip())
    return titles


def collect(source, browser, result, stop, on_checkpoint):
    """Save each observed page before issuing the next native scroll."""
    if not callable(on_checkpoint):
        raise ValueError('目录采集必须提供保存回调')
    b.identifier(browser)
    result = copy.deepcopy(result)
    deadline = time.monotonic() + SECONDS
    session, recording, failed, saved_error = None, False, False, False
    completed = False
    command = lambda args: b._command(args, deadline, stop)

    def save():
        nonlocal saved_error
        try:
            on_checkpoint(copy.deepcopy(result))
        except BaseException:
            saved_error = True
            raise

    try:
        save()
        if stop.is_set():
            raise b.BrowserError('stopped')
        status = command(['status'])
        if (status.get('protocol_version') != '1.9'
                or not any(row.get('instance_id') == browser and row.get('extension_protocol_version') == '1.9'
                           and row.get('unresponsive') is False and row.get('version_skew') is False
                           for row in status.get('browsers', []))):
            raise b.BrowserError('directory_browser_unavailable')
        # Retain the ownership receipt even if stop is requested during creation.
        started = b._command(['session', 'start', '--browser', browser, '--no-focus', '--name', '小鹅通目录采集'], deadline)
        session = b.identifier(started.get('session_id'))
        window = started.get('agent_window_id')
        if started.get('browser_instance_id') != browser or type(window) is not int or window <= 0:
            raise b.BrowserError('session_browser_mismatch')
        args = ['--session', session]
        debug = command(['debug', 'start', *args, '--name', 'column-directory'])
        run, tab = debug['run']['id'], debug['run']['tab_id']
        recording = True
        if command(['navigate', source['url'], *args]).get('tab_id') != tab:
            raise b.BrowserError('navigation_tab_mismatch')
        seen, loader, frame, baseline, movement = set(), '', '', None, 0
        expected_titles = []

        def observe():
            nonlocal baseline
            raw = command(['cooperate', 'sync', *args, '--settle'])
            observed = b.receipt(raw, baseline)
            if observed['tab_id'] != tab or observed['title'] != result['title']:
                raise b.BrowserError('directory_page_mismatch')
            tabs = command(['tab', 'list', '--scope', 'agent', *args]).get('tabs')
            if not isinstance(tabs, list) or len(tabs) != 1:
                raise b.BrowserError('directory_page_mismatch')
            page = tabs[0]
            if (page.get('tab_id') != tab or page.get('window_id') != window or page.get('scope') != 'agent'
                    or page.get('active') is not True or page.get('url') != source['url']
                    or page.get('title') != result['title']):
                raise b.BrowserError('directory_page_mismatch')
            if observed['kind'] == 'baseline':
                baseline = dict(observed, text=raw['observation']['text'])
            return observed, baseline['text']

        while True:
            if stop.is_set():
                raise b.BrowserError('stopped')
            listing = command(['debug', 'requests', *args, '--url', ENDPOINT, '--limit', '100', '--budget', '262144'])
            _capture(listing, session, run, tab, source)
            records = b._records(listing, run, tab)
            if len(records) > c.MAX_PAGES or len({row.get('id') for row in records}) != len(records):
                raise b.BrowserError('directory_request_limit')
            unseen = [row for row in records if row.get('id') not in seen]
            if len(unseen) > 1:
                raise b.BrowserError('directory_uncheckpointed_pages')
            dom = command(['read', *args, '--selector', '.content-title', '--max-nodes', '1000'])
            titles = _dom(dom, tab, source, result['title'] if result['pages'] else '')
            if frame and dom['frame_id'] != frame:
                raise b.BrowserError('directory_document_changed')
            if unseen:
                req = unseen[0]
                if req.get('state') == 'pending':
                    if stop.wait(.25):
                        raise b.BrowserError('stopped')
                    continue
                if req.get('state') != 'complete':
                    raise b.BrowserError('directory_request_failed')
                request = command(['debug', 'request', req['id'], *args, '--part', 'request', '--max-chars', '16384', '--budget', '262144'])
                response = command(['debug', 'request', req['id'], *args, '--part', 'response', '--max-chars', '16384', '--budget', '262144'])
                if any(value.get('request', {}).get('id') != req['id'] for value in (request, response)):
                    raise b.BrowserError('directory_response_mismatch')
                data, new_loader = _response(request, response, session, run, tab, source, dom['frame_id'], loader, result['pages'] + 1)
                next_result = c.merge_page(result, data['list'], result['pages'] + 1, data['total'], dom['title'])
                by_id = {row['id']: row for row in next_result['items']}
                next_titles = [by_id[identifier]['title'] for identifier in next_result['order']]
                if titles != next_titles:
                    # Network completion precedes Vue rendering; no next-page input during this wait.
                    if titles == expected_titles and stop.wait(.25) is False:
                        continue
                    raise b.BrowserError('directory_dom_order_mismatch')
                frame, loader = dom['frame_id'], new_loader
                result, expected_titles = next_result, next_titles
                seen.add(req['id'])
                movement = 0
                save()
                continue
            if not result['pages']:
                if stop.wait(.25):
                    raise b.BrowserError('stopped')
                continue
            if titles != expected_titles:
                raise b.BrowserError('directory_dom_order_mismatch')
            observed, text = observe()
            if any(line.strip() == 'StaticText "没有更多了"' for line in text.splitlines()):
                candidate = c.finish(result, True, titles)
                completed = candidate['listing_complete']
                if not completed:
                    raise b.BrowserError('directory_incomplete_end')
                break
            if result['pages'] >= c.MAX_PAGES or movement >= 8:
                raise b.BrowserError('directory_scan_limit')
            if '"加载中..."' in text:
                if stop.wait(.25):
                    raise b.BrowserError('stopped')
                continue
            if movement == 0 and dom['items']:
                # The first sync establishes its ref map; read the target in that map.
                target_dom = command(['read', *args, '--selector', '.content-title', '--max-nodes', '1000'])
                if _dom(target_dom, tab, source, result['title']) != titles or target_dom['frame_id'] != frame:
                    raise b.BrowserError('directory_document_changed')
                last = target_dom['items'][-1]
                condition = json.dumps([{'target': last['ref'], 'field': 'text', 'equals': last['values']['text']}], ensure_ascii=False)
                moved = command(['scroll-to', last['ref'], *args, '--context', observed['context'], '--expect', condition])
            else:
                moved = command(['wheel', '--delta-y', '650', *args, '--context', observed['context'], '--observation', observed['observation']])
            if moved.get('tab_id') != tab:
                raise b.BrowserError('directory_scroll_mismatch')
            movement += 1
            if stop.wait(.5):
                raise b.BrowserError('stopped')
    except Exception as exc:
        failed = True
        if saved_error:
            raise
        code = str(exc) if isinstance(exc, b.BrowserError) else 'directory_evidence_invalid'
        result.update(listing_complete=False, stopped=code == 'stopped', termination=code,
                      message='已停止采集，已保存条目保留。' if code == 'stopped' else
                      '本轮目录未完整，已保存条目保留；请检查登录与目录页面后手动继续。')
    finally:
        cleanup_failed = False
        if session:
            idle = True
            if failed:
                try:
                    value = b._command(['debug', 'wait', '--session', session, '--wait-ms', '10000'], time.monotonic() + 12)
                    activity = value.get('activity', {})
                    idle = (value.get('session_id') == session and activity.get('state') == 'idle'
                            and activity.get('wait_complete') is True and activity.get('wait_timed_out') is False)
                except Exception:
                    idle = False
            cleanup_failed = not idle
            if idle:
                try:
                    if recording:
                        b._command(['debug', 'stop', '--session', session], time.monotonic() + 20)
                    cleaned = b._command(['session', 'stop', session], time.monotonic() + 20)
                    cleanup_failed = bool(cleaned.get('failed') or cleaned.get('return_failures') or cleaned.get('stopped') != [session])
                except Exception:
                    cleanup_failed = True
        if cleanup_failed:
            if saved_error:
                raise b.BrowserError('session_cleanup_failed') from None
            result.update(listing_complete=False, stopped=False, termination='session_cleanup_failed',
                          message='目录任务清理未确认，已保存条目保留；请检查本次浏览器窗口。')
        elif not saved_error and stop.is_set():
            result.update(listing_complete=False, stopped=True, termination='stopped', message='已停止采集，已保存条目保留。')
        elif completed:
            result = c.finish(result, True, expected_titles)
    return result
