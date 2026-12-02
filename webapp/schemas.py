"""配置与运行参数的预置校验模型。

前端 JS 还有一套镜像校验，这里保证绕过网页直接调 API 也过不了非法值。
"""
from __future__ import annotations

import os
import re
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from bili2text.config import MAX_MID, project_directory, SECRET_FIELDS, validate_language, validate_secret
from bili2text.importer import MAX_FILES, MAX_FILE_BYTES

ASR_MODELS = ("tiny", "base", "small", "medium", "large-v3")
DEVICES = ("cpu", "cuda")
COMPUTE_TYPES = ("int8", "int8_float16", "float16", "float32")
MODEL_SOURCES = ("auto", "modelscope", "hf")
BV_RE = re.compile(r"^BV[0-9A-Za-z]{10}$")


class ImportFileIn(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    text: str = Field(max_length=MAX_FILE_BYTES)


class ImportIn(BaseModel):
    files: list[ImportFileIn] = Field(min_length=1, max_length=MAX_FILES)


class BrowserListIn(BaseModel):
    url: str = Field(min_length=1, max_length=2048)
    scope: str = Field(default="all", pattern="^(all|charge)$")


class ConfigIn(BaseModel):
    mid: int = Field(default=0, ge=0, le=MAX_MID,
                     description="UP主UID，space.bilibili.com/后面的数字")
    sessdata: str = Field(default="", description="留空表示不修改已保存的值")
    bili_jct: str = ""
    buvid3: str = ""
    bilibili_proxy: str = ""
    youtube_cookie: str = ""
    youtube_proxy: str = ""
    douyin_cookie: str = ""
    douyin_proxy: str = ""
    clear_credentials: bool = False
    clear_secrets: list[str] = Field(default_factory=list, max_length=len(SECRET_FIELDS))
    prefer_subtitle: bool = True
    request_sleep: float = Field(default=0.6, ge=0.2, le=10.0)
    download_sleep: float = Field(default=1.0, ge=0.0, le=30.0)
    asr_model: str = "medium"
    device: str = "cpu"
    compute_type: str = "int8"
    language: str = "zh"
    initial_prompt: str = "以下是普通话的句子。"
    model_source: str = "auto"
    model_dir: str = "models"
    data_dir: str = "data"
    out_dir: str = "out"
    quality_enabled: bool = False
    quality_api_base: str = Field(default="", max_length=2048)
    quality_model: str = Field(default="", max_length=200)
    quality_api_key: str = ""
    quality_context_tokens: int = Field(default=0, ge=0, le=2**53 - 1)
    quality_max_output_tokens: int = Field(default=0, ge=0, le=2**53 - 1)
    distill_api_base: str = Field(default="", max_length=2048)
    distill_model: str = Field(default="", max_length=200)
    distill_api_key: str = ""
    distill_context_tokens: int = Field(default=0, ge=0, le=2**53 - 1)
    distill_max_output_tokens: int = Field(default=0, ge=0, le=2**53 - 1)

    @field_validator("quality_context_tokens", "quality_max_output_tokens",
                     "distill_context_tokens", "distill_max_output_tokens", mode="before")
    @classmethod
    def _model_tokens(cls, value):
        if isinstance(value, str) and value.strip().isascii() and value.strip().isdigit():
            value = int(value.strip())
        if type(value) is not int:
            raise ValueError("模型 token 限制必须是整数；0 表示自动")
        return value

    @field_validator("quality_context_tokens", "distill_context_tokens")
    @classmethod
    def _context_tokens(cls, value):
        if value and value <= 128:
            raise ValueError("上下文窗口须大于 128 token；0 表示自动")
        return value

    @field_validator("mid", mode="before")
    @classmethod
    def _mid_str(cls, v):
        if isinstance(v, str):
            v = v.strip()
            if not v:
                return 0
            if not v.isdigit():
                raise ValueError("UID 必须是纯数字（space.bilibili.com/ 后面的那串）")
            return int(v)
        return v

    @field_validator("asr_model")
    @classmethod
    def _model(cls, v):
        v = (v or "").strip()
        if not v:
            raise ValueError("转写模型不能为空")
        if v in ASR_MODELS or os.path.isdir(v):
            return v
        raise ValueError(
            f"模型名必须是 {', '.join(ASR_MODELS)} 之一，或本地模型目录的绝对路径"
        )

    @field_validator("device")
    @classmethod
    def _device(cls, v):
        if v not in DEVICES:
            raise ValueError("device 只能是 cpu 或 cuda")
        return v

    @field_validator("compute_type")
    @classmethod
    def _ctype(cls, v):
        if v not in COMPUTE_TYPES:
            raise ValueError(f"compute_type 只能是 {' / '.join(COMPUTE_TYPES)}")
        return v

    @field_validator("model_source")
    @classmethod
    def _source(cls, v):
        if v not in MODEL_SOURCES:
            raise ValueError("model_source 只能是 auto / modelscope / hf")
        return v

    @field_validator("language")
    @classmethod
    def _lang(cls, v):
        return validate_language(v)

    @field_validator(*SECRET_FIELDS)
    @classmethod
    def _secret(cls, value, info):
        return validate_secret(info.field_name, value)

    @field_validator("clear_secrets")
    @classmethod
    def _clear(cls, value):
        if any(key not in SECRET_FIELDS for key in value):
            raise ValueError("存在未知的凭证清除字段")
        return value

    @field_validator("model_dir", "data_dir", "out_dir")
    @classmethod
    def _dirs(cls, v):
        v = (v or "").strip()
        project_directory(v)
        return v

    @field_validator("request_sleep", "download_sleep", mode="before")
    @classmethod
    def _sleep_str(cls, v):
        if isinstance(v, str):
            try:
                return float(v)
            except ValueError:
                raise ValueError("间隔秒数必须是数字")
        return v

    @model_validator(mode="after")
    def _cross(self):
        if ((self.quality_context_tokens and self.quality_max_output_tokens >= self.quality_context_tokens)
                or (self.distill_context_tokens and self.distill_max_output_tokens >= self.distill_context_tokens)):
            raise ValueError("最大输出须小于上下文窗口；0 表示自动")
        if self.device == "cpu" and self.compute_type in ("float16", "float32"):
            raise ValueError("CPU 上不要用 float16/float32：慢且无收益，改用 int8")
        if self.device == "cuda" and self.compute_type in ("int8", "int8_float16"):
            raise ValueError("CUDA 上建议 compute_type=float16")
        return self


class ConfigTestIn(ConfigIn):
    test_bvid: str | None = Field(default=None, pattern=BV_RE)


class RunIn(BaseModel):
    """一次运行任务的参数；关联任务记录时保留选项和批次。"""

    artifact_dir: str = Field(default="", max_length=512)
    platform: Literal['bilibili', 'douyin'] = 'bilibili'
    mid: int | None = Field(default=None, ge=0, le=MAX_MID)
    bvids: list[str] = Field(default_factory=list, max_length=100)
    urls: list[str] = Field(default_factory=list, max_length=100)
    language: str | None = None
    limit: int | None = Field(default=None, ge=1, le=10000)
    force: bool = False
    no_subtitle: bool = False
    model: str | None = None
    task_record_id: str | None = Field(default=None, pattern="^[0-9a-f]{32}$")
    whole_season: bool = False
    batch_index: int = Field(default=0, ge=0, le=99)
    scope: str = Field(default="all", pattern="^(all|charge)$")

    @model_validator(mode='after')
    def _platform_options(self):
        if self.platform == 'douyin' and (self.mid is not None or self.bvids or self.whole_season
                                         or self.scope != 'all' or self.batch_index or self.limit is not None):
            raise ValueError('抖音任务不接受 B站 UID、BV、合集或批次选项')
        return self

    @field_validator("language")
    @classmethod
    def _language(cls, value):
        return validate_language(value) if value else None

    @field_validator("urls", mode="before")
    @classmethod
    def _urls(cls, value):
        if isinstance(value, str):
            value = value.splitlines()
        if not isinstance(value, (list, tuple)) or any(not isinstance(item, str) for item in value):
            raise ValueError("链接列表必须是每行一个的文本")
        if sum(len(item) for item in value) > 32768 or any(len(item) > 2048 for item in value):
            raise ValueError("链接输入过长；单行最多 2048 字符，总共最多 32768 字符")
        return [item.strip() for item in value if item.strip()]

    @field_validator("bvids", mode="before")
    @classmethod
    def _bvids(cls, v):
        if isinstance(v, str):
            v = v.splitlines()
        if v is None:
            return []
        if not isinstance(v, (list, tuple)) or any(not isinstance(item, str) for item in v):
            raise ValueError("BV 列表必须是文本列表或每行一个的文本")
        out = []
        for item in v:
            item = item.strip()
            if not item:
                continue
            if not BV_RE.fullmatch(item):
                raise ValueError("列表中存在非法 BV 号（应形如 BV1xxxxxxxxx）")
            out.append(item)
        return out

    @field_validator("model")
    @classmethod
    def _model(cls, v):
        if v is None or not str(v).strip():
            return None
        v = str(v).strip()
        if v in ASR_MODELS or os.path.isdir(v):
            return v
        raise ValueError(f"模型必须是 {', '.join(ASR_MODELS)} 之一或本地目录")

    # 注意：目标（mid/bvids）的"至少一个"校验不在这里做，
    # 因为本次留空时应回退到已保存的配置，必须合并 config 后才能判断，
    # 该逻辑在 app.task_start 里。


class RecordInputs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    bvids: str = Field(default="", max_length=32768)
    urls: str = Field(default="", max_length=32768)

    @model_validator(mode="after")
    def _inputs(self):
        RunIn(bvids=self.bvids, urls=self.urls)
        return self


class RecordVideo(BaseModel):
    model_config = ConfigDict(extra="forbid")
    bvid: str = Field(pattern="^BV[0-9A-Za-z]{10}$")
    title: str = Field(default="", max_length=1000)
    charge_only: bool = False


class RecordBrowserList(BaseModel):
    model_config = ConfigDict(extra="forbid")
    url: str = Field(max_length=2048)
    items: list[RecordVideo] = Field(default_factory=list, max_length=10000)
    pages: int = Field(default=0, ge=0, le=10000)
    complete: bool = False
    stopped: bool = False


class TaskRecordIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str | None = Field(default=None, pattern="^[0-9a-f]{32}$")
    browser_list: RecordBrowserList | None = None
    scope: str = Field(default="all", pattern="^(all|charge)$")
    batch_index: int = Field(default=0, ge=0, le=99)
    inputs: RecordInputs = Field(default_factory=RecordInputs)
    run_options: RunIn = Field(default_factory=RunIn)


class DouyinCollectionIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    url: str | None = Field(default=None, min_length=1, max_length=2048)
    record_id: str | None = Field(default=None, pattern="^[0-9a-f]{32}$")

    @model_validator(mode="after")
    def _source(self):
        if bool(self.url) == bool(self.record_id):
            raise ValueError("请选择新主页／合集链接，或继续一条已保存清单")
        return self


class DouyinCollectionRunIn(BaseModel):
    artifact_dir: str = Field(default="", max_length=512)
    model_config = ConfigDict(extra="forbid")
    model: str | None = None
    language: str | None = None
    force: bool = False
    no_subtitle: bool = False

    @model_validator(mode="after")
    def _options(self):
        options = RunIn(platform="douyin", **self.model_dump())
        self.model, self.language = options.model, options.language
        return self


class YoutubePreviewIn(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    url: str = Field(min_length=1, max_length=2048)


class YoutubeTaskIn(YoutubePreviewIn):
    artifact_dir: str = Field(default="", max_length=512)
    model: str | None = None
    language: str | None = None
    force: bool = False
    no_subtitle: bool = False

    @field_validator("model")
    @classmethod
    def _model(cls, value):
        return RunIn._model(value)

    @field_validator("language")
    @classmethod
    def _language(cls, value):
        return RunIn._language(value)


class YoutubeResumeIn(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class YoutubeCollectionIn(YoutubePreviewIn):
    pass


class YoutubeQueueIn(BaseModel):
    artifact_dir: str = Field(default="", max_length=512)
    model_config = ConfigDict(extra="forbid", strict=True)
    model: str | None = None
    language: str | None = None
    force: bool = False
    no_subtitle: bool = False

    @field_validator("model")
    @classmethod
    def _model(cls, value):
        return RunIn._model(value)

    @field_validator("language")
    @classmethod
    def _language(cls, value):
        return RunIn._language(value)


class XiaoetongPreviewIn(YoutubePreviewIn):
    pass


class XiaoetongCollectionIn(XiaoetongPreviewIn):
    browser: str = Field(pattern="^[A-Za-z0-9][A-Za-z0-9_-]{0,79}$")


class XiaoetongAccessIn(XiaoetongPreviewIn):
    browser: str = Field(pattern="^[A-Za-z0-9][A-Za-z0-9_-]{0,79}$")
    login_help: bool = False


class XiaoetongTaskIn(XiaoetongPreviewIn):
    artifact_dir: str = Field(default="", max_length=512)
    browser: str = Field(pattern="^[A-Za-z0-9][A-Za-z0-9_-]{0,79}$")
    model: str | None = None
    language: str | None = None
    force: bool = False

    @field_validator("model")
    @classmethod
    def _model(cls, value):
        return RunIn._model(value)

    @field_validator("language")
    @classmethod
    def _language(cls, value):
        return RunIn._language(value)


class XiaoetongResumeIn(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    browser: str | None = Field(default=None, pattern="^[A-Za-z0-9][A-Za-z0-9_-]{0,79}$")


class XiaoetongQueueIn(BaseModel):
    artifact_dir: str = Field(default="", max_length=512)
    model_config = ConfigDict(extra="forbid", strict=True)
    collection_id: str | None = Field(default=None, pattern="^[0-9a-f]{32}$")
    selected_ids: list[Annotated[str, Field(pattern="^l_[0-9a-f]{24}$")]] = Field(default_factory=list, max_length=5000)
    urls: list[Annotated[str, Field(min_length=1, max_length=2048)]] = Field(default_factory=list, max_length=5000)
    browser: str = Field(pattern="^[A-Za-z0-9][A-Za-z0-9_-]{0,79}$")
    model: str | None = None
    language: str | None = None
    force: bool = False

    @field_validator("model")
    @classmethod
    def _model(cls, value):
        return RunIn._model(value)

    @field_validator("language")
    @classmethod
    def _language(cls, value):
        return RunIn._language(value)

    @model_validator(mode="after")
    def _source(self):
        if self.collection_id:
            if not self.selected_ids or self.urls or len(set(self.selected_ids)) != len(self.selected_ids):
                raise ValueError("请明确选择不重复的目录课时，不能同时提交手动链接")
        elif self.selected_ids or not self.urls:
            raise ValueError("请填写课时链接，或选择已保存目录中的课时")
        return self
