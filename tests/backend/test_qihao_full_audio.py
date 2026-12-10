from __future__ import annotations

import shutil
import subprocess
import wave
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from app.services.qihao_full_audio import (
    QIHAO75_SCOPED_TABLE_ID,
    _ace_step_custom_workflow,
    _estimate_music_signature,
    _extract_best_vocal_prompt_wav,
    deterministic_paraphrase_fallback,
    is_scoped_qihao75_record,
    mux_qihao75_master_audio,
)


def test_strict_75_video_scope_isolation():
    for idx in (1, 6, 12, 50, 75):
        rec = SimpleNamespace(
            feishu_table_id=QIHAO75_SCOPED_TABLE_ID,
            product_name=f"起号视频{idx}",
            reference_video_id=f"ref_{idx}",
        )
        assert is_scoped_qihao75_record(rec) is True

    # Out-of-range numbers must NEVER match
    for bad_idx in (0, 76, 77, 100):
        rec = SimpleNamespace(
            feishu_table_id=QIHAO75_SCOPED_TABLE_ID,
            product_name=f"起号视频{bad_idx}",
            reference_video_id="ref_x",
        )
        assert is_scoped_qihao75_record(rec) is False

    # Normal product videos must NEVER match even in the same table
    for prod in ("棉花糖脆皮捏捏33", "恐龙蛋捏捏22", "玫瑰花透明长条2", "起号视频", "起号视频6_副本"):
        rec = SimpleNamespace(
            feishu_table_id=QIHAO75_SCOPED_TABLE_ID,
            product_name=prod,
            reference_video_id="ref_p",
        )
        assert is_scoped_qihao75_record(rec) is False

    # Different Feishu table or missing reference_video_id must NEVER match
    assert is_scoped_qihao75_record(
        SimpleNamespace(feishu_table_id="tblAnotherTable", product_name="起号视频6", reference_video_id="ref_6")
    ) is False
    assert is_scoped_qihao75_record(
        SimpleNamespace(feishu_table_id=QIHAO75_SCOPED_TABLE_ID, product_name="起号视频6", reference_video_id=None)
    ) is False


def test_music_signature_and_vocal_prompt_extraction(tmp_path: Path):
    sr = 24000
    t = np.linspace(0.0, 6.0, sr * 6, endpoint=False)
    # A minor triad (A3=220, C4=261.63, E4=329.63) pulsed at 100 BPM (0.6s beat period)
    pulse = 0.5 + 0.5 * np.maximum(0.0, np.sin(2 * np.pi * (100.0 / 60.0) * t))
    a_minor = pulse * (
        0.35 * np.sin(2 * np.pi * 220.0 * t)
        + 0.25 * np.sin(2 * np.pi * 261.63 * t)
        + 0.25 * np.sin(2 * np.pi * 329.63 * t)
    )
    sig = _estimate_music_signature(a_minor.astype(np.float32), sr=sr)
    assert 68 <= sig["bpm"] <= 156
    assert "minor" in sig["keyscale"] or "major" in sig["keyscale"]
    assert "BPM" in sig["mood_caption"]

    wf = _ace_step_custom_workflow(
        caption=sig["mood_caption"],
        bpm=sig["bpm"],
        keyscale=sig["keyscale"],
        duration=16.5,
        seed=12345,
        prefix="video_factory_music/test",
    )
    assert wf["2"]["inputs"]["lyrics"] == "[Instrumental]"
    assert wf["2"]["inputs"]["keyscale"] == sig["keyscale"]

    out_wav = tmp_path / "prompt.wav"
    segments = [
        {"start": 0.2, "end": 2.6, "text": "Be careful when you decide to hurt someone"},
        {"start": 2.7, "end": 5.5, "text": "because some people pray to God."},
    ]
    p_text, ws, we = _extract_best_vocal_prompt_wav(a_minor.astype(np.float32), segments, out_wav, sr=sr)
    assert "Be careful" in p_text
    assert we > ws
    assert out_wav.is_file()
    with wave.open(str(out_wav), "rb") as w:
        assert w.getframerate() == 24000
        assert w.getnchannels() == 1


def test_deterministic_paraphrase_fallback_multilingual():
    en = deterministic_paraphrase_fallback("Be careful when you decide to hurt someone because some people pray.", "en")
    assert "Think twice before you choose to wound another soul" in en
    es = deterministic_paraphrase_fallback("¿Por qué engañar si simplemente puedes irte? Si no eres feliz, vete.", "es")
    assert "Para qué mentir" in es


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg required")
def test_mux_qihao75_master_audio_sidechain_roundtrip(tmp_path: Path):
    sr = 24000
    t = np.linspace(0.0, 4.0, sr * 4, endpoint=False)
    bgm = (0.3 * np.sin(2 * np.pi * 220.0 * t)).astype(np.float32)
    vo = (0.45 * np.sin(2 * np.pi * 180.0 * t[: sr * 3])).astype(np.float32)

    bgm_wav = tmp_path / "bgm.wav"
    vo_wav = tmp_path / "vo.wav"
    for p, arr in ((bgm_wav, bgm), (vo_wav, vo)):
        pcm = np.round(arr * 32767.0).astype(np.int16)
        with wave.open(str(p), "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(sr)
            wf.writeframes(pcm.tobytes())

    mp4 = tmp_path / "muted_visual.mp4"
    subprocess.run(
        [
            "ffmpeg", "-y", "-v", "error",
            "-f", "lavfi", "-i", "color=c=black:s=320x576:r=24:d=3.5",
            "-an", "-c:v", "libx264", "-pix_fmt", "yuv420p",
            str(mp4),
        ],
        check=True,
    )
    mux_qihao75_master_audio(
        mp4,
        {"bgm_path": str(bgm_wav), "narration_path": str(vo_wav), "lead_in_seconds": 0.2},
        snapshot_duration=3.5,
    )
    assert mp4.is_file() and mp4.stat().st_size > 2048
