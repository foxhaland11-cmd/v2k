"""Observed flat Xiaoetong columns, with conservative types and retained prior items."""
from __future__ import annotations

import copy
import re
import threading
from urllib.parse import parse_qs, urlsplit

from .inputs import _XIAOETONG_HOST, media_identity
from .xiaoetong_browser import identifier

PAGE_SIZE, MAX_PAGES, MAX_ITEMS = 8, 80, 5000
_FIELDS = {'source', 'title', 'items', 'order', 'previous_items', 'previous_order',
           'pages', 'total', 'listing_complete', 'stopped', 'termination', 'message'}
_ITEM_FIELDS = {'id', 'title', 'resource_type', 'live_state', 'source_url',
                'classification', 'is_try', 'can_view'}
_RESOURCE = re.compile(r'[A-Za-z0-9][A-Za-z0-9_-]{0,127}')


def _text(value, limit, *, empty=True):
    if (not isinstance(value, str) or len(value) > limit or not empty and not value.strip()
            or any(ord(char) < 32 or ord(char) == 127 or 0xD800 <= ord(char) <= 0xDFFF for char in value)):
        raise ValueError('目录文字无效或超过边界')
    return value


def parse_source(url):
    _text(url, 2048, empty=False)
    if any(char.isspace() for char in url):
        raise ValueError('请填写完整的小鹅通专栏链接')
    parts = urlsplit(url)
    host = _XIAOETONG_HOST.fullmatch(parts.netloc)
    column = re.fullmatch(r'/p/course/column/(p_[0-9a-f]{24})', parts.path)
    if parts.scheme != 'https' or not host or not column or parts.fragment:
        raise ValueError('仅支持已验证的小鹅通 HTTPS 平铺专栏入口')
    query = parse_qs(parts.query, keep_blank_values=True, strict_parsing=True, max_num_fields=2)
    if query and query != {'product_id': [column[1]]}:
        raise ValueError('专栏参数与来源身份不一致')
    canonical = f'https://{parts.netloc}{parts.path}?product_id={column[1]}'
    return {'kind': 'column', 'url': canonical, 'shop_id': host[1], 'column_id': column[1]}


def initial(url):
    return dict(source=parse_source(url), title='', items=[], order=[], previous_items=[], previous_order=[],
                pages=0, total=None, listing_complete=False, stopped=False,
                termination='not_started', message='尚未采集目录')


def _number(value):
    return value is None or type(value) is int and 0 <= value <= 2**31 - 1


def _classification(item):
    if item['is_try'] == 1 or item['resource_type'] not in (None, 4):
        return 'unsupported'
    if item['resource_type'] == 4:
        if item['live_state'] == '已结束' and item['source_url'] and item['is_try'] == 0:
            return 'ended_replay_candidate'
        if item['live_state'] in ('直播中', '未开始'):
            return 'unsupported'
    return 'unknown'


def _items(values, source):
    if not isinstance(values, list) or len(values) > MAX_ITEMS:
        raise ValueError('目录条目超过边界')
    seen = set()
    for item in values:
        if (not isinstance(item, dict) or set(item) != _ITEM_FIELDS
                or not isinstance(item['id'], str) or not _RESOURCE.fullmatch(item['id'])
                or item['id'] in seen):
            raise ValueError('目录条目身份重复或无效')
        seen.add(item['id'])
        _text(item['title'], 2000, empty=False)
        _text(item['live_state'], 100)
        if any(not _number(item[key]) for key in ('resource_type', 'is_try', 'can_view')):
            raise ValueError('目录类型或访问原始标记无效')
        if item['source_url']:
            target = media_identity(f"xiaoetong_{source['shop_id']}_{item['id']}")
            if item['source_url'] != target['source_url'] or item['resource_type'] != 4:
                raise ValueError('目录课时链接身份不一致')
        elif item['source_url'] != '':
            raise ValueError('目录课时链接无效')
        if item['classification'] != _classification(item):
            raise ValueError('目录分类与条目证据不一致')
    return seen


def validate_snapshot(value):
    if not isinstance(value, dict) or set(value) != _FIELDS:
        raise ValueError('目录快照结构无效')
    source = value['source']
    if not isinstance(source, dict) or source != parse_source(source.get('url')):
        raise ValueError('目录来源身份不一致')
    _text(value['title'], 2000)
    _text(value['message'], 4096)
    _text(value['termination'], 256, empty=False)
    ids, previous = _items(value['items'], source), _items(value['previous_items'], source)
    for key, available in (('order', ids), ('previous_order', previous)):
        order = value[key]
        if (not isinstance(order, list) or any(not isinstance(item, str) for item in order)
                or len(set(order)) != len(order) or not set(order) <= available):
            raise ValueError('目录顺序存在重复或未知条目')
    observed = set(value['order'])
    if ids != previous | observed:
        raise ValueError('不能丢弃旧条目或增加本轮未见条目')
    old_items = {item['id']: item for item in value['previous_items']}
    if any(item != old_items[item['id']] for item in value['items'] if item['id'] not in observed):
        raise ValueError('不能改写本轮未见的旧条目')
    if (type(value['pages']) is not int or not 0 <= value['pages'] <= MAX_PAGES
            or value['total'] is not None and (type(value['total']) is not int or not 0 <= value['total'] <= MAX_ITEMS)
            or type(value['listing_complete']) is not bool or type(value['stopped']) is not bool):
        raise ValueError('目录进度无效')
    if value['pages'] == 0:
        if value['total'] is not None or value['order'] or value['listing_complete']:
            raise ValueError('尚未采集的目录不能有本轮结果')
    elif (not value['title'].strip() or value['total'] is None
          or len(value['order']) != min(value['pages'] * PAGE_SIZE, value['total'])
          or value['pages'] > max(1, (value['total'] + PAGE_SIZE - 1) // PAGE_SIZE)):
        raise ValueError('目录分页与条目数量不一致')
    if value['listing_complete'] and (value['stopped'] or value['termination'] != 'natural_end'
                                      or len(value['order']) != value['total']):
        raise ValueError('未确认自然终点的目录不能标记完整')
    if value['termination'] == 'natural_end' and not value['listing_complete']:
        raise ValueError('目录终点状态不一致')
    return value


def begin_scan(previous):
    validate_snapshot(previous)
    result = copy.deepcopy(previous)
    result.update(previous_items=copy.deepcopy(previous['items']), previous_order=list(previous['order']),
                  order=[], pages=0, total=None, listing_complete=False, stopped=False,
                  termination='scanning', message='正在从首页重新核对目录，已保存条目保留')
    return result


def _entry(row, source):
    if not isinstance(row, dict) or any(isinstance(value, (dict, list)) and value for value in row.values()):
        raise ValueError('目录包含未验证的章节或嵌套结构')
    key = row.get('resource_id')
    if (row.get('app_id') != source['shop_id'] or not isinstance(key, str) or not _RESOURCE.fullmatch(key)):
        raise ValueError('目录条目店铺或课时身份不一致')
    title = _text(row.get('resource_title'), 2000, empty=False)
    item = dict(id=key, title=title, resource_type=row.get('resource_type'), live_state=row.get('live_state_str', ''),
                source_url='', classification='unknown', is_try=row.get('is_try'), can_view=row.get('can_view'))
    _text(item['live_state'], 100)
    if any(not _number(item[name]) for name in ('resource_type', 'is_try', 'can_view')):
        raise ValueError('目录类型或访问原始标记无效')
    jump = row.get('jump_url', '')
    _text(jump, 2048)
    parts = urlsplit(jump)
    if parts.scheme or parts.netloc or parts.fragment or '\\' in jump:
        raise ValueError('目录条目跳转地址不在当前来源')
    query = parse_qs(parts.query, keep_blank_values=True, strict_parsing=True, max_num_fields=20)
    bound = {'app_id': source['shop_id'], 'resource_id': key,
             'pro_id': source['column_id'], 'conduit_id': source['column_id']}
    if any(name.casefold() in bound and (name not in bound or values != [bound[name]]) for name, values in query.items()):
        raise ValueError('目录条目参数与来源身份不一致')
    if item['resource_type'] == 4 and re.fullmatch(r'l_[0-9a-f]{24}', key):
        expected = {name: [value] for name, value in dict(bound, type='2', resource_type='4', conduit_type='live_group').items()}
        if parts.path == '/v4/course/alive/' + key and query == expected:
            item['source_url'] = media_identity(f"xiaoetong_{source['shop_id']}_{key}")['source_url']
        elif item['live_state'] == '已结束' and item['is_try'] == 0:
            raise ValueError('已结束回放的目录跳转身份尚未验证')
    item['classification'] = _classification(item)
    return item


def merge_page(result, rows, page_index, total, title):
    validate_snapshot(result)
    _text(title, 2000, empty=False)
    if (type(page_index) is not int or page_index != result['pages'] + 1 or page_index > MAX_PAGES
            or type(total) is not int or not 0 <= total <= MAX_ITEMS
            or result['total'] is not None and total != result['total']
            or result['pages'] and title != result['title'] or result['listing_complete'] or result['stopped']):
        raise ValueError('目录页码、总数或来源标题改变')
    remaining = total - len(result['order'])
    if (not isinstance(rows, list) or len(rows) != min(PAGE_SIZE, remaining)
            or page_index > 1 and remaining <= 0):
        raise ValueError('目录分页缺失或数量不符')
    entries = [_entry(row, result['source']) for row in rows]
    seen = set(result['order'])
    for item in entries:
        if item['id'] in seen:
            raise ValueError('目录本轮出现重复课时')
        seen.add(item['id'])
    merged = {item['id']: item for item in result['items']}
    merged.update((item['id'], item) for item in entries)
    updated = copy.deepcopy(result)
    updated.update(title=title, items=copy.deepcopy(list(merged.values())), order=result['order'] + [item['id'] for item in entries],
                   pages=page_index, total=total, termination='scanning', message='目录分页已读取，等待保存与终点核对')
    return validate_snapshot(updated)


def finish(result, end_marker, dom_titles):
    validate_snapshot(result)
    if type(end_marker) is not bool or not isinstance(dom_titles, list) or any(not isinstance(title, str) for title in dom_titles):
        raise ValueError('目录终点观察无效')
    updated = copy.deepcopy(result)
    if not end_marker:
        updated.update(listing_complete=False, termination='end_unverified', message='目录自然终点尚未确认，已保留部分清单')
    else:
        by_id = {item['id']: item for item in result['items']}
        if (not result['pages'] or result['stopped'] or len(result['order']) != result['total']
                or [title.strip() for title in dom_titles] != [by_id[key]['title'] for key in result['order']]):
            raise ValueError('目录终点与已保存课时顺序不一致')
        updated.update(listing_complete=True, termination='natural_end', message='当前可见目录已列举完整；逐课访问权限仍待验证')
    return validate_snapshot(updated)


def summary(result):
    validate_snapshot(result)
    current = {item['id']: item for item in result['items']}
    previous = {item['id']: item for item in result['previous_items']}
    seen = set(result['order'])
    common = set(result['previous_order']) & seen
    unseen = [item['id'] for item in result['items'] if item['id'] not in seen]
    return dict(item_count=len(current), observed_count=len(seen),
                candidate_count=sum(current[key]['classification'] == 'ended_replay_candidate' for key in result['order']),
                unsupported_count=sum(current[key]['classification'] == 'unsupported' for key in result['order']),
                unknown_count=sum(current[key]['classification'] == 'unknown' for key in result['order']),
                differences=dict(added_ids=[key for key in result['order'] if key not in previous],
                                 changed_ids=[key for key in result['order'] if key in previous and current[key] != previous[key]],
                                 missing_ids=unseen if result['listing_complete'] else [], unseen_ids=unseen,
                                 reordered=[key for key in result['previous_order'] if key in common] != [key for key in result['order'] if key in common]))


def collect(url, browser, *, previous=None, stop_event=None, on_checkpoint=None):
    source = parse_source(url)
    identifier(browser)
    if not callable(on_checkpoint):
        raise ValueError('目录采集需要保存检查点后才能继续')
    result = begin_scan(previous if previous is not None else initial(url))
    if result['source'] != source:
        raise ValueError('不能更换已保存目录的来源')
    from . import xiaoetong_directory_browser
    return xiaoetong_directory_browser.collect(source, browser, result, stop_event or threading.Event(), on_checkpoint)
