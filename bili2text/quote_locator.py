"""把连续发言映射回原稿字符与字幕范围。近义候选仍须通过逐字核对。"""
from __future__ import annotations

from bisect import bisect_left, bisect_right
from dataclasses import dataclass
import re


_TIME = r"\d{2,}:[0-5]\d:[0-5]\d,\d{3}"
# 仅移除导出器生成的行首字幕标签和独立 Markdown 小节标题，保留正文中的数字和时间。
_MARK = re.compile(rf"^(?:\[(?P<start>{_TIME}) → (?P<finish>{_TIME})\](?=[ \t]|$)"
                   r"|[ \t]*\*\*\[(?P<section>\d{2,}:[0-5]\d)\]\*\*[ \t]*\r?$)", re.M)
_TOKEN = re.compile(r"\S+")
_NEGATION = re.compile(
    r"不(能|可以?|应该?|是|必|要|会|建议|允许|适合|支持|一定)?$|没(有)?$|未(能|必)?$|并非$|不得$|禁止$|"
    r"\b(?:not|never|no|cannot|[a-z]+n['’]t)\s*$", re.I)
_CONDITION = re.compile(
    r"(?:仅当|只有|除非|只要|如果|仅在|只在|若)[^，,。！？；;!?：:]{1,60}(?:[，,](?:才|就|则)?|时|才|就|方可|则)$|"
    r"(?:仅当|只有|除非|如果|仅可|仅能|只能|仅限|只限|才可|才|仅)$|"
    r"\b(?:if|unless|only when)\b[^,.!?;:]{1,80},(?:then\s*)?$|\bonly\s*$", re.I)
_AFTER = re.compile(r"^[，,]?(?:但(?:仅|只|前提|必须|需要)|前提是|仅限于|除非|是不对的|是错误的|并不成立)")


def _word(char):
    return char.isascii() and (char.isalnum() or char == "_")


def _flatten(raw, marks):
    """offsets 的每一项与发言中的一个字符对应；保留英文/数字之间的词界。"""
    parts, offsets = [], []
    cursor = 0
    for boundary in [*marks, None]:
        stop = boundary.start() if boundary else len(raw)
        for token in _TOKEN.finditer(raw, cursor, stop):
            value = token[0]
            if parts and _word(parts[-1][-1]) and _word(value[0]):
                parts.append(" ")
                offsets.append(offsets[-1] + 1)
            parts.append(value)
            offsets.extend(range(token.start(), token.end()))
        if boundary:
            cursor = boundary.end()
    return "".join(parts), offsets


def _occurrences(text, needle, start=0, stop=None):
    stop = len(text) if stop is None else stop
    pos = text.find(needle, start, stop)
    while pos >= 0:
        yield pos
        pos = text.find(needle, pos + 1, stop)


@dataclass(frozen=True)
class QuoteMatch:
    start: int
    end: int
    text: str
    timestamp: str


class QuoteLocator:
    def __init__(self, transcript):
        self.raw = transcript
        self._marks = list(_MARK.finditer(transcript))
        self._mark_positions = [m.start() for m in self._marks]
        self.speech, self.offsets = _flatten(transcript, self._marks)

    def _timestamp(self, start, end):
        first = bisect_right(self._mark_positions, start) - 1
        last = bisect_right(self._mark_positions, end - 1) - 1
        if first < 0:
            return ""
        left, right = self._marks[first], self._marks[last]
        if left["start"] and right["finish"]:
            return f"[{left['start']} → {right['finish']}]"
        if left["section"] and right["section"]:
            if first == last:
                return f"[小节起点 {left['section']}]"
            return f"[小节起点 {left['section']} → 小节起点 {right['section']}]"
        return ""

    def _anchor_ranges(self, anchor):
        if _MARK.search(anchor):
            return [(pos, pos + len(anchor)) for pos in _occurrences(self.raw, anchor)]
        context, _ = _flatten(anchor, [])
        return [(self.offsets[pos], self.offsets[pos + len(context) - 1] + 1)
                for pos in _occurrences(self.speech, context)] if context else []

    def _display(self, start, end):
        parts, cursor = [], start
        for mark in self._marks[bisect_left(self._mark_positions, start):bisect_left(self._mark_positions, end)]:
            parts.append(self.raw[cursor:mark.start()])
            cursor = mark.end()
        parts.append(self.raw[cursor:end])
        lines = [line.strip() for line in "".join(parts).splitlines() if line.strip()]
        display = lines[0]
        for line in lines[1:]:
            if _word(line[0]) and (_word(display[-1]) or display[-1] in ",.!?;:)\"'"):
                display += " "
            display += line
        return display

    def _tags_match(self, pos, tags, needle, offsets):
        previous_cue = -1
        for tag in tags:
            right = bisect_left(offsets, tag.end())
            if right == len(offsets):
                return False
            source_pos = self.offsets[pos + right]
            cue = bisect_right(self._mark_positions, source_pos) - 1
            if cue <= previous_cue or self._marks[cue].groups() != tag.groups():
                return False
            previous_cue = cue
            left = bisect_left(offsets, tag.start()) - 1
            if left >= 0 and needle[left] == " ":
                left -= 1
            if left >= 0 and self.offsets[pos + left] >= self._mark_positions[cue]:
                return False
        return True

    def locate(self, quote, anchor="", *, start_range=None):
        """start_range 限制证据起点，可引用跨越本段末尾的相邻发言。"""
        tags = list(_MARK.finditer(quote))
        needle, offsets = _flatten(quote, tags)
        if not needle:
            raise ValueError("空白或时间标签不能充当证据短引")
        lo, hi = start_range if start_range is not None else (0, len(self.raw))
        first = bisect_left(self.offsets, lo)
        limit = bisect_left(self.offsets, hi) + len(needle) - 1
        hits = []
        for pos in _occurrences(self.speech, needle, first, limit):
            end = pos + len(needle)
            if pos and _word(needle[0]) and _word(self.speech[pos - 1]):
                continue
            if end < len(self.speech) and _word(needle[-1]) and _word(self.speech[end]):
                continue
            hits.append(pos)
        if not hits:
            excerpt = " ".join(quote.split())[:60]
            raise ValueError(f"短引「{excerpt}」无法逐字定位为本段原文发言")
        if tags:
            hits = [p for p in hits if self._tags_match(p, tags, needle, offsets)]
            if not hits:
                raise ValueError("短引所带时间标签与原稿发言或字幕边界不符")
        if anchor:
            ranges = self._anchor_ranges(anchor)
            selected = []
            for p in hits:
                i = bisect_right(ranges, self.offsets[p], key=lambda span: span[0]) - 1
                if i >= 0 and self.offsets[p + len(needle) - 1] < ranges[i][1]:
                    selected.append(p)
            hits = selected
            if not hits:
                raise ValueError("定位上下文 anchor 与原稿中的短引不匹配")
        if len(hits) != 1:
            raise ValueError("短引在原稿重复，须给出能唯一定位该处的上下文 anchor")

        pos = hits[0]
        end = pos + len(needle)
        before = self.speech[max(0, pos - 110):pos]
        if needle[0].isdigit() and re.search(r"(?:[-−]|\d\.)$", before):
            raise ValueError("短引裁掉了原稿数值的符号或小数部分，请引用完整数值")
        if needle[-1].isdigit() and re.match(r"\.\d|[%％‰]", self.speech[end:end + 2]):
            raise ValueError("短引未保留原稿数值的小数部分或比例单位，请引用完整数值")
        for kind, pattern in (("否定", _NEGATION), ("限定", _CONDITION)):
            marker = pattern.search(before)
            if marker:
                raise ValueError(f"短引遗漏前文的{kind}「{marker[0].strip()}」，请引出完整原句")
        marker = _AFTER.match(self.speech[end:end + 25])
        if marker:
            raise ValueError(f"短引遗漏后文的限定或否定「{marker[0]}」，请引出完整原句")
        start, stop = self.offsets[pos], self.offsets[end - 1] + 1
        return QuoteMatch(start, stop, self._display(start, stop), self._timestamp(start, stop))
