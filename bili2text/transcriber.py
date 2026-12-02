"""本地语音转写（faster-whisper）。

选它的三个理由：
1. 底层用 PyAV 解码，不需要单独装 ffmpeg；
2. CTranslate2 引擎支持 int8 量化，纯 CPU 也能跑；
3. 模型首次运行时自动下载，可通过 HF_ENDPOINT 走国内镜像。
"""
from __future__ import annotations

import os
from pathlib import Path

from .models import Segment
from .config import validate_language


class Transcriber:
    """懒加载模型：只有真的需要兜底转写时才吃内存。"""

    def __init__(
        self,
        model_size: str = "medium",
        device: str = "cpu",
        compute_type: str = "int8",
        language: str = "zh",
        initial_prompt: str = "以下是普通话的句子。",
        hf_endpoint: str = "https://hf-mirror.com",
        model_cache_dir: Path | None = None,
        model_source: str = "auto",
        quiet: bool = False,
        local_files_only: bool = False,
    ):
        if hf_endpoint:
            # 必须在 import faster_whisper 之前生效
            os.environ.setdefault("HF_ENDPOINT", hf_endpoint)
        self.model_size = model_size
        self.device = device
        self.compute_type = compute_type
        self.language = validate_language(language)
        self.initial_prompt = initial_prompt if self.language == "zh" else None
        self.detected_language = ""
        self.model_cache_dir = model_cache_dir
        self.model_source = model_source
        self.quiet = quiet
        self.local_files_only = local_files_only
        self._model = None

    @property
    def model(self):
        if self._model is None:
            from faster_whisper import WhisperModel

            from .model_hub import resolve_model

            resolved = resolve_model(
                self.model_size, self.model_cache_dir, self.model_source,
                quiet=self.quiet, local_files_only=self.local_files_only,
            )
            if not self.quiet:
                print(f"[asr] 加载 {self.model_size} ({self.device}/{self.compute_type})")
            self._model = WhisperModel(
                resolved, device=self.device, compute_type=self.compute_type,
                local_files_only=self.local_files_only,
            )
        return self._model

    def transcribe(self, audio_path: Path) -> list[Segment]:
        segments, info = self.model.transcribe(
            str(audio_path),
            language=None if self.language == "auto" else self.language,
            initial_prompt=self.initial_prompt,   # 逼出标点与简体
            vad_filter=True,                      # 长音频必开，防静音段漂移
            vad_parameters={"min_silence_duration_ms": 500},
            beam_size=5,
            condition_on_previous_text=False,     # 防止整段重复
        )
        out: list[Segment] = []
        self.detected_language = info.language
        for seg in segments:
            text = (seg.text or "").strip()
            if text:
                out.append(Segment(float(seg.start), float(seg.end), text))
        return out
