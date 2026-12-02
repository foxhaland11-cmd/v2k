"""稿件分析和内容校验共用的兼容 Chat Completions 客户端。"""
from __future__ import annotations

import ipaddress
import json
import re
import time
from copy import copy
from dataclasses import dataclass
from functools import cached_property
from urllib.parse import urlsplit

import requests

from .network import NetworkError, _url_parts, public_session

MAX_RESPONSE = 128 * 1024
_REASONING_LEVELS = ("max", "xhigh", "high", "medium", "low", "minimal")


class ModelError(ValueError):
    pass


class ModelBudgetError(ModelError):
    """只有可通过拆小当前请求恢复的错误才由管线重试。"""


class InputBudgetError(ModelBudgetError):
    pass


class _ContextBudgetError(InputBudgetError):
    def __init__(self, remaining: int):
        super().__init__("模型拒绝过大的输入或上下文请求，需拆分当前步骤")
        self.remaining = remaining


class OutputBudgetError(ModelBudgetError):
    pass


class _UseCompletionTokens(ModelError):
    pass


@dataclass(frozen=True)
class TokenBudget:
    context_tokens: int = 16_384
    output_tokens: int = 4096
    input_limit: int = 24_576
    shared_context: bool = False

    @property
    def input_tokens(self) -> int:
        if self.shared_context:
            return self.context_tokens - 1
        return min(self.input_limit, self.context_tokens - self.output_tokens)



_DEFAULT_BUDGET = TokenBudget()


def estimated_tokens(system: str, user: str) -> int:
    # shortcut: 未安装与服务版本匹配的分词器，以 UTF-8 字节保守估算并预留消息开销；有对应 tokenizer 时可精算。
    return len(system.encode("utf-8")) + len(user.encode("utf-8")) + 64


def request_fits(chat, system: str, user: str, *, for_packing=False) -> bool:
    budget = getattr(chat, "budget", None)
    if not isinstance(budget, TokenBudget):
        budget = _DEFAULT_BUDGET
    if budget.shared_context and not for_packing:
        return True  # 服务端以实际分词计数裁定完整请求。
    return estimated_tokens(system, user) <= budget.input_tokens


def validate_quality_url(value: str) -> str:
    """保存配置时只校验格式，发送请求时再解析并固定公网地址。"""
    if not isinstance(value, str) or len(value) > 2048:
        raise ValueError("质量检查接口地址无效，最多2048字符")
    value = value.strip().rstrip("/")
    if not value:
        return ""
    try:
        parts = _url_parts(value)
        if parts.query or parts.fragment or parts.hostname == "localhost":
            raise ValueError
        try:
            address = ipaddress.ip_address(parts.hostname)
        except ValueError:
            address = None
        if address is not None and (not address.is_global or address.is_multicast or address.is_reserved):
            raise ValueError
    except (ValueError, NetworkError):
        raise ValueError("质量检查接口须为公网HTTPS地址（443端口），不能含账号密码、查询参数或片段") from None
    return value


def _model_name(model: str) -> str:
    if (not isinstance(model, str) or not model.strip() or len(model) > 200
            or any(ord(c) < 32 or ord(c) == 127 for c in model)):
        raise ModelError("请配置有效的模型名")
    return model.strip()


def remote_connection(base: str, key: str, model: str) -> tuple[str, str, str]:
    try:
        base = validate_quality_url(base)
    except ValueError:
        raise ModelError("模型接口地址无效，请在设置中配置公网 HTTPS 兼容接口") from None
    fields = (("API 基础地址", base), ("模型名称", model), ("API Key", key))
    missing = [name for name, value in fields if not isinstance(value, str) or not value.strip()]
    if missing:
        raise ModelError("请在「设置 → 公用配置 → 模型配置」中填写并保存" + "、".join(missing))
    if len(key) > 4096 or any(ord(char) < 32 or ord(char) == 127 for char in key):
        raise ModelError("模型 API Key 格式无效")
    endpoint = base if urlsplit(base).path.endswith("/chat/completions") else base + "/chat/completions"
    return endpoint, key.strip(), _model_name(model)


def _check_request_error(response, deadline, output_field):
    """仅解析受限的错误正文进行分类，不将服务返回的原文写进错误消息。"""
    body = bytearray()
    for chunk in response.iter_content(chunk_size=1):
        body.extend(chunk)
        if len(body) > 8192 or time.monotonic() >= deadline:
            return
    try:
        error = json.loads(body)["error"]
    except (ValueError, TypeError, KeyError, RecursionError):
        return
    if not isinstance(error, dict):
        return
    message = error.get("message")
    message = message if isinstance(message, str) else ""
    if (response.status_code == 400 and output_field == "max_tokens" and error.get("code") == "unsupported_parameter"
            and error.get("param") == "max_tokens" and re.search(r"""\buse\s+['"`]?max_completion_tokens\b""", message, re.I)):
        raise _UseCompletionTokens("模型要求使用 max_completion_tokens 指定输出预算")
    if error.get("code") in ("context_length_exceeded", "max_context_length", "prompt_too_long", "context_window_exceeded") or re.search(
            r"maximum context length|context length exceeded|context window exceeded|"
            r"(?:input|prompt) (?:is )?too long|(?:输入|上下文).{0,10}(?:超出|超过|过长)", message, re.I):
        counts = re.search(r"maximum context length is (\d{1,12}) tokens.*?\((\d{1,12}) in the messages,", message, re.I | re.S)
        if counts:
            context, prompt = map(int, counts.groups())
            raise _ContextBudgetError(context - prompt)
        raise InputBudgetError("模型拒绝过大的输入或上下文请求，需拆分当前步骤")


def chat_text(session, endpoint, key, model, system, user, deadline, *, seconds, read_timeout,
              max_tokens=None, output_field="max_tokens", usage=None, reasoning=None, max_response=MAX_RESPONSE):
    timeout_message = f"模型调用超过{seconds}秒"
    if time.monotonic() >= deadline:
        raise ModelError(timeout_message)
    if reasoning is None:
        cache = getattr(session, "_reasoning_efforts", None)
        if not isinstance(cache, dict):
            cache = session._reasoning_efforts = {}
        identity = (endpoint, key, model)
        if identity not in cache:
            cache[identity] = highest_reasoning_effort(endpoint, key, model)
        reasoning = cache[identity]
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise ModelError(timeout_message)
    try:
        payload = {"model": model, "messages": [
            {"role": "system", "content": system}, {"role": "user", "content": user}], "stream": False}
        if max_tokens is not None:
            payload[output_field] = max_tokens
        payload["reasoning_effort"] = reasoning
        with session.post(endpoint, headers={"Authorization": "Bearer " + key} if key else {},
                          json=payload, allow_redirects=False, stream=True,
                          timeout=(min(10, remaining), min(read_timeout, remaining))) as response:
            if 300 <= response.status_code < 400:
                raise ModelError("接口发生重定向，已拒绝转发请求")
            if response.status_code in (401, 403):
                raise ModelError("接口认证失败，请核对API Key及模型权限")
            if response.status_code == 404:
                raise ModelError("未找到模型或接口，请核对模型名和 API 地址")
            if response.status_code == 429:
                raise ModelError("接口限流，请稍后重试")
            if max_tokens is not None:
                if response.status_code == 413:
                    raise InputBudgetError("模型接口拒绝过大的请求（HTTP 413），需拆分当前步骤")
                if response.status_code in (400, 422):
                    _check_request_error(response, deadline, output_field)
            if response.status_code != 200:
                raise ModelError(f"接口请求失败（HTTP {response.status_code}）")
            body = bytearray()
            # 按字节迭代使缓慢持续回包也能检查总时限，而不是等大块填满。
            for chunk in response.iter_content(chunk_size=1):
                if time.monotonic() >= deadline:
                    raise ModelError(timeout_message)
                body.extend(chunk)
                if len(body) > max_response:
                    raise OutputBudgetError(f"接口响应过大，超过本地 {max_response // 1024} KiB 上限")
        try:
            reply = json.loads(body)
            choice = reply["choices"][0]
            measured = reply.get("usage")
            if usage is not None and isinstance(measured, dict):
                usage.update({field: measured[field] for field in ("prompt_tokens", "completion_tokens", "total_tokens")
                              if type(measured.get(field)) is int and measured[field] >= 0})
            finish = choice.get("finish_reason")
            if finish == "length":
                raise OutputBudgetError("模型输出未完整结束（length），需拆小生成任务")
            if finish is None and max_tokens is not None:
                raise ModelError("接口缺少输出结束原因，无法确认结果完整")
            if finish not in (None, "stop"):
                raise ModelError("模型输出未完整结束")
            content = choice["message"]["content"]
            if (not isinstance(content, str) or not content.strip()
                    or any((ord(c) < 32 and c not in "\t\r\n") or 0xD800 <= ord(c) <= 0xDFFF for c in content)):
                raise ModelError("模型未返回有效文本")
            return content.strip()
        except ModelError:
            raise
        except (ValueError, TypeError, KeyError, IndexError, AttributeError, RecursionError):
            raise ModelError("接口返回结构无效") from None
    except (requests.RequestException, NetworkError, OSError, UnicodeError):
        raise ModelError("无法连接模型接口或请求超时，请检查服务地址与运行状态") from None


def read_model_capabilities(base: str, key: str, model: str = "") -> list[dict]:
    """只读取同一服务的模型列表；缺失能力保留未知，不套用其他模型。"""
    endpoint, key, _ = remote_connection(base, key, model or "model-list")
    host = urlsplit(endpoint).hostname
    url = endpoint.removesuffix("/chat/completions") + "/models"
    try:
        deadline = time.monotonic() + 5
        with public_session(allowed_hosts={host}) as session, session.get(
                url, headers={"Authorization": "Bearer " + key}, timeout=(3, 5),
                allow_redirects=False, stream=True) as response:
            if response.status_code != 200:
                raise ModelError(f"读取模型列表失败（HTTP {response.status_code}），可手动填写模型及限制")
            body = bytearray()
            for chunk in response.iter_content(chunk_size=1):
                body.extend(chunk)
                if len(body) > MAX_RESPONSE or time.monotonic() >= deadline:
                    raise ModelError("模型列表过大或读取超时，可手动填写模型及限制")
        rows = json.loads(body)["data"]
        if not isinstance(rows, list):
            raise ValueError
        models, seen = [], set()
        for row in rows:
            if not isinstance(row, dict):
                continue
            try:
                identity = _model_name(row.get("id"))
            except ModelError:
                continue
            if identity in seen:
                continue
            seen.add(identity)
            context, output = row.get("context_window"), row.get("max_output_tokens")
            context = context if type(context) is int and 128 < context <= 2**53 - 1 else None
            output = output if type(output) is int and 0 < output <= 2**53 - 1 else None
            if context and output and output >= context:
                output = None
            name = row.get("name")
            if not isinstance(name, str) or len(name) > 200 or any(ord(c) < 32 or ord(c) == 127 for c in name):
                name = identity
            effort = row.get("effort")
            levels = effort.get("supported_levels") if isinstance(effort, dict) else None
            highest = None
            if isinstance(levels, list) and all(
                isinstance(level, str) and level in (*_REASONING_LEVELS, "none") for level in levels
            ):
                highest = next((level for level in _REASONING_LEVELS if level in levels), None)
            models.append(dict(id=identity, name=name or identity, context_window=context,
                               max_output_tokens=output, max_reasoning_effort=highest))
        return models
    except ModelError:
        raise
    except (ValueError, TypeError, KeyError, RecursionError, OSError, requests.RequestException, NetworkError):
        raise ModelError("无法读取模型能力，接口可能不支持 /models；可手动填写，未知限制留空") from None


def highest_reasoning_effort(endpoint: str, key: str, model: str) -> str:
    if urlsplit(endpoint).hostname == "api.deepseek.com" and model in ("deepseek-flash", "deepseek-v4-pro"):
        return "max"
    try:
        for row in read_model_capabilities(endpoint, key, model):
            if row["id"] == model and row["max_reasoning_effort"]:
                return row["max_reasoning_effort"]
    except ModelError:
        pass
    raise ModelError("无法确认该模型的最高思考档位；请使用已确认支持的模型，或提供 effort.supported_levels 的兼容接口")


class _Generator:
    def __init__(self, endpoint, key, model, *, context_tokens=0, max_output_tokens=0):
        self.endpoint = endpoint
        self.key = key
        self.model = model
        self.context_tokens = context_tokens
        self.max_output_tokens = max_output_tokens
        self.host = urlsplit(endpoint).hostname
        self.last_usage = {}
        self.output_field = "max_tokens"
        self.max_response = MAX_RESPONSE
        self.seconds = 300

    @cached_property
    def reasoning(self) -> str:
        return highest_reasoning_effort(self.endpoint, self.key, self.model)

    @cached_property
    def model_limits(self) -> tuple[int, int]:
        context, output = self.context_tokens, self.max_output_tokens
        if self.host == "api.deepseek.com" and not (context and output):
            try:
                for row in read_model_capabilities(self.endpoint, self.key, self.model):
                    if row["id"] == self.model:
                        context = context or row["context_window"]
                        output = output or row["max_output_tokens"]
                        break
            except ModelError:
                pass  # 能力查询失败不阻断分析，继续使用已保存限制及保守预算。
        context = context or _DEFAULT_BUDGET.context_tokens
        output = output or _DEFAULT_BUDGET.output_tokens
        return context, output

    @cached_property
    def distill_model_limits(self) -> tuple[int, int]:
        row = {}
        try:
            row = next((row for row in read_model_capabilities(self.endpoint, self.key, self.model)
                        if row["id"] == self.model), {})
        except ModelError:
            pass
        # https://api-docs.deepseek.com/quick_start/pricing/
        official = self.host == "api.deepseek.com" and self.model in ("deepseek-flash", "deepseek-v4-pro")
        if not official and row.get("max_reasoning_effort"):
            self.reasoning = row["max_reasoning_effort"]
        context = row.get("context_window") or (1_048_576 if official else self.context_tokens)
        output = row.get("max_output_tokens") or (393_216 if official else self.max_output_tokens)
        if not (0 < output < context):
            raise ModelError("无法确认蒸馏模型容量；请使用提供容量元数据的接口或填写该模型的上下文和最大输出")
        return context, output

    @cached_property
    def budget(self) -> TokenBudget:
        context, output = self.model_limits
        return TokenBudget(context, min(8192, output, context // 3))

    def __call__(self, system: str, user: str) -> str:
        self.last_usage = {}
        self.last_output_budget_tokens = 0
        if not request_fits(self, system, user):
            raise InputBudgetError("完整消息超过当前模型的输入预算，需拆分当前步骤")
        self.last_output_budget_tokens = self.budget.output_tokens
        deadline = time.monotonic() + self.seconds
        with public_session(allowed_hosts={self.host}) as session:
            # 只允许一次输出参数兼容重试，思考强度不因输出超限而降低。
            resized = False
            for _ in range(3):
                try:
                    return chat_text(session, self.endpoint, self.key, self.model, system, user, deadline,
                                     seconds=self.seconds, read_timeout=self.seconds, max_tokens=self.last_output_budget_tokens,
                                     output_field=self.output_field, usage=self.last_usage, reasoning=self.reasoning,
                                     max_response=self.max_response)
                except _UseCompletionTokens:
                    self.output_field = "max_completion_tokens"
                except _ContextBudgetError as exc:
                    # 服务端用实际分词计数裁定完整输入，重试时只调整生成空间。
                    remaining = exc.remaining
                    if not self.budget.shared_context or resized or not 0 < remaining < self.last_output_budget_tokens:
                        raise
                    self.last_output_budget_tokens = remaining
                    resized = True
        raise ModelError("模型接口不接受输出预算参数")


def make_generator(cfg, prefix="quality") -> _Generator:
    return _Generator(*remote_connection(getattr(cfg, f"{prefix}_api_base"),
                                        getattr(cfg, f"{prefix}_api_key"), getattr(cfg, f"{prefix}_model")),
                      context_tokens=getattr(cfg, f"{prefix}_context_tokens", 0),
                      max_output_tokens=getattr(cfg, f"{prefix}_max_output_tokens", 0))


def research_generator(chat):
    """为研究条目与核对预留思考输出，继续使用普通输入上限。"""
    if isinstance(chat, _Generator):
        context, output = chat.model_limits
        chat.budget = TokenBudget(context, min(24 * 1024, output, context // 3))
        chat.max_response = 512 * 1024
    return chat


def distillation_generator(chat, stage):
    if not isinstance(chat, _Generator):
        return chat
    context, output = chat.distill_model_limits
    staged = copy(chat)
    staged.budget = TokenBudget(context, output, shared_context=True)
    # JSON 转义及推理文本共用传输预算，保留小量响应元数据空间。
    staged.max_response = MAX_RESPONSE + 24 * output
    staged.seconds = 1800
    return staged
