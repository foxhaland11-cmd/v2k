"""按原文定位逐段证据，并在归并后单独保留反例、局限和未采用的证据。"""
from __future__ import annotations

import hashlib
import json
import re

from .quote_locator import QuoteLocator
from . import quote_search
from .paragraph_evidence import PROTOCOL as QUOTE_PROTOCOL

_KINDS = {"支持", "反例", "适用限制", "冲突"}
_SPEAKERS = {"博主", "嘉宾", "转述", "归属未明"}
_BOUNDARIES = _KINDS - {"支持"}
_ID = re.compile(r"\bE-[0-9a-f]{16}\b", re.ASCII)
_BV_QUOTE = re.compile(r'[\[【]`?([A-Za-z0-9_]+)`?[\]】][ ：:\s]*[「“"]([^」”"\n]{2,200})[」”"]')
_INDEX = "\n\n## 附录 · 逐段证据索引\n"
_CONFIRMED = "【跨视频博主证据】"
_SINGLE = "【单视频启发式】"
_RESEARCH_CONFIRMED = "【跨独立来源】"
_RESEARCH_SINGLE = "【待进一步验证的规则】"
_RESEARCH_BACKGROUND = "【仅作背景或边界】"
PRESERVE_IDS = (
    "每条判断、概念或方法单独写一个 Markdown 列表项，在同一项标出用于该判断的证据 ID（如〔E-…〕），"
    "只使用输入中真实存在的 ID，不缩写也不改写。合并同义项仍保留各来源的 ID。"
    "明确关联能限制或反驳该判断的证据 ID，即使只出现过一次也须保留。"
    "可用自己的话表达，保留否定、数量和适用条件，以编号指向已核对的依据。"
    "对同名异义、矛盾和单视频案例分别标明其适用范围。只有明确归属博主的支持证据才可证明博主采用该方法。"
)
_EXTRACT = (
    "核对 transcript 当前片段，它是未经整理的原文。note 是依据整理稿产生的候选笔记，可能改过断句，不可当作原句引用。"
    "独立扫描原文中与 topic 有关的关键判断、"
    "反例、适用限制和冲突，特别核对片段末尾以及候选笔记漏掉的限制。根据 mode 提取博主方法或知识证据。"
    "只输出 JSON 对象，不输出 Markdown。"
    "有证据时结构为 {\"status\":\"有证据\",\"items\":[{\"kind\":\"支持/反例/适用限制/冲突\","
    "\"speaker\":\"博主/嘉宾/转述/归属未明\",\"basis\":\"原文中确认发言归属的短引，无法确认填空\","
    "\"claim\":\"支持或限制的具体结论、条件\",\"quote\":\"当前 transcript 中逐字连续的不含时间标签的短引\"}]}。"
    "kind 和 speaker 各选一个值。先根据判断的含义和前后文找到出处，再从那里摘录实际原话（最多200字符）。"
    "相邻字幕可连续引用，忽略时间标签、换行和排版空格，保留实际字词、标点、否定和限定，不得跳过中间的发言。"
    "before 和 after 是相邻原稿，帮助判断上下文；短引起点须在 transcript，结尾可延伸到 after。"
    "重复原句须填 anchor，摘录含该句且能用前后文区分出处的一段原话；不能唯一定位就说明。不得根据上传者姓名猜测谁在发言。"
    "没有与主题有关的内容时用 status=主题无关；内容涉及主题但没有可核实依据时用 status=证据不足。"
    "这两种情况 items 为空数组，必须用 reason 说明具体原因。"
)


def _field(item, name, limit, prefix=""):
    value = item.get(name)
    if not isinstance(value, str) or not value.strip() or len(value.strip()) > limit:
        raise ValueError(f"{prefix}证据字段 {name} 为空或超过 {limit} 字符")
    return value.strip()


class _QuoteIssue(ValueError):
    def __init__(self, index, item, reason):
        self.item = item
        if "无法逐字定位" not in reason:
            reason = f"短引「{' '.join(item['quote'].split())[:60]}」无法逐字定位。{reason}"
        super().__init__(f"第 {index} 条：{reason}")


def _decode(raw):
    response = raw.strip()
    fenced = re.fullmatch(r"```(?:json)?\s*\n(.*?)\n```", response, re.DOTALL | re.IGNORECASE)
    data = json.loads(fenced[1] if fenced else response)
    if not isinstance(data, dict) or not isinstance(data.get("items"), list):
        raise ValueError("片段证据缺少 items 数组")
    return data


def _verify(data, key, owner, segment, locator, region, *, offset=None, label_for=None, previous=None):
    status = data.get("status")
    record = {"key": key, "segment": segment, "status": status, "reason": "", "items": []}
    if status in ("主题无关", "证据不足") and not data["items"]:
        record["reason"] = _field(data, "reason", 500)
        return record
    if status != "有证据" or not data["items"]:
        raise ValueError("片段证据状态与条目不一致")
    seen = {}
    core = locator.raw[region[0]:region[1]]
    for index, item in enumerate(data["items"], 1):
        prefix = f"第 {index} 条："
        if (not isinstance(item, dict) or not isinstance(item.get("kind"), str) or item["kind"] not in _KINDS
                or not isinstance(item.get("speaker"), str) or item["speaker"] not in _SPEAKERS):
            raise ValueError(prefix + "证据类别或说话人标签无效")
        # 粘贴多行字幕时，时间标签不占发言的 200 字限额。
        quote = _field(item, "quote", 2000, prefix)
        anchor = item.get("anchor") or ""
        review = data.get("quote_review")
        if not anchor and previous and previous.get("quote") == quote and isinstance(review, dict):
            anchor = review.get("anchor") or ""
        if not isinstance(anchor, str) or len(anchor) > 500:
            raise ValueError(prefix + "证据字段 anchor 超过500字符或无效")
        try:
            match = locator.locate(quote, anchor, start_range=region)
        except ValueError as exc:
            raise _QuoteIssue(index, item, str(exc)) from exc
        start, end, quote = match.start - region[0], match.end - region[0], match.text
        if len(" ".join(quote.split())) > 200:
            raise ValueError(prefix + "原文发言超过200字符，请缩短引文")
        claim = _field(item, "claim", 300, prefix)
        if previous and previous.get("claim") == claim:
            conflict = quote_search.claim_conflict(previous, quote, claim)
            if conflict:
                raise ValueError(prefix + conflict)
        speaker, basis = item["speaker"], item.get("basis", "")
        if not isinstance(basis, str) or not basis.strip() or len(basis) > 200:
            speaker, basis = "归属未明", ""
        elif basis not in core:
            try:
                basis = locator.locate(basis, start_range=region).text
            except ValueError:
                speaker, basis = "归属未明", ""
        if speaker == "博主" and not ((owner and owner in basis) or re.search(r"博主|UP主|上传者|视频作者", basis, re.I)):
            speaker, basis = "归属未明", ""
        identity = json.dumps([key, segment, start, quote, item["kind"]], ensure_ascii=False)
        eid = "E-" + hashlib.sha256(identity.encode()).hexdigest()[:16]
        if eid in seen:
            existing = seen[eid]
            if claim not in existing["claim"].split("\n"):
                existing["claim"] += "\n" + claim
            if speaker != existing["speaker"]:
                existing.update(speaker="归属未明", basis="")
            continue
        position = f"{segment}，段内字符 {start + 1}–{end}"
        location = position
        if label_for is not None:
            location = label_for(start, end)
        elif match.timestamp:
            location = f"{match.timestamp}，{position}"
        elif not re.search(r"无时间戳|\d+:\d{2}", segment):
            location = f"无时间戳，{position}"
        entry = dict(id=eid, kind=item["kind"], claim=claim, speaker=speaker, basis=basis,
                     quote=quote, start=start, end=end, location=location)
        if offset is not None:
            entry.update(source_start=offset + start, source_end=offset + end)
        seen[eid] = entry
        record["items"].append(entry)
    return record


def recheck(record, source, raw, before, after, offset, label_for):
    """续跑时用旧证据的原始位置重验；通过可复用，不合规则只重抽本段。"""
    if record.get("status") != "有证据":
        return None
    items = []
    for item in record["items"]:
        a, b = item["start"], item["end"]
        if not (0 <= a < b <= len(raw)) or raw[a:b] != item["quote"]:
            return None
        items.append(dict(item, anchor=raw[max(0, a-120):b+120]))
    try:
        verified = _verify(dict(status="有证据", items=items), source["key"], source.get("up"), record["segment"],
                           QuoteLocator(before + raw + after), (len(before), len(before) + len(raw)),
                           offset=offset, label_for=label_for)
    except ValueError:
        return None
    spans = [(i["start"], i["end"]) for i in verified["items"]]
    return verified if spans == [(i["start"], i["end"]) for i in items] else None


def extract(ask, mode, source, segment, transcript, note, topic, *, before="", after="", offset=None, label_for=None):
    """只在模型返回格式或短引无效时纠正一次；接口/预算错误交给上层针对该片段处理。"""
    data = dict(mode=mode, source={k: source.get(k, "") for k in ("key", "title", "up")},
                topic=topic, transcript=transcript, note=note)
    if before or after:
        data.update(before=before, after=after)
    locator = QuoteLocator(before + transcript + after)
    region = (len(before), len(before) + len(transcript))
    previous = None
    for attempt in range(2):
        raw = ask(_EXTRACT + (quote_search.SEARCH_RULE if previous else ""), **data)
        difference = ""
        try:
            reply = _decode(raw)
            if previous:
                difference = quote_search.review_difference(reply, previous, locator, region)
            record = _verify(reply, source["key"], source.get("up"), segment, locator, region,
                             offset=offset, label_for=label_for, previous=previous)
            if difference:
                record["quote_review"] = difference
            elif previous and not record["items"]:
                record["quote_review"] = f"未能从上下文确认拟引「{previous['quote']}」的唯一原句。"
            return record
        except (ValueError, TypeError, RecursionError) as exc:
            reason = (f"返回的 JSON 格式无效（行 {exc.lineno}，列 {exc.colno}）"
                      if isinstance(exc, json.JSONDecodeError) else str(exc))
            if attempt:
                raise ValueError(f"{source['key']} 片段 {segment} 的原文证据未通过核对。{reason} {difference}".rstrip()) from exc
            if isinstance(exc, _QuoteIssue):
                previous = exc.item
                data["quote_search"] = quote_search.search_request(previous)
            data["correction"] = f"上次校验失败。{reason}。请重新提取，只引用 transcript 中能唯一定位的原句。"


def _line(record, item):
    label = "整理稿节选" if record.get("protocol") == QUOTE_PROTOCOL else "原句"
    speaker = item["speaker"]
    if "attribution" in item:
        attribution = {"explicit": "本人表达", "inferred": "研究归纳", "unknown": "归属待定"}[item["attribution"]]
        speaker = " · ".join(part for part in (item.get("person_name"), attribution, record.get("origin_id")) if part)
    return (f"〔{item['id']}〕{record['key']} · {item['location']} · {item['kind']} · {speaker}　"
            f"{' '.join(item['claim'].split())}。{label}「{' '.join(item['quote'].split())}」")


def evidence_lines(records):
    lines = []
    for record in records:
        if record["items"]:
            lines.extend(_line(record, item) for item in record["items"])
        else:
            lines.append(f"{record['key']} · {record['segment']} · {record['status']}：{record['reason']}")
    return "\n".join(lines)


def _blocks(text):
    """归并提示要求一条判断占一个列表项；普通 Markdown 段落及其续行仍作为一个块。"""
    block = []
    for line in text.splitlines():
        if not line.strip() or re.match(r"^\s*(?:#+\s|[-*+]\s|\d+[.、)]\s)", line):
            if block:
                yield "\n".join(block)
                block = []
        if line.lstrip().startswith("#"):
            yield line
        elif line.strip():
            block.append(line)
    if block:
        yield "\n".join(block)


def _method_quotes_match(block, references):
    # 引文与 ID 必须指向同一视频的同一则证据，防止正文列出 A/B 却引用 C/D。
    quotes = set(_BV_QUOTE.findall(block))
    matched, supporting = set(), set()
    for record, item in references:
        locator = QuoteLocator(item["quote"])
        pairs = set()
        for key, quote in quotes:
            if key != record["key"]:
                continue
            try:
                locator.locate(quote)
            except ValueError:
                continue
            pairs.add((key, quote))
        matched.update(pairs)
        if item["kind"] == "支持":
            if not pairs:
                return False
            supporting.add(record["key"])
    return len(supporting) >= 2 and quotes == matched


def finalize(mode, content, records, *, issues=None, headings=(), research=None, links=None):
    """证据索引穷举已提取证据，未引用的限制也进入应用材料；不假定模型已发现所有证据。"""
    if len({(r["key"], r["segment"]) for r in records}) != len(records):
        raise ValueError("归并证据出现重复片段，无法核对覆盖范围")
    checked = {item["id"]: (record, item) for record in records for item in record["items"]}
    semantic = issues is not None
    if not semantic and set(_ID.findall(content)) - checked.keys():
        raise ValueError("归并结果引用了不存在的证据 ID")
    body, weak_methods, pending, unlinked = [], [], [], 0
    in_library = in_appendix = False
    section = "正文"
    library_items = 0
    for number, block in enumerate(_blocks(content), 1):
        if block.lstrip().startswith("#") and (not semantic or block.strip("# ") in headings):
            if re.match(r"^##\s", block):
                if in_library and not library_items:
                    body.append("未提及")
                in_appendix = "附录" in block
                in_library = "可复用方法库" in block and not in_appendix
                section = block[2:].strip()
            body.append(block)
            continue
        if block.strip(" -*。") in ("未提及", "无", "文稿未说明"):
            if not in_library:
                body.append(block)
            continue
        if semantic and number in issues:
            pending.append((block, issues[number]))
            unlinked += not _ID.findall(block) or bool(set(_ID.findall(block)) - checked.keys())
            continue
        references = [checked[eid] for eid in dict.fromkeys(_ID.findall(block))]
        supporting = {rec["key"] for rec, item in references if item["kind"] == "支持"
                      and (mode == "knowledge" or item["speaker"] == "博主")}
        usable_method = False
        confirmed = supporting
        if research is not None:
            attributed = [(rec, item) for rec, item in references if item["kind"] == "支持" and item.get("person_id")]
            supporting = {rec["key"] for rec, _ in attributed}
            confirmed = {rec["origin_id"] for rec, _ in attributed if rec.get("origin_id")}
        if semantic and mode == "knowledge" and in_library and len(supporting) < 2:
            pending.append((block, "可复用方法至少需要两篇不同视频的整理稿分别支持，此条不足两篇。"))
            continue
        if research is not None and mode == "knowledge" and in_library and len(confirmed) < 2:
            pending.append((block, "可复用方法至少需要两个已核实的独立原始来源支持。"))
            continue
        if not semantic and mode == "knowledge" and in_library and not _method_quotes_match(block, references):
            weak_methods.append(block)
            unlinked += not references
            continue
        if in_library:
            library_items += 1
        if not references:
            unlinked += 1
            block = "【待核对·缺少证据编号】" + block
        elif research is not None and mode == "methodology":
            usable_method = bool(supporting) and section == "可用规则"
            prefix = (_RESEARCH_CONFIRMED if len(confirmed) >= 2 else _RESEARCH_SINGLE) if usable_method else _RESEARCH_BACKGROUND
            block = prefix + block
        elif mode == "methodology" and (not supporting or in_appendix):
            block = "【仅作背景或边界·不能验证博主规则】" + block
        elif mode == "methodology" and len(supporting) == 1:
            block = _SINGLE + block
        elif mode == "methodology":
            block = _CONFIRMED + block
        body.append(block)
        if links is not None and references:
            links.append(dict(section=section, text=block, method=usable_method or in_library,
                              evidence_ids=[item["id"] for _, item in references]))
    if in_library and not library_items:
        body.append("未提及")
    if semantic:
        body = [part + "\n\n未提及" if part.startswith("## ") and (i + 1 == len(body) or body[i + 1].startswith("## "))
                else part for i, part in enumerate(body)]
    cited = set(_ID.findall("\n".join(body)))
    if weak_methods:
        body.extend(["## 附录 · 未核实两份独立原文证据", *weak_methods])
    audited = "\n\n".join(body)
    boundary_items = [(record, item) for record, item in checked.values() if item["kind"] in _BOUNDARIES]
    boundaries = [_line(record, item) for record, item in boundary_items]
    if boundaries:
        audited += "\n\n## 附录 · 反例、适用限制与冲突\n" + "\n".join("- " + line for line in boundaries)
    if links is not None:
        links.extend(dict(section="附录 · 反例、适用限制与冲突", text=line, method=False, evidence_ids=[item["id"]])
                     for (_, item), line in zip(boundary_items, boundaries))
    coverage = {"segments": len(records), "evidence": len(checked), "cited": len(cited),
                "unreferenced": len(checked) - len(cited), "boundaries": len(boundaries),
                "unlinked_blocks": unlinked, "no_evidence_segments": sum(not r["items"] for r in records)}
    index = []
    if semantic:
        coverage["protocol"] = QUOTE_PROTOCOL
        coverage["rejected"] = len(pending) + sum(len(r.get("rejected", [])) for r in records)
        if pending:
            index.append("### 归并后依据不足")
            for block, reason in pending:
                index.append(f"- {' '.join(block.split())}　待核原因：{' '.join(reason.split())}")
    for record in records:
        index.append(f"### {record['key']} · {record['segment']} · {record['status']}")
        if record.get("quote_review"):
            index.append(record["quote_review"])
        if not record["items"]:
            index.append(" ".join(record["reason"].split()))
        for item in record.get("rejected", []):
            index.append(f"- 依据不足　{' '.join(item['claim'].split())}。{' '.join(item['reason'].split())}")
        for item in record["items"]:
            status = "正文已引用" if item["id"] in cited else "边界附录保留" if item["kind"] in _BOUNDARIES else "正文未引用·待核对"
            basis = f" 发言归属依据「{' '.join(item['basis'].split())}」。" if item["basis"] else ""
            index.append(f"- {status}　{_line(record, item)}{basis}")
    summary = (f"已检查 {coverage['segments']} 段。共提取 {len(checked)} 条可定位原句的证据，正文引用 {len(cited)} 条。"
               f"反例、限制或冲突 {len(boundaries)} 条。未引用的证据在下方标记。"
               "发言归属和引文是否支持该判断，可对照原稿复核。")
    if semantic:
        summary = (f"已核对 {len(records)} 段，{len(checked)} 条结论有整理稿段落支持，正文引用 {len(cited)} 条。"
                   f"反例、限制或冲突 {len(boundaries)} 条。依据不足 {coverage['rejected']} 条，原因列在下方。")
    return audited + _INDEX + summary + "\n\n" + "\n".join(index), coverage


def apply_input(content):
    """历史结果保持原样；新版结果保留规则和边界，省略全量原文索引。"""
    if _INDEX not in content:
        return content
    body, index = content.rsplit(_INDEX, 1)
    parts = body.split("\n\n")
    if not any(p.startswith((_SINGLE, _CONFIRMED, _RESEARCH_CONFIRMED, _RESEARCH_SINGLE)) for p in parts):
        raise ValueError("该方法论缺少正文已引用的博主规则证据，暂不能用于分析新问题")
    compact = "\n\n".join(p for p in parts
                        if not p.startswith(("【待核对·缺少证据编号】", "【仅作背景或边界·不能验证博主规则】",
                                             _RESEARCH_BACKGROUND)))
    used = set(_ID.findall(compact.partition("\n\n## 附录 · 反例、适用限制与冲突")[0]))
    excerpts = [line for line in index.splitlines() if line.startswith("- 正文已引用") and used.intersection(_ID.findall(line))]
    label = "整理稿依据" if any("整理稿节选" in line for line in excerpts) else "原文依据"
    return compact + ("\n\n## 已用规则的" + label + "\n" + "\n".join(excerpts) if excerpts else "")
