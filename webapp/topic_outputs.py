"""Store and read the two manuscript products independently of the method report."""
import json
import re
from urllib.parse import quote

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import Response

from bili2text.exporter import _srt_text, _validate_segments, safe_name
from bili2text.models import Segment
from . import analysis_results, method_graph_export
from .config_service import load_config


router = APIRouter(prefix="/api/analysis/results/{result_id}")


def store(db, result_id, classifications, topics, details, *, graph=None):
    # Use the caller's transaction so a result and all its citations become visible together.
    db.execute("""CREATE TABLE IF NOT EXISTS topic_sources (
        result_id TEXT REFERENCES results(id) ON DELETE CASCADE, source TEXT, ordinal INTEGER, title TEXT,
        PRIMARY KEY(result_id, source), UNIQUE(result_id, ordinal))""")
    db.execute("""CREATE TABLE IF NOT EXISTS topic_paragraphs (
        result_id TEXT, source TEXT, idx INTEGER, ordinal INTEGER, stamp TEXT, text TEXT,
        PRIMARY KEY(result_id, source, idx), UNIQUE(result_id, source, ordinal),
        FOREIGN KEY(result_id, source) REFERENCES topic_sources ON DELETE CASCADE)""")
    db.execute("""CREATE TABLE IF NOT EXISTS topic_times (
        result_id TEXT, source TEXT, timings TEXT, PRIMARY KEY(result_id, source),
        FOREIGN KEY(result_id, source) REFERENCES topic_sources ON DELETE CASCADE)""")
    db.execute("""CREATE TABLE IF NOT EXISTS topic_sections (
        result_id TEXT REFERENCES results(id) ON DELETE CASCADE, theme TEXT, ordinal INTEGER,
        title TEXT, summary TEXT, methods TEXT, rejected INTEGER, review_over_budget INTEGER,
        PRIMARY KEY(result_id, theme), UNIQUE(result_id, ordinal))""")
    db.execute("""CREATE TABLE IF NOT EXISTS topic_members (
        result_id TEXT, theme TEXT, ordinal INTEGER, source TEXT, idx INTEGER,
        PRIMARY KEY(result_id, theme, ordinal),
        FOREIGN KEY(result_id, theme) REFERENCES topic_sections ON DELETE CASCADE,
        FOREIGN KEY(result_id, source, idx) REFERENCES topic_paragraphs ON DELETE CASCADE)""")
    db.execute("""CREATE TABLE IF NOT EXISTS topic_quotes (
        result_id TEXT, theme TEXT, ref TEXT, source TEXT, idx INTEGER, evidence TEXT,
        PRIMARY KEY(result_id, theme, ref),
        FOREIGN KEY(result_id, theme) REFERENCES topic_sections ON DELETE CASCADE,
        FOREIGN KEY(result_id, source, idx) REFERENCES topic_paragraphs ON DELETE CASCADE)""")
    if graph is not None:
        db.execute("""CREATE TABLE IF NOT EXISTS method_graphs (
            result_id TEXT PRIMARY KEY REFERENCES results(id) ON DELETE CASCADE, graph TEXT NOT NULL)""")
        db.execute("INSERT INTO method_graphs VALUES (?,?)", (result_id, json.dumps(graph, ensure_ascii=False)))
    for ordinal, row in enumerate(classifications):
        key = row['source']['key']
        db.execute("INSERT INTO topic_sources VALUES(?,?,?,?)",
                   (result_id, key, ordinal, row['source']['title']))
        db.executemany("INSERT INTO topic_paragraphs VALUES(?,?,?,?,?,?)",
                       ((result_id, key, p['index'], position, p['timestamp'], p['text'])
                        for position, p in enumerate(row['paragraphs'])))
        paragraphs = row['paragraphs']
        if paragraphs and all(type(p.get(k)) is int for p in paragraphs for k in ('start_ms', 'end_ms')):
            times = [(p['start_ms'], p['end_ms']) for p in paragraphs]
            db.execute("INSERT INTO topic_times VALUES(?,?,?)", (result_id, key, json.dumps(times)))
    detail_by_id = {item['id']: item for item in details}
    for ordinal, theme in enumerate(topics):
        tid = theme['id']
        item = detail_by_id[tid]
        db.execute("INSERT INTO topic_sections VALUES(?,?,?,?,?,?,?,?)",
                   (result_id, tid, ordinal, theme['label'], theme['description'],
                    json.dumps(item['methods'], ensure_ascii=False), item.get('rejected', 0),
                    item.get('review_over_budget', 0)))
        refs = ((member['source'], idx) for member in theme['members'] for idx in member['paragraph_ids'])
        db.executemany("INSERT INTO topic_members VALUES(?,?,?,?,?)",
                       ((result_id, tid, i, key, idx) for i, (key, idx) in enumerate(refs)))
        db.executemany("INSERT INTO topic_quotes VALUES(?,?,?,?,?,?)",
                       ((result_id, tid, e['id'], e['source'], e['index'], json.dumps(e, ensure_ascii=False))
                        for e in item['evidence']))


def _open(cfg):
    path = analysis_results._path(cfg)
    if not path.exists():
        raise HTTPException(404, "没有这份成果")
    return analysis_results._database(path)


def _overview(db, result_id):
    row = db.execute("""SELECT metadata FROM results
        WHERE id=? AND json_extract(metadata,'$.topic_view')=1""", (result_id,)).fetchone()
    if not row:
        raise HTTPException(404, "没有这份主题整理成果")
    item = json.loads(row[0])
    item.pop('sources', None)
    topics = db.execute("""SELECT theme,title,summary FROM topic_sections
        WHERE result_id=? ORDER BY ordinal""", (result_id,))
    item['topics'] = [dict(id=key, title=title, summary=summary) for key, title, summary in topics]
    sources = db.execute("""SELECT s.source,s.title,s.ordinal,t.source IS NOT NULL FROM topic_sources s
        LEFT JOIN topic_times t USING(result_id,source) WHERE s.result_id=? ORDER BY s.ordinal""", (result_id,))
    item['timelines'] = [dict(key=key, title=title, index=i, has_srt=bool(timed)) for key, title, i, timed in sources]
    return item


def _require_tables(db):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='topic_sections'").fetchone():
        raise HTTPException(404, "没有这份主题整理成果")


def _topic(db, result_id, tid):
    _require_tables(db)
    row = db.execute("SELECT title,summary,methods,rejected,review_over_budget FROM topic_sections WHERE result_id=? AND theme=?",
                     (result_id, tid)).fetchone()
    if not row:
        raise HTTPException(404, "找不到这个主题")
    return dict(id=tid, title=row[0], summary=row[1], methods=json.loads(row[2]), rejected=row[3], review_over_budget=row[4])


def _passages(db, result_id, tid, offset=0, limit=-1):
    rows = db.execute("""SELECT m.source,s.title,m.idx,p.stamp,p.text FROM topic_members m
        JOIN topic_paragraphs p USING(result_id,source,idx) JOIN topic_sources s USING(result_id,source)
        WHERE m.result_id=? AND m.theme=? AND m.ordinal>=? ORDER BY m.ordinal LIMIT ?""",
                      (result_id, tid, offset, limit))
    for key, title, idx, stamp, content in rows:
        yield dict(source=key, title=title, index=idx, timestamp=stamp, text=content)


def _paragraph(p):
    return f"### 第 {p['index']} 段 · {p['timestamp']}\n\n{p['text']}"


def _timeline_document(db, result_id, ordinal):
    _require_tables(db)
    row = db.execute("SELECT source,title FROM topic_sources WHERE result_id=? AND ordinal=?",
                     (result_id, ordinal)).fetchone()
    if not row:
        raise HTTPException(404, "找不到这篇时间线稿")
    key, title = row
    paragraphs = db.execute("""SELECT idx,stamp,text FROM topic_paragraphs
        WHERE result_id=? AND source=? ORDER BY ordinal""", (result_id, key))
    blocks = [f"来源视频：{title}（{key}）"]
    blocks.extend(_paragraph(dict(index=i, timestamp=s, text=t)) for i, s, t in paragraphs)
    return f"时间线字幕稿 · {title}", "\n\n".join(blocks)


def _topic_document(db, result_id, tid):
    topic = _topic(db, result_id, tid)
    blocks = [topic['summary']]
    source = None
    for p in _passages(db, result_id, tid):
        if source != p['source']:
            source = p['source']
            blocks.append(f"## {p['title']}（{source}）")
        blocks.append(_paragraph(p))
    return f"关联文稿 · {topic['title']}", "\n\n".join(blocks)


def skill_topics(cfg, result_id):
    with _open(cfg) as db:
        db.execute("BEGIN")
        for topic in _overview(db, result_id)['topics']:
            tid = topic['id']
            detail = _topic(db, result_id, tid)
            blocks = [f"# {topic['title']}", topic['summary']]
            if detail['methods']:
                blocks.append("## 已核查的材料条目\n\n以规则参考为准。以下条目也包含未确认复现的材料。")
            for method in detail['methods']:
                blocks.append(f"### {method['title']} · {method['status']}\n\n{method['description']}\n\n"
                              f"判断参照：{method['comparison']}\n\n适用边界与反例：{method['conditions']}\n\n"
                              f"出处：{', '.join(method['evidence_ids'])}")
            refs = dict.fromkeys(ref for method in detail['methods'] for ref in method['evidence_ids'])
            if refs:
                blocks.append("## 引文和相邻段落")
            for ref in refs:
                saved = _evidence(db, result_id, tid, ref)
                blocks.append(f"### {ref} · {saved['title']}（{saved['source']}）\n\n"
                              f"第 {saved['index']} 段 · {saved['timestamp']} · {saved['speaker']}\n\n"
                              f"「{saved['quote']}」\n\n" + "\n\n".join(map(_paragraph, saved['context'])))
            if not refs:
                blocks.append("本专题没有已核查的引文，主题摘要只用于定位待核查方向。")
            yield topic['title'], topic['summary'], "\n\n".join(blocks)


def _subtitles(db, result_id, ordinal):
    _require_tables(db)
    row = db.execute("""SELECT s.source,s.title,t.timings FROM topic_sources s
        JOIN topic_times t USING(result_id,source) WHERE s.result_id=? AND s.ordinal=?""", (result_id, ordinal)).fetchone()
    if not row:
        raise HTTPException(404, "这份稿件没有完整的字幕时间")
    key, title, timings = row
    texts = db.execute("SELECT text FROM topic_paragraphs WHERE result_id=? AND source=? ORDER BY ordinal",
                       (result_id, key))
    segments = (Segment(a / 1000, b / 1000, ' '.join(text.splitlines()))
                for (a, b), (text,) in zip(json.loads(timings), texts, strict=True))
    return title, _srt_text(_validate_segments(segments))


def artifact_documents(cfg, result_id):
    with _open(cfg) as db:
        overview = _overview(db, result_id)
        for source in overview['timelines']:
            key = f"timeline-{source['index'] + 1}"
            yield key, *_timeline_document(db, result_id, source['index'])
            if source['has_srt']:
                title, content = _subtitles(db, result_id, source['index'])
                yield key, title, content, 'srt'
        for topic in overview['topics']:
            yield f"topic-{topic['id'].lower()}", *_topic_document(db, result_id, topic['id'])
        graph = _stored_graph(db, result_id)
        if graph is not None:
            yield "graph", method_graph_export.TITLE, method_graph_export.document(db, result_id, graph), "html"


def _download(title, content):
    filename = quote(safe_name(title) + ".md", safe="")
    return Response(f"# {title}\n\n{content.rstrip()}\n", media_type="text/markdown; charset=utf-8",
                    headers={"Content-Disposition": f"attachment; filename*=UTF-8''{filename}",
                             "Cache-Control": "no-store"})


def _stored_graph(db, result_id):
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='method_graphs'").fetchone():
        row = db.execute("SELECT graph FROM method_graphs WHERE result_id=?", (result_id,)).fetchone()
        if row:
            return json.loads(row[0])
    return None


def _require_graph(db, result_id):
    graph = _stored_graph(db, result_id)
    if graph is None:
        raise HTTPException(404, "这份成果没有方法知识图谱")
    return graph


@router.get("/graph")
def method_graph(result_id: str):
    with _open(load_config()) as db:
        return _require_graph(db, result_id)


@router.get("/graph/download")
def download_method_graph(result_id: str):
    with _open(load_config()) as db:
        # Keep links and citations in one snapshot if the task is deleted during download.
        db.execute("BEGIN")
        content = method_graph_export.document(db, result_id, _require_graph(db, result_id))
    filename = quote(method_graph_export.TITLE + ".html", safe="")
    return Response(content, media_type="text/html", headers={
        "Content-Disposition": f"attachment; filename*=UTF-8''{filename}", "Cache-Control": "no-store",
        "X-Content-Type-Options": "nosniff",
    })


@router.get("/topics")
def overview(result_id: str):
    with _open(load_config()) as db:
        legacy = _legacy(db, result_id)
        if legacy:
            meta, content, applicable = legacy
            meta['sections'] = [dict(index=i, title=title, pages=len(pages))
                                for i, (title, pages) in enumerate(_sections(content))]
            return dict(meta, view='legacy_sections', applicable=applicable)
        return _overview(db, result_id)


def _legacy(db, result_id):
    # Old research reports use the existing linked-claims reader.
    row = db.execute("""SELECT metadata,json_extract(detail,'$.content'),json_extract(detail,'$.coverage.applicable')
        FROM results WHERE id=? AND json_extract(metadata,'$.topic_view') IS NULL
        AND json_extract(metadata,'$.kind')='methodology' AND length(CAST(detail AS BLOB))>524288
        AND json_type(detail,'$.research') IS NULL""", (result_id,)).fetchone()
    return (json.loads(row[0]), row[1], row[2] != 0) if row else None


def _pages(content, start, end):
    pages = []
    while start < end:
        stop = min(start + 8000, end)
        if stop < end:
            boundary = content.rfind('\n', start + 4000, stop)
            if boundary >= 0:
                stop = boundary + 1
        pages.append((start, stop))
        start = stop
    return pages or [(start, start)]


def _sections(content):
    headings = [(match.start(), match[1].strip()) for match in re.finditer(r'^##[ \t]+([^\r\n]+)', content, re.M)]
    if not headings or headings[0][0] > 0:
        headings.insert(0, (0, '正文'))
    ends = [start for start, _ in headings[1:]] + [len(content)]
    return [(title, _pages(content, start, end)) for (start, title), end in zip(headings, ends)]


def _read_page(content, pages, page):
    if page >= len(pages):
        raise HTTPException(404, '没有这一页')
    start, end = pages[page]
    return dict(content=content[start:end], page=page, pages=len(pages))


@router.get("/sections/{index}")
def legacy_section(result_id: str, index: int, page: int = Query(0, ge=0)):
    with _open(load_config()) as db:
        legacy = _legacy(db, result_id)
        if not legacy or index < 0:
            raise HTTPException(404, '没有这一栏目')
        content = legacy[1]
        sections = _sections(content)
        if index >= len(sections):
            raise HTTPException(404, '没有这一栏目')
        return _read_page(content, sections[index][1], page)


@router.get("/source-notes/{index}")
def legacy_source_notes(result_id: str, index: int, page: int = Query(0, ge=0)):
    with _open(load_config()) as db:
        legacy = _legacy(db, result_id)
        if not legacy or not 0 <= index < len(legacy[0]['sources']):
            raise HTTPException(404, '没有这一来源')
        key = legacy[0]['sources'][index]['key']
        row = db.execute("""SELECT json_extract(note.value, '$.content'),json_extract(note.value, '$.cleanup_id')
            FROM results r, json_each(r.detail, '$.notes') note
            WHERE r.id=? AND json_extract(note.value,'$.key')=? LIMIT 1""", (result_id, key)).fetchone()
        content = (row[0] or '') if row else ''
        return dict(_read_page(content, _pages(content, 0, len(content)), page), cleanup_id=row[1] if row else None)


@router.get("/topics/{tid}")
def topic_detail(result_id: str, tid: str):
    with _open(load_config()) as db:
        return _topic(db, result_id, tid)


@router.get("/topics/{tid}/passages")
def topic_passages(result_id: str, tid: str, offset: int = Query(0, ge=0, le=2**53 - 1),
                   limit: int = Query(20, ge=1, le=100)):
    with _open(load_config()) as db:
        _topic(db, result_id, tid)
        rows = list(_passages(db, result_id, tid, offset, limit + 1))
        return dict(items=rows[:limit], next_offset=offset + limit if len(rows) > limit else None)


@router.get("/topics/{tid}/evidence/{eid}")
def evidence(result_id: str, tid: str, eid: str):
    with _open(load_config()) as db:
        _require_tables(db)
        return _evidence(db, result_id, tid, eid)


def _evidence(db, result_id, tid, eid):
    row = db.execute("""SELECT q.evidence,q.source,p.ordinal,s.title FROM topic_quotes q
        JOIN topic_paragraphs p USING(result_id,source,idx) JOIN topic_sources s USING(result_id,source)
        WHERE q.result_id=? AND q.theme=? AND q.ref=?""", (result_id, tid, eid)).fetchone()
    if not row:
        raise HTTPException(404, "找不到这条出处")
    saved, key, position, title = row
    context = db.execute("""SELECT idx,stamp,text FROM topic_paragraphs WHERE result_id=? AND source=?
        AND ordinal BETWEEN ? AND ? ORDER BY ordinal""", (result_id, key, position - 2, position + 2))
    return dict(json.loads(saved), title=title, context=[
        dict(index=i, timestamp=s, text=t) for i, s, t in context])


@router.get("/topics/{tid}/download")
def download_topic(result_id: str, tid: str):
    with _open(load_config()) as db:
        return _download(*_topic_document(db, result_id, tid))


@router.get("/timelines/{index}/download")
def download_timeline(result_id: str, index: int):
    with _open(load_config()) as db:
        return _download(*_timeline_document(db, result_id, index))


@router.get("/timelines/{index}/subtitles.srt")
def download_subtitles(result_id: str, index: int):
    with _open(load_config()) as db:
        title, text = _subtitles(db, result_id, index)
        return Response(text, media_type="application/x-subrip; charset=utf-8", headers={
            "Content-Disposition": "attachment; filename*=UTF-8''" + quote(safe_name(title) + ".srt", safe=""),
            "Cache-Control": "no-store"})
