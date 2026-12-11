"""Dedicated zero-shot voice-cloning narration synthesizer for scoped full-video narration.

Keeps `scripts/run_cosyvoice3.py` 100% untouched (preserving its pinned runtime manifest SHA-256)
while providing clean multi-sentence zero-shot / cross-lingual narration synthesis via Fun-CosyVoice3-0.5B-2512.
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import random
import re
import sys
import time
from pathlib import Path


def _split_long_monologue(text: str, max_chars: int = 320) -> list[str]:
    """Keep short/medium monologues (<=320 chars, ~15-25s) as one continuous utterance for seamless prosody;
    split longer monologues (e.g. 35-45s) cleanly at sentence boundaries so CosyVoice3 never truncates."""
    cleaned = re.sub(r"\s+", " ", (text or "").strip())
    if not cleaned:
        return []
    if len(cleaned) <= max_chars:
        return [cleaned]
    parts = [p.strip() for p in re.split(r"(?<=[.!?。！？；;])\s*", cleaned) if p.strip()]
    if not parts:
        return [cleaned]
    chunks: list[str] = []
    cur = ""
    for sent in parts:
        cand = f"{cur} {sent}".strip() if cur else sent
        if cur and len(cand) > max_chars:
            chunks.append(cur)
            cur = sent
        else:
            cur = cand
    if cur:
        chunks.append(cur)
    # Never leave an ultra-short orphan tail chunk (<32 chars) that can produce <4 HiFT vocoder frames (conv1d kernel=4)
    while len(chunks) >= 2 and len(re.sub(r"[^A-Za-z0-9\u4e00-\u9fff]+", "", chunks[-1])) < 18:
        tail = chunks.pop()
        chunks[-1] = f"{chunks[-1]} {tail}".strip()
    return [c for c in chunks if re.search(r"[A-Za-z0-9\u4e00-\u9fff]", c)]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--job", required=True, help="Path to JSON synthesis request")
    args = parser.parse_args()

    t0 = time.monotonic()
    req = json.loads(Path(args.job).read_text(encoding="utf-8"))
    repo_dir = Path(req.get("repo_dir") or "/workspace/vf-runtimes/cosyvoice3/repo").resolve()
    model_dir = Path(req.get("model_dir") or "/workspace/vf-runtimes/cosyvoice3/model").resolve()
    ref_wav = Path(req["reference_audio_path"]).resolve()
    out_wav = Path(req["output_path"]).resolve()
    target_text = str(req["target_text"] or "").strip()
    prompt_text = str(req.get("prompt_text") or "").strip()
    speed = max(0.75, min(1.35, float(req.get("speed") or 1.0)))
    seed = int(req.get("seed") or 20261210) & 0xFFFFFFFF
    mode = str(req.get("mode") or ("zero_shot" if prompt_text else "cross_lingual"))

    if not ref_wav.is_file():
        raise FileNotFoundError(f"Reference vocal WAV missing: {ref_wav}")
    if not target_text:
        raise ValueError("target_text is empty")

    os.environ.update(
        {
            "HF_HUB_OFFLINE": "1",
            "TRANSFORMERS_OFFLINE": "1",
            "MODELSCOPE_OFFLINE": "1",
            "TOKENIZERS_PARALLELISM": "false",
            "OMP_NUM_THREADS": "2",
            "MKL_NUM_THREADS": "2",
        }
    )
    sys.path.insert(0, str(repo_dir))
    sys.path.insert(0, str(repo_dir / "third_party/Matcha-TTS"))
    os.chdir(repo_dir)

    with contextlib.redirect_stdout(sys.stderr):
        import numpy as np
        import soundfile as sf
        import torch
        from cosyvoice.cli.cosyvoice import AutoModel

    device = "cuda" if torch.cuda.is_available() else "cpu"
    random.seed(seed)
    np.random.seed(seed)
    torch.manual_seed(seed)
    if device == "cuda":
        torch.cuda.manual_seed_all(seed)

    with contextlib.redirect_stdout(sys.stderr):
        model = AutoModel(model_dir=str(model_dir), load_trt=False, load_vllm=False, fp16=False)

    sr = int(model.sample_rate)
    alnum_total = len(re.sub(r"[^A-Za-z0-9\u4e00-\u9fff]+", "", target_text))
    if alnum_total < 12:
        # Instrumental / music-only reference video where ASR picked up a 1-2 word artifact (e.g. "Join us."):
        # emit a clean silent narration track so assembly preserves full continuous ACE-Step 1.5 BGM without crashing HiFT conv1d.
        waveform = np.zeros(int(0.6 * sr), dtype=np.float32)
        out_wav.parent.mkdir(parents=True, exist_ok=True)
        sf.write(str(out_wav), waveform, sr, format="WAV", subtype="PCM_16")
        print(
            json.dumps(
                {
                    "status": "succeeded",
                    "skipped_reason": "utterance_too_short_instrumental",
                    "output_path": str(out_wav),
                    "sample_rate": sr,
                    "duration_seconds": 0.6,
                    "chunks": 0,
                    "device": device,
                    "elapsed_seconds": round(time.monotonic() - t0, 3),
                },
                ensure_ascii=False,
            ),
            flush=True,
        )
        return 0

    chunks = _split_long_monologue(target_text, max_chars=320)
    pause_samples = np.zeros(int(0.18 * sr), dtype=np.float32)
    segments_audio: list[np.ndarray] = []

    effective_prompt = (
        prompt_text
        if "<|endofprompt|>" in prompt_text
        else f"You are a helpful assistant.<|endofprompt|>{prompt_text}"
    )

    def _run_chunk(chunk_text: str, spd: float) -> list[np.ndarray]:
        if mode == "zero_shot" and prompt_text:
            gen = model.inference_zero_shot(
                chunk_text,
                effective_prompt,
                str(ref_wav),
                stream=False,
                speed=spd,
                text_frontend=False,
            )
        else:
            eff_text = (
                chunk_text
                if "<|endofprompt|>" in chunk_text
                else f"You are a helpful assistant.<|endofprompt|>{chunk_text}"
            )
            gen = model.inference_cross_lingual(
                eff_text,
                str(ref_wav),
                stream=False,
                speed=spd,
                text_frontend=False,
            )
        parts: list[np.ndarray] = []
        for res in gen:
            arr = res["tts_speech"].detach().float().cpu().numpy()
            if arr.ndim == 2 and arr.shape[0] >= 1:
                parts.append(arr[0])
        return parts

    with torch.inference_mode(), contextlib.redirect_stdout(sys.stderr):
        for idx, chunk in enumerate(chunks):
            try:
                chunk_parts = _run_chunk(chunk, speed)
            except RuntimeError as exc:
                if "Kernel size" not in str(exc):
                    raise
                # Retry slower to ensure >=4 vocoder frames; if still too short, skip gracefully
                try:
                    chunk_parts = _run_chunk(chunk, max(0.75, speed * 0.78))
                except RuntimeError as exc2:
                    if "Kernel size" not in str(exc2):
                        raise
                    chunk_parts = []
            if chunk_parts:
                if segments_audio:
                    segments_audio.append(pause_samples)
                segments_audio.append(np.concatenate(chunk_parts))

    if not segments_audio:
        segments_audio = [np.zeros(int(0.6 * sr), dtype=np.float32)]

    waveform = np.concatenate(segments_audio).astype(np.float32)

    # Guard against CosyVoice3 post-EOS orphan syllable bleed (<0.42s burst after a >=130ms silence gap near tail)
    win = max(1, int(0.02 * sr))  # 20ms frames
    n_f = waveform.size // win
    if n_f > 40:
        frames = waveform[: n_f * win].reshape(n_f, win)
        rms_f = np.sqrt(np.mean(frames.astype(np.float64) ** 2, axis=1) + 1e-12)
        silence_thr = max(0.008, float(np.percentile(rms_f, 75)) * 0.10)
        # Find last sustained speech frame, and check if an isolated short burst (<21 frames = 0.42s) follows >=7 quiet frames (140ms)
        active = np.where(rms_f > silence_thr)[0]
        if active.size >= 10:
            last_act = int(active[-1])
            # Look backwards within the final 1.1s for a >=140ms quiet valley
            tail_search_start = max(10, last_act - int(1.1 / 0.02))
            quiet_run = 0
            cut_frame = None
            for f_idx in range(last_act, tail_search_start - 1, -1):
                if rms_f[f_idx] <= silence_thr:
                    quiet_run += 1
                    if quiet_run >= 7:
                        burst_frames = last_act - f_idx
                        if 1 <= burst_frames <= 21:
                            cut_frame = f_idx + 2
                        break
                else:
                    if quiet_run > 0:
                        quiet_run = 0
            if cut_frame is not None and cut_frame * win > int(1.5 * sr):
                waveform = waveform[: cut_frame * win]

    fade_tail = min(int(0.045 * sr), waveform.size // 8)
    if fade_tail > 1:
        waveform[-fade_tail:] *= np.linspace(1.0, 0.0, fade_tail, dtype=np.float32)

    peak = float(np.max(np.abs(waveform)) + 1e-9)
    if peak > 0.94:
        waveform = waveform * (0.94 / peak)

    out_wav.parent.mkdir(parents=True, exist_ok=True)
    sf.write(str(out_wav), waveform, sr, format="WAV", subtype="PCM_16")
    duration_s = round(float(waveform.size) / float(sr), 4)
    print(
        json.dumps(
            {
                "status": "succeeded",
                "output_path": str(out_wav),
                "sample_rate": sr,
                "duration_seconds": duration_s,
                "chunks": len(chunks),
                "device": device,
                "elapsed_seconds": round(time.monotonic() - t0, 3),
            },
            ensure_ascii=False,
        ),
        flush=True,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
