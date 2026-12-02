"""配置加载。

优先级：命令行参数 > config.json > 这里的默认值。
config.json 里的未知字段会被忽略，方便随手加注释字段。
"""
from __future__ import annotations

import json
import os
from http.cookies import SimpleCookie
from dataclasses import dataclass, fields
from pathlib import Path, PureWindowsPath
from urllib.parse import unquote, urlsplit

from .storage import atomic_write, project_lock

ROOT = Path(os.environ.get("BILI2TEXT_WORKSPACE") or Path(__file__).resolve().parent.parent).resolve()
CONFIG_PATH = ROOT / "config.json"
MAX_MID = 2**53 - 1  # 网页以 JavaScript Number 传递 UID，必须保持整数精度。
SECRET_FIELDS = ("sessdata", "bili_jct", "buvid3", "bilibili_proxy",
                 "youtube_cookie", "youtube_proxy", "douyin_cookie", "douyin_proxy",
                 "quality_api_key", "distill_api_key")
REMOTE_MODEL_FIELDS = ("api_base", "model", "api_key", "context_tokens", "max_output_tokens")
DISTILL_FIELDS = {f"distill_{field}" for field in REMOTE_MODEL_FIELDS}
# 与锁定的 faster-whisper 1.2.1 保持一致，字幕入口不导入推理引擎。
LANGUAGES = frozenset(("auto af am ar as az ba be bg bn bo br bs ca cs cy da de el en es et eu fa fi fo fr gl gu "
                      "ha haw he hi hr ht hu hy id is it ja jw ka kk km kn ko la lb ln lo lt lv mg mi mk ml mn mr "
                      "ms mt my ne nl nn no oc pa pl ps pt ro ru sa sd si sk sl sn so sq sr su sv sw ta te tg th "
                      "tk tl tr tt uk ur uz vi yi yo zh yue").split())


def validate_language(value: str) -> str:
    if not isinstance(value, str) or value.strip().lower() not in LANGUAGES:
        raise ValueError("不支持的语言代码；自动检测用 auto，中文用 zh，英文用 en")
    return value.strip().lower()


def validate_secret(name: str, value: str) -> str:
    if not isinstance(value, str) or len(value) > 16384 or any(ord(c) < 32 or ord(c) == 127 for c in value):
        raise ValueError("凭证或代理格式无效（不得含控制字符，最多 16384 字符）")
    value = value.strip()
    if (name in ("sessdata", "bili_jct", "buvid3") or name.endswith(("_api_key", "_proxy"))) and len(value.encode("utf-8")) > 4096:
        raise ValueError("凭据及代理地址最多 4096 字节")
    if value and name.endswith("_proxy"):
        try:
            parts = urlsplit(value)
            if parts.scheme != "http" or not parts.hostname or not parts.port or parts.path not in ("", "/") or parts.query or parts.fragment:
                raise ValueError
        except ValueError:
            raise ValueError("代理须为带端口的 http:// 地址，可含认证信息；目标连接仍验证 HTTPS") from None
    if value and name.endswith("_cookie"):
        cookies = SimpleCookie()
        try:
            cookies.load(value)
            if not cookies:
                raise ValueError
        except Exception:
            raise ValueError("Cookie 请填写 name=value; name2=value2 格式") from None
    return value


def secret_values(cfg) -> list[str]:
    values = [getattr(cfg, key) for key in SECRET_FIELDS if getattr(cfg, key)]
    for key in ("bilibili_proxy", "youtube_proxy", "douyin_proxy"):
        proxy = urlsplit(getattr(cfg, key))
        values.extend(unquote(part) for part in (proxy.username, proxy.password) if part)
    for key in ("youtube_cookie", "douyin_cookie"):
        cookies = SimpleCookie(getattr(cfg, key))
        values.extend(cookie.value for cookie in cookies.values() if cookie.value)
    return sorted(set(values), key=len, reverse=True)


def project_directory(value: str) -> Path:
    """可写目录必须是项目内的相对路径，包括已有链接的实际目标。"""
    if not isinstance(value, str) or not value.strip():
        raise ValueError("目录不能为空")
    value = value.strip()
    parts = value.replace("\\", "/").split("/")
    if (PureWindowsPath(value).anchor or value.startswith(("/", "\\"))
            or ".." in parts or any(c in '<>:"|?*' or ord(c) < 32 for c in value)
            or any(p.rstrip(". ") != p for p in parts if p not in ("", "."))):
        raise ValueError("目录必须是项目内的相对路径，不能包含根路径或上级目录")
    root = ROOT.resolve()
    path = (root / Path(*parts)).resolve()
    if path == root or not path.is_relative_to(root):
        raise ValueError("目录不能指向项目根目录或项目外部")
    return path


@dataclass
class Config:
    # ---- 目标 ----
    # UP 主 UID，就是 space.bilibili.com/<这里> 的那串数字
    mid: int = 0

    # ---- 登录凭证 ----
    # 只填 SESSDATA 就能解锁字幕接口；留空则全部走本地转写兜底
    sessdata: str = ""
    bili_jct: str = ""
    buvid3: str = ""
    bilibili_proxy: str = ""
    youtube_cookie: str = ""
    youtube_proxy: str = ""
    douyin_cookie: str = ""
    douyin_proxy: str = ""

    # ---- 抓取 ----
    prefer_subtitle: bool = True
    request_sleep: float = 0.6
    # 清单每页条数；请求间隔统一作用于实际 HTTP 发起，不依赖识别耗时。
    batch_size: int = 50

    # ---- 下载 ----
    download_sleep: float = 1.0

    # ---- 转写 ----
    # 纯 CPU 建议 medium + int8；有显卡可换 large-v3 + float16
    asr_model: str = "medium"
    device: str = "cpu"
    compute_type: str = "int8"
    language: str = "zh"
    initial_prompt: str = "以下是普通话的句子。"
    hf_endpoint: str = "https://hf-mirror.com"
    # 模型来源：auto（先试 ModelScope 再回退 HF）/ modelscope / hf
    model_source: str = "auto"
    model_dir: str = "models"

    # 云端正文简介及标题一致性检查；旧配置不自动外发稿件。
    quality_enabled: bool = False
    quality_api_base: str = ""
    quality_model: str = ""
    quality_api_key: str = ""
    quality_context_tokens: int = 0
    quality_max_output_tokens: int = 0
    distill_api_base: str = ""
    distill_model: str = ""
    distill_api_key: str = ""
    distill_context_tokens: int = 0
    distill_max_output_tokens: int = 0

    # ---- 输出 ----
    data_dir: str = "data"
    out_dir: str = "out"

    def __post_init__(self) -> None:
        if type(self.mid) is not int or not 0 <= self.mid <= MAX_MID:
            raise ValueError(f"UID 必须是 0 到 {MAX_MID} 之间的整数")
        self.language = validate_language(self.language)
        for name in SECRET_FIELDS:
            setattr(self, name, validate_secret(name, getattr(self, name)))
        from .quality import validate_quality_url
        if not isinstance(self.quality_enabled, bool):
            raise ValueError("内容校验开关必须是布尔值")
        for prefix in ("quality", "distill"):
            base, model, _, context, output = (getattr(self, f"{prefix}_{field}") for field in REMOTE_MODEL_FIELDS)
            setattr(self, f"{prefix}_api_base", validate_quality_url(base))
            if not isinstance(model, str) or len(model) > 200 or any(ord(c) < 32 or ord(c) == 127 for c in model):
                raise ValueError("模型名称无效")
            setattr(self, f"{prefix}_model", model.strip())
            if any(type(value) is not int or not 0 <= value <= 2**53 - 1 for value in (context, output)):
                raise ValueError("模型 token 限制必须是非负安全整数；0 表示自动")
            if context and context <= 128:
                raise ValueError("上下文窗口须大于 128 token；0 表示自动")
            if context and output >= context:
                raise ValueError("最大输出须小于上下文窗口；0 表示自动")
        if self.quality_enabled and not all((self.quality_api_base, self.quality_model, self.quality_api_key)):
            raise ValueError("启用内容校验需要 API URL、API Key 和模型名")
        for value in (self.model_dir, self.data_dir, self.out_dir):
            project_directory(value)

    @classmethod
    def load(cls, path: Path | None = None) -> "Config":
        path = Path(path) if path else CONFIG_PATH
        raw: dict = {}
        if path.exists():
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
            except json.JSONDecodeError as exc:
                raise ValueError("配置 JSON 格式有误，请检查配置或恢复备份") from exc
        if not isinstance(raw, dict):
            raise ValueError("配置必须是 JSON 对象")
        known = {f.name for f in fields(cls)}
        if not DISTILL_FIELDS.intersection(raw):
            raw.update({f"distill_{field}": raw[f"quality_{field}"] for field in REMOTE_MODEL_FIELDS
                        if f"quality_{field}" in raw})
        return cls(**{k: v for k, v in raw.items() if k in known})

    def save(self, path: Path | None = None) -> None:
        path = Path(path) if path else CONFIG_PATH
        self.__post_init__()
        data = {f.name: getattr(self, f.name) for f in fields(self)}
        with project_lock(self.state_path):
            if path.exists():
                atomic_write(path.with_name("config.backup.json"), path.read_bytes())
            atomic_write(path, json.dumps(data, ensure_ascii=False, indent=2))

    # ---- 目录 ----
    @property
    def audio_dir(self) -> Path:
        return project_directory(str(Path(self.data_dir) / "audio"))

    @property
    def transcript_dir(self) -> Path:
        return project_directory(str(Path(self.data_dir) / "transcripts"))

    @property
    def output_dir(self) -> Path:
        return project_directory(self.out_dir)

    @property
    def state_path(self) -> Path:
        return ROOT / "state.json"

    @property
    def model_cache_dir(self) -> Path:
        return project_directory(self.model_dir)

    def ensure_dirs(self) -> None:
        self.__post_init__()
        for d in (self.audio_dir, self.transcript_dir, self.output_dir):
            d.mkdir(parents=True, exist_ok=True)
