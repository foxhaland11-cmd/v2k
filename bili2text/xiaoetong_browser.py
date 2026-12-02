"""BrowserSkill observations shared by Xiaoetong probes and the single-lesson source."""
from __future__ import annotations

import json
import re
import os
from pathlib import Path
import subprocess
import time
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

from .inputs import _canonical
from .network import _url_parts

BSK = Path.home() / '.local' / 'bin' / 'bsk.exe'
VIDEO = 'Array.from(document.querySelectorAll("video"),v=>({duration:v.duration,readyState:v.readyState,error:v.error!==null,paused:v.paused}))'

class BrowserError(ValueError):
    pass


def identifier(value):
    if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,79}', value):
        raise BrowserError('invalid_browser_or_session_id')
    return value


def receipt(sync, previous=None):
    if not isinstance(sync, dict) or not isinstance(sync.get('state'), dict):
        raise BrowserError('invalid_bsk_observation')
    if sync['state'].get('mode') != 'ready' or sync['state'].get('editing') is not False:
        raise BrowserError('human_control_not_ready')
    context, observed, tab = sync.get('context_id'), sync.get('observation_id'), sync.get('tab_id')
    if (not isinstance(context, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,80}', context)
            or not isinstance(observed, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,80}', observed)
            or type(tab) is not int or tab <= 0):
        raise BrowserError('invalid_bsk_observation')
    if sync.get('kind') == 'unchanged':
        if (not isinstance(previous, dict) or previous.get('kind') != 'baseline'
                or type(sync.get('changes')) is not list or sync['changes'] != []
                or context != previous.get('context') or sync.get('previous_context_id') != context
                or type(previous.get('tab_id')) is not int or tab != previous['tab_id']
                or not isinstance(previous.get('title'), str) or not previous['title']
                or observed == previous.get('observation') or sync.get('observation') is not None
                or sync.get('observation_origin') is not None):
            raise BrowserError('invalid_unchanged_observation')
        return {'kind': 'unchanged', 'context': context, 'observation': observed,
                'tab_id': tab, 'title': previous['title']}
    observation = sync.get('observation')
    if (sync.get('kind') != 'baseline' or not isinstance(observation, dict)
            or observation.get('truncated') is not False or not isinstance(observation.get('text'), str)):
        raise BrowserError('incomplete_bsk_observation')
    if observation.get('tab_id') != tab:
        raise BrowserError('invalid_bsk_observation')
    titles = re.findall(r'^\s*RootWebArea ("(?:[^"\\]|\\.)*")\s*$', observation['text'], re.MULTILINE)
    if len(titles) != 1:
        raise BrowserError('ambiguous_page_title')
    try:
        title = json.loads(titles[0])
    except ValueError:
        raise BrowserError('invalid_page_title') from None
    return {'kind': 'baseline', 'context': context, 'observation': observed, 'tab_id': tab, 'title': title}


def _command(args, deadline, stop=None):
    if stop is not None and stop.is_set():
        raise BrowserError('stopped')
    remaining = min(20, deadline - time.monotonic())
    if remaining <= 0:
        raise BrowserError('browser_timeout')
    environment = dict(os.environ, BSK_AUTO_START='0')
    environment['BSK_HOME'] = os.environ.get('BSK_HOME') or str(Path.home() / '.bsk')
    try:
        with subprocess.Popen([str(BSK), *args, '--json'], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                env=environment, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0)) as process:
            until = time.monotonic() + remaining
            while True:
                # Killing the CLI does not cancel its browser RPC; retain the receipt before stopping.
                if time.monotonic() >= until:
                    process.kill()
                    process.communicate()
                    raise BrowserError('bsk_command_timeout')
                try:
                    output, _ = process.communicate(timeout=min(.1, max(.001, until - time.monotonic())))
                    break
                except subprocess.TimeoutExpired:
                    pass
            if process.returncode or not output or len(output) > 2 * 1024**2:
                if process.returncode and output and len(output) <= 2 * 1024**2:
                    try:
                        error = json.loads(output)
                    except (ValueError, UnicodeError):
                        error = None
                    data = error.get('data') if isinstance(error, dict) else None
                    if isinstance(data, dict) and data.get('reason') == 'observation_changed' and data.get('effect_state') == 'none':
                        raise BrowserError('observation_changed')
                raise BrowserError('bsk_command_failed')
            return json.loads(output)
    except BrowserError:
        raise
    except Exception:
        raise BrowserError('bsk_command_failed') from None


def _page(data, observed, target, window):
    tabs = data.get('tabs') if isinstance(data, dict) else None
    if not isinstance(tabs, list) or any(not isinstance(t, dict) for t in tabs):
        raise BrowserError('invalid_tab_list')
    matches = [t for t in tabs if type(t.get('tab_id')) is int and t['tab_id'] == observed['tab_id']]
    if len(matches) != 1:
        raise BrowserError('target_tab_not_unique')
    tab = matches[0]
    try:
        correct = _canonical(tab['url']) == target
    except (KeyError, TypeError, ValueError):
        correct = False
    if (not correct or type(tab.get('window_id')) is not int or tab['window_id'] != window or tab.get('scope') != 'agent'
            or tab.get('active') is not True or tab.get('title') != observed['title']):
        raise BrowserError('course_page_mismatch')


def _video(data, observed):
    import math
    if (not isinstance(data, dict) or data.get('ok') is not True or type(data.get('tab_id')) is not int or data['tab_id'] != observed['tab_id']
            or not isinstance(data.get('value'), list) or len(data['value']) > 1):
        raise BrowserError('invalid_video_observation')
    if not data['value']:
        raise BrowserError('video_not_ready')
    value = data['value'][0]
    duration = value.get('duration') if isinstance(value, dict) else None
    if (isinstance(value, dict) and value.get('error') is False and type(value.get('readyState')) is int
            and value['readyState'] == 0 and (duration is None or type(duration) in (int, float)
                                            and (0 <= duration <= 86400 or math.isnan(duration)))):
        raise BrowserError('video_not_ready')
    if (type(duration) not in (int, float) or not math.isfinite(duration) or not 0 < duration <= 86400
            or type(value.get('readyState')) is not int or not 1 <= value['readyState'] <= 4 or value.get('error') is not False):
        raise BrowserError('invalid_video_observation')
    return float(duration)


def _records(result, run, tab):
    if (not isinstance(result, dict) or result.get('run', {}).get('id') != run
            or result['run'].get('tab_id') != tab or result.get('output', {}).get('truncated') is not False
            or result['output'].get('omitted') != [] or result.get('truncated') is not False
            or not isinstance(result.get('requests'), list)):
        raise BrowserError('incomplete_request_capture')
    if any(not isinstance(r, dict) for r in result['requests']):
        raise BrowserError('invalid_request_capture')
    return result['requests']


def _body(result, run, tab, target, endpoint):
    if (not isinstance(result, dict) or result.get('run', {}).get('id') != run
            or result['run'].get('tab_id') != tab or result.get('output', {}).get('truncated') is not False
            or result['output'].get('omitted') != []):
        raise BrowserError('incomplete_response_capture')
    req = result.get('request', {})
    if (req.get('run_id') != run or req.get('method') != 'GET' or req.get('truncated') is not False
            or req.get('integrity', {}).get('url') != 'complete'
            or req['integrity'].get('metadata') != 'complete' or req.get('intervention') or req.get('replay_from')):
        raise BrowserError('invalid_course_response')
    host = urlsplit(target['source_url']).hostname
    parts = _url_parts(req.get('url'), {host})
    query = parse_qs(parts.query, keep_blank_values=True, max_num_fields=50)
    expected = ({'resource_id': [target['video_id']]} if endpoint == '/_alive/v3/base_info'
                else {'app_id': [host.split('.')[0]], 'alive_id': [target['video_id']]})
    if (parts.path != endpoint or parts.fragment or any(query.get(k) != v for k, v in expected.items())
            or any(k in query and query[k] != [v] for k, v in
                   (('app_id', host.split('.')[0]), ('alive_id', target['video_id']), ('resource_id', target['video_id'])))):
        raise BrowserError('response_course_mismatch')
    if req.get('state') == 'pending' and (req.get('status') is None or type(req.get('status')) is int and req['status'] == 200):
        raise BrowserError('course_response_pending')
    if req.get('state') != 'complete' or type(req.get('status')) is not int or req['status'] != 200:
        raise BrowserError('invalid_course_response')
    body = req.get('response_body', {})
    if body.get('state') == 'pending':
        raise BrowserError('course_response_pending')
    text = body.get('text')
    if (body.get('state') != 'available' or body.get('offset') != 0 or not isinstance(text, str)
            or body.get('chars') != len(text) or body.get('next_offset') is not None or len(text) > 16384):
        raise BrowserError('incomplete_course_response')
    data = json.loads(text)
    if not isinstance(data, dict) or type(data.get('code')) is not int or data['code'] != 0:
        raise BrowserError('course_access_denied')
    return data.get('data')


def _metadata(base, target, observed):
    if not isinstance(base, dict):
        raise BrowserError('invalid_course_metadata')
    info, permission, conf = (base.get(name, {}) for name in ('alive_info', 'available_info', 'alive_conf'))
    if any(not isinstance(value, dict) for value in (info, permission, conf)):
        raise BrowserError('invalid_course_metadata')
    if (info.get('alive_id') != target['video_id']
            or info.get('app_id') != urlsplit(target['source_url']).hostname.split('.')[0]):
        raise BrowserError('response_course_mismatch')
    if permission.get('available') is not True or type(permission.get('is_try')) is not int or permission['is_try'] != 0:
        raise BrowserError('full_course_permission_required')
    if (type(info.get('alive_state')) is not int or info['alive_state'] != 3
            or type(info.get('alive_type')) is not int or info['alive_type'] != 2
            or type(info.get('resource_type')) is not int or info['resource_type'] != 4
            or type(conf.get('is_lookback')) is not int or conf['is_lookback'] != 1
            or type(info.get('zb_stop_at')) is not int or not 0 < info['zb_stop_at'] <= time.time()):
        raise BrowserError('unsupported_course_type')
    title = info.get('title')
    if (not isinstance(title, str) or not title.strip() or len(title) > 2000
            or any(ord(c) < 32 or ord(c) == 127 for c in title) or title != observed['title']):
        raise BrowserError('course_title_mismatch')
    subtitle = conf.get('subtitle_setting', {})
    if not isinstance(subtitle, dict) or type(subtitle.get('subtitle_switch')) is not int or subtitle['subtitle_switch'] != 0:
        raise BrowserError('unsupported_subtitle_layout')
    return {'title': title}


def _bound_media(lines, requests):
    from .xiaoetong_media import manifest_url
    if not isinstance(lines, list) or any(not isinstance(line, dict) for line in lines):
        raise BrowserError('invalid_lookback_list')
    defaults = [line for line in lines if line.get('default') is True]
    if len(defaults) != 1 or not isinstance(defaults[0].get('line_sharpness'), list):
        raise BrowserError('ambiguous_lookback_line')
    variants = defaults[0]['line_sharpness']
    if any(not isinstance(v, dict) for v in variants):
        raise BrowserError('invalid_lookback_variant')
    selected = [v for v in variants if v.get('default') is True]
    if len(selected) != 1 or selected[0].get('type') != 'lookBack':
        raise BrowserError('ambiguous_lookback_variant')
    declared = manifest_url(selected[0].get('url'))
    original = urlsplit(declared)
    query = parse_qs(original.query, keep_blank_values=True, max_num_fields=50)
    if any(len(v) != 1 for v in query.values()):
        raise BrowserError('invalid_manifest_query')
    matches, pending = set(), False
    for req in requests:
        if (req.get('method') != 'GET' or req.get('truncated') is not False
                or req.get('integrity', {}).get('url') != 'complete' or req['integrity'].get('metadata') != 'complete'
                or req.get('intervention') or req.get('replay_from')):
            continue
        try:
            url = manifest_url(req['url'])
            parts = urlsplit(url)
            actual = parse_qs(parts.query, keep_blank_values=True, max_num_fields=50)
        except (ValueError, TypeError, KeyError):
            continue
        if ((parts.scheme, parts.netloc, parts.path) == (original.scheme, original.netloc, original.path)
                and all(actual.get(k) == v for k, v in query.items())
                and set(actual) - set(query) <= {'time', 'uuid'} and all(len(v) == 1 for v in actual.values())):
            if req.get('state') == 'pending' and (req.get('status') is None or type(req.get('status')) is int and req['status'] == 200):
                pending = True
            elif req.get('state') == 'complete' and type(req.get('status')) is int and req['status'] == 200:
                matches.add(url)
            else:
                raise BrowserError('manifest_request_failed')
    if not matches and pending:
        raise BrowserError('manifest_response_pending')
    if not matches:
        raise BrowserError('manifest_not_observed')
    if len(matches) != 1:
        raise BrowserError('ambiguous_loaded_manifest')
    return matches.pop()


def _challenge(sync, tabs, target, window, tab):
    observed = receipt(sync)
    rows = tabs.get('tabs') if isinstance(tabs, dict) else None
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise BrowserError('invalid_tab_list')
    selected = [row for row in rows if type(row.get('tab_id')) is int and row['tab_id'] == tab]
    if len(selected) != 1 or observed['tab_id'] != tab:
        raise BrowserError('course_page_mismatch')
    page = selected[0]
    parts = _url_parts(page.get('url'))
    if (type(page.get('window_id')) is not int or page['window_id'] != window
            or page.get('scope') != 'agent' or page.get('active') is not True
            or page.get('title') != observed['title'] or parts.hostname != urlsplit(target['source_url']).hostname):
        raise BrowserError('course_page_mismatch')
    text = sync['observation']['text']
    if (re.search(r'(?m)^\s*@e\d+ slider ', text) and re.search(r'验证|滑块', text)
            or re.search(r'(?m)^\s*@e\d+ textbox "(?:请输入)?(?:图形|短信|安全)?验证码', text)):
        return observed, 'verification_required'
    login_control = re.search(r'(?m)^\s*@e\d+ (?:button|link) "(?:微信(?:扫码|快捷)?|扫码|手机(?:号)?(?:短信)?|使用微信|立即|去|用户)?登录"', text)
    consent = re.search(r'(?m)^\s*@e\d+ checkbox "[^"\n]*(?:同意|已阅读)[^"\n]*(?:协议|隐私)', text)
    login_qr = re.search(r'(?m)^\s*@e\d+ (?:image|img) "[^"\n]*(?:(?:微信|登录)[^"\n]{0,16}二维码|二维码[^"\n]{0,16}(?:微信|登录))', text)
    if (login_control or consent) and login_qr:
        return observed, 'login_required'
    return observed, None


def _request_help(session, observed, stop, prompt, on_stopping):
    if stop.is_set():
        raise BrowserError('stopped')
    environment = dict(os.environ, BSK_AUTO_START='0')
    environment['BSK_HOME'] = os.environ.get('BSK_HOME') or str(Path.home() / '.bsk')
    args = ['request-help', '--session', session, '--prompt', prompt, '--title', '小鹅通课程登录与验证',
            '--context', observed['context'], '--observation', observed['observation'],
            '--tab-id', str(observed['tab_id']), '--timeout', '5m', '--json']
    notified = False
    deadline = time.monotonic() + 320
    try:
        with subprocess.Popen([str(BSK), *args], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                env=environment, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0)) as process:
            while True:
                if stop.is_set() and not notified:
                    notified = True
                    on_stopping()
                if time.monotonic() >= deadline:
                    process.kill()
                    process.communicate(timeout=3)
                    raise BrowserError('help_cleanup_unverified')
                try:
                    output, _ = process.communicate(timeout=.1)
                    break
                except subprocess.TimeoutExpired:
                    pass
            # Killing a CLI does not cancel its remote help; finish the bounded human step first.
            if stop.is_set():
                raise BrowserError('stopped')
            if not output or len(output) > 2 * 1024**2:
                raise BrowserError('help_cleanup_unverified')
            result = json.loads(output)
            if process.returncode:
                if isinstance(result, dict) and result.get('code') == 'user_aborted':
                    stop.set()
                    raise BrowserError('stopped')
                if isinstance(result, dict) and result.get('code') == 'cancelled':
                    raise BrowserError('help_cancelled')
                raise BrowserError('help_cleanup_unverified')
            if not isinstance(result, dict) or type(result.get('tab_id')) is not int or result['tab_id'] != observed['tab_id']:
                raise BrowserError('invalid_help_result')
            outcome = result.get('outcome')
            if outcome in ('cancelled', 'timed_out', 'disabled'):
                raise BrowserError({'cancelled': 'help_cancelled', 'timed_out': 'help_timed_out', 'disabled': 'help_disabled'}[outcome])
            if outcome not in ('continued', 'completed'):
                raise BrowserError('invalid_help_result')
    except BrowserError:
        raise
    except Exception:
        raise BrowserError('help_cleanup_unverified') from None


def capture(target, browser, stop, *, login_help=False, on_access=None):
    """Observe only a newly owned tab; never replay the site's private requests."""
    identifier(browser)
    if type(login_help) is not bool or on_access is not None and not callable(on_access):
        raise BrowserError('invalid_login_help_option')
    deadline = time.monotonic() + 150
    session, recording, failed = None, False, False
    try:
        # A session creation must return its owner receipt before cancellation can clean it up.
        if stop.is_set():
            raise BrowserError('stopped')
        started = _command(['session', 'start', '--browser', browser, '--no-focus', '--name', 'Xiaoetong-' + uuid4().hex], deadline)
        session = identifier(started.get('session_id'))
        window = started.get('agent_window_id')
        if started.get('browser_instance_id') != browser or type(window) is not int or window <= 0:
            raise BrowserError('session_browser_mismatch')
        args = ['--session', session]
        debug = _command(['debug', 'start', *args, '--name', 'lesson-source'], deadline, stop)
        run, tab = debug['run']['id'], debug['run']['tab_id']
        recording = True
        nav = _command(['navigate', target['source_url'], *args], deadline, stop)
        if nav.get('tab_id') != tab:
            raise BrowserError('navigation_tab_mismatch')
        ready = _command(['wait-for-element', '[aria-label="播放 暂停按钮"]', '--state', 'visible', '--timeout', '15s', *args], deadline, stop)
        if ready.get('satisfied') is not True:
            login_sync = _command(['cooperate', 'sync', *args], deadline, stop)
            observed, challenge = _challenge(login_sync,
                _command(['tab', 'list', '--scope', 'agent', *args], deadline, stop), target, window, tab)
            if not challenge:
                raise BrowserError('player_not_ready_or_login_required')
            message = ('请在所选浏览器正常扫码登录，然后点击帮助窗口的继续。'
                       if challenge == 'login_required' else '请在浏览器完成当前人工验证，然后点击帮助窗口的继续。')
            if on_access:
                on_access(challenge, message)
            if not login_help:
                raise BrowserError(challenge)
            help_started = time.monotonic()
            _request_help(session, observed, stop, message,
                lambda: on_access(challenge, '已请求停止；请在帮助窗口点取消，或等待本次五分钟帮助结束。') if on_access else None)
            deadline += time.monotonic() - help_started
            handback = _command(['cooperate', 'sync', *args], deadline, stop)
            handback_observed, remaining_challenge = _challenge(handback,
                _command(['tab', 'list', '--scope', 'agent', *args], deadline, stop), target, window, tab)
            if remaining_challenge:
                raise BrowserError(remaining_challenge)
            # A fresh capture excludes unauthenticated responses recorded before normal sign-in.
            _command(['debug', 'stop', *args], deadline, stop)
            recording = False
            debug = _command(['debug', 'start', *args, '--name', 'lesson-source'], deadline, stop)
            run = debug['run']['id']
            if debug['run']['tab_id'] != tab:
                raise BrowserError('navigation_tab_mismatch')
            recording = True
            nav = _command(['navigate', target['source_url'], *args, '--context', handback_observed['context'],
                            '--observation', handback_observed['observation']], deadline, stop)
            if nav.get('tab_id') != tab:
                raise BrowserError('navigation_tab_mismatch')
            if on_access:
                on_access('checking', '正在重新验证当前课时与观看权限。')
            ready = _command(['wait-for-element', '[aria-label="播放 暂停按钮"]', '--state', 'visible', '--timeout', '15s', *args], deadline, stop)
            if ready.get('satisfied') is not True:
                raise BrowserError('player_not_ready_or_login_required')
        def video(obs):
            return _video(_command(['evaluate', VIDEO, *args, '--tab-id', str(tab), '--context', obs['context'],
                                   '--observation', obs['observation']], deadline, stop), obs)
        pause_attempted = False
        def playback(previous):
            nonlocal pause_attempted
            baseline = previous if previous['kind'] == 'baseline' else observed
            refusals = 0
            confirm_pause = False
            while True:
                raw = _command(['cooperate', 'sync', *args], deadline, stop)
                current = receipt(raw, baseline)
                current['_text'] = raw['observation']['text'] if current['kind'] == 'baseline' else baseline['_text']
                if current['tab_id'] != tab or current['observation'] == previous['observation']:
                    raise BrowserError('course_page_mismatch')
                _page(_command(['tab', 'list', '--scope', 'agent', *args], deadline, stop), current, target, window)
                playing = re.search(r'(?m)^\s*@e\d+ button "暂停 ', current['_text'])
                if confirm_pause:
                    if playing or not re.search(r'(?m)^\s*@e\d+ button "播放 (?!暂停按钮")', current['_text']):
                        raise BrowserError('player_pause_not_confirmed')
                    confirm_pause = False
                refs = re.findall(r'^\s*(@e[0-9]+) button "播放 暂停按钮"(?:\s+\[.*\])?\s*$', current['_text'], re.MULTILINE)
                if (refusals and not pause_attempted and len(refs) == 1
                        and playing):
                    # Stabilize an actively playing task window through its observed native control, never replay it.
                    pause_attempted = True
                    condition = json.dumps([{'target': refs[0], 'field': 'attribute', 'attribute': 'aria-label', 'equals': '播放 暂停按钮'}], ensure_ascii=False)
                    result = _command(['click', refs[0], *args, '--tab-id', str(tab), '--timeout', '5s',
                                       '--context', current['context'], '--expect', condition], deadline, stop)
                    if result.get('tab_id') != tab:
                        raise BrowserError('invalid_player_control_result')
                    previous = current
                    confirm_pause = True
                    if current['kind'] == 'baseline':
                        baseline = current
                    continue
                try:
                    return current, video(current)
                except BrowserError as exc:
                    if str(exc) == 'video_not_ready':
                        if stop.wait(.5):
                            raise BrowserError('stopped')
                    elif str(exc) == 'observation_changed':
                        refusals += 1
                        if refusals >= 3:
                            raise
                    else:
                        raise
                    # Only a rejected, effect-free passive read may be reconsidered from new page evidence.
                    previous = current
                    if current['kind'] == 'baseline':
                        baseline = current
        bodies = []
        for endpoint in ('/_alive/v3/base_info', '/_alive/v3/get_lookback_list'):
            while True:
                records = _records(_command(['debug', 'requests', *args, '--url', endpoint, '--limit', '100', '--budget', '262144'], deadline, stop), run, tab)
                if len(records) > 1:
                    raise BrowserError('course_response_not_unique')
                if records and records[0].get('state') != 'pending':
                    detail = _command(['debug', 'request', records[0]['id'], *args, '--part', 'response', '--max-chars', '16384', '--budget', '262144'], deadline, stop)
                    try:
                        bodies.append(_body(detail, run, tab, target, endpoint))
                        break
                    except BrowserError as exc:
                        if str(exc) != 'course_response_pending':
                            raise
                if stop.wait(.5):
                    raise BrowserError('stopped')
        observed, play_checked, play_refusals = None, False, 0
        while True:
            requests = _records(_command(['debug', 'requests', *args, '--url', '.m3u8', '--kind', 'all', '--limit', '100', '--budget', '262144'], deadline, stop), run, tab)
            try:
                media_url = _bound_media(bodies[1], requests)
                break
            except BrowserError as exc:
                if str(exc) not in ('manifest_response_pending', 'manifest_not_observed'):
                    raise
                if str(exc) == 'manifest_not_observed' and not play_checked:
                    sync = _command(['cooperate', 'sync', *args], deadline, stop)
                    text = sync.get('observation', {}).get('text', '') if isinstance(sync.get('observation'), dict) else ''
                    if (re.search(r'(?m)^L\d+ mask cover=100%', text)
                            or sync.get('kind') == 'unchanged' and observed is None):
                        if stop.wait(.5):
                            raise BrowserError('stopped')
                        continue
                    current = receipt(sync, observed)
                    text = text if current['kind'] == 'baseline' else observed['_text']
                    if not current['title'].strip() or current['title'] in ('加载中', '加载中...', '正在加载'):
                        if stop.wait(.5):
                            raise BrowserError('stopped')
                        continue
                    if current['kind'] == 'baseline':
                        observed = dict(current, _text=text)
                    _page(_command(['tab', 'list', '--scope', 'agent', *args], deadline, stop), current, target, window)
                    _metadata(bodies[0], target, current)
                    try:
                        state = _command(['evaluate', VIDEO, *args, '--tab-id', str(tab), '--context', current['context'],
                                          '--observation', current['observation']], deadline, stop)
                    except BrowserError as exc:
                        if str(exc) == 'observation_changed':
                            play_refusals += 1
                            if play_refusals < 3:
                                if stop.wait(.5):
                                    raise BrowserError('stopped')
                                continue
                        raise
                    play_checked = True
                    values = state.get('value')
                    if (state.get('ok') is not True or type(state.get('tab_id')) is not int or state['tab_id'] != tab
                            or not isinstance(values, list) or len(values) != 1 or not isinstance(values[0], dict)):
                        raise BrowserError('invalid_video_observation')
                    refs = re.findall(r'^\s*(@e[0-9]+) button "播放 暂停按钮"(?:\s+\[.*\])?\s*$', text, re.MULTILINE)
                    unstarted = (values[0].get('paused') is True and type(values[0].get('readyState')) is int
                                 and values[0]['readyState'] == 0 and values[0].get('error') is False)
                    if (unstarted and len(refs) == 1 and re.search(r'(?m)^\s*@e\d+ button "播放 (?!暂停按钮")', text)
                            and not re.search(r'(?m)^\s*@e\d+ button "暂停 ', text)):
                        # Some replay players defer even the manifest until their native play control is used.
                        condition = json.dumps([{'target': refs[0], 'field': 'attribute', 'attribute': 'aria-label', 'equals': '播放 暂停按钮'}], ensure_ascii=False)
                        try:
                            result = _command(['click', refs[0], *args, '--tab-id', str(tab), '--timeout', '5s',
                                               '--context', current['context'], '--expect', condition], deadline, stop)
                            if result.get('tab_id') != tab:
                                raise BrowserError('invalid_player_control_result')
                        except BrowserError:
                            # Observe an uncertain native action once; never replay it.
                            _command(['cooperate', 'sync', *args], deadline, stop)
                            raise
                if stop.wait(.5):
                    raise BrowserError('stopped')
        # Read playback only after its bound network responses completed, using a fresh observation.
        sync = _command(['cooperate', 'sync', *args], deadline, stop)
        current = dict(receipt(sync, observed), _text=sync['observation']['text'] if sync['kind'] == 'baseline' else observed['_text'])
        if current['kind'] == 'baseline':
            observed = current
        _page(_command(['tab', 'list', '--scope', 'agent', *args], deadline, stop), current, target, window)
        current, duration = playback(current)
        metadata = dict(_metadata(bodies[0], target, current), duration=duration, media_url=media_url)
        # Retain only this call's baseline; unchanged receipts still use a fresh observation ID.
        after, after_duration = playback(current)
        if (after['tab_id'] != tab or after['observation'] == current['observation']
                or after['title'] != metadata['title'] or abs(after_duration - duration) > .1):
            raise BrowserError('course_changed_during_capture')
        if stop.is_set():
            raise BrowserError('stopped')
    except BrowserError:
        failed = True
        raise
    except Exception:
        failed = True
        raise BrowserError('invalid_browser_evidence') from None
    finally:
        cleanup_failed = False
        if session:
            idle = True
            if failed:
                try:
                    result = _command(['debug', 'wait', '--session', session, '--wait-ms', '10000'], time.monotonic() + 12)
                    activity = result.get('activity') if isinstance(result, dict) else None
                    idle = (isinstance(result, dict) and result.get('session_id') == session and isinstance(activity, dict)
                            and activity.get('state') == 'idle' and activity.get('wait_complete') is True
                            and activity.get('wait_timed_out') is False)
                except Exception:
                    idle = False
                cleanup_failed = not idle
            if idle and recording:
                try:
                    _command(['debug', 'stop', '--session', session], time.monotonic() + 20)
                except Exception:
                    cleanup_failed = True
            if idle:
                try:
                    cleaned = _command(['session', 'stop', session], time.monotonic() + 20)
                    if cleaned.get('failed') or cleaned.get('return_failures') or cleaned.get('stopped') != [session]:
                        cleanup_failed = True
                except Exception:
                    cleanup_failed = True
        if cleanup_failed:
            raise BrowserError('session_cleanup_failed')
    if stop.is_set():
        raise BrowserError('stopped')
    return metadata
