"""Same-machine MCP tools for the local V2K workbench."""

import argparse
import json
import re
import sys
from http.client import HTTPConnection, HTTPException
from urllib.parse import urlencode, urlsplit

from bili2text import PRODUCT_NAME, __version__


PROTOCOL = "2025-06-18"
MAX_MESSAGE = 128 * 1024
MAX_API_RESPONSE = 32 * 1024 * 1024
MAX_OUTPUT = 48 * 1024
IDENTIFIER = dict(type="string", minLength=1, maxLength=128, pattern=r"^[A-Za-z0-9_-]+$")
TOPIC = dict(type="string", maxLength=300)
PAGE = dict(type="integer", minimum=0, maximum=1_000_000)
LIMIT = dict(type="integer", minimum=1, maximum=20)
BV = dict(type="string", pattern=r"^BV[0-9A-Za-z]{10}$")
TOOLS = {}


def tool(name, description, required=(), *, writes=False, **properties):
    def decorate(handler):
        schema = dict(type="object", properties=properties, required=list(required),
                      additionalProperties=False)
        TOOLS[name] = (dict(name=name, description=description, inputSchema=schema,
                            annotations=dict(readOnlyHint=not writes, destructiveHint=False,
                                             idempotentHint=not writes, openWorldHint=writes)), handler)
        return handler
    return decorate


class ToolError(Exception):
    pass


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def validate(value, schema):
    kind = schema["type"]
    expected = {"object": dict, "string": str, "integer": int, "array": list}[kind]
    if type(value) is not expected or ("enum" in schema and value not in schema["enum"]):
        raise ToolError("参数类型或选项无效")
    if kind == "object":
        properties = schema["properties"]
        if value.keys() - properties.keys() or set(schema["required"]) - value.keys():
            raise ToolError("参数中存在未知字段，或缺少必填字段")
        for key, item in value.items():
            try:
                validate(item, properties[key])
            except ToolError as exc:
                raise ToolError(f"{key}：{exc}") from None
    elif kind == "string":
        if not schema.get("minLength", 0) <= len(value.strip()) <= schema.get("maxLength", 300):
            raise ToolError("文本长度超出范围")
        if "pattern" in schema and not re.fullmatch(schema["pattern"], value):
            raise ToolError("标识格式有误")
    elif kind == "integer":
        if not schema["minimum"] <= value <= schema["maximum"]:
            raise ToolError("数字超出范围")
    elif kind == "array":
        if not schema["minItems"] <= len(value) <= schema["maxItems"]:
            raise ToolError("列表数量超出范围")
        for item in value:
            validate(item, schema["items"])
        if len(set(value)) != len(value):
            raise ToolError("列表中存在重复项")


class Workbench:
    def __init__(self, port=None):
        self.port = port

    def request(self, path, body=None):
        port = self.port
        if port is None:
            try:
                from run_installed import ensure_workbench

                address = urlsplit(ensure_workbench())
                if address.scheme != "http" or address.netloc != f"127.0.0.1:{address.port}":
                    raise ValueError("invalid loopback address")
                port = address.port
            except (ImportError, OSError, RuntimeError, ValueError):
                raise ToolError("无法启动本机工作台，请检查安装或打开 V2K") from None
        connection = HTTPConnection("127.0.0.1", port, timeout=20)
        try:
            connection.request("GET" if body is None else "POST", path,
                               body=None if body is None else encode(body).encode("utf-8"),
                               headers={"Content-Type": "application/json", "Accept": "application/json"})
            response = connection.getresponse()
            if response.status >= 500 or 300 <= response.status < 400:
                raise ToolError(f"工作台 API 返回 HTTP {response.status}")
            raw = response.read(MAX_API_RESPONSE + 1)
            if len(raw) > MAX_API_RESPONSE:
                raise ToolError("工作台返回的数据过大")
            value = json.loads(raw)
            if response.status >= 400:
                detail = value.get("detail") if isinstance(value, dict) else None
                raise ToolError(f"HTTP {response.status}" + (f"：{detail[:500]}" if isinstance(detail, str) else ""))
            if not isinstance(value, dict):
                raise ToolError("工作台返回的数据格式有误")
            return value
        except (OSError, HTTPException, ValueError):
            suffix = "，请先检查任务状态再重试" if body is not None else ""
            raise ToolError("无法读取本机工作台响应" + suffix) from None
        finally:
            connection.close()


def fields(value, *names):
    return {key: value[key] for key in names if key in value}


def page(rows, offset, limit):
    return dict(items=rows[offset:offset + limit], next_offset=offset + limit if len(rows) > offset + limit else None)


@tool("list_sources", "按页列出本机稿件及可用于蒸馏的来源 ID，可按标题、作者或 ID 筛选。",
      query=TOPIC, offset=PAGE, limit=LIMIT)
def list_sources(api, query="", offset=0, limit=10):
    rows = api.request("/api/library")["articles"]
    query = query.strip().casefold()
    return page([fields(row, "id", "title", "up", "platform", "published_date", "analysis_author",
                        "analysis_eligible", "status")
                 for row in rows if any(query in str(row.get(key, "")).casefold()
                                        for key in ("id", "title", "up", "analysis_author"))], offset, limit)


@tool("submit_transcription", "提交明确指定 BV 号的 B 站转写任务。会启动网站访问及已配置的转写流程。",
      ("bvids",), writes=True, bvids=dict(type="array", minItems=1, maxItems=100, uniqueItems=True, items=BV))
def submit_transcription(api, bvids):
    return api.request("/api/tasks/start", {"bvids": bvids})


@tool("submit_distillation", "发起方法论或知识体系蒸馏，只处理明确列出的本地稿件。会使用工作台已配置的模型。",
      ("kind", "keys"), writes=True, kind=dict(type="string", enum=["methodology", "knowledge"]),
      keys=dict(type="array", minItems=1, maxItems=100, uniqueItems=True, items=IDENTIFIER), topic=TOPIC)
def submit_distillation(api, kind, keys, topic=""):
    if kind == "knowledge" and not topic.strip():
        raise ToolError("知识体系蒸馏需要填写主题")
    return job_summary(api.request("/api/analysis/jobs", dict(kind=kind, keys=keys, topic=topic)))


def job_summary(data):
    return fields(data, "id", "kind", "status", "completed", "total", "result_id", "result_ids", "title")


@tool("get_progress", "查询当前 B 站转写，或按 ID 查询方法论/知识体系蒸馏进度。",
      job_id=IDENTIFIER)
def get_progress(api, job_id=None):
    if job_id:
        return job_summary(api.request(f"/api/analysis/jobs/{job_id}"))
    data = api.request("/api/tasks?platform=bilibili")
    if data.get("platform") != "bilibili":
        raise ToolError("当前转写运行台显示的是其他平台的任务")
    return fields(data, "run_id", "status", "running", "completed", "stage", "counts", "wait_seconds")


@tool("get_result", "按成果 ID 查摘要和目录、旧报告章节页、新主题方法页、段落页或带前后文的证据。",
      ("result_id",), result_id=IDENTIFIER, topic_id=IDENTIFIER, evidence_id=IDENTIFIER, offset=PAGE, limit=LIMIT,
      section_index=PAGE, view=dict(type="string", enum=["overview", "section", "topic", "passages", "evidence"]))
def get_result(api, result_id, topic_id=None, evidence_id=None, offset=0, limit=10, section_index=None, view="overview"):
    if ((view in {"topic", "passages", "evidence"}) != bool(topic_id)
            or (view == "evidence") != bool(evidence_id)
            or (view == "section") != (section_index is not None)):
        raise ToolError("请为章节、主题或证据视图提供对应的索引或 ID")
    path = f"/api/analysis/results/{result_id}"
    if view == "section":
        return api.request(path + f"/sections/{section_index}?page={offset}")
    if view == "overview":
        try:
            data = api.request(path + "/topics")
        except ToolError as exc:
            if not str(exc).startswith("HTTP 404"):
                raise
            data = api.request(path)
            body = data.get("content", "")
            return dict(fields(data, "id", "kind", "title", "topic"), text=body[offset:offset + limit * 200],
                        next_offset=offset + limit * 200 if offset + limit * 200 < len(body) else None)
        summary = fields(data, "id", "kind", "title", "topic", "view")
        return dict(summary, **page(data.get("topics", data.get("sections", [])), offset, limit))
    path += f"/topics/{topic_id}"
    if view == "passages":
        return api.request(path + "/passages?" + urlencode(dict(offset=offset, limit=limit)))
    if view == "evidence":
        if offset or limit != 10:
            raise ToolError("单条证据不支持分页")
        return api.request(path + f"/evidence/{evidence_id}")
    data = api.request(path)
    return dict(fields(data, "id", "title", "summary", "rejected", "review_over_budget"),
                **page(data.get("methods", []), offset, limit))

@tool("get_transcript", "按来源 ID 查本地原稿，使用 offset 和 limit 分页读取字符。", ("source_id",),
      source_id=IDENTIFIER, offset=PAGE, limit=dict(type="integer", minimum=1, maximum=4000))
def get_transcript(api, source_id, offset=0, limit=2000):
    data = api.request(f"/api/library/{source_id}")
    body = data.get("txt") or data.get("md") or ""
    if not isinstance(body, str) or not body:
        raise ToolError("没有可查询的原稿正文")
    return dict(source_id=source_id, title=data.get("title"), text=body[offset:offset + limit],
                next_offset=offset + limit if offset + limit < len(body) else None)


def error(code, message):
    return {"error": dict(code=code, message=message)}


def tool_reply(data=None, failure=None):
    if failure:
        return dict(content=[dict(type="text", text=failure)], isError=True)
    rendered = encode(data)
    if len(rendered.encode("utf-8")) > MAX_OUTPUT:
        return tool_reply(failure="结果超过单次输出限制，请缩小分页或查询范围")
    return dict(content=[dict(type="text", text=rendered)], isError=False)


class Session:
    def __init__(self, api):
        self.api = api
        self.state = "new"

    def dispatch(self, message):
        if (not isinstance(message, dict) or message.get("jsonrpc") != "2.0"
                or not isinstance(message.get("method"), str)):
            return error(-32600, "Invalid Request")
        method = message["method"]
        if "id" not in message:
            if method == "notifications/initialized" and self.state == "initializing":
                self.state = "ready"
            return None
        if type(message["id"]) not in (str, int):
            return error(-32600, "Invalid Request")
        params = message.get("params", {})
        if not isinstance(params, dict):
            return error(-32602, "Invalid params")
        if method == "ping":
            return {"result": {}}
        if method == "initialize":
            if (self.state != "new" or not isinstance(params.get("protocolVersion"), str)
                    or not isinstance(params.get("capabilities"), dict) or not isinstance(params.get("clientInfo"), dict)):
                return error(-32602, "Invalid initialization")
            self.state = "initializing"
            return {"result": dict(protocolVersion=PROTOCOL, capabilities={"tools": {}},
                                   serverInfo=dict(name="v2k", title=PRODUCT_NAME, version=__version__))}
        if self.state != "ready":
            return error(-32002, "Server not initialized")
        if method == "tools/list":
            return {"result": {"tools": [spec for spec, _ in TOOLS.values()]}}
        if method != "tools/call":
            return error(-32601, "Method not found")
        name = params.get("name")
        if not isinstance(name, str) or name not in TOOLS:
            return error(-32602, "Unknown tool")
        spec, handler = TOOLS[name]
        try:
            arguments = params.get("arguments", {})
            validate(arguments, spec["inputSchema"])
            result = tool_reply(handler(self.api, **arguments))
        except ToolError as exc:
            result = tool_reply(failure=str(exc))
        except (KeyError, TypeError, ValueError):
            result = tool_reply(failure="工作台返回的数据格式有误")
        return {"result": result}


def serve(stream, output, api):
    session = Session(api)
    while line := stream.readline(MAX_MESSAGE + 1):
        message = None
        try:
            if len(line) > MAX_MESSAGE:
                while line and not line.endswith(b"\n"):
                    line = stream.readline(MAX_MESSAGE + 1)
                raise ValueError("oversized message")
            message = json.loads(line.decode("utf-8"))
            reply = session.dispatch(message)
        except (ValueError, RecursionError):
            reply = error(-32700, "Parse error")
        if reply is not None:
            message_id = message.get("id") if isinstance(message, dict) else None
            if type(message_id) not in (str, int):
                message_id = None
            output.write((encode(dict(jsonrpc="2.0", id=message_id, **reply)) + "\n").encode("utf-8"))
            output.flush()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, choices=range(1, 65536), metavar="PORT",
                        help="use an already running scratch workbench on 127.0.0.1")
    serve(sys.stdin.buffer, sys.stdout.buffer, Workbench(parser.parse_args().port))


if __name__ == "__main__":
    main()
