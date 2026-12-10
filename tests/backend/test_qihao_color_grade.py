from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import cv2
import numpy as np
import pytest

from app.services.automatic_final import export_target, timeline_parameters
from app.services.qihao_color_grade import (
    align_shot_video_to_reference_grade,
    analyze_reference_color_profile,
    apply_grade_transform_to_frame,
    sanitize_qihao_transition_spoilers,
)


def test_sanitize_qihao_transition_spoilers():
    raw = "0.0秒-1.5秒，欧美中年男性神情严肃激昂地向右微转头；1.5秒-2.7秒，男子举起右手在胸前做强调手势；2.7秒-3.0秒，通过模糊转场切入海滨灯塔"
    cleaned = sanitize_qihao_transition_spoilers(raw)
    assert "模糊转场" not in cleaned
    assert "举起右手" in cleaned

    raw2 = "0.0秒-1.2秒，欧美男性微低头垂眸沉思；1.6秒-2.0秒，画面自然压暗淡出至纯黑过渡至下一镜"
    cleaned2 = sanitize_qihao_transition_spoilers(raw2)
    assert "淡出至纯黑" not in cleaned2
    assert "微低头垂眸沉思" in cleaned2


def test_monochrome_and_colored_lut_frame_transfer():
    # Synthetic warm colorful BGR image (strong orange/yellow sunset saturation)
    h, w = 128, 128
    grad = np.linspace(30, 220, w, dtype=np.float32)[None, :]
    warm_bgr = np.zeros((h, w, 3), dtype=np.uint8)
    warm_bgr[:, :, 2] = np.clip(grad * 1.10, 0, 255).astype(np.uint8)  # R high
    warm_bgr[:, :, 1] = np.clip(grad * 0.78, 0, 255).astype(np.uint8)  # G medium
    warm_bgr[:, :, 0] = np.clip(grad * 0.42, 0, 255).astype(np.uint8)  # B low

    hsv_before = cv2.cvtColor(warm_bgr, cv2.COLOR_BGR2HSV).astype(np.float32)
    assert float(hsv_before[:, :, 1].mean()) > 100.0

    gen_stats = {
        "L_mean": 120.0,
        "L_std": 45.0,
        "a_mean": 142.0,
        "a_std": 12.0,
        "b_mean": 158.0,
        "b_std": 18.0,
        "sat_median": 145.0,
    }
    mono_target = {
        "L_mean": 88.0,
        "L_std": 52.0,
        "a_mean": 128.0,
        "a_std": 1.0,
        "b_mean": 128.2,
        "b_std": 1.0,
        "sat_median": 2.5,
    }
    mono_out = apply_grade_transform_to_frame(
        warm_bgr,
        gen_stats=gen_stats,
        target_stats=mono_target,
        is_monochrome=True,
    )
    hsv_mono = cv2.cvtColor(mono_out, cv2.COLOR_BGR2HSV).astype(np.float32)
    assert float(hsv_mono[:, :, 1].mean()) < 4.0

    # Cool teal-blue low-saturation LUT target (b < 128 cool blue, sat ~25)
    cool_target = {
        "L_mean": 75.0,
        "L_std": 42.0,
        "a_mean": 126.0,
        "a_std": 4.0,
        "b_mean": 121.0,
        "b_std": 5.0,
        "sat_median": 25.0,
    }
    cool_out = apply_grade_transform_to_frame(
        warm_bgr,
        gen_stats=gen_stats,
        target_stats=cool_target,
        is_monochrome=False,
    )
    lab_cool = cv2.cvtColor(cool_out, cv2.COLOR_BGR2LAB).astype(np.float32)
    hsv_cool = cv2.cvtColor(cool_out, cv2.COLOR_BGR2HSV).astype(np.float32)
    # Warm yellow (b=158) must shift cleanly into cool blue-neutral (<126) and lower saturation
    assert float(lab_cool[:, :, 2].mean()) < 126.5
    assert float(hsv_cool[:, :, 1].mean()) < float(hsv_before[:, :, 1].mean()) * 0.55


def test_qihao75_natural_transitions_preserved_on_tight_clips():
    shots = [
        SimpleNamespace(id="s1", duration_seconds=3.0, aspect_ratio="9:16"),
        SimpleNamespace(id="s2", duration_seconds=3.0, aspect_ratio="9:16"),
    ]
    script_qihao = SimpleNamespace(parsed_json={"qihao75_visual_grade": {"enabled": True}})
    target_q = export_target(
        script_qihao,
        shots,
        transition_values=[{"type": "dissolve", "duration": 0.167}],
        audio_policy="mute",
    )
    assert target_q.get("qihao75_natural_transitions") is True

    videos = [SimpleNamespace(id="v1", shot_id="s1"), SimpleNamespace(id="v2", shot_id="s2")]
    # Simulate 3.0s shot quantized to 73 frames (3.041667s) where 3.0 + 0.167 > 3.041667
    probes = [{"fps": 24.0, "duration": 73.0 / 24.0}, {"fps": 24.0, "duration": 73.0 / 24.0}]
    clips_q, trans_q, _ = timeline_parameters(target_q, videos, probes)
    assert trans_q[0]["type"] == "dissolve"
    assert trans_q[0]["duration"] > 0.12

    # Normal non-qihao project keeps legacy behavior untouched
    script_norm = SimpleNamespace(parsed_json={})
    target_n = export_target(
        script_norm,
        shots,
        transition_values=[{"type": "dissolve", "duration": 0.167}],
        audio_policy="preserve",
    )
    assert "qihao75_natural_transitions" not in target_n
    _, trans_n, _ = timeline_parameters(target_n, videos, probes)
    assert trans_n[0]["type"] == "cut"


@pytest.mark.skipif(shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None, reason="ffmpeg required")
def test_mp4_reference_grade_roundtrip(tmp_path: Path):
    ref_mp4 = tmp_path / "ref_bw.mp4"
    gen_mp4 = tmp_path / "gen_warm.mp4"
    subprocess.run(
        [
            "ffmpeg", "-y", "-v", "error",
            "-f", "lavfi", "-i", "testsrc2=s=320x576:r=24:d=2.0,hue=s=0",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", str(ref_mp4),
        ],
        check=True,
    )
    subprocess.run(
        [
            "ffmpeg", "-y", "-v", "error",
            "-f", "lavfi", "-i", "testsrc2=s=320x576:r=24:d=2.0",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", str(gen_mp4),
        ],
        check=True,
    )
    prof = analyze_reference_color_profile(ref_mp4)
    assert prof["is_monochrome"] is True
    receipt = align_shot_video_to_reference_grade(
        gen_mp4,
        ref_video_path=ref_mp4,
        global_ref_profile=prof,
        source_time_range=[0.0, 2.0],
        work_dir=tmp_path,
    )
    assert receipt is not None
    assert receipt["graded"] is True
    assert receipt["frames"] == 48
