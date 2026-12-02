"""生成可追溯的整理稿。模型决定语义分组和候选删节，正文始终从原稿摘取。"""
from __future__ import annotations

import json
import re

from .text_model import ModelBudgetError

_RULE = (
    "整理一篇口播文稿。units 是连续的原句或字幕碎片，candidates 是允许删去的候选，均从 1 编号。"
    "遵循 prompt 的整理偏好，按完整意思连接被口播打断的句子，避免每条字幕单独一段。"
    "仅当候选确实是口吃、无意义的语气词或机械重复时才删除。保留有意强调、讲者回答、否定、数字、"
    "限定、反例和术语，不能确定就保留。只输出 JSON 对象："
    '{"groups":[{"end":最后一个原句的编号,"drop":[要删除的候选编号]}]}。'
    "各组依次紧接前组，末组必须到最后一条。没有要删的候选就用空数组。不要输出改写后的正文。"
)
_CUE = re.compile(r"^\[\d+:\d{2}:\d{2},\d{3} → \d+:\d{2}:\d{2},\d{3}\] ")
_EN_FILLER = r"(?<![A-Za-z0-9_])(?:[Uu]h+|[Uu]m+|[Ee]rm+)(?![A-Za-z0-9_])"
_PURE = re.compile(rf"(?:[嗯呃唔啊哦\s，,。.…、~～！!]|{_EN_FILLER})*")
_FILLER = re.compile(rf"(?:嗯+|呃+|唔+|(?<!\w)(?:啊+|哦+)(?!\w)|{_EN_FILLER})[，,、 \t]*")
_STUTTER = re.compile(r"(我|你|他|她|这个|那个|就是)(?:\1)+")
_EMPHASIS = re.compile(r"[!！?？]|强调|重要|关键|再说|再讲|一遍|必须|绝不|千万|务必|切记|一定")
_CLAUSE = re.compile(r"[^，。！？；\n]*[，。！？；\n]|[^，。！？；\n]+")
_MENTION = re.compile(r"语气词|感叹词|拟声|字词|口头禅|读音|发音|念作|字怎么读|一声|答道|回应|回答|filler word|pronounc|replied", re.I)
_QUESTION = re.compile(r"[?？]|(?:吗|么|是不是|行不行|对不对|有没有)[。…\s]*$")


def _cleanup_windows(text, marks):
    start = 0
    first_time = marks[0][1] if marks else 0
    for offset, seconds, _ in marks:
        if seconds - first_time >= 12 * 60:
            yield start, offset
            start, first_time = offset, seconds
    if start < len(text):
        yield start, len(text)


def _units(raw, marks):
    """每条 (原稿起点, 原稿终点, 发言起点, 发言终点)；时间标签留在定位范围中。"""
    mark_at = {pos for pos, _, _ in marks}
    units, pos, covered = [], 0, 0
    for line in raw.splitlines(keepends=True):
        speech_at = 0
        if pos in mark_at:
            cue = _CUE.match(line)
            speech_at = cue.end() if cue else len(line)
        for clause in _CLAUSE.finditer(line.rstrip("\r\n"), speech_at):
            left, right = pos + clause.start(), pos + clause.end()
            # 限制超长无标点口播的单个定位单元，不增加模型调用次数。
            while left < right:
                end = min(left + 320, right)
                if raw[left:end].strip():
                    units.append((covered, end, left, end))
                    covered = end
                left = end
        if units and units[-1][1] > pos:
            start, _, left, right = units[-1]
            covered = pos + len(line)
            units[-1] = (start, covered, left, right)
        pos += len(line)
    if units:
        start, _, left, right = units[-1]
        units[-1] = (start, len(raw), left, right)
    else:
        units = [(0, len(raw), 0, 0)]
    return units


def _protected(raw, units):
    words = [raw[left:right].strip() for _, _, left, right in units]
    keep = set()
    for i, (start, *_) in enumerate(units):
        # 单独一声“嗯”也可能是肯定回答；讨论字词时，口头语本身就是材料。
        context = "".join(words[max(i - 3, 0):i + 3])
        if (_MENTION.search(context) or
                (_PURE.fullmatch(words[i]) and any(_QUESTION.search(w) for w in words[max(i - 2, 0):i]))):
            keep.add(start)
    return keep


def _choices(raw, units, keep):
    choices, previous = [], ""
    for index, (start, _, left, right) in enumerate(units, 1):
        speech = raw[left:right]
        words = speech.strip("，,。；; \t\r\n")
        # 演讲者主动强调的复述和单个数字均不作为机械重复候选。
        if start in keep:
            previous = words
            continue
        if (words == previous and len(words) >= 2 and any(c.isalpha() for c in words)
                and not _EMPHASIS.search(raw[max(0, left - 240):right])):
            choices.append((index, left, right))
        else:
            choices.extend((index, left + m.start(), left + m.end()) for m in _FILLER.finditer(speech)
                           if not (m[0].lower().startswith("um") and re.search(r"\d\s*$", speech[:m.start()])))
            choices.extend((index, left + m.start(), left + m.end() - len(m[1])) for m in _STUTTER.finditer(speech))
        previous = words
    return choices


def project(group, raw, start, end):
    """投影到子范围。只读取仍保留的原文字串，英文跨字幕处保留词界。"""
    parts, previous = [], None
    for left, right in group["spans"]:
        left, right = max(left, start), min(right, end)
        piece = raw[left:right]
        if not piece:
            continue
        if (parts and "\n" in raw[previous:left] and parts[-1][-1].isascii() and parts[-1][-1].isalnum()
                and piece[0].isascii() and piece[0].isalnum()):
            parts.append(" ")
        parts.append(piece)
        previous = right
    return "".join(parts).strip()


def _groups(raw, units, choices, plan, keep):
    if not isinstance(plan, list) or not plan:
        raise ValueError("整理结果缺少 groups 数组")
    groups, previous = [], 0
    for step in plan:
        if not isinstance(step, dict):
            raise ValueError("整理分组必须是对象")
        end, drop = step.get("end"), step.get("drop", [])
        if type(end) is not int or not previous < end <= len(units) or not isinstance(drop, list):
            raise ValueError("整理分组编号不连续或超出原文")
        cuts = {}
        for choice in drop:
            if type(choice) is not int or not 1 <= choice <= len(choices):
                raise ValueError("删节编号不存在")
            unit, left, right = choices[choice - 1]
            if not previous < unit <= end:
                raise ValueError("删节不属于此段")
            cuts.setdefault(unit, []).append((left, right))
        group = dict(start=units[previous][0], end=units[end - 1][1], spans=[])
        for i in range(previous, end):
            start, _, left, right = units[i]
            if start not in keep and _PURE.fullmatch(raw[left:right]):
                continue
            for lo, hi in sorted(cuts.get(i + 1, ())):
                if lo > left:
                    group["spans"].append([left, lo])
                left = max(left, hi)
            if left < right:
                group["spans"].append([left, right])
        group["text"] = project(group, raw, group["start"], group["end"])
        if not group["text"]:
            group["reason"] = "本段只有语气词、时间标记或已保留过的机械重复。"
        groups.append(group)
        previous = end
    if previous != len(units):
        raise ValueError("整理结果遗漏了原文末段")
    return groups


def prepare(chat, source, *, prompt="", checkpoint=None):
    from . import analysis_pipeline as pipeline

    raw, marks = pipeline._document(source)
    if not raw.strip():
        raise ValueError("文稿没有可整理的正文")
    units = _units(raw, marks)
    protected = _protected(raw, units)
    groups = []

    def process(batch, retries=3):
        start, end = batch[0][0], batch[-1][1]
        choices = _choices(raw, batch, protected)
        data = dict(source=pipeline._metadata(source), prompt=prompt,
                    units=[raw[left:right].strip() for _, _, left, right in batch],
                    candidates=[dict(unit=i, quote=raw[left:right]) for i, left, right in choices])
        keep = sorted(unit[0] for unit in batch if unit[0] in protected)
        identity = dict(rule=_RULE, range=[start, end], raw=raw[start:end], preserved=keep, data=data)
        def subdivide(preflight):
            if len(batch) > 1:
                return {"split": len(batch) // 2, "preflight": preflight}
            _, _, left, right = batch[0]
            if right - left > 1:
                return {"split": 1, "char": (left + right) // 2, "preflight": preflight}
            return None

        def compute():
            unchanged = [dict(end=len(batch), drop=[])]
            if not keep and all(_PURE.fullmatch(piece) for piece in data["units"]):
                return {"groups": _groups(raw, batch, choices, unchanged, protected)}
            request = data
            for attempt in range(2):
                if not pipeline._fits(chat, _RULE, **request):
                    smaller = subdivide(True)
                    if smaller:
                        return smaller
                try:
                    answer = pipeline._ask(chat, _RULE, **request)
                except ModelBudgetError:
                    smaller = subdivide(False) if retries else None
                    if smaller:
                        return smaller
                    raise
                try:
                    match = re.fullmatch(r"```(?:json)?\s*\n(.*?)\n```", answer, re.I | re.S)
                    plan = json.loads(match[1] if match else answer)
                    return {"groups": _groups(raw, batch, choices, plan["groups"], protected)}
                except (ValueError, KeyError, TypeError, RecursionError):
                    if not attempt:
                        request = dict(data, correction="上次结果无效，请按编号覆盖所有原句，返回完整有效的 JSON。")
                    else:
                        retained = _groups(raw, batch, choices, unchanged, protected)
                        retained[0]["reason"] = "模型分组格式两次未通过校验，本段按原句保留。"
                        return {"groups": retained}

        result = pipeline._node(checkpoint, "cleanup_segment", identity, compute)
        if "split" in result:
            if "char" in result:
                cut = result["char"]
                _, _, left, right = batch[0]
                if start in protected:
                    protected.add(cut)
                batch = [(start, cut, left, cut), (cut, end, cut, right)]
            cut = result["split"]
            remaining = retries if result.get("preflight") else retries - 1
            process(batch[:cut], remaining)
            process(batch[cut:], remaining)
        else:
            groups.extend(result["groups"])

    i = 0
    for _, stop in _cleanup_windows(raw, marks):
        batch = []
        while i < len(units) and units[i][0] < stop:
            batch.append(units[i])
            i += 1
            if len(batch) == 64:
                process(batch)
                batch = []
        if batch:
            process(batch)
    paragraphs = []
    for group in groups:
        label = pipeline._range_label(marks, group["start"], group["end"], source.get("parts", ()))
        paragraphs.append("### " + label + "\n\n" + "\n\n".join(x for x in (group["text"], group.get("reason")) if x))
    return {"content": "\n\n".join(paragraphs), "groups": groups}
