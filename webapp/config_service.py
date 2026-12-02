"""配置的读取、校验、原子落盘与备份。

落盘保护三步：
1. 先校验（调用方已用 pydantic 校验，这里兜底 dataclass 字段名）；
2. 旧文件先复制成 config.backup.json（保存上一版，随时可回滚）；
3. 新内容写临时文件后 os.replace 原子替换，断电也不会写坏 config.json。
"""
from __future__ import annotations

from dataclasses import fields
from urllib.parse import urlsplit

from fastapi.exceptions import RequestValidationError
from bili2text.config import CONFIG_PATH, Config, DISTILL_FIELDS, REMOTE_MODEL_FIELDS, SECRET_FIELDS
from bili2text.storage import project_lock

from .schemas import ConfigIn


def load_config() -> Config:
    return Config.load()


def config_as_dict(cfg: Config | None = None) -> dict:
    cfg = cfg or load_config()
    return {f.name: getattr(cfg, f.name) for f in fields(cfg)}


_PUBLIC_FIELDS = (
    "mid", "prefer_subtitle", "request_sleep", "batch_size", "download_sleep",
    "asr_model", "device", "compute_type", "language", "initial_prompt",
    "model_source", "model_dir", "data_dir", "out_dir",
    "quality_enabled", "quality_api_base", "quality_model", "quality_context_tokens", "quality_max_output_tokens",
    *sorted(DISTILL_FIELDS - set(SECRET_FIELDS)),
)
_CREDENTIALS = SECRET_FIELDS


def public_config(cfg: Config | dict | None = None) -> dict:
    data = cfg if isinstance(cfg, dict) else config_as_dict(cfg)
    public = {key: data[key] for key in _PUBLIC_FIELDS if key in data}
    public.update({f"{key}_set": bool(data.get(key)) for key in _CREDENTIALS})
    return public


def secret_updates(cfg: Config, payload: ConfigIn) -> dict:
    clear = set(payload.clear_secrets)
    if payload.clear_credentials:
        clear.update(("sessdata", "bili_jct", "buvid3"))
    return {key: "" if key in clear else (getattr(payload, key).strip() or getattr(cfg, key))
            for key in _CREDENTIALS}


def model_key_host_error(cfg: Config, payload: ConfigIn, base: str, prefix: str = "quality") -> str:
    field = f"{prefix}_api_key"
    if not base or not getattr(cfg, field) or getattr(payload, field) or field in payload.clear_secrets:
        return ""
    try:
        changed = urlsplit(base).hostname != urlsplit(getattr(cfg, f"{prefix}_api_base")).hostname
    except ValueError:
        return ""  # 接口地址由模型客户端及保存配置时的校验处理。
    return "模型接口主机已更改，请填写新主机的 API Key，或明确清除旧 Key。" if changed else ""


def model_test_values(cfg: Config, body: ConfigIn, prefix: str) -> dict:
    values = {field: getattr(cfg, field) for field in (f"{prefix}_{f}" for f in REMOTE_MODEL_FIELDS)}
    for field, value in body.model_dump(include=values.keys(), exclude_unset=True).items():
        values[field] = value
    values[f"{prefix}_api_key"] = secret_updates(cfg, body)[f"{prefix}_api_key"]
    if (values[f"{prefix}_api_base"].strip().rstrip("/") != getattr(cfg, f"{prefix}_api_base")
            or values[f"{prefix}_model"].strip() != getattr(cfg, f"{prefix}_model")):
        for field in ("context_tokens", "max_output_tokens"):
            if f"{prefix}_{field}" not in body.model_fields_set:
                values[f"{prefix}_{field}"] = 0
    return values


def save_config(payload: ConfigIn) -> dict:
    with project_lock(Config().state_path):
        existing = load_config()
        data = config_as_dict(existing)
        model_fields = DISTILL_FIELDS | {"quality_enabled", *(f"quality_{field}" for field in REMOTE_MODEL_FIELDS)}
        controls = {"clear_credentials", "clear_secrets"}
        # 单独保存模型或切换自动校验时，不用表单默认值覆盖已有转写设置。
        fresh = payload.model_dump(exclude=controls | (model_fields - payload.model_fields_set),
                                   exclude_unset=payload.model_fields_set <= (model_fields | controls))
        for prefix in ("quality", "distill"):
            model_values = model_test_values(existing, payload, prefix)
            key_error = model_key_host_error(existing, payload, model_values[f"{prefix}_api_base"], prefix)
            if key_error:
                raise RequestValidationError([{"loc": ("body", f"{prefix}_api_key"), "msg": key_error, "type": "value_error"}])
            fresh.update(model_values)
        fresh.update(secret_updates(existing, payload))
        data.update(fresh)
        cfg = Config(**data)
        cfg.save(CONFIG_PATH)
        return config_as_dict(cfg)
