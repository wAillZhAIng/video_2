"""Scoped reference-video color grading & natural shot-transition alignment for the 75 `起号视频` batch.

STRICT SCOPE INVARIANT:
Activates EXCLUSIVELY when `is_scoped_qihao75_record(rec)` is True
(Feishu table `tblVtjouz9F0855v`, `起号视频1` .. `起号视频75`).
All other tasks / product videos are 100% untouched.
"""
from __future__ import annotations

import json
import logging
import re
import subprocess
from pathlib import Path
from typing import Any

import cv2
import numpy as np

logger = logging.getLogger(__name__)

# Strip leading & trailing in-shot fade/blur/blackout transition instructions that trick MiniMax H3
# into rendering dark/muddy frames; real smooth optical dissolves are applied deterministically by FFmpeg `xfade`.
_LEADING_FADE_IN_SPOILER_RE = re.compile(
    r"(?:(?<=[：:\n])|(?<=^))\s*"
    r"(?:\d+(?:\.\d+)?\s*(?:秒|s)(?:\s*[-–—~至到]\s*\d+(?:\.\d+)?\s*(?:秒|s))?\s*[，,：:\s]*)?"
    r"(?:画面)?"
    r"(?:由暗(?:场)?|从纯?黑(?:场)?|黑场|暗场|暗调|柔和|轻微|模糊)?"
    r"(?:迅速|快速|缓慢|自然|逐渐|平滑)?"
    r"(?:渐亮显影出|显影出|淡入显影出|淡入|转亮展现|叠化接入|模糊过渡进入|模糊转场接入|模糊切入)",
    re.IGNORECASE,
)

_IN_SHOT_TRANSITION_SPOILER_RE = re.compile(
    r"[；;。，,\s]*"
    r"(?:\d+(?:\.\d+)?\s*(?:秒|s)(?:\s*[-–—~至到]\s*\d+(?:\.\d+)?\s*(?:秒|s))?\s*[，,：:\s]*)?"
    r"(?:随后|接着|最后|画面末尾|镜头末尾)?"
    r"(?:[^。；;\n]{0,18}的同时)?"
    r"(?:画面(?:亮度)?)?(?:经|通过)?"
    r"(?:自然|缓慢|迅速|快速|逐渐|流畅|平稳|瞬间|顺滑|轻微)?"
    r"(?:衔接)?"
    r"(?:压暗并?|变暗并?)?"
    r"(?:"
    r"淡出至纯?黑|渐隐至纯?黑|沉入纯?黑场?|黑场过渡|暗场过渡|暗过渡|闪黑过渡|闪白过渡|"
    r"模糊转场|模糊过渡|虚焦转场|叠化转场|平稳叠化转入|"
    r"(?:快速|瞬间|流畅|自然)?(?:黑场|压暗)(?:过渡|切入|切换|切至)"
    r")"
    r"[^。；;\n]*",
    re.IGNORECASE,
)

_SHOT_HAS_MOTOR_VEHICLE_RE = re.compile(
    r"(?:SUV|轿车|卡车|半挂|皮卡|汽车|摩托车|机车|车头|车载)",
    re.IGNORECASE,
)
_FALSE_TRAFFIC_SIGHTLINE_RE = re.compile(r"在车流视(?:距|角|野)中")


def sanitize_qihao_transition_spoilers(text: str) -> str:
    """Remove leading/trailing artificial fade-to-black / blur-transition & false traffic cues from H3 shot text."""
    raw = (text or "").strip()
    if not raw:
        return ""
    from app.services.resilience import _GLOBAL_CTX_MARKER, is_no_product_or_blackout_shot
    if is_no_product_or_blackout_shot(raw):
        return raw

    if _GLOBAL_CTX_MARKER in raw:
        base_part, global_part = raw.split(_GLOBAL_CTX_MARKER, 1)
    else:
        base_part, global_part = raw, None

    cleaned = _LEADING_FADE_IN_SPOILER_RE.sub("展现", base_part)
    cleaned = _IN_SHOT_TRANSITION_SPOILER_RE.sub("", cleaned).strip(" ；;，,")
    if not _SHOT_HAS_MOTOR_VEHICLE_RE.search(cleaned):
        cleaned = _FALSE_TRAFFIC_SIGHTLINE_RE.sub("在推进视野中", cleaned)
    if len(cleaned) < 6:
        cleaned = base_part.strip()

    if global_part is not None:
        return f"{cleaned}{_GLOBAL_CTX_MARKER}{global_part}".strip()
    return cleaned


def _sample_video_frames_bgr(
    video_path: Path,
    *,
    start_s: float | None = None,
    end_s: float | None = None,
    num_samples: int = 20,
) -> list[np.ndarray]:
    cap = cv2.VideoCapture(str(video_path))
    if not cap.isOpened():
        return []
    try:
        fps = float(cap.get(cv2.CAP_PROP_FPS) or 24.0)
        total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
        if total_frames <= 0 or fps <= 0:
            return []
        f0 = 0 if start_s is None else max(0, min(total_frames - 1, int(round(start_s * fps))))
        f1 = (total_frames - 1) if end_s is None else max(f0, min(total_frames - 1, int(round(end_s * fps))))
        if f1 <= f0:
            indices = [f0]
        else:
            count = min(max(2, num_samples), f1 - f0 + 1)
            indices = sorted({int(round(x)) for x in np.linspace(f0, f1, count)})
        frames: list[np.ndarray] = []
        for idx in indices:
            cap.set(cv2.CAP_PROP_POS_FRAMES, idx)
            ok, bgr = cap.read()
            if ok and bgr is not None and bgr.size > 0:
                # Downsample to <=360p for fast, noise-free color statistics
                h, w = bgr.shape[:2]
                if max(h, w) > 360:
                    scale = 360.0 / float(max(h, w))
                    bgr = cv2.resize(
                        bgr,
                        (max(16, int(round(w * scale))), max(16, int(round(h * scale)))),
                        interpolation=cv2.INTER_AREA,
                    )
                frames.append(bgr)
        return frames
    finally:
        cap.release()


def _compute_stats_from_frames(frames: list[np.ndarray]) -> dict[str, Any] | None:
    if not frames:
        return None
    l_means, l_stds = [], []
    a_means, a_stds = [], []
    b_means, b_stds = [], []
    sat_means = []
    valid_pixels_l: list[np.ndarray] = []

    for bgr in frames:
        lab = cv2.cvtColor(bgr, cv2.COLOR_BGR2LAB).astype(np.float32)
        hsv = cv2.cvtColor(bgr, cv2.COLOR_BGR2HSV).astype(np.float32)
        l_ch = lab[:, :, 0]
        mean_l = float(l_ch.mean())
        # Skip pure black/white transition frames so fade transitions don't skew LUT targets
        if mean_l < 8.5 or mean_l > 247.0:
            continue
        l_means.append(mean_l)
        l_stds.append(float(l_ch.std()))
        a_means.append(float(lab[:, :, 1].mean()))
        a_stds.append(float(lab[:, :, 1].std()))
        b_means.append(float(lab[:, :, 2].mean()))
        b_stds.append(float(lab[:, :, 2].std()))
        # Measure saturation on non-deep-shadow pixels (V > 22) where chroma is meaningful
        vis_mask = hsv[:, :, 2] > 22.0
        if np.count_nonzero(vis_mask) >= 64:
            sat_means.append(float(np.median(hsv[:, :, 1][vis_mask])))
        else:
            sat_means.append(float(np.median(hsv[:, :, 1])))
        valid_pixels_l.append(l_ch[::4, ::4].reshape(-1))

    if not l_means:
        # Fallback if every sampled frame was very dark
        lab = cv2.cvtColor(frames[len(frames) // 2], cv2.COLOR_BGR2LAB).astype(np.float32)
        hsv = cv2.cvtColor(frames[len(frames) // 2], cv2.COLOR_BGR2HSV).astype(np.float32)
        return {
            "L_mean": round(float(lab[:, :, 0].mean()), 3),
            "L_std": round(max(10.0, float(lab[:, :, 0].std())), 3),
            "a_mean": round(float(lab[:, :, 1].mean()), 3),
            "a_std": round(max(1.0, float(lab[:, :, 1].std())), 3),
            "b_mean": round(float(lab[:, :, 2].mean()), 3),
            "b_std": round(max(1.0, float(lab[:, :, 2].std())), 3),
            "sat_median": round(float(np.median(hsv[:, :, 1])), 3),
            "sat_p85": round(float(np.percentile(hsv[:, :, 1], 85)), 3),
            "valid_frame_count": 1,
        }

    sat_arr = np.array(sat_means, dtype=np.float64)
    return {
        "L_mean": round(float(np.median(l_means)), 3),
        "L_std": round(max(10.0, float(np.median(l_stds))), 3),
        "a_mean": round(float(np.median(a_means)), 3),
        "a_std": round(max(0.8, float(np.median(a_stds))), 3),
        "b_mean": round(float(np.median(b_means)), 3),
        "b_std": round(max(0.8, float(np.median(b_stds))), 3),
        "sat_median": round(float(np.median(sat_arr)), 3),
        "sat_p85": round(float(np.percentile(sat_arr, 85)), 3),
        "valid_frame_count": len(l_means),
    }


def analyze_reference_color_profile(ref_video_path: Path) -> dict[str, Any]:
    """Measure global color/LUT signature of `ref_video_path` (monochrome vs stylized color LUT)."""
    frames = _sample_video_frames_bgr(ref_video_path, num_samples=24)
    stats = _compute_stats_from_frames(frames) or {
        "L_mean": 72.0,
        "L_std": 48.0,
        "a_mean": 128.0,
        "a_std": 4.0,
        "b_mean": 128.0,
        "b_std": 4.0,
        "sat_median": 28.0,
        "sat_p85": 38.0,
        "valid_frame_count": 0,
    }
    is_mono = bool(stats["sat_median"] <= 12.0 and stats["sat_p85"] <= 21.0)
    pure_gray = bool(
        is_mono
        and abs(float(stats["a_mean"]) - 128.0) <= 1.6
        and abs(float(stats["b_mean"]) - 128.0) <= 2.0
    )
    if is_mono:
        prompt_directive = (
            "STRICT MONOCHROME BLACK-AND-WHITE FILM GRADE: render strictly in authentic black-and-white "
            "grayscale cinema tones matching <Video 1>'s exact contrast ratio and shadow roll-off, with zero color saturation."
        )
    else:
        temp_hint = (
            "cool teal-blue desaturated"
            if float(stats["b_mean"]) < 126.8
            else ("warm golden-amber cinematic" if float(stats["b_mean"]) > 130.5 else "moody cinematic")
        )
        prompt_directive = (
            f"STRICT REFERENCE COLOR GRADE: match <Video 1>'s exact {temp_hint} film LUT, "
            "color temperature, saturation level, and shadow-to-highlight contrast ratio across the entire shot."
        )
    return {
        **stats,
        "is_monochrome": is_mono,
        "pure_grayscale": pure_gray,
        "prompt_directive": prompt_directive,
    }


def _blend_target_profile(
    global_profile: dict[str, Any],
    shot_profile: dict[str, Any] | None,
    *,
    shot_weight: float = 0.62,
) -> dict[str, Any]:
    if not shot_profile or int(shot_profile.get("valid_frame_count") or 0) < 2:
        return dict(global_profile)
    w_s = float(shot_weight)
    w_g = 1.0 - w_s
    out = dict(global_profile)
    for k in ("L_mean", "L_std", "a_mean", "a_std", "b_mean", "b_std", "sat_median"):
        out[k] = round(w_s * float(shot_profile[k]) + w_g * float(global_profile[k]), 3)
    return out


def apply_grade_transform_to_frame(
    bgr: np.ndarray,
    *,
    gen_stats: dict[str, Any],
    target_stats: dict[str, Any],
    is_monochrome: bool,
) -> np.ndarray:
    """Apply stationary, flicker-free Lab color/luminance transfer to a single BGR uint8 frame."""
    lab = cv2.cvtColor(bgr, cv2.COLOR_BGR2LAB).astype(np.float32)
    l_ch = lab[:, :, 0]
    a_ch = lab[:, :, 1]
    b_ch = lab[:, :, 2]

    g_lm = float(gen_stats["L_mean"])
    g_ls = max(13.0, float(gen_stats["L_std"]))
    t_lm = float(target_stats["L_mean"])
    t_ls = max(12.0, float(target_stats["L_std"]))

    if is_monochrome:
        l_gain = float(np.clip(t_ls / g_ls, 0.72, 1.36))
        l_target_mean = g_lm + float(np.clip(t_lm - g_lm, -28.0, 28.0))
        l_mapped = (l_ch - g_lm) * l_gain + l_target_mean
        l_out = 0.80 * l_mapped + 0.20 * l_ch

        # Lock chromaticity strictly to reference film stock's neutral / subtle silver tint
        t_a = float(np.clip(target_stats["a_mean"], 126.0, 130.0))
        t_b = float(np.clip(target_stats["b_mean"], 125.0, 131.0))
        if abs(t_a - 128.0) <= 1.3 and abs(t_b - 128.0) <= 1.6:
            t_a, t_b = 128.0, 128.0
        a_out = np.full_like(a_ch, t_a)
        b_out = np.full_like(b_ch, t_b)
    else:
        l_gain = float(np.clip(t_ls / g_ls, 0.76, 1.28))
        l_target_mean = g_lm + float(np.clip(t_lm - g_lm, -24.0, 24.0))
        l_mapped = (l_ch - g_lm) * l_gain + l_target_mean
        l_out = 0.72 * l_mapped + 0.28 * l_ch

        g_am, g_as = float(gen_stats["a_mean"]), max(2.8, float(gen_stats["a_std"]))
        g_bm, g_bs = float(gen_stats["b_mean"]), max(2.8, float(gen_stats["b_std"]))
        t_am, t_as = float(target_stats["a_mean"]), max(1.2, float(target_stats["a_std"]))
        t_bm, t_bs = float(target_stats["b_mean"]), max(1.2, float(target_stats["b_std"]))

        g_sat = max(8.0, float(gen_stats.get("sat_median") or 24.0))
        t_sat = max(2.0, float(target_stats.get("sat_median") or 24.0))
        sat_ratio = float(np.clip(t_sat / g_sat, 0.20, 1.28))

        a_gain = 0.55 * float(np.clip(t_as / g_as, 0.25, 1.28)) + 0.45 * sat_ratio
        b_gain = 0.55 * float(np.clip(t_bs / g_bs, 0.25, 1.28)) + 0.45 * sat_ratio

        eff_t_am = 0.86 * t_am + 0.14 * g_am
        eff_t_bm = 0.86 * t_bm + 0.14 * g_bm
        a_out = (a_ch - g_am) * a_gain + eff_t_am
        b_out = (b_ch - g_bm) * b_gain + eff_t_bm

    lab[:, :, 0] = np.clip(l_out, 0.0, 255.0)
    lab[:, :, 1] = np.clip(a_out, 1.0, 254.0)
    lab[:, :, 2] = np.clip(b_out, 1.0, 254.0)
    return cv2.cvtColor(lab.astype(np.uint8), cv2.COLOR_LAB2BGR)


def align_shot_video_to_reference_grade(
    shot_mp4: Path,
    *,
    ref_video_path: Path,
    global_ref_profile: dict[str, Any],
    source_time_range: list[float] | tuple[float, float] | None = None,
    ffmpeg_path: str = "ffmpeg",
    ffprobe_path: str = "ffprobe",
    work_dir: Path | None = None,
) -> dict[str, Any] | None:
    """Align a generated shot MP4 in-place to match the reference video's color tone, preserving exact frame count."""
    src = Path(shot_mp4)
    if not src.is_file() or not Path(ref_video_path).is_file():
        return None

    tmp_dir = Path(work_dir) if work_dir else src.parent
    tmp_dir.mkdir(parents=True, exist_ok=True)
    graded_tmp = tmp_dir / f"{src.stem}_refgraded_tmp.mp4"

    try:
        # 1. Compute generated shot aggregate Lab/HSV stats
        gen_frames_sample = _sample_video_frames_bgr(src, num_samples=14)
        gen_stats = _compute_stats_from_frames(gen_frames_sample)
        if not gen_stats:
            return None

        # 2. Sample corresponding reference slice [t0, t1] and blend with global film LUT
        shot_ref_stats = None
        if source_time_range and len(source_time_range) == 2 and float(source_time_range[1]) > float(source_time_range[0]):
            ref_slice_frames = _sample_video_frames_bgr(
                ref_video_path,
                start_s=float(source_time_range[0]),
                end_s=float(source_time_range[1]),
                num_samples=10,
            )
            shot_ref_stats = _compute_stats_from_frames(ref_slice_frames)

        target_stats = _blend_target_profile(global_ref_profile, shot_ref_stats, shot_weight=0.62)
        is_mono = bool(global_ref_profile.get("is_monochrome"))

        # 3. Probe exact stream FPS, width, height, and audio presence so output spec matches 100%
        probe_proc = subprocess.run(
            [
                ffprobe_path,
                "-v",
                "error",
                "-show_streams",
                "-of",
                "json",
                str(src),
            ],
            capture_output=True,
            text=True,
            timeout=20,
            check=True,
            shell=False,
        )
        streams = json.loads(probe_proc.stdout or "{}").get("streams") or []
        v_stream = next((s for s in streams if s.get("codec_type") == "video"), None)
        if not v_stream:
            return None
        width = int(v_stream["width"])
        height = int(v_stream["height"])
        fps_str = str(v_stream.get("r_frame_rate") or v_stream.get("avg_frame_rate") or "24/1")
        has_audio = any(s.get("codec_type") == "audio" for s in streams)

        # 4. Stream frames through OpenCV -> FFmpeg rawvideo pipe (zero intermediate PNGs, exact frame count!)
        cap = cv2.VideoCapture(str(src))
        if not cap.isOpened():
            return None

        ff_cmd = [
            ffmpeg_path,
            "-nostdin",
            "-y",
            "-v",
            "error",
            "-f",
            "rawvideo",
            "-pix_fmt",
            "bgr24",
            "-s",
            f"{width}x{height}",
            "-r",
            fps_str,
            "-i",
            "pipe:0",
        ]
        if has_audio:
            ff_cmd.extend(["-i", str(src), "-map", "0:v:0", "-map", "1:a:0", "-c:a", "copy"])
        else:
            ff_cmd.extend(["-map", "0:v:0"])
        ff_cmd.extend(
            [
                "-c:v",
                "libx264",
                "-crf",
                "15",
                "-preset",
                "fast",
                "-pix_fmt",
                "yuv420p",
                "-movflags",
                "+faststart",
                str(graded_tmp),
            ]
        )

        proc = subprocess.Popen(
            ff_cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            shell=False,
        )
        frame_count = 0
        try:
            assert proc.stdin is not None
            while True:
                ok, frame = cap.read()
                if not ok or frame is None:
                    break
                if frame.shape[1] != width or frame.shape[0] != height:
                    frame = cv2.resize(frame, (width, height), interpolation=cv2.INTER_LINEAR)
                graded = apply_grade_transform_to_frame(
                    frame,
                    gen_stats=gen_stats,
                    target_stats=target_stats,
                    is_monochrome=is_mono,
                )
                proc.stdin.write(graded.tobytes())
                frame_count += 1
            proc.stdin.close()
            proc.stdin = None
        finally:
            cap.release()

        _, stderr_bytes = proc.communicate(timeout=90)
        if proc.returncode != 0 or frame_count < 1 or not graded_tmp.is_file() or graded_tmp.stat().st_size < 1024:
            raise RuntimeError(f"FFmpeg grade pipe failed (rc={proc.returncode}, frames={frame_count}): {stderr_bytes.decode('utf-8', 'replace')[:300]}")

        graded_tmp.replace(src)
        return {
            "graded": True,
            "mode": "monochrome_lut" if is_mono else "reinhard_lab_lut",
            "frames": frame_count,
            "before_stats": gen_stats,
            "target_stats": target_stats,
        }
    except Exception as exc:
        logger.warning("Reference color grade alignment skipped on %s: %s", src.name, exc)
        return None
    finally:
        graded_tmp.unlink(missing_ok=True)
