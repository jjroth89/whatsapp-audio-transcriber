import os
import sys
import threading
from pathlib import Path
from typing import Dict, Any, Optional
from .base import BaseTranscriber
from ..hardware import (
    HardwareProfile,
    detect_hardware,
    recommended_batch_size,
    recommended_stt_workers,
    resolve_model_cache_dir,
)

class LocalWhisperTranscriber(BaseTranscriber):
    """Adaptive faster-whisper inference running on NVIDIA CUDA or fallback CPU."""

    def __init__(
        self,
        model_name: str = "large-v3",
        device: str = "auto",
        compute_type: str = "auto",
        batch_size: Optional[int] = None,
        beam_size: int = 5,
        cache_dir: Optional[Path] = None,
        num_workers: Optional[int] = None,
    ):
        try:
            import ctranslate2
            from faster_whisper import WhisperModel, BatchedInferencePipeline
        except ImportError as e:
            raise RuntimeError(
                "faster-whisper and ctranslate2 are required for LocalWhisperTranscriber. "
                "Install them with: pip install faster-whisper"
            ) from e

        # Resolve hardware automatically
        self.profile: HardwareProfile = detect_hardware(device, compute_type)
        self.model_name = model_name
        self.device = self.profile.device
        self.compute_type = self.profile.compute_type
        self.batch_size = recommended_batch_size(self.profile, batch_size)
        self.num_workers = recommended_stt_workers(self.profile, num_workers)
        self.beam_size = beam_size
        self._pipeline_cls = BatchedInferencePipeline
        self._thread_local = threading.local()

        resolved_cache = resolve_model_cache_dir(cache_dir)
        download_root = str(resolved_cache) if resolved_cache else None

        cpu_threads = max(1, min(12, (os.cpu_count() or 8) // 2))
        self._raw_model = WhisperModel(
            model_name,
            device=self.device,
            compute_type=self.compute_type,
            cpu_threads=cpu_threads,
            num_workers=self.num_workers,
            download_root=download_root
        )
        self._pipeline = self._get_pipeline()

    def _get_pipeline(self):
        pipeline = getattr(self._thread_local, "pipeline", None)
        if pipeline is None:
            pipeline = self._pipeline_cls(model=self._raw_model)
            self._thread_local.pipeline = pipeline
        return pipeline

    def transcribe(
        self,
        audio_path: Path,
        prompt: Optional[str] = None,
        language: Optional[str] = None
    ) -> Dict[str, Any]:
        target_lang = language or "pt"

        def _run(use_vad: bool, use_batched: bool = True):
            kwargs = {
                "language": target_lang,
                "beam_size": self.beam_size,
                "vad_filter": use_vad,
                "word_timestamps": True,
                "condition_on_previous_text": False,
                "initial_prompt": prompt,
                "temperature": 0.0,
            }
            if use_batched:
                kwargs["batch_size"] = self.batch_size
                seg_iter, info = self._get_pipeline().transcribe(str(audio_path), **kwargs)
            else:
                seg_iter, info = self._raw_model.transcribe(str(audio_path), **kwargs)

            collected_segs = []
            for s in seg_iter:
                words = []
                for w in (getattr(s, "words", None) or []):
                    words.append({
                        "start": round(float(w.start), 3) if w.start is not None else None,
                        "end": round(float(w.end), 3) if w.end is not None else None,
                        "word": w.word,
                        "probability": round(float(w.probability), 3) if getattr(w, "probability", None) is not None else None
                    })
                collected_segs.append({
                    "start": round(float(s.start), 3) if s.start is not None else None,
                    "end": round(float(s.end), 3) if s.end is not None else None,
                    "text": s.text.strip(),
                    "avg_logprob": round(float(s.avg_logprob), 3) if getattr(s, "avg_logprob", None) is not None else None,
                    "no_speech_prob": round(float(s.no_speech_prob), 3) if getattr(s, "no_speech_prob", None) is not None else None,
                    "words": words
                })
            return collected_segs, info

        retried_no_vad = False
        try:
            segments, info = _run(use_vad=True, use_batched=True)
        except Exception as exc:
            if "no clip timestamps found" in str(exc).lower():
                retried_no_vad = True
                segments, info = _run(use_vad=False, use_batched=False)
            else:
                raise

        if not any(s["text"] for s in segments) and not retried_no_vad:
            retried_no_vad = True
            segments, info = _run(use_vad=False, use_batched=False)

        full_text = " ".join(s["text"] for s in segments if s["text"]).strip()
        alerts = []
        if retried_no_vad:
            alerts.append("retried_without_vad")
        if not full_text:
            alerts.append("inaudible_or_silent")
        if any(s.get("avg_logprob") is not None and s["avg_logprob"] < -0.85 for s in segments):
            alerts.append("low_confidence_review")

        detected_lang = getattr(info, "language", target_lang)
        lang_prob = round(float(getattr(info, "language_probability", 1.0)), 3)
        duration = round(float(getattr(info, "duration", 0.0)), 2)

        return {
            "text": full_text,
            "duration": duration,
            "language": detected_lang,
            "confidence": lang_prob,
            "segments": segments,
            "alerts": alerts,
            "engine": f"faster-whisper/{self.model_name} ({self.device}:{self.compute_type})"
        }
