"""按整理稿段号核对候选结论，保留通过的依据和未通过的具体原因。"""
from __future__ import annotations

import hashlib
import json
import re

from .text_model import ModelBudgetError


PROTOCOL = "clean-paragraphs-v1"
CARD_HEADINGS = ("元信息", "核心概念", "原理与机制", "操作方法", "例子与反例", "对比与选型", "练习与自检", "术语表")
_KINDS = ("支持", "反例", "适用限制", "冲突")
_SPEAKERS = ("博主", "嘉宾", "转述", "归属未明")
REVIEW_RULE = (
    "逐条核对整理稿依据。paragraphs 是本次所选整理稿的段落，只有其 text 可作为内容依据。"
    "note 是待审草稿，不能为自己提供依据。[C编号] 标注每个候选，包括可能含独立判断的标题。"
    "对每个候选中的各个独立主张分别作判断；问题连同答案、概念连同定义核对。保留有教学意义的具体内容。"
    "允许同义、概括、标点和断句变化，不要求逐字引用。核对谁在说什么、肯否、数值、比较方向、范围、"
    "前提、因果和建议强度，结合前后文；把“成本较高时可考虑减仓”写成“应当减仓”须判依据不足，"
    "不可悄悄改写成正确命题后给原候选通过。依据不足须指出缺了什么或与哪段冲突。"
    "非标准标题若只起组织作用且不含主张，可单列 verdict=栏目标题、reason 说明。"
    "上传者不一定是讲者，不得凭来源元信息认定博主。材料中明确说话者身份才填相应标签，basis 摘录该处称呼或自我介绍，"
    "否则填归属未明、basis 为空。支持的每项绑定最少必要的真实段号，至少一个来自当前段(context_only 不为 true)，"
    "并在 reason 说明哪些内容支持该结论。特别注意原笔记漏掉的限制、反例、冲突，额外发现的条目用 candidate_id:null。"
    "仅返回一个 JSON 对象。status 取有证据、证据不足或主题无关；无条目时填具体 reason 和空 items。"
    'items 每项形如 {"candidate_id":1,"claim":"待核对的单项主张","verdict":"支持或依据不足",'
    '"paragraph_ids":[1],"reason":"依据或不足","kind":"支持/反例/适用限制/冲突",'
    '"speaker":"博主/嘉宾/转述/归属未明","basis":"","section":"知识卡栏目"}。'
    "verdict 表示整理稿能否支持 claim，kind 表示该项在蒸馏中的作用；原稿明确给出的反例也可判为支持。"
    "knowledge 模式 section 使用 " + "、".join(CARD_HEADINGS) + "。不要返回逐字引文。"
)
RESEARCH_RULE = (
    "直接从 paragraphs 的整理稿文字提取与 topic 相关的观点、操作方法、条件和反例。"
    "为每一项给出简洁的 claim 和支持理由，保留原文肯否、数值、必要条件及建议强度。"
    "paragraph_ids 列出实际支持项的段号，至少一段必须来自当前片段（context_only 不为 true）。"
    "research_assignments 按段号提供已确认的发言者。本人明确主张填 explicit，依据本人发言归纳填 inferred。"
    "身份不明、提问或转述填 unknown；不能把被提及的人当作发言者。"
    "输出一个 JSON 对象，status 取有证据、证据不足或主题无关，空结果在 reason 说明原因。"
    'items 的结构为 [{"candidate_id":null,"claim":"具体观点","paragraph_ids":[1],"verdict":"支持",'
    '"reason":"简短依据","kind":"支持/反例/适用限制/冲突","speaker":"归属未明","basis":"",'
    '"attribution":"explicit/inferred/unknown","section":"知识卡栏目"}]。'
    "section 可选" + "、".join(CARD_HEADINGS) + "。"
)


def _number_note(note):
    numbered, candidates = [], {}
    section = "核心概念"
    for line in note.splitlines():
        stripped = line.strip()
        heading = re.fullmatch(r"#{1,6}\s+(.+)", stripped)
        title = heading[1].strip() if heading else ""
        if title in CARD_HEADINGS:
            section = title
        elif (stripped and not re.fullmatch(r"[\s|:\-_*~=]+", stripped)
              and stripped.strip("-* >。#") not in ("未提及", "文稿未说明", "无")):
            number = len(candidates) + 1
            candidates[number] = (stripped, section)
            line = f"[C{number}] {line}"
        numbered.append(line)
    return "\n".join(numbered), candidates


def _response(raw):
    if not isinstance(raw, str):
        raise ValueError("模型应返回 JSON 文本")
    fenced = re.fullmatch(r"```(?:json)?\s*\n(.*?)\n```", raw.strip(), re.I | re.S)
    reply = json.loads(fenced[1] if fenced else raw)
    if (not isinstance(reply, dict) or reply.get("status") not in ("有证据", "证据不足", "主题无关")
            or not isinstance(reply.get("items"), list)):
        raise ValueError("模型应返回 status 和 items 数组")
    return reply


def _text(value, limit):
    return " ".join(value.split()) if isinstance(value, str) and 0 < len(value.strip()) <= limit else ""


_LAYOUT = re.compile(r"[\s，,。.:：、；;！？!?“”‘’]")


def _attribution(item, selected, owner):
    speaker = item.get("speaker", "归属未明")
    basis = _text(item.get("basis"), 200)
    # 身份线索只决定能否归属讲者；不能因此丢弃内容本身。
    clue = _LAYOUT.sub("", basis)
    if (speaker not in _SPEAKERS or speaker == "归属未明" or not clue
            or not any(clue in _LAYOUT.sub("", p["text"]) for p in selected)):
        return "归属未明", ""
    if speaker == "博主" and not (re.search(r"博主|UP主|上传者|视频作者", clue, re.I) or (owner and owner in clue)):
        return "归属未明", ""
    return speaker, basis


def request_data(mode, source, topic, numbered_note, paragraphs):
    data = dict(mode=mode, source={k: source.get(k, "") for k in ("key", "title", "up")},
                topic=topic, note=numbered_note,
                paragraphs=[{k: p[k] for k in ("id", "text", "location", "context_only") if k in p} for p in paragraphs])
    if "research_people" in source:
        people = source["research_people"]
        data.pop("note")
        data["research_assignments"] = {
            str(p["id"]): people.get(str(p["id"]), people.get("*"))
            for p in paragraphs
        }
    return data


def extract_batches(ask, mode, source, segment, paragraphs, note, topic, checkpoint):
    """整篇核对超出预算时，只拆候选，每批仍可检索全稿证据。"""
    numbered, candidates = _number_note(note)

    def check(batch_note, batch_candidates, split=False):
        def compute():
            try:
                return _extract(ask, mode, source, segment, paragraphs, batch_note, batch_candidates, topic, split)
            except ModelBudgetError:
                if len(batch_candidates) < 2:
                    raise
                return {"split": True}
        result = checkpoint(batch_note, compute)
        if "split" not in result:
            yield result
            return
        entries = list(batch_candidates.items())
        mid = len(entries) // 2
        for entries in (entries[:mid], entries[mid:]):
            batch = dict(entries)
            lines = "\n".join(f"[C{number}] {claim}" for number, (claim, _) in entries)
            yield from check(lines, batch, split=True)

    first, *rest = check(numbered, candidates)
    if not rest:
        return first
    items = {item["id"]: item for record in (first, *rest) for item in record["items"]}
    rejected = [item for record in (first, *rest) for item in record["rejected"]]
    used = {pid for item in items.values() for pid in item["paragraph_ids"]}
    status = ("有证据" if items else "主题无关" if all(r["status"] == "主题无关" for r in (first, *rest))
              else "证据不足")
    return dict(first, status=status, reason="" if items else first["reason"],
                items=list(items.values()), rejected=rejected,
                paragraphs=[p for p in paragraphs if p["id"] in used])


def extract(ask, mode, source, segment, paragraphs, note, topic):
    numbered, candidates = _number_note(note)
    return _extract(ask, mode, source, segment, paragraphs, numbered, candidates, topic)


def _extract(ask, mode, source, segment, paragraphs, numbered, candidates, topic, split=False):
    """模型负责语义判断，程序验证所选段落确实存在，并逐项登记漏审和不足。"""
    by_id = {p["id"]: p for p in paragraphs}
    data = request_data(mode, source, topic, numbered, paragraphs)
    rule = RESEARCH_RULE if "research_assignments" in data else REVIEW_RULE
    if split:
        rule += "这是候选子批次。只核对 note 中列出的编号，不重复扩写其他判断。独立反例和限定应归入对应的候选。"
    for attempt in range(2):
        raw = ask(rule, **data)
        try:
            reply = _response(raw)
            break
        except (ValueError, RecursionError) as exc:
            if attempt:
                raise ValueError(f"{source['key']} · {segment} 的整理稿核对响应格式错误：{exc}") from exc
            data["correction"] = "上次响应格式错误。请返回包含 status、items 的有效 JSON，对每个编号候选作判断。"

    accepted, rejected, covered, used = {}, [], set(), set()
    for index, item in enumerate(reply["items"], 1):
        if not isinstance(item, dict):
            rejected.append(dict(claim=f"模型返回的第 {index} 项", reason="条目不是有效对象。"))
            continue
        number = item.get("candidate_id")
        linked = type(number) is int and number in candidates
        claim = _text(item.get("claim"), 1000)
        if linked:
            covered.add(number)
        label = claim or (candidates[number][0] if linked else f"模型返回的第 {index} 项")
        reason = _text(item.get("reason"), 1000)
        ids = item.get("paragraph_ids")
        if "candidate_id" not in item or (number is not None and not linked):
            issue = "候选编号无效，无法确定审核的是哪条结论。"
        elif not claim:
            issue = "未给出可审核的具体结论，或结论超长。"
        elif (item.get("verdict") == "栏目标题" and linked and candidates[number][0].startswith("#") and reason):
            continue
        elif item.get("verdict") == "依据不足":
            issue = reason or "内容校验模型判为依据不足，但未说明原因。"
        elif item.get("verdict") != "支持" or not reason:
            issue = "缺少明确的语义核对结论或支持理由。"
        elif reply["status"] != "有证据":
            issue = "片段和条目的审核结论矛盾。"
        elif item.get("kind") not in _KINDS:
            issue = "未标明有效的证据类别。"
        elif not isinstance(ids, list) or not ids or any(type(i) is not int or i not in by_id for i in ids):
            issue = "缺少依据段号或段号不属于本次整理稿。"
        elif all(by_id[i].get("context_only") for i in ids):
            issue = "只引用了邻段上下文，当前片段没有对应依据。"
        else:
            issue = ""
        if issue:
            rejected.append(dict(claim=label, reason=issue))
            continue
        ids = sorted(set(ids))
        selected = [by_id[i] for i in ids]
        speaker, basis = _attribution(item, selected, source.get("up"))
        identity = [PROTOCOL, source["key"], segment, ids, item["kind"], claim, speaker]
        eid = "E-" + hashlib.sha256(json.dumps(identity, ensure_ascii=False).encode()).hexdigest()[:16]
        entry = dict(id=eid, kind=item["kind"], claim=claim, speaker=speaker, basis=basis, reason=reason,
                     paragraph_ids=ids, location="；".join(f"整理稿第 {p['id']} 段 · {p['location']}" for p in selected),
                     quote=next(p["text"] for p in selected if not p.get("context_only"))[:240])
        if "research_assignments" in data:
            people = [data["research_assignments"][str(pid)] for pid in ids]
            attribution = item.get("attribution")
            if (attribution in ("explicit", "inferred") and people[0]
                    and all(person == people[0] for person in people)):
                entry.update(person_id=people[0]["id"], person_name=people[0]["name"], attribution=attribution)
            else:
                entry["attribution"] = "unknown"
        if mode == "knowledge":
            section = item.get("section")
            fallback_section = candidates[number][1] if linked else "核心概念"
            entry["section"] = section if section in CARD_HEADINGS else fallback_section
        accepted[eid] = entry
        used.update(ids)

    reason = _text(reply.get("reason"), 1000)
    for number, (claim, _) in candidates.items():
        if number not in covered:
            rejected.append(dict(claim=claim, reason=reason if not reply["items"] and reason else
                                 "模型未逐项核对这条候选，无法确认整理稿是否支持。"))
    status = "有证据" if accepted else "主题无关" if reply["status"] == "主题无关" else "证据不足"
    return dict(key=source["key"], protocol=PROTOCOL, segment=segment, status=status,
                reason="" if accepted else reason or "本段没有通过整理稿语义核对的条目。",
                items=list(accepted.values()), rejected=rejected,
                paragraphs=[{k: p[k] for k in ("id", "text", "location")} for p in paragraphs if p["id"] in used])
