"""Whole-transcript classification followed by corpus-wide topic distillation."""
from __future__ import annotations

import json
from bisect import bisect_right
from collections import Counter

from . import paragraph_evidence, transcript_cleanup
from .analysis_pipeline import _ask, _document, _metadata, _node, _range_label
from .text_model import InputBudgetError, ModelBudgetError, OutputBudgetError, distillation_generator


TOPIC_PROTOCOL = "classified-corpus-v5"

_CLASSIFY = (
    "阅读完整逐段整理稿，先了解全篇段落关系，再赋予主题。"
    "使用具体主题名称和简短描述。同一段可分入多个主题。支持、反例、前提、否定和转述"
    "应与其所解释的主题一并归类。此步只做分类，不提炼方法和结论。"
    '返回 JSON {"themes":[{"label":"主题","description":"内容描述","paragraph_ids":[1,2]}]}。'
)
_OPEN_CLASSIFICATION = (
    "本次是开放分类，topic 为空。按全篇实际内容自拟主题，每个非空段落至少归入一个主题。"
    "片头、片尾或其他材料也按其实际内容归类，不能因缺少指定主题而省略。"
)
_SCOPED_CLASSIFICATION = "按指定 topic 为有关段落分类，其余段落可以省略。"
_FOCUS = (
    "focus 是用户希望优先关注的问题。仅在材料涉及该问题时优先关注，"
    "不得据此缩小主题范围、省略其他相关内容或增设材料中未出现的主题。"
)
_RECONCILE = (
    "归并各来源的主题分类。术语不同但实质相近且讨论同一问题的合并，"
    "子主题、真正的同名异义和不同问题仍可分别保留。观点冲突不构成拆主题的理由。"
    "所有输入编号必须且只能使用一次，保留单一来源分类。勿提炼方法。"
    '返回 JSON {"themes":[{"label":"归并主题","description":"主题范围","members":[1,2]}]}。'
)
_REPAIR_RECONCILE = (
    "补判 entries 中尚未确定归属的主题分类。existing 只供参照，不能修改已有归属。"
    "若实质相近且讨论同一问题，用 topic_id 指向 existing 的主题编号；"
    "没有匹配的已有主题时，用 label 和 description 建立新主题。"
    "同批相近的待判编号可归为一组。所有 entries 编号必须且只能出现一次。"
    '返回 JSON {"themes":[{"topic_id":1,"members":[3]},'
    '{"label":"新主题","description":"主题范围","members":[4,5]}]}。'
)
_DISTILL = (
    "综合统一主题下的所有来源，提炼可据材料使用的方法、触发条件、操作和判断参照，"
    "同时报告反例、分歧、局限和单次判断。保留对比项究竟是对象、时期、阈值还是条件。"
    "仅 targets 为已归入本主题的段落编号，其他段只供理解前后文。"
    "每项方法提供实际支持或限制方法的出处和逐字短引，作者明确观点、转述、嘉宾和身份未明分清。"
    "一次性观点只能作为单期判断，转述不能作为博主自己的判断，不得把段落数当作来源数。"
    '返回 JSON {"methods":[{"title":"名称","description":"怎样做及如何判断",'
    '"comparison":"对比参照","conditions":"条件及反例","citations":[{"source":"来源 key","index":1,'
    '"quote":"整理稿逐字短引","speaker":"博主/嘉宾/转述/归属未明","basis":"逐字归属线索",'
    '"kind":"支持/限制/反例/冲突"}]}]}。'
)
_EXTRACT = (
    "从此批已归入主题的段落提取证据。只记录各段实际提出的动作、参照、条件、反例、冲突或说话归属，"
    "不在本批归纳跨来源方法。每项保留出处与逐字短引；targets 是可引用的段号，其余段仅供前后文。"
    "逐字短引应包含同段内的否定和限定条件，不能只摘没有条件的结论。前提、参照与反例若另有目标段也分别采集。"
    '返回 JSON {"evidence":[{"source":"来源 key","index":1,"quote":"逐字短引",'
    '"speaker":"博主/嘉宾/转述/归属未明","basis":"逐字归属线索","kind":"支持/限制/反例/冲突"}]}。'
)
_VERIFY_RULES = (
    "终审一条归纳。用 passages 的实际段落全文核对 method 的名称、操作、参照和条件是否受支持，"
    "特别核对作者、转述、前后否定、数值范围、冲突、因果和建议强度。"
    "若有条件遗漏、把不同来源的不相干证据拼接、或混同转述和博主观点，supported 返回 false。"
    "仅当同一平台、同一已确认账号在至少两条独立原始材料中，均本人表达并支持同一可操作做法，"
    "repeated 返回 true。重复上传、共同转述、单纯反例或仅作参照的材料不能计数。"
)
_VERIFY = _VERIFY_RULES + '仅输出 JSON {"supported":true或false,"repeated":true或false}。'


_PRACTICE = (
    "把主题提炼成可执行的判断，不止罗列对象。description 写实际判断动作和实施前先核对的信息，"
    "comparison 写在哪些时期或情形可对照、哪些前提会令结论改变，"
    "conditions 写何种反证会改变判断及适用边界。只写原稿支持的内容，"
    "材料缺少前置核对、跨期对照或反证时，把具体缺口写进对应字段，无须为凑数补全。"
    "将同一报告或事件的重复转述与独立使用同一判断动作的实例区分开，引用支持区别的出处。"
)
_PRACTICE_VERIFY = (
    _VERIFY_RULES
    + "逐项核对判断动作、前置核对信息、跨期或情形对照、改变判断的反证，以及标记的材料缺口。"
    "不得把缺口当作原稿的结论。核对多份材料中的实际内容重叠；"
    "重复引用同一第三方报告、同一案例的复述，或同一作者重复宣读同一观点，均不构成独立复现。"
    "独立复现要求各自实际使用同一动作判断。仅出处不同、实质独立性不明时，repeated 为 false。"
    "同源材料归为同源转述；仅有一期本人观点时归为单期观点；多期互证的必要条件欠缺时归为条件不足。"
    '仅输出 JSON {"supported":true或false,"repeated":true或false,'
    '"evidence_status":"同源转述/单期观点/条件不足/独立复现"}。'
)


def _json(raw, list_key=None):
    raw = raw.strip()
    if raw.startswith("```") and raw.endswith("```") and "\n" in raw:
        raw = raw[raw.index("\n") + 1:-3]
    result = json.loads(raw)
    if not isinstance(result, dict) or list_key and not isinstance(result.get(list_key), list):
        raise ValueError("分类蒸馏模型返回的 JSON 结构有误")
    return result


def _string(value, field):
    if not isinstance(value, str):
        raise ValueError(f"分类蒸馏模型缺少文本字段 {field}")
    return " ".join(value.split())


def _ids(values, allowed):
    if (not isinstance(values, list) or not values
            or any(type(value) is not int or value not in allowed for value in values)
            or len(set(values)) != len(values)):
        raise ValueError("分类蒸馏模型返回了重复或不存在的材料编号")
    return sorted(values)


def _stage(checkpoint, stage, payload, compute):
    return _node(checkpoint, stage, {"protocol": TOPIC_PROTOCOL, "payload": payload}, compute)


def _budget_kind(error):
    return "output" if isinstance(error, OutputBudgetError) else "input"


def _over_budget(kind, message):
    error = OutputBudgetError if kind == "output" else InputBudgetError
    return error(message)


def _descriptor(item, **members):
    label = _string(item.get("label"), "label")
    if not label:
        raise ValueError("分类主题名称为空")
    return dict(label=label, description=_string(item.get("description"), "description"), **members)


def _paragraph_position(text, marks, group, parts):
    spans = []
    for left, right in group["spans"]:
        left, right = max(left, group["start"]), min(right, group["end"])
        piece = text[left:right]
        if piece.strip():
            spans.append((left + len(piece) - len(piece.lstrip()), left + len(piece.rstrip())))
    start, end = spans[0][0], spans[-1][1]
    location = _range_label(marks, start, end, parts)
    position = dict(location=location, timestamp=location.split(" · ", 1)[-1])
    first = bisect_right(marks, start, key=lambda mark: mark[0]) - 1
    last = bisect_right(marks, end - 1, key=lambda mark: mark[0]) - 1
    if first >= 0 and marks[first][2] is not None and marks[last][2] is not None:
        start_ms = round(marks[first][1] * 1000)
        end_ms = round(marks[last][2] * 1000)
        if 0 <= start_ms < end_ms:
            position.update(start_ms=start_ms, end_ms=end_ms)
    return position


def classify_source(chat, source, *, topic, prompt="", prepared, checkpoint=None, focus=""):
    """Return all numbered paragraphs with possibly overlapping topic assignments."""
    text, marks = _document(source)
    paragraphs, cursor = [], 0
    for index, group in enumerate(prepared["groups"], 1):
        end, paragraph = group["end"], group["text"]
        if group["start"] != cursor or not cursor < end <= len(text) or not isinstance(paragraph, str):
            raise ValueError("整理段落与原稿范围不一致，无法分类")
        if transcript_cleanup.project(group, text, cursor, end) != paragraph:
            raise ValueError("整理段落与原稿文字不一致，无法分类")
        if paragraph.strip():
            position = _paragraph_position(text, marks, group, source.get("parts", ()))
            paragraphs.append(dict(id=index, index=index, text=paragraph, **position))
        cursor = end
    if cursor != len(text):
        raise ValueError("整理稿未覆盖原稿末尾，无法分类")
    metadata = dict(_metadata(source), platform=source.get("platform"), author_id=source.get("author_id"))
    payload = dict(source=metadata, topic=topic, prompt=prompt, paragraphs=paragraphs)
    if focus:
        payload["focus"] = focus
    classified_chat = distillation_generator(chat, "draft")
    open_classification = not (topic or "").strip()

    def compute():
        if not paragraphs:
            return []
        allowed = {p["id"] for p in paragraphs}
        rule = _CLASSIFY + (_OPEN_CLASSIFICATION if open_classification else _SCOPED_CLASSIFICATION)
        if focus:
            rule += _FOCUS + (
                "每项主题另返回布尔字段 focus_match。根据所归段落的含义判断主题是否符合关注重点，"
                "同义表达也应标记为 true，无关内容标记为 false。"
            )

        def classify(**extra):
            reply = _json(_ask(classified_chat, rule, **payload, **extra), "themes")
            themes = []
            for item in reply["themes"]:
                theme = _descriptor(item, paragraph_ids=_ids(item.get("paragraph_ids"), allowed))
                if focus:
                    theme["focus_match"] = item.get("focus_match")
                themes.append(theme)
            return themes

        def issues(themes):
            missing = (allowed.difference(pid for item in themes for pid in item["paragraph_ids"])
                       if open_classification else set())
            invalid_matches = sum(type(item["focus_match"]) is not bool for item in themes) if focus else 0
            return missing, invalid_matches

        themes = classify()
        missing, invalid_matches = issues(themes)
        if missing or invalid_matches:
            correction = {}
            if missing:
                rule += "上次遗漏了 missing_paragraph_ids。重新检查整稿，并返回覆盖所有段落的完整分类。"
                correction["missing_paragraph_ids"] = sorted(missing)
            if invalid_matches:
                rule += "上次有主题缺少有效的 focus_match。重新返回完整分类，每项使用 JSON 布尔值 true 或 false。"
            themes = classify(**correction)
            missing, invalid_matches = issues(themes)
        if invalid_matches:
            raise ValueError(f"{source['key']} 的分类仍有 {invalid_matches} 个主题缺少有效的布尔关注标记（focus_match）")
        if missing:
            raise ValueError(f"{source['key']} 的开放分类仍有 {len(missing)} 个非空段落未归类")
        return themes

    try:
        identity = dict(payload, require_focus_match=True) if focus else payload
        themes = _stage(checkpoint, "topic_classify_whole", identity, compute)
    except InputBudgetError as exc:
        raise InputBudgetError(f"{source['key']} 的整篇整理稿超出分类可用输入预算：{exc}") from exc
    except OutputBudgetError as exc:
        raise OutputBudgetError(f"{source['key']} 的整篇分类结果超出输出预算：{exc}") from exc
    return dict(source=metadata, paragraphs=paragraphs, themes=themes)


def reconcile_topics(chat, topic, classifications, *, checkpoint=None, focus=""):
    """Reconcile completed classification labels, preserving every source and paragraph link."""
    merge_chat = distillation_generator(chat, "merge")
    leaves = {}
    focus_leaves = set()
    entries = []
    rule = _RECONCILE + (_FOCUS if focus else "")
    for classified in classifications:
        key = classified["source"]["key"]
        for item in classified["themes"]:
            ordinal = len(entries) + 1
            entries.append(_descriptor(item, leaf_ids=[ordinal]))
            leaves[ordinal] = (key, item["paragraph_ids"])
            if focus and item.get("focus_match") is True:
                focus_leaves.add(ordinal)

    def ask_groups(stage, prompt, ids, groups=None):
        payload = dict(topic=topic, entries=[_descriptor(entries[i - 1], id=i) for i in ids])
        if focus:
            payload["focus"] = focus
        if groups is not None:
            payload["existing"] = [_descriptor(row, id=i) for i, row in enumerate(groups, 1)]

        def compute():
            try:
                response = _json(_ask(merge_chat, prompt, **payload), "themes")
            except ModelBudgetError as exc:
                if len(ids) == 1:
                    raise _over_budget(_budget_kind(exc), f"主题归并编号 {ids[0]} 及已有主题超出模型补判预算") from exc
                return {"split": _budget_kind(exc)}
            allowed = set(ids)
            themes = []
            for item in response["themes"]:
                if not isinstance(item, dict) or not isinstance(item.get("members"), list):
                    continue
                members = [i for i in item["members"] if type(i) is int and i in allowed]
                if groups is not None and "topic_id" in item:
                    target = item["topic_id"]
                    if type(target) is not int or not 0 < target <= len(groups):
                        continue
                    themes.append(dict(topic_id=target, members=members))
                else:
                    try:
                        themes.append(_descriptor(item, members=members))
                    except ValueError:
                        continue
            counts = Counter(i for row in themes for i in row["members"])
            unique = []
            for row in themes:
                members = sorted(i for i in row["members"] if counts[i] == 1)
                if members:
                    unique.append(dict(row, members=members))
            if len(ids) == 1 and not unique:
                raise ValueError(f"主题归并未完整覆盖各来源分类：编号 {ids[0]} 补判后仍无唯一归属")
            return {"themes": unique}

        return _stage(checkpoint, stage, payload, compute)

    def apply(groups, response, pending):
        fixed = set()
        for row in response.get("themes", []):
            members = row["members"]
            fixed.update(members)
            if "topic_id" in row:
                groups[row["topic_id"] - 1]["leaf_ids"].extend(members)
            else:
                groups.append(_descriptor(row, leaf_ids=list(members)))
        return [i for i in pending if i not in fixed]

    def repair(groups, ids):
        if not ids:
            return
        result = ask_groups("topic_reconcile_repair", _REPAIR_RECONCILE + (_FOCUS if focus else ""),
                            ids, groups)
        remaining = apply(groups, result, ids)
        if not remaining:
            return
        middle = max(1, len(remaining) // 2)
        repair(groups, remaining[:middle])
        repair(groups, remaining[middle:])

    def seed(ids):
        if len(ids) < 2:
            return [_descriptor(entries[i - 1], leaf_ids=[i]) for i in ids], []
        result = ask_groups("topic_reconcile", rule, ids)
        if result.get("split"):
            if len(ids) == 2:
                raise _over_budget(result["split"], "两项分类摘要仍超出模型归并预算")
            middle = len(ids) // 2
            groups, remaining = seed(ids[:middle])
            return groups, remaining + ids[middle:]
        groups = []
        pending = apply(groups, result, ids)
        return groups, pending

    reconciled, pending = seed(list(leaves))
    # shortcut: 补判先限制每批编号数，若模型仍漏项或超预算再拆分。
    for offset in range(0, len(pending), 32):
        repair(reconciled, pending[offset:offset + 32])
    if sorted(i for group in reconciled for i in group["leaf_ids"]) != sorted(leaves):
        raise ValueError("主题归并未完整覆盖各来源分类")
    for group in reconciled:
        group["leaf_ids"].sort()
    reconciled.sort(key=lambda row: row["leaf_ids"][0])
    if focus_leaves:
        reconciled.sort(key=lambda item: focus_leaves.isdisjoint(item["leaf_ids"]))
    topics = []
    for index, item in enumerate(reconciled, 1):
        members = {}
        for leaf in item["leaf_ids"]:
            key, paragraph_ids = leaves[leaf]
            members.setdefault(key, set()).update(paragraph_ids)
        topics.append(_descriptor(item, id=f"T{index}",
                                  members=[dict(source=key, paragraph_ids=sorted(members[key])) for key in members]))
    return topics


def _passages(group, classifications):
    by_source = {item["source"]["key"]: item for item in classifications}
    result = []
    for member in group["members"]:
        classified = by_source[member["source"]]
        targets = set(member["paragraph_ids"])
        paragraphs = classified["paragraphs"]
        for position, paragraph in enumerate(paragraphs):
            if paragraph["index"] in targets:
                result.append(dict(
                    source=classified["source"], target=paragraph["index"],
                    paragraphs=paragraphs[max(0, position - 2):position + 3],
                ))
    return result


def _documents(passages):
    documents = {}
    for passage in passages:
        source = passage["source"]
        entry = documents.setdefault(source["key"], dict(source=source, targets=[], paragraphs={}))
        entry["targets"].append(passage["target"])
        for paragraph in passage["paragraphs"]:
            entry["paragraphs"][paragraph["index"]] = paragraph
    return [dict(row, paragraphs=[row["paragraphs"][index] for index in sorted(row["paragraphs"])])
            for row in documents.values()]


def _citation(cited, passage_by_ref):
    key, index = cited.get("source"), cited.get("index")
    if not isinstance(key, str) or type(index) is not int:
        return None
    passage = passage_by_ref.get((key, index))
    if passage is None:
        return None
    paragraph = next(item for item in passage["paragraphs"] if item["index"] == index)
    quote = cited.get("quote")
    if not isinstance(quote, str) or len(quote.strip()) < 2 or quote not in paragraph["text"]:
        return None
    speaker, basis = paragraph_evidence._attribution(cited, passage["paragraphs"], passage["source"].get("up", ""))
    return dict(source=key, index=index, timestamp=paragraph["timestamp"], quote=quote,
                speaker=speaker, basis=basis, kind=cited.get("kind", ""))


def _for_topic(chat, corpus_topic, group, classifications, transcripts, checkpoint, focus, enhanced):
    passages = _passages(group, classifications)
    details = dict(id=group["id"], title=group["label"], summary=group["description"], methods=[],
                   evidence=[], rejected=0, review_over_budget=0)
    if not passages:
        return details
    heading = dict(topic=corpus_topic, theme=_descriptor(group))
    if focus:
        heading["focus"] = focus
    merge_chat = distillation_generator(chat, "merge")
    review_chat = distillation_generator(chat, "evidence")
    lookup = {(p["source"]["key"], p["target"]): p for p in passages}

    def budgeted(stage, task, payload, key):
        payload = dict(heading, **payload)
        if enhanced:
            payload["methodology_recipe"] = "topic-methodology-v2"
            if key == "methods":
                task += _PRACTICE
            else:
                task += "优先保留实际判断动作、实施前先核对的信息、跨期或情形差异和会改变判断的反证，以及第三方材料名称或同一案例标识。"
        if focus:
            task += _FOCUS
        def compute():
            try:
                return _json(_ask(merge_chat, task, **payload), key)
            except ModelBudgetError as exc:
                return {"split": _budget_kind(exc)}
        return _stage(checkpoint, stage, payload, compute)

    def identify(items):
        result = budgeted("topic_extract_evidence", _EXTRACT, dict(documents=_documents(items)), "evidence")
        if not result.get("split"):
            allowed = {(p["source"]["key"], p["target"]): p for p in items}
            return [citation for row in result["evidence"]
                    if (citation := _citation(row, allowed)) is not None]
        if len(items) == 1:
            raise _over_budget(result["split"], f"主题 {group['label']} 的单段证据提取超出模型预算")
        middle = len(items) // 2
        return identify(items[:middle]) + identify(items[middle:])

    draft = budgeted("topic_distill", _DISTILL, dict(documents=_documents(passages)), "methods")
    if draft.get("split"):
        excerpts = identify(passages)
        rule = ("这次输入是同一主题全部材料提取的逐字证据。使用其中的 source、index 和 quote，"
                "结合全部证据归纳，保留冲突、限制和单例。") + _DISTILL
        draft = (budgeted("topic_synthesize_evidence", rule, dict(excerpts=excerpts), "methods")
                 if excerpts else {"methods": []})
        if draft.get("split"):
            raise _over_budget(draft["split"], f"主题 {group['label']} 的跨来源证据归并超出模型预算")

    methods, evidence = details["methods"], details["evidence"]
    for candidate in draft["methods"]:
        method = {field: _string(candidate.get(field), field)
                  for field in ("title", "description", "comparison", "conditions")}
        if not method["title"] or not method["description"] or not isinstance(candidate.get("citations"), list):
            raise ValueError("蒸馏方法缺少名称、做法或引用列表")
        citations = [_citation(cited, lookup) for cited in candidate["citations"]]
        if not citations or None in citations:
            details["rejected"] += 1
            continue
        related = list({(c["source"], c["index"]): lookup[c["source"], c["index"]] for c in citations}.values())
        payload = dict(method=dict(method, citations=citations), passages=_documents(related))
        if enhanced:
            payload["methodology_recipe"] = "topic-methodology-v2"

        def verify():
            try:
                return _json(_ask(review_chat, _PRACTICE_VERIFY if enhanced else _VERIFY, **payload))
            except ModelBudgetError:
                # A finding spanning several passages cannot pass on separate partial reviews.
                return {"over_budget": True}

        review = _stage(checkpoint, "topic_verify_method", payload, verify)
        if review.get("supported") is not True:
            details["rejected"] += 1
            details["review_over_budget"] += int(review.get("over_budget") is True)
            continue
        ids, keys, by_account = [], set(), {}
        for citation in citations:
            match = next((item for item in evidence if all(item[k] == v for k, v in citation.items())), None)
            if match is None:
                match = dict(citation, id=f"{group['id']}-E{len(evidence) + 1}")
                evidence.append(match)
            if match["id"] not in ids:
                ids.append(match["id"])
            keys.add(citation["source"])
            metadata = lookup[citation["source"], citation["index"]]["source"]
            account = (metadata.get("platform"), metadata.get("author_id"))
            if all(account) and citation["speaker"] == "博主" and citation["kind"] == "支持":
                by_account.setdefault(account, set()).add(transcripts[citation["source"]])
        repeated = review.get("repeated") is True and any(len(keys) > 1 for keys in by_account.values())
        status = ("同一博主多期复现" if repeated else
                  "多来源参照，博主复现未确认" if len(keys) > 1 else "单期材料")
        if enhanced:
            assessed = review.get("evidence_status")
            repeated = repeated and assessed == "独立复现"
            status = ("同一博主独立复现" if repeated else
                      "同源转述" if assessed == "同源转述" else
                      "单期观点" if len(keys) == 1 and assessed == "单期观点" else "复现条件不足")
        methods.append(dict(method, evidence_ids=ids, status=status, applicable=repeated))
    return details


def _markdown(details):
    blocks = ["## 可用规则"]
    if not details:
        blocks.append("没有与研究主题有关的分类段落。")
    for topic in details:
        blocks.append(f"### {topic['title']}")
        if topic["summary"]:
            blocks.append(topic["summary"])
        evidence = {item["id"]: item for item in topic["evidence"]}
        if not topic["methods"]:
            blocks.append("暂无通过证据核对的方法。")
        if topic["review_over_budget"]:
            blocks.append(f"有 {topic['review_over_budget']} 条候选的完整终审超出模型预算。")
        for method in topic["methods"]:
            lines = [f"**{method['title']} · {method['status']}**", method["description"]]
            if method["comparison"]:
                lines.append(f"判断参照：{method['comparison']}")
            if method["conditions"]:
                lines.append(f"适用边界与反例：{method['conditions']}")
            for ref in method["evidence_ids"]:
                item = evidence[ref]
                lines.append(f"- [{item['source']}] 第 {item['index']} 段 · {item['timestamp']} · "
                             f"{item['speaker']} · 「{item['quote']}」")
            blocks.append("\n".join(lines))
    return "\n\n".join(blocks)


def distill_topics(chat, topic, classifications, topics, *, checkpoint=None, coverage_out=None, focus="",
                   enhanced=False):
    transcripts = {row["source"]["key"]: "".join("".join(p["text"].split()) for p in row["paragraphs"])
                   for row in classifications}
    details = [_for_topic(chat, topic, group, classifications, transcripts, checkpoint, focus, enhanced)
               for group in topics]
    if coverage_out is not None:
        count = sum(len(item["evidence"]) for item in details)
        applicable = [dict(item, summary="", review_over_budget=0,
                           methods=[method for method in item["methods"] if method["applicable"]])
                      for item in details]
        applicable = [item for item in applicable if item["methods"]]
        coverage_out.update(topic_details=details, segments=len(classifications), evidence=count,
                            rejected=sum(item["rejected"] for item in details), applicable=bool(applicable),
                            review_over_budget=sum(item["review_over_budget"] for item in details),
                            apply_content=_markdown(applicable) if applicable else "")
    return _markdown(details)
