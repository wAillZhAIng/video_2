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

    # Leading dark fade-in + false traffic sightline + trailing dark cut (起号视频12 Shot 4 exact case)
    raw4 = "画面内容：9.5秒黑场渐亮显影出S形暗调弯道，右侧美式菱形弯道警示牌在车流视距中清晰掠过；10.8秒道路顺滑向左弯折深入黑岩山脚；12.0秒流畅压暗切入日暮谷道。"
    cleaned4 = sanitize_qihao_transition_spoilers(raw4)
    assert "黑场渐亮" not in cleaned4
    assert "流畅压暗" not in cleaned4
    assert "车流视距" not in cleaned4
    assert "在推进视野中清晰掠过" in cleaned4
    assert "S形暗调弯道" in cleaned4


def test_qihao12_cross_shot_vehicle_and_character_leak_eliminated():
    from app.services.resilience import filter_global_context_for_shot, refilter_embedded_global_context

    qihao12_global = """人物身份（强制锁定）：开场发言者为纯正欧美本土常见族裔男性（56岁非裔美国人 African-American），镜头9骑手为欧美成年机车爱好者（全黑防摔护具头盔），严禁出现东亚面部特征
年龄、性别：开场发言者为56岁美国男性；机车手为30岁左右欧美成年男性
服装、配饰：开场男性着深黑V领针织长袖衫配浅灰纯棉内搭与领口墨镜；机车手着美式黑色皮革机车服、全盔及骑行手套
人物动作能力与物理合理性：发言神态情绪真挚自然；机车手顺着左弯自然倾身压弯；白色与黑色SUV行驶转弯轨迹紧贴路面
产品名称：情感清醒与伴侣价值观辨析口播公路起号短片（无商业实物带货商品，以美式人物服饰、美国公路交通设施、重型机车及美式SUV为视觉锚点）
产品外观：深黑V领针织衫；黑色街车/巡航摩托车；美式白色紧凑级/中级SUV与深色轿车；美国标准菱形黄色反光弯道警示牌与“25 MPH”纯英文地面限速标字
产品尺寸：成人美码XL号上衣；标准美规SUV与重型摩托车
产品结构：美式双黄线与白色虚线车道、美国标准白色木质牧场/社区栅栏（split-rail fence）、镀锌钢护栏与纯英文路面喷字
产品颜色：全片处于纯黑白高对比影调下，以深黑岩壁、灰白路面、银白车身与亮白标线构建丰富灰阶层次
产品材质：针织棉面料、粗糙沥青柏油路面、粗粝花岗岩峡谷绝壁、美式木栅栏与灰泥斜顶别墅墙面、汽车金属漆面
产品操作方式：车辆靠右侧车道平稳行驶，机车沿道路稳健骑行"""

    # Shot 3: empty Alpine valley road -> ZERO vehicles, ZERO people, ZERO 25 MPH, ZERO ranch fences
    shot3_text = "场景：开阔壮丽的美式高山河谷公路下坡段，前方平缓路面直指谷底散落的北美木石度假小屋与小型池塘。画面内容：展现明亮山谷下坡路，阳光将路面照得泛白。"
    ctx3 = filter_global_context_for_shot(qihao12_global, shot_order=3, shot_text=shot3_text)
    for forbidden in ("摩托", "机车", "SUV", "轿车", "车身", "汽车", "56岁", "针织", "25 MPH", "喷字", "木质牧场", "木栅栏", "别墅"):
        assert forbidden not in ctx3, f"Leaked {forbidden!r} into empty valley Shot 3: {ctx3}"
    assert "粗糙沥青柏油路面" in ctx3

    # Shot 4: empty S-curve canyon with diamond warning sign -> keeps warning sign, drops all cars/motorcycles/fences/25 MPH
    shot4_base = sanitize_qihao_transition_spoilers(
        "场景：幽暗深邃的S型峡谷弯道，右侧立着一块美式菱形黑黄反光弯道警示箭头牌。画面内容：9.5秒黑场渐亮显影出S形暗调弯道，右侧美式菱形弯道警示牌在车流视距中清晰掠过；12.0秒流畅压暗切入日暮谷道。"
    )
    rebuilt4 = refilter_embedded_global_context(f"{shot4_base}\n全局一致设定：{qihao12_global}", shot_order=4)
    for forbidden in ("摩托", "机车", "SUV", "轿车", "56岁", "25 MPH", "木栅栏", "车流视距", "黑场渐亮", "流畅压暗"):
        assert forbidden not in rebuilt4, f"Leaked {forbidden!r} into Shot 4: {rebuilt4}"
    assert "菱形黄色反光弯道警示牌" in rebuilt4

    # Shot 8: black sedan + 25 MPH + white ranch fence -> keeps sedan/25 MPH/fence, drops motorcycle & 56yo speaker
    shot8_text = "场景：美国南加州山麓阳光郊区坡道，右侧白色木质牧场围栏与美式独栋别墅错落，路面上清晰刷有纯英文“25 MPH”限速标志，一辆黑色轿车沿下坡弯道向前行驶。"
    ctx8 = filter_global_context_for_shot(qihao12_global, shot_order=8, shot_text=shot8_text)
    assert "轿车" in ctx8
    assert "25 MPH" in ctx8
    assert "木质牧场" in ctx8
    assert "机车" not in ctx8 and "摩托" not in ctx8
    assert "56岁" not in ctx8

    # Shot 9: motorcycle rider leaning into canyon curve -> keeps motorcycle/rider, drops SUV/sedan & 25 MPH & 56yo speaker
    shot9_text = "场景：悬崖岩洞挑檐公路，一名穿全黑机车服戴全盔的欧美摩托车手正骑着重型机车沿着虚线左弯加速压弯远去。"
    ctx9 = filter_global_context_for_shot(qihao12_global, shot_order=9, shot_text=shot9_text)
    assert "机车" in ctx9 or "摩托" in ctx9
    assert "SUV" not in ctx9 and "轿车" not in ctx9
    assert "25 MPH" not in ctx9
    assert "56岁" not in ctx9

    # Inline `镜1 / 镜2 / 镜3` tags without parentheses (起号视频58 pattern)
    inline_ctx = "年龄、性别：镜1为38岁欧美男性；镜2栈道上为一对30岁左右欧美男女游客；镜3远景水边为一对欧美年轻情侣"
    ctx_s2 = filter_global_context_for_shot(inline_ctx, shot_order=2, shot_text="栈道上两名欧美男女游客弯腰俯看水面")
    assert "镜2" in ctx_s2
    assert "镜1" not in ctx_s2
    assert "镜3" not in ctx_s2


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
