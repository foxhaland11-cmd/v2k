"""在已有的纠错轮次里用模型按语义查找原句，只对可逐字回查的候选描述差异。"""
import re
from difflib import SequenceMatcher


SEARCH_RULE = (
    "quote_search 是上一轮未能定位的引文及其判断。请通读 transcript，将相邻字幕连读，"
    "结合说话人、前后问题、所指对象和适用条件寻找语义对应的原话；措辞完全不同也要考虑。"
    "如果多处相似，对照 note 和原稿前后文区分；没有足够依据就不要任选一处。"
    "若有明确对应，额外返回顶层 quote_review 对象，source_quote 填完整表达该意思的真实短引（最多200字），"
    "anchor 填含这条短引并能唯一区分位置的原文上下文（最多500字，位置唯一时可省）。"
    "找不到或不能消歧，quote_review 填 null。它只用于说明差异；"
    "返回的 items 仍须逐字引用原话，检查人物、否定、数字、例外和前置条件，"
    "原结论不成立时同时纠正或移除 claim，不能只换引号里的字。"
)

_NEGATION = re.compile(r"并非|不|未|没有|没|无须|禁止|严禁|勿|莫|\b(?:not|never|no|cannot|without)\b|n't\b", re.I)
_CONDITION = re.compile(r"只有|仅当|仅在|除非|如果|若|前提|情况下|时才|才能|才可|\b(?:if|unless|only|provided|except)\b", re.I)


def search_request(item):
    """原稿、笔记在当前消息中已有，此处仅保留要找的引文和消歧线索。"""
    return {k: item[k][:limit] for k, limit in (("quote", 200), ("claim", 300), ("speaker", 16),
                                                ("basis", 200), ("anchor", 500))
            if isinstance(item.get(k), str) and item[k].strip()}


def describe_difference(quote, source_quote):
    """source_quote 必须是已定位的原话。比较候选与原话，不将语义相近认作文字相同。"""
    if quote == source_quote:
        return ""
    edits = [op for op in SequenceMatcher(None, quote, source_quote, autojunk=False).get_opcodes()
             if op[0] != "equal"]
    detail = []
    for pattern, name in ((_NEGATION, "否定"), (_CONDITION, "条件")):
        before, after = pattern.search(quote), pattern.search(source_quote)
        if after and not before:
            detail.append(f"原句含{name}用语「{after[0]}」，拟引没有对应字样")
        elif before and not after:
            detail.append(f"拟引含{name}用语「{before[0]}」，原句没有对应字样")
    if not detail and len(edits) == 1:
        tag, i, j, k, m = edits[0]
        if tag == "insert":
            detail.append(f"拟引少了「{source_quote[k:m]}」")
        elif tag == "delete":
            detail.append(f"拟引多了「{quote[i:j]}」")
    return f"拟引「{quote}」与定位到的原句「{source_quote}」措辞不同" + ("，" + "；".join(detail) if detail else "")


def review_difference(reply, original_item, locator, start_range=None):
    """模型仅建议出处；验证候选原话、定位约束和上下文后才报告差异。"""
    if not isinstance(reply, dict):
        return ""
    review = reply.get("quote_review")
    if "quote_review" not in reply and original_item.get("claim") and isinstance(reply.get("items"), list):
        same = [item for item in reply["items"] if isinstance(item, dict)
                and item.get("kind") == original_item.get("kind") and item.get("claim") == original_item["claim"]]
        if len(same) == 1:
            review = {"source_quote": same[0].get("quote"), "anchor": same[0].get("anchor", "")}
    if not isinstance(review, dict):
        return ""
    source_quote, anchor = review.get("source_quote"), review.get("anchor", "")
    if (not isinstance(source_quote, str) or not 0 < len(source_quote.strip()) <= 200
            or not isinstance(anchor, str) or len(anchor) > 500):
        return ""
    try:
        found = locator.locate(source_quote, anchor, start_range=start_range)
    except ValueError:
        return ""
    quote = original_item["quote"]
    try:
        prior = locator.locate(quote, anchor, start_range=start_range)
        if (prior.start, prior.end) == (found.start, found.end):
            return ""
    except ValueError:
        pass
    difference = describe_difference(quote, found.text)
    if not difference:
        return ""
    origin = start_range[0] if start_range else 0
    position = found.timestamp or f"从本段起点计第 {found.start - origin + 1} 至 {found.end - origin} 字符"
    return f"{difference}（出处 {position}）"


def claim_conflict(original_item, quote, claim):
    """只拦截仍在复述错误引文、且明确反转肯否或去掉前提的结论。"""
    proposed = original_item["quote"].strip(" 。.!！？?")
    if not proposed or proposed not in claim or quote == original_item["quote"]:
        return ""
    for pattern, name in ((_NEGATION, "肯否"), (_CONDITION, "适用条件")):
        prior = bool(pattern.search(proposed))
        if prior == bool(pattern.search(quote)) or prior != bool(pattern.search(claim)):
            continue
        marked, plain = (proposed, quote) if prior else (quote, proposed)
        at = marked.find(plain)
        # 否定须与同一个谓词相连。避免把“可试用，不必购买”误判成否定“可试用”。
        same_predicate = pattern.sub("", marked).strip() == plain
        if at >= 0 and not same_predicate:
            prefix = marked[:at].rstrip()
            same_predicate = pattern is _CONDITION or any(m.end() == len(prefix) for m in pattern.finditer(prefix))
        if same_predicate:
            return f"结论仍复述原拟引，与原句的{name}不一致"
    return ""
