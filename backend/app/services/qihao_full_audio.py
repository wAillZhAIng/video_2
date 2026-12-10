"""Scoped full-video coherent new BGM + same-voice paraphrased narration pipeline.

STRICT SCOPE INVARIANT:
This module ONLY activates for the 75 `起号视频` records (`起号视频1` .. `起号视频75`)
in Feishu table `tblVtjouz9F0855v` (`is_scoped_qihao75_record`).
All other tasks / product videos NEVER enter this pipeline and strictly follow the
3-Layer Zero-BGM `ambient_only` rules.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import math
import re
import subprocess
import sys
import urllib.request
import wave
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
import numpy as np
from sqlalchemy import select

from app.core.config import PROJECT_ROOT
from app.core.errors import AppError
from app.core.paths import safe_media_path
from app.models import AIService, AssemblyRender, ManagedFile, ReferenceVideo
from app.services.audio_bgm_guard import _istft, _median_filter_axis, _stft
from app.services.background_music import (
    MODEL as ACE_STEP_MODEL,
    _await_audio,
    _configured_gpu_peers,
    _idle,
    _measure,
    _request,
    _sha256,
    _write_json,
    probe_model,
    register_track,
)
from app.services.gpu_gate import gpu_submission

logger = logging.getLogger(__name__)

QIHAO75_SCOPED_TABLE_ID = "tblVtjouz9F0855v"
_QIHAO75_PRODUCT_NAME_RE = re.compile(r"^起号视频(?:[1-9]|[1-6]\d|7[0-5])$")

ASR_ENDPOINT = "http://127.0.0.1:8778/factory/transcribe"
ASR_MODEL_ID = "Systran/faster-whisper-small"
COSYVOICE_PYTHON = Path("/workspace/vf-runtimes/cosyvoice3/venv/bin/python")
COSYVOICE_REPO = Path("/workspace/vf-runtimes/cosyvoice3/repo")
COSYVOICE_MODEL = Path("/workspace/vf-runtimes/cosyvoice3/model")
QWEN3_PYTHON = Path("/venv/main/bin/python3")
QWEN3_WEIGHTS = Path("/workspace/ComfyUI/models/text_encoders/qwen_3_4b.safetensors")
QWEN3_TOKENIZER = Path("/workspace/ComfyUI/comfy/text_encoders/qwen25_tokenizer")

_PITCH_NAMES = ("C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B")
_KS_MAJOR = np.array([6.35, 2.23, 3.48, 2.33, 4.38, 4.09, 2.52, 5.19, 2.39, 3.66, 2.29, 2.88], dtype=np.float64)
_KS_MINOR = np.array([6.33, 2.68, 3.52, 5.38, 2.60, 3.53, 2.54, 4.75, 3.98, 2.69, 3.34, 3.17], dtype=np.float64)


def is_scoped_qihao75_record(rec: Any) -> bool:
    """Return True EXCLUSIVELY for the 75 `起号视频1..75` rows in table `tblVtjouz9F0855v`."""
    if rec is None:
        return False
    if not getattr(rec, "reference_video_id", None):
        return False
    table_id = str(getattr(rec, "feishu_table_id", "") or "").strip()
    if table_id != QIHAO75_SCOPED_TABLE_ID:
        return False
    prod_name = str(getattr(rec, "product_name", "") or "").strip()
    return bool(_QIHAO75_PRODUCT_NAME_RE.fullmatch(prod_name))


def deterministic_paraphrase_fallback(text: str, lang: str = "en") -> str:
    """Zero-dependency rhetorical paraphrase fallback if offline Qwen3 subprocess is unavailable."""
    out = re.sub(r"\s+", " ", (text or "").strip())
    if not out:
        return ""
    if lang == "es":
        swaps = [
            (r"\bPor qué engañar\b", "Para qué mentir"),
            (r"\bsimplemente puedes irte\b", "puedes marcharte sin más"),
            (r"\bSi no eres feliz\b", "Cuando ya no sientas felicidad"),
            (r"\bno destruyas a alguien\b", "jamás lastimes a la persona"),
            (r"\bel valor de ser honesto\b", "la valentía de hablar con la verdad"),
            (r"\bsolo porque\b", "únicamente porque"),
        ]
    elif lang in {"zh", "yue"}:
        swaps = [
            ("不要", "切勿"),
            ("因为", "只因"),
            ("其实", "事实上"),
            ("所以", "因此"),
            ("如果", "倘若"),
            ("永远", "始终"),
        ]
    else:
        swaps = [
            (r"\bBe careful when you decide to\b", "Think twice before you choose to"),
            (r"\bhurt someone\b", "wound another soul"),
            (r"\bbecause some people\b", "for there are people who"),
            (r"\bwhen they come back\b", "whenever they try to return"),
            (r"\btrust me\b", "believe this"),
            (r"\byou got to remember\b", "always keep in mind"),
            (r"\bit's not about you\b", "it has nothing to do with you"),
            (r"\bLet them lose you\b", "Allow them to walk away"),
            (r"\bIf they don't see your value\b", "When someone fails to recognize your worth"),
            (r"\bI don't care what people say\b", "Other people's opinions hold no weight over me"),
            (r"\bdon't take revenge\b", "never seek payback yourself"),
            (r"\bwaste of energy\b", "drain on your spirit"),
            (r"\btoo busy\b", "unavailable"),
        ]
    for pat, rep in swaps:
        out = re.sub(pat, rep, out, flags=re.IGNORECASE if not pat.startswith("[\u4e00") else 0)
    if lang == "en":
        out = re.sub(r"\b(\d{1,3})\s*:\s*(\d{1,3})\b", r"\1 verse \2", out)
    return out.strip()


def _estimate_music_signature( accompaniment: np.ndarray, sr: int = 24000) -> dict[str, Any]:
    """Measure original BGM tempo (BPM), musical key/mode, and mood descriptor from accompaniment waveform."""
    sig = np.asarray(accompaniment, dtype=np.float32)
    if sig.size < sr:
        return {
            "bpm": 96,
            "keyscale": "A minor",
            "mood_caption": "Warm contemplative cinematic piano and soft ambient pad underscore, smooth continuous emotional flow.",
        }

    n_fft = 2048
    hop = 512
    spec, _ = _stft(sig, n_fft=n_fft, hop=hop)
    mag = np.abs(spec).astype(np.float64)
    freqs = np.fft.rfftfreq(n_fft, d=1.0 / sr)

    # 1. Tempo BPM via onset flux autocorrelation (68..156 BPM)
    band_rhythm = (freqs >= 55.0) & (freqs <= 4500.0)
    env = np.sum(mag[band_rhythm, :], axis=0)
    flux = np.maximum(0.0, np.diff(env, prepend=env[:1]))
    flux_c = flux - np.mean(flux)
    bpm = 96
    min_lag = max(4, int(round((60.0 / 156.0) * sr / hop)))
    max_lag = min(flux_c.size - 2, int(round((60.0 / 68.0) * sr / hop)))
    denom = float(np.sum(flux_c * flux_c))
    if max_lag > min_lag and denom > 1e-12:
        ac = np.correlate(flux_c, flux_c, mode="full")[flux_c.size - 1 :]
        best_lag = min_lag + int(np.argmax(ac[min_lag : max_lag + 1]))
        est_bpm = int(round(60.0 * sr / (hop * max(1, best_lag))))
        bpm = max(68, min(156, est_bpm))

    # 2. 12-pitch-class chroma & Krumhansl-Schmuckler key/mode correlation
    chroma = np.zeros(12, dtype=np.float64)
    pitch_band = (freqs >= 110.0) & (freqs <= 2400.0)
    mean_mag = np.mean(mag[pitch_band, :], axis=1)
    for f_hz, val in zip(freqs[pitch_band], mean_mag):
        midi = 69.0 + 12.0 * math.log2(max(f_hz, 1.0) / 440.0)
        pc = int(round(midi)) % 12
        chroma[pc] += float(val)

    keyscale = "A minor"
    mode = "minor"
    if float(np.sum(chroma)) > 1e-9:
        c_norm = (chroma - np.mean(chroma)) / (np.std(chroma) + 1e-9)
        best_corr = -999.0
        for root in range(12):
            maj_t = np.roll(_KS_MAJOR, root)
            min_t = np.roll(_KS_MINOR, root)
            maj_c = float(np.mean(c_norm * ((maj_t - np.mean(maj_t)) / np.std(maj_t))))
            min_c = float(np.mean(c_norm * ((min_t - np.mean(min_t)) / np.std(min_t))))
            if maj_c > best_corr:
                best_corr = maj_c
                keyscale = f"{_PITCH_NAMES[root]} major"
                mode = "major"
            if min_c > best_corr:
                best_corr = min_c
                keyscale = f"{_PITCH_NAMES[root]} minor"
                mode = "minor"

    # 3. Spectral centroid -> tailored ACE-Step instrumental mood descriptor
    centroid_band = (freqs >= 80.0) & (freqs <= 8000.0)
    w_sum = float(np.sum(np.mean(mag[centroid_band, :], axis=1)) + 1e-9)
    centroid_hz = float(np.sum(freqs[centroid_band] * np.mean(mag[centroid_band, :], axis=1)) / w_sum)

    if mode == "minor":
        if centroid_hz < 1350.0:
            mood = (
                f"{bpm} BPM, {keyscale}. Warm contemplative cinematic felt piano and deep atmospheric ambient pad underscore, "
                "intimate emotional depth, smooth continuous arrangement."
            )
        else:
            mood = (
                f"{bpm} BPM, {keyscale}. Emotional modern cinematic ambient strings, soft electric piano chords and subtle steady pulse, "
                "reflective inspirational mood, seamless continuous progression."
            )
    else:
        if bpm >= 108:
            mood = (
                f"{bpm} BPM, {keyscale}. Uplifting motivational cinematic ambient underscore, warm acoustic piano, "
                "soft atmospheric synth bed and gentle forward momentum."
            )
        else:
            mood = (
                f"{bpm} BPM, {keyscale}. Serene inspiring warm piano and lush ambient pad underscore, "
                "sincere hopeful cinematic atmosphere, smooth continuous flow."
            )

    return {
        "bpm": bpm,
        "keyscale": keyscale,
        "spectral_centroid_hz": round(centroid_hz, 1),
        "mood_caption": mood,
    }


def _separate_vocal_and_accompaniment_24k(
    ref_video_path: Path,
    *,
    ffmpeg_path: str,
    work_dir: Path,
) -> tuple[np.ndarray, np.ndarray]:
    """Decode stereo 24kHz audio and isolate center-channel vocal vs musical accompaniment."""
    raw_f32 = work_dir / "ref_stereo_24k.f32"
    try:
        subprocess.run(
            [
                ffmpeg_path,
                "-nostdin",
                "-y",
                "-v",
                "error",
                "-i",
                str(ref_video_path),
                "-vn",
                "-ac",
                "2",
                "-ar",
                "24000",
                "-t",
                "90",
                "-f",
                "f32le",
                str(raw_f32),
            ],
            capture_output=True,
            timeout=45,
            check=True,
            shell=False,
        )
        interleaved = np.frombuffer(raw_f32.read_bytes(), dtype=np.float32)
        if interleaved.size < 4800:
            return np.zeros(24000, dtype=np.float32), np.zeros(24000, dtype=np.float32)
        pairs = interleaved[: (interleaved.size // 2) * 2].reshape(-1, 2)
        left, right = pairs[:, 0], pairs[:, 1]
        mid = 0.5 * (left + right)
        side = 0.5 * (left - right)

        n_fft = 1024
        hop = 256
        spec_m, win = _stft(mid, n_fft=n_fft, hop=hop)
        spec_s, _ = _stft(side, n_fft=n_fft, hop=hop)
        mag_m = np.abs(spec_m).astype(np.float64)
        mag_s = np.abs(spec_s).astype(np.float64)
        freqs = np.fft.rfftfreq(n_fft, d=1.0 / 24000.0)

        # Center-panned speech mask (suppresses wide-stereo piano/pad BGM cleanly)
        has_stereo_width = float(np.mean(mag_s)) > 0.06 * float(np.mean(mag_m) + 1e-9)
        if has_stereo_width:
            center_mask = (mag_m**2) / (mag_m**2 + 2.2 * (mag_s**2) + 1e-12)
        else:
            center_mask = np.ones_like(mag_m)

        # Speech band emphasis (85 Hz .. 7600 Hz)
        speech_band = np.ones_like(freqs, dtype=np.float64)
        speech_band[freqs < 85.0] = 0.02
        speech_band[freqs > 7800.0] = 0.05

        vocal_spec = spec_m * (center_mask * speech_band[:, None]).astype(np.float32)
        accomp_spec = spec_m * (1.0 - 0.75 * center_mask * speech_band[:, None]).astype(np.float32) + spec_s
        vocal_24k = _istft(vocal_spec, win, mid.size, n_fft=n_fft, hop=hop)
        accomp_24k = _istft(accomp_spec, win, mid.size, n_fft=n_fft, hop=hop)
        return vocal_24k, accomp_24k
    finally:
        raw_f32.unlink(missing_ok=True)


def _transcribe_reference_16k(
    ref_video_path: Path,
    *,
    ffmpeg_path: str,
    work_dir: Path,
) -> dict[str, Any]:
    """Call local faster-whisper ASR service on 127.0.0.1:8778 (`MAX_AUDIO_BYTES <= 3MB`, so <=85s 16kHz PCM16)."""
    wav_16k = work_dir / "ref_asr_16k.wav"
    try:
        subprocess.run(
            [
                ffmpeg_path,
                "-nostdin",
                "-y",
                "-v",
                "error",
                "-i",
                str(ref_video_path),
                "-vn",
                "-ac",
                "1",
                "-ar",
                "16000",
                "-t",
                "85",
                "-c:a",
                "pcm_s16le",
                str(wav_16k),
            ],
            capture_output=True,
            timeout=45,
            check=True,
            shell=False,
        )
        b64 = base64.b64encode(wav_16k.read_bytes()).decode("ascii")
        req = urllib.request.Request(
            ASR_ENDPOINT,
            data=json.dumps({"model": ASR_MODEL_ID, "audio_base64": b64}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=60) as resp:
            return json.loads(resp.read().decode("utf-8"))
    finally:
        wav_16k.unlink(missing_ok=True)


def _extract_best_vocal_prompt_wav(
    vocal_24k: np.ndarray,
    segments: list[dict[str, Any]],
    out_wav: Path,
    *,
    sr: int = 24000,
) -> tuple[str, float, float]:
    """Select the cleanest 3.6..9.2s contiguous speech segment window and write clean padded 24kHz WAV."""
    best_group: list[dict[str, Any]] = []
    best_score = -1e9
    n = len(segments)
    for i in range(n):
        t0 = float(segments[i]["start"])
        group: list[dict[str, Any]] = []
        for j in range(i, n):
            seg = segments[j]
            t1 = float(seg["end"])
            span = t1 - t0
            if span > 9.5 and group:
                break
            if j > i and (float(seg["start"]) - float(segments[j - 1]["end"])) > 1.25 and group:
                break
            group.append(seg)
            if 3.2 <= span <= 9.5:
                i0 = max(0, int(t0 * sr))
                i1 = min(vocal_24k.size, int(t1 * sr))
                if i1 - i0 > sr:
                    rms = float(np.sqrt(np.mean(vocal_24k[i0:i1].astype(np.float64) ** 2)) + 1e-9)
                    # Prefer ~5.5-7.5s windows that end at a real inter-sentence pause (prevents next-word phoneme bleed)
                    next_gap = (
                        float(segments[j + 1]["start"]) - t1
                        if (j + 1) < n
                        else 0.5
                    )
                    pause_bonus = 1.2 if next_gap >= 0.18 else (-0.8 if next_gap < 0.04 else 0.0)
                    punct_bonus = 0.6 if str(seg.get("text") or "").strip().endswith((".", "!", "?", "。", "！", "？")) else 0.0
                    len_bonus = -abs(span - 6.2) * 0.08
                    score = float(20.0 * np.log10(rms)) + len_bonus + pause_bonus + punct_bonus
                    if score > best_score:
                        best_score = score
                        best_group = list(group)

    if not best_group:
        best_group = segments[: min(3, len(segments))]
    last_seg = best_group[-1]
    last_idx = next((idx for idx, s in enumerate(segments) if s is last_seg), len(segments) - 1)
    gap_after = (
        float(segments[last_idx + 1]["start"]) - float(last_seg["end"])
        if (last_idx + 1) < len(segments)
        else 0.30
    )
    tail_margin = min(0.04, max(-0.04, gap_after * 0.4 - 0.02))
    t_start = max(0.0, float(best_group[0]["start"]) - 0.04)
    t_end = min(float(vocal_24k.size) / sr, max(t_start + 1.0, float(last_seg["end"]) + tail_margin))
    prompt_text = " ".join(str(s.get("text") or "").strip() for s in best_group if str(s.get("text") or "").strip()).strip()
    if prompt_text and prompt_text[-1] not in ".!?。！？":
        prompt_text += "."

    s0 = max(0, int(round(t_start * sr)))
    s1 = min(vocal_24k.size, max(s0 + sr // 2, int(round(t_end * sr))))
    clip = vocal_24k[s0:s1].astype(np.float64).copy()

    # Smooth 40ms fade-in and 65ms fade-out + 150ms clean silence tail to prevent CosyVoice3 onset breath artifacts
    fi = min(int(0.040 * sr), clip.size // 6)
    fo = min(int(0.065 * sr), clip.size // 5)
    if fi > 1:
        clip[:fi] *= np.linspace(0.0, 1.0, fi)
    if fo > 1:
        clip[-fo:] *= np.linspace(1.0, 0.0, fo)

    peak = float(np.max(np.abs(clip)) + 1e-9)
    clip = clip * (0.70 / peak)
    pad_tail = np.zeros(int(0.15 * sr), dtype=np.float64)
    final_clip = np.concatenate([clip, pad_tail])
    pcm16 = np.round(np.clip(final_clip, -0.98, 0.98) * 32767.0).astype(np.int16)

    out_wav.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(out_wav), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(pcm16.tobytes())
    return prompt_text, round(t_start, 3), round(t_end, 3)


def _run_qwen3_paraphrase(
    source_text: str,
    language: str,
    *,
    ref_speech_span: float,
    target_video_duration: float,
    lead_in_seconds: float,
    work_dir: Path,
) -> tuple[str, str]:
    """Paraphrase `source_text` in the same language, scaling word/char budget to fit `target_video_duration`."""
    lang = (language or "en").strip().lower()
    is_cjk = lang in {"zh", "yue", "ja"}
    avail_s = max(2.5, target_video_duration - lead_in_seconds - 0.45)
    duration_ratio = min(1.0, avail_s / max(2.5, ref_speech_span))
    if is_cjk:
        orig_units = max(10, len(re.sub(r"\s+", "", source_text)))
    else:
        orig_units = max(6, len(source_text.split()))
    target_units = max(6, int(round(orig_units * duration_ratio * 0.92)))

    helper = PROJECT_ROOT / "scripts/paraphrase_qwen3_narration.py"
    py_exe = str(QWEN3_PYTHON) if QWEN3_PYTHON.is_file() else sys.executable
    if helper.is_file() and QWEN3_WEIGHTS.is_file() and QWEN3_TOKENIZER.is_dir():
        req_json = work_dir / "qwen3_paraphrase_req.json"
        out_json = work_dir / "qwen3_paraphrase_out.json"
        req_json.write_text(
            json.dumps(
                {
                    "source_text": source_text,
                    "language": lang,
                    "target_units": target_units,
                    "weights_path": str(QWEN3_WEIGHTS),
                    "tokenizer_dir": str(QWEN3_TOKENIZER),
                    "output_json": str(out_json),
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        try:
            proc = subprocess.run(
                [py_exe, str(helper), "--job", str(req_json)],
                capture_output=True,
                text=True,
                timeout=120,
                shell=False,
            )
            if proc.returncode == 0 and out_json.is_file():
                res = json.loads(out_json.read_text(encoding="utf-8"))
                cand = str(res.get("paraphrased_text") or "").strip()
                if cand:
                    return cand, "qwen3_4b_local"
            else:
                logger.warning("Qwen3 paraphrase subprocess non-zero (%s): %s", proc.returncode, (proc.stderr or "")[-400:])
        except Exception as exc:
            logger.warning("Qwen3 paraphrase subprocess error, using deterministic fallback: %s", exc)
        finally:
            req_json.unlink(missing_ok=True)

    return deterministic_paraphrase_fallback(source_text, lang), "deterministic_fallback"


def _run_cosyvoice3_narration(
    *,
    ref_vocal_wav: Path,
    prompt_text: str,
    target_text: str,
    output_wav: Path,
    target_video_duration: float,
    lead_in_seconds: float,
    seed: int,
    ffmpeg_path: str,
    work_dir: Path,
) -> tuple[float, float]:
    """Synthesize continuous cloned narration WAV and fit cleanly inside `target_video_duration`."""
    helper = PROJECT_ROOT / "scripts/synthesize_cloned_narration.py"
    py_exe = str(COSYVOICE_PYTHON) if COSYVOICE_PYTHON.is_file() else sys.executable
    req_json = work_dir / "cosyvoice_narration_req.json"
    raw_wav = work_dir / "cosyvoice_narration_raw.wav"
    req_json.write_text(
        json.dumps(
            {
                "repo_dir": str(COSYVOICE_REPO),
                "model_dir": str(COSYVOICE_MODEL),
                "reference_audio_path": str(ref_vocal_wav),
                "prompt_text": prompt_text,
                "target_text": target_text,
                "output_path": str(raw_wav),
                "speed": 1.0,
                "seed": seed,
                "mode": "zero_shot" if prompt_text else "cross_lingual",
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    try:
        proc = subprocess.run(
            [py_exe, str(helper), "--job", str(req_json)],
            capture_output=True,
            text=True,
            timeout=240,
            shell=False,
        )
        if proc.returncode != 0 or not raw_wav.is_file():
            raise RuntimeError(f"CosyVoice3 synthesis failed (rc={proc.returncode}): {(proc.stderr or '')[-500:]}")
        with wave.open(str(raw_wav), "rb") as wf:
            raw_dur = float(wf.getnframes()) / float(wf.getframerate())

        eff_lead_in = float(lead_in_seconds)
        max_avail = max(1.5, target_video_duration - eff_lead_in - 0.22)
        if raw_dur > max_avail and eff_lead_in > 0.08:
            eff_lead_in = max(0.08, target_video_duration - raw_dur - 0.22)
            max_avail = max(1.5, target_video_duration - eff_lead_in - 0.22)

        output_wav.parent.mkdir(parents=True, exist_ok=True)
        if raw_dur > max_avail * 1.015:
            tempo = min(1.32, raw_dur / max_avail)
            subprocess.run(
                [
                    ffmpeg_path,
                    "-nostdin",
                    "-y",
                    "-v",
                    "error",
                    "-i",
                    str(raw_wav),
                    "-af",
                    f"atempo={tempo:.5f}",
                    "-ar",
                    "24000",
                    "-ac",
                    "1",
                    "-c:a",
                    "pcm_s16le",
                    str(output_wav),
                ],
                capture_output=True,
                timeout=45,
                check=True,
                shell=False,
            )
            with wave.open(str(output_wav), "rb") as wf:
                final_dur = float(wf.getnframes()) / float(wf.getframerate())
        else:
            raw_wav.replace(output_wav)
            final_dur = raw_dur
        return round(final_dur, 4), round(eff_lead_in, 3)
    finally:
        req_json.unlink(missing_ok=True)
        raw_wav.unlink(missing_ok=True)


def _ace_step_custom_workflow(*, caption: str, bpm: int, keyscale: str, duration: float, seed: int, prefix: str) -> dict[str, Any]:
    length = max(10.0, math.ceil(duration * 25.0) / 25.0)
    nodes = (
        "CheckpointLoaderSimple",
        "TextEncodeAceStepAudio1.5",
        "EmptyAceStep1.5LatentAudio",
        "ModelSamplingAuraFlow",
        "ConditioningZeroOut",
        "KSampler",
        "VAEDecodeAudio",
        "SaveAudio",
    )

    def node(idx: int, **inputs: Any) -> dict[str, Any]:
        return {"class_type": nodes[idx], "inputs": inputs}

    full_tags = "Instrumental underscore, no vocals, no singing, no narration or sound effects. " + caption
    return {
        "1": node(0, ckpt_name=ACE_STEP_MODEL),
        "2": node(
            1,
            clip=["1", 1],
            tags=full_tags,
            lyrics="[Instrumental]",
            seed=seed,
            bpm=int(max(60, min(180, bpm))),
            duration=length,
            timesignature="4",
            language="unknown",
            keyscale=keyscale,
            generate_audio_codes=False,
            cfg_scale=2,
            temperature=0.85,
            top_p=0.9,
            top_k=0,
            min_p=0,
        ),
        "3": node(2, seconds=length, batch_size=1),
        "4": node(3, model=["1", 0], shift=3),
        "5": node(4, conditioning=["2", 0]),
        "6": node(
            5,
            model=["4", 0],
            seed=seed,
            steps=8,
            cfg=1,
            sampler_name="euler",
            scheduler="simple",
            denoise=1,
            positive=["2", 0],
            negative=["5", 0],
            latent_image=["3", 0],
        ),
        "7": node(6, samples=["6", 0], vae=["1", 2]),
        "8": node(7, audio=["7", 0], filename_prefix=prefix),
    }


async def _generate_qihao_ace_bgm(
    settings,
    *,
    project_id: str,
    service: dict[str, Any],
    music_sig: dict[str, Any],
    target_duration: float,
) -> dict[str, Any] | None:
    req_dur = round(float(target_duration) + 1.5, 2)
    spec = {
        "bpm": music_sig["bpm"],
        "keyscale": music_sig["keyscale"],
        "mood_caption": music_sig["mood_caption"],
        "duration": req_dur,
    }
    key = hashlib.sha256(json.dumps(["qihao75_bgm_v1", service["base_url"], spec], sort_keys=True).encode("utf-8")).hexdigest()
    relative = f"assemblies/{project_id}/qihao75_audio/bgm_{key[:20]}.flac"
    path = safe_media_path(settings.media_root, relative)
    receipt_path = path.with_suffix(".json")
    if receipt_path.is_file() and path.is_file():
        saved = json.loads(receipt_path.read_text(encoding="utf-8"))
        if saved.get("sha256") == await asyncio.to_thread(_sha256, path):
            return saved

    if not await _idle(settings, service):
        return None
    await probe_model(settings, service)
    path.parent.mkdir(parents=True, exist_ok=True)
    prompt_id = str(uuid4())
    prefix = f"video_factory_music/{prompt_id}"
    seed = int(key[:10], 16) & 0x7FFFFFFF
    graph = _ace_step_custom_workflow(
        caption=music_sig["mood_caption"],
        bpm=music_sig["bpm"],
        keyscale=music_sig["keyscale"],
        duration=req_dur,
        seed=seed,
        prefix=prefix,
    )
    intent = {"prompt_id": prompt_id, "prefix": prefix, "model_id": service["model_id"]}
    reply = await _request(
        settings,
        service,
        "POST",
        "/prompt",
        json={"prompt": graph, "prompt_id": prompt_id, "client_id": prompt_id},
    )
    if 400 <= reply.status_code < 500:
        raise AppError(502, "qihao_music_rejected", "ACE-Step 1.5 配乐工作流提交被拒绝：" + reply.text[:360])
    if reply.is_success:
        returned = reply.json().get("prompt_id")
        if isinstance(returned, str) and len(returned) >= 8:
            intent["prompt_id"] = returned

    item = await _await_audio(settings, service, intent, target_duration)
    dl = await _request(settings, service, "GET", "/view", params={k: item[k] for k in ("filename", "subfolder", "type")})
    dl.raise_for_status()
    if not dl.content.startswith(b"fLaC"):
        raise AppError(502, "qihao_music_invalid", "ACE-Step 1.5 未返回有效 FLAC 配乐文件")
    tmp = path.with_suffix(".partial.flac")
    try:
        tmp.write_bytes(dl.content)
        length = await asyncio.to_thread(_measure, tmp, settings, target_duration)
        digest = await asyncio.to_thread(_sha256, tmp)
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)
    receipt = {
        **intent,
        "relative_path": relative,
        "duration_seconds": length,
        "sha256": digest,
        "bpm": music_sig["bpm"],
        "keyscale": music_sig["keyscale"],
        "mood_caption": music_sig["mood_caption"],
    }
    _write_json(receipt_path, receipt)
    return receipt


def _register_owned_media(session, render_id: str, relative_path: str, sha256: str, kind: str) -> None:
    row = session.scalar(select(ManagedFile).where(ManagedFile.relative_path == relative_path))
    if not row:
        row = ManagedFile(relative_path=relative_path)
        session.add(row)
    owner = {"table": "assembly_renders", "id": render_id}
    owners = row.ownership_json or []
    row.ownership_json = owners if owner in owners else [*owners, owner]
    row.state = "active"
    row.metadata_json = {"kind": kind, "verified_owned": True, "sha256": sha256}


@gpu_submission
async def prepare_qihao75_render_audio(
    settings,
    session_factory,
    render_id: str,
    snapshot: dict[str, Any],
) -> dict[str, Any] | None:
    """Prepare full-video continuous ACE-Step 1.5 BGM + CosyVoice3 same-voice paraphrased narration."""
    qcfg = dict(snapshot.get("qihao75_full_audio") or {})
    if not qcfg.get("enabled"):
        return {}

    project_id = str(snapshot["project_id"])
    target_duration = float(snapshot["duration"])
    ref_video_id = str(qcfg.get("reference_video_id") or "")
    service = qcfg.get("music_service_snapshot")

    try:
        with session_factory() as session:
            row = session.get(AssemblyRender, render_id)
            if not row or row.status != "queued":
                return None
            rv = session.get(ReferenceVideo, ref_video_id) if ref_video_id else None
            if not rv or not rv.relative_path:
                raise AppError(409, "qihao_reference_video_missing", "起号视频缺少原始参考视频，无法提取原声线与配乐特征")
            ref_video_abs = safe_media_path(settings.media_root, rv.relative_path, must_exist=True)
            if not service:
                from app.services.background_music import freeze_service
                service = freeze_service(session, project_id)
            if not service:
                raise AppError(409, "music_service_not_configured", "起号视频整段背景音乐需要已启用的本机 ACE-Step 1.5 服务")
            current_svc = session.get(AIService, service["service_id"])
            if not current_svc or not current_svc.enabled:
                raise AppError(409, "music_service_disabled", "本机 ACE-Step 1.5 背景音乐服务未启用")
            service = {**service, "gpu_peer_origins": _configured_gpu_peers(session, settings)}
            row.metadata_json = {"progress": 0, "stage": "qihao75_audio_analysis"}
            session.commit()

        if not await _idle(settings, service):
            return None

        work_rel_dir = f"assemblies/{project_id}/qihao75_audio"
        work_dir = safe_media_path(settings.media_root, work_rel_dir)
        work_dir.mkdir(parents=True, exist_ok=True)
        master_receipt_file = work_dir / f"master_plan_{round(target_duration * 1000)}.json"

        # Reuse cached audio bundle if already generated and verified on disk
        if master_receipt_file.is_file():
            cached = json.loads(master_receipt_file.read_text(encoding="utf-8"))
            bgm_p = safe_media_path(settings.media_root, cached["bgm"]["relative_path"])
            narr_rel = cached.get("narration", {}).get("relative_path")
            narr_ok = True
            if narr_rel:
                np_path = safe_media_path(settings.media_root, narr_rel)
                narr_ok = np_path.is_file() and _sha256(np_path) == cached["narration"].get("sha256")
            if bgm_p.is_file() and _sha256(bgm_p) == cached["bgm"].get("sha256") and narr_ok:
                return {
                    "bgm_path": str(bgm_p),
                    "narration_path": str(safe_media_path(settings.media_root, narr_rel)) if narr_rel else None,
                    "lead_in_seconds": float(cached.get("narration", {}).get("lead_in_seconds") or 0.0),
                    "receipt": cached,
                }

        # Free ComfyUI cached models so RTX 5090 VRAM is completely open for Qwen3-4B & CosyVoice3
        try:
            await _request(settings, service, "POST", "/free", json={"unload_models": True, "free_memory": True})
        except Exception:
            pass

        # 1. Separate reference audio stems + measure BPM/Key/Mood + run Faster-Whisper ASR
        vocal_24k, accomp_24k = await asyncio.to_thread(
            _separate_vocal_and_accompaniment_24k,
            ref_video_abs,
            ffmpeg_path=settings.ffmpeg_path,
            work_dir=work_dir,
        )
        music_sig = await asyncio.to_thread(_estimate_music_signature, accomp_24k, 24000)
        asr_data = await asyncio.to_thread(
            _transcribe_reference_16k,
            ref_video_abs,
            ffmpeg_path=settings.ffmpeg_path,
            work_dir=work_dir,
        )

        segments = [s for s in (asr_data.get("segments") or []) if str(s.get("text") or "").strip()]
        source_transcript = str(asr_data.get("text") or "").strip()
        language = str(asr_data.get("language") or "en").strip().lower()
        has_speech = bool(segments and len(source_transcript) >= 6)

        narration_info: dict[str, Any] = {"has_narration": False}
        narration_abs_path: str | None = None
        eff_lead_in = 0.0

        # 2. If original reference video has spoken narration, paraphrase & clone voice timbre
        if has_speech:
            with session_factory() as session:
                row = session.get(AssemblyRender, render_id)
                if row and row.status == "queued":
                    row.metadata_json = {"progress": 0, "stage": "qihao75_cloned_narration"}
                    session.commit()

            first_start = max(0.0, float(segments[0]["start"]))
            last_end = max(first_start + 1.0, float(segments[-1]["end"]))
            ref_speech_span = max(1.5, last_end - first_start)
            lead_in_target = min(1.1, max(0.10, first_start))

            prompt_rel = f"{work_rel_dir}/ref_vocal_prompt.wav"
            prompt_abs = safe_media_path(settings.media_root, prompt_rel)
            prompt_text, win_s, win_e = await asyncio.to_thread(
                _extract_best_vocal_prompt_wav,
                vocal_24k,
                segments,
                prompt_abs,
            )

            paraphrased_text, paraphrase_engine = await asyncio.to_thread(
                _run_qwen3_paraphrase,
                source_transcript,
                language,
                ref_speech_span=ref_speech_span,
                target_video_duration=target_duration,
                lead_in_seconds=lead_in_target,
                work_dir=work_dir,
            )

            narr_rel = f"{work_rel_dir}/cloned_narration_{round(target_duration * 1000)}.wav"
            narr_abs = safe_media_path(settings.media_root, narr_rel)
            seed_int = int.from_bytes(hashlib.sha256(project_id.encode("utf-8")).digest()[:4], "big") & 0x7FFFFFFF
            synth_dur, eff_lead_in = await asyncio.to_thread(
                _run_cosyvoice3_narration,
                ref_vocal_wav=prompt_abs,
                prompt_text=prompt_text,
                target_text=paraphrased_text,
                output_wav=narr_abs,
                target_video_duration=target_duration,
                lead_in_seconds=lead_in_target,
                seed=seed_int,
                ffmpeg_path=settings.ffmpeg_path,
                work_dir=work_dir,
            )
            narr_sha = await asyncio.to_thread(_sha256, narr_abs)
            prompt_sha = await asyncio.to_thread(_sha256, prompt_abs)
            narration_abs_path = str(narr_abs)
            narration_info = {
                "has_narration": True,
                "language": language,
                "source_transcript": source_transcript,
                "paraphrased_text": paraphrased_text,
                "paraphrase_engine": paraphrase_engine,
                "voice_model": "Fun-CosyVoice3-0.5B-2512",
                "prompt_window_seconds": [win_s, win_e],
                "prompt_text": prompt_text,
                "prompt_relative_path": prompt_rel,
                "prompt_sha256": prompt_sha,
                "relative_path": narr_rel,
                "sha256": narr_sha,
                "duration_seconds": synth_dur,
                "lead_in_seconds": eff_lead_in,
            }

        # 3. Generate continuous full-video new BGM via ACE-Step 1.5 Turbo on ComfyUI
        with session_factory() as session:
            row = session.get(AssemblyRender, render_id)
            if row and row.status == "queued":
                row.metadata_json = {"progress": 0, "stage": "qihao75_background_music"}
                session.commit()

        bgm_receipt = await _generate_qihao_ace_bgm(
            settings,
            project_id=project_id,
            service=service,
            music_sig=music_sig,
            target_duration=target_duration,
        )
        if not bgm_receipt:
            return None

        try:
            if await _idle(settings, service):
                await _request(settings, service, "POST", "/free", json={"unload_models": True, "free_memory": True})
        except Exception:
            pass

        master_receipt = {
            "scope": "qihao75_only",
            "product_name": qcfg.get("product_name"),
            "feishu_record_id": qcfg.get("feishu_record_id"),
            "reference_video_id": ref_video_id,
            "target_duration_seconds": target_duration,
            "bgm": bgm_receipt,
            "narration": narration_info,
        }
        _write_json(master_receipt_file, master_receipt)

        with session_factory() as session:
            row = session.get(AssemblyRender, render_id)
            if row:
                register_track(session, render_id, bgm_receipt)
                if narration_info.get("has_narration"):
                    _register_owned_media(
                        session,
                        render_id,
                        narration_info["relative_path"],
                        narration_info["sha256"],
                        "qihao75_cloned_narration",
                    )
                    _register_owned_media(
                        session,
                        render_id,
                        narration_info["prompt_relative_path"],
                        narration_info["prompt_sha256"],
                        "qihao75_vocal_prompt",
                    )
                session.commit()

        bgm_abs = safe_media_path(settings.media_root, bgm_receipt["relative_path"], must_exist=True)
        return {
            "bgm_path": str(bgm_abs),
            "narration_path": narration_abs_path,
            "lead_in_seconds": eff_lead_in,
            "receipt": master_receipt,
        }
    except Exception as exc:
        logger.exception("Qihao75 full-video audio preparation failed for render %s", render_id)
        with session_factory() as session:
            row = session.get(AssemblyRender, render_id)
            if row and row.status == "queued":
                row.status = "failed"
                row.error_message = exc.message if isinstance(exc, AppError) else f"起号视频全片配乐/同声线旁白合成失败：{exc}"
                session.commit()
        return None


def mux_qihao75_master_audio(
    assembled_mp4: Path,
    qihao_audio: dict[str, Any],
    *,
    snapshot_duration: float,
    ffmpeg_path: str = "ffmpeg",
) -> None:
    """Mux the continuous ACE-Step 1.5 BGM + cloned narration onto the 4K visual MP4 (`-c:v copy`)."""
    bgm_path = Path(qihao_audio["bgm_path"])
    narr_path = Path(qihao_audio["narration_path"]) if qihao_audio.get("narration_path") else None
    lead_in_s = max(0.0, float(qihao_audio.get("lead_in_seconds") or 0.0))
    dur = float(snapshot_duration)
    fade_in = min(0.38, dur / 4.0)
    fade_out = min(0.95, dur / 3.0)
    fade_out_st = max(0.0, dur - fade_out)

    tmp_out = assembled_mp4.with_suffix(".qihao_master.mp4")
    try:
        if narr_path and narr_path.is_file():
            delay_samples = int(round(lead_in_s * 48000.0))
            filter_complex = (
                f"[1:a:0]aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo,"
                f"atrim=start=0:duration={dur:.8f},asetpts=PTS-STARTPTS,"
                f"volume=0.175,afade=t=in:st=0:d={fade_in:.6f},afade=t=out:st={fade_out_st:.6f}:d={fade_out:.6f}[bgm_raw];"
                f"[2:a:0]aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo,"
                f"highpass=f=80,acompressor=threshold=-20dB:ratio=2.6:attack=8:release=110:makeup=2.4dB,"
                f"adelay={delay_samples}S:all=1,apad,atrim=start=0:duration={dur:.8f},asetpts=PTS-STARTPTS,"
                f"asplit=2[vo_sc][vo_mix];"
                f"[bgm_raw][vo_sc]sidechaincompress=threshold=0.025:ratio=3.4:attack=25:release=320[bgm_ducked];"
                f"[vo_mix][bgm_ducked]amix=inputs=2:duration=first:normalize=0:dropout_transition=0,"
                f"alimiter=limit=0.96:level=0:latency=1[master_a]"
            )
            cmd = [
                ffmpeg_path,
                "-nostdin",
                "-y",
                "-v",
                "error",
                "-i",
                str(assembled_mp4),
                "-i",
                str(bgm_path),
                "-i",
                str(narr_path),
                "-filter_complex",
                filter_complex,
                "-map",
                "0:v:0",
                "-map",
                "[master_a]",
                "-c:v",
                "copy",
                "-c:a",
                "aac",
                "-b:a",
                "192k",
                "-ar",
                "48000",
                "-shortest",
                "-t",
                f"{dur:.8f}",
                "-movflags",
                "+faststart",
                str(tmp_out),
            ]
        else:
            filter_complex = (
                f"[1:a:0]aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo,"
                f"atrim=start=0:duration={dur:.8f},asetpts=PTS-STARTPTS,"
                f"volume=0.251,afade=t=in:st=0:d={fade_in:.6f},afade=t=out:st={fade_out_st:.6f}:d={fade_out:.6f},"
                f"alimiter=limit=0.96:level=0:latency=1[master_a]"
            )
            cmd = [
                ffmpeg_path,
                "-nostdin",
                "-y",
                "-v",
                "error",
                "-i",
                str(assembled_mp4),
                "-i",
                str(bgm_path),
                "-filter_complex",
                filter_complex,
                "-map",
                "0:v:0",
                "-map",
                "[master_a]",
                "-c:v",
                "copy",
                "-c:a",
                "aac",
                "-b:a",
                "192k",
                "-ar",
                "48000",
                "-shortest",
                "-t",
                f"{dur:.8f}",
                "-movflags",
                "+faststart",
                str(tmp_out),
            ]
        subprocess.run(cmd, capture_output=True, timeout=180, check=True, shell=False)
        if not tmp_out.is_file() or tmp_out.stat().st_size < 1024:
            raise RuntimeError("Qihao75 mastered MP4 output is missing or empty")
        tmp_out.replace(assembled_mp4)
    finally:
        tmp_out.unlink(missing_ok=True)
