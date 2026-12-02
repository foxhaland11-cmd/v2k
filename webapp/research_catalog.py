"""Persistent research relationships over manuscript keys and saved cleanups."""
from contextlib import contextmanager
import sqlite3
from uuid import uuid4

from bili2text.analysis_pipeline import _document
from bili2text.transcript_cleanup import project
from bili2text.storage import StateBusyError
from . import analysis_results
from .library import list_articles


TABLES = {
    "people": "name TEXT NOT NULL",
    "domains": "name TEXT NOT NULL, scope TEXT NOT NULL",
    "accounts": "person_id TEXT NOT NULL, account_key TEXT NOT NULL, UNIQUE(person_id, account_key)",
    "assignments": """person_id TEXT NOT NULL, key TEXT NOT NULL, status TEXT NOT NULL,
        cleanup_id TEXT, start INTEGER, end INTEGER, cleanup_digest TEXT, source_digest TEXT NOT NULL""",
    "domain_sources": "domain_id TEXT NOT NULL, key TEXT NOT NULL, UNIQUE(domain_id, key)",
    "origins": "key TEXT NOT NULL UNIQUE, source_group TEXT NOT NULL",
}


@contextmanager
def _database(cfg, *, write=False):
    with analysis_results._database(analysis_results._path(cfg)) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
        for table, columns in TABLES.items():
            db.execute(f"CREATE TABLE IF NOT EXISTS research_{table} (id TEXT PRIMARY KEY, {columns})")
        yield db


def catalog(cfg):
    with _database(cfg) as db:
        return {table: [dict(row) for row in db.execute(f"SELECT * FROM research_{table} ORDER BY rowid")]
                for table in TABLES}


def _row(db, table, identifier):
    row = db.execute(f"SELECT * FROM research_{table} WHERE id=?", (identifier,)).fetchone()
    if row is None:
        raise LookupError("找不到所选研究记录")
    return dict(row)


def account_key(article):
    if article["author_id"]:
        return f"{article['platform']}:id:{article['author_id']}"
    return None


def _source(cfg, row):
    from .analysis import _read_video

    if not row["analysis_eligible"]:
        raise ValueError("请先在稿件库准备可分析的稿件")
    return _read_video(cfg, row)


def source_digest(source):
    return analysis_results.fingerprint([
        source["text"], [(s.start, s.end, s.text) for s in source["segments"]], source["parts"]])


def annotate_sources(cfg, evidence):
    entries = list(evidence)
    rows = {row["id"]: row for row in list_articles(cfg)}
    digests = {}
    for item in entries:
        key = item["source"]["key"]
        if key not in rows or not rows[key]["analysis_eligible"]:
            item["source_status"] = "当前原稿不可用"
            continue
        if key not in digests:
            try:
                digests[key] = source_digest(_source(cfg, rows[key]))
            except (ValueError, OSError, StateBusyError):
                digests[key] = None
        if digests[key] is None:
            item["source_status"] = "暂无法核对当前原稿"
        elif item.get("source_digest") and digests[key] != item["source_digest"]:
            item["source_status"] = "原稿已变更，此处为历史引用"


def _cleanup(cfg, key, cleanup_id):
    result = analysis_results.get(cfg, cleanup_id)
    if (not result or result["kind"] != "cleanup" or len(result["sources"]) != 1
            or result["sources"][0].get("key") != key or not result.get("groups")):
        raise ValueError("所选整理稿不存在或不属于此稿件")
    return {name: result[name] for name in ("content", "groups")}


def cleanups(cfg, key):
    items = []
    for item in analysis_results.list_results(cfg):
        if item["kind"] != "cleanup" or len(item["sources"]) != 1 or item["sources"][0].get("key") != key:
            continue
        try:
            bundle = _cleanup(cfg, key, item["id"])
        except ValueError:
            continue
        items.append(dict(id=item["id"], title=item["title"], paragraph_count=len(bundle["groups"])))
    return items


def put(cfg, table, values):
    fields = {**values}
    identifier = fields.pop("id", None)
    if table in {"accounts", "assignments", "domain_sources", "origins"}:
        articles = {row["id"]: row for row in list_articles(cfg)}
        if "key" in fields and fields["key"] not in articles:
            raise LookupError("找不到所选稿件")
        if table == "accounts" and fields["account_key"] not in {account_key(row) for row in articles.values()}:
            raise ValueError("请选择具有已知平台账号 ID 的账号")
        if table == "assignments":
            source = _source(cfg, articles[fields["key"]])
            fields["source_digest"] = source_digest(source)
            fields["cleanup_digest"] = None
            if fields["cleanup_id"]:
                bundle = _cleanup(cfg, fields["key"], fields["cleanup_id"])
                groups = bundle["groups"]
                if not fields["start"] <= fields["end"] <= len(groups):
                    raise ValueError("段号超出所选整理稿的范围")
                raw, _ = _document(source)
                if groups[-1]["end"] != len(raw) or any(
                    group["text"] != project(group, raw, group["start"], group["end"]) for group in groups
                ):
                    raise ValueError("整理稿版本与当前原稿不符")
                fields["cleanup_digest"] = analysis_results.fingerprint(bundle)
    with _database(cfg, write=True) as db:
        if "person_id" in fields:
            _row(db, "people", fields["person_id"])
        if "domain_id" in fields:
            _row(db, "domains", fields["domain_id"])
        if table == "origins":
            previous = db.execute("SELECT id FROM research_origins WHERE key=?", (fields["key"],)).fetchone()
            identifier = previous["id"] if previous else None
        if table == "assignments":
            for previous in db.execute("SELECT * FROM research_assignments WHERE key=? AND source_digest=?",
                                       (fields["key"], fields["source_digest"])):
                if all(previous[name] == value for name, value in fields.items()):
                    return dict(previous)
                _check_assignment(previous, fields)
        if identifier:
            _row(db, table, identifier)
            db.execute(f"UPDATE research_{table} SET " + ", ".join(f"{name}=?" for name in fields) + " WHERE id=?",
                       (*fields.values(), identifier))
        else:
            identifier = uuid4().hex
            if table in {"accounts", "domain_sources"}:
                previous = db.execute(f"SELECT * FROM research_{table} WHERE " +
                                      " AND ".join(f"{name}=?" for name in fields), tuple(fields.values())).fetchone()
                if previous:
                    return dict(previous)
            db.execute(f"INSERT INTO research_{table} (id, {', '.join(fields)}) VALUES " +
                       f"({', '.join('?' for _ in range(len(fields) + 1))})", (identifier, *fields.values()))
        return _row(db, table, identifier)


def _check_assignment(previous, fields):
    same_person = previous["person_id"] == fields["person_id"]
    both_spoken = previous["status"] == fields["status"] == "本人发言"
    if not (same_person or both_spoken):
        return
    if previous["cleanup_id"] != fields["cleanup_id"] and not (same_person and not both_spoken):
        raise ValueError("同一稿件的本人发言归属须使用同一个整理版本或按整稿标注")
    if not previous["cleanup_id"] or not fields["cleanup_id"]:
        if not both_spoken and bool(previous["cleanup_id"]) != bool(fields["cleanup_id"]):
            return  # 对指定片段的标注可以细化全稿待确认等状态。
    elif previous["cleanup_id"] != fields["cleanup_id"] or previous["end"] < fields["start"] or fields["end"] < previous["start"]:
        return
    if not same_person or previous["status"] != fields["status"]:
        raise ValueError("发言归属重叠，请先解除冲突的标注")


def unlink(cfg, table, identifier):
    with _database(cfg, write=True) as db:
        row = _row(db, table, identifier)
        db.execute(f"DELETE FROM research_{table} WHERE id=?", (identifier,))
        return row


def delete_entities(cfg, items):
    deleted = 0
    with _database(cfg, write=True) as db:
        for item in items:
            if item.collection == "people":
                db.execute("DELETE FROM research_accounts WHERE person_id=?", (item.id,))
                db.execute("DELETE FROM research_assignments WHERE person_id=?", (item.id,))
                deleted += db.execute("DELETE FROM research_people WHERE id=?", (item.id,)).rowcount
            elif item.collection == "domains":
                db.execute("DELETE FROM research_domain_sources WHERE domain_id=?", (item.id,))
                deleted += db.execute("DELETE FROM research_domains WHERE id=?", (item.id,)).rowcount
    return deleted


def study_scope(cfg, person_id=None, domain_id=None):
    data = catalog(cfg)
    people = {person["id"]: person for person in data["people"]}
    domains = {domain["id"]: domain for domain in data["domains"]}
    if (person_id and person_id not in people) or (domain_id and domain_id not in domains):
        raise ValueError("找不到所选研究人物或领域")
    account_keys = {a["account_key"] for a in data["accounts"] if a["person_id"] == person_id}
    domain_keys = {a["key"] for a in data["domain_sources"] if a["domain_id"] == domain_id}
    origins = {a["key"]: a["source_group"] for a in data["origins"]}
    assignments = {}
    for item in data["assignments"]:
        assignments.setdefault(item["key"], {}).setdefault(item["person_id"], []).append(item)
    sources = {}
    for row in list_articles(cfg):
        key = row["id"]
        if domain_id and key not in domain_keys:
            continue
        related = assignments.get(key, {})
        candidate = account_key(row) in account_keys or (
            not row["author_id"] and row["library_author"] in account_keys)
        if person_id and not (candidate or person_id in related):
            continue
        if not person_id and not domain_id:
            continue
        digest = None
        if row["analysis_eligible"]:
            try:
                digest = source_digest(_source(cfg, row))
            except (ValueError, OSError):
                pass
        roster = []
        cleanup_ids = set()
        confirmed = not person_id and digest is not None
        for owner, items in related.items():
            frozen = []
            for item in items:
                stale = item["source_digest"] != digest
                if not stale and item["cleanup_id"]:
                    try:
                        bundle = _cleanup(cfg, key, item["cleanup_id"])
                        stale = analysis_results.fingerprint(bundle) != item["cleanup_digest"]
                    except ValueError:
                        stale = True
                if not stale and item["status"] == "本人发言" and (not person_id or owner == person_id):
                    confirmed = True
                if not stale and item["cleanup_id"]:
                    cleanup_ids.add(item["cleanup_id"])
                frozen.append(dict(item, stale=stale))
            roster.append(dict(people[owner], assignments=frozen))
        if confirmed and len(cleanup_ids) > 1:
            raise ValueError(f"「{row['title']}」有多版整理稿归属，请保留同一版后再蒸馏")
        sources[key] = {name: row[name] for name in ("title", "platform", "source_url", "up", "author_id")}
        sources[key].update(key=key, source_group=origins.get(key), people=roster, confirmed=confirmed,
                            candidate=candidate, cleanup_id=next(iter(cleanup_ids), None), source_digest=digest)
    return dict(person=people.get(person_id), domain=domains.get(domain_id), sources=sources)


def study_sources(cfg, person_id=None, domain_id=None):
    return study_scope(cfg, person_id, domain_id)["sources"]
