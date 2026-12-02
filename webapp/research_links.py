"""研究结果与审核过的段落证据之间的索引。"""
from __future__ import annotations

import json
import unicodedata


_RELATIONS = {"支持": "supports", "适用限制": "limits", "反例": "refutes", "冲突": "refutes"}


def _normalized(text):
    return " ".join(unicodedata.normalize("NFC", text).split())


def prepare(notes, sources, links, research, fingerprint):
    if not links:
        return []
    metadata = {source["key"]: source for source in sources}
    checked = {}
    for note in notes:
        source = metadata[note["key"]]
        version = note.get("source_version") or note["cleanup_id"]
        for record in note["evidence"]:
            by_id = {paragraph["id"]: paragraph for paragraph in record.get("paragraphs", [])}
            for item in record["items"]:
                relation = _RELATIONS[item["kind"]]
                attribution = item.get("attribution", "unknown")
                person = item.get("person_id")
                actor = person or [source["key"], item.get("speaker")]
                paragraphs = sorted(set(item.get("paragraph_ids", [])))
                location = paragraphs or [record.get("segment"), item.get("start"), item.get("end")]
                evidence_id = "evidence-" + fingerprint([version, location, actor, attribution, relation])
                claim_id = "claim-" + fingerprint([_normalized(item["claim"]), actor, attribution])
                checked[item["id"]] = dict(item, id=evidence_id, original_id=item["id"],
                                            claim_id=claim_id, relation=relation, source=source,
                                            source_version=version, source_digest=note.get("source_digest"), attribution=attribution,
                                            origin_id=item.get("origin_id") or record.get("origin_id") or note.get("origin_id"),
                                            extracts=[by_id[pid] for pid in paragraphs if pid in by_id])
    prepared = []
    for link in links:
        try:
            evidence = [checked[reference] for reference in dict.fromkeys(link["evidence_ids"])]
        except KeyError as exc:
            raise ValueError("研究结果引用了未经核对的证据") from exc
        if not evidence:
            continue
        claim_ids = list(dict.fromkeys(item["claim_id"] for item in evidence))
        block = dict(section=link["section"], text=link["text"], method=link["method"],
                     claim_ids=claim_ids, evidence=evidence)
        if block["method"]:
            block["statement"] = link.get("statement", block["text"])
            block["method_id"] = "method-" + fingerprint(_normalized(block["statement"]))
            block["method_version"] = fingerprint([block["text"], block["section"], evidence, research])
        prepared.append(block)
    return prepared


def store(db, result_id, links):
    db.execute("""CREATE TABLE IF NOT EXISTS research_references (
        reference_id TEXT NOT NULL, result_id TEXT NOT NULL, block INTEGER NOT NULL,
        PRIMARY KEY(reference_id, result_id, block))""")
    db.executemany(
        "INSERT INTO research_references VALUES (?, ?, ?)",
        ((reference_id, result_id, position)
         for position, link in enumerate(links)
         for reference_id in dict.fromkeys([*link["claim_ids"], *(item["id"] for item in link["evidence"])])))


def reverse(db, reference_id, *, by_claim=False):
    if not reference_id.startswith("claim-" if by_claim else "evidence-"):
        return None
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='research_references' AND type='table'").fetchone():
        return None
    matches = db.execute("""SELECT r.id, r.metadata, json_extract(r.detail, '$.links[' || e.block || ']')
                            FROM research_references e JOIN results r ON r.id=e.result_id
                            WHERE e.reference_id=? ORDER BY r.rowid DESC, e.block""", (reference_id,))
    evidence, results = None, []
    for result_id, metadata, detail in matches:
        result = json.loads(metadata)
        link = json.loads(detail)
        key = "claim_id" if by_claim else "id"
        associated = [item for item in link["evidence"] if item[key] == reference_id]
        evidence = evidence or associated[0]
        results.append(dict({k: link[k] for k in ("section", "text", "method", "statement", "method_id", "method_version")
                             if k in link},
                            result_id=result_id, title=result["title"], kind=result["kind"],
                            origin_id=associated[0]["origin_id"], evidence=associated,
                            claim_ids=list(dict.fromkeys(item["claim_id"] for item in associated))))
    if evidence is None:
        return None
    if by_claim:
        return dict(id=reference_id, claim=evidence["claim"], person_id=evidence.get("person_id"),
                    attribution=evidence["attribution"], results=results)
    claim_ids = list(dict.fromkeys(claim for row in results for claim in row["claim_ids"]))
    evidence = {key: value for key, value in evidence.items() if key not in ("claim", "claim_id")}
    return dict(evidence, claim_ids=claim_ids, results=results)
