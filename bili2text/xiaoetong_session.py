"""Browser connection and lesson access checks; never expose playback URLs."""
from __future__ import annotations

import threading
import time

from .inputs import _canonical, media_identity
from . import xiaoetong_browser as browser_client


def list_browsers():
    try:
        status = browser_client._command(['status'], time.monotonic() + 20)
        values = status.get('browsers') if isinstance(status, dict) else None
        protocol = status.get('protocol_version') if isinstance(status, dict) else None
        if protocol not in ('1.8', '1.9') or not isinstance(values, list) or len(values) > 50:
            raise browser_client.BrowserError('invalid_browser_list')
        browsers, seen = [], set()
        for value in values:
            if not isinstance(value, dict):
                raise browser_client.BrowserError('invalid_browser_list')
            identifier = browser_client.identifier(value.get('instance_id'))
            name, label = value.get('browser_name'), value.get('label', '')
            if (identifier in seen or not isinstance(name, str) or not 0 < len(name) <= 100
                    or not isinstance(label, str) or len(label) > 200):
                raise browser_client.BrowserError('invalid_browser_list')
            seen.add(identifier)
            browsers.append({'id': identifier, 'name': name, 'label': label,
                'connected': value.get('unresponsive') is False and value.get('version_skew') is False
                             and value.get('extension_protocol_version') == protocol})
        return {'browsers': browsers, 'state': 'unverified',
                'message': '请选择已登录的浏览器，再验证当前课时；连接不代表课程可访问。'}
    except browser_client.BrowserError:
        return {'browsers': [], 'state': 'unavailable',
                'message': '无法读取 BrowserSkill 连接，请检查本地连接和扩展后刷新。'}


def _failure(code, previous):
    if code == 'login_required':
        return 'login_required', '当前页面要求登录，请在选定浏览器正常登录后重新验证。'
    if code == 'verification_required':
        return 'verification_required', '当前页面要求人工验证，请在浏览器完成后重新验证。'
    if code in ('help_cancelled', 'help_timed_out', 'help_disabled'):
        return previous if previous in ('login_required', 'verification_required') else 'unverified', '本次人工帮助未完成，请正常登录或验证后手动重试。'
    if code == 'stopped':
        return 'unverified', '已停止本次访问验证。'
    if code == 'full_course_permission_required':
        return 'unavailable', '当前课时没有完整观看权限，或仅可试看。'
    if code in ('unsupported_course_type', 'unsupported_subtitle_layout'):
        return 'unavailable', '当前课型或字幕配置尚不支持，请使用已验证的已结束回放。'
    if code in ('session_cleanup_failed', 'help_cleanup_unverified'):
        return 'unavailable', '本次浏览器任务未能确认结束，请检查其帮助窗口后手动重试。'
    return 'unavailable', '本次课时访问验证未通过，请检查课程、浏览器连接或稍后手动重试。'


def read_metadata(target, browser, stop, on_event=None, *, login_help=False):
    if (not isinstance(target, dict) or target != media_identity(target.get('id'))
            or target['platform'] != 'xiaoetong'):
        raise ValueError('小鹅通目标身份不一致')
    browser_client.identifier(browser)
    current = {'state': 'unverified'}

    def update(state, message):
        current.update(state=state, message=message, checked_at=time.time(),
                       target_id=target['id'], browser=browser)
        if on_event:
            on_event({'type': 'access', 'platform': 'xiaoetong', 'access': current.copy()})

    update('checking', '正在核对当前课时与观看权限。')
    try:
        result = browser_client.capture(target, browser, stop, login_help=login_help, on_access=update)
        if stop.is_set():
            raise browser_client.BrowserError('stopped')
    except browser_client.BrowserError as exc:
        update(*_failure(str(exc), current['state']))
        raise
    update('accessible', '当前课时可访问；开始后仍会检查媒体完整性。')
    return result


def probe(url, browser, *, stop_event=None, on_event=None, login_help=False):
    target = _canonical(url)
    if target['platform'] != 'xiaoetong':
        raise ValueError('请填写一个小鹅通回放课时链接')
    browser_client.identifier(browser)
    stop = stop_event or threading.Event()
    if stop.is_set():
        raise browser_client.BrowserError('stopped')
    access = {'state': 'unverified', 'message': '当前课时尚未验证。', 'checked_at': time.time(),
              'target_id': target['id'], 'browser': browser}

    def event(value):
        access.update(value['access'])
        if on_event:
            on_event(value)

    connected = list_browsers()
    if not any(row['id'] == browser and row['connected'] for row in connected['browsers']):
        access.update(state='expired', message='所选浏览器连接不可用，请刷新并明确选择后重新验证。', checked_at=time.time())
        event({'type': 'access', 'platform': 'xiaoetong', 'access': access.copy()})
        return {'target': target, 'access': access, 'metadata': {}}
    try:
        metadata = read_metadata(target, browser, stop, event, login_help=login_help)
    except browser_client.BrowserError as exc:
        if str(exc) == 'stopped':
            raise
        return {'target': target, 'access': access, 'metadata': {}}
    return {'target': target, 'access': access,
            'metadata': {'title': metadata['title'], 'duration': metadata['duration']}}
